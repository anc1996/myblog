"""Locate explicit html-embed fences and prepare their local source without executing it."""

from dataclasses import dataclass, field
import ntpath
import os
from pathlib import Path
import re
import stat

from markdown_it import MarkdownIt
from markdown_it.token import Token


_MAX_SOURCE_BYTES = 128 * 1024
_BASENAME_RE = re.compile(r"""[^\x00-\x1f\x7f\ufffd/\\:<>"'|?*%#`]+\.html""")


@dataclass(frozen=True)
class PreparedHtmlEmbed:
    """One fence in document order; line is the 1-based opening fence line."""

    source_path: str
    line: int
    source: str = field(repr=False)


def find_html_embed_fences(body_markdown: str) -> list[Token]:
    """Locate candidates, including malformed info that preparation must reject."""
    if "html-embed" not in body_markdown:
        return []
    return [
        token for token in MarkdownIt("commonmark").parse(body_markdown)
        if token.type == "fence"
        and token.level == 0
        and token.markup.startswith("`")
        and token.info.split(maxsplit=1)[:1] == ["html-embed"]
    ]


def is_html_embed_basename(filename: str) -> bool:
    """Validate the canonical, prefix-free filename (the same on client and server)."""
    return (
        filename == filename.strip()
        and not filename.startswith(".")
        and bool(_BASENAME_RE.fullmatch(filename))
        and not ntpath.isreserved(filename)
    )


def html_embed_fence_basename(token: Token) -> str:
    start, end = token.map
    filename = token.content.removesuffix("\n")
    if filename.startswith(("./", ".\\")):
        filename = filename[2:]
    # markdown-it also reports EOF as the end of a fence without a closer.
    if token.info.strip(" \t") != "html-embed" or end - start != 3 or not is_html_embed_basename(filename):
        raise ValueError("只允许闭合围栏中的单行同目录 .html 文件名（可用 ./ 或 .\\ 前缀）。")
    return filename


def _read_source(candidate: Path) -> str:
    try:
        before = candidate.lstat()
        if stat.S_ISLNK(before.st_mode) or (
            getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("不允许符号链接或重解析点。")
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("目标不是普通文件。")

        # Never read a swapped-in target. On Windows, where O_NOFOLLOW is
        # unavailable, compare the opened file to the non-link directory entry.
        flags = (
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        )
        with os.fdopen(os.open(candidate, flags), "rb") as file:
            opened = os.fstat(file.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
                raise ValueError("目标在读取前发生变化，不允许读取。")
            raw = file.read(_MAX_SOURCE_BYTES + 1)
    except FileNotFoundError as exc:
        raise ValueError("文件不存在。") from exc
    except OSError as exc:
        raise ValueError("无法安全读取文件。") from exc

    if len(raw) > _MAX_SOURCE_BYTES:
        raise ValueError("源码不得超过 128 KiB。")
    # Offline preparation preserves BOM, CRLF and empty input. This is not
    # approval to execute; validate the source again before creating a block.
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("源码必须是 UTF-8。") from exc


def prepare_html_embeds(
    fences: list[Token], markdown_dir: Path, *, line_offset: int = 0
) -> tuple[list[PreparedHtmlEmbed], list[str]]:
    """Read named siblings of the resolved Markdown file, not uploaded assets."""
    prepared: list[PreparedHtmlEmbed] = []
    errors: list[str] = []
    for token in fences:
        line = line_offset + token.map[0] + 1
        try:
            filename = html_embed_fence_basename(token)
        except ValueError as exc:
            errors.append(f"第 {line} 行 html-embed：{exc}")
            continue
        try:
            source = _read_source(markdown_dir / filename)
        except ValueError as exc:
            errors.append(f"第 {line} 行 html-embed {filename!r}：{exc}")
        else:
            prepared.append(PreparedHtmlEmbed(filename, line, source))
    return prepared, errors
