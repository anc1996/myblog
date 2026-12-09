"""Projection for metadata only; never render or resolve article media."""

import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from itertools import islice

from content_blocks.rendering.markdown_engine import render_markdown_to_html
from content_blocks.rendering.table_content import analyze_table_grid

from .engine.digest import redact_sensitive_tokens

MAX_RAW_BLOCKS = 2_000
MAX_EFFECTIVE_BLOCKS = 300
MAX_BLOCK_CHARS = 200_000
MAX_INPUT_CHARS = 500_000
_URL = re.compile(
    r"(?ix)(?:"
    r"(?:\b[a-z][a-z0-9+.-]*://|(?<![\w:/])//(?=[a-z0-9-]+[.])|\bwww\.|\b(?:mailto|tel|data|javascript):)"
    r"""[^\s<>"'`，。！？；、]+"""
    r"|(?<![\w.-])(?:(?:[a-z0-9-]+\.)+[a-z]{2,}|(?:\d{1,3}\.){3}\d{1,3}|localhost)"
    r"""(?::\d{1,5}(?:/[^\s<>"'`，。！？；、]*)?|/[^\s<>"'`，。！？；、]+))"""
)
_URL_LABEL = re.compile(r"(?i)(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^ ]*)?$")
# Require an object key, not just a bracket followed by a number or name.
# Numeric ranges, reference numbers and ordinary code arrays are article text.
_JSON_START = re.compile(r'(?:\[\s*)?\{\s*"(?:[^"\\\n]|\\.)*"\s*:')
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n")
_ENCODED_MEDIA = re.compile(
    r"(?is)<(script|style|iframe|object|picture|video|audio|svg|figure)\b[^>]*>.*?(?:</\1\s*>|\Z)"
    r"""|</?(?:img|source|embed|meta|link|track)\b(?:"[^"]*"|'[^']*'|[^"'<>])*(?:>|\Z)"""
    r"|</?untrusted_article_content\s*>"
)
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+)$")
_LANGUAGE = re.compile(r"[\w+#.-]{1,32}")
_PIPE_DELIMITER = re.compile(r"(?=[\s|:-]*-)[\s|:-]+")
_HTML_MARKUP_START = re.compile(r"<(?:/?[a-zA-Z]|!)")
_HTML_PLAIN_END_TAG = re.compile(r"</([a-zA-Z][\w.:-]*)[ \t\r\n\f]*>")
_MEDIA_TAGS = {
    "script", "style", "iframe", "object", "picture", "video", "audio", "svg", "math",
    "figure", "figcaption", "canvas", "noscript", "template", "textarea",
}
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
              "param", "source", "track", "wbr"}
_BREAK_TAGS = {"p", "div", "ul", "ol", "li", "blockquote", "section", "article", "hr", "details", "summary"}
_HTML_BLOCK_TAGS = _BREAK_TAGS | {"table", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}
_HTML_CONTENT_WRAPPERS = {"div", "section", "article"}
_DECODER = json.JSONDecoder()


@dataclass(frozen=True)
class MetadataPiece:
    kind: str
    text: str
    level: int = 0
    label: str = ""


@dataclass(frozen=True)
class MetadataInput:
    pieces: tuple[MetadataPiece, ...]
    block_count: int
    extracted_blocks: int
    block_type_counts: dict[str, int]
    input_incomplete: bool

    @property
    def markdown_text(self):
        return "\n\n".join(piece.text for piece in self.pieces if piece.kind != "code")

    @property
    def warnings(self):
        return ["正文提取达到安全上限，部分内容未读取。"] if self.input_incomplete else []


def _remove_json(text, *, drop_invalid=True):
    """Omit structured and truncated JSON fragments rather than sending serialized fields."""
    parts = []
    offset = 0
    for match in _JSON_START.finditer(text):
        if match.start() < offset:
            continue
        try:
            _, end = _DECODER.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            if not drop_invalid:
                continue
            # Fail closed on this serialized paragraph, not unrelated later prose.
            boundary = _PARAGRAPH_BREAK.search(text, match.end())
            end = boundary.start() if boundary else len(text)
        parts.append(text[offset:match.start()])
        offset = end
    return "".join(parts) + text[offset:]


def _clean(text):
    if not isinstance(text, str):
        return ""
    text = _remove_json(_ENCODED_MEDIA.sub("", text))
    text = _URL.sub("", redact_sensitive_tokens(text, strip_html=False))
    return text.replace("\x00", "").strip()


def _code(text, *, title="", language=""):
    lang = language if _LANGUAGE.fullmatch(language) else ""
    if lang.casefold() in {"json", "jsonc", "json5", "html", "xml", "svg", "mermaid"}:
        return None
    title = _clean(title).replace("\n", " ")[:120]
    # Clean the entire snippet before selecting lines, so multiline JSON cannot
    # leak via continuation lines. Keep complete lines only.
    lines = []
    remaining = 600
    for line in _clean(text).splitlines():
        if not line.strip() or "<" in line and re.search(r"</?[A-Za-z][^>]*>", line):
            continue
        if len(line) <= remaining:
            lines.append(line)
            remaining -= len(line) + 1
        if len(lines) == 8 or remaining <= 0:
            break
    if not lines and not title:
        return None
    label = "代码示例" + (f"（{' / '.join(x for x in (lang, title) if x)}）" if lang or title else "")
    return MetadataPiece("code", "\n".join(lines), label=label)


def _table(caption, rows, header_count, *, header_col=False, infer_header_span=False):
    """Count physical rows and unique cells; spanning cells are never expanded in model text."""
    if not rows or not any(rows):
        return None
    width = len(rows[0])
    spans = any(c["rowspan"] != 1 or c["colspan"] != 1 for r in rows for c in r)
    placed = None
    if spans:
        if (len(rows) > 300 or any(
            not 1 <= c["rowspan"] <= len(rows) or not 1 <= c["colspan"] <= 50
            for r in rows for c in r
        ) or sum(c["rowspan"] * c["colspan"] for r in rows for c in r) > 15_000):
            return None
        placed, header_end, _, errors = analyze_table_grid(rows, has_header_row=bool(header_count))
        if errors:
            return None
        if infer_header_span:
            # The standalone block's first-row flag uses the renderer's
            # inferred header boundary. Explicit HTML row groups stay strict.
            header_count = header_end + 1
    elif not width or any(len(row) != width for row in rows):
        return None

    if any(c["rowspan"] > header_count - i for i, r in enumerate(rows[:header_count]) for c in r):
        return None
    values = [[c["value"] for c in row] for row in rows]
    size = len(caption) + sum(len(cell) for r in values for cell in r)
    data_count = len(rows) - header_count
    lines = [f"表格：{caption}" if caption else "表格"]
    substantive = bool(caption)
    if data_count <= 10 and size <= 1200:
        lines.extend(" / ".join(cell for cell in row if cell) for row in values)
        if size == 0:
            return None
        substantive = True
    else:
        headers = [" / ".join(cell for cell in row if cell)[:1200] for row in values[:header_count]]
        lines.extend(headers)
        lines.append(f"{data_count} 个数据行，明细未纳入")
        data_cells = (
            ((p["col_idx"], p["cell"]) for row in placed[header_count:] for p in row)
            if placed is not None else
            ((index, cell) for row in rows[header_count:] for index, cell in enumerate(row))
        )
        labels = [
            cell["value"] for index, cell in data_cells if cell["value"] and (
                cell["row_header"] is True or cell["row_header"] is None and header_col and index == 0
            )
        ]
        if labels:
            lines.append("行标题：" + " / ".join(labels)[:1200])
        substantive |= any(headers) or bool(labels)
    return MetadataPiece("table" if substantive else "table_label", "\n".join(line for line in lines if line))


def _cell(text, *, rowspan=1, colspan=1, row_header=False):
    return {
        "value": text,
        "rowspan": int(1 if rowspan is None else rowspan),
        "colspan": int(1 if colspan is None else colspan),
        "row_header": row_header,
    }


class _ArticleHTML(HTMLParser):
    """Collect only prose, code and parsed tables; attributes are never copied to output."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pieces = []
        self.buffer = []
        self.drop = []
        self.heading = 0
        self.pre = False
        self.language = ""
        self.table_depth = 0
        self.bad_table = False
        self.rows = []
        self.row = None
        self.current_cell = None
        self.caption = ""
        self.in_caption = False
        self.header_count = 0
        self.in_thead = False
        self.ordered_lists = []
        self.list_item_prefixes = []
        self.link_offsets = []
        self.quote_start = []

    def _flush(self):
        raw = "".join(self.buffer)
        self.buffer.clear()
        if self.pre:
            piece = _code(raw, language=self.language)
            if piece:
                self.pieces.append(piece)
            return
        text = _clean(raw)
        if not text:
            return
        if self.heading:
            level = self.heading
            self.pieces.append(MetadataPiece("heading", f"{'#' * level} {text}", level))
            return
        # Markdown parsers turn a mismatched header/separator into a paragraph.
        # Don't send details of visibly table-shaped but unparseable input.
        lines = [line for line in text.splitlines() if line.strip()]
        if (len(lines) > 1 and "|" in lines[0] and "|" in lines[1]
                and _PIPE_DELIMITER.fullmatch(lines[1])):
            return
        if self.list_item_prefixes:
            text = self.list_item_prefixes[-1] + text
            self.list_item_prefixes[-1] = ""
        self.pieces.append(MetadataPiece("text", text))

    def handle_data(self, data):
        if not self.drop and (not self.table_depth or self.current_cell is not None or self.in_caption):
            self.buffer.append(data)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.drop:
            if tag in _MEDIA_TAGS:
                self.drop.append(tag)
            return
        if tag in _MEDIA_TAGS:
            self.drop.append(tag)
            return
        if tag in _VOID_TAGS and tag not in {"br", "hr"}:
            return
        if tag == "a":
            self.link_offsets.append(len(self.buffer))
            return
        if tag == "table":
            if self.table_depth:
                self.bad_table = True
            else:
                self._flush()
                self.rows, self.row, self.current_cell = [], None, None
                self.caption, self.header_count = "", 0
                self.bad_table = self.in_thead = self.in_caption = False
            self.table_depth += 1
            return
        if self.table_depth:
            if self.table_depth > 1:
                return
            if tag == "tr":
                self.bad_table |= self.row is not None
                self.row = []
            elif tag in {"td", "th"}:
                self.bad_table |= self.row is None or self.current_cell is not None
                scope = attrs.get("scope")
                self.current_cell = (tag, attrs.get("rowspan", 1), attrs.get("colspan", 1),
                                     tag == "th" and scope in {"row", "rowgroup"})
                self.buffer.clear()
            elif tag == "caption":
                self.in_caption = True
                self.buffer.clear()
            elif tag == "thead":
                self.in_thead = True
            elif tag in _BREAK_TAGS or tag == "br":
                self.handle_data(" ")
            return
        if self.pre:
            if tag == "code":
                for name in (attrs.get("class") or "").split():
                    if name.startswith("language-"):
                        self.language = name.removeprefix("language-")
                        break
            return
        if tag == "br":
            self.buffer.append("\n")
        elif tag == "pre":
            self._flush()
            self.pre, self.language = True, ""
        elif tag in _BREAK_TAGS or (len(tag) == 2 and tag[0] == "h" and tag[1] in "123456"):
            self._flush()
            if len(tag) == 2 and tag[0] == "h" and tag[1] in "123456":
                self.heading = int(tag[1])
            if tag in {"ol", "ul"}:
                self.ordered_lists.append(tag == "ol")
            elif tag == "li":
                self.list_item_prefixes.append("1. " if self.ordered_lists and self.ordered_lists[-1] else "- ")
            elif tag == "blockquote":
                self.quote_start.append(len(self.pieces))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.drop:
            if tag == self.drop[-1]:
                self.drop.pop()
            return
        if tag == "a" and self.link_offsets:
            offset = self.link_offsets.pop()
            label = "".join(self.buffer[offset:]).strip()
            if _URL_LABEL.fullmatch(label):
                del self.buffer[offset:]
            return
        if self.table_depth:
            if tag == "table":
                self.table_depth -= 1
                if not self.table_depth:
                    if not self.bad_table and self.row is None and self.current_cell is None:
                        piece = _table(self.caption, self.rows, self.header_count)
                        if piece:
                            self.pieces.append(piece)
                    self.buffer.clear()
            elif self.table_depth == 1:
                if tag in {"td", "th"} and self.current_cell and self.row is not None:
                    cell_tag, rowspan, colspan, row_header = self.current_cell
                    self.bad_table |= cell_tag != tag
                    try:
                        cell = _cell(" ".join(_clean("".join(self.buffer)).split()),
                                     rowspan=rowspan, colspan=colspan, row_header=row_header)
                        self.row.append((tag, cell))
                    except (TypeError, ValueError):
                        self.bad_table = True
                    self.buffer.clear()
                    self.current_cell = None
                elif tag == "tr" and self.row is not None:
                    column_headers = self.row and all(t == "th" and not c["row_header"] for t, c in self.row)
                    if self.in_thead or (not self.rows and column_headers):
                        self.header_count += 1
                    self.rows.append([c for _, c in self.row])
                    self.row = None
                elif tag == "caption":
                    self.caption = " ".join(_clean("".join(self.buffer)).split())
                    self.buffer.clear()
                    self.in_caption = False
                elif tag == "thead":
                    self.in_thead = False
            return
        if tag == "pre" and self.pre:
            self._flush()
            self.pre = False
        elif self.pre:
            return
        elif self.heading and tag == f"h{self.heading}":
            self._flush()
            self.heading = 0
        elif tag in _BREAK_TAGS:
            self._flush()
            if tag in {"ol", "ul"} and self.ordered_lists:
                self.ordered_lists.pop()
            elif tag == "li" and self.list_item_prefixes:
                self.list_item_prefixes.pop()
            elif tag == "blockquote" and self.quote_start:
                start = self.quote_start.pop()
                quoted = self.pieces[start:]
                if quoted and quoted[0].text.startswith(("答案与解析", "正确答案", "参考答案")):
                    self.pieces[start:] = [MetadataPiece("supplement", "\n".join(p.text for p in quoted))]

    def finish(self):
        self.close()
        if not self.table_depth and not self.drop and not self.pre:
            self._flush()
        return self.pieces


def _parse_text(raw, *, markdown):
    if not isinstance(raw, str) or not raw.strip():
        return []
    # Remove complete objects before Markdown splits them into paragraphs.
    # Incomplete objects are handled after parsing so they cannot consume a fence delimiter.
    raw = _remove_json(raw, drop_invalid=False)
    parser = _ArticleHTML()
    if markdown:
        # Reuse the Markdown renderer only; the publication path also resolves media, which is forbidden here.
        parser.feed(render_markdown_to_html(raw))
        return parser.finish()
    parser.feed(raw)
    pieces = []
    # The normal Draftail projection is text with Markdown prefixes, not its raw JSON state.
    for piece in parser.finish():
        if piece.kind != "text":
            pieces.append(piece)
            continue
        # Draftail serializes each text block to a separate line even without
        # headings. Keep those boundaries so sampling can reach later prose.
        for line in piece.text.splitlines():
            match = _HEADING.fullmatch(line)
            if match:
                pieces.append(MetadataPiece("heading", line, len(match[1])))
            elif line.strip():
                pieces.append(MetadataPiece("text", line.strip()))
    return pieces


def clean_metadata_instruction(raw):
    """Author style hints are useful but must not become a second article input."""
    return " ".join(p.text for p in _parse_text(raw[:300], markdown=True) if p.kind == "text")


class _CompleteHTMLBlocks(HTMLParser):
    """Find a complete block outside containers that need their closing tag."""

    def __init__(self, source):
        super().__init__()
        self.source = source
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", source)]
        self.open_tags = []
        self.non_wrapper_depth = 0
        self.end = 0
        self.abandoned = False

    def handle_starttag(self, tag, attrs):
        if not self.abandoned and tag not in _VOID_TAGS:
            self.open_tags.append(tag)
            self.non_wrapper_depth += tag not in _HTML_CONTENT_WRAPPERS

    def handle_startendtag(self, tag, attrs):
        # Empty elements do not nest or provide a prose boundary.
        pass

    def handle_endtag(self, tag):
        if self.abandoned:
            return
        line, column = self.getpos()
        closing = _HTML_PLAIN_END_TAG.match(self.source, self.line_starts[line - 1] + column)
        if not closing or closing[1].lower() != tag:
            # HTMLParser tolerates malformed closing tags. Keep the prior cut:
            # a later boundary would still send this ambiguous fragment for reparsing.
            self.abandoned = True
            return
        if not self.open_tags or self.open_tags[-1] != tag:
            return
        self.open_tags.pop()
        self.non_wrapper_depth -= tag not in _HTML_CONTENT_WRAPPERS
        # The prose parser treats div/section/article only as separators,
        # unlike a table, code block, media element or answer quote.
        if not self.non_wrapper_depth and tag in _HTML_BLOCK_TAGS:
            self.end = closing.end()


def _truncate_raw_block(raw, *, max_chars, kind):
    head = raw[:max_chars]
    if kind in {"rich_text", "media_text"} and _HTML_MARKUP_START.search(head):
        # Draftail can serialize the entire body on one line. Do not close the
        # parser: it would process the unfinished tag/comment at the input cap.
        parser = _CompleteHTMLBlocks(head)
        parser.feed(head)
        return head[:parser.end]
    # Retain only complete lines in Markdown, code, and legacy plain text.
    return head.rpartition("\n")[0]


def _plain_cell(value):
    if not isinstance(value, str):
        return ""
    return " ".join(
        p.text for p in _parse_text(value, markdown=True) if p.kind in {"text", "heading"}
    )


def _standalone(value):
    raw = value.get("table_data")
    try:
        payload = json.loads(raw) if isinstance(raw, str) and len(raw) <= MAX_BLOCK_CHARS else raw
    except (ValueError, RecursionError):
        return None
    if isinstance(raw, str) and isinstance(payload, list):
        # The table renderer also accepts legacy JSON strings with top-level rows.
        rows = payload
    else:
        rows = payload.get("rows") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows or len(rows) > 2000:
        return None
    header_count = int(value.get("has_header_row") is True)
    rows_out = []
    chars = 0
    try:
        for row in rows:
            if not isinstance(row, list) or len(row) > 100:
                return None
            out = []
            for entry in row:
                cell = entry if isinstance(entry, dict) else {"value": entry}
                raw_cell = cell.get("value")
                chars += len(raw_cell) if isinstance(raw_cell, str) else 0
                if chars > MAX_BLOCK_CHARS:
                    return None
                out.append(_cell(
                    _plain_cell(raw_cell), rowspan=cell.get("rowspan", 1), colspan=cell.get("colspan", 1),
                    row_header=cell.get("header") if isinstance(cell.get("header"), bool) else None,
                ))
            rows_out.append(out)
    except (TypeError, ValueError, OverflowError):
        return None
    caption = _plain_cell(value.get("caption"))
    return _table(caption, rows_out, header_count,
                  header_col=value.get("has_header_col") is True, infer_header_span=True)


def extract_metadata_input(blocks, *, policy, raw_markdown=None):
    """Enforce raw and cleaned limits separately; raw_markdown is only for the import caller."""
    is_import = raw_markdown is not None
    if is_import:
        blocks = [{"type": "markdown", "value": raw_markdown}]
    elif not isinstance(blocks, list):
        blocks = []
    pieces = []
    counts = {}
    scanned = 0
    effective = 0
    total = 0
    incomplete = len(blocks) > MAX_RAW_BLOCKS
    for block in islice(blocks, MAX_RAW_BLOCKS):
        scanned += 1
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if not isinstance(kind, str) or kind not in policy:
            continue
        value = block.get("value")
        fields = policy[kind]
        if fields is not None:
            if not isinstance(value, dict):
                continue
            value = {name: value.get(name) for name in fields}
        if kind in {"rich_text", "markdown", "media_text", "code"}:
            field = {"media_text": "body", "code": "code"}.get(kind)
            raw = value.get(field) if field else value
            if not isinstance(raw, str):
                continue
            max_chars = MAX_INPUT_CHARS if is_import else MAX_BLOCK_CHARS
            if len(raw) > max_chars:
                incomplete = True
                raw = _truncate_raw_block(raw, max_chars=max_chars, kind=kind)
            if kind == "code":
                code_piece = _code(raw, title=value.get("title") or "", language=str(value.get("language") or ""))
                group = [code_piece] if code_piece else []
            else:
                group = _parse_text(raw, markdown=kind == "markdown")
        elif kind == "table":
            if any(isinstance(v, str) and len(v) > MAX_BLOCK_CHARS for v in value.values()):
                incomplete = True
                continue
            table_piece = _standalone(value)
            group = [table_piece] if table_piece else []
        else:
            continue
        if not group:
            continue
        if effective == MAX_EFFECTIVE_BLOCKS:
            incomplete = True
            break
        for i, piece in enumerate(group):
            size = len(piece.text) + len(piece.label) + 2
            if total + size > MAX_INPUT_CHARS:
                return MetadataInput(tuple(pieces), scanned, effective, counts, True)
            if i == 0:
                effective += 1
                counts[kind] = counts.get(kind, 0) + 1
            pieces.append(piece)
            total += size
    return MetadataInput(tuple(pieces), scanned, effective, counts, incomplete)
