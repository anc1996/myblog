"use strict";

const assert = require("node:assert/strict");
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
            this._innerHTML = String(v == null ? "" : v);
            if (this._innerHTML.includes("data-study-review-label")) {
                const span = createElement("span");
                span.setAttribute("data-study-review-label", "");
                const m = this._innerHTML.match(/data-study-review-label[^>]*>([^<]*)</);
                span.textContent = m ? m[1] : "";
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

test("#review=<encoded_question_key> scrolls to stem without expanding the paired answer", () => {
    const targetKey = "q1:blk-jump:2:0";
    const h = createTestHarness({ hash: "#review=" + encodeURIComponent(targetKey) });
    const md = h.createMarkdownBlock("blk-jump");

    md.appendChild(h.createStemP("习题", " 1 第一题"));
    md.appendChild(h.createAnswerWrapper("答案与解析", { expanded: false }));

    const stem2 = h.createStemP("习题", " 2 第二题目标");
    md.appendChild(stem2);
    const ans2 = h.createAnswerWrapper("答案与解析", { expanded: false });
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
    ctrl.destroy();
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
