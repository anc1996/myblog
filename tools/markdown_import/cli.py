"""
命令行导入客户端 (CLI)：支持配对换令牌、预检、一键导入未发布草稿与模板输出。

在仓库根目录运行前，将 myblog/apps 加入 PYTHONPATH。
示例：
  python -m tools.markdown_import.cli template blog_page
  python -m tools.markdown_import.cli pair --url http://192.168.20.5:8000 --allow-insecure-http --code PAIR-XXXX-YYYY
  python -m tools.markdown_import.cli import --url http://192.168.20.5:8000 --allow-insecure-http --token mdimp_... --type blog_page --parent 3 ./post/demo.md
"""

import argparse
from ipaddress import IPv4Address, IPv4Network
import json
import sys
from urllib.parse import urlsplit

from .client import MarkdownImportClient
from .scanner import scan_markdown_source
from .templates import render_front_matter_template


_PRIVATE_LAN = tuple(IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _is_html_development_url(url: str) -> bool:
    normalized = url.strip().rstrip("/")
    try:
        parsed = urlsplit(normalized)
        host = IPv4Address(parsed.hostname or "")
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and bool(port)
        and normalized == f"{parsed.scheme}://{host}:{port}"
        and any(host in network for network in _PRIVATE_LAN)
    )


def _cli_error(message: str) -> int:
    print(f"[错误] {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="myblog 通用多页面 Markdown 导入命令行工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_tpl = sub.add_parser("template", help="打印指定页面类型的标准 YAML Front Matter 模板")
    p_tpl.add_argument("type_key", choices=["blog_page", "guide_page", "project_page"])

    p_pair = sub.add_parser("pair", help="使用后台一次性配对码兑换导入令牌")
    p_pair.add_argument("--url", required=True)
    p_pair.add_argument("--code", required=True)
    p_pair.add_argument("--allow-insecure-http", action="store_true", help="仅内网开发测试允许非本机 HTTP")

    p_imp = sub.add_parser("import", help="预检并导入本地 Markdown 为未发布草稿")
    p_imp.add_argument("source", help="本地 .md 文件路径")
    p_imp.add_argument("--root", default="", help="资料根目录（默认取 .md 所在目录）")
    p_imp.add_argument("--url", required=True)
    p_imp.add_argument("--token", required=True)
    p_imp.add_argument("--type", required=True, dest="type_key")
    p_imp.add_argument("--parent", required=True, type=int)
    p_imp.add_argument("--ai", action="store_true", help="无标题/简介/标签时尝试调用服务端 AI 补全")
    p_imp.add_argument("--ai-template", default="", help="指定 AI 提示词模板 key（留空则按栏目/页面类型自动继承）")
    p_imp.add_argument("--ai-instruction", default="", help="传递给 AI 的补充生成要求（最多 300 字）")
    p_imp.add_argument("--cover", help="普通导入可覆盖封面；html-embed 试导请在 Front Matter 设置 cover")
    p_imp.add_argument("--allow-new-tags", action="store_true", help="允许创建站内词库尚无的新标签")
    p_imp.add_argument("--allow-insecure-http", action="store_true", help="仅内网开发测试允许非本机 HTTP")
    p_imp.add_argument(
        "--allow-html-embeds", action="store_true",
        help="仅向显式指定的内网开发站试导 html-embed 草稿（私网 IPv4 与端口；不可与 --ai 同用）",
    )
    p_imp.add_argument(
        "--no-resume", action="store_true",
        help="仅限 html-embed 试导。作业已过期、已中止或草稿已删除时，确认后以此参数重跑创建新作业；默认续用断点",
    )

    args = parser.parse_args(argv)

    if args.command == "template":
        print(render_front_matter_template(args.type_key))
        return 0

    if args.command == "pair":
        client = MarkdownImportClient(args.url, allow_insecure_http=args.allow_insecure_http)
        res = client.exchange_pair_code(args.code)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "import":
        if args.no_resume and not args.allow_html_embeds:
            return _cli_error("--no-resume 仅可与 --allow-html-embeds 同用。")
        if args.allow_html_embeds:
            if args.ai or args.ai_template or args.ai_instruction:
                return _cli_error("--allow-html-embeds 不可与 --ai 或 AI 参数同用。")
            if args.cover is not None:
                return _cli_error("html-embed 试导不接受 --cover；请在 Markdown 的 Front Matter 中用 cover 指定资料目录内的相对图片路径。")
            if not _is_html_development_url(args.url):
                return _cli_error("请通过 --url 指定内网开发站的私网 IPv4 地址和端口。")
        try:
            client = MarkdownImportClient(args.url, args.token, allow_insecure_http=args.allow_insecure_http)
        except ValueError as exc:
            if not args.allow_html_embeds:
                raise
            return _cli_error(str(exc))
        try:
            scanned = scan_markdown_source(
                args.source,
                root_dir=args.root or None,
                cover_override_path=args.cover or None,
                offline_html_embeds=args.allow_html_embeds,
            )
        except (OSError, ValueError):
            if not args.allow_html_embeds:
                raise
            return _cli_error("html-embed 文件扫描失败，请在本地检查 Markdown 和资源。")
        if not args.allow_html_embeds:
            for w in scanned.warnings:
                print(f"[警告] {w}", file=sys.stderr)
        edits: dict[str, object] = {}
        if args.allow_new_tags:
            edits["allow_new_tags"] = True
        if scanned.cover_asset_key:
            edits["cover"] = scanned.cover_asset_key
        if args.ai:
            sug = client.ai_suggest(
                type_key=args.type_key,
                parent_id=args.parent,
                source_name=scanned.source_name,
                markdown_text=scanned.raw_text,
                allow_external_processing=True,
                allow_new_tags=bool(args.allow_new_tags),
                template_key=args.ai_template,
                user_instruction=args.ai_instruction,
            )
            for w in sug.get("warnings") or []:
                print(f"[AI 提醒] {w}", file=sys.stderr)
            s = sug.get("suggestions") or {}
            if s.get("title"):
                edits["title"] = s["title"]
            if s.get("summary"):
                edits["intro" if args.type_key == "blog_page" else "summary"] = s["summary"]
            if s.get("tags"):
                edits["tags"] = s["tags"]
        try:
            res = client.import_source(
                type_key=args.type_key,
                parent_id=args.parent,
                scanned=scanned,
                edits=edits,
                allow_html_embeds=args.allow_html_embeds,
                resume_html_checkpoint=not args.no_resume,
            )
        except RuntimeError as exc:
            if not args.allow_html_embeds:
                raise
            return _cli_error(str(exc))
        except (KeyError, OSError, TypeError):
            if not args.allow_html_embeds:
                raise
            return _cli_error("未能确认 html-embed 导入完成，请检查本地断点与开发站的草稿状态。")
        if args.allow_html_embeds:
            # Never print arbitrary response fields or publish blockers in the trial path.
            page_id, revision_id = res.get("page_id"), res.get("revision_id")
            if res.get("status") != "draft_created" or not all(
                type(value) is int and value > 0 for value in (page_id, revision_id)
            ):
                return _cli_error("未收到有效的 html-embed 草稿回执，请检查开发站的草稿状态。")
            receipt = {"status": "draft_created", "page_id": page_id, "revision_id": revision_id}
            expected_url = f"{client.site_url}/admin/pages/{page_id}/edit/"
            if res.get("edit_full_url") == expected_url:
                receipt["edit_full_url"] = expected_url
            res = receipt
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
