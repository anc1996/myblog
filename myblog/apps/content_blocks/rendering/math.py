"""
LaTeX 数学公式保护与安全渲染转换。

功能特性：
1. 在 Markdown 正式渲染前，提前提取并保护数学公式；
2. 严格区分代码块与公式：跳过 fenced code、fenced mermaid 和行内反引号代码 `...`；
3. 区分货币与行内公式：避免误匹配 $100、$100 - $200 等价格文本；
4. 分层安全：公式源码经 html.escape 转义存入 data-tex 与 textContent，前台由 KaTeX 渲染；
5. HTML5 内容模型合规：避免在 <p> 内产生非法 <div> 嵌套，表格单元格内使用 block 级 span。
"""

import html
import re
from collections.abc import Iterator
from typing import Any

from .markdown_engine import _MD_WITH_HTML

# 块级公式：$$...$$ 或 \[...\]
# 不从更长的 $ 串中截取定界符，也不让空匹配吞掉下一个公式的开头。
_BLOCK_MATH_DOLLAR_RE = re.compile(
    r"(?<![\\$])\$\$(?!\$|\s*\$\$(?=[^\s$]))(.+?)(?<![\\$])\$\$(?!\$)", re.DOTALL
)
_BLOCK_MATH_BRACKET_RE = re.compile(r"(?<!\\)\\\[(.+?)(?<!\\)\\\]", re.DOTALL)

# 行内公式：\(...\)
_INLINE_MATH_PAREN_RE = re.compile(r"(?<!\\)\\\((.+?)(?<!\\)\\\)", re.DOTALL)

# 行内公式：$...$
# 规则：
# 1. 前面不能是反斜杠或另一个 $
# 2. 开头 $ 后面紧接非空白字符且不能是 $
# 3. 结尾 $ 前面紧接非空白字符且不能是反斜杠
# 4. 结尾 $ 后面不能紧接数字（避免 $100 误判）或另一个 $
# 5. 内部不能包含换行符（行内公式不能跨行）
_INLINE_MATH_DOLLAR_RE = re.compile(
    r"(?<![\\\$])\$(?!\$)(?!\s)([^\$\n]+?)(?<!\s)(?<!\\)\$(?![$0-9])"
)
_CURRENCY_RE = re.compile(r"\d+(?:\.\d+)?(?:\s*[-~至到]\s*\d+(?:\.\d+)?)?")
_LINE_END_RE = re.compile(r"\r\n?|\n")
_STANDALONE_DOLLAR_LINE_RE = re.compile(r" {0,3}\$\$[ \t]*\r?")


def _markdown_code_ranges(text: str, nonce: str) -> Iterator[tuple[int, int, bool]]:
    """返回原文中的代码区间，第三项标明是否由 Markdown 缩进产生。"""
    # 用同一个 Markdown 引擎判定块，支持引用/列表内的围栏、不同围栏长度及未闭合围栏。
    # 只做块解析拿行号，实际输出仍使用原始文本（包括换行符）。
    lines = [0, *(m.end() for m in _LINE_END_RE.finditer(text)), len(text)]
    normalized = _LINE_END_RE.sub("\n", text)
    tokens = []
    _MD_WITH_HTML.block.parse(normalized, _MD_WITH_HTML, {}, tokens)
    inline_or_html_code = re.compile(
        r"<(?P<tag>pre|code)\b[^>]*>.*?</(?P=tag)\s*>"
        r"|(?<![\\`])(?:\\\\)*(?:\\`)?(?P<ticks>`+)(?!`)"
        r"(?:(?!\n[ \t]*\r?\n).)*?(?<!`)(?P=ticks)(?!`)"
        # 这些调用方在数学预处理前就已经提取了代码或 Mermaid。
        rf"|CB(?:TBLCODE|MERMAID)_{re.escape(nonce)}_\d+_X",
        re.DOTALL | re.IGNORECASE,
    )
    cursor = 0
    for token in tokens:
        if token.type not in {"fence", "code_block", "inline"} or token.map is None:
            continue
        start, end = (lines[i] for i in token.map)
        if start < cursor:  # 表格同一行的多个单元格共享行号。
            continue
        yield from ((*m.span(), False) for m in inline_or_html_code.finditer(text, cursor, start))
        if token.type == "inline":
            # 行内代码不能用其他段落或标题里的反引号闭合。
            yield from ((*m.span(), False) for m in inline_or_html_code.finditer(text, start, end))
        else:
            yield start, end, token.type == "code_block"
        cursor = end
    yield from ((*m.span(), False) for m in inline_or_html_code.finditer(text, cursor))


def _code_ranges(text: str, nonce: str) -> Iterator[tuple[int, int]]:
    """只给独占行 $$ 内的 TeX 缩进例外，公式不能跨越其他代码区间。"""
    indented = []
    prose_start = 0

    def delimiter_on_own_line(pos: int) -> bool:
        line_start = text.rfind("\n", 0, pos) + 1
        line_end = text.find("\n", pos)
        if line_end == -1:
            line_end = len(text)
        return _STANDALONE_DOLLAR_LINE_RE.fullmatch(text, line_start, line_end) is not None

    def indented_outside_math(prose_end: int) -> Iterator[tuple[int, int]]:
        if not indented:
            return
        # 空行之后的缩进可能被 Markdown 判为代码，但成对的独占行 $$ 明确指定了公式体。
        # 在两个真实代码区间之间，按正式提取公式时的同一规则配对。
        bodies = (
            m.span(1)
            for m in _BLOCK_MATH_DOLLAR_RE.finditer(text, prose_start, prose_end)
            if delimiter_on_own_line(m.start()) and delimiter_on_own_line(m.end() - 2)
        )
        body = next(bodies, None)
        for start, end in indented:
            while body and body[1] < end:
                body = next(bodies, None)
            if not body or start < body[0]:
                yield start, end

    for start, end, is_indented in _markdown_code_ranges(text, nonce):
        if is_indented:
            indented.append((start, end))
        else:
            yield from indented_outside_math(start)
            yield start, end
            indented.clear()
            prose_start = end
    yield from indented_outside_math(len(text))


def protect_math_in_markdown(text: str, nonce: str) -> tuple[str, list[dict[str, Any]]]:
    """
    扫描 Markdown 文本，保护代码块并提取数学公式，返回替换后的文本与公式元数据列表。
    """
    if not text:
        return "", []
    if "$" not in text and "\\(" not in text and "\\[" not in text:
        return text, []
    math_items: list[dict[str, Any]] = []
    patterns = (
        (_BLOCK_MATH_DOLLAR_RE, True),
        (_BLOCK_MATH_BRACKET_RE, True),
        (_INLINE_MATH_PAREN_RE, False),
        (_INLINE_MATH_DOLLAR_RE, False),
    )

    def protect_prose(start: int, end: int) -> str:
        prose = text[start:end]
        code_before = start > 0 and text[start - 1] not in "\r\n"
        code_after = end < len(text) and text[end] not in "\r\n"
        for pattern, is_display in patterns:
            def stash(match: re.Match) -> str:
                tex = match.group(1).strip()
                if not tex or (pattern is _INLINE_MATH_DOLLAR_RE and _CURRENCY_RE.fullmatch(tex)):
                    return match.group(0)
                token = f"CBMATH_{nonce}_{len(math_items)}_X"
                math_items.append({"tex": tex, "is_display": is_display, "token": token})
                if is_display:
                    # 同行还有正文、表格管道或被跳过的代码时，不插入空行断开 Markdown。
                    first = prose.rfind("\n", 0, match.start()) + 1
                    last = prose.find("\n", match.end())
                    if not (
                        prose[first:match.start()].strip()
                        or prose[match.end():last if last != -1 else len(prose)].strip()
                        or (first == 0 and code_before)
                        or (last == -1 and code_after)
                    ):
                        return f"\n\n{token}\n\n"
                return token

            prose = pattern.sub(stash, prose)
        return prose

    parts = []
    cursor = 0
    for start, end in _code_ranges(text, nonce):
        parts.extend((protect_prose(cursor, start), text[start:end]))
        cursor = end
    parts.append(protect_prose(cursor, len(text)))
    return "".join(parts), math_items


def restore_math_in_html(html_str: str, math_items: list[dict[str, Any]]) -> str:
    """
    将占位令牌还原为标准的安全 KaTeX 数学容器。
    严格防范 <p><div> 嵌套：段落内的块公式使用 <p> 替换，其余位置使用合法容器。
    """
    if not html_str or not math_items:
        return html_str

    res = html_str
    for item in math_items:
        token = item["token"]
        tex = item["tex"]
        is_display = item["is_display"]
        safe_tex = html.escape(tex)

        if is_display:
            # 若被 Markdown 外层自动套了 <p>，整段替换为 <div>
            block_html = (
                f'<div class="cb-math cb-math-block" data-cb-math="display" '
                f'data-tex="{safe_tex}">$${safe_tex}$$</div>'
            )
            p_pattern = re.compile(r"<p>\s*" + re.escape(token) + r"\s*</p>")
            if p_pattern.search(res):
                res = p_pattern.sub(lambda _: block_html, res)
            else:
                # 行内或表格单元格内出现的块公式，使用 display 模式的 <span>，避免破坏标签模型
                inline_display_html = (
                    f'<span class="cb-math cb-math-display" data-cb-math="display" '
                    f'data-tex="{safe_tex}">$${safe_tex}$$</span>'
                )
                res = res.replace(token, inline_display_html)
        else:
            inline_html = (
                f'<span class="cb-math cb-math-inline" data-cb-math="inline" '
                f'data-tex="{safe_tex}">${safe_tex}$</span>'
            )
            res = res.replace(token, inline_html)

    return res


def render_inline_math(text: str) -> str:
    """
    用于表格标量/文本单元格渲染时的轻量公式解析。
    将文本进行 html.escape 转义，同时将 LaTeX 公式解析为 KaTeX 容器。
    """
    if not text or ("$" not in text and "\\(" not in text and "\\[" not in text):
        return html.escape(text) if text else ""

    # 先提取块级与行内公式
    token_nonce = "TBL"
    protected, items = protect_math_in_markdown(text, token_nonce)
    # 转义普通文本
    escaped = html.escape(protected)
    # 还原公式
    return restore_math_in_html(escaped, items)


def render_math_in_html(html_str: str) -> str:
    """
    对已完成安全净化的 HTML 片段进行公式解析，保留已有的安全 HTML 标签不被二次转义。
    """
    if not html_str or ("$" not in html_str and "\\(" not in html_str and "\\[" not in html_str):
        return html_str

    token_nonce = "HTMLMATH"
    protected, items = protect_math_in_markdown(html_str, token_nonce)
    return restore_math_in_html(protected, items)
