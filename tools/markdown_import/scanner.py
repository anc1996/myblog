"""
本地 Markdown 文件与资料目录安全扫描器。

安全保证：
1. 选择目录时仅扫描该目录顶层 `.md`/`.markdown` 文件（防止误扫子目录草稿）；
2. 解析正文引用的相对资源路径时，逐个检查真实路径严格落在所选根目录内，
   坚决阻断 `..` 越界、盘符、UNC 以及指向目录外的符号链接/junction 逃逸；
3. 计算实际字节数与 SHA-256，绝不向服务端暴露本机绝对目录树。
"""

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Any

from markdown_import.html_embed import PreparedHtmlEmbed, find_html_embed_fences, prepare_html_embeds
from markdown_import.parser import (
    extract_local_media_refs,
    parse_front_matter,
    validate_relative_asset_path,
)


@dataclass(frozen=True)
class LocalAssetFile:
    """已通过本地路径安全检查的配套图片或文档文件。"""
    asset_key: str
    source_path: str
    media_type: str
    local_path: Path
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ScannedMarkdownSource:
    """单篇本地 Markdown 扫描结果。"""
    root_dir: Path
    markdown_path: Path
    source_name: str
    raw_text: str
    assets: tuple[LocalAssetFile, ...] = ()
    missing_assets: tuple[str, ...] = ()
    blocked_paths: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    front_matter: dict[str, Any] = field(default_factory=dict)
    cover_asset_key: str = ""
    html_embeds: tuple[PreparedHtmlEmbed, ...] = ()
    html_embed_errors: tuple[str, ...] = ()

    @property
    def has_html_embeds(self) -> bool:
        """Even an offline result with only invalid fences must not be sent."""
        return bool(self.html_embeds or self.html_embed_errors)


_SAFE_BASENAME_RE = re.compile(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+")


def _build_safe_cover_virtual_key(cover_file: Path) -> str:
    stem = _SAFE_BASENAME_RE.sub("_", cover_file.stem).strip("._") or "cover"
    suffix = _SAFE_BASENAME_RE.sub("", cover_file.suffix.lower())
    if not suffix.startswith(".") or len(suffix) < 2:
        suffix = ".png"
    return f"_cover/{stem[:60]}{suffix[:12]}"


def _sha256_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            h.update(chunk)
    return total, h.hexdigest()


def resolve_local_asset_file(root_dir: Path, raw_rel_path: str) -> Path:
    """
    将相对路径在 root_dir 下解析为真实文件并检查是否逃逸根目录（含符号链接防御）。
    """
    norm_rel = validate_relative_asset_path(raw_rel_path)
    root_resolved = root_dir.resolve(strict=True)
    candidate = (root_resolved / norm_rel).resolve(strict=True)
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise PermissionError(f"资源路径逃逸出所选目录: {raw_rel_path}") from exc
    if not candidate.is_file():
        raise FileNotFoundError(f"目标不是有效文件: {raw_rel_path}")
    return candidate


def list_root_markdown_files(target_path: str | Path) -> tuple[Path, list[Path]]:
    """若传文件则返回 (父目录, [文件])；若传目录则返回 (目录, 仅顶层 .md 列表)。"""
    p = Path(target_path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"找不到路径: {target_path}")
    if p.is_file():
        if p.suffix.lower() not in {".md", ".markdown"}:
            raise ValueError(f"所选文件不是 Markdown 文档: {p.name}")
        return p.parent.resolve(), [p.resolve()]
    if p.is_dir():
        root = p.resolve()
        md_files = sorted(
            child.resolve()
            for child in root.iterdir()
            if child.is_file() and child.suffix.lower() in {".md", ".markdown"}
        )
        return root, md_files
    raise ValueError(f"不支持的路径类型: {target_path}")


def scan_markdown_source(
    markdown_path: str | Path,
    *,
    root_dir: str | Path | None = None,
    cover_override_path: str | Path | None = None,
    offline_html_embeds: bool = False,
) -> ScannedMarkdownSource:
    """
    读取单篇 Markdown 并安全定位其引用的所有本地图片与附件。
    当用户在界面或命令行显式指定 cover_override_path 时：
    - 若封面图位于 root_dir 内，直接使用规范化相对路径；
    - 若封面图由用户手动从其他目录选中，仅映射为虚拟相对键 _cover/<清洗文件名>（绝不暴露本机绝对路径）。
    含 html-embed 时默认拒绝现行导入；offline_html_embeds 仅供本地读取和检查，结果仍禁止导入。
    """
    md_file = Path(markdown_path).expanduser().resolve(strict=True)
    root = Path(root_dir).expanduser().resolve(strict=True) if root_dir else md_file.parent
    try:
        md_file.relative_to(root)
    except ValueError as exc:
        raise PermissionError("Markdown 文件必须位于所选资料目录内。") from exc

    raw_text = md_file.read_text(encoding="utf-8-sig")
    fm, body, _ = parse_front_matter(raw_text)
    html_embeds: list[PreparedHtmlEmbed] = []
    html_embed_errors: list[str] = []
    html_embed_blockers: list[str] = []
    embed_fences = find_html_embed_fences(body)
    if embed_fences:
        # parse_front_matter returns a suffix of this newline-normalized text.
        line_offset = raw_text.count("\n") - body.count("\n")
        first_line = line_offset + embed_fences[0].map[0] + 1
        not_supported = f"第 {first_line} 行 html-embed：现行导入暂不支持，只能离线检查。"
        # CLI --ai can send Markdown before import_source checks blocked_paths.
        if not offline_html_embeds:
            raise ValueError(not_supported)
        html_embeds, html_embed_errors = prepare_html_embeds(
            embed_fences, md_file.parent, line_offset=line_offset
        )
        html_embed_blockers = [not_supported, *html_embed_errors]

    cover_override_key: str | None = None
    external_cover_file: Path | None = None
    if cover_override_path is not None and str(cover_override_path).strip():
        cover_file = Path(cover_override_path).expanduser().resolve(strict=True)
        if not cover_file.is_file():
            raise FileNotFoundError(f"所选封面图不是有效文件: {cover_override_path}")
        try:
            rel_cover = cover_file.relative_to(root).as_posix()
            cover_override_key = validate_relative_asset_path(rel_cover)
        except ValueError:
            cover_override_key = _build_safe_cover_virtual_key(cover_file)
            external_cover_file = cover_file

    refs, ref_issues = extract_local_media_refs(
        body,
        fm,
        cover_override=cover_override_key,
    )

    assets: list[LocalAssetFile] = []
    missing: list[str] = []
    blocked: list[str] = html_embed_blockers + [
        iss.message for iss in ref_issues if iss.severity != "warning"
    ]
    warnings: list[str] = [iss.message for iss in ref_issues if iss.severity == "warning"]

    for ref in refs:
        try:
            if external_cover_file is not None and ref.asset_key == cover_override_key:
                resolved_file = external_cover_file
            else:
                resolved_file = resolve_local_asset_file(root, ref.source_path)
            size_bytes, digest = _sha256_file(resolved_file)
            assets.append(
                LocalAssetFile(
                    asset_key=ref.asset_key,
                    source_path=ref.source_path,
                    media_type=ref.media_type,
                    local_path=resolved_file,
                    size_bytes=size_bytes,
                    sha256=digest,
                )
            )
        except FileNotFoundError:
            missing.append(ref.source_path)
        except (PermissionError, ValueError) as exc:
            blocked.append(str(exc))

    return ScannedMarkdownSource(
        root_dir=root,
        markdown_path=md_file,
        source_name=md_file.name,
        raw_text=raw_text,
        assets=tuple(assets),
        missing_assets=tuple(missing),
        blocked_paths=tuple(blocked),
        warnings=tuple(warnings),
        front_matter=dict(fm) if isinstance(fm, dict) else {},
        cover_asset_key=cover_override_key or "",
        html_embeds=tuple(html_embeds),
        html_embed_errors=tuple(html_embed_errors),
    )
