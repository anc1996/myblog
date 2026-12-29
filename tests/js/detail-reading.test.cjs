"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const ReadingStore = require("../../myblog/static/js/reading-store.js");
const DetailReading = require("../../myblog/static/js/detail-reading.js");
const ReadingCenter = require("../../myblog/static/js/reading-center.js");

function createMemoryStorage() {
    const map = new Map();
    let clearCalled = 0;
    return {
        getItem(k) { return map.has(k) ? map.get(k) : null; },
        setItem(k, v) { map.set(String(k), String(v)); },
        removeItem(k) { map.delete(String(k)); },
        clear() { clearCalled += 1; map.clear(); },
        get clearCalled() { return clearCalled; },
        keys() { return Array.from(map.keys()); },
    };
}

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

function createFakeClock(startMs = 1700000000000) {
    let now = startMs;
    let nextId = 1;
    const timers = new Map();

    function setTimeout(fn, delay = 0) {
        const id = nextId++;
        timers.set(id, { id, fn, runAt: now + Math.max(0, delay), interval: null });
        return id;
    }
    function clearTimeout(id) {
        timers.delete(id);
    }
    function setInterval(fn, interval = 1000) {
        const id = nextId++;
        const step = Math.max(1, interval);
        timers.set(id, { id, fn, runAt: now + step, interval: step });
        return id;
    }
    function clearInterval(id) {
        timers.delete(id);
    }
    function advance(ms) {
        const target = now + ms;
        while (true) {
            let earliest = null;
            for (const t of timers.values()) {
                if (t.runAt <= target && (!earliest || t.runAt < earliest.runAt)) {
                    earliest = t;
                }
            }
            if (!earliest) break;
            now = earliest.runAt;
            if (earliest.interval !== null) {
                earliest.runAt = now + earliest.interval;
            } else {
                timers.delete(earliest.id);
            }
            earliest.fn();
        }
        now = target;
    }
    return {
        now: () => now,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        advance,
    };
}

class MockNode {
    constructor(tagName, tracker) {
        this.nodeType = 1;
        this.tagName = String(tagName || "DIV").toUpperCase();
        this.childNodes = [];
        this.parentNode = null;
        this.attrs = new Map();
        this.listeners = new Map();
        this.classList = createClassList();
        this.hidden = false;
        this.disabled = false;
        this.checked = false;
        this.open = false;
        this.value = "";
        this._text = "";
        this._tracker = tracker || { innerHTMLSets: 0 };
        this._rectFn = null;
    }
    get firstChild() { return this.childNodes.length ? this.childNodes[0] : null; }
    get id() { return this.attrs.get("id") || ""; }
    set id(v) { this.attrs.set("id", String(v)); }
    get className() { return this.classList.toArray().join(" "); }
    set className(v) {
        this.classList = createClassList();
        String(v || "").split(/\s+/).filter(Boolean).forEach((c) => this.classList.add(c));
    }
    get textContent() {
        if (this.childNodes.length === 0) return this._text;
        return this.childNodes.map((c) => c.textContent).join("");
    }
    set textContent(v) {
        this.childNodes = [];
        this._text = String(v == null ? "" : v);
    }
    get innerHTML() { return ""; }
    set innerHTML(_v) {
        this._tracker.innerHTMLSets += 1;
        throw new Error("innerHTML must not be used");
    }
    setAttribute(k, v) { this.attrs.set(String(k), String(v)); }
    getAttribute(k) { return this.attrs.has(String(k)) ? this.attrs.get(String(k)) : null; }
    removeAttribute(k) { this.attrs.delete(String(k)); }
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
    replaceChild(newChild, oldChild) {
        const idx = this.childNodes.indexOf(oldChild);
        if (idx === -1) return this.appendChild(newChild);
        if (newChild.parentNode) newChild.parentNode.removeChild(newChild);
        oldChild.parentNode = null;
        newChild.parentNode = this;
        this.childNodes[idx] = newChild;
        return oldChild;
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
    dispatchEvent(evt) {
        const eventObj = Object.assign(
            {
                type: "",
                target: this,
                defaultPrevented: false,
                preventDefault() { this.defaultPrevented = true; },
            },
            evt
        );
        let cur = this;
        while (cur) {
            const arr = cur.listeners.get(eventObj.type) || [];
            for (const fn of arr.slice()) fn(eventObj);
            cur = cur.parentNode;
        }
        return eventObj;
    }
    getBoundingClientRect() {
        if (this._rectFn) return this._rectFn();
        return { top: 0, bottom: 0, height: 0, left: 0, right: 0, width: 0 };
    }
    matches(selector) {
        const parts = selector.split(",").map((s) => s.trim()).filter(Boolean);
        for (const sel of parts) {
            if (sel.startsWith(".")) {
                if (this.classList.contains(sel.slice(1))) return true;
            } else if (sel.startsWith("[")) {
                const m = /^\[([^\]=]+)(?:="([^"]*)")?\]$/.exec(sel);
                if (m) {
                    const val = this.getAttribute(m[1]);
                    if (m[2] !== undefined ? val === m[2] : val !== null) return true;
                }
            } else {
                const m = /^([a-zA-Z0-9]+)\[([^\]=]+)(?:="([^"]*)")?\]$/.exec(sel);
                if (m) {
                    if (this.tagName === m[1].toUpperCase()) {
                        const val = this.getAttribute(m[2]);
                        if (m[3] !== undefined ? val === m[3] : val !== null) return true;
                    }
                } else if (this.tagName === sel.toUpperCase()) {
                    return true;
                }
            }
        }
        return false;
    }
    closest(selector) {
        let cur = this;
        while (cur) {
            if (cur.matches(selector)) return cur;
            cur = cur.parentNode;
        }
        return null;
    }
    querySelectorAll(selector) {
        const res = [];
        const walk = (node) => {
            for (const child of node.childNodes) {
                if (child.matches(selector)) res.push(child);
                walk(child);
            }
        };
        walk(this);
        return res;
    }
    querySelector(selector) {
        return this.querySelectorAll(selector)[0] || null;
    }
}

function createDetailHarness(options = {}) {
    const clock = createFakeClock();
    const storage = options.storage || createMemoryStorage();
    const winListeners = new Map();
    const docListeners = new Map();
    const tracker = { innerHTMLSets: 0 };

    const siteId = options.siteId || 1;
    const pageId = options.pageId || 128;
    const revisionId = options.revisionId !== undefined ? options.revisionId : 10;
    const articleTop = options.articleTop !== undefined ? options.articleTop : 200;
    const articleHeight = options.articleHeight !== undefined ? options.articleHeight : 3000;
    const viewportHeight = options.viewportHeight || 800;
    const headerHeight = options.headerHeight !== undefined ? options.headerHeight : 64;
    const headingsSpec = options.headings || [
        { id: "sec-1", top: 300, text: "第一章 基础" },
        { id: "sec-2", top: 1300, text: "第二章 深入" },
        { id: "sec-3", top: 2300, text: "第三章 总结" },
    ];

    let scrollY = options.initialScrollY || 0;
    const scrollCalls = [];
    const navigatedUrls = [];
    const replaceStateCalls = [];

    const win = {
        innerHeight: viewportHeight,
        get scrollY() { return scrollY; },
        set scrollY(v) { scrollY = v; },
        location: {
            origin: "http://192.168.20.5:8000",
            pathname: "/blog/post-128/",
            search: options.search || "",
            hash: options.hash || "",
            assign(url) { navigatedUrls.push(url); },
        },
        history: {
            state: null,
            replaceState(_st, _title, url) {
                replaceStateCalls.push(url);
                const u = new URL(url, "http://192.168.20.5:8000");
                win.location.pathname = u.pathname;
                win.location.search = u.search;
                win.location.hash = u.hash;
            },
        },
        scrollTo(arg1, arg2) {
            const top = typeof arg1 === "object" && arg1 !== null ? arg1.top : arg2;
            scrollY = Math.max(0, Number(top) || 0);
            scrollCalls.push({ top: scrollY, raw: arg1 });
        },
        setTimeout: clock.setTimeout,
        clearTimeout: clock.clearTimeout,
        setInterval: clock.setInterval,
        clearInterval: clock.clearInterval,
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
        dispatch(type, evt = {}) {
            const arr = winListeners.get(type) || [];
            for (const fn of arr.slice()) fn(Object.assign({ type }, evt));
        },
    };

    const store = ReadingStore.createReadingStore({
        storage,
        eventTarget: win,
        now: clock.now,
    });
    win.MyBlogReadingStore = store;

    const body = new MockNode("body", tracker);
    const header = new MockNode("header", tracker);
    header.className = "site-header";
    header._rectFn = () => ({ top: 0, bottom: headerHeight, height: headerHeight });
    body.appendChild(header);

    const shell = new MockNode("div", tracker);
    shell.setAttribute("data-detail-shell", "");
    shell.setAttribute("data-reading-enabled", options.readingEnabled === false ? "0" : "1");
    shell.setAttribute("data-reading-site-id", String(siteId));
    shell.setAttribute("data-reading-page-id", String(pageId));
    shell.setAttribute("data-reading-revision-id", String(revisionId));
    body.appendChild(shell);

    const statusEl = new MockNode("div", tracker);
    statusEl.setAttribute("data-reading-status", "");
    shell.appendChild(statusEl);

    const resumeBanner = new MockNode("div", tracker);
    resumeBanner.setAttribute("data-reading-resume-banner", "");
    resumeBanner.hidden = true;
    const resumeText = new MockNode("span", tracker);
    resumeText.setAttribute("data-reading-resume-text", "");
    const resumeGoBtn = new MockNode("button", tracker);
    resumeGoBtn.setAttribute("data-reading-resume-go", "");
    const resumeDismissBtn = new MockNode("button", tracker);
    resumeDismissBtn.setAttribute("data-reading-resume-dismiss", "");
    resumeBanner.appendChild(resumeText);
    resumeBanner.appendChild(resumeGoBtn);
    resumeBanner.appendChild(resumeDismissBtn);
    shell.appendChild(resumeBanner);

    const bookmarkForm = new MockNode("form", tracker);
    bookmarkForm.setAttribute("data-reading-bookmark-form", "");
    bookmarkForm.setAttribute("data-bookmark-api-url", `/api/v1/reading/bookmarks/${pageId}/`);
    bookmarkForm.setAttribute("data-login-next-url", "/account/login/?next=/blog/post-128/");
    bookmarkForm.setAttribute("data-bookmarked", options.initialBookmarked ? "1" : "0");
    const csrfInput = new MockNode("input", tracker);
    csrfInput.setAttribute("name", "csrfmiddlewaretoken");
    csrfInput.value = "test-csrf-token";
    const bmInput = new MockNode("input", tracker);
    bmInput.setAttribute("data-reading-bookmark-input", "");
    bmInput.setAttribute("name", "bookmarked");
    bmInput.value = options.initialBookmarked ? "0" : "1";
    const bmBtn = new MockNode("button", tracker);
    bmBtn.setAttribute("data-reading-bookmark-btn", "");
    bmBtn.setAttribute("aria-pressed", options.initialBookmarked ? "true" : "false");
    const bmLabel = new MockNode("span", tracker);
    bmLabel.setAttribute("data-reading-bookmark-label", "");
    bmLabel.textContent = options.initialBookmarked ? "已收藏" : "收藏";
    bmBtn.appendChild(bmLabel);
    bookmarkForm.appendChild(csrfInput);
    bookmarkForm.appendChild(bmInput);
    bookmarkForm.appendChild(bmBtn);
    shell.appendChild(bookmarkForm);

    const articleStart = new MockNode("section", tracker);
    articleStart.id = "article-start";
    articleStart._rectFn = () => ({
        top: articleTop - scrollY,
        bottom: articleTop + articleHeight - scrollY,
        height: articleHeight,
    });
    shell.appendChild(articleStart);

    const idMap = new Map();
    idMap.set("article-start", articleStart);

    for (const h of headingsSpec) {
        const hEl = new MockNode("h2", tracker);
        hEl.id = h.id;
        hEl.textContent = h.text;
        hEl._rectFn = () => ({ top: h.top - scrollY, bottom: h.top + 36 - scrollY, height: 36 });
        articleStart.appendChild(hEl);
        idMap.set(h.id, hEl);
    }

    const articleEnd = new MockNode("div", tracker);
    articleEnd.id = "article-end";
    articleEnd._rectFn = () => ({
        top: articleTop + articleHeight - scrollY,
        bottom: articleTop + articleHeight - scrollY,
        height: 0,
    });
    articleStart.appendChild(articleEnd);
    idMap.set("article-end", articleEnd);

    const doc = {
        visibilityState: "visible",
        cookie: "csrftoken=cookie-csrf-token",
        documentElement: { scrollTop: 0, clientHeight: viewportHeight },
        body,
        createElement(tag) { return new MockNode(tag, tracker); },
        getElementById(id) { return idMap.get(id) || null; },
        querySelector(sel) { return body.querySelector(sel); },
        querySelectorAll(sel) { return body.querySelectorAll(sel); },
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
        dispatch(type, evt = {}) {
            const arr = docListeners.get(type) || [];
            for (const fn of arr.slice()) fn(Object.assign({ type }, evt));
        },
    };

    return {
        clock,
        storage,
        store,
        win,
        doc,
        shell,
        statusEl,
        resumeBanner,
        resumeText,
        resumeGoBtn,
        resumeDismissBtn,
        bookmarkForm,
        bmInput,
        bmBtn,
        bmLabel,
        scrollCalls,
        navigatedUrls,
        replaceStateCalls,
        tracker,
    };
}

test("有效阅读 15 秒门槛、30 秒无交互暂停与有效滚动要求", () => {
    const h = createDetailHarness();
    const ctrl = DetailReading.initDetailReading({
        window: h.win,
        document: h.doc,
        store: h.store,
        now: h.clock.now,
    });

    // 滚动超过 80px，但活跃时间仅 10 秒：不应写入
    h.win.scrollY = 600;
    h.win.dispatch("scroll");
    h.clock.advance(10000);
    assert.equal(h.store.getProgress(1, 128).item, null);

    // 超过 30 秒无任何交互：计时暂停，累计时长停在 10s + 30s? 实际我们在 10s 时没有交互，继续过 40s：
    // 注意上一次 scroll 在 t=0，t=10s 到 t=30s 期间仍处于 30s 窗口内，t>30s 才暂停。
    // 我们用独立场景精确验证无交互暂停：
    ctrl.destroy();

    const h2 = createDetailHarness();
    const ctrl2 = DetailReading.initDetailReading({
        window: h2.win,
        document: h2.doc,
        store: h2.store,
        now: h2.clock.now,
    });
    // 初始 5 秒无滚动
    h2.clock.advance(5000);
    assert.equal(h2.store.getProgress(1, 128).item, null);

    // 切到后台 40 秒不累加，且返回后已超过 30s 无交互
    h2.doc.visibilityState = "hidden";
    h2.doc.dispatch("visibilitychange");
    h2.clock.advance(40000);
    assert.equal(ctrl2.getState().activeReadingMs, 5000);
    assert.equal(h2.store.getProgress(1, 128).item, null);

    // 回到可见，但立刻再静置 40 秒不交互：前 30s 内累计，超过 30s 后停止
    h2.doc.visibilityState = "visible";
    h2.doc.dispatch("visibilitychange");
    // 仅过 6 秒（累计 11s），发生有效滚动 -> 仍未满 15s，不写
    h2.clock.advance(6000);
    h2.win.scrollY = 1400;
    h2.win.dispatch("scroll");
    h2.clock.advance(1000); // 12s，同时触发 800ms debounce
    assert.equal(h2.store.getProgress(1, 128).item, null);

    // 再过 4 秒（累计 16s >= 15s），触发写入
    h2.clock.advance(4000);
    const saved = h2.store.getProgress(1, 128).item;
    assert.ok(saved, "达标 15 秒且有效滚动后应写入进度");
    assert.equal(saved.page_id, 128);
    assert.equal(saved.revision_id, 10);
    assert.equal(saved.anchor, "sec-2");
    ctrl2.destroy();
});

test("30 秒无交互后明确暂停计时", () => {
    const h = createDetailHarness();
    const ctrl = DetailReading.initDetailReading({
        window: h.win,
        document: h.doc,
        store: h.store,
        now: h.clock.now,
        minActiveReadingMs: 40000, // 提高门槛以便观察 30s 暂停点
    });

    // 完全不交互推进 60 秒，活跃时长应停在 30 秒而非 60 秒
    h.clock.advance(60000);
    assert.equal(ctrl.getState().activeReadingMs, 30000);

    // 用户产生一次交互后再推进 10 秒，活跃时长增加到 40 秒
    h.win.dispatch("pointerdown");
    h.clock.advance(10000);
    assert.equal(ctrl.getState().activeReadingMs, 40000);
    ctrl.destroy();
});

test("短文达标 15 秒后无需强制滚动即可记录", () => {
    const h = createDetailHarness({ articleHeight: 500, viewportHeight: 800 });
    const ctrl = DetailReading.initDetailReading({
        window: h.win,
        document: h.doc,
        store: h.store,
        now: h.clock.now,
    });

    h.clock.advance(15000);
    const saved = h.store.getProgress(1, 128).item;
    assert.ok(saved, "短文满 15 秒应记录阅读进度");
    ctrl.destroy();
});

test("关闭 auto_record 或其他标签页关闭/清除后绝不写入或回写", () => {
    const h = createDetailHarness();
    h.store.setAutoRecord(1, false);
    const ctrl = DetailReading.initDetailReading({
        window: h.win,
        document: h.doc,
        store: h.store,
        now: h.clock.now,
    });

    h.win.scrollY = 1400;
    h.win.dispatch("scroll");
    h.clock.advance(20000);
    h.win.dispatch("pagehide");
    assert.equal(h.store.getProgress(1, 128).item, null);
    ctrl.destroy();

    // 场景 2：开启期间达标写入后，另一标签页清除进度并关闭 auto_record，旧标签 pagehide 不回写
    const h2 = createDetailHarness();
    const ctrl2 = DetailReading.initDetailReading({
        window: h2.win,
        document: h2.doc,
        store: h2.store,
        now: h2.clock.now,
    });
    h2.win.scrollY = 1400;
    h2.win.dispatch("scroll");
    h2.clock.advance(16000);
    assert.ok(h2.store.getProgress(1, 128).item);

    // 模拟另一标签页清除记录并关闭自动记录
    h2.store.clearProgress(1);
    h2.store.setAutoRecord(1, false);
    h2.win.dispatch("pagehide");
    assert.equal(h2.store.getProgress(1, 128).item, null);
    ctrl2.destroy();
});

test("目录锚点、section_ratio 与 article_ratio 精准计算", () => {
    const h = createDetailHarness({
        articleTop: 200,
        articleHeight: 3000,
        headerHeight: 64, // occlusion = 64 + 20 = 84
        headings: [
            { id: "sec-1", top: 300, text: "一" },
            { id: "sec-2", top: 1300, text: "二" },
            { id: "sec-3", top: 2300, text: "三" },
        ],
    });

    // readingLineY = 1716 + 84 = 1800 -> 在 sec-2 (1300..2300) 正中 (0.5)
    h.win.scrollY = 1716;
    const pos = DetailReading.computeReadingPosition(h.doc, h.win);
    assert.equal(pos.anchor, "sec-2");
    assert.equal(pos.section_ratio, 0.5);
    // article_ratio = (1800 - 200) / 3000 = 0.5333
    assert.equal(pos.article_ratio, 0.5333);
});

test("四级阅读位置恢复策略：同版本锚点 / 同版本比例 / 版本变更锚点 / 版本变更开头", () => {
    const h = createDetailHarness({
        articleTop: 200,
        articleHeight: 3000,
        headerHeight: 64, // occlusion = 84
        revisionId: 10,
    });

    // 1. 同 revision + 匹配锚点：sec-2(1300..2300) * 0.4 + 1300 - 84 = 1616
    const p1 = DetailReading.planRestoreTarget(
        { revision_id: 10, anchor: "sec-2", section_ratio: 0.4, article_ratio: 0.5 },
        10,
        h.doc,
        h.win
    );
    assert.equal(p1.strategy, "same_revision_anchor");
    assert.equal(p1.targetY, 1616);
    assert.equal(p1.isWarning, false);

    // 2. 同 revision + 无匹配锚点：200 + 0.5 * 3000 - 84 = 1616
    const p2 = DetailReading.planRestoreTarget(
        { revision_id: 10, anchor: "missing-sec", section_ratio: 0.4, article_ratio: 0.5 },
        10,
        h.doc,
        h.win
    );
    assert.equal(p2.strategy, "same_revision_ratio");
    assert.equal(p2.targetY, 1616);

    // 3. 版本变更 + 原锚点仍在：定位到原锚点开头 (1300 - 84 = 1216)，不套用 section_ratio
    const p3 = DetailReading.planRestoreTarget(
        { revision_id: 8, anchor: "sec-2", section_ratio: 0.9, article_ratio: 0.8 },
        10,
        h.doc,
        h.win
    );
    assert.equal(p3.strategy, "changed_revision_anchor");
    assert.equal(p3.targetY, 1216);
    assert.equal(p3.isWarning, true);

    // 4. 版本变更 + 原锚点不存在：定位正文开头 (200 - 84 = 116)
    const p4 = DetailReading.planRestoreTarget(
        { revision_id: 8, anchor: "deleted-sec", section_ratio: 0.9, article_ratio: 0.8 },
        10,
        h.doc,
        h.win
    );
    assert.equal(p4.strategy, "changed_revision_start");
    assert.equal(p4.targetY, 116);
    assert.equal(p4.isWarning, true);
});

test("?resume=1 自动恢复并清理 URL 参数，手动滚动即停止后续自动调整；普通直达展示轻提示条", () => {
    // A. ?resume=1 恢复 + 手动滚动中断延迟微调
    const h = createDetailHarness({ search: "?resume=1&from=center", revisionId: 10 });
    h.store.saveProgress(1, {
        page_id: 128,
        revision_id: 10,
        anchor: "sec-2",
        section_ratio: 0.4,
        article_ratio: 0.5,
    });

    const ctrl = DetailReading.initDetailReading({
        window: h.win,
        document: h.doc,
        store: h.store,
        now: h.clock.now,
    });

    assert.equal(h.scrollCalls.length, 1);
    assert.equal(h.scrollCalls[0].top, 1616);
    assert.equal(h.resumeBanner.hidden, true);
    assert.equal(h.win.location.search, "?from=center");

    // 用户手动滚轮，之后即使过完微调定时器也不再二次自动滚动
    h.win.scrollY = 500;
    h.win.dispatch("wheel");
    h.clock.advance(500);
    assert.equal(h.scrollCalls.length, 1);
    assert.equal(h.win.scrollY, 500);
    ctrl.destroy();

    // B. 普通直达（无 ?resume=1）：不强制滚动，展示「继续上次阅读」轻提示条
    const h2 = createDetailHarness({ search: "", revisionId: 10 });
    h2.store.saveProgress(1, {
        page_id: 128,
        revision_id: 10,
        anchor: "sec-2",
        section_ratio: 0.4,
        article_ratio: 0.5,
    });
    const ctrl2 = DetailReading.initDetailReading({
        window: h2.win,
        document: h2.doc,
        store: h2.store,
        now: h2.clock.now,
    });
    assert.equal(h2.scrollCalls.length, 0);
    assert.equal(h2.resumeBanner.hidden, false);
    assert.match(h2.resumeText.textContent, /第二章 深入/);

    // 点击继续上次阅读后执行恢复并隐藏提示条
    h2.resumeGoBtn.dispatchEvent({ type: "click" });
    assert.equal(h2.scrollCalls.length, 1);
    assert.equal(h2.resumeBanner.hidden, true);
    ctrl2.destroy();

    // C. URL 含显式 hash（含 #review=...）时，即使带 ?resume=1 也不抢占滚动
    const h3 = createDetailHarness({ search: "?resume=1", hash: "#review=q1%3Ablk%3A1%3A0", revisionId: 10 });
    h3.store.saveProgress(1, {
        page_id: 128,
        revision_id: 10,
        anchor: "sec-2",
        section_ratio: 0.4,
        article_ratio: 0.5,
    });
    const ctrl3 = DetailReading.initDetailReading({
        window: h3.win,
        document: h3.doc,
        store: h3.store,
        now: h3.clock.now,
    });
    assert.equal(h3.scrollCalls.length, 0);
    assert.equal(h3.resumeBanner.hidden, true);
    ctrl3.destroy();
});

test("每 5 秒节流写入与 pagehide 立即刷写最新位置", () => {
    const h = createDetailHarness();
    const ctrl = DetailReading.initDetailReading({
        window: h.win,
        document: h.doc,
        store: h.store,
        now: h.clock.now,
    });

    // 滚到 sec-2 并满 15 秒触发首次写入
    h.win.scrollY = 1400;
    h.win.dispatch("scroll");
    h.clock.advance(16000);
    const first = h.store.getProgress(1, 128).item;
    assert.equal(first.anchor, "sec-2");

    // 1 秒后继续滚到 sec-3（800ms debounce 到达时距上次写入 < 5s，处于节流期）
    h.clock.advance(1000);
    h.win.scrollY = 2400;
    h.win.dispatch("scroll");
    h.clock.advance(900);
    assert.equal(h.store.getProgress(1, 128).item.anchor, "sec-2");

    // 触发 pagehide 时立即刷写最新位置 sec-3
    h.win.dispatch("pagehide");
    const flushed = h.store.getProgress(1, 128).item;
    assert.equal(flushed.anchor, "sec-3");
    ctrl.destroy();
});

test("详情页收藏按钮渐进增强：成功更新、401 跳转登录、403/网络错误回滚", async () => {
    const requests = [];
    const h = createDetailHarness({ initialBookmarked: false });
    const ctrl = DetailReading.initDetailReading({
        window: h.win,
        document: h.doc,
        store: h.store,
        now: h.clock.now,
        fetch: async (url, init) => {
            requests.push({ url, init });
            return {
                ok: true,
                status: 200,
                async json() { return { status: "ok", page_id: 128, bookmarked: true }; },
            };
        },
    });

    await ctrl.handleBookmarkSubmit({ preventDefault() {} });
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/api/v1/reading/bookmarks/128/");
    assert.equal(requests[0].init.headers["X-CSRFToken"], "test-csrf-token");
    assert.deepEqual(JSON.parse(requests[0].init.body), { bookmarked: true });
    assert.equal(h.bmBtn.getAttribute("aria-pressed"), "true");
    assert.equal(h.bmLabel.textContent, "已收藏");
    assert.equal(h.bmInput.value, "0");
    ctrl.destroy();

    // 401 -> 回滚并跳转登录页
    const h401 = createDetailHarness({ initialBookmarked: false });
    const ctrl401 = DetailReading.initDetailReading({
        window: h401.win,
        document: h401.doc,
        store: h401.store,
        now: h401.clock.now,
        fetch: async () => ({ ok: false, status: 401, async json() { return {}; } }),
    });
    await ctrl401.handleBookmarkSubmit({ preventDefault() {} });
    assert.equal(h401.bmBtn.getAttribute("aria-pressed"), "false");
    assert.deepEqual(h401.navigatedUrls, ["/account/login/?next=/blog/post-128/"]);
    ctrl401.destroy();

    // 403 / 网络异常 -> 回滚并提示警告
    const hErr = createDetailHarness({ initialBookmarked: true });
    const ctrlErr = DetailReading.initDetailReading({
        window: hErr.win,
        document: hErr.doc,
        store: hErr.store,
        now: hErr.clock.now,
        fetch: async () => { throw new Error("offline"); },
    });
    await ctrlErr.handleBookmarkSubmit({ preventDefault() {} });
    assert.equal(hErr.bmBtn.getAttribute("aria-pressed"), "true");
    assert.equal(hErr.bmLabel.textContent, "已收藏");
    assert.equal(hErr.statusEl.classList.contains("is-warning"), true);
    ctrlErr.destroy();
});

test("reading-center 分批 <= 50 核验 page_ids", async () => {
    const rawIds = [];
    for (let i = 1; i <= 125; i++) rawIds.push(i);
    rawIds.push(1, 2, -5, "bad", 0); // 重复与非法值应去重过滤

    const sentBatches = [];
    const res = await ReadingCenter.resolvePagesInBatches(rawIds, {
        resolveApiUrl: "/api/v1/reading/resolve/",
        csrfToken: "tok-1",
        fetch: async (url, init) => {
            assert.equal(url, "/api/v1/reading/resolve/");
            assert.equal(init.headers["X-CSRFToken"], "tok-1");
            const body = JSON.parse(init.body);
            assert.ok(body.page_ids.length <= 50, "每批不得超过 50 个 page_id");
            sentBatches.push(body.page_ids);
            return {
                ok: true,
                status: 200,
                async json() {
                    return {
                        status: "ok",
                        items: body.page_ids.slice(0, 2).map((pid) => ({
                            page_id: pid,
                            revision_id: 3,
                            title: `文章 ${pid}`,
                            url: `/blog/p-${pid}/`,
                            authored_on: "2026-12-16",
                        })),
                    };
                },
            };
        },
    });

    assert.equal(res.ok, true);
    assert.equal(res.batchesSent, 3);
    assert.deepEqual(sentBatches.map((b) => b.length), [50, 50, 25]);
    assert.equal(res.resolvedMap.size, 6);
});

test("reading-center 严禁 innerHTML，安全转义接口标题、拦截危险 URL、隐藏未返回页面旧标题并标示版本变更", () => {
    // 静态审计：源码绝不包含 innerHTML
    const srcPath = path.join(__dirname, "../../myblog/static/js/reading-center.js");
    const src = fs.readFileSync(srcPath, "utf8");
    assert.equal(/\.innerHTML\s*=/.test(src), false, "reading-center.js 源码严禁使用 innerHTML 赋值");

    const tracker = { innerHTMLSets: 0 };
    const doc = { createElement: (tag) => new MockNode(tag, tracker) };
    const win = { location: { origin: "http://192.168.20.5:8000" } };

    // 1. 继续阅读列表：包含正常 XSS payload 标题、javascript: 危险 URL、未返回页面
    const contContainer = new MockNode("div", tracker);
    const entries = [
        { page_id: 10, revision_id: 5, anchor: "s1", section_ratio: 0.2, article_ratio: 0.45, updated_at: "2026-12-16T08:00:00.000Z" },
        { page_id: 20, revision_id: 1, anchor: "", section_ratio: 0, article_ratio: 0.2, updated_at: "2026-12-15T08:00:00.000Z" },
        { page_id: 30, revision_id: 2, anchor: "", section_ratio: 0, article_ratio: 0.3, updated_at: "2026-12-14T08:00:00.000Z" },
    ];
    const resolvedMap = new Map([
        [10, { page_id: 10, revision_id: 5, title: "<img src=x onerror=alert(1)>", url: "/blog/safe-10/", authored_on: "2026-12-01" }],
        [20, { page_id: 20, revision_id: 1, title: "危险链接测试", url: "javascript:alert(1)", authored_on: "" }],
        // 30 故意不返回（模拟下架/受限）
    ]);

    ReadingCenter.renderContinueList(doc, contContainer, entries, resolvedMap, {}, win);
    assert.equal(tracker.innerHTMLSets, 0);

    const items = contContainer.querySelectorAll("li");
    assert.equal(items.length, 3);

    // 第 1 条：同版本安全链接 ?resume=1，日期使用「成文于」，恶意标题只做 textContent
    const link10 = items[0].querySelector("a");
    assert.equal(link10.getAttribute("href"), "/blog/safe-10/?resume=1");
    assert.equal(link10.textContent, "<img src=x onerror=alert(1)>");
    assert.match(items[0].textContent, /成文于 2026-12-01/);
    assert.doesNotMatch(items[0].textContent, /发布于/);

    // 第 2 条：危险协议 URL 被拦截，按不可用安全清理渲染，无 <a> 链接
    assert.equal(items[1].querySelector("a"), null);
    assert.equal(items[1].classList.contains("is-unavailable"), true);

    // 第 3 条：未返回页面，不展示任何旧标题、无 <a> 链接，仅提供清理按钮
    assert.equal(items[2].querySelector("a"), null);
    assert.match(items[2].textContent, /编号 #30/);
    assert.ok(items[2].querySelector('[data-reading-remove-progress="30"]'));

    // 2. 待复习列表：按文章分组 + 旧版本降级为新版原文（无旧 #review=）+ 同版本生成带 &rev= 跳题链接
    const revContainer = new MockNode("div", tracker);
    const reviewItems = [
        { page_id: 10, revision_id: 4, question_key: "q1:blk-a:2:0", label: "习题 12", marked_at: "2026-12-16T08:00:00.000Z" },
        { page_id: 10, revision_id: 5, question_key: "q1:blk-a:3:0", label: "习题 14", marked_at: "2026-12-16T09:00:00.000Z" },
        { page_id: 30, revision_id: 2, question_key: "q1:blk-b:1:1", marked_at: "2026-12-16T07:00:00.000Z" },
    ];
    ReadingCenter.renderReviewList(doc, revContainer, reviewItems, resolvedMap, {}, win);
    assert.equal(tracker.innerHTMLSets, 0);

    const staleWarn = revContainer.querySelector("[data-review-stale-warning]");
    assert.ok(staleWarn, "revision_id 变更应显示原文更新提示");
    assert.match(staleWarn.textContent, /原文已更新/);

    const revRows = revContainer.querySelectorAll("li");
    // 旧版 rev=4：不得带 #review= 或 ?resume=1，降级为打开新版原文
    const oldRow = revRows.find((li) => li.getAttribute("data-revision-id") === "4");
    assert.ok(oldRow);
    const oldActionLink = oldRow.querySelector("a");
    assert.equal(oldActionLink.getAttribute("href"), "/blog/safe-10/");
    assert.equal(oldActionLink.textContent, "查看新版原文");

    // 同版本 rev=5：带 &rev=5 的跳题链接
    const curRow = revRows.find((li) => li.getAttribute("data-revision-id") === "5");
    assert.ok(curRow);
    const reviewLink = curRow.querySelector("a");
    assert.ok(reviewLink);
    assert.equal(reviewLink.getAttribute("href"), "/blog/safe-10/#review=q1%3Ablk-a%3A3%3A0&rev=5");
});

test("reading-center 独立清除：只清目标键，绝不调用 localStorage.clear() 也不影响其他键", async () => {
    const storage = createMemoryStorage();
    storage.setItem("myblog:detail-read:v1:1", JSON.stringify([999]));
    const store = ReadingStore.createReadingStore({ storage });

    store.saveProgress(1, { page_id: 10, revision_id: 5, anchor: "s1", section_ratio: 0.3, article_ratio: 0.4 });
    store.addReview(1, { page_id: 10, revision_id: 5, question_key: "q1:blk:1:0" });
    store.setAutoRecord(1, true);

    const tracker = { innerHTMLSets: 0 };
    const rootEl = new MockNode("section", tracker);
    rootEl.setAttribute("data-reading-center", "");
    rootEl.setAttribute("data-reading-site-id", "1");
    rootEl.setAttribute("data-resolve-api-url", "/api/v1/reading/resolve/");
    rootEl.setAttribute("data-active-tab", "continue");

    const toggle = new MockNode("input", tracker);
    toggle.setAttribute("data-reading-auto-record-toggle", "");
    const clearProgBtn = new MockNode("button", tracker);
    clearProgBtn.setAttribute("data-reading-clear-progress-confirm", "");
    const clearRevBtn = new MockNode("button", tracker);
    clearRevBtn.setAttribute("data-reading-clear-reviews-confirm", "");
    const contStatus = new MockNode("div", tracker);
    contStatus.setAttribute("data-reading-continue-status", "");
    const contList = new MockNode("div", tracker);
    contList.setAttribute("data-reading-continue-list", "");
    const revStatus = new MockNode("div", tracker);
    revStatus.setAttribute("data-reading-review-status", "");
    const revList = new MockNode("div", tracker);
    revList.setAttribute("data-reading-review-list", "");

    rootEl.appendChild(toggle);
    rootEl.appendChild(clearProgBtn);
    rootEl.appendChild(clearRevBtn);
    rootEl.appendChild(contStatus);
    rootEl.appendChild(contList);
    rootEl.appendChild(revStatus);
    rootEl.appendChild(revList);

    const doc = {
        cookie: "csrftoken=tok",
        createElement: (tag) => new MockNode(tag, tracker),
        querySelector: (sel) => (sel === "[data-reading-center]" ? rootEl : rootEl.querySelector(sel)),
    };
    const win = {
        location: { origin: "http://192.168.20.5:8000" },
        MyBlogReadingStore: store,
    };

    const ctrl = ReadingCenter.initReadingCenter({
        window: win,
        document: doc,
        rootEl,
        store,
        fetch: async () => ({
            ok: true,
            status: 200,
            async json() {
                return { status: "ok", items: [{ page_id: 10, revision_id: 5, title: "T", url: "/p/10/", authored_on: "" }] };
            },
        }),
    });
    await ctrl.ready;

    // 清除本机阅读记录：只删 progress，保留 reviews / prefs / detail-read
    clearProgBtn.dispatchEvent({ type: "click" });
    assert.equal(storage.clearCalled, 0);
    assert.equal(Object.keys(store.getProgress(1).items).length, 0);
    assert.equal(store.listReviews(1).items.length, 1);
    assert.equal(store.getPreferences(1).preferences.auto_record, true);
    assert.equal(storage.getItem("myblog:detail-read:v1:1"), JSON.stringify([999]));

    // 清除本机复习标记：只删 reviews，仍不调用 localStorage.clear()
    await ctrl.refreshReviewPanel();
    clearRevBtn.dispatchEvent({ type: "click" });
    assert.equal(storage.clearCalled, 0);
    assert.equal(store.listReviews(1).items.length, 0);
    assert.equal(storage.getItem("myblog:detail-read:v1:1"), JSON.stringify([999]));
    ctrl.destroy();
});

test("F5c: detail-reading 按 #review= 按需补载学习模式资源（无 hash 零请求、hashchange 去重、onerror 可重试）", () => {
    const appended = [];
    const head = {
        appendChild(node) {
            node.parentNode = head;
            appended.push(node);
        },
        removeChild(child) {
            const idx = appended.indexOf(child);
            if (idx !== -1) appended.splice(idx, 1);
            child.parentNode = null;
        },
    };
    const makeNode = (tag) => {
        const attrs = {};
        return {
            tagName: tag.toUpperCase(),
            attrs,
            parentNode: null,
            setAttribute(k, v) { attrs[k] = v; },
            getAttribute(k) { return attrs[k] ?? null; },
            removeChild(child) {
                const idx = appended.indexOf(child);
                if (idx !== -1) appended.splice(idx, 1);
                child.parentNode = null;
            },
        };
    };
    const listeners = {};
    const shellAttrs = {
        "data-reading-enabled": "1",
        "data-reading-site-id": "1",
        "data-reading-page-id": "42",
        "data-reading-revision-id": "7",
        "data-study-css-url": "/static/css/detail-study.css?v=20261217a",
        "data-study-js-url": "/static/js/detail-study.js?v=20261217a",
    };
    const shell = {
        getAttribute: (k) => shellAttrs[k] ?? null,
        querySelector: () => null,
    };
    const doc = {
        head,
        createElement: makeNode,
        querySelector(sel) {
            if (sel === "[data-detail-shell]") return shell;
            if (sel === 'link[data-study-lazy-css="1"]') return appended.find((n) => n.tagName === "LINK" && n.attrs["data-study-lazy-css"] === "1") || null;
            if (sel === 'script[data-study-lazy-js="1"]') return appended.find((n) => n.tagName === "SCRIPT" && n.attrs["data-study-lazy-js"] === "1") || null;
            return null;
        },
        getElementById: () => null,
        addEventListener: () => {},
        removeEventListener: () => {},
        documentElement: { scrollTop: 0 },
        body: { scrollTop: 0 },
        visibilityState: "visible",
    };
    const win = {
        location: { href: "http://192.168.20.5:18089/tech/plain/", hash: "" },
        addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
        removeEventListener(type, fn) {
            if (!listeners[type]) return;
            listeners[type] = listeners[type].filter((f) => f !== fn);
        },
        setInterval: () => 1,
        clearInterval: () => {},
        setTimeout: () => 1,
        clearTimeout: () => {},
        scrollY: 0,
    };
    const ctrl = DetailReading.initDetailReading({ window: win, document: doc, shell, store: null });
    assert.equal(appended.length, 0, "普通浏览无 #review= 时不应注入学习模式资源");

    win.location.hash = "#review=q1:blk:1:0";
    for (const fn of (listeners.hashchange || [])) fn();
    assert.equal(appended.length, 2, "出现 #review= 时应注入 CSS 与 JS");
    assert.equal(appended[0].href, "/static/css/detail-study.css?v=20261217a");
    assert.equal(appended[1].src, "/static/js/detail-study.js?v=20261217a");
    assert.equal(appended[1].async, false);

    // 重复触发 hashchange 不应重复注入
    for (const fn of (listeners.hashchange || [])) fn();
    assert.equal(appended.length, 2);

    // JS 加载失败后应移除失败 script 并允许下次重试
    const firstScript = appended[1];
    firstScript.onerror();
    assert.equal(appended.length, 1);
    for (const fn of (listeners.hashchange || [])) fn();
    assert.equal(appended.length, 2);
    assert.equal(appended[1].tagName, "SCRIPT");

    ctrl.destroy();
    assert.equal((listeners.hashchange || []).length, 0);
});
