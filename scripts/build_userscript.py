#!/usr/bin/env python3
"""
myblog 浏览器油猴脚本零依赖构建与一致性校验器。

职责：
1. 校验 tools/userscript/rules/sites.json 的结构合法性（唯一 id、有效 @match、非空 contentSelectors）；
2. 自动聚合所有站点的 @match 规则注入 meta.template.txt，避免手改大文件遗漏域名；
3. 将内置 Turndown/GFM + sites.json + core/*.js 拼装为单文件成品：
   tools/userscript/myblog_markdown_importer.user.js
4. 支持 `--check` 门禁模式，用于自动化测试防止修改源码后忘记重新构建。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
USERSCRIPT_DIR = PROJECT_ROOT / "tools" / "userscript"
RULES_PATH = USERSCRIPT_DIR / "rules" / "sites.json"
META_TEMPLATE_PATH = USERSCRIPT_DIR / "src" / "meta.template.txt"
VENDOR_PATH = USERSCRIPT_DIR / "src" / "vendor" / "turndown_gfm.js"
CORE_FILES = (
    USERSCRIPT_DIR / "src" / "core" / "sha256.js",
    USERSCRIPT_DIR / "src" / "core" / "extract.js",
    USERSCRIPT_DIR / "src" / "core" / "api.js",
    USERSCRIPT_DIR / "src" / "core" / "ui_shadow.js",
    USERSCRIPT_DIR / "src" / "core" / "main.js",
)
OUTPUT_PATH = USERSCRIPT_DIR / "myblog_markdown_importer.user.js"

_MATCH_RE = re.compile(r"^(\*|https?)://[^/\s]+/.*$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


def validate_rules_config(config: dict) -> list[str]:
    """校验 sites.json 规则文件，返回所有 deduplicated 的 @match 规则列表。"""
    if not isinstance(config, dict):
        raise ValueError("sites.json 根节点必须是 JSON 对象。")
    version = str(config.get("version") or "").strip()
    if not _VERSION_RE.match(version):
        raise ValueError(f"sites.json version 必须符合语义化版本（如 1.0.0），当前为: {version!r}")

    sites = config.get("sites")
    if not isinstance(sites, list) or not sites:
        raise ValueError("sites.json 必须包含非空的 sites 数组。")

    seen_ids: set[str] = set()
    seen_matches: set[str] = set()
    ordered_matches: list[str] = []
    node_bin = shutil.which("node")
    warned_missing_node = False

    for idx, site in enumerate(sites):
        if not isinstance(site, dict):
            raise ValueError(f"sites[{idx}] 必须是对象。")
        sid = str(site.get("id") or "").strip()
        if not sid or sid in seen_ids:
            raise ValueError(f"sites[{idx}] 缺少或重复的 id: {sid!r}")
        seen_ids.add(sid)

        hosts = site.get("hosts")
        if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and h.strip() for h in hosts):
            raise ValueError(f"站点 {sid!r} 必须提供非空 hosts 字符串数组。")

        matches = site.get("matches")
        if not isinstance(matches, list) or not matches:
            raise ValueError(f"站点 {sid!r} 必须提供至少 1 条 @match 规则。")
        for m in matches:
            m_str = str(m or "").strip()
            if not _MATCH_RE.match(m_str):
                raise ValueError(f"站点 {sid!r} 包含非法 @match 规则: {m_str!r}")
            if m_str not in seen_matches:
                seen_matches.add(m_str)
                ordered_matches.append(m_str)

        if "cutoffFooterPatterns" in site:
            patterns = site["cutoffFooterPatterns"]
            if not isinstance(patterns, list):
                raise ValueError(f"站点 {sid!r} cutoffFooterPatterns 必须是数组。")
            for pattern_idx, pattern in enumerate(patterns):
                if not isinstance(pattern, str) or not pattern.strip():
                    raise ValueError(
                        f"站点 {sid!r} cutoffFooterPatterns[{pattern_idx}] 必须是非空字符串。"
                    )
                if node_bin:
                    proc = subprocess.run(
                        [
                            node_bin,
                            "-e",
                            "new RegExp(JSON.parse(process.argv[1]), 'i');",
                            json.dumps(pattern, ensure_ascii=False),
                        ],
                        capture_output=True,
                        text=True,
                    )
                    if proc.returncode != 0:
                        detail = (proc.stderr or proc.stdout).strip().splitlines()
                        detail_text = detail[-1] if detail else "Node 未提供错误详情"
                        raise ValueError(
                            f"站点 {sid!r} cutoffFooterPatterns[{pattern_idx}] "
                            f"不是合法的 JavaScript 正则: {pattern!r} ({detail_text})"
                        )
                elif not warned_missing_node:
                    print(
                        "[WARN] 未找到 node，cutoffFooterPatterns 仅执行数组和非空字符串校验，"
                        "未验证 JavaScript 正则语法。",
                        file=sys.stderr,
                    )
                    warned_missing_node = True

        if "trimSignatureDividers" in site and not isinstance(site["trimSignatureDividers"], bool):
            raise ValueError(f"站点 {sid!r} trimSignatureDividers 必须是布尔值。")

        variants = site.get("variants")
        if not isinstance(variants, list) or not variants:
            raise ValueError(f"站点 {sid!r} 必须提供至少 1 个版式套件 variants。")
        for v_idx, v in enumerate(variants):
            if not isinstance(v, dict):
                raise ValueError(f"站点 {sid!r} variants[{v_idx}] 必须是对象。")
            sels = v.get("contentSelectors")
            if not isinstance(sels, list) or not sels or not all(isinstance(s, str) and s.strip() for s in sels):
                raise ValueError(f"站点 {sid!r} variants[{v_idx}] 必须提供非空 contentSelectors。")

    return ordered_matches


def build_userscript_text() -> str:
    config = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    ordered_matches = validate_rules_config(config)
    version = str(config["version"]).strip()

    match_lines = "\n".join(f"// @match        {m}" for m in ordered_matches)
    meta_header = (
        META_TEMPLATE_PATH.read_text(encoding="utf-8")
        .replace("{{VERSION}}", version)
        .replace("{{MATCH_LINES}}", match_lines)
        .rstrip()
    )

    vendor_js = VENDOR_PATH.read_text(encoding="utf-8").strip()
    rules_json_literal = json.dumps(config, ensure_ascii=False, indent=2)
    core_parts = []
    for path in CORE_FILES:
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        core_parts.append(f"// ===== {rel} =====\n{path.read_text(encoding='utf-8').strip()}")

    sections = [
        meta_header,
        "// 本文件由 python scripts/build_userscript.py 自动拼装生成，请勿直接手改！",
        "// 修改站点规则请编辑 tools/userscript/rules/sites.json 后重新运行构建脚本。",
        "(function () {\n'use strict';",
        "// ===== tools/userscript/src/vendor/turndown_gfm.js =====\n" + vendor_js,
        f"// ===== tools/userscript/rules/sites.json =====\nconst SITE_RULES_CONFIG = {rules_json_literal};",
        "\n\n".join(core_parts),
        "})();",
    ]
    return "\n\n".join(sections).replace("\r\n", "\n") + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建或校验 myblog 浏览器油猴脚本单文件成品")
    parser.add_argument("--check", action="store_true", help="仅校验成品是否与源码一致，不一致则返回非零退出码")
    args = parser.parse_args(argv)

    built = build_userscript_text()
    if args.check:
        if not OUTPUT_PATH.exists():
            print(f"[FAIL] 缺少成品文件: {OUTPUT_PATH}", file=sys.stderr)
            return 1
        existing = OUTPUT_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
        if existing != built:
            print(
                f"[FAIL] {OUTPUT_PATH} 与源码不一致，请运行 `python scripts/build_userscript.py` 重新生成。",
                file=sys.stderr,
            )
            return 1
        print(f"[OK] 油猴脚本成品与源码及 rules/sites.json 完全一致 ({len(built)} chars)。")
        return 0

    OUTPUT_PATH.write_text(built, encoding="utf-8", newline="\n")
    config = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    print(
        f"[OK] 已生成 {OUTPUT_PATH} | version={config['version']} | "
        f"sites={len(config['sites'])} | size={len(built.encode('utf-8'))} bytes"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
