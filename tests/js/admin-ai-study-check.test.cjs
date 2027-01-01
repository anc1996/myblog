"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const JS_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_ai/static/content_ai/js/admin-ai-assistant.js"
);
const CSS_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_ai/static/content_ai/css/admin-content-ai.css"
);

const studyCheckApi = require(JS_PATH);

function createMockDom() {
    class MockNode {
        constructor(nodeType, tagName = "", text = "") {
            this.nodeType = nodeType;
            this.tagName = tagName ? tagName.toUpperCase() : "";
            this.childNodes = [];
            this.parentNode = null;
            this.attrs = new Map();
            this.listeners = new Map();
            this.hidden = false;
            this.disabled = false;
            this.type = "";
            this._open = false;
            this._text = String(text || "");
            this._className = "";
            this.focused = false;
        }

        get firstChild() {
            return this.childNodes[0] || null;
        }

        get className() {
            return this._className;
        }

        set className(val) {
            this._className = String(val || "");
        }

        get open() {
            return this._open;
        }

        set open(val) {
            this._open = Boolean(val);
            if (this._open) {
                this.attrs.set("open", "");
            } else {
                this.attrs.delete("open");
            }
        }

        get textContent() {
            if (this.nodeType === 3) return this._text;
            if (this.childNodes.length === 0) return this._text;
            return this.childNodes.map((child) => child.textContent).join("");
        }

        set textContent(val) {
            this.childNodes = [];
            this._text = String(val == null ? "" : val);
        }

        set innerHTML(_val) {
            throw new Error("innerHTML must never be used");
        }

        set outerHTML(_val) {
            throw new Error("outerHTML must never be used");
        }

        insertAdjacentHTML() {
            throw new Error("insertAdjacentHTML must never be used");
        }

        setAttribute(name, value) {
            const key = String(name);
            if (key.toLowerCase() === "style") {
                throw new Error("inline style attribute must never be set");
            }
            if (key === "class") {
                this._className = String(value || "");
            }
            if (key === "open") {
                this._open = true;
            }
            this.attrs.set(key, String(value));
        }

        getAttribute(name) {
            const key = String(name);
            if (key === "class") return this._className;
            return this.attrs.has(key) ? this.attrs.get(key) : null;
        }

        hasAttribute(name) {
            return this.attrs.has(String(name));
        }

        removeAttribute(name) {
            const key = String(name);
            if (key === "open") this._open = false;
            this.attrs.delete(key);
        }

        appendChild(child) {
            if (child.parentNode) {
                child.parentNode.removeChild(child);
            }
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

        addEventListener(eventName, handler) {
            if (!this.listeners.has(eventName)) {
                this.listeners.set(eventName, []);
            }
            this.listeners.get(eventName).push(handler);
        }

        dispatchEvent(ev) {
            const eventObj = Object.assign(
                {
                    target: this,
                    defaultPrevented: false,
                    preventDefault() {
                        this.defaultPrevented = true;
                    },
                },
                ev
            );
            let cur = this;
            while (cur) {
                const handlers = cur.listeners.get(eventObj.type) || [];
                for (const fn of handlers) {
                    fn.call(cur, eventObj);
                }
                cur = cur.parentNode;
            }
            return eventObj;
        }

        click() {
            if (this.disabled) return;
            // 原生 <summary> 点击会切换父级 <details> 的 open 状态
            if (this.tagName === "SUMMARY" && this.parentNode && this.parentNode.tagName === "DETAILS") {
                this.parentNode.open = !this.parentNode.open;
            }
            this.dispatchEvent({ type: "click" });
        }

        focus() {
            this.focused = true;
        }

        matches(selector) {
            const sel = String(selector || "").trim();
            if (sel.startsWith(".")) {
                const cls = sel.slice(1);
                return this._className.split(/\s+/).includes(cls);
            }
            const attrMatch = /^([a-zA-Z0-9]*)\[([^\]=]+)(?:="([^"]*)")?\]$/.exec(sel);
            if (attrMatch) {
                const [, tag, attrName, attrVal] = attrMatch;
                if (tag && this.tagName !== tag.toUpperCase()) return false;
                if (attrVal === undefined) return this.hasAttribute(attrName);
                return this.getAttribute(attrName) === attrVal;
            }
            return this.tagName === sel.toUpperCase();
        }

        querySelectorAll(selector) {
            const parts = String(selector || "").trim().split(/\s+/).filter(Boolean);
            if (parts.length > 1) {
                let scopes = [this];
                for (const part of parts) {
                    const next = [];
                    for (const scope of scopes) {
                        for (const hit of scope.querySelectorAll(part)) {
                            if (!next.includes(hit)) next.push(hit);
                        }
                    }
                    scopes = next;
                }
                return scopes;
            }
            const matched = [];
            const walk = (node) => {
                for (const child of node.childNodes) {
                    if (child.nodeType === 1) {
                        if (child.matches(parts[0] || "")) {
                            matched.push(child);
                        }
                        walk(child);
                    }
                }
            };
            walk(this);
            return matched;
        }

        querySelector(selector) {
            return this.querySelectorAll(selector)[0] || null;
        }
    }

    const doc = {
        createElement(tag) {
            return new MockNode(1, tag);
        },
        createElementNS(_ns, tag) {
            return new MockNode(1, tag);
        },
        createTextNode(text) {
            return new MockNode(3, "", text);
        },
    };

    return { doc, root: doc.createElement("div") };
}

function buildMixedStudyPayload() {
    return {
        ok: true,
        source: "local",
        stats: {
            plain_text_chars: 1840,
            block_count: 3,
            heading_count: 4,
        },
        // 后端已完成统一汇总：4 条学习问题（3 warning + 1 suggestion）+ 1 条常规问题（1 warning）= 4 warning, 1 suggestion, 2 pass
        summary_counts: {
            warning: 4,
            suggestion: 1,
            pass: 2,
        },
        issues: [
            {
                severity: "warning",
                category: "meta",
                title: "简介/摘要为空",
                detail: "缺少简介或摘要会影响列表卡片导读，建议补充 80-160 字核心导读。",
                target: { kind: "field", field: "intro" },
            },
            {
                severity: "warning",
                category: "study_missing_answer",
                title: "习题 3 未找到对应答案块",
                detail: "该题与下一题之间未检测到「> **答案与解析**」折叠块，请补充规范答案块。",
                source: "local",
                target: {
                    kind: "snippet",
                    field: "body",
                    block_id: "11111111-1111-4111-8111-111111111111",
                    block_index: 1,
                    block_type: "markdown",
                    line: 3,
                    snippet: "**习题** 3 依次填入画横线部分最恰当的一项是：",
                },
            },
            {
                severity: "warning",
                category: "study_answer_first_line",
                title: "答案首行包含解答内容",
                detail: "折叠答案块第一行应只保留「> **答案与解析**」，避免未展开剧透。",
                source: "local",
                target: {
                    kind: "snippet",
                    field: "body",
                    block_id: "11111111-1111-4111-8111-111111111111",
                    block_index: 1,
                    block_type: "markdown",
                    line: 17,
                    snippet: "> **答案与解析** 正确答案：C",
                },
            },
            {
                severity: "warning",
                category: "study_question_heading",
                title: "单题使用了章节标题",
                detail: "单道习题建议使用正文粗体单独起段，不要写成 Markdown 标题。",
                source: "local",
                target: {
                    kind: "snippet",
                    field: "body",
                    block_id: "11111111-1111-4111-8111-111111111111",
                    block_index: 1,
                    block_type: "markdown",
                    line: 21,
                    snippet: "### 习题 5",
                },
            },
            {
                severity: "suggestion",
                category: "study_material_pairing",
                title: "阅读材料与小题配对存在异常",
                detail: "材料小题建议使用 **（1）** 等粗体编号，并与对应答案块保持一致。",
                source: "local",
                target: {
                    kind: "snippet",
                    field: "body",
                    block_id: "22222222-2222-4222-8222-222222222222",
                    block_index: 2,
                    block_type: "markdown",
                    line: 8,
                    snippet: "**阅读材料** 某市推进数字政务建设……",
                },
            },
            {
                severity: "pass",
                category: "meta",
                title: "标题长度合理",
                detail: "当前标题共 18 字，适合列表展示与检索。",
                target: null,
            },
            {
                severity: "pass",
                category: "structure",
                title: "标题层级连续",
                detail: "未检测到跳级标题。",
                target: null,
            },
        ],
    };
}

test("mixed study and general issues group cleanly without double-counting summary_counts", () => {
    const { doc, root } = createMockDom();
    const located = [];
    const renderer = studyCheckApi.createStructureCheckRenderer({
        doc,
        resultsBox: root,
        isStale: () => false,
        onLocate: (issue) => located.push(issue),
    });

    const payload = buildMixedStudyPayload();
    renderer.render(payload);

    // 三级计数条严格沿用后端 summary_counts，绝不二次累加学习问题
    const warnTile = root.querySelector('[data-cai-stat-key="warning"]');
    const suggTile = root.querySelector('[data-cai-stat-key="suggestion"]');
    const passTile = root.querySelector('[data-cai-stat-key="pass"]');
    assert.equal(warnTile.querySelector(".cai-stat-value").textContent, "4");
    assert.equal(suggTile.querySelector(".cai-stat-value").textContent, "1");
    assert.equal(passTile.querySelector(".cai-stat-value").textContent, "2");

    // 筛选条文案与默认态：全部问题 5 / 学习材料 4
    const filterRow = root.querySelector('[data-cai-study-filter="1"]');
    assert.ok(filterRow, "should render filter bar when study issues exist");
    const allBtn = filterRow.querySelector('[data-cai-filter-value="all"]');
    const studyBtn = filterRow.querySelector('[data-cai-filter-value="study"]');
    assert.equal(allBtn.textContent, "全部问题 5");
    assert.equal(allBtn.getAttribute("aria-pressed"), "true");
    assert.equal(studyBtn.textContent, "学习材料 4");
    assert.equal(studyBtn.getAttribute("aria-pressed"), "false");

    // 学习材料分组默认展开，包含全部 4 类学习问题
    const studyGroup = root.querySelector('[data-cai-study-group="1"]');
    assert.ok(studyGroup);
    assert.equal(studyGroup.tagName, "DETAILS");
    assert.equal(studyGroup.open, true);
    const studySummary = studyGroup.querySelector("summary");
    assert.match(studySummary.textContent, /学习材料检查/);
    assert.match(studySummary.textContent, /4 项/);
    const studyCards = studyGroup.querySelectorAll(".cai-issue-card");
    assert.equal(studyCards.length, 4);
    assert.deepEqual(
        studyCards.map((c) => c.getAttribute("data-cai-issue-category")),
        [
            "study_missing_answer",
            "study_answer_first_line",
            "study_question_heading",
            "study_material_pairing",
        ]
    );

    // 常规检查区包含剩余 1 条常规问题，并带分区小标题
    const generalGroup = root.querySelector('[data-cai-general-group="1"]');
    assert.ok(generalGroup);
    assert.equal(generalGroup.hidden, false);
    assert.match(generalGroup.querySelector(".cai-section-heading").textContent, /常规检查项/);
    assert.equal(generalGroup.querySelectorAll(".cai-issue-card").length, 1);

    // 已通过项默认折叠
    const passGroup = root.querySelector('[data-cai-pass-group="1"]');
    assert.ok(passGroup);
    assert.equal(passGroup.tagName, "DETAILS");
    assert.equal(passGroup.open, false);
    assert.equal(passGroup.querySelectorAll(".cai-issue-card").length, 2);

    // 底部非阻断声明
    const disclaimer = root.querySelector(".cai-check-disclaimer");
    assert.ok(disclaimer);
    assert.equal(disclaimer.textContent, "体检仅作参考，不阻断发布。");

    // 点击学习问题定位按钮透传完整 issue 对象
    const firstLocateBtn = studyCards[0].querySelector(".cai-locate-btn");
    assert.ok(firstLocateBtn);
    assert.match(firstLocateBtn.textContent, /定位问题/);
    firstLocateBtn.click();
    assert.equal(located.length, 1);
    assert.equal(located[0].category, "study_missing_answer");
    assert.equal(located[0].target.block_id, "11111111-1111-4111-8111-111111111111");
    assert.equal(located[0].target.line, 3);
});

test("filter toggle switches between all issues and study-only view with keyboard and ARIA state", () => {
    const { doc, root } = createMockDom();
    const renderer = studyCheckApi.createStructureCheckRenderer({
        doc,
        resultsBox: root,
        isStale: () => false,
    });
    renderer.render(buildMixedStudyPayload());

    const allBtn = root.querySelector('[data-cai-filter-value="all"]');
    const studyBtn = root.querySelector('[data-cai-filter-value="study"]');
    const studyGroup = root.querySelector('[data-cai-study-group="1"]');
    const generalGroup = root.querySelector('[data-cai-general-group="1"]');
    const passGroup = root.querySelector('[data-cai-pass-group="1"]');

    // 切换到「学习材料」：仅显示学习材料分组
    studyBtn.click();
    assert.equal(renderer.getFilter(), "study");
    assert.equal(studyBtn.getAttribute("aria-pressed"), "true");
    assert.equal(allBtn.getAttribute("aria-pressed"), "false");
    assert.equal(studyGroup.hidden, false);
    assert.equal(studyGroup.open, true);
    assert.equal(generalGroup.hidden, true);
    assert.equal(passGroup.hidden, true);

    // 切回「全部问题」：全部分组恢复显示
    allBtn.click();
    assert.equal(renderer.getFilter(), "all");
    assert.equal(allBtn.getAttribute("aria-pressed"), "true");
    assert.equal(studyBtn.getAttribute("aria-pressed"), "false");
    assert.equal(studyGroup.hidden, false);
    assert.equal(generalGroup.hidden, false);
    assert.equal(passGroup.hidden, false);

    // 键盘左右方向键在筛选按钮间移动焦点
    allBtn.dispatchEvent({ type: "keydown", key: "ArrowRight" });
    assert.equal(studyBtn.focused, true);
    studyBtn.dispatchEvent({ type: "keydown", key: "ArrowLeft" });
    assert.equal(allBtn.focused, true);
});

test("study group collapses and expands natively via details/summary", () => {
    const { doc, root } = createMockDom();
    const renderer = studyCheckApi.createStructureCheckRenderer({
        doc,
        resultsBox: root,
    });
    renderer.render(buildMixedStudyPayload());

    const studyGroup = root.querySelector('[data-cai-study-group="1"]');
    const summary = studyGroup.querySelector("summary");
    assert.equal(studyGroup.open, true);

    summary.click();
    assert.equal(studyGroup.open, false);

    summary.click();
    assert.equal(studyGroup.open, true);

    // 折叠状态下点击「学习材料」筛选，自动重新展开学习材料分组
    summary.click();
    assert.equal(studyGroup.open, false);
    root.querySelector('[data-cai-filter-value="study"]').click();
    assert.equal(studyGroup.open, true);
});

test("zero study issues hides filter bar and empty study group for ordinary technical articles", () => {
    const { doc, root } = createMockDom();
    const renderer = studyCheckApi.createStructureCheckRenderer({
        doc,
        resultsBox: root,
    });

    renderer.render({
        ok: true,
        source: "local",
        stats: { plain_text_chars: 2100, block_count: 2, heading_count: 5 },
        summary_counts: { warning: 1, suggestion: 1, pass: 3 },
        issues: [
            {
                severity: "warning",
                category: "meta",
                title: "简介/摘要为空",
                detail: "请补充简介。",
                target: { kind: "field", field: "intro" },
            },
            {
                severity: "suggestion",
                category: "readability",
                title: "存在较长自然段",
                detail: "建议拆分超长段落提升可读性。",
                target: {
                    kind: "snippet",
                    field: "body",
                    block_id: "33333333-3333-4333-8333-333333333333",
                    block_index: 0,
                    block_type: "markdown",
                    line: 12,
                    snippet: "这一段非常长……",
                },
            },
            {
                severity: "pass",
                category: "study_missing_answer",
                title: "学习材料检查已通过",
                detail: "即便存在 pass 项也不触发学习问题分组。",
                target: null,
            },
            {
                severity: "pass",
                category: "meta",
                title: "标题长度合理",
                detail: "长度适中。",
                target: null,
            },
            {
                severity: "pass",
                category: "structure",
                title: "标题层级连续",
                detail: "无跳级。",
                target: null,
            },
        ],
    });

    assert.equal(root.querySelector('[data-cai-study-filter="1"]'), null);
    assert.equal(root.querySelector('[data-cai-study-group="1"]'), null);

    const generalGroup = root.querySelector('[data-cai-general-group="1"]');
    assert.ok(generalGroup);
    assert.equal(generalGroup.querySelector(".cai-section-heading"), null);
    assert.equal(generalGroup.querySelectorAll(".cai-issue-card").length, 2);

    const passGroup = root.querySelector('[data-cai-pass-group="1"]');
    assert.ok(passGroup);
    assert.equal(passGroup.open, false);
    assert.equal(passGroup.querySelectorAll(".cai-issue-card").length, 3);
});

test("issue cards display accurate 1-based block/line location, severity text, and repair suggestions", () => {
    const { doc, root } = createMockDom();
    const renderer = studyCheckApi.createStructureCheckRenderer({
        doc,
        resultsBox: root,
    });
    renderer.render(buildMixedStudyPayload());

    const studyCards = root.querySelectorAll('[data-cai-study-group="1"] .cai-issue-card');
    // block_index=1 -> 第 2 个积木；line=3 -> 第 3 行
    const loc0 = studyCards[0].querySelector('[data-cai-issue-location="1"]');
    assert.ok(loc0);
    assert.equal(loc0.textContent, "正文 · 第 2 个积木 · 第 3 行");
    assert.match(studyCards[0].querySelector(".cai-badge").textContent, /需关注/);
    assert.match(studyCards[0].querySelector(".cai-issue-detail").textContent, /请补充规范答案块/);

    // block_index=2 -> 第 3 个积木；line=8 -> 第 8 行；severity=suggestion -> 优化建议
    const loc3 = studyCards[3].querySelector('[data-cai-issue-location="1"]');
    assert.ok(loc3);
    assert.equal(loc3.textContent, "正文 · 第 3 个积木 · 第 8 行");
    assert.match(studyCards[3].querySelector(".cai-badge").textContent, /优化建议/);

    // 常规字段问题展示字段中文名
    const genCard = root.querySelector('[data-cai-general-group="1"] .cai-issue-card');
    assert.equal(genCard.querySelector('[data-cai-issue-location="1"]').textContent, "简介");

    // 已通过项不展示位置行和定位按钮
    const passCards = root.querySelectorAll('[data-cai-pass-group="1"] .cai-issue-card');
    assert.equal(passCards[0].querySelector('[data-cai-issue-location="1"]'), null);
    assert.equal(passCards[0].querySelector(".cai-locate-btn"), null);
    assert.match(passCards[0].querySelector(".cai-badge").textContent, /已通过/);
});

test("stale state disables all locate buttons across study and general groups and blocks clicks", () => {
    const { doc, root } = createMockDom();
    let stale = false;
    let locateCalls = 0;

    const renderer = studyCheckApi.createStructureCheckRenderer({
        doc,
        resultsBox: root,
        isStale: () => stale,
        onLocate: () => {
            locateCalls += 1;
        },
    });
    renderer.render(buildMixedStudyPayload());

    const allLocateBtns = root.querySelectorAll(".cai-locate-btn");
    assert.equal(allLocateBtns.length, 5);
    assert.ok(allLocateBtns.every((btn) => btn.disabled === false));

    // 先切换到「学习材料」过滤，再触发正文修改导致体检过期
    root.querySelector('[data-cai-filter-value="study"]').click();
    stale = true;
    renderer.syncLocateButtonsDisabled(true);

    // 全部旧定位按钮（含被隐藏常规分组内按钮）均被禁用
    assert.ok(allLocateBtns.every((btn) => btn.disabled === true));
    allLocateBtns[0].click();
    assert.equal(locateCalls, 0);

    // 切回「全部问题」后，所有按钮仍保持禁用
    root.querySelector('[data-cai-filter-value="all"]').click();
    assert.ok(allLocateBtns.every((btn) => btn.disabled === true));
});

test("workbench quick entry renders only for a same-origin analytics operations path", () => {
    const { doc } = createMockDom();

    const section = studyCheckApi.createWorkbenchQuickEntry(
        doc,
        "/admin/analytics/operations/"
    );
    assert.ok(section);
    assert.equal(section.getAttribute("data-cai-workbench"), "1");
    assert.match(section.textContent, /工作台 \/ 快捷入口/);
    assert.match(section.textContent, /打开运营总览/);

    const link = section.querySelector("a");
    assert.ok(link);
    assert.equal(link.getAttribute("href"), "/admin/analytics/operations/");
    assert.equal(link.getAttribute("target"), "_blank");
    assert.equal(link.getAttribute("rel"), "noopener noreferrer");

    assert.equal(studyCheckApi.createWorkbenchQuickEntry(doc, ""), null);
    assert.equal(studyCheckApi.createWorkbenchQuickEntry(doc, "/\\example.test/path"), null);
    assert.equal(
        studyCheckApi.createWorkbenchQuickEntry(doc, "https://example.test/admin/analytics/operations/"),
        null
    );
    assert.equal(
        studyCheckApi.normalizeAnalyticsOperationsUrl("//example.test/admin/analytics/operations/"),
        ""
    );
});

test("hygiene assertions: no innerHTML/outerHTML/insertAdjacentHTML, no hex colors, no transition: all, no emoji", () => {
    const jsSource = fs.readFileSync(JS_PATH, "utf8");
    const cssSource = fs.readFileSync(CSS_PATH, "utf8");

    assert.doesNotMatch(jsSource, /\binnerHTML\b|\bouterHTML\b|\binsertAdjacentHTML\b/);
    assert.doesNotMatch(jsSource, /setAttribute\(\s*["']style["']/);
    assert.doesNotMatch(cssSource, /#[0-9a-fA-F]{3,8}\b/);
    assert.doesNotMatch(cssSource, /transition\s*:\s*all\b/i);

    // 新增学习材料 UI 源码不得包含彩色系统 Emoji
    const studySectionIdx = jsSource.indexOf("STUDY_ISSUE_CATEGORIES");
    assert.ok(studySectionIdx !== -1);
    const studySnippet = jsSource.slice(studySectionIdx, studySectionIdx + 12000);
    assert.doesNotMatch(studySnippet, /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}]/u);
});
