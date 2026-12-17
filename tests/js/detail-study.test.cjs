"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const ReadingStore = require("../../myblog/static/js/reading-store.js");
const DetailStudy = require("../../myblog/static/js/detail-study.js");

function createTestHarness(options = {}) {
    const defaultStudyMode = options.defaultStudyMode || "manual";
    const readingEnabled = options.readingEnabled !== false;
    const siteId = options.siteId || 1;
    const pageId = options.pageId || 100;
    const revisionId = options.revisionId !== undefined ? options.revisionId : 5;

    function createClassList() {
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

    class MockEl {
        constructor(nodeType, tagName = "") {
            this.nodeType = nodeType;
            this.tagName = tagName.toUpperCase();
            this.childNodes = [];
            this.parentNode = null;
            this.attrs = new Map();
            this.listeners = new Map();
            this.classList = createClassList();
            this.hidden = false;
            this._id = "";
            this._text = "";
            this._innerHTML = "";
            this.scrolledCount = 0;
            this.focusedCount = 0;
        }
        get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
        get id() { return this._id; }
        set id(v) { this._id = String(v); this.attrs.set("id", this._id); }
        get className() { return this.classList.toArray().join(" "); }
        set className(v) {
            this.classList = createClassList();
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
            throw new Error("innerHTML must not be used in detail-study.js: " + String(v));
        }
        setAttribute(k, v) {
            const val = String(v);
            this.attrs.set(k, val);
            if (k === "id") this._id = val;
        }
        getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
        removeAttribute(k) { this.attrs.delete(k); }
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
        contains(other) {
            let cur = other;
            while (cur) {
                if (cur === this) return true;
                cur = cur.parentNode;
            }
            return false;
        }
        addEventListener(type, fn) {
            if (!this.listeners.has(type)) this.listeners.set(type, []);
            this.listeners.get(type).push(fn);
        }
        removeEventListener(type, fn) {
            const arr = this.listeners.get(type);
            if (!arr) return;
            const idx = arr.indexOf(fn);
            if (idx !== -1) arr.splice(idx, 1);
        }
        click() {
            const arr = (this.listeners.get("click") || []).slice();
            arr.forEach((fn) => fn({ target: this }));
        }
        scrollIntoView() { this.scrolledCount += 1; }
        focus() { this.focusedCount += 1; }
        matchesSingle(sel) {
            if (sel === "#article-start") return this.id === "article-start";
            if (sel === "blockquote") return this.tagName === "BLOCKQUOTE";
            if (sel === '[data-cb-block="markdown"]') return this.getAttribute("data-cb-block") === "markdown";
            const tagAttrMatch = /^([a-zA-Z0-9]+)\[([^\]=]+)(?:="([^"]*)")?\]$/.exec(sel);
            if (tagAttrMatch) {
                if (this.tagName !== tagAttrMatch[1].toUpperCase()) return false;
                const attrVal = this.getAttribute(tagAttrMatch[2]);
                return tagAttrMatch[3] !== undefined ? attrVal === tagAttrMatch[3] : attrVal !== null;
            }
            if (sel.startsWith("[") && sel.endsWith("]")) {
                const inner = sel.slice(1, -1);
                const eqIdx = inner.indexOf("=");
                if (eqIdx === -1) return this.getAttribute(inner) !== null;
                const k = inner.slice(0, eqIdx);
                const v = inner.slice(eqIdx + 1).replace(/^"|"$/g, "");
                return this.getAttribute(k) === v;
            }
            if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
            return this.tagName === sel.toUpperCase();
        }
        matches(selector) {
            const parts = selector.trim().split(/\s+/);
            if (parts.length === 1) return this.matchesSingle(parts[0]);
            if (!this.matchesSingle(parts[parts.length - 1])) return false;
            let cur = this.parentElement;
            for (let i = parts.length - 2; i >= 0; i -= 1) {
                while (cur && !cur.matchesSingle(parts[i])) {
                    cur = cur.parentElement;
                }
                if (!cur) return false;
                cur = cur.parentElement;
            }
            return true;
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

    function createElement(tag) { return new MockEl(1, tag); }
    function createText(text) {
        const n = new MockEl(3);
        n.nodeValue = text;
        n._text = text;
        return n;
    }

    const shell = createElement("div");
    shell.className = "detail-shell";
    shell.setAttribute("data-detail-shell", "");
    if (readingEnabled) {
        shell.setAttribute("data-reading-enabled", "1");
        shell.setAttribute("data-reading-site-id", String(siteId));
        shell.setAttribute("data-reading-page-id", String(pageId));
        shell.setAttribute("data-reading-revision-id", String(revisionId));
    }

    const toolbar = createElement("div");
    toolbar.className = "detail-reading-tools";
    toolbar.setAttribute("data-study-toolbar", "");
    toolbar.hidden = true;

    const summaryEl = createElement("span");
    summaryEl.setAttribute("data-study-summary", "");
    const markedSummaryEl = createElement("span");
    markedSummaryEl.setAttribute("data-study-marked-summary", "");
    markedSummaryEl.hidden = true;
    const toggleBtn = createElement("button");
    toggleBtn.setAttribute("data-study-toggle", "");
    toggleBtn.setAttribute("aria-pressed", "false");
    const toggleLabelEl = createElement("span");
    toggleLabelEl.setAttribute("data-study-toggle-label", "");
    toggleLabelEl.textContent = "进入学习模式";
    toggleBtn.appendChild(toggleLabelEl);
    const statusEl = createElement("div");
    statusEl.setAttribute("data-study-status", "");
    statusEl.setAttribute("role", "status");

    toolbar.appendChild(summaryEl);
    toolbar.appendChild(markedSummaryEl);
    toolbar.appendChild(toggleBtn);
    toolbar.appendChild(statusEl);
    shell.appendChild(toolbar);

    const iconTemplate = createElement("template");
    iconTemplate.setAttribute("data-study-review-icon-template", "");
    iconTemplate.content = {
        cloneNode() {
            const svg = createElement("svg");
            svg.className = "ui-icon";
            svg.setAttribute("aria-hidden", "true");
            return svg;
        },
    };
    shell.appendChild(iconTemplate);

    const articleStart = createElement("section");
    articleStart.id = "article-start";
    shell.appendChild(articleStart);

    function createMarkdownBlock(blockId) {
        const blockRoot = createElement("div");
        blockRoot.className = "cb-block-root";
        blockRoot.setAttribute("data-cb-block", "markdown");
        if (blockId) blockRoot.setAttribute("data-cb-block-id", blockId);
        const mdBody = createElement("div");
        mdBody.className = "cb-markdown-body";
        blockRoot.appendChild(mdBody);
        articleStart.appendChild(blockRoot);
        return mdBody;
    }

    function createStemP(strongText, trailingText = "") {
        const p = createElement("p");
        const strong = createElement("strong");
        strong.appendChild(createText(strongText));
        p.appendChild(strong);
        if (trailingText) p.appendChild(createText(trailingText));
        return p;
    }

    const registeredAnswers = [];
    function createAnswerWrapper(headingText, { kind = "analysis", expanded = false, innerAnchorId = "" } = {}) {
        const wrapper = createElement("div");
        wrapper.className = "cb-bq-collapsible " + (expanded ? "is-expanded" : "is-collapsed");
        wrapper.setAttribute("data-cb-bq-collapsible", "1");
        wrapper.setAttribute("data-cb-bq-kind", kind);

        const header = createElement("button");
        header.className = "cb-bq-header";
        header.setAttribute("aria-expanded", expanded ? "true" : "false");
        wrapper.appendChild(header);

        const viewport = createElement("div");
        viewport.className = "cb-bq-viewport";
        viewport.id = "cb-bq-viewport-" + (registeredAnswers.length + 1);
        const bq = createElement("blockquote");
        const p = createElement("p");
        const strong = createElement("strong");
        strong.appendChild(createText(headingText));
        p.appendChild(strong);
        bq.appendChild(p);
        if (innerAnchorId) {
            const inner = createElement("p");
            inner.id = innerAnchorId;
            inner.appendChild(createText("解析详情段落"));
            bq.appendChild(inner);
        }
        viewport.appendChild(bq);
        wrapper.appendChild(viewport);

        registeredAnswers.push(wrapper);
        return wrapper;
    }

    const blockquotesApi = {
        getAnswers() { return registeredAnswers.slice(); },
        setExpanded(wrapper, expanded) {
            const isExp = Boolean(expanded);
            wrapper.classList.toggle("is-collapsed", !isExp);
            wrapper.classList.toggle("is-expanded", isExp);
            const h = wrapper.querySelector(".cb-bq-header");
            if (h) h.setAttribute("aria-expanded", isExp ? "true" : "false");
        },
        isExpanded(wrapper) {
            return wrapper.classList.contains("is-expanded") && !wrapper.classList.contains("is-collapsed");
        },
    };

    const docListeners = new Map();
    const winListeners = new Map();
    const doc = {
        documentElement: {
            dataset: { defaultStudyMode },
            getAttribute(k) { return k === "data-default-study-mode" ? defaultStudyMode : null; },
        },
        createElement,
        querySelector: (sel) => (sel === "[data-detail-shell]" ? shell : shell.querySelector(sel)),
        querySelectorAll: (sel) => shell.querySelectorAll(sel),
        getElementById: (id) => {
            const walk = (n) => {
                if (n.id === id) return n;
                for (const c of n.childNodes) {
                    if (c.nodeType === 1) {
                        const f = walk(c);
                        if (f) return f;
                    }
                }
                return null;
            };
            return walk(shell);
        },
        addEventListener(type, fn) {
            if (!docListeners.has(type)) docListeners.set(type, []);
            docListeners.get(type).push(fn);
        },
        removeEventListener(type, fn) {
            const arr = docListeners.get(type);
            if (!arr) return;
            const idx = arr.indexOf(fn);
            if (idx !== -1) arr.splice(idx, 1);
        },
        dispatchEvent(evt) {
            const arr = (docListeners.get(evt.type) || []).slice();
            arr.forEach((fn) => fn(evt));
        },
    };

    const storageMap = options.storageMap || new Map();
    const mockStorage = options.storage === null ? null : {
        getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
        setItem(k, v) { storageMap.set(String(k), String(v)); },
        removeItem(k) { storageMap.delete(String(k)); },
        clear() { throw new Error("clear must never be called"); },
    };

    const win = {
        location: { hash: options.hash || "" },
        addEventListener(type, fn) {
            if (!winListeners.has(type)) winListeners.set(type, []);
            winListeners.get(type).push(fn);
        },
        removeEventListener(type, fn) {
            const arr = winListeners.get(type);
            if (!arr) return;
            const idx = arr.indexOf(fn);
            if (idx !== -1) arr.splice(idx, 1);
        },
        dispatchEvent(type, evt) {
            const arr = (winListeners.get(type) || []).slice();
            arr.forEach((fn) => fn(evt));
        },
        setTimeout: (fn) => 1,
        clearTimeout: () => {},
    };

    const store = ReadingStore.createReadingStore({
        storage: mockStorage,
        eventTarget: win,
    });

    return {
        shell,
        toolbar,
        summaryEl,
        markedSummaryEl,
        toggleBtn,
        toggleLabelEl,
        statusEl,
        articleStart,
        doc,
        win,
        store,
        storageMap,
        blockquotesApi,
        createElement,
        createText,
        createMarkdownBlock,
        createStemP,
        createAnswerWrapper,
    };
}

test("detects canonical 习题/例题 and reading-material subquestions with stable block-based keys", () => {
    const h = createTestHarness();
    const md = h.createMarkdownBlock("blk-exam-01");

    // 习题 1 + 批量条（验证不干扰配对）
    md.appendChild(h.createStemP("习题", " 1 下列哪项正确？"));
    const opt1 = h.createElement("p");
    opt1.appendChild(h.createText("A. 选项一"));
    md.appendChild(opt1);
    const batchBar = h.createElement("div");
    batchBar.className = "cb-bq-batch-bar";
    batchBar.setAttribute("data-cb-bq-batch-bar", "1");
    md.appendChild(batchBar);
    md.appendChild(h.createAnswerWrapper("答案与解析"));

    // 例题 2
    md.appendChild(h.createStemP("例题 2", " 计算下列极限"));
    md.appendChild(h.createAnswerWrapper("例题解析", { kind: "example" }));

    // 阅读材料 + 两道小题
    md.appendChild(h.createStemP("阅读材料"));
    const matBody = h.createElement("p");
    matBody.appendChild(h.createText("材料正文内容……"));
    md.appendChild(matBody);
    md.appendChild(h.createStemP("（1）", " 第一小题题干"));
    md.appendChild(h.createAnswerWrapper("答案与解析"));
    md.appendChild(h.createStemP("（2）", " 第二小题题干"));
    md.appendChild(h.createAnswerWrapper("答案与解析"));

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    const questions = ctrl.getQuestions();
    assert.equal(questions.length, 4);
    assert.deepEqual(
        questions.map((q) => q.questionKey),
        [
            "q1:blk-exam-01:1:0",
            "q1:blk-exam-01:2:0",
            "q1:blk-exam-01:3:1",
            "q1:blk-exam-01:3:2",
        ]
    );
    // 绝不依赖易变的 cb-bq-viewport-* ID
    for (const q of questions) {
        assert.doesNotMatch(q.questionKey, /cb-bq-viewport/);
    }
    assert.equal(h.toolbar.hidden, false);
    assert.match(h.summaryEl.textContent, /4/);
    ctrl.destroy();
});

test("ordinary technical articles with 思路/推导/证明 or stemless quotes have zero false positives", () => {
    const h = createTestHarness();
    const md = h.createMarkdownBlock("blk-tech-01");

    const h2 = h.createElement("h2");
    h2.appendChild(h.createText("算法推导"));
    md.appendChild(h2);

    const prose = h.createElement("p");
    prose.appendChild(h.createText("下面结合习题 1 给出时间复杂度推导："));
    md.appendChild(prose);
    md.appendChild(h.createAnswerWrapper("推导：由主定理可得"));

    // 即使技术文用 **（1）** 开头，但未在阅读材料/习题上下文中，且块标题为「思路」或「证明」
    md.appendChild(h.createStemP("（1）", " 分治步骤"));
    md.appendChild(h.createAnswerWrapper("思路：二分拆分"));
    md.appendChild(h.createAnswerWrapper("证明：数学归纳法"));

    // 无题干的孤立答案块
    md.appendChild(h.createAnswerWrapper("答案与解析"));

    // 就算写了 **例题** 1，若后面紧跟「证明」而非规范答案/例题解析，也绝不误判
    md.appendChild(h.createStemP("例题", " 1 定理说明"));
    md.appendChild(h.createAnswerWrapper("证明：反证法"));

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    assert.equal(ctrl.getQuestions().length, 0);
    assert.equal(h.toolbar.hidden, true);
    ctrl.destroy();
});

test("enter collapses answers except hash-targeted answer, renders non-nested review buttons, and exit restores 100% pre-study state", () => {
    const h = createTestHarness({ hash: "#ans-q3-detail" });
    const md = h.createMarkdownBlock("blk-restore");

    md.appendChild(h.createStemP("习题", " 1 题干一"));
    const a1 = h.createAnswerWrapper("答案与解析", { expanded: true });
    md.appendChild(a1);

    md.appendChild(h.createStemP("习题", " 2 题干二"));
    const a2 = h.createAnswerWrapper("答案与解析", { expanded: false });
    md.appendChild(a2);

    md.appendChild(h.createStemP("习题", " 3 题干三"));
    const a3 = h.createAnswerWrapper("答案与解析", { expanded: true, innerAnchorId: "ans-q3-detail" });
    md.appendChild(a3);

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    // 初始手动模式：保持原展开状态
    assert.equal(ctrl.isActive(), false);
    assert.equal(h.blockquotesApi.isExpanded(a1), true);
    assert.equal(h.blockquotesApi.isExpanded(a2), false);
    assert.equal(h.blockquotesApi.isExpanded(a3), true);

    // 进入学习模式：a1 收起、a2 保持收起、a3 因 hash 指向内部保持展开
    h.toggleBtn.click();
    assert.equal(ctrl.isActive(), true);
    assert.equal(h.toggleBtn.getAttribute("aria-pressed"), "true");
    assert.equal(h.blockquotesApi.isExpanded(a1), false);
    assert.equal(h.blockquotesApi.isExpanded(a2), false);
    assert.equal(h.blockquotesApi.isExpanded(a3), true);

    // 复习按钮绝不嵌套在 .cb-bq-header 或 .cb-bq-collapsible 内
    const reviewBtns = h.shell.querySelectorAll("[data-study-review-btn]");
    assert.equal(reviewBtns.length, 3);
    for (const btn of reviewBtns) {
        assert.equal(btn.closest(".cb-bq-header"), null);
        assert.equal(btn.closest(".cb-bq-collapsible"), null);
    }

    // 标记第 2 题复习，并在学习模式中手动展开 a2、收起 a3
    reviewBtns[1].click();
    assert.equal(reviewBtns[1].getAttribute("aria-pressed"), "true");
    h.blockquotesApi.setExpanded(a2, true);
    h.blockquotesApi.setExpanded(a3, false);

    // 退出学习模式：100% 恢复进入前的状态（a1=true, a2=false, a3=true），且保留已存复习标记
    h.toggleBtn.click();
    assert.equal(ctrl.isActive(), false);
    assert.equal(h.toggleBtn.getAttribute("aria-pressed"), "false");
    assert.equal(h.blockquotesApi.isExpanded(a1), true);
    assert.equal(h.blockquotesApi.isExpanded(a2), false);
    assert.equal(h.blockquotesApi.isExpanded(a3), true);
    assert.equal(h.shell.querySelectorAll("[data-study-review-btn]").length, 0);
    assert.equal(h.store.hasReview(1, 100, 5, "q1:blk-restore:2:0"), true);
    assert.equal(h.markedSummaryEl.hidden, false);
    ctrl.destroy();
});

test("auto mode enters once on initial scan and never re-enters after user exits on subsequent rescan", () => {
    const h = createTestHarness({ defaultStudyMode: "auto" });
    const md = h.createMarkdownBlock("blk-auto");
    md.appendChild(h.createStemP("习题", " 1 自动学习模式测试"));
    const a1 = h.createAnswerWrapper("答案与解析", { expanded: true });
    md.appendChild(a1);

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    assert.equal(ctrl.isActive(), true);
    assert.equal(h.blockquotesApi.isExpanded(a1), false);

    // 用户主动退出
    h.toggleBtn.click();
    assert.equal(ctrl.isActive(), false);
    assert.equal(h.blockquotesApi.isExpanded(a1), true);

    // 模拟 window load 后 blockquote-collapse 再次派发 myblog:blockquotes-ready
    h.doc.dispatchEvent({ type: "myblog:blockquotes-ready" });
    assert.equal(ctrl.isActive(), false, "must NOT auto re-enter after user explicitly exited");
    assert.equal(h.blockquotesApi.isExpanded(a1), true);
    ctrl.destroy();
});

test("detail-study.js has zero innerHTML and persists whitelist question labels without stem or answer", () => {
    const srcPath = path.join(__dirname, "../../myblog/static/js/detail-study.js");
    const src = fs.readFileSync(srcPath, "utf8");
    assert.equal(/\.innerHTML\s*=/.test(src), false, "detail-study.js 源码严禁使用 innerHTML 赋值");

    const h = createTestHarness({ revisionId: 7 });
    const md = h.createMarkdownBlock("blk-labels");

    md.appendChild(h.createStemP("习题", " 17 下列哪项正确？"));
    md.appendChild(h.createAnswerWrapper("答案与解析"));

    md.appendChild(h.createStemP("例题 23", " 求极限"));
    md.appendChild(h.createAnswerWrapper("例题解析", { kind: "example" }));

    md.appendChild(h.createStemP("阅读材料"));
    md.appendChild(h.createStemP("（2）", " 材料第二小题"));
    md.appendChild(h.createAnswerWrapper("答案与解析"));

    // 习题后直接带小题（无阅读材料）
    md.appendChild(h.createStemP("习题", " 30 综合题"));
    md.appendChild(h.createStemP("（4）", " 第四问"));
    md.appendChild(h.createAnswerWrapper("答案与解析"));

    // 超 6 位数字题号不持久化白名单 label
    md.appendChild(h.createStemP("习题", " 1234567 超长题号题干"));
    md.appendChild(h.createAnswerWrapper("答案与解析"));

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    const qs = ctrl.getQuestions();
    assert.equal(qs.length, 5);
    assert.deepEqual(
        qs.map((q) => q.storeLabel),
        ["习题 17", "例题 23", "阅读材料 · 小题（2）", "小题（4）", ""]
    );

    ctrl.enterStudyMode();
    const reviewBtns = h.shell.querySelectorAll("[data-study-review-btn]");
    assert.equal(reviewBtns.length, 5);
    // 确认使用 <template> 克隆 SVG 图标且未触发 innerHTML
    assert.ok(reviewBtns[0].querySelector("svg"));
    reviewBtns.forEach((btn) => btn.click());

    const saved = h.store.listReviews(1, { page_id: 100, revision_id: 7 }).items;
    assert.equal(saved.length, 5);
    assert.equal(saved[0].label, "习题 17");
    assert.equal(saved[1].label, "例题 23");
    assert.equal(saved[2].label, "阅读材料 · 小题（2）");
    assert.equal(saved[3].label, "小题（4）");
    assert.equal(Object.prototype.hasOwnProperty.call(saved[4], "label"), false);

    const raw = h.storageMap.get("myblog:reading-reviews:v1:1");
    assert.doesNotMatch(raw, /下列哪项正确|求极限|材料第二小题|超长题号题干|答案与解析/);
    ctrl.destroy();
});

test("UX-18 #review= versioned hash jumps with answer folded and blocks revision race / duplicate rev / malformed hash", () => {
    const targetKey = "q1:blk-jump:2:0";
    const versionedHash = "#review=" + encodeURIComponent(targetKey) + "&rev=5";

    // 1. 同版本新格式：聚焦题干并确保答案保持折叠（即便此前展开）
    const h = createTestHarness({ revisionId: 5, hash: versionedHash });
    const md = h.createMarkdownBlock("blk-jump");
    md.appendChild(h.createStemP("习题", " 1 第一题"));
    md.appendChild(h.createAnswerWrapper("答案与解析", { expanded: false }));
    const stem2 = h.createStemP("习题", " 2 第二题目标");
    md.appendChild(stem2);
    const ans2 = h.createAnswerWrapper("答案与解析", { expanded: true });
    md.appendChild(ans2);

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    assert.equal(stem2.scrolledCount, 1);
    assert.equal(stem2.focusedCount, 1);
    assert.equal(h.blockquotesApi.isExpanded(ans2), false, "answer must stay collapsed on #review= jump");
    const okNotice = h.shell.querySelector("[data-study-jump-notice]");
    assert.equal(okNotice ? okNotice.hidden : true, true);
    ctrl.destroy();

    // 2. 竞态场景：链接带 &rev=5，但文章在点击前已发布新版本 revisionId=6（且同 key 仍存在）-> 阻止跳题并展示可见可访问提示
    const hRace = createTestHarness({ revisionId: 6, hash: versionedHash });
    const mdRace = hRace.createMarkdownBlock("blk-jump");
    mdRace.appendChild(hRace.createStemP("习题", " 1 新插入第一题"));
    mdRace.appendChild(hRace.createAnswerWrapper("答案与解析", { expanded: false }));
    const stemRace2 = hRace.createStemP("习题", " 2 实际已位移的题");
    mdRace.appendChild(stemRace2);
    const ansRace2 = hRace.createAnswerWrapper("答案与解析", { expanded: false });
    mdRace.appendChild(ansRace2);

    const ctrlRace = DetailStudy.initDetailStudy({
        document: hRace.doc,
        window: hRace.win,
        shell: hRace.shell,
        blockquotes: hRace.blockquotesApi,
        store: hRace.store,
    });
    assert.equal(stemRace2.scrolledCount, 0, "revision race must NOT scroll to shifted question");
    assert.equal(stemRace2.focusedCount, 0);
    assert.equal(hRace.blockquotesApi.isExpanded(ansRace2), false);
    const raceNotice = hRace.shell.querySelector("[data-study-jump-notice]");
    assert.ok(raceNotice);
    assert.equal(raceNotice.hidden, false);
    assert.equal(raceNotice.getAttribute("role"), "status");
    assert.equal(raceNotice.getAttribute("aria-live"), "polite");
    assert.match(raceNotice.textContent, /未能定位原复习题/);

    // 点击关闭提示后隐藏
    raceNotice.querySelector("[data-study-jump-notice-dismiss]").click();
    assert.equal(raceNotice.hidden, true);
    ctrlRace.destroy();

    // 3. 严格新格式校验：重复 rev 字段与非法 rev / 非法编码一律拒绝
    const dupRev = DetailStudy.parseReviewHash("#review=" + encodeURIComponent(targetKey) + "&rev=5&rev=6");
    assert.equal(dupRev.valid, false);
    assert.equal(dupRev.reason, "duplicate_revision");
    const dupSameRev = DetailStudy.parseReviewHash("#review=" + encodeURIComponent(targetKey) + "&rev=5&rev=5");
    assert.equal(dupSameRev.valid, false);
    assert.equal(dupSameRev.reason, "duplicate_revision");
    assert.equal(DetailStudy.parseReviewHash("#review=" + encodeURIComponent(targetKey) + "&rev=0").valid, false);
    assert.equal(DetailStudy.parseReviewHash("#review=" + encodeURIComponent(targetKey) + "&rev=abc").valid, false);
    assert.equal(DetailStudy.parseReviewHash("#review=%E0%A4%A").valid, false);
    // 普通锚点返回 null，不干扰浏览器原生锚点
    assert.equal(DetailStudy.parseReviewHash("#sec-2"), null);
    assert.equal(DetailStudy.parseReviewHash(""), null);

    // 重复 rev 字段在详情页触发可见提示且不跳题
    const hDup = createTestHarness({ revisionId: 5, hash: "#review=" + encodeURIComponent(targetKey) + "&rev=5&rev=5" });
    const mdDup = hDup.createMarkdownBlock("blk-jump");
    mdDup.appendChild(hDup.createStemP("习题", " 1"));
    mdDup.appendChild(hDup.createAnswerWrapper("答案与解析"));
    const stemDup2 = hDup.createStemP("习题", " 2");
    mdDup.appendChild(stemDup2);
    mdDup.appendChild(hDup.createAnswerWrapper("答案与解析"));
    const ctrlDup = DetailStudy.initDetailStudy({
        document: hDup.doc,
        window: hDup.win,
        shell: hDup.shell,
        blockquotes: hDup.blockquotesApi,
        store: hDup.store,
    });
    assert.equal(stemDup2.scrolledCount, 0);
    assert.equal(hDup.shell.querySelector("[data-study-jump-notice]").hidden, false);
    ctrlDup.destroy();
});

test("UX-18 legacy unversioned #review= fails safe without provable current match or with conflicting older tuple, and guards ambiguous/missing targets while retaining normal anchors", () => {
    const targetKey = "q1:blk-leg:1:0";
    const legacyHash = "#review=" + encodeURIComponent(targetKey);

    // 1. 旧版无 &rev= 且本地存储无任何可证当前版本记录 -> fail-safe 不跳题并提示
    const hNoProof = createTestHarness({ revisionId: 5, hash: legacyHash });
    const mdNoProof = hNoProof.createMarkdownBlock("blk-leg");
    const stemNoProof = hNoProof.createStemP("习题", " 1 题目");
    mdNoProof.appendChild(stemNoProof);
    mdNoProof.appendChild(hNoProof.createAnswerWrapper("答案与解析"));
    const ctrlNoProof = DetailStudy.initDetailStudy({
        document: hNoProof.doc,
        window: hNoProof.win,
        shell: hNoProof.shell,
        blockquotes: hNoProof.blockquotesApi,
        store: hNoProof.store,
    });
    assert.equal(stemNoProof.scrolledCount, 0);
    assert.equal(hNoProof.shell.querySelector("[data-study-jump-notice]").hidden, false);
    ctrlNoProof.destroy();

    // 2. 旧版无 &rev=，本地存储明确存在当前版本记录且无旧版冲突 -> 允许安全跳题
    const hProven = createTestHarness({ revisionId: 5, hash: legacyHash });
    hProven.store.addReview(1, { page_id: 100, revision_id: 5, question_key: targetKey, label: "习题 1" });
    const mdProven = hProven.createMarkdownBlock("blk-leg");
    const stemProven = hProven.createStemP("习题", " 1 题目");
    mdProven.appendChild(stemProven);
    const ansProven = hProven.createAnswerWrapper("答案与解析", { expanded: false });
    mdProven.appendChild(ansProven);
    const ctrlProven = DetailStudy.initDetailStudy({
        document: hProven.doc,
        window: hProven.win,
        shell: hProven.shell,
        blockquotes: hProven.blockquotesApi,
        store: hProven.store,
    });
    assert.equal(stemProven.scrolledCount, 1);
    assert.equal(stemProven.focusedCount, 1);
    assert.equal(hProven.blockquotesApi.isExpanded(ansProven), false);
    ctrlProven.destroy();

    // 3. 旧版无 &rev=，即使存在当前版本记录，只要同时存在同题键的旧版冲突记录 -> fail-safe 不跳题
    const hConflict = createTestHarness({ revisionId: 5, hash: legacyHash });
    hConflict.store.addReview(1, { page_id: 100, revision_id: 4, question_key: targetKey, label: "习题 1" });
    hConflict.store.addReview(1, { page_id: 100, revision_id: 5, question_key: targetKey, label: "习题 1" });
    const mdConflict = hConflict.createMarkdownBlock("blk-leg");
    const stemConflict = hConflict.createStemP("习题", " 1 题目");
    mdConflict.appendChild(stemConflict);
    mdConflict.appendChild(hConflict.createAnswerWrapper("答案与解析"));
    const ctrlConflict = DetailStudy.initDetailStudy({
        document: hConflict.doc,
        window: hConflict.win,
        shell: hConflict.shell,
        blockquotes: hConflict.blockquotesApi,
        store: hConflict.store,
    });
    assert.equal(stemConflict.scrolledCount, 0);
    assert.equal(hConflict.shell.querySelector("[data-study-jump-notice]").hidden, false);
    ctrlConflict.destroy();

    // 4. 同页重复 blockId 导致歧义命中（2 个相同 questionKey）-> 阻止跳题并提示
    const hAmb = createTestHarness({ revisionId: 5, hash: legacyHash + "&rev=5" });
    const mdAmbA = hAmb.createMarkdownBlock("blk-leg");
    const stemAmbA = hAmb.createStemP("习题", " 1 A组");
    mdAmbA.appendChild(stemAmbA);
    mdAmbA.appendChild(hAmb.createAnswerWrapper("答案与解析"));
    const mdAmbB = hAmb.createMarkdownBlock("blk-leg");
    const stemAmbB = hAmb.createStemP("习题", " 1 B组");
    mdAmbB.appendChild(stemAmbB);
    mdAmbB.appendChild(hAmb.createAnswerWrapper("答案与解析"));
    const ctrlAmb = DetailStudy.initDetailStudy({
        document: hAmb.doc,
        window: hAmb.win,
        shell: hAmb.shell,
        blockquotes: hAmb.blockquotesApi,
        store: hAmb.store,
    });
    assert.equal(stemAmbA.scrolledCount, 0);
    assert.equal(stemAmbB.scrolledCount, 0);
    const ambNotice = hAmb.shell.querySelector("[data-study-jump-notice]");
    assert.equal(ambNotice.hidden, false);
    assert.match(ambNotice.textContent, /重复题组/);
    ctrlAmb.destroy();

    // 5. 修订后文章已无任何习题（甚至无 MyBlogBlockquotes）仍展示可见兜底提示
    const hZero = createTestHarness({ revisionId: 5, hash: "#review=q1%3Adeleted%3A1%3A0&rev=5" });
    const ctrlZero = DetailStudy.initDetailStudy({
        document: hZero.doc,
        window: hZero.win,
        shell: hZero.shell,
        blockquotes: null,
        store: hZero.store,
    });
    assert.equal(hZero.toolbar.hidden, true);
    const zeroNotice = hZero.shell.querySelector("[data-study-jump-notice]");
    assert.ok(zeroNotice);
    assert.equal(zeroNotice.hidden, false);
    // 切换到普通锚点时自动隐藏提示并保留普通锚点行为
    hZero.win.location.hash = "#normal-section";
    hZero.win.dispatchEvent("hashchange", {});
    assert.equal(zeroNotice.hidden, true);
    ctrlZero.destroy();
});

test("review marks persist across reload, isolate by revision_id, sync across tabs, and degrade gently when storage is disabled", () => {
    const sharedMap = new Map();

    // 1. 在 revision=5 下标记第 1 题
    const h1 = createTestHarness({ storageMap: sharedMap, revisionId: 5 });
    const md1 = h1.createMarkdownBlock("blk-rev");
    md1.appendChild(h1.createStemP("习题", " 1 版本测试题"));
    md1.appendChild(h1.createAnswerWrapper("答案与解析"));
    const c1 = DetailStudy.initDetailStudy({
        document: h1.doc,
        window: h1.win,
        shell: h1.shell,
        blockquotes: h1.blockquotesApi,
        store: h1.store,
    });
    c1.enterStudyMode();
    h1.shell.querySelector("[data-study-review-btn]").click();
    assert.equal(h1.shell.querySelector("[data-study-review-btn]").getAttribute("aria-pressed"), "true");

    // 2. 同 revision=5 刷新恢复，并验证跨标签页同步
    const h2 = createTestHarness({ storageMap: sharedMap, revisionId: 5 });
    const md2 = h2.createMarkdownBlock("blk-rev");
    md2.appendChild(h2.createStemP("习题", " 1 版本测试题"));
    md2.appendChild(h2.createAnswerWrapper("答案与解析"));
    const c2 = DetailStudy.initDetailStudy({
        document: h2.doc,
        window: h2.win,
        shell: h2.shell,
        blockquotes: h2.blockquotesApi,
        store: h2.store,
    });
    c2.enterStudyMode();
    const btn2 = h2.shell.querySelector("[data-study-review-btn]");
    assert.equal(btn2.getAttribute("aria-pressed"), "true");

    // 标签 1 取消标记，标签 2 收到 storage 事件后自动同步
    h1.shell.querySelector("[data-study-review-btn]").click();
    h2.win.dispatchEvent("storage", { key: "myblog:reading-reviews:v1:1" });
    assert.equal(btn2.getAttribute("aria-pressed"), "false");
    c1.destroy();
    c2.destroy();

    // 3. 重新标记 revision=5，再切换到新版本 revision=6：新版本不应点亮旧版本标记
    const h3 = createTestHarness({ storageMap: sharedMap, revisionId: 5 });
    h3.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-rev:1:0" });

    const hNewRev = createTestHarness({ storageMap: sharedMap, revisionId: 6 });
    const mdNew = hNewRev.createMarkdownBlock("blk-rev");
    mdNew.appendChild(hNewRev.createStemP("习题", " 1 新版题目"));
    mdNew.appendChild(hNewRev.createAnswerWrapper("答案与解析"));
    const cNew = DetailStudy.initDetailStudy({
        document: hNewRev.doc,
        window: hNewRev.win,
        shell: hNewRev.shell,
        blockquotes: hNewRev.blockquotesApi,
        store: hNewRev.store,
    });
    cNew.enterStudyMode();
    assert.equal(hNewRev.shell.querySelector("[data-study-review-btn]").getAttribute("aria-pressed"), "false");
    cNew.destroy();

    // 4. 存储禁用时给出温和提示，不谎报已保存
    const hNoStorage = createTestHarness({ storage: null, revisionId: 5 });
    const mdNo = hNoStorage.createMarkdownBlock("blk-no");
    mdNo.appendChild(hNoStorage.createStemP("习题", " 1 禁用存储测试"));
    mdNo.appendChild(hNoStorage.createAnswerWrapper("答案与解析"));
    const cNo = DetailStudy.initDetailStudy({
        document: hNoStorage.doc,
        window: hNoStorage.win,
        shell: hNoStorage.shell,
        blockquotes: hNoStorage.blockquotesApi,
        store: hNoStorage.store,
    });
    cNo.enterStudyMode();
    const btnNo = hNoStorage.shell.querySelector("[data-study-review-btn]");
    btnNo.click();
    assert.equal(btnNo.getAttribute("aria-pressed"), "false");
    assert.match(hNoStorage.statusEl.textContent, /禁止本地存储/);
    cNo.destroy();
});

function attachUx20ToolbarControls(h) {
    const reviewBar = h.createElement("div");
    reviewBar.setAttribute("data-study-review-bar", "");
    reviewBar.hidden = true;

    const prevBtn = h.createElement("button");
    prevBtn.setAttribute("data-study-review-prev", "");
    prevBtn.disabled = false;
    const currentBtn = h.createElement("button");
    currentBtn.setAttribute("data-study-review-current", "");
    const currentLabel = h.createElement("span");
    currentLabel.setAttribute("data-study-review-current-label", "");
    currentBtn.appendChild(currentLabel);
    const nextBtn = h.createElement("button");
    nextBtn.setAttribute("data-study-review-next", "");
    nextBtn.disabled = false;
    const completeBtn = h.createElement("button");
    completeBtn.setAttribute("data-study-review-complete", "");
    completeBtn.disabled = false;

    reviewBar.appendChild(prevBtn);
    reviewBar.appendChild(currentBtn);
    reviewBar.appendChild(nextBtn);
    reviewBar.appendChild(completeBtn);

    const undoBar = h.createElement("div");
    undoBar.setAttribute("data-study-review-undo-bar", "");
    undoBar.hidden = true;
    const undoText = h.createElement("span");
    undoText.setAttribute("data-study-review-undo-text", "");
    const undoBtn = h.createElement("button");
    undoBtn.setAttribute("data-study-review-undo", "");
    undoBtn.disabled = false;
    undoBar.appendChild(undoText);
    undoBar.appendChild(undoBtn);

    const doneBar = h.createElement("div");
    doneBar.setAttribute("data-study-review-done-bar", "");
    doneBar.hidden = true;
    const doneText = h.createElement("span");
    doneText.setAttribute("data-study-review-done-text", "");
    doneText.textContent = "本篇待复习题已全部完成";
    const doneUndoBtn = h.createElement("button");
    doneUndoBtn.setAttribute("data-study-review-done-undo", "");
    doneUndoBtn.hidden = true;
    doneUndoBtn.disabled = false;
    const centerLink = h.createElement("a");
    centerLink.setAttribute("data-study-review-center-link", "");
    centerLink.setAttribute("href", "/reading/?tab=review");
    doneBar.appendChild(doneText);
    doneBar.appendChild(doneUndoBtn);
    doneBar.appendChild(centerLink);

    h.toolbar.appendChild(reviewBar);
    h.toolbar.appendChild(undoBar);
    h.toolbar.appendChild(doneBar);

    return {
        reviewBar,
        prevBtn,
        currentBtn,
        currentLabel,
        nextBtn,
        completeBtn,
        undoBar,
        undoText,
        undoBtn,
        doneBar,
        doneText,
        doneUndoBtn,
        centerLink,
    };
}

test("UX-20 continuous review queue derives in article body order, enforces revision/uniqueness/connected guards, and stays hidden when ineligible", () => {
    // 1. 预览态或 revisionId=0 不派生队列
    const hPreview = createTestHarness({ readingEnabled: false, revisionId: 5 });
    const uiPreview = attachUx20ToolbarControls(hPreview);
    const mdP = hPreview.createMarkdownBlock("blk-p");
    mdP.appendChild(hPreview.createStemP("习题", " 1 预览题"));
    mdP.appendChild(hPreview.createAnswerWrapper("答案与解析"));
    hPreview.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-p:1:0", label: "习题 1" });
    const cPreview = DetailStudy.initDetailStudy({
        document: hPreview.doc,
        window: hPreview.win,
        shell: hPreview.shell,
        blockquotes: hPreview.blockquotesApi,
        store: hPreview.store,
    });
    cPreview.enterStudyMode();
    assert.equal(cPreview.getReviewQueue().length, 0);
    assert.equal(uiPreview.reviewBar.hidden, true);
    cPreview.destroy();

    const hRev0 = createTestHarness({ readingEnabled: true, revisionId: 0 });
    const uiRev0 = attachUx20ToolbarControls(hRev0);
    const mdR0 = hRev0.createMarkdownBlock("blk-r0");
    mdR0.appendChild(hRev0.createStemP("习题", " 1 无效版本题"));
    mdR0.appendChild(hRev0.createAnswerWrapper("答案与解析"));
    hRev0.store.addReview(1, { page_id: 100, revision_id: 0, question_key: "q1:blk-r0:1:0", label: "习题 1" });
    const cRev0 = DetailStudy.initDetailStudy({
        document: hRev0.doc,
        window: hRev0.win,
        shell: hRev0.shell,
        blockquotes: hRev0.blockquotesApi,
        store: hRev0.store,
    });
    cRev0.enterStudyMode();
    assert.equal(cRev0.getReviewQueue().length, 0);
    assert.equal(uiRev0.reviewBar.hidden, true);
    cRev0.destroy();

    // 2. 多块正文顺序派生：故意逆序写入 store，同时掺入旧版本记录与重复 blockId 歧义题
    const h = createTestHarness({ revisionId: 8 });
    const ui = attachUx20ToolbarControls(h);
    const md1 = h.createMarkdownBlock("blk-a");
    md1.appendChild(h.createStemP("习题", " 1 第一题"));
    md1.appendChild(h.createAnswerWrapper("答案与解析"));
    md1.appendChild(h.createStemP("习题", " 2 第二题"));
    md1.appendChild(h.createAnswerWrapper("答案与解析"));

    const md2 = h.createMarkdownBlock("blk-b");
    const stemB1 = h.createStemP("例题", " 3 第三题");
    md2.appendChild(stemB1);
    md2.appendChild(h.createAnswerWrapper("例题解析", { kind: "example" }));

    // 重复 blockId 造成歧义键 q1:blk-dup:1:0 -> 必须排除出连续复习队列
    const mdDup1 = h.createMarkdownBlock("blk-dup");
    mdDup1.appendChild(h.createStemP("习题", " 9 歧义A"));
    mdDup1.appendChild(h.createAnswerWrapper("答案与解析"));
    const mdDup2 = h.createMarkdownBlock("blk-dup");
    mdDup2.appendChild(h.createStemP("习题", " 10 歧义B"));
    mdDup2.appendChild(h.createAnswerWrapper("答案与解析"));

    // 逆序写入 + 旧版本 rev=7 + 歧义键
    h.store.addReview(1, { page_id: 100, revision_id: 8, question_key: "q1:blk-b:1:0", label: "例题 3" });
    h.store.addReview(1, { page_id: 100, revision_id: 8, question_key: "q1:blk-a:1:0", label: "习题 1" });
    h.store.addReview(1, { page_id: 100, revision_id: 7, question_key: "q1:blk-a:2:0", label: "习题 2" });
    h.store.addReview(1, { page_id: 100, revision_id: 8, question_key: "q1:blk-dup:1:0", label: "习题 9" });

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    // 未开启学习模式时隐藏连续复习条
    assert.equal(ui.reviewBar.hidden, true);
    assert.equal(ctrl.getReviewQueue().length, 0);

    ctrl.enterStudyMode();
    const queue = ctrl.getReviewQueue();
    assert.deepEqual(
        queue.map((q) => q.questionKey),
        ["q1:blk-a:1:0", "q1:blk-b:1:0"]
    );
    assert.equal(ui.reviewBar.hidden, false);
    assert.equal(ui.currentLabel.textContent, "1/2 · 习题 1");
    assert.equal(ui.prevBtn.disabled, true);
    assert.equal(ui.nextBtn.disabled, false);

    // 若节点被移出正文，自动从队列过滤
    md2.removeChild(stemB1);
    assert.deepEqual(
        ctrl.getReviewQueue().map((q) => q.questionKey),
        ["q1:blk-a:1:0"]
    );
    ctrl.destroy();
});

test("UX-20 navigation collapses answers before focusing stem and never mutates URL hash", () => {
    const h = createTestHarness({ revisionId: 5, hash: "#keep-original-hash" });
    const ui = attachUx20ToolbarControls(h);
    const md = h.createMarkdownBlock("blk-nav");

    const stem1 = h.createStemP("习题", " 1 第一题");
    const ans1 = h.createAnswerWrapper("答案与解析", { expanded: true });
    md.appendChild(stem1);
    md.appendChild(ans1);

    const stem2 = h.createStemP("习题", " 2 第二题");
    const ans2 = h.createAnswerWrapper("答案与解析", { expanded: false });
    md.appendChild(stem2);
    md.appendChild(ans2);

    const stem3 = h.createStemP("习题", " 3 第三题");
    const ans3 = h.createAnswerWrapper("答案与解析", { expanded: false });
    md.appendChild(stem3);
    md.appendChild(ans3);

    h.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-nav:1:0", label: "习题 1" });
    h.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-nav:3:0", label: "习题 3" });

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    ctrl.enterStudyMode();
    assert.equal(ui.currentLabel.textContent, "1/2 · 习题 1");
    assert.equal(stem1.classList.contains("is-current-review"), true);

    // 人工先展开第 3 题答案，再点「下一题」-> 必须先收起第 3 题答案再聚焦题干，且不改 hash
    h.blockquotesApi.setExpanded(ans3, true);
    ui.nextBtn.click();
    assert.equal(h.blockquotesApi.isExpanded(ans3), false, "next must collapse target answer before focusing");
    assert.equal(stem3.scrolledCount, 1);
    assert.equal(stem3.focusedCount, 1);
    assert.equal(stem3.classList.contains("is-current-review"), true);
    assert.equal(stem1.classList.contains("is-current-review"), false);
    assert.equal(ui.currentLabel.textContent, "2/2 · 习题 3");
    assert.equal(ui.prevBtn.disabled, false);
    assert.equal(ui.nextBtn.disabled, true);
    assert.equal(h.win.location.hash, "#keep-original-hash");

    // 再次展开第 3 题答案，点中间题号按钮重新定位 -> 也必须先收起答案再聚焦
    h.blockquotesApi.setExpanded(ans3, true);
    ui.currentBtn.click();
    assert.equal(h.blockquotesApi.isExpanded(ans3), false);
    assert.equal(stem3.scrolledCount, 2);
    assert.equal(h.win.location.hash, "#keep-original-hash");

    // 展开第 1 题答案，点「上一题」-> 强制收起第 1 题答案并切回
    h.blockquotesApi.setExpanded(ans1, true);
    ui.prevBtn.click();
    assert.equal(h.blockquotesApi.isExpanded(ans1), false);
    assert.equal(stem1.scrolledCount, 1);
    assert.equal(ui.currentLabel.textContent, "1/2 · 习题 1");
    assert.equal(h.win.location.hash, "#keep-original-hash");

    ctrl.destroy();
});

test("UX-20 complete advances to successor without skipping, falls back to predecessor, enters wrap-up on last item, and single-step undo preserves marked_at and label", () => {
    const h = createTestHarness({ revisionId: 5 });
    const ui = attachUx20ToolbarControls(h);
    const md = h.createMarkdownBlock("blk-flow");

    const stem1 = h.createStemP("习题", " 1 第一题");
    const ans1 = h.createAnswerWrapper("答案与解析", { expanded: true });
    md.appendChild(stem1);
    md.appendChild(ans1);

    const stem2 = h.createStemP("习题", " 2 第二题");
    const ans2 = h.createAnswerWrapper("答案与解析", { expanded: false });
    md.appendChild(stem2);
    md.appendChild(ans2);

    const stem3 = h.createStemP("习题", " 3 第三题");
    const ans3 = h.createAnswerWrapper("答案与解析", { expanded: true });
    md.appendChild(stem3);
    md.appendChild(ans3);

    const ts1 = "2026-12-10T08:00:00.000Z";
    const ts2 = "2026-12-11T09:00:00.000Z";
    const ts3 = "2026-12-12T10:30:00.000Z";
    h.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-flow:1:0", label: "习题 1", marked_at: ts1 });
    h.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-flow:2:0", label: "习题 2", marked_at: ts2 });
    h.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-flow:3:0", label: "习题 3", marked_at: ts3 });
    // 旧版本同题键记录：完成当前版本绝不可误删旧版本记录
    h.store.addReview(1, { page_id: 100, revision_id: 4, question_key: "q1:blk-flow:1:0", label: "习题 1", marked_at: ts1 });

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: h.store,
    });

    ctrl.enterStudyMode();
    assert.equal(ui.currentLabel.textContent, "1/3 · 习题 1");

    // 完成第 1 题（先故意展开第 2 题答案检验防剧透）-> 应精确落到原后继第 2 题（不跳题）并收起其答案
    h.blockquotesApi.setExpanded(ans2, true);
    ui.completeBtn.click();
    assert.equal(h.store.hasReview(1, 100, 5, "q1:blk-flow:1:0"), false);
    assert.equal(h.store.hasReview(1, 100, 4, "q1:blk-flow:1:0"), true, "must not remove older revision mark");
    assert.equal(ui.currentLabel.textContent, "1/2 · 习题 2");
    assert.equal(h.blockquotesApi.isExpanded(ans2), false);
    assert.equal(stem2.scrolledCount, 1);
    assert.equal(ui.undoBar.hidden, false);
    assert.match(ui.undoText.textContent, /习题 1/);

    // 切到最后一项「习题 3」并完成 -> 无后继应回退聚焦前一项「习题 2」，同时单步撤销快照替换为「习题 3」
    ui.nextBtn.click();
    assert.equal(ui.currentLabel.textContent, "2/2 · 习题 3");
    ui.completeBtn.click();
    assert.equal(ui.currentLabel.textContent, "1/1 · 习题 2");
    assert.equal(stem2.scrolledCount, 2);
    assert.match(ui.undoText.textContent, /习题 3/);

    // 完成最后一题「习题 2」-> 进入全部完成收尾态，不退出学习模式，显示撤销与复习中心链接
    ui.completeBtn.click();
    assert.equal(ctrl.isActive(), true, "must stay in study mode after completing last question");
    assert.equal(ui.reviewBar.hidden, true);
    assert.equal(ui.undoBar.hidden, true);
    assert.equal(ui.doneBar.hidden, false);
    assert.equal(ui.doneUndoBtn.hidden, false);
    assert.equal(ui.centerLink.getAttribute("href"), "/reading/?tab=review");

    // 从收尾态点击撤销 -> 恢复「习题 2」及其原始 marked_at 与 label，收起答案并重新聚焦
    h.blockquotesApi.setExpanded(ans2, true);
    ui.doneUndoBtn.click();
    assert.equal(ui.doneBar.hidden, true);
    assert.equal(ui.reviewBar.hidden, false);
    assert.equal(ui.currentLabel.textContent, "1/1 · 习题 2");
    assert.equal(h.blockquotesApi.isExpanded(ans2), false);
    assert.equal(stem2.scrolledCount, 3);
    assert.equal(ctrl.hasUndoSnapshot(), false);

    const restoredList = h.store.listReviews(1, { page_id: 100, revision_id: 5 }).items;
    assert.equal(restoredList.length, 1);
    assert.equal(restoredList[0].question_key, "q1:blk-flow:2:0");
    assert.equal(restoredList[0].marked_at, ts2, "undo must preserve original marked_at");
    assert.equal(restoredList[0].label, "习题 2", "undo must preserve valid whitelisted label");

    // 退出学习模式：清理游标与撤销状态，100% 恢复 preStudyExpanded（ans1=true, ans2=false, ans3=true）
    ui.completeBtn.click();
    assert.equal(ctrl.hasUndoSnapshot(), true);
    h.toggleBtn.click();
    assert.equal(ctrl.isActive(), false);
    assert.equal(ctrl.hasUndoSnapshot(), false);
    assert.equal(ui.reviewBar.hidden, true);
    assert.equal(ui.undoBar.hidden, true);
    assert.equal(ui.doneBar.hidden, true);
    assert.equal(h.toolbar.classList.contains("is-review-sticky"), false);
    assert.equal(h.blockquotesApi.isExpanded(ans1), true);
    assert.equal(h.blockquotesApi.isExpanded(ans2), false);
    assert.equal(h.blockquotesApi.isExpanded(ans3), true);
    ctrl.destroy();
});

test("UX-20 handles write failure, already-removed race, and subscription re-entrancy without corrupting cursor or undo snapshot", () => {
    const sharedMap = new Map();
    const h = createTestHarness({ revisionId: 5, storageMap: sharedMap });
    const ui = attachUx20ToolbarControls(h);
    const md = h.createMarkdownBlock("blk-err");
    md.appendChild(h.createStemP("习题", " 1 第一题"));
    md.appendChild(h.createAnswerWrapper("答案与解析"));
    md.appendChild(h.createStemP("习题", " 2 第二题"));
    md.appendChild(h.createAnswerWrapper("答案与解析"));

    h.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-err:1:0", label: "习题 1" });
    h.store.addReview(1, { page_id: 100, revision_id: 5, question_key: "q1:blk-err:2:0", label: "习题 2" });

    let failRemove = true;
    let fakeNotRemoved = false;
    const wrappedStore = Object.assign({}, h.store, {
        removeReview(sid, q) {
            if (failRemove) {
                return { ok: false, reason: "quota_exceeded" };
            }
            if (fakeNotRemoved) {
                return { ok: true, removed: false, count: 2 };
            }
            return h.store.removeReview(sid, q);
        },
    });

    const ctrl = DetailStudy.initDetailStudy({
        document: h.doc,
        window: h.win,
        shell: h.shell,
        blockquotes: h.blockquotesApi,
        store: wrappedStore,
    });

    ctrl.enterStudyMode();
    assert.equal(ui.currentLabel.textContent, "1/2 · 习题 1");

    // 1. 写入失败（ok: false）：不误前进游标、不生成撤销快照、提示错误
    assert.equal(ctrl.completeCurrentReview(), false);
    assert.equal(ui.currentLabel.textContent, "1/2 · 习题 1");
    assert.equal(ctrl.hasUndoSnapshot(), false);
    assert.match(h.statusEl.textContent, /存储空间不足/);

    // 2. removeReview 返回 ok:true 但 removed:false：绝不误认为删除成功，不生成伪撤销快照
    failRemove = false;
    fakeNotRemoved = true;
    assert.equal(ctrl.completeCurrentReview(), false);
    assert.equal(ctrl.hasUndoSnapshot(), false);

    // 3. 恢复正常写入：成功完成并生成撤销快照，同页 subscribe 同步回流不得冲掉撤销快照
    fakeNotRemoved = false;
    assert.equal(ctrl.completeCurrentReview(), true);
    assert.equal(ctrl.hasUndoSnapshot(), true);
    assert.equal(ui.currentLabel.textContent, "1/1 · 习题 2");
    assert.equal(ui.undoBar.hidden, false);

    // 4. 跨标签页竞态：另一标签页已用更新的 marked_at 重新标记同一题时，撤销不得用旧快照覆盖
    // 通过独立 store 实例直接写共享 storageMap，模拟 storage 事件尚未送达本标签页前的竞态窗口
    const tabBStore = ReadingStore.createReadingStore({
        storage: {
            getItem(k) { return sharedMap.has(k) ? sharedMap.get(k) : null; },
            setItem(k, v) { sharedMap.set(String(k), String(v)); },
            removeItem(k) { sharedMap.delete(String(k)); },
        },
    });
    const newerMarkedAt = "2026-12-17T12:34:56.000Z";
    const reAdded = tabBStore.addReview(1, {
        page_id: 100,
        revision_id: 5,
        question_key: "q1:blk-err:1:0",
        label: "习题 1",
        marked_at: newerMarkedAt,
    });
    assert.equal(reAdded.ok, true);
    assert.equal(ctrl.hasUndoSnapshot(), true);
    assert.equal(ctrl.undoLastCompletedReview(), true);
    assert.equal(ctrl.hasUndoSnapshot(), false);
    const latestAfterUndo = h.store.listReviews(1, { page_id: 100, revision_id: 5 });
    const q1Record = latestAfterUndo.items.find((it) => it.question_key === "q1:blk-err:1:0");
    assert.equal(q1Record.marked_at, newerMarkedAt);

    ctrl.destroy();
});
