"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const DetailReadStore = require("../../myblog/static/js/detail-read-store.js");
const ReadingStore = require("../../myblog/static/js/reading-store.js");
const StudyTocProgress = require("../../myblog/static/discovery/js/study_toc_progress.js");

function createStudyTocHarness(options = {}) {
    class MockNode {
        constructor(nodeType, tagName = "") {
            this.nodeType = nodeType;
            this.tagName = tagName.toUpperCase();
            this.childNodes = [];
            this.parentNode = null;
            this.attrs = new Map();
            this.hidden = false;
            this._text = "";
            this._className = "";
        }
        get firstChild() { return this.childNodes[0] || null; }
        get className() { return this._className; }
        set className(v) { this._className = String(v || ""); }
        get textContent() {
            if (this.childNodes.length === 0) return this._text;
            return this.childNodes.map((c) => c.textContent).join("");
        }
        set textContent(v) {
            this.childNodes = [];
            this._text = String(v == null ? "" : v);
        }
        set innerHTML(_v) {
            throw new Error("innerHTML must never be used in study_toc_progress.js");
        }
        setAttribute(k, v) { this.attrs.set(k, String(v)); }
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
        matches(sel) {
            const tagAttr = /^([a-zA-Z0-9]+)\[([^\]=]+)="([^"]*)"\]$/.exec(sel);
            if (tagAttr) {
                return this.tagName === tagAttr[1].toUpperCase() && this.getAttribute(tagAttr[2]) === tagAttr[3];
            }
            if (sel.startsWith("[") && sel.endsWith("]")) {
                const inner = sel.slice(1, -1);
                const eqIdx = inner.indexOf("=");
                if (eqIdx === -1) return this.getAttribute(inner) !== null;
                return this.getAttribute(inner.slice(0, eqIdx)) === inner.slice(eqIdx + 1).replace(/^"|"$/g, "");
            }
            return this.tagName === sel.toUpperCase();
        }
        querySelectorAll(sel) {
            const out = [];
            const walk = (n) => {
                for (const c of n.childNodes) {
                    if (c.nodeType === 1) {
                        if (c.matches(sel)) out.push(c);
                        walk(c);
                    }
                }
            };
            walk(this);
            return out;
        }
        querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    }

    const createElement = (tag) => new MockNode(1, tag);
    const createElementNS = (_ns, tag) => new MockNode(1, tag);

    const container = createElement("div");
    const listEl = createElement("ol");
    listEl.setAttribute("data-study-toc-list", "1");
    if (options.siteId !== undefined && options.siteId !== null) {
        listEl.setAttribute("data-reading-site-id", String(options.siteId));
    }
    container.appendChild(listEl);

    const itemEls = [];
    for (const item of options.items || []) {
        const li = createElement("li");
        li.setAttribute("data-study-toc-item", "1");
        li.setAttribute("data-page-id", String(item.pageId));
        li.setAttribute("data-revision-id", String(item.revisionId));
        const stateEl = createElement("div");
        stateEl.setAttribute("data-study-toc-reading-state", "");
        stateEl.hidden = true;
        li.appendChild(stateEl);
        listEl.appendChild(li);
        itemEls.push({ li, stateEl, ...item });
    }

    const storageMap = options.storageMap || new Map();
    let getItemCalls = 0;
    let writeCalls = 0;
    const mockStorage = options.storage === null ? null : {
        getItem(k) {
            getItemCalls += 1;
            return storageMap.has(k) ? storageMap.get(k) : null;
        },
        setItem(k, v) {
            writeCalls += 1;
            storageMap.set(String(k), String(v));
        },
        removeItem(k) {
            writeCalls += 1;
            storageMap.delete(String(k));
        },
        clear() {
            throw new Error("localStorage.clear() must never be called");
        },
    };

    const winListeners = new Map();
    const win = {
        localStorage: mockStorage,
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
        listenerCount(type) {
            return (winListeners.get(type) || []).length;
        },
    };

    const doc = {
        createElement,
        createElementNS,
        querySelector: (sel) => container.querySelector(sel),
        querySelectorAll: (sel) => container.querySelectorAll(sel),
    };

    const readingStore = ReadingStore.createReadingStore({
        storage: mockStorage,
        eventTarget: win,
    });

    const controller = StudyTocProgress.createStudyTocProgressController({
        document: doc,
        window: win,
        detailReadStore: DetailReadStore,
        readingStore,
        storage: mockStorage,
    });

    return {
        container,
        listEl,
        itemEls,
        storageMap,
        mockStorage,
        win,
        doc,
        readingStore,
        controller,
        get getItemCalls() { return getItemCalls; },
        get writeCalls() { return writeCalls; },
        resetCounters() { getItemCalls = 0; writeCalls = 0; },
    };
}

test("study_toc_progress.js has zero innerHTML and zero inline style mutations", () => {
    const srcPath = path.join(__dirname, "../../myblog/static/discovery/js/study_toc_progress.js");
    const src = fs.readFileSync(srcPath, "utf8");
    assert.equal(/\.innerHTML\s*=/.test(src), false);
    assert.equal(/\.style\./.test(src), false);
});

test("renders exact priority matrix, revision isolation, review deduplication, and single-pass storage read without writes", () => {
    const storageMap = new Map();
    const setupStorage = {
        getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
        setItem: (k, v) => storageMap.set(String(k), String(v)),
        removeItem: (k) => storageMap.delete(String(k)),
    };
    const seedReading = ReadingStore.createReadingStore({ storage: setupStorage, eventTarget: null });

    // 手动已读：102（仅手动）、103（手动 + 46% + 3 题待复习）
    DetailReadStore.writeIds(1, new Set([102, 103]), { storage: setupStorage });

    // 自动阅读进度
    seedReading.saveProgress(1, { page_id: 103, revision_id: 10, anchor: "sec-2", article_ratio: 0.46 });
    seedReading.saveProgress(1, { page_id: 104, revision_id: 10, anchor: "sec-1", article_ratio: 0.464 });
    seedReading.saveProgress(1, { page_id: 105, revision_id: 10, anchor: "sec-1", article_ratio: 0.002 });
    seedReading.saveProgress(1, { page_id: 106, revision_id: 10, anchor: "", article_ratio: 1.0 });
    seedReading.saveProgress(1, { page_id: 107, revision_id: 10, anchor: "", article_ratio: 0.049 });
    seedReading.saveProgress(1, { page_id: 108, revision_id: 9, anchor: "sec-old", article_ratio: 0.6 });

    // 复习记录：直接写入含重复 question_key 与旧版本、跨站点的载荷，验证绝不误用 listReviews().total
    storageMap.set("myblog:reading-reviews:v1:1", JSON.stringify({
        version: 1,
        items: [
            { page_id: 103, revision_id: 10, question_key: "q1:a:1:0", marked_at: "2026-12-17T00:00:00.000Z" },
            { page_id: 103, revision_id: 10, question_key: "q1:a:1:0", marked_at: "2026-12-17T00:01:00.000Z" }, // 重复键
            { page_id: 103, revision_id: 10, question_key: "q1:a:2:0", marked_at: "2026-12-17T00:02:00.000Z" },
            { page_id: 103, revision_id: 10, question_key: "q1:a:3:0", marked_at: "2026-12-17T00:03:00.000Z" },
            { page_id: 103, revision_id: 9, question_key: "q1:old:1:0", marked_at: "2026-12-17T00:04:00.000Z" }, // 旧版本
            { page_id: 104, revision_id: 10, question_key: "q1:b:1:0", marked_at: "2026-12-17T00:05:00.000Z" },
            { page_id: 108, revision_id: 9, question_key: "q1:c:1:0", marked_at: "2026-12-17T00:06:00.000Z" }, // 旧版本
        ],
    }));
    storageMap.set("myblog:reading-reviews:v1:2", JSON.stringify({
        version: 1,
        items: [
            { page_id: 101, revision_id: 10, question_key: "q1:other-site:1:0", marked_at: "2026-12-17T00:00:00.000Z" },
        ],
    }));

    const h = createStudyTocHarness({
        siteId: 1,
        storageMap,
        items: [
            { pageId: 101, revisionId: 10 }, // 无状态 -> hidden
            { pageId: 102, revisionId: 10 }, // 手动已读 -> 已读
            { pageId: 103, revisionId: 10 }, // 手动已读 + 自动 46% + 3 题待复习(去重后) -> 已读 · 待复习 3 题
            { pageId: 104, revisionId: 10 }, // 自动 46% + 1 题待复习 -> 继续阅读 46% · 待复习 1 题
            { pageId: 105, revisionId: 10 }, // 有锚点取整 0% -> 继续阅读
            { pageId: 106, revisionId: 10 }, // 自动 100% -> 已读至 100%（不转已读）
            { pageId: 107, revisionId: 10 }, // 4.9% 无锚点 -> hidden
            { pageId: 108, revisionId: 10 }, // 本地进度和复习均为 rev=9 -> hidden
        ],
    });

    h.resetCounters();
    h.controller.mount(h.container);

    // 8 篇目录仅一次读取 3 个存储键，绝不逐行解析，绝不写入 localStorage
    assert.equal(h.getItemCalls, 3);
    assert.equal(h.writeCalls, 0);

    assert.equal(h.itemEls[0].stateEl.hidden, true);
    assert.equal(h.itemEls[0].stateEl.textContent, "");

    assert.equal(h.itemEls[1].stateEl.hidden, false);
    assert.equal(h.itemEls[1].stateEl.textContent, "已读");

    assert.equal(h.itemEls[2].stateEl.hidden, false);
    assert.equal(h.itemEls[2].stateEl.textContent, "已读·待复习 3 题");
    assert.doesNotMatch(h.itemEls[2].stateEl.textContent, /46%/);

    assert.equal(h.itemEls[3].stateEl.hidden, false);
    assert.equal(h.itemEls[3].stateEl.textContent, "继续阅读 46%·待复习 1 题");

    assert.equal(h.itemEls[4].stateEl.hidden, false);
    assert.equal(h.itemEls[4].stateEl.textContent, "继续阅读");

    assert.equal(h.itemEls[5].stateEl.hidden, false);
    assert.equal(h.itemEls[5].stateEl.textContent, "已读至 100%");
    assert.notEqual(h.itemEls[5].stateEl.textContent, "已读");

    assert.equal(h.itemEls[6].stateEl.hidden, true);
    assert.equal(h.itemEls[7].stateEl.hidden, true);

    h.controller.destroy();
});

test("preview mode without data-reading-site-id and corrupt/unavailable storage degrade silently without reads or writes", () => {
    const storageMap = new Map([
        ["myblog:detail-read:v1:1", "CORRUPT_VALUE!!"],
        ["myblog:reading-progress:v1:1", "{bad-json"],
        ["myblog:reading-reviews:v1:1", '{"version":999,"items":[]}'],
    ]);

    // 1. 预览态未声明 siteId：不读存储、全部 hidden
    const hPreview = createStudyTocHarness({
        siteId: null,
        storageMap,
        items: [{ pageId: 101, revisionId: 10 }],
    });
    hPreview.resetCounters();
    hPreview.controller.mount(hPreview.container);
    assert.equal(hPreview.getItemCalls, 0);
    assert.equal(hPreview.writeCalls, 0);
    assert.equal(hPreview.itemEls[0].stateEl.hidden, true);
    hPreview.controller.destroy();

    // 2. 坏数据降级：静默隐藏，绝不覆盖坏数据
    const hCorrupt = createStudyTocHarness({
        siteId: 1,
        storageMap,
        items: [{ pageId: 101, revisionId: 10 }],
    });
    hCorrupt.resetCounters();
    hCorrupt.controller.mount(hCorrupt.container);
    assert.equal(hCorrupt.writeCalls, 0);
    assert.equal(hCorrupt.itemEls[0].stateEl.hidden, true);
    assert.equal(storageMap.get("myblog:detail-read:v1:1"), "CORRUPT_VALUE!!");
    hCorrupt.controller.destroy();

    // 3. 存储禁用
    const hDisabled = createStudyTocHarness({
        siteId: 1,
        storage: null,
        items: [{ pageId: 101, revisionId: 10 }],
    });
    hDisabled.controller.mount(hDisabled.container);
    assert.equal(hDisabled.itemEls[0].stateEl.hidden, true);
    hDisabled.controller.destroy();
});

test("idempotent mount avoids duplicate subscriptions and syncs on readingStore, manual-read storage, and pageshow events", () => {
    const h = createStudyTocHarness({
        siteId: 1,
        items: [{ pageId: 201, revisionId: 5 }],
    });

    // 多次模拟 AJAX 局部替换后重复挂载，监听数不得增长
    h.controller.mount(h.container);
    h.controller.mount(h.container);
    h.controller.mount(h.container);
    assert.equal(h.win.listenerCount("pageshow"), 1);
    // 1 个来自 readingStore.subscribe，1 个来自 study_toc_progress 监听手动已读键
    assert.equal(h.win.listenerCount("storage"), 2);
    assert.equal(h.itemEls[0].stateEl.hidden, true);

    // 同页 readingStore 写入复习标记 -> 自动同步
    h.readingStore.addReview(1, { page_id: 201, revision_id: 5, question_key: "q1:b1:1:0", label: "习题 1" });
    assert.equal(h.itemEls[0].stateEl.hidden, false);
    assert.equal(h.itemEls[0].stateEl.textContent, "待复习 1 题");

    // 跨标签手动已读 storage 事件 -> 自动同步为「已读 · 待复习 1 题」
    DetailReadStore.writeIds(1, new Set([201]), { storage: h.mockStorage });
    h.win.dispatchEvent("storage", {
        key: "myblog:detail-read:v1:1",
        storageArea: h.mockStorage,
    });
    assert.equal(h.itemEls[0].stateEl.textContent, "已读·待复习 1 题");

    // BFCache pageshow 恢复 -> 重新读取最新状态
    DetailReadStore.writeIds(1, new Set(), { storage: h.mockStorage });
    h.storageMap.delete("myblog:reading-reviews:v1:1");
    h.win.dispatchEvent("pageshow", { persisted: true });
    assert.equal(h.itemEls[0].stateEl.hidden, true);

    h.controller.destroy();
    assert.equal(h.win.listenerCount("pageshow"), 0);
    assert.equal(h.win.listenerCount("storage"), 0);
});
