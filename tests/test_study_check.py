from unittest import TestCase


class StudyMarkdownTests(TestCase):
    def findings(self, markdown):
        from content_ai.study_check import inspect_study_markdown

        result = inspect_study_markdown(markdown)
        return [
            (item.category, item.severity(has_answer_evidence=result.has_answer_evidence), item.line)
            for item in result.findings
        ]

    def test_independent_question_boundaries_and_explicit_exemptions(self):
        markdown = (
            "\r\n\r\n**习题** 1\r\n\r\n**例题 2**\r\n\r\n> **答案与解析**\r\n>\r\n> 正文"
            "\r\n\r\n**习题 3**\r\n\r\n## 小结\r\n\r\n**例题** 4\r\n\r\n---"
            "\r\n\r\n**习题** 5（开放题）\r\n\r\n**例题 6** 本题无答案"
            "\r\n\r\n**例题 7**\r\n答案未提供\r\n\r\n**习题** 8"
        )
        self.assertEqual(self.findings(markdown), [
            ("study_missing_answer", "warning", line) for line in (3, 11, 15, 26)
        ])

    def test_questions_only_and_technical_quotes_do_not_create_answer_evidence(self):
        for title in ("思路", "推导", "证明", "知识补充"):
            with self.subTest(title=title):
                quote = f"> **{title}：这是技术笔记**"
                self.assertEqual(self.findings("普通技术文章\n\n" + quote), [])
                self.assertEqual(self.findings("**习题** 1\n\n" + quote), [
                    ("study_missing_answer", "suggestion", 1),
                ])
                self.assertEqual(self.findings("**习题** 1\n\n" + quote + "\n\n> **答案与解析**"), [])

    def test_bold_number_boundary_is_kept_when_followed_by_unspaced_chinese_text(self):
        self.assertEqual(self.findings("**习题 1**根据材料作答。"), [
            ("study_missing_answer", "suggestion", 1),
        ])

    def test_answer_first_line_detects_spoilers_and_compatible_titles(self):
        for first_line, severity in (
            ("**答案与解析**", None),
            ("**正确答案：B**", "warning"),
            ("**答案与解析：B**", "warning"),
            ("**答案与解析** 本题选 C", "warning"),
            ("**答案与解析**本题选 C", "warning"),
            ("**参考答案**", "suggestion"),
            ("**例题解析**", "suggestion"),
            ("**答案及解析**", "suggestion"),
            ("**解题过程**", "suggestion"),
            ("💡 **参考答案**", "suggestion"),
            ("答案与解析", "suggestion"),
        ):
            with self.subTest(first_line=first_line):
                quote = f">\n> {first_line}\n> 实际答案另起一行"
                self.assertEqual(self.findings("**例题** 2\n\n" + quote), [
                    ("study_answer_first_line", severity, 4),
                ] if severity else [])
                self.assertEqual(self.findings(quote), [])

    def test_only_real_single_question_headings_are_flagged(self):
        self.assertEqual(self.findings(
            "## 习题 1\n\n### 例题 2\n\n#### 习题 3：根据材料选择\n\n"
            "## 第一章 习题与解析\n\n## 习题汇总\n\n### 例题分析方法\n\n"
            "## 习题 1 至 10\n\n## 习题 1—10 汇总\n\n## 习题 1、2 汇总\n\n"
            "## 习题 1 汇总\n\n例题 4\n=======\n\n"
            "**习题** 1 至 10\n\n> **正确答案：B**"
        ), [("study_question_heading", "warning", line) for line in (1, 3, 5, 21)])

    def test_material_and_parent_question_pairing_does_not_require_consecutive_numbers(self):
        for head in ("**阅读材料**", "**阅读材料一**", "**习题** 1", "**习题 1**\n\n**阅读材料一**"):
            with self.subTest(head=head):
                self.assertEqual(self.findings(
                    f"{head}\n材料正文。\n\n**（1）** 问题\n\n> **答案与解析**\n\n"
                    "**（4）** 问题\n\n> **答案与解析**"
                ), [])

    def test_missing_material_answers_are_reported_at_next_subquestion_section_or_end(self):
        for tail in ("**（2）** 第二问\n\n> **答案与解析**", "## 下一节", ""):
            with self.subTest(tail=tail):
                self.assertEqual(self.findings("**阅读材料一**\n\n**（1）** 首问\n\n" + tail), [
                    ("study_material_pairing", "warning", 3),
                ])
        self.assertEqual(self.findings("**习题** 1\n\n**（1）** 首问"), [
            ("study_material_pairing", "warning", 3),
        ])

    def test_material_heading_alone_does_not_exempt_an_unanswered_parent_question(self):
        self.assertEqual(self.findings("**习题** 1\n\n**阅读材料一**\n\n材料正文。"), [
            ("study_missing_answer", "suggestion", 1),
        ])
        self.assertEqual(self.findings("**习题** 1\n\n**阅读材料一**\n\n> **答案与解析**"), [
            ("study_material_pairing", "warning", 5),
        ])

    def test_extra_answer_before_or_after_subquestion(self):
        self.assertEqual(self.findings(
            "**阅读材料**\n\n> **答案与解析**\n\n**（1）** 问题\n\n"
            "> **答案与解析**\n\n> **参考答案**"
        ), [("study_material_pairing", "warning", line) for line in (3, 9)])

    def test_only_continuous_orphan_subquestion_and_answer_trigger_material_suggestion(self):
        self.assertEqual(self.findings("**（1）** 计算\n\n> **答案与解析**"), [
            ("study_material_pairing", "suggestion", 1),
        ])
        for markdown in (
            "**（1）** 安装\n\n**（2）** 配置\n\n> **思路**",
            "**（1）** 安装\n\n> **解析**",
            "**（1）** 安装\n\n普通无关段落\n\n> **参考答案**",
            "**阅读材料** 只是背景介绍。",
            "**习题** 1\n\n> **答案与解析**\n\n**（1）** 正常技术步骤",
        ):
            with self.subTest(markdown=markdown):
                self.assertEqual(self.findings(markdown), [])

    def test_non_prose_tokens_cannot_create_questions_or_answers(self):
        for sample in (
            "````markdown\n```text\n**习题** 1\n```\n## 习题 2\n````",
            "~~~markdown\n**习题** 1\n> **答案与解析**\n~~~",
            "~~~markdown\n## 习题 1\n\n**习题** 2",
            "```\n## 习题 1\n\n**习题** 2",
            "    **习题** 1\n\n    ## 习题 2",
            "`**习题** 1`\n\n- **习题** 2\n\n> ## 习题 3",
            "## `习题 1`\n\n\\**习题** 1",
        ):
            with self.subTest(sample=sample):
                self.assertEqual(self.findings(sample), [])

        for answer in (
            "> `**正确答案：B**`",
            "> ```python\n> **正确答案：B**\n> ```",
            "> > **正确答案：B**",
            ">     **正确答案：B**",
        ):
            with self.subTest(answer=answer):
                self.assertEqual(self.findings("**习题** 1\n\n" + answer), [
                    ("study_missing_answer", "suggestion", 1),
                ])

    def test_inline_code_does_not_supply_an_exemption_or_join_separated_words(self):
        for prose in ("`本题无答案`", "无`本题`答案", "答案\n未提供"):
            with self.subTest(prose=prose):
                self.assertEqual(self.findings("**习题** 1\n\n" + prose), [
                    ("study_missing_answer", "suggestion", 1),
                ])
