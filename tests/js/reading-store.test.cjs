"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const ReadingStore = require("../../myblog/static/js/reading-store.js");

function createMockStorage(options = {}) {
    const map = new Map();
    let clearCalls = 0;
    const storage = {
        getItem(k) {
            if (options.throwOnRead) throw options.throwOnRead;
            return map.has(k) ? map.get(k) : null;
        },
        setItem(k, v) {
            if (options.throwOnWrite) throw options.throwOnWrite;
            map.set(String(k), String(v));
        },
        removeItem(k) {
            if (options.throwOnRemove) throw options.throwOnRemove;
            map.delete(String(k));
        },
        clear() {
            clearCalls += 1;
            throw new Error("localStorage.clear() must NEVER be called");
        },
        _map: map,
        getClearCalls() { return clearCalls; },
    };
    return storage;
}

function createMockEventTarget() {
    const listeners = new Map();
    return {
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        removeEventListener(type, fn) {
            const arr = listeners.get(type);
            if (!arr) return;
            const idx = arr.indexOf(fn);
            if (idx !== -1) arr.splice(idx, 1);
        },
        dispatch(type, evt) {
            const arr = (listeners.get(type) || []).slice();
            arr.forEach((fn) => fn(evt));
        },
        listenerCount(type) {
            return (listeners.get(type) || []).length;
        },
    };
}

test("preferences default to auto_record=true, persist by siteId, and isolate sites", () => {
    const storage = createMockStorage();
    const store = ReadingStore.createReadingStore({ storage, eventTarget: createMockEventTarget() });

    const def = store.getPreferences(1);
    assert.equal(def.ok, true);
    assert.equal(def.is_default, true);
    assert.equal(def.preferences.version, 1);
    assert.equal(def.preferences.auto_record, true);

    const updated = store.setAutoRecord(1, false);
    assert.equal(updated.ok, true);
    assert.equal(updated.preferences.auto_record, false);
    assert.ok(storage._map.has("myblog:reading-prefs:v1:1"));
    assert.equal(storage._map.has("myblog:reading-prefs:v1:2"), false);

    const site1 = store.getPreferences(1);
    assert.equal(site1.ok, true);
    assert.equal(site1.is_default, false);
    assert.equal(site1.preferences.auto_record, false);

    const site2 = store.getPreferences(2);
    assert.equal(site2.ok, true);
    assert.equal(site2.is_default, true);
    assert.equal(site2.preferences.auto_record, true);
});

test("progress enforces allowlist fields, supports remove/clear, and evicts oldest beyond 200 items", () => {
    const storage = createMockStorage();
    let clock = Date.parse("2026-12-15T00:00:00.000Z");
    const store = ReadingStore.createReadingStore({
        storage,
        eventTarget: createMockEventTarget(),
        now: () => {
            clock += 1000;
            return clock;
        },
    });

    // 预置原有 detail-read 键以验证完全不触碰
    storage.setItem("myblog:detail-read:v1:1", "1,2,a");

    // 传入多余敏感字段，验证只保留白名单字段
    const res = store.saveProgress(1, {
        page_id: 1,
        revision_id: 7,
        anchor: "sec-intro",
        section_ratio: 0.456789,
        article_ratio: 1.5,
        title: "机密标题",
        url: "https://example.com/secret",
        stem: "题干文本",
        user: "alice",
    });
    assert.equal(res.ok, true);
    assert.equal(res.item.section_ratio, 0.4568);
    assert.equal(res.item.article_ratio, 1);
    const rawSaved = storage.getItem("myblog:reading-progress:v1:1");
    assert.doesNotMatch(rawSaved, /机密标题|example\.com|题干文本|alice/);

    // 写入共 205 篇，应自动淘汰最旧的 5 篇（page_id 1..5）
    for (let pid = 2; pid <= 205; pid += 1) {
        const saved = store.saveProgress(1, {
            page_id: pid,
            revision_id: 1,
            anchor: `h-${pid}`,
            section_ratio: 0.5,
            article_ratio: 0.5,
        });
        assert.equal(saved.ok, true);
    }

    const all = store.getProgress(1);
    assert.equal(all.ok, true);
    assert.equal(Object.keys(all.items).length, 200);
    assert.equal(store.getProgress(1, 1).item, null);
    assert.equal(store.getProgress(1, 5).item, null);
    assert.ok(store.getProgress(1, 6).item);
    assert.ok(store.getProgress(1, 205).item);

    const removed = store.removeProgress(1, 205);
    assert.equal(removed.ok, true);
    assert.equal(removed.removed, true);
    assert.equal(store.getProgress(1, 205).item, null);

    const cleared = store.clearProgress(1);
    assert.equal(cleared.ok, true);
    assert.equal(storage.getItem("myblog:reading-progress:v1:1"), null);
    assert.equal(storage.getItem("myblog:detail-read:v1:1"), "1,2,a");
    assert.equal(storage.getClearCalls(), 0);
});

test("reviews persist allowlist fields, isolate revisions, and reject at 1000 without silent eviction", () => {
    const storage = createMockStorage();
    storage.setItem("myblog:detail-read:v1:1", "z,10");
    const store = ReadingStore.createReadingStore({ storage, eventTarget: createMockEventTarget() });

    const add1 = store.addReview(1, {
        page_id: 42,
        revision_id: 10,
        question_key: "q1:blk-a:1:0",
        stem: "绝不能保存的题干",
        answer: "绝不能保存的答案",
        title: "绝不能保存的标题",
    });
    assert.equal(add1.ok, true);
    assert.equal(add1.count, 1);
    assert.equal(store.hasReview(1, 42, 10, "q1:blk-a:1:0"), true);
    // 新版本隔离
    assert.equal(store.hasReview(1, 42, 11, "q1:blk-a:1:0"), false);

    const raw = storage.getItem("myblog:reading-reviews:v1:1");
    assert.doesNotMatch(raw, /绝不能保存/);

    // 幂等重复添加不增加计数
    const dup = store.addReview(1, { page_id: 42, revision_id: 10, question_key: "q1:blk-a:1:0" });
    assert.equal(dup.ok, true);
    assert.equal(dup.already_existed, true);
    assert.equal(dup.count, 1);

    // 填满至 1,000 条
    for (let i = 2; i <= 1000; i += 1) {
        const r = store.addReview(1, {
            page_id: 42,
            revision_id: 10,
            question_key: `q1:blk-a:${i}:0`,
        });
        assert.equal(r.ok, true);
    }

    // 第 1,001 条必须返回 limit_exceeded，且保留原有 1,000 条不静默丢弃
    const overflow = store.addReview(1, {
        page_id: 42,
        revision_id: 10,
        question_key: "q1:blk-a:1001:0",
    });
    assert.equal(overflow.ok, false);
    assert.equal(overflow.reason, "limit_exceeded");
    assert.equal(store.listReviews(1).items.length, 1000);
    assert.equal(store.hasReview(1, 42, 10, "q1:blk-a:1:0"), true);
    assert.equal(store.hasReview(1, 42, 10, "q1:blk-a:1001:0"), false);

    // 删除一条后可再添加
    const rem = store.removeReview(1, 42, 10, "q1:blk-a:1:0");
    assert.equal(rem.ok, true);
    assert.equal(rem.removed, true);
    assert.equal(store.hasReview(1, 42, 10, "q1:blk-a:1:0"), false);

    const clearRes = store.clearReviews(1);
    assert.equal(clearRes.ok, true);
    assert.equal(storage.getItem("myblog:reading-reviews:v1:1"), null);
    assert.equal(storage.getItem("myblog:detail-read:v1:1"), "z,10");
    assert.equal(storage.getClearCalls(), 0);
});

test("corrupt JSON and unknown schema versions are reported and never silently overwritten", () => {
    const storage = createMockStorage();
    const store = ReadingStore.createReadingStore({ storage, eventTarget: createMockEventTarget() });

    storage.setItem("myblog:reading-prefs:v1:1", "{broken json");
    storage.setItem("myblog:reading-progress:v1:1", JSON.stringify({ version: 99, items: {} }));
    storage.setItem("myblog:reading-reviews:v1:1", JSON.stringify({ version: 1, items: "not-an-array" }));

    const prefRead = store.getPreferences(1);
    assert.equal(prefRead.ok, false);
    assert.equal(prefRead.reason, "corrupt_data");
    const prefWrite = store.setAutoRecord(1, false);
    assert.equal(prefWrite.ok, false);
    assert.equal(prefWrite.reason, "corrupt_data");
    assert.equal(storage.getItem("myblog:reading-prefs:v1:1"), "{broken json");

    const progRead = store.getProgress(1, 10);
    assert.equal(progRead.ok, false);
    assert.equal(progRead.reason, "unsupported_version");
    const progWrite = store.saveProgress(1, { page_id: 10, revision_id: 1 });
    assert.equal(progWrite.ok, false);
    assert.equal(progWrite.reason, "unsupported_version");
    assert.equal(
        storage.getItem("myblog:reading-progress:v1:1"),
        JSON.stringify({ version: 99, items: {} })
    );

    const revRead = store.listReviews(1);
    assert.equal(revRead.ok, false);
    assert.equal(revRead.reason, "corrupt_data");
    const revWrite = store.addReview(1, { page_id: 10, revision_id: 1, question_key: "q1:b:1:0" });
    assert.equal(revWrite.ok, false);
    assert.equal(revWrite.reason, "corrupt_data");
    assert.equal(
        storage.getItem("myblog:reading-reviews:v1:1"),
        JSON.stringify({ version: 1, items: "not-an-array" })
    );
});

test("handles disabled storage and quota_exceeded gracefully", () => {
    const disabledStore = ReadingStore.createReadingStore({
        storage: null,
        eventTarget: createMockEventTarget(),
    });
    assert.equal(disabledStore.getPreferences(1).ok, false);
    assert.equal(disabledStore.getPreferences(1).reason, "storage_unavailable");
    assert.equal(disabledStore.setAutoRecord(1, false).reason, "storage_unavailable");
    assert.equal(disabledStore.saveProgress(1, { page_id: 1, revision_id: 1 }).reason, "storage_unavailable");
    assert.equal(
        disabledStore.addReview(1, { page_id: 1, revision_id: 1, question_key: "q1:b:1:0" }).reason,
        "storage_unavailable"
    );
    assert.equal(disabledStore.hasReview(1, 1, 1, "q1:b:1:0"), false);

    const quotaErr = Object.assign(new Error("Quota exceeded"), { name: "QuotaExceededError" });
    const quotaStorage = createMockStorage({ throwOnWrite: quotaErr });
    const quotaStore = ReadingStore.createReadingStore({
        storage: quotaStorage,
        eventTarget: createMockEventTarget(),
    });
    assert.equal(quotaStore.setAutoRecord(1, false).reason, "quota_exceeded");
    assert.equal(quotaStore.saveProgress(1, { page_id: 1, revision_id: 1 }).reason, "quota_exceeded");
    assert.equal(
        quotaStore.addReview(1, { page_id: 1, revision_id: 1, question_key: "q1:b:1:0" }).reason,
        "quota_exceeded"
    );
});

test("subscribe notifies on local mutations and cross-tab storage events while ignoring unrelated keys", () => {
    const storage = createMockStorage();
    const target = createMockEventTarget();
    const store = ReadingStore.createReadingStore({ storage, eventTarget: target });

    const events = [];
    const unsub = store.subscribe(1, (evt) => events.push(evt));
    assert.equal(target.listenerCount("storage"), 1);

    store.addReview(1, { page_id: 10, revision_id: 1, question_key: "q1:blk:1:0" });
    assert.equal(events.length, 1);
    assert.equal(events[0].kind, "reviews");
    assert.equal(events[0].source, "local");

    // 跨标签页无关键与其它站点不触发
    target.dispatch("storage", { storageArea: storage, key: "myblog:detail-read:v1:1" });
    target.dispatch("storage", { storageArea: storage, key: "myblog:reading-reviews:v1:2" });
    assert.equal(events.length, 1);

    // 跨标签页同站点键触发
    target.dispatch("storage", { storageArea: storage, key: "myblog:reading-reviews:v1:1" });
    assert.equal(events.length, 2);
    assert.equal(events[1].kind, "reviews");
    assert.equal(events[1].source, "storage");

    unsub();
    assert.equal(target.listenerCount("storage"), 0);
});

test("UX-18 review whitelist label: persists fixed patterns <=24 chars, ignores invalid/non-string, preserves on re-add without schema bump", () => {
    const storage = createMockStorage();
    const store = ReadingStore.createReadingStore({ storage, eventTarget: createMockEventTarget() });

    const validLabels = [
        "习题 17",
        "例题 23",
        "阅读材料 · 小题（2）",
        "小题（2）",
        "习题 999999",
        "阅读材料 · 小题（999999）",
    ];
    validLabels.forEach((label, idx) => {
        const res = store.addReview(1, {
            page_id: 50,
            revision_id: 3,
            question_key: `q1:b1:${idx + 1}:0`,
            label,
            stem: "绝不持久化的题干正文",
            answer: "绝不持久化的参考答案",
        });
        assert.equal(res.ok, true);
        assert.equal(res.item.label, label);
        assert.ok(res.item.label.length <= 24);
    });

    // 仍复用原键与 schema version=1，不保存题干或答案
    const rawJson = storage.getItem("myblog:reading-reviews:v1:1");
    assert.ok(rawJson);
    const parsedRaw = JSON.parse(rawJson);
    assert.equal(parsedRaw.version, 1);
    assert.doesNotMatch(rawJson, /绝不持久化/);

    // 非白名单/超6位/0/非字符串/含题干文本全部安全忽略，不失败也不写入 label
    const invalidLabels = [
        "习题 0",
        "习题 1234567",
        "阅读材料 · 小题（0）",
        "阅读材料 · 小题（1234567）",
        "小题 (2)",
        "习题 17 下列哪项正确",
        "正确答案：B",
        "<img src=x>",
        "习题 17\n答案A",
        12345,
        { text: "习题 1" },
        ["习题 1"],
        true,
    ];
    invalidLabels.forEach((badLabel, idx) => {
        const res = store.addReview(1, {
            page_id: 51,
            revision_id: 3,
            question_key: `q1:b2:${idx + 1}:0`,
            label: badLabel,
        });
        assert.equal(res.ok, true);
        assert.equal(Object.prototype.hasOwnProperty.call(res.item, "label"), false);
    });

    // 重复添加同一题目但未传有效 label 时，必须保留既有有效 label
    const reAddMissing = store.addReview(1, {
        page_id: 50,
        revision_id: 3,
        question_key: "q1:b1:1:0",
    });
    assert.equal(reAddMissing.ok, true);
    assert.equal(reAddMissing.already_existed, true);
    assert.equal(reAddMissing.item.label, "习题 17");

    const reAddInvalid = store.addReview(1, {
        page_id: 50,
        revision_id: 3,
        question_key: "q1:b1:1:0",
        label: "非法题干文本",
    });
    assert.equal(reAddInvalid.ok, true);
    assert.equal(reAddInvalid.item.label, "习题 17");

    // 传入新的合法白名单 label 时正常更新
    const reAddValid = store.addReview(1, {
        page_id: 50,
        revision_id: 3,
        question_key: "q1:b1:1:0",
        label: "例题 88",
    });
    assert.equal(reAddValid.ok, true);
    assert.equal(reAddValid.item.label, "例题 88");

    // 本地存储中既有旧记录（无 label）或含非法/非字符串 label 时，读出时安全忽略非法 label，绝不判为 corrupt_data
    storage.setItem(
        "myblog:reading-reviews:v1:2",
        JSON.stringify({
            version: 1,
            items: [
                { page_id: 70, revision_id: 2, question_key: "q1:legacy:1:0", marked_at: "2026-12-01T00:00:00.000Z" },
                { page_id: 70, revision_id: 2, question_key: "q1:legacy:2:0", marked_at: "2026-12-01T00:01:00.000Z", label: 999 },
                { page_id: 70, revision_id: 2, question_key: "q1:legacy:3:0", marked_at: "2026-12-01T00:02:00.000Z", label: { bad: true } },
                { page_id: 70, revision_id: 2, question_key: "q1:legacy:4:0", marked_at: "2026-12-01T00:03:00.000Z", label: "篡改题干内容" },
                { page_id: 70, revision_id: 2, question_key: "q1:legacy:5:0", marked_at: "2026-12-01T00:04:00.000Z", label: "习题 12" },
            ],
        })
    );
    const listed = store.listReviews(2);
    assert.equal(listed.ok, true);
    assert.equal(listed.items.length, 5);
    assert.equal(Object.prototype.hasOwnProperty.call(listed.items[0], "label"), false);
    assert.equal(Object.prototype.hasOwnProperty.call(listed.items[1], "label"), false);
    assert.equal(Object.prototype.hasOwnProperty.call(listed.items[2], "label"), false);
    assert.equal(Object.prototype.hasOwnProperty.call(listed.items[3], "label"), false);
    assert.equal(listed.items[4].label, "习题 12");
});
