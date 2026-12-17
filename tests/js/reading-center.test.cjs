"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");

const ReadingStore = require("../../myblog/static/js/reading-store.js");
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

function createDeferred() {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => {
        resolve = res;
        reject = rej;
    });
    return { promise, resolve, reject };
}

function createMockDom(activeTab = "review") {
    const docState = { activeElement: null };

    class MockEl {
        constructor(tagName) {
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
            this.focusCount = 0;
        }
        get firstChild() { return this.childNodes.length ? this.childNodes[0] : null; }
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
        set innerHTML(_v) { throw new Error("innerHTML must never be used"); }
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
        contains(other) {
            let cur = other;
            while (cur) {
                if (cur === this) return true;
                cur = cur.parentNode;
            }
            return false;
        }
        focus() {
            this.focusCount += 1;
            docState.activeElement = this;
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
            if (this.disabled) return;
            this.dispatchEvent({ type: "click" });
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

    const rootEl = new MockEl("section");
    rootEl.setAttribute("data-reading-center", "");
    rootEl.setAttribute("data-reading-site-id", "1");
    rootEl.setAttribute("data-resolve-api-url", "/api/v1/reading/resolve/");
    rootEl.setAttribute("data-active-tab", activeTab);

    const contCount = new MockEl("span");
    contCount.setAttribute("data-reading-tab-count", "continue");
    const revCount = new MockEl("span");
    revCount.setAttribute("data-reading-tab-count", "review");

    const autoToggle = new MockEl("input");
    autoToggle.setAttribute("data-reading-auto-record-toggle", "");
    const contSummary = new MockEl("p");
    contSummary.setAttribute("data-reading-continue-summary", "");
    const contConfirmDetails = new MockEl("details");
    contConfirmDetails.setAttribute("data-reading-confirm-clear", "progress");
    const clearProgBtn = new MockEl("button");
    clearProgBtn.setAttribute("data-reading-clear-progress-confirm", "");
    contConfirmDetails.appendChild(clearProgBtn);
    const clearProgDisabled = new MockEl("button");
    clearProgDisabled.setAttribute("data-reading-clear-disabled", "progress");
    clearProgDisabled.hidden = true;
    const clearProgReason = new MockEl("p");
    clearProgReason.setAttribute("data-reading-clear-guard-reason", "progress");
    clearProgReason.hidden = true;
    const contVerifyBanner = new MockEl("div");
    contVerifyBanner.setAttribute("data-reading-continue-verify-banner", "");
    contVerifyBanner.hidden = true;
    const contStatus = new MockEl("div");
    contStatus.setAttribute("data-reading-continue-status", "");
    contStatus.setAttribute("role", "status");
    contStatus.setAttribute("aria-live", "polite");
    const contList = new MockEl("div");
    contList.setAttribute("data-reading-continue-list", "");

    const revSummary = new MockEl("p");
    revSummary.setAttribute("data-reading-review-summary", "");
    const revConfirmDetails = new MockEl("details");
    revConfirmDetails.setAttribute("data-reading-confirm-clear", "reviews");
    const clearRevBtn = new MockEl("button");
    clearRevBtn.setAttribute("data-reading-clear-reviews-confirm", "");
    revConfirmDetails.appendChild(clearRevBtn);
    const clearRevDisabled = new MockEl("button");
    clearRevDisabled.setAttribute("data-reading-clear-disabled", "reviews");
    clearRevDisabled.hidden = true;
    const clearRevReason = new MockEl("p");
    clearRevReason.setAttribute("data-reading-clear-guard-reason", "reviews");
    clearRevReason.hidden = true;
    const revVerifyBanner = new MockEl("div");
    revVerifyBanner.setAttribute("data-reading-review-verify-banner", "");
    revVerifyBanner.hidden = true;
    const revStatus = new MockEl("div");
    revStatus.setAttribute("data-reading-review-status", "");
    revStatus.setAttribute("role", "status");
    revStatus.setAttribute("aria-live", "polite");
    const revList = new MockEl("div");
    revList.setAttribute("data-reading-review-list", "");

    [
        contCount, revCount,
        autoToggle, contSummary, contConfirmDetails, clearProgDisabled, clearProgReason,
        contVerifyBanner, contStatus, contList,
        revSummary, revConfirmDetails, clearRevDisabled, clearRevReason,
        revVerifyBanner, revStatus, revList,
    ].forEach((el) => rootEl.appendChild(el));

    const winListeners = new Map();
    const win = {
        location: { origin: "http://192.168.20.5:8000" },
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
        dispatchStorage(key) {
            const arr = (winListeners.get("storage") || []).slice();
            arr.forEach((fn) => fn({ key }));
        },
    };

    const doc = {
        cookie: "csrftoken=test-tok",
        get activeElement() { return docState.activeElement; },
        set activeElement(v) { docState.activeElement = v; },
        createElement(tag) { return new MockEl(tag); },
        querySelector(sel) { return sel === "[data-reading-center]" ? rootEl : rootEl.querySelector(sel); },
    };

    return {
        rootEl,
        win,
        doc,
        contSummary,
        contConfirmDetails,
        clearProgBtn,
        clearProgDisabled,
        clearProgReason,
        contVerifyBanner,
        contStatus,
        contList,
        revSummary,
        revConfirmDetails,
        clearRevBtn,
        clearRevDisabled,
        clearRevReason,
        revVerifyBanner,
        revStatus,
        revList,
    };
}

test("UX-17 resolvePagesInBatches: three-state per <=50 batch, empty batch & malformed payload => failed, missing in valid nonempty => unavailable", async () => {
    // 1. 分 2 批（50 + 5）：第 1 批合法非空（返回 1..48，缺失 49..50 => unavailable）；第 2 批返回 503 => failed
    const ids = [];
    for (let i = 1; i <= 55; i++) ids.push(i);

    let callIdx = 0;
    const partialRes = await ReadingCenter.resolvePagesInBatches(ids, {
        fetch: async (_url, init) => {
            callIdx += 1;
            const batch = JSON.parse(init.body).page_ids;
            if (callIdx === 1) {
                assert.equal(batch.length, 50);
                return {
                    ok: true,
                    status: 200,
                    async json() {
                        return {
                            status: "ok",
                            items: batch.slice(0, 48).map((pid) => ({
                                page_id: pid,
                                revision_id: 2,
                                title: `文章 ${pid}`,
                                url: `/p/${pid}/`,
                                authored_on: "2026-12-10",
                            })),
                        };
                    },
                };
            }
            assert.equal(batch.length, 5);
            return { ok: false, status: 503, async json() { return { status: "error" }; } };
        },
    });

    assert.equal(partialRes.ok, false);
    assert.equal(partialRes.batchesSent, 2);
    assert.equal(partialRes.failedBatches, 1);
    assert.equal(partialRes.availableIds.size, 48);
    assert.deepEqual(Array.from(partialRes.unavailableIds), [49, 50]);
    assert.deepEqual(Array.from(partialRes.failedIds), [51, 52, 53, 54, 55]);
    assert.equal(partialRes.statusByPageId.get(1), "available");
    assert.equal(partialRes.statusByPageId.get(49), "unavailable");
    assert.equal(partialRes.statusByPageId.get(51), "failed");

    // 2. 整批空响应保护：非空请求收到 HTTP 200 {status:"ok", items:[]} -> 必须全判 failed（后端查库失败亦返回空列表）
    const emptyRes = await ReadingCenter.resolvePagesInBatches([101, 102, 103], {
        fetch: async () => ({
            ok: true,
            status: 200,
            async json() { return { status: "ok", items: [] }; },
        }),
    });
    assert.equal(emptyRes.ok, false);
    assert.equal(emptyRes.error, "empty_batch");
    assert.equal(emptyRes.unavailableIds.size, 0);
    assert.deepEqual(Array.from(emptyRes.failedIds), [101, 102, 103]);

    // 3. 畸形响应（HTTP 204 / 非 ok 状态 / 缺少字段 / 不安全 URL / 跨源 URL / 非正 revision_id / 重复 page_id / 返回请求外陌生 page_id）一律整批按 failed 保护
    const malformedCases = [
        { ok: true, status: 204, async json() { return {}; } },
        { ok: true, status: 200, async json() { return { status: "degraded", items: [{ page_id: 1, revision_id: 2, title: "A", url: "/a/" }] }; } },
        { ok: true, status: 200, async json() { return { status: "ok", items: [{ page_id: 1, revision_id: 2, title: 123, url: "/a/" }] }; } },
        { ok: true, status: 200, async json() { return { status: "ok", items: [{ page_id: 999, revision_id: 2, title: "Foreign", url: "/f/" }] }; } },
        // 不安全协议 URL & 跨源 URL：连同同批合法项一起整批拒收
        {
            ok: true,
            status: 200,
            async json() {
                return {
                    status: "ok",
                    items: [
                        { page_id: 1, revision_id: 2, title: "Good", url: "/p/1/" },
                        { page_id: 2, revision_id: 2, title: "Evil", url: "javascript:alert(1)" },
                    ],
                };
            },
        },
        {
            ok: true,
            status: 200,
            async json() {
                return {
                    status: "ok",
                    items: [
                        { page_id: 1, revision_id: 2, title: "Good", url: "/p/1/" },
                        { page_id: 2, revision_id: 2, title: "CrossOrigin", url: "https://evil.example/p/2/" },
                    ],
                };
            },
        },
        {
            ok: true,
            status: 200,
            async json() {
                return {
                    status: "ok",
                    items: [
                        { page_id: 1, revision_id: 2, title: "BackslashRedirect", url: "/\\evil.example/p/1/" },
                    ],
                };
            },
        },
        {
            ok: true,
            status: 200,
            async json() {
                return {
                    status: "ok",
                    items: [
                        { page_id: 1, revision_id: 2, title: "ProtocolRelative", url: "//evil.example/p/1/" },
                    ],
                };
            },
        },
        // 非正或非数字 revision_id（0 / -1 / 字符串 / 缺失）一律整批拒收
        { ok: true, status: 200, async json() { return { status: "ok", items: [{ page_id: 1, revision_id: 0, title: "ZeroRev", url: "/p/1/" }] }; } },
        { ok: true, status: 200, async json() { return { status: "ok", items: [{ page_id: 1, revision_id: -3, title: "NegRev", url: "/p/1/" }] }; } },
        { ok: true, status: 200, async json() { return { status: "ok", items: [{ page_id: 1, revision_id: "2", title: "StrRev", url: "/p/1/" }] }; } },
        { ok: true, status: 200, async json() { return { status: "ok", items: [{ page_id: 1, title: "NoRev", url: "/p/1/" }] }; } },
        // 同批重复 page_id 一律整批拒收（拒绝接受任何一项）
        {
            ok: true,
            status: 200,
            async json() {
                return {
                    status: "ok",
                    items: [
                        { page_id: 1, revision_id: 2, title: "DupA", url: "/p/1/" },
                        { page_id: 1, revision_id: 2, title: "DupB", url: "/p/1/" },
                    ],
                };
            },
        },
    ];
    const mockWin = { location: { origin: "http://192.168.20.5:8000" } };
    for (const resp of malformedCases) {
        const res = await ReadingCenter.resolvePagesInBatches([1, 2], { window: mockWin, fetch: async () => resp });
        assert.equal(res.ok, false);
        assert.equal(res.resolvedMap.size, 0, "畸形批次绝不可部分写入 resolvedMap");
        assert.equal(res.unavailableIds.size, 0);
        assert.deepEqual(Array.from(res.failedIds), [1, 2]);
    }

    // 无 window 上下文时外部绝对 URL 同样拒收；有同源 window 时接受同源绝对 URL
    const noWinExternal = await ReadingCenter.resolvePagesInBatches([1], {
        fetch: async () => ({
            ok: true,
            status: 200,
            async json() {
                return { status: "ok", items: [{ page_id: 1, revision_id: 2, title: "Ext", url: "https://evil.example/p/1/" }] };
            },
        }),
    });
    assert.equal(noWinExternal.ok, false);
    assert.equal(noWinExternal.resolvedMap.size, 0);

    const sameOriginAbs = await ReadingCenter.resolvePagesInBatches([1], {
        window: mockWin,
        fetch: async () => ({
            ok: true,
            status: 200,
            async json() {
                return { status: "ok", items: [{ page_id: 1, revision_id: 2, title: "SameOrigin", url: "http://192.168.20.5:8000/p/1/" }] };
            },
        }),
    });
    assert.equal(sameOriginAbs.ok, true);
    assert.equal(sameOriginAbs.resolvedMap.get(1).url, "http://192.168.20.5:8000/p/1/");
});

test("UX-17 retry failed only, no delete on failed/pending, clear-all disabled when pending/failed, focus & live announcements", async () => {
    const storage = createMemoryStorage();
    const dom = createMockDom("continue");
    const store = ReadingStore.createReadingStore({ storage, eventTarget: dom.win });

    // 写入 52 篇继续阅读：前 50 篇（1..50）第 1 批；51, 52 第 2 批
    for (let pid = 1; pid <= 52; pid++) {
        store.saveProgress(1, {
            page_id: pid,
            revision_id: 4,
            anchor: "s1",
            section_ratio: 0.2,
            article_ratio: 0.5,
        });
    }

    const firstBatchDeferred = createDeferred();
    const retryDeferred = createDeferred();
    const firstBatchStarted = createDeferred();
    const retryStarted = createDeferred();
    const fetchCalls = [];

    const ctrl = ReadingCenter.initReadingCenter({
        window: dom.win,
        document: dom.doc,
        rootEl: dom.rootEl,
        store,
        fetch: async (_url, init) => {
            const batch = JSON.parse(init.body).page_ids;
            fetchCalls.push(batch);
            if (fetchCalls.length === 1) {
                firstBatchStarted.resolve(batch);
                return firstBatchDeferred.promise;
            }
            if (fetchCalls.length === 2) {
                // 第 2 批模拟 503 失败
                return { ok: false, status: 503, async json() { return {}; } };
            }
            // 第 3 次应是点击重试：仅包含失败的 2 个 ID
            retryStarted.resolve(batch);
            return retryDeferred.promise;
        },
    });

    // 初始 pending 态：清空按钮必须禁用且无法通过程序点击清空，且列表中绝无删除按钮
    assert.equal(dom.contConfirmDetails.hidden, true);
    assert.equal(dom.clearProgDisabled.hidden, false);
    assert.equal(dom.clearProgBtn.disabled, true);
    assert.equal(dom.contList.querySelectorAll("[data-reading-remove-progress]").length, 0);
    dom.clearProgBtn.dispatchEvent({ type: "click" });
    assert.equal(Object.keys(store.getProgress(1).items).length, 52, "pending 期间禁止清空");

    // 放行第 1 批（返回 49 篇，缺失 1 篇 => unavailable），第 2 批紧接着 503 => failed
    const batch1Ids = await firstBatchStarted.promise;
    const unavailableId = batch1Ids[batch1Ids.length - 1];
    firstBatchDeferred.resolve({
        ok: true,
        status: 200,
        async json() {
            return {
                status: "ok",
                items: batch1Ids.slice(0, batch1Ids.length - 1).map((pid) => ({
                    page_id: pid,
                    revision_id: 4,
                    title: `可访问文章 ${pid}`,
                    url: `/blog/p-${pid}/`,
                    authored_on: "2026-12-10",
                })),
            };
        },
    });
    await ctrl.ready;

    assert.equal(fetchCalls.length, 2);
    const failedBatchIds = fetchCalls[1];
    assert.equal(failedBatchIds.length, 2);

    // 部分失败态：核验异常条显示；清空按钮仍禁用；失败项绝无删除按钮；不可用项需行内二次确认
    assert.equal(dom.contVerifyBanner.hidden, false);
    assert.equal(dom.contConfirmDetails.hidden, true);
    assert.equal(dom.clearProgDisabled.hidden, false);
    assert.match(dom.clearProgReason.textContent, /核验失败/);
    dom.clearProgBtn.dispatchEvent({ type: "click" });
    assert.equal(Object.keys(store.getProgress(1).items).length, 52, "存在 failed 期间禁止清空");

    for (const fid of failedBatchIds) {
        const failedLi = dom.contList.querySelector(`li[data-page-id="${fid}"]`);
        assert.ok(failedLi);
        assert.equal(failedLi.getAttribute("data-verify-status"), "failed");
        assert.equal(failedLi.querySelector("button"), null, "failed 记录绝不得提供删除按钮");
        assert.equal(failedLi.querySelector("a"), null);
    }

    // 确认不可用项：提供单条清理按钮，点击后清理该条记录且不影响其他记录
    const unavailLi = dom.contList.querySelector(`li[data-page-id="${unavailableId}"]`);
    assert.ok(unavailLi);
    assert.equal(unavailLi.getAttribute("data-verify-status"), "unavailable");
    const cleanupBtn = unavailLi.querySelector(`[data-reading-remove-progress="${unavailableId}"]`);
    assert.ok(cleanupBtn);
    assert.equal(cleanupBtn.textContent, "清理本条记录");
    cleanupBtn.click();
    assert.equal(store.getProgress(1, unavailableId).item, null, "已确认不可用项可安全清理");
    // 清理确认不可用项后，failed 项与清空禁用保护仍完整保留
    assert.equal(dom.contConfirmDetails.hidden, true);
    assert.equal(dom.clearProgDisabled.hidden, false);

    // 聚焦重试按钮后触发重试：验证仅重发 failed IDs，且连点防重
    const retryBtn = dom.contVerifyBanner.querySelector("[data-reading-retry-verify]");
    retryBtn.focus();
    const retryPromise = ctrl.retryFailedContinue();
    // 核验中按钮禁用防连点
    const busyRetryBtn = dom.contVerifyBanner.querySelector("[data-reading-retry-verify]");
    assert.equal(busyRetryBtn.disabled, true);
    assert.equal(busyRetryBtn.getAttribute("aria-busy"), "true");
    ctrl.retryFailedContinue(); // 连点忽略
    const retriedBatch = await retryStarted.promise;
    assert.equal(fetchCalls.length, 3);
    assert.deepEqual(retriedBatch, failedBatchIds, "重试仅发送失败批次的 page_ids，绝不重发已核验项");

    retryDeferred.resolve({
        ok: true,
        status: 200,
        async json() {
            return {
                status: "ok",
                items: failedBatchIds.map((pid) => ({
                    page_id: pid,
                    revision_id: 4,
                    title: `已恢复文章 ${pid}`,
                    url: `/blog/p-${pid}/`,
                    authored_on: "2026-12-11",
                })),
            };
        },
    });
    await retryPromise;

    // 恢复成功：异常条隐藏、状态区恢复可见、清空恢复可用、live 区播报成功、焦点安全迁移至状态提示区
    assert.equal(dom.contVerifyBanner.hidden, true);
    assert.equal(dom.contStatus.classList.contains("sr-only"), false);
    assert.equal(dom.contConfirmDetails.hidden, false);
    assert.equal(dom.clearProgDisabled.hidden, true);
    assert.equal(dom.contStatus.classList.contains("is-success"), true);
    assert.match(dom.contStatus.textContent, /核验完成/);
    assert.equal(dom.doc.activeElement, dom.contStatus);
    ctrl.destroy();
});

test("UX-17 stale async response guard ignores out-of-order response after newer refresh", async () => {
    const storage = createMemoryStorage();
    const dom = createMockDom("continue");
    const store = ReadingStore.createReadingStore({ storage, eventTarget: dom.win });
    store.saveProgress(1, { page_id: 10, revision_id: 2, anchor: "", section_ratio: 0, article_ratio: 0.3 });

    const req1 = createDeferred();
    const req2 = createDeferred();
    let callCount = 0;

    const ctrl = ReadingCenter.initReadingCenter({
        window: dom.win,
        document: dom.doc,
        rootEl: dom.rootEl,
        store,
        fetch: async () => {
            callCount += 1;
            return callCount === 1 ? req1.promise : req2.promise;
        },
    });

    // 在第 1 次请求尚未返回时触发第 2 次刷新（例如跨标签页同步）
    const refresh2 = ctrl.refreshContinuePanel();

    // 第 2 次先返回成功
    req2.resolve({
        ok: true,
        status: 200,
        async json() {
            return {
                status: "ok",
                items: [{ page_id: 10, revision_id: 2, title: "最新标题", url: "/blog/new-10/", authored_on: "2026-12-16" }],
            };
        },
    });
    await refresh2;
    assert.match(dom.contList.textContent, /最新标题/);

    // 第 1 次迟到返回 503，绝不可覆盖第 2 次的新结果
    req1.resolve({ ok: false, status: 503, async json() { return {}; } });
    await ctrl.ready;
    assert.match(dom.contList.textContent, /最新标题/);
    assert.equal(dom.contVerifyBanner.hidden, true);
    ctrl.destroy();
});

test("UX-18 review labels, legacy fallback, repeated label disambiguation, changed/unknown revision degradation, and precise remove", async () => {
    const storage = createMemoryStorage();
    const dom = createMockDom("review");
    const store = ReadingStore.createReadingStore({ storage, eventTarget: dom.win });

    // 文章 104（rev=8）：多积木同版本重复「习题 17」
    store.addReview(1, { page_id: 104, revision_id: 8, question_key: "q1:blkA:17:0", label: "习题 17" });
    store.addReview(1, { page_id: 104, revision_id: 8, question_key: "q1:blkB:17:0", label: "习题 17" });
    // 文章 105（rev=5）：旧记录无 label，测试「原标记第 N 题」及材料小题回退
    store.addReview(1, { page_id: 105, revision_id: 5, question_key: "q1:legacy:3:0" });
    store.addReview(1, { page_id: 105, revision_id: 5, question_key: "q1:legacy:3:2" });
    // 文章 106（当前 rev=9）：同篇下旧版 rev=6 与新版 rev=9 共存，且均标记了「习题 14」
    store.addReview(1, { page_id: 106, revision_id: 6, question_key: "q1:b2:14:0", label: "习题 14" });
    store.addReview(1, { page_id: 106, revision_id: 9, question_key: "q1:b2:14:0", label: "习题 14" });
    // 文章 107（本地历史记录 revision_id=0 未知版本，服务端返回当前正整数版本 4）：必须降级不带旧 hash
    store.addReview(1, { page_id: 107, revision_id: 0, question_key: "q1:b1:1:0", label: "例题 23" });

    const ctrl = ReadingCenter.initReadingCenter({
        window: dom.win,
        document: dom.doc,
        rootEl: dom.rootEl,
        store,
        fetch: async () => ({
            ok: true,
            status: 200,
            async json() {
                return {
                    status: "ok",
                    items: [
                        { page_id: 104, revision_id: 8, title: "资料分析", url: "/notes/104/", authored_on: "2026-11-28" },
                        { page_id: 105, revision_id: 5, title: "言语理解", url: "/notes/105/", authored_on: "2026-11-12" },
                        { page_id: 106, revision_id: 9, title: "判断推理", url: "/notes/106/", authored_on: "2026-10-19" },
                        { page_id: 107, revision_id: 4, title: "本地版本未知文章", url: "/notes/107/", authored_on: "2026-10-01" },
                    ],
                };
            },
        }),
    });
    await ctrl.ready;

    // 1. 日期统一「成文于」，绝无「发布于」
    assert.match(dom.revList.textContent, /成文于 2026-11-28/);
    assert.doesNotMatch(dom.revList.textContent, /发布于/);

    // 2. 同篇同版本重复题号自动区分「题组 A / B」
    const group104 = dom.revList.querySelector('section[data-review-group-page-id="104"]');
    const labels104 = group104.querySelectorAll(".reading-review-question-label").map((el) => el.textContent);
    assert.deepEqual(labels104, ["习题 17 · 题组 A", "习题 17 · 题组 B"]);

    // 3. 旧格式无 label 回退「原标记第 N 题」
    const group105 = dom.revList.querySelector('section[data-review-group-page-id="105"]');
    const labels105 = group105.querySelectorAll(".reading-review-question-label").map((el) => el.textContent);
    assert.deepEqual(labels105, ["原标记第 3 题", "原标记第 3 题 · 小题（2）"]);

    // 4. 未知版本（rev=0）必须降级为打开原文，不得带 #review=
    const group107 = dom.revList.querySelector('section[data-review-group-page-id="107"]');
    const row107 = group107.querySelector("li");
    assert.equal(row107.querySelector("a").getAttribute("href"), "/notes/107/");
    assert.equal(row107.querySelector("a").textContent, "查看新版原文");
    assert.ok(row107.querySelector("[data-review-stale-warning]"));

    // 5. 同篇新旧版本共存：不同版本同名题号不误拼题组后缀；旧版降级无 #review=，新版保留 #review=...&rev=9
    const group106 = dom.revList.querySelector('section[data-review-group-page-id="106"]');
    const rows106 = group106.querySelectorAll("li");
    const oldRow106 = rows106.find((li) => li.getAttribute("data-revision-id") === "6");
    const newRow106 = rows106.find((li) => li.getAttribute("data-revision-id") === "9");
    assert.equal(oldRow106.querySelector(".reading-review-question-label").textContent, "习题 14");
    assert.equal(newRow106.querySelector(".reading-review-question-label").textContent, "习题 14");
    assert.equal(oldRow106.querySelector("a").getAttribute("href"), "/notes/106/");
    assert.equal(oldRow106.querySelector("a").textContent, "查看新版原文");
    assert.equal(
        newRow106.querySelector("a").getAttribute("href"),
        "/notes/106/#review=q1%3Ab2%3A14%3A0&rev=9"
    );
    assert.equal(newRow106.querySelector("a").textContent, "去复习");

    // 6. 精准移除旧标记：仅删除 rev=6，绝不影响同篇同题键的 rev=9 新标记
    const removeOldBtn = oldRow106.querySelector('[data-reading-remove-revision="6"]');
    removeOldBtn.click();
    assert.equal(store.hasReview(1, 106, 6, "q1:b2:14:0"), false);
    assert.equal(store.hasReview(1, 106, 9, "q1:b2:14:0"), true);
    ctrl.destroy();
});

test("UX-18 continue reading changed/unknown revision degrades to current article without ?resume=1", async () => {
    const storage = createMemoryStorage();
    const dom = createMockDom("continue");
    const store = ReadingStore.createReadingStore({ storage, eventTarget: dom.win });

    store.saveProgress(1, { page_id: 201, revision_id: 5, anchor: "s1", section_ratio: 0.5, article_ratio: 0.6 });
    store.saveProgress(1, { page_id: 202, revision_id: 3, anchor: "s2", section_ratio: 0.3, article_ratio: 0.4 });
    store.saveProgress(1, { page_id: 203, revision_id: 0, anchor: "s3", section_ratio: 0.1, article_ratio: 0.2 });

    const ctrl = ReadingCenter.initReadingCenter({
        window: dom.win,
        document: dom.doc,
        rootEl: dom.rootEl,
        store,
        fetch: async () => ({
            ok: true,
            status: 200,
            async json() {
                return {
                    status: "ok",
                    items: [
                        { page_id: 201, revision_id: 5, title: "同版本文章", url: "/p/201/", authored_on: "2026-12-15" },
                        { page_id: 202, revision_id: 7, title: "已修订文章", url: "/p/202/", authored_on: "2026-12-14" },
                        { page_id: 203, revision_id: 4, title: "本地版本未知文章", url: "/p/203/", authored_on: "2026-12-13" },
                    ],
                };
            },
        }),
    });
    await ctrl.ready;

    const li201 = dom.contList.querySelector('li[data-page-id="201"]');
    const li202 = dom.contList.querySelector('li[data-page-id="202"]');
    const li203 = dom.contList.querySelector('li[data-page-id="203"]');

    // 同版本：保留 ?resume=1 与「继续阅读」
    assert.equal(li201.querySelector("a").getAttribute("href"), "/p/201/?resume=1");
    assert.equal(li201.querySelectorAll("a")[1].textContent, "继续阅读");

    // 已修订 & 未知版本：不带 ?resume=1 与旧 hash，按钮文案降级为「查看新版原文」
    assert.equal(li202.querySelector("a").getAttribute("href"), "/p/202/");
    assert.equal(li202.querySelectorAll("a")[1].getAttribute("href"), "/p/202/");
    assert.equal(li202.querySelectorAll("a")[1].textContent, "查看新版原文");
    assert.ok(li202.querySelector("[data-continue-stale-warning]"));

    assert.equal(li203.querySelector("a").getAttribute("href"), "/p/203/");
    assert.equal(li203.querySelectorAll("a")[1].textContent, "查看新版原文");
    assert.ok(li203.querySelector("[data-continue-stale-warning]"));

    ctrl.destroy();
});

test("UX-17 missing rawStatus renders pending with no cleanup, and newly added IDs during IO or local write trigger follow-up verification", async () => {
    // 1. 直接渲染：传入 statusByPageId 但缺失某 page_id 时，必须按 pending 渲染且无清理按钮
    const domDirect = createMockDom("continue");
    const partialStatus = new Map([[10, "available"]]);
    const partialMeta = new Map([[10, { page_id: 10, revision_id: 2, title: "已核验", url: "/p/10/", authored_on: "" }]]);
    ReadingCenter.renderContinueList(
        domDirect.doc,
        domDirect.contList,
        [
            { page_id: 10, revision_id: 2, anchor: "", section_ratio: 0, article_ratio: 0.4, updated_at: "2026-12-16T08:00:00.000Z" },
            { page_id: 99, revision_id: 1, anchor: "", section_ratio: 0, article_ratio: 0.2, updated_at: "2026-12-16T09:00:00.000Z" },
        ],
        partialMeta,
        { statusByPageId: partialStatus },
        domDirect.win
    );
    const pendingLi = domDirect.contList.querySelector('li[data-page-id="99"]');
    assert.ok(pendingLi);
    assert.equal(pendingLi.getAttribute("data-verify-status"), "pending");
    assert.equal(pendingLi.querySelector("button"), null, "未核验条目绝不得显示清理/删除按钮");

    ReadingCenter.renderReviewList(
        domDirect.doc,
        domDirect.revList,
        [{ page_id: 99, revision_id: 1, question_key: "q1:b:1:0", label: "习题 1", marked_at: "2026-12-16T09:00:00.000Z" }],
        partialMeta,
        { statusByPageId: partialStatus },
        domDirect.win
    );
    const pendingGroup = domDirect.revList.querySelector('section[data-review-group-page-id="99"]');
    assert.ok(pendingGroup);
    assert.equal(pendingGroup.getAttribute("data-verify-status"), "pending");
    assert.equal(pendingGroup.querySelector("button"), null, "未核验题组绝不得显示清理按钮");

    // 2. IO 期间新写入的 page_id=20 会自动触发增量跟进核验，且后续本页本地写入 page_id=30 也会仅核验 [30]
    const storage = createMemoryStorage();
    const dom = createMockDom("continue");
    const store = ReadingStore.createReadingStore({ storage, eventTarget: dom.win });
    store.saveProgress(1, { page_id: 10, revision_id: 2, anchor: "", section_ratio: 0, article_ratio: 0.5 });

    const firstReq = createDeferred();
    const followupReq = createDeferred();
    const localWriteReq = createDeferred();
    const firstStarted = createDeferred();
    const followupStarted = createDeferred();
    const localWriteStarted = createDeferred();
    const batches = [];

    const ctrl = ReadingCenter.initReadingCenter({
        window: dom.win,
        document: dom.doc,
        rootEl: dom.rootEl,
        store,
        fetch: async (_url, init) => {
            const batch = JSON.parse(init.body).page_ids;
            batches.push(batch);
            if (batches.length === 1) {
                firstStarted.resolve(batch);
                return firstReq.promise;
            }
            if (batches.length === 2) {
                followupStarted.resolve(batch);
                return followupReq.promise;
            }
            localWriteStarted.resolve(batch);
            return localWriteReq.promise;
        },
    });

    try {
        await firstStarted.promise;
        assert.deepEqual(batches, [[10]]);

        // 在第 1 批尚未返回时，本地写入新增 page_id=20：必须展示为 pending、锁定清空、无清理按钮
        store.saveProgress(1, { page_id: 20, revision_id: 3, anchor: "", section_ratio: 0, article_ratio: 0.3 });
        const li20WhilePending = dom.contList.querySelector('li[data-page-id="20"]');
        assert.ok(li20WhilePending);
        assert.equal(li20WhilePending.getAttribute("data-verify-status"), "pending");
        assert.equal(li20WhilePending.querySelector("button"), null);
        assert.equal(dom.clearProgDisabled.hidden, false);

        // 放行第 1 批 [10]：应自动发起第 2 批仅核验新增的 [20]
        firstReq.resolve({
            ok: true,
            status: 200,
            async json() {
                return { status: "ok", items: [{ page_id: 10, revision_id: 2, title: "文章10", url: "/p/10/", authored_on: "" }] };
            },
        });
        await followupStarted.promise;
        assert.deepEqual(batches, [[10], [20]], "读取最新记录发现未核验的新 ID 必须自动跟进核验");

        followupReq.resolve({
            ok: true,
            status: 200,
            async json() {
                return { status: "ok", items: [{ page_id: 20, revision_id: 3, title: "文章20", url: "/p/20/", authored_on: "" }] };
            },
        });
        await ctrl.ready;
        assert.equal(dom.contList.querySelector('li[data-page-id="20"]').getAttribute("data-verify-status"), "available");
        assert.equal(dom.clearProgDisabled.hidden, true);

        // 空闲态下本地再写入 page_id=30：立即渲染 pending 并只核验 [30]
        store.saveProgress(1, { page_id: 30, revision_id: 1, anchor: "", section_ratio: 0, article_ratio: 0.1 });
        assert.equal(dom.contList.querySelector('li[data-page-id="30"]').getAttribute("data-verify-status"), "pending");
        await localWriteStarted.promise;
        assert.deepEqual(batches, [[10], [20], [30]]);
        localWriteReq.resolve({
            ok: true,
            status: 200,
            async json() {
                return { status: "ok", items: [{ page_id: 30, revision_id: 1, title: "文章30", url: "/p/30/", authored_on: "" }] };
            },
        });
        await new Promise((resolve) => setImmediate(resolve));
        assert.equal(dom.contList.querySelector('li[data-page-id="30"]').getAttribute("data-verify-status"), "available");
    } finally {
        ctrl.destroy();
    }
});

test("UX-17 seq increments before storage read so corrupt-storage early return blocks stale in-flight response", async () => {
    const storage = createMemoryStorage();
    const dom = createMockDom("continue");
    const store = ReadingStore.createReadingStore({ storage, eventTarget: dom.win });
    store.saveProgress(1, { page_id: 10, revision_id: 2, anchor: "", section_ratio: 0, article_ratio: 0.5 });

    const staleReq = createDeferred();
    const ctrl = ReadingCenter.initReadingCenter({
        window: dom.win,
        document: dom.doc,
        rootEl: dom.rootEl,
        store,
        fetch: async () => staleReq.promise,
    });

    // 在首轮请求尚未返回前，存储变为损坏 JSON，并触发一次刷新（走 corrupt_data 早退路径）
    storage.setItem("myblog:reading-progress:v1:1", "{corrupt-json");
    await ctrl.refreshContinuePanel();
    assert.match(dom.contList.textContent, /无法读取本机阅读记录/);
    assert.match(dom.contStatus.textContent, /格式异常/);

    // 随后旧请求迟到返回 200：因 seq 已在读存储前递增，必须被彻底忽略，绝不覆盖损坏提示
    staleReq.resolve({
        ok: true,
        status: 200,
        async json() {
            return { status: "ok", items: [{ page_id: 10, revision_id: 2, title: "过期幽灵标题", url: "/p/10/", authored_on: "" }] };
        },
    });
    await ctrl.ready;
    assert.match(dom.contList.textContent, /无法读取本机阅读记录/);
    assert.doesNotMatch(dom.contList.textContent, /过期幽灵标题/);
    ctrl.destroy();
});

test("UX-17 avoids contradictory/stale status announcements across recovery and unavailable retry outcomes", async () => {
    const storage = createMemoryStorage();
    const dom = createMockDom("continue");
    const store = ReadingStore.createReadingStore({ storage, eventTarget: dom.win });
    store.saveProgress(1, { page_id: 10, revision_id: 2, anchor: "", section_ratio: 0, article_ratio: 0.5 });
    store.saveProgress(1, { page_id: 11, revision_id: 2, anchor: "", section_ratio: 0, article_ratio: 0.5 });

    let phase = "fail_all";
    const ctrl = ReadingCenter.initReadingCenter({
        window: dom.win,
        document: dom.doc,
        rootEl: dom.rootEl,
        store,
        fetch: async (_url, init) => {
            const batch = JSON.parse(init.body).page_ids;
            if (phase === "fail_all") {
                return { ok: false, status: 503, async json() { return {}; } };
            }
            if (phase === "retry_partial_unavailable") {
                // 仅返回 10，11 确认不可用
                return {
                    ok: true,
                    status: 200,
                    async json() {
                        return {
                            status: "ok",
                            items: batch.filter((id) => id === 10).map((id) => ({
                                page_id: id,
                                revision_id: 2,
                                title: `文章 ${id}`,
                                url: `/p/${id}/`,
                                authored_on: "",
                            })),
                        };
                    },
                };
            }
            return {
                ok: true,
                status: 200,
                async json() {
                    return {
                        status: "ok",
                        items: batch.map((id) => ({
                            page_id: id,
                            revision_id: 2,
                            title: `文章 ${id}`,
                            url: `/p/${id}/`,
                            authored_on: "",
                        })),
                    };
                },
            };
        },
    });
    await ctrl.ready;
    assert.equal(dom.contStatus.classList.contains("is-warning"), true);
    assert.equal(dom.contVerifyBanner.hidden, false);
    assert.equal(
        dom.contStatus.classList.contains("sr-only"),
        true,
        "顶部核验异常条可见时，同义 live 状态区应使用 sr-only，避免视觉双重复告警"
    );
    assert.match(dom.contStatus.textContent, /核验失败/);

    // 1. 后续全量刷新恢复正常：必须清除旧的核验失败警告，避免残留矛盾状态
    phase = "ok_all";
    await ctrl.refreshContinuePanel();
    assert.equal(dom.contStatus.textContent, "");
    assert.equal(dom.contStatus.classList.contains("is-warning"), false);
    assert.equal(dom.contStatus.classList.contains("sr-only"), false);

    // 2. 再次全部失败后，重试结果中 10 可用、11 确认不可用：提示准确说明部分恢复+其余不可访问
    phase = "fail_all";
    await ctrl.refreshContinuePanel();
    assert.match(dom.contStatus.textContent, /核验失败/);
    assert.equal(dom.contStatus.classList.contains("sr-only"), true);

    phase = "retry_partial_unavailable";
    await ctrl.retryFailedContinue();
    assert.match(dom.contStatus.textContent, /恢复部分可访问文章/);
    assert.match(dom.contStatus.textContent, /不可访问/);
    assert.equal(dom.contVerifyBanner.hidden, true);
    assert.equal(dom.contStatus.classList.contains("sr-only"), false);

    // 3. 点击清空全部记录后，操作确认提示应保留（不被空列表 refresh 清空）
    dom.clearProgBtn.click();
    assert.match(dom.contStatus.textContent, /已清除当前浏览器的全部阅读记录/);
    assert.equal(dom.contStatus.classList.contains("sr-only"), false);
    ctrl.destroy();
});

test("UX-17 bounded timeout covers both hanging fetch and hanging resp.json(), aborts signal, and marks batch failed", async () => {
    // 1. fetch 自身挂起超时
    let fetchAborted = false;
    const resFetchTimeout = await ReadingCenter.resolvePagesInBatches([101, 102], {
        timeoutMs: 25,
        fetch: async (_url, init) => {
            if (init && init.signal) {
                init.signal.addEventListener("abort", () => { fetchAborted = true; });
            }
            return new Promise(() => {});
        },
    });
    assert.equal(resFetchTimeout.ok, false);
    assert.equal(resFetchTimeout.error, "timeout");
    assert.equal(fetchAborted, true, "超时应触发 AbortController.abort()");
    assert.equal(resFetchTimeout.unavailableIds.size, 0);
    assert.deepEqual(Array.from(resFetchTimeout.failedIds), [101, 102]);

    // 2. fetch 快速返回 200，但 resp.json() 挂起超时
    let jsonAborted = false;
    const resJsonTimeout = await ReadingCenter.resolvePagesInBatches([201], {
        timeoutMs: 25,
        fetch: async (_url, init) => {
            if (init && init.signal) {
                init.signal.addEventListener("abort", () => { jsonAborted = true; });
            }
            return {
                ok: true,
                status: 200,
                json() {
                    return new Promise(() => {});
                },
            };
        },
    });
    assert.equal(resJsonTimeout.ok, false);
    assert.equal(resJsonTimeout.error, "timeout");
    assert.equal(jsonAborted, true, "resp.json() 挂起超时也应触发 AbortController.abort()");
    assert.equal(resJsonTimeout.unavailableIds.size, 0);
    assert.deepEqual(Array.from(resJsonTimeout.failedIds), [201]);
});
