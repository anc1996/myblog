"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");
const {
    LONG_QUOTE_CHAR_THRESHOLD,
    normalizeFirstLine,
    classifyBlockquote,
    isAnswerKind,
    buildSummaryTitle,
    getActionLabels,
    isWrapperExpanded,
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

function createMiniDom() {
    function createClassList(el) {
        const set = new Set();
        return {
            add(...names) { names.forEach((n) => n && set.add(n)); },
            remove(...names) { names.forEach((n) => set.delete(n)); },
            contains(n) { return set.has(n); },
            toggle(n, force) {
                if (force === undefined) {
                    if (set.has(n)) { set.delete(n); return false; }
                    set.add(n); return true;
                }
                if (force) { set.add(n); return true; }
                set.delete(n); return false;
            },
            toArray() { return Array.from(set); },
        };
    }

    class MiniNode {
        constructor(nodeType, tagName = "") {
            this.nodeType = nodeType;
            this.tagName = tagName.toUpperCase();
            this.childNodes = [];
            this.parentNode = null;
            this.attrs = new Map();
            this.listeners = new Map();
            this.classList = createClassList(this);
            this._id = "";
            this._text = "";
            this._innerHTML = "";
        }
        get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
        get id() { return this._id; }
        set id(v) { this._id = String(v); this.attrs.set("id", this._id); }
        get className() { return this.classList.toArray().join(" "); }
        set className(v) {
            this.classList = createClassList(this);
            String(v || "").split(/\s+/).filter(Boolean).forEach((c) => this.classList.add(c));
        }
        get textContent() {
            if (this.nodeType === 3) return this._text;
            if (this.childNodes.length === 0) return this._text;
            return this.childNodes.map((c) => c.textContent).join("");
        }
        set textContent(v) {
            this.childNodes = [];
            this._text = String(v == null ? "" : v);
        }
        get innerHTML() { return this._innerHTML; }
        set innerHTML(v) {
            this._innerHTML = String(v == null ? "" : v);
            if (this._innerHTML.includes("cb-bq-toggle-label")) {
                const span = createElement("span");
                span.className = "cb-bq-toggle-label";
                this.childNodes = [span];
                span.parentNode = this;
            }
        }
        setAttribute(k, v) {
            const val = String(v);
            this.attrs.set(k, val);
            if (k === "id") this._id = val;
        }
        getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
        appendChild(child) {
            if (child.parentNode) child.parentNode.removeChild(child);
            child.parentNode = this;
            this.childNodes.push(child);
            return child;
        }
        removeChild(child) {
            const idx = this.childNodes.indexOf(child);
            if (idx !== -1) {
                this.childNodes.splice(idx, 1);
                child.parentNode = null;
            }
            return child;
        }
        insertBefore(newChild, refChild) {
            if (newChild.parentNode) newChild.parentNode.removeChild(newChild);
            const idx = this.childNodes.indexOf(refChild);
            if (idx === -1) return this.appendChild(newChild);
            newChild.parentNode = this;
            this.childNodes.splice(idx, 0, newChild);
            return newChild;
        }
        addEventListener(type, fn) {
            if (!this.listeners.has(type)) this.listeners.set(type, []);
            this.listeners.get(type).push(fn);
        }
        matches(selector) {
            return selector.split(",").map((s) => s.trim()).some((sel) => {
                if (sel === "blockquote") return this.tagName === "BLOCKQUOTE";
                if (sel === "details") return this.tagName === "DETAILS";
                if (sel === ".cb-bq-collapsible") return this.classList.contains("cb-bq-collapsible");
                if (sel === ".detail-author-card") return this.classList.contains("detail-author-card");
                if (sel === ".cb-bq-header") return this.classList.contains("cb-bq-header");
                if (sel === ".cb-bq-viewport") return this.classList.contains("cb-bq-viewport");
                if (sel === ".cb-bq-toggle-label") return this.classList.contains("cb-bq-toggle-label");
                if (sel === ".cb-bq-batch-count") return this.classList.contains("cb-bq-batch-count");
                if (sel === ".cb-bq-batch-btn") return this.classList.contains("cb-bq-batch-btn");
                if (sel === "[data-cb-bq-batch-bar]") return this.getAttribute("data-cb-bq-batch-bar") !== null;
                if (sel.endsWith(" blockquote")) {
                    const parentCls = sel.replace(" blockquote", "").slice(1);
                    return this.tagName === "BLOCKQUOTE" && Boolean(this.closest("." + parentCls));
                }
                if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
                return false;
            });
        }
        closest(selector) {
            let cur = this;
            while (cur) {
                if (cur.nodeType === 1 && cur.matches(selector)) return cur;
                cur = cur.parentElement;
            }
            return null;
        }
        querySelectorAll(selector) {
            const out = [];
            const walk = (node) => {
                for (const c of node.childNodes) {
                    if (c.nodeType === 1) {
                        if (c.matches(selector)) out.push(c);
                        walk(c);
                    }
                }
            };
            walk(this);
            return out;
        }
        querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    }

    function createElement(tag) { return new MiniNode(1, tag); }
    function createText(text) {
        const n = new MiniNode(3);
        n.nodeValue = text;
        n._text = text;
        return n;
    }

    const root = createElement("div");
    const docListeners = new Map();
    const winListeners = new Map();
    const dispatchedEvents = [];

    const doc = {
        readyState: "interactive",
        createElement,
        querySelectorAll: (sel) => root.querySelectorAll(sel),
        querySelector: (sel) => root.querySelector(sel),
        getElementById: (id) => {
            const walk = (n) => {
                for (const c of n.childNodes) {
                    if (c.nodeType === 1) {
                        if (c.id === id) return c;
                        const found = walk(c);
                        if (found) return found;
                    }
                }
                return null;
            };
            return walk(root);
        },
        addEventListener: (type, fn) => {
            if (!docListeners.has(type)) docListeners.set(type, []);
            docListeners.get(type).push(fn);
        },
        dispatchEvent: (evt) => {
            dispatchedEvents.push(evt);
            const fns = docListeners.get(evt.type) || [];
            fns.forEach((fn) => fn(evt));
            return true;
        },
    };

    const win = {
        location: { hash: "" },
        addEventListener: (type, fn) => {
            if (!winListeners.has(type)) winListeners.set(type, []);
            winListeners.get(type).push(fn);
        },
        dispatchLoad: () => {
            (winListeners.get("load") || []).forEach((fn) => fn());
        },
        setTimeout,
        clearTimeout,
    };

    return { root, doc, win, createElement, createText, dispatchedEvents };
}

test("exposes window.MyBlogBlockquotes API and dispatches myblog:blockquotes-ready on scan", () => {
    const env = createMiniDom();
    const bodySection = env.createElement("section");
    bodySection.className = "detail-body-section";
    env.root.appendChild(bodySection);

    const bqAnswer = env.createElement("blockquote");
    const p1 = env.createElement("p");
    p1.appendChild(env.createText("答案与解析"));
    bqAnswer.appendChild(p1);
    bodySection.appendChild(bqAnswer);

    const bqIntro = env.createElement("blockquote");
    const p2 = env.createElement("p");
    p2.appendChild(env.createText("导读：本章说明"));
    bqIntro.appendChild(p2);
    bodySection.appendChild(bqIntro);

    const readyEvents = [];
    env.doc.addEventListener("myblog:blockquotes-ready", (evt) => readyEvents.push(evt));

    const scriptPath = path.resolve(
        __dirname,
        "../../myblog/apps/content_blocks/static/content_blocks/js/blockquote-collapse.js"
    );
    const code = fs.readFileSync(scriptPath, "utf8");
    const context = {
        window: env.win,
        document: env.doc,
        CustomEvent: class CustomEvent {
            constructor(type, init) {
                this.type = type;
                this.detail = init && init.detail !== undefined ? init.detail : null;
            }
        },
    };
    vm.runInNewContext(code, context);

    assert.ok(env.win.MyBlogBlockquotes, "window.MyBlogBlockquotes should be exposed");
    assert.equal(typeof env.win.MyBlogBlockquotes.getAnswers, "function");
    assert.equal(typeof env.win.MyBlogBlockquotes.setExpanded, "function");
    assert.equal(typeof env.win.MyBlogBlockquotes.isExpanded, "function");

    assert.equal(readyEvents.length, 1);
    const answers = env.win.MyBlogBlockquotes.getAnswers();
    assert.equal(answers.length, 1);
    assert.equal(env.win.MyBlogBlockquotes.isExpanded(answers[0]), false);
    assert.equal(isWrapperExpanded(answers[0]), false);

    env.win.MyBlogBlockquotes.setExpanded(answers[0], true);
    assert.equal(env.win.MyBlogBlockquotes.isExpanded(answers[0]), true);
    assert.equal(answers[0].querySelector(".cb-bq-header").getAttribute("aria-expanded"), "true");

    env.win.MyBlogBlockquotes.setExpanded(answers[0], false);
    assert.equal(env.win.MyBlogBlockquotes.isExpanded(answers[0]), false);
    assert.equal(answers[0].querySelector(".cb-bq-header").getAttribute("aria-expanded"), "false");

    // load 复检也应再次派发 myblog:blockquotes-ready 且不重复包裹
    env.win.dispatchLoad();
    assert.equal(readyEvents.length, 2);
    assert.equal(env.win.MyBlogBlockquotes.getAnswers().length, 1);
});
