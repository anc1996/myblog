"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const DetailReadStore = require("../../myblog/static/js/detail-read-store.js");

function createMockStorage(initialEntries = {}) {
    const map = new Map(Object.entries(initialEntries));
    let clearCalls = 0;
    return {
        map,
        get clearCalls() { return clearCalls; },
        getItem(k) { return map.has(k) ? map.get(k) : null; },
        setItem(k, v) { map.set(String(k), String(v)); },
        removeItem(k) { map.delete(String(k)); },
        clear() {
            clearCalls += 1;
            throw new Error("localStorage.clear() must never be called");
        },
    };
}

test("detail-read-store builds and parses site-scoped keys strictly", () => {
    assert.equal(DetailReadStore.getStorageKey(1), "myblog:detail-read:v1:1");
    assert.equal(DetailReadStore.getStorageKey("42"), "myblog:detail-read:v1:42");
    assert.equal(DetailReadStore.getStorageKey(0), null);
    assert.equal(DetailReadStore.getStorageKey(-3), null);
    assert.equal(DetailReadStore.getStorageKey("abc"), null);
    assert.equal(DetailReadStore.getStorageKey(true), null);

    assert.equal(DetailReadStore.isReadStorageKey("myblog:detail-read:v1:7", 7), true);
    assert.equal(DetailReadStore.isReadStorageKey("myblog:detail-read:v1:8", 7), false);
    assert.equal(DetailReadStore.isReadStorageKey("myblog:reading-progress:v1:7", 7), false);

    assert.deepEqual(DetailReadStore.parseStorageKey("myblog:detail-read:v1:9"), {
        siteId: 9,
        key: "myblog:detail-read:v1:9",
    });
    assert.equal(DetailReadStore.parseStorageKey("myblog:detail-read:v1:09"), null);
    assert.equal(DetailReadStore.parseStorageKey("myblog:detail-read:v1:0"), null);
    assert.equal(DetailReadStore.parseStorageKey("myblog:reading-reviews:v1:1"), null);
});

test("parseReadPayload enforces canonical base36 tokens and 4096 cap", () => {
    assert.deepEqual(Array.from(DetailReadStore.parseReadPayload(null).ids), []);
    assert.deepEqual(Array.from(DetailReadStore.parseReadPayload("").ids), []);

    const valid = DetailReadStore.parseReadPayload("1,a,2s");
    assert.equal(valid.ok, true);
    assert.deepEqual(Array.from(valid.ids), [1, 10, 100]);

    const invalidCases = [
        "0",
        "01",
        "A",
        "1, 2",
        "1,,2",
        ",1",
        "1,",
        "-1",
        "1_2",
        123,
    ];
    for (const raw of invalidCases) {
        const res = DetailReadStore.parseReadPayload(raw);
        assert.equal(res.ok, false, `expected corrupt for ${String(raw)}`);
        assert.equal(res.reason, "corrupt");
    }

    // 恰好 4096 项允许通过
    const maxIds = [];
    for (let i = 1; i <= 4096; i += 1) {
        maxIds.push(i);
    }
    const maxPayload = DetailReadStore.serializeReadIds(maxIds);
    const parsedMax = DetailReadStore.parseReadPayload(maxPayload);
    assert.equal(parsedMax.ok, true);
    assert.equal(parsedMax.ids.size, 4096);

    // 4097 项必须拒绝
    const overPayload = maxPayload + "," + (4097).toString(36);
    const parsedOver = DetailReadStore.parseReadPayload(overPayload);
    assert.equal(parsedOver.ok, false);
    assert.equal(parsedOver.reason, "corrupt");
});

test("serializeReadIds deduplicates, sorts ascending, and readIds/writeIds handle empty, quota, unavailable, and site isolation", () => {
    assert.equal(DetailReadStore.serializeReadIds([100, 1, 10, 10, 0, -5]), "1,a,2s");

    const storage = createMockStorage({
        "myblog:reading-progress:v1:1": '{"version":1,"items":{}}',
    });

    const w1 = DetailReadStore.writeIds(1, new Set([36, 1, 10]), { storage });
    assert.equal(w1.ok, true);
    assert.equal(storage.map.get("myblog:detail-read:v1:1"), "1,a,10");
    assert.equal(storage.map.get("myblog:reading-progress:v1:1"), '{"version":1,"items":{}}');

    const r1 = DetailReadStore.readIds(1, { storage });
    assert.equal(r1.ok, true);
    assert.deepEqual(Array.from(r1.ids), [1, 10, 36]);

    // 站点隔离
    const r2 = DetailReadStore.readIds(2, { storage });
    assert.equal(r2.ok, true);
    assert.equal(r2.ids.size, 0);

    // 清空写入仅 removeItem 当前键，不调用 clear()
    const clearRes = DetailReadStore.writeIds(1, new Set(), { storage });
    assert.equal(clearRes.ok, true);
    assert.equal(storage.map.has("myblog:detail-read:v1:1"), false);
    assert.equal(storage.map.has("myblog:reading-progress:v1:1"), true);
    assert.equal(storage.clearCalls, 0);

    // 超过 4096 上限拒绝写入
    const overSet = new Set();
    for (let i = 1; i <= 4097; i += 1) overSet.add(i);
    const limitRes = DetailReadStore.writeIds(1, overSet, { storage });
    assert.equal(limitRes.ok, false);
    assert.equal(limitRes.reason, "limit");

    // 存储禁用与配额超限
    const unavailRes = DetailReadStore.readIds(1, { storage: null });
    assert.equal(unavailRes.ok, false);
    assert.equal(unavailRes.reason, "unavailable");

    const quotaStorage = {
        getItem() { return null; },
        setItem() {
            const err = new Error("quota");
            err.name = "QuotaExceededError";
            throw err;
        },
        removeItem() {},
    };
    const quotaRes = DetailReadStore.writeIds(1, new Set([1]), { storage: quotaStorage });
    assert.equal(quotaRes.ok, false);
    assert.equal(quotaRes.reason, "quota");
});
