"""学习材料专项体检：仅从单个 Markdown 积木的原始结构提取问题。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from content_blocks.rendering.markdown_engine import parse_markdown_tokens

_QUESTION = re.compile(r"^(习题|例题)\s*[0-9]+(?=$|[\s:：、.．)）])")
_QUESTION_RANGE = re.compile(r"^[\s.．、]*(?:至|到|及|与|和|[-－–—~～、,，])\s*(?:第\s*)?[0-9]+")
_QUESTION_COLLECTION = re.compile(r"^[\s:：、.．—–\-（(]*(?:汇总|合集|选编|总览|目录|汇编)")
_MATERIAL = re.compile(r"^阅读材料(?:\s*(?:[0-9]+|[一二三四五六七八九十]+|[（(][一二三四五六七八九十0-9]+[）)]))?[：:、.．]?$")
_SUBQUESTION = re.compile(r"^[（(]\s*[0-9]+\s*[）)]")
_NO_ANSWER = re.compile(r"无答案|答案未提供|开放题")
# 与前台学习模式的答案前缀保持一致；不纳入独立的「思路／推导／证明」。
_ANSWER = re.compile(
    r"^(答案与解析|答案及解析|参考答案|正确答案|答案解析|答案|解析|解答|例题解析|例题解答|解题过程|解题思路)"
    r"(?=$|[\s:：（(【\[】\]）)」』])"
)
_ANSWER_DECORATION = re.compile(r"^[\s#>•·►▸▪▫●○◆◇★☆【\[（(「『—–\-\ufe0f\u2600-\u27bf\U0001f000-\U0001faff]+")
_AMBIGUOUS_ANSWER_LABELS = {"解析", "解答", "解题思路"}
_CANONICAL_ANSWER = "答案与解析"
_NON_PROSE_INLINE = {"code_inline", "image", "html_inline"}


@dataclass(frozen=True)
class StudyFinding:
    category: str
    line: int
    snippet: str
    title: str
    detail: str
    level: str = "warning"

    def severity(self, *, has_answer_evidence: bool) -> str:
        if self.category == "study_missing_answer" and not has_answer_evidence:
            return "suggestion"
        return self.level


@dataclass(frozen=True)
class StudyInspection:
    findings: tuple[StudyFinding, ...]
    has_answer_evidence: bool


@dataclass
class _Stem:
    line: int
    snippet: str
    exempt: bool = False
    answered: bool = False


def _first_line(inline) -> tuple[str, str]:
    """返回首行可见文字及开头粗体；以占位符隔离行内代码而不是让两边文字拼接。"""
    text: list[str] = []
    strong: list[str] = []
    leading_strong = False
    seen_content = False
    for child in inline.children or ():
        if child.type in {"softbreak", "hardbreak"}:
            break
        if child.type == "strong_open" and not seen_content:
            leading_strong = True
        elif child.type == "strong_close" and leading_strong:
            leading_strong = False
        elif child.type == "text" or child.type in _NON_PROSE_INLINE:
            part = child.content if child.type == "text" else "\ufffc"
            text.append(part)
            seen_content = seen_content or bool(part.strip())
            if leading_strong:
                strong.append(part)
    return "".join(text).strip(), "".join(strong).strip()


def _question_label(text: str) -> str:
    match = _QUESTION.match(text)
    if not match:
        return ""
    rest = text[match.end():]
    if _QUESTION_RANGE.match(rest) or _QUESTION_COLLECTION.match(rest):
        return ""
    return match.group()


def _explicitly_unanswered(inline) -> bool:
    prose = "".join(
        part.content if part.type == "text" else
        " " if part.type in _NON_PROSE_INLINE or part.type in {"softbreak", "hardbreak"} else ""
        for part in inline.children or ()
    )
    return bool(_NO_ANSWER.search(prose))


def inspect_study_markdown(markdown: str) -> StudyInspection:
    """按顶层块配对，使用解析器的 0-based 源码映射生成 1-based 行号。"""
    tokens = parse_markdown_tokens(markdown)
    findings: list[StudyFinding] = []
    question: _Stem | None = None
    subquestion: _Stem | None = None
    orphan: _Stem | None = None
    in_group = False  # 材料头或尚未单独配对的父题开启题组
    in_material = False
    has_answer_evidence = False

    def add(category, line, snippet, title, detail, *, level="warning"):
        findings.append(StudyFinding(category, line, snippet, title, detail, level))

    def finish_subquestion():
        if subquestion and not (subquestion.answered or subquestion.exempt):
            add("study_material_pairing", subquestion.line, subquestion.snippet, "材料小题未找到答案块",
                "请核对这一小题是否有自己的答案引用块。")

    def finish_group():
        finish_subquestion()
        if question and not question.exempt:
            add("study_missing_answer", question.line, question.snippet, "题干未找到对应答案块",
                "请核对这一题是否需要答案；有答案时在本积木内添加独立的答案引用块。")

    for index, token in enumerate(tokens):
        if token.level != 0 or token.map is None:
            continue
        line = token.map[0] + 1
        previous_orphan, orphan = orphan, None  # 无题组时仅接受紧邻的答案引用。

        if token.type in {"heading_open", "hr"}:
            finish_group()
            question = subquestion = None
            in_group = in_material = False
            if token.type == "heading_open":
                text, _ = _first_line(tokens[index + 1])
                if label := _question_label(text):
                    add("study_question_heading", line, label, "单题用了章节标题",
                        "请用正文粗体标记题号，章节标题留给目录。")
            continue

        if token.type == "paragraph_open":
            inline = tokens[index + 1]
            text, strong = _first_line(inline)
            if strong in {"习题", "例题"}:
                question_label = strong if _question_label(text) else ""
            elif strong and text.startswith(strong):
                # 题号整体加粗时，粗体边界也允许题号紧跟中文题干。
                question_label = _question_label(strong) and _question_label(strong + " " + text[len(strong):])
            else:
                question_label = ""
            if question_label:
                finish_group()
                question = _Stem(line, question_label, _explicitly_unanswered(inline))
                subquestion = None
                in_group, in_material = True, False
            elif _MATERIAL.fullmatch(strong):
                finish_subquestion()
                subquestion = None
                in_group = in_material = True
            elif match := _SUBQUESTION.match(strong):
                stem = _Stem(line, match.group(), _explicitly_unanswered(inline))
                if in_group:
                    finish_subquestion()
                    question, subquestion = None, stem
                else:
                    orphan = stem
            elif stem := subquestion or question:
                if _explicitly_unanswered(inline):
                    stem.exempt = True
            continue

        if token.type != "blockquote_open":
            continue
        first = tokens[index + 1]
        # 不从嵌套引用、围栏、缩进代码或列表中找看似答案的文本。
        if first.type not in {"paragraph_open", "heading_open"}:
            continue
        line = first.map[0] + 1
        text, strong = _first_line(tokens[index + 2])
        normalized = _ANSWER_DECORATION.sub("", text)
        # 紧跟粗体的剧透文字可能没有空格，粗体节点本身已给出答案标题边界。
        match = _ANSWER.match(normalized) or (_ANSWER.match(strong) if normalized.startswith(strong) else None)
        if not match:
            continue
        label = match[1]
        explicit = label not in _AMBIGUOUS_ANSWER_LABELS
        if explicit or subquestion or question or in_material:
            has_answer_evidence = True
        if subquestion and subquestion.answered:
            add("study_material_pairing", line, label, "同一小题有多余答案块",
                "这一小题已有答案块，请核对多出的引用是否应归入另一小题。")
        elif in_material and subquestion is None:
            question = None  # 已由更具体的材料配对规则指出问题，不再报父题缺答案。
            add("study_material_pairing", line, label, "材料下未找到对应小题",
                "阅读材料后直接出现答案块，请核对是否缺少对应小题。")
        elif subquestion or question:
            if subquestion:
                subquestion.answered = True
            else:
                question = None
                in_group = False
            suffix = normalized[match.end():].strip(" \t:：()（）【】[]「」『』")
            if suffix:
                add("study_answer_first_line", line, label, "答案首行可能剧透",
                    "首行只写「答案与解析」，把正确答案和解析移到后续引用行。")
            elif text != _CANONICAL_ANSWER or strong != _CANONICAL_ANSWER or first.type != "paragraph_open":
                add("study_answer_first_line", line, label, "建议统一答案首行",
                    "请将引用块首行统一为「> **答案与解析**」。", level="suggestion")
        elif previous_orphan and explicit:
            add("study_material_pairing", previous_orphan.line, previous_orphan.snippet, "请核对材料题组的开头",
                "小题紧接答案块，但前面没有阅读材料或父题，请核对是否需要补充。", level="suggestion")

    finish_group()
    return StudyInspection(tuple(sorted(findings, key=lambda item: item.line)), has_answer_evidence)
