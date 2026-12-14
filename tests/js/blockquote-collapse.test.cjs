"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const {
    LONG_QUOTE_CHAR_THRESHOLD,
    normalizeFirstLine,
    classifyBlockquote,
    isAnswerKind,
    buildSummaryTitle,
    getActionLabels,
} = require("../../myblog/apps/content_blocks/static/content_blocks/js/blockquote-collapse.js");

test("normalizeFirstLine strips surrounding whitespace and leading decorations", () => {
    assert.equal(normalizeFirstLine(" \t答案与解析　"), "答案与解析");
    assert.equal(normalizeFirstLine("\t> •  答案与解析  "), "答案与解析");
    assert.equal(normalizeFirstLine("\r\n　\r\n【答案与解析】\r\n选C"), "答案与解析");
});

const semanticLabels = {
    example: ["例题解析", "例题解答", "解题过程", "解题思路"],
    analysis: [
        "答案与解析", "答案及解析", "参考答案", "正确答案", "答案解析",
        "答案", "解析", "解答", "思路", "推导", "证明",
    ],
    intro: [
        "文章导读", "导读", "本章导读", "整理依据", "编写说明",
        "说明", "注意事项", "阅读提示", "前言", "承接第八章",
    ],
    supplement: [
        "知识补充", "补充知识", "知识拓展", "拓展阅读", "扩展阅读",
        "延伸阅读", "拓展", "扩展", "延伸", "补充",
    ],
};

for (const [kind, labels] of Object.entries(semanticLabels)) {
    test(`classifies every ${kind} heading with either an end-of-line or colon boundary`, () => {
        for (const label of labels) {
            for (const firstLine of [label, `${label}：正文`]) {
                assert.deepEqual(
                    classifyBlockquote(firstLine, firstLine.length),
                    { kind, collapsible: kind !== "intro" },
                    firstLine,
                );
            }
        }
    });
}

test("the leading heading wins over keywords in the body, with decorated and bracketed headings", () => {
    const cases = [
        [" \t> • 【例题解析】答案：选B　", { kind: "example", collapsible: true }],
        ["思路（等价推出）：这里是证明。", { kind: "analysis", collapsible: true }],
        ["  （补充知识）：解析见下一节。  ", { kind: "supplement", collapsible: true }],
        ["编写说明: 以下是例题解析。", { kind: "intro", collapsible: false }],
    ];

    for (const [firstLine, expected] of cases) {
        assert.deepEqual(
            classifyBlockquote(firstLine, firstLine.length),
            expected,
            firstLine,
        );
    }
});

test("ordinary prose starting with a lookalike is not an answer heading", () => {
    for (const firstLine of ["解析几何", "参考资料见下一节", "答案是否正确", "参考：见下一节"]) {
        assert.deepEqual(classifyBlockquote(firstLine, 599), { kind: "quote", collapsible: false }, firstLine);
        assert.deepEqual(classifyBlockquote(firstLine, 600), { kind: "quote", collapsible: true }, firstLine);
    }
});

test("ordinary quotes fold at exactly 600 characters", () => {
    assert.equal(LONG_QUOTE_CHAR_THRESHOLD, 600);
    assert.deepEqual(classifyBlockquote("普通引文", 599), { kind: "quote", collapsible: false });
    assert.deepEqual(classifyBlockquote("普通引文", 600), { kind: "quote", collapsible: true });
});

test("semantic headings take precedence over the ordinary quote length threshold", () => {
    for (const heading of ["承接第八章", "整理依据"]) {
        const prefix = `${heading}：`;
        const firstLine = prefix + "文".repeat(900 - prefix.length);
        assert.deepEqual(classifyBlockquote(firstLine, 900), { kind: "intro", collapsible: false }, heading);
    }
    assert.deepEqual(classifyBlockquote("答案与解析", 10), { kind: "analysis", collapsible: true });
});

test("answer and example summaries never copy spoilers from the first line", () => {
    const analysisTitle = buildSummaryTitle("analysis", "正确答案：C");
    const exampleTitle = buildSummaryTitle("example", "例题解析：选B");
    assert.equal(analysisTitle, "答案与解析");
    assert.doesNotMatch(analysisTitle, /C/);
    assert.equal(exampleTitle, "例题解析");
    assert.doesNotMatch(exampleTitle, /B/);
    assert.equal(buildSummaryTitle("supplement", "拓展阅读：附注"), "知识补充");
});

test("ordinary quote summaries retain short titles and truncate to 48 characters including the ellipsis", () => {
    const title48 = "文".repeat(48);
    assert.equal(buildSummaryTitle("quote", "普通引文"), "普通引文");
    assert.equal(buildSummaryTitle("quote", title48), title48);
    assert.equal(buildSummaryTitle("quote", title48 + "末"), "文".repeat(47) + "…");
});

test("only analysis and example are answer kinds", () => {
    assert.equal(isAnswerKind("analysis"), true);
    assert.equal(isAnswerKind("example"), true);
    for (const kind of ["intro", "supplement", "quote"]) {
        assert.equal(isAnswerKind(kind), false, kind);
    }
});

test("each collapsible kind has its own accessible action labels", () => {
    const labels = {
        analysis: { expand: "查看答案与解析", collapse: "收起解析" },
        example: { expand: "查看解题过程", collapse: "收起解析" },
        supplement: { expand: "查看补充知识", collapse: "收起" },
        quote: { expand: "展开全文", collapse: "收起" },
    };
    for (const [kind, expected] of Object.entries(labels)) {
        assert.deepEqual(getActionLabels(kind), expected, kind);
    }
});
