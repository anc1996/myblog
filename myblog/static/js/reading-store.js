/**
 * 全站公共浏览器阅读存储模块 (reading-store.js)
 * 1. 按 siteId 隔离三类独立 localStorage 键，严禁调用 localStorage.clear()，严禁触碰 myblog:detail-read:v1:<site_id>；
 *    - myblog:reading-prefs:v1:<site_id>
 *    - myblog:reading-progress:v1:<site_id>（上限 200 篇，超出自动淘汰最旧记录）
 *    - myblog:reading-reviews:v1:<site_id>（上限 1,000 题，满额返回 limit_exceeded，绝不静默丢弃）
 * 2. 严格白名单字段：绝不保存题干文本、答案、标题、URL 或任何用户信息；
 * 3. 完整容错：存储禁用、配额超限（quota_exceeded）、JSON 损坏（corrupt_data）、未知版本（unsupported_version）均不静默覆盖；
 * 4. 支持同页与跨标签页 storage 事件订阅同步。
 */
(function (root) {
    "use strict";

    var SCHEMA_VERSION = 1;
    var MAX_PROGRESS_ITEMS = 200;
    var MAX_REVIEW_ITEMS = 1000;
    var MAX_ANCHOR_LENGTH = 128;
    var MAX_QUESTION_KEY_LENGTH = 128;
    var MAX_REVIEW_LABEL_LENGTH = 24;

    var KEY_PREFIXES = {
        prefs: "myblog:reading-prefs:v1:",
        progress: "myblog:reading-progress:v1:",
        reviews: "myblog:reading-reviews:v1:"
    };

    var SAFE_KEY_RE = /^[^\s\x00-\x1f\x7f]+$/;
    var CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;
    // 严格白名单：仅允许解析出的固定题号样式（数字 1~6 位，不含题干/答案/任意文本）
    var REVIEW_LABEL_WHITELIST_RE = /^(?:(?:习题|例题) (?=\d{1,6}$)0*[1-9]\d*|(?:阅读材料 · )?小题（(?=\d{1,6}）$)0*[1-9]\d*）)$/;

    function parsePositiveInt(raw) {
        if (raw === null || raw === undefined || raw === "") return null;
        if (typeof raw === "boolean") return null;
        var num = Number(raw);
        if (!Number.isSafeInteger(num) || num <= 0) return null;
        return num;
    }

    function parseNonNegativeInt(raw, fallback) {
        if (raw === null || raw === undefined || raw === "") {
            return fallback !== undefined ? fallback : null;
        }
        if (typeof raw === "boolean") return null;
        var num = Number(raw);
        if (!Number.isSafeInteger(num) || num < 0) return null;
        return num;
    }

    function normalizeRatio(raw) {
        if (raw === null || raw === undefined || raw === "") return 0;
        var num = Number(raw);
        if (!Number.isFinite(num)) return 0;
        if (num < 0) num = 0;
        if (num > 1) num = 1;
        return Math.round(num * 10000) / 10000;
    }

    function normalizeAnchor(raw) {
        if (raw === null || raw === undefined) return "";
        if (typeof raw !== "string") return "";
        var trimmed = raw.trim();
        if (!trimmed || CONTROL_CHAR_RE.test(trimmed)) return "";
        if (trimmed.length > MAX_ANCHOR_LENGTH) {
            return trimmed.slice(0, MAX_ANCHOR_LENGTH);
        }
        return trimmed;
    }

    function normalizeQuestionKey(raw) {
        if (typeof raw !== "string") return null;
        var trimmed = raw.trim();
        if (!trimmed || trimmed.length > MAX_QUESTION_KEY_LENGTH || !SAFE_KEY_RE.test(trimmed)) {
            return null;
        }
        return trimmed;
    }

    function normalizeReviewLabel(raw) {
        if (typeof raw !== "string") return "";
        var trimmed = raw.trim();
        if (!trimmed || trimmed.length > MAX_REVIEW_LABEL_LENGTH || CONTROL_CHAR_RE.test(trimmed)) {
            return "";
        }
        if (!REVIEW_LABEL_WHITELIST_RE.test(trimmed)) {
            return "";
        }
        return trimmed;
    }

    function normalizeTimestamp(raw, clockFn) {
        if (typeof raw === "string" && raw.trim()) {
            var parsed = Date.parse(raw);
            if (!Number.isNaN(parsed)) {
                return new Date(parsed).toISOString();
            }
        }
        return new Date(clockFn()).toISOString();
    }

    function isPlainObject(val) {
        return Boolean(val) && typeof val === "object" && !Array.isArray(val);
    }

    function isQuotaError(err) {
        if (!err) return false;
        return Boolean(
            err.name === "QuotaExceededError" ||
            err.name === "NS_ERROR_DOM_QUOTA_REACHED" ||
            err.code === 22 ||
            err.code === 1014
        );
    }

    function buildKey(kind, siteId) {
        var prefix = KEY_PREFIXES[kind];
        if (!prefix) return null;
        var sid = parsePositiveInt(siteId);
        if (!sid) return null;
        return prefix + String(sid);
    }

    function parseStorageKey(key) {
        if (typeof key !== "string") return null;
        var kinds = ["prefs", "progress", "reviews"];
        for (var i = 0; i < kinds.length; i++) {
            var kind = kinds[i];
            var prefix = KEY_PREFIXES[kind];
            if (key.indexOf(prefix) === 0) {
                var sid = parsePositiveInt(key.slice(prefix.length));
                if (sid) {
                    return { kind: kind, siteId: sid };
                }
            }
        }
        return null;
    }

    function cloneProgressItem(item) {
        return {
            page_id: item.page_id,
            revision_id: item.revision_id,
            anchor: item.anchor,
            section_ratio: item.section_ratio,
            article_ratio: item.article_ratio,
            updated_at: item.updated_at
        };
    }

    function cloneReviewItem(item) {
        var cloned = {
            page_id: item.page_id,
            revision_id: item.revision_id,
            question_key: item.question_key,
            marked_at: item.marked_at
        };
        if (item.label) {
            cloned.label = item.label;
        }
        return cloned;
    }

    function validateEnvelope(raw) {
        if (raw === null || raw === undefined || raw === "") {
            return { ok: true, empty: true, data: null };
        }
        if (typeof raw !== "string") {
            return { ok: false, reason: "corrupt_data" };
        }
        var parsed;
        try {
            parsed = JSON.parse(raw);
        } catch (_err) {
            return { ok: false, reason: "corrupt_data" };
        }
        if (!isPlainObject(parsed)) {
            return { ok: false, reason: "corrupt_data" };
        }
        if (typeof parsed.version !== "number" || !Number.isInteger(parsed.version)) {
            return { ok: false, reason: "corrupt_data" };
        }
        if (parsed.version !== SCHEMA_VERSION) {
            return { ok: false, reason: "unsupported_version" };
        }
        return { ok: true, empty: false, data: parsed };
    }

    function validatePrefsPayload(raw) {
        var env = validateEnvelope(raw);
        if (!env.ok) return env;
        if (env.empty) {
            return {
                ok: true,
                isDefault: true,
                data: {
                    version: SCHEMA_VERSION,
                    auto_record: true,
                    updated_at: null
                }
            };
        }
        if (typeof env.data.auto_record !== "boolean") {
            return { ok: false, reason: "corrupt_data" };
        }
        var updatedAt = env.data.updated_at === null ? null : (typeof env.data.updated_at === "string" ? env.data.updated_at : null);
        if (env.data.updated_at !== null && env.data.updated_at !== undefined && updatedAt === null) {
            return { ok: false, reason: "corrupt_data" };
        }
        return {
            ok: true,
            isDefault: false,
            data: {
                version: SCHEMA_VERSION,
                auto_record: env.data.auto_record,
                updated_at: updatedAt
            }
        };
    }

    function validateProgressPayload(raw) {
        var env = validateEnvelope(raw);
        if (!env.ok) return env;
        if (env.empty) {
            return { ok: true, data: { version: SCHEMA_VERSION, items: {} } };
        }
        if (!isPlainObject(env.data.items)) {
            return { ok: false, reason: "corrupt_data" };
        }
        var cleanItems = {};
        var keys = Object.keys(env.data.items);
        for (var i = 0; i < keys.length; i++) {
            var k = keys[i];
            var entry = env.data.items[k];
            if (!isPlainObject(entry)) {
                return { ok: false, reason: "corrupt_data" };
            }
            var pid = parsePositiveInt(entry.page_id);
            var revId = parseNonNegativeInt(entry.revision_id, 0);
            if (!pid || String(pid) !== k || revId === null) {
                return { ok: false, reason: "corrupt_data" };
            }
            if (typeof entry.updated_at !== "string" || Number.isNaN(Date.parse(entry.updated_at))) {
                return { ok: false, reason: "corrupt_data" };
            }
            cleanItems[k] = {
                page_id: pid,
                revision_id: revId,
                anchor: normalizeAnchor(entry.anchor),
                section_ratio: normalizeRatio(entry.section_ratio),
                article_ratio: normalizeRatio(entry.article_ratio),
                updated_at: entry.updated_at
            };
        }
        return { ok: true, data: { version: SCHEMA_VERSION, items: cleanItems } };
    }

    function validateReviewsPayload(raw) {
        var env = validateEnvelope(raw);
        if (!env.ok) return env;
        if (env.empty) {
            return { ok: true, data: { version: SCHEMA_VERSION, items: [] } };
        }
        if (!Array.isArray(env.data.items)) {
            return { ok: false, reason: "corrupt_data" };
        }
        var cleanItems = [];
        for (var i = 0; i < env.data.items.length; i++) {
            var entry = env.data.items[i];
            if (!isPlainObject(entry)) {
                return { ok: false, reason: "corrupt_data" };
            }
            var pid = parsePositiveInt(entry.page_id);
            var revId = parseNonNegativeInt(entry.revision_id, 0);
            var qKey = normalizeQuestionKey(entry.question_key);
            if (!pid || revId === null || !qKey) {
                return { ok: false, reason: "corrupt_data" };
            }
            if (typeof entry.marked_at !== "string" || Number.isNaN(Date.parse(entry.marked_at))) {
                return { ok: false, reason: "corrupt_data" };
            }
            var cleanItem = {
                page_id: pid,
                revision_id: revId,
                question_key: qKey,
                marked_at: entry.marked_at
            };
            // 非法可选 label（含非字符串）一律安全忽略，不破坏旧版或既有记录读取
            var safeLabel = normalizeReviewLabel(entry.label);
            if (safeLabel) {
                cleanItem.label = safeLabel;
            }
            cleanItems.push(cleanItem);
        }
        return { ok: true, data: { version: SCHEMA_VERSION, items: cleanItems } };
    }

    function normalizeReviewQuery(queryOrPageId, revisionId, questionKey) {
        if (isPlainObject(queryOrPageId)) {
            return {
                page_id: parsePositiveInt(queryOrPageId.page_id),
                revision_id: parseNonNegativeInt(queryOrPageId.revision_id, 0),
                question_key: normalizeQuestionKey(queryOrPageId.question_key)
            };
        }
        return {
            page_id: parsePositiveInt(queryOrPageId),
            revision_id: parseNonNegativeInt(revisionId, 0),
            question_key: normalizeQuestionKey(questionKey)
        };
    }

    function createReadingStore(options) {
        var opts = options || {};
        var clockFn = typeof opts.now === "function" ? opts.now : function () { return Date.now(); };
        var subscribers = [];
        var boundTarget = null;

        function resolveStorage() {
            if (Object.prototype.hasOwnProperty.call(opts, "storage")) {
                return opts.storage;
            }
            try {
                if (typeof window !== "undefined" && window.localStorage) {
                    return window.localStorage;
                }
            } catch (_err) {
                return null;
            }
            return null;
        }

        function resolveEventTarget() {
            if (Object.prototype.hasOwnProperty.call(opts, "eventTarget")) {
                return opts.eventTarget;
            }
            if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
                return window;
            }
            return null;
        }

        function readRaw(key) {
            var storage = resolveStorage();
            if (!storage || typeof storage.getItem !== "function") {
                return { ok: false, reason: "storage_unavailable" };
            }
            try {
                return { ok: true, raw: storage.getItem(key) };
            } catch (_err) {
                return { ok: false, reason: "storage_unavailable" };
            }
        }

        function writeRaw(key, value) {
            var storage = resolveStorage();
            if (!storage || typeof storage.setItem !== "function" || typeof storage.removeItem !== "function") {
                return { ok: false, reason: "storage_unavailable" };
            }
            try {
                if (value === null) {
                    storage.removeItem(key);
                } else {
                    storage.setItem(key, value);
                }
                return { ok: true };
            } catch (err) {
                return {
                    ok: false,
                    reason: isQuotaError(err) ? "quota_exceeded" : "storage_unavailable"
                };
            }
        }

        function notifySubscribers(eventObj) {
            var snapshot = subscribers.slice();
            for (var i = 0; i < snapshot.length; i++) {
                var sub = snapshot[i];
                if (sub.siteId !== null && eventObj.siteId !== null && sub.siteId !== eventObj.siteId) {
                    continue;
                }
                try {
                    sub.listener(eventObj);
                } catch (_err) {
                    // 单个订阅者异常不影响其他监听者
                }
            }
        }

        function onStorageEvent(evt) {
            var storage = resolveStorage();
            if (evt && evt.storageArea && storage && evt.storageArea !== storage) {
                return;
            }
            if (!evt || evt.key === null || evt.key === undefined) {
                notifySubscribers({ kind: "all", siteId: null, key: null, source: "storage" });
                return;
            }
            var parsed = parseStorageKey(evt.key);
            if (!parsed) {
                return;
            }
            notifySubscribers({
                kind: parsed.kind,
                siteId: parsed.siteId,
                key: evt.key,
                source: "storage"
            });
        }

        function ensureStorageListener() {
            if (boundTarget || subscribers.length === 0) return;
            var target = resolveEventTarget();
            if (target && typeof target.addEventListener === "function") {
                target.addEventListener("storage", onStorageEvent);
                boundTarget = target;
            }
        }

        function teardownStorageListenerIfIdle() {
            if (!boundTarget || subscribers.length > 0) return;
            if (typeof boundTarget.removeEventListener === "function") {
                boundTarget.removeEventListener("storage", onStorageEvent);
            }
            boundTarget = null;
        }

        function getPreferences(siteId) {
            var key = buildKey("prefs", siteId);
            if (!key) {
                return {
                    ok: false,
                    reason: "invalid_site_id",
                    preferences: { version: SCHEMA_VERSION, auto_record: true, updated_at: null },
                    is_default: true
                };
            }
            var rawRes = readRaw(key);
            if (!rawRes.ok) {
                return {
                    ok: false,
                    reason: rawRes.reason,
                    preferences: { version: SCHEMA_VERSION, auto_record: true, updated_at: null },
                    is_default: true
                };
            }
            var parsed = validatePrefsPayload(rawRes.raw);
            if (!parsed.ok) {
                return {
                    ok: false,
                    reason: parsed.reason,
                    preferences: { version: SCHEMA_VERSION, auto_record: true, updated_at: null },
                    is_default: true
                };
            }
            return {
                ok: true,
                preferences: {
                    version: parsed.data.version,
                    auto_record: parsed.data.auto_record,
                    updated_at: parsed.data.updated_at
                },
                is_default: Boolean(parsed.isDefault)
            };
        }

        function setAutoRecord(siteId, enabled) {
            var sid = parsePositiveInt(siteId);
            var key = buildKey("prefs", sid);
            if (!key) {
                return { ok: false, reason: "invalid_site_id" };
            }
            // 写前重读：发现损坏数据或未知版本时拒绝覆盖
            var current = readRaw(key);
            if (!current.ok) {
                return { ok: false, reason: current.reason };
            }
            var validated = validatePrefsPayload(current.raw);
            if (!validated.ok) {
                return { ok: false, reason: validated.reason };
            }
            var nextPayload = {
                version: SCHEMA_VERSION,
                auto_record: Boolean(enabled),
                updated_at: normalizeTimestamp(null, clockFn)
            };
            var writeRes = writeRaw(key, JSON.stringify(nextPayload));
            if (!writeRes.ok) {
                return { ok: false, reason: writeRes.reason };
            }
            notifySubscribers({ kind: "prefs", siteId: sid, key: key, source: "local" });
            return {
                ok: true,
                preferences: {
                    version: nextPayload.version,
                    auto_record: nextPayload.auto_record,
                    updated_at: nextPayload.updated_at
                }
            };
        }

        function getProgress(siteId, pageId) {
            var key = buildKey("progress", siteId);
            if (!key) {
                return { ok: false, reason: "invalid_site_id", item: null, items: {} };
            }
            var rawRes = readRaw(key);
            if (!rawRes.ok) {
                return { ok: false, reason: rawRes.reason, item: null, items: {} };
            }
            var parsed = validateProgressPayload(rawRes.raw);
            if (!parsed.ok) {
                return { ok: false, reason: parsed.reason, item: null, items: {} };
            }
            if (pageId !== undefined && pageId !== null && pageId !== "") {
                var pid = parsePositiveInt(pageId);
                if (!pid) {
                    return { ok: false, reason: "invalid_page_id", item: null };
                }
                var found = parsed.data.items[String(pid)] || null;
                return { ok: true, item: found ? cloneProgressItem(found) : null };
            }
            var clonedItems = {};
            var ids = Object.keys(parsed.data.items);
            for (var i = 0; i < ids.length; i++) {
                clonedItems[ids[i]] = cloneProgressItem(parsed.data.items[ids[i]]);
            }
            return { ok: true, items: clonedItems };
        }

        function saveProgress(siteId, entry) {
            var sid = parsePositiveInt(siteId);
            var key = buildKey("progress", sid);
            if (!key) {
                return { ok: false, reason: "invalid_site_id" };
            }
            if (!isPlainObject(entry)) {
                return { ok: false, reason: "invalid_entry" };
            }
            var pid = parsePositiveInt(entry.page_id);
            var revId = parseNonNegativeInt(entry.revision_id, 0);
            if (!pid || revId === null) {
                return { ok: false, reason: "invalid_entry" };
            }

            var current = readRaw(key);
            if (!current.ok) {
                return { ok: false, reason: current.reason };
            }
            var validated = validateProgressPayload(current.raw);
            if (!validated.ok) {
                return { ok: false, reason: validated.reason };
            }

            var items = validated.data.items;
            // 仅保留白名单字段，绝不持久化标题、URL 或正文
            var savedEntry = {
                page_id: pid,
                revision_id: revId,
                anchor: normalizeAnchor(entry.anchor),
                section_ratio: normalizeRatio(entry.section_ratio),
                article_ratio: normalizeRatio(entry.article_ratio),
                updated_at: normalizeTimestamp(entry.updated_at, clockFn)
            };
            items[String(pid)] = savedEntry;

            var evicted = 0;
            var allKeys = Object.keys(items);
            if (allKeys.length > MAX_PROGRESS_ITEMS) {
                allKeys.sort(function (a, b) {
                    var timeA = Date.parse(items[a].updated_at);
                    var timeB = Date.parse(items[b].updated_at);
                    if (timeA !== timeB) return timeA - timeB;
                    return items[a].page_id - items[b].page_id;
                });
                var toRemove = allKeys.length - MAX_PROGRESS_ITEMS;
                for (var i = 0; i < toRemove; i++) {
                    delete items[allKeys[i]];
                    evicted += 1;
                }
            }

            var nextPayload = {
                version: SCHEMA_VERSION,
                items: items
            };
            var writeRes = writeRaw(key, JSON.stringify(nextPayload));
            if (!writeRes.ok) {
                return { ok: false, reason: writeRes.reason };
            }
            notifySubscribers({ kind: "progress", siteId: sid, key: key, source: "local" });
            return {
                ok: true,
                item: cloneProgressItem(savedEntry),
                count: Object.keys(items).length,
                evicted: evicted
            };
        }

        function removeProgress(siteId, pageId) {
            var sid = parsePositiveInt(siteId);
            var key = buildKey("progress", sid);
            if (!key) {
                return { ok: false, reason: "invalid_site_id" };
            }
            var pid = parsePositiveInt(pageId);
            if (!pid) {
                return { ok: false, reason: "invalid_page_id" };
            }
            var current = readRaw(key);
            if (!current.ok) {
                return { ok: false, reason: current.reason };
            }
            var validated = validateProgressPayload(current.raw);
            if (!validated.ok) {
                return { ok: false, reason: validated.reason };
            }
            var items = validated.data.items;
            var existed = Object.prototype.hasOwnProperty.call(items, String(pid));
            if (!existed) {
                return { ok: true, removed: false, count: Object.keys(items).length };
            }
            delete items[String(pid)];
            var remainingKeys = Object.keys(items);
            var nextRaw = remainingKeys.length === 0
                ? null
                : JSON.stringify({ version: SCHEMA_VERSION, items: items });
            var writeRes = writeRaw(key, nextRaw);
            if (!writeRes.ok) {
                return { ok: false, reason: writeRes.reason };
            }
            notifySubscribers({ kind: "progress", siteId: sid, key: key, source: "local" });
            return { ok: true, removed: true, count: remainingKeys.length };
        }

        function clearProgress(siteId) {
            var sid = parsePositiveInt(siteId);
            var key = buildKey("progress", sid);
            if (!key) {
                return { ok: false, reason: "invalid_site_id" };
            }
            // 仅删除当前站点阅读进度键，严禁调用 localStorage.clear()
            var writeRes = writeRaw(key, null);
            if (!writeRes.ok) {
                return { ok: false, reason: writeRes.reason };
            }
            notifySubscribers({ kind: "progress", siteId: sid, key: key, source: "local" });
            return { ok: true };
        }

        function listReviews(siteId, filter) {
            var key = buildKey("reviews", siteId);
            if (!key) {
                return { ok: false, reason: "invalid_site_id", items: [], total: 0 };
            }
            var rawRes = readRaw(key);
            if (!rawRes.ok) {
                return { ok: false, reason: rawRes.reason, items: [], total: 0 };
            }
            var parsed = validateReviewsPayload(rawRes.raw);
            if (!parsed.ok) {
                return { ok: false, reason: parsed.reason, items: [], total: 0 };
            }
            var hasPageFilter = isPlainObject(filter) && filter.page_id !== undefined && filter.page_id !== null;
            var hasRevFilter = isPlainObject(filter) && filter.revision_id !== undefined && filter.revision_id !== null;
            var filterPageId = hasPageFilter ? parsePositiveInt(filter.page_id) : null;
            var filterRevId = hasRevFilter ? parseNonNegativeInt(filter.revision_id, null) : null;

            var result = [];
            var all = parsed.data.items;
            for (var i = 0; i < all.length; i++) {
                var item = all[i];
                if (hasPageFilter && item.page_id !== filterPageId) continue;
                if (hasRevFilter && item.revision_id !== filterRevId) continue;
                result.push(cloneReviewItem(item));
            }
            return { ok: true, items: result, total: all.length };
        }

        function hasReview(siteId, queryOrPageId, revisionId, questionKey) {
            var q = normalizeReviewQuery(queryOrPageId, revisionId, questionKey);
            if (!q.page_id || q.revision_id === null || !q.question_key) {
                return false;
            }
            var listed = listReviews(siteId, { page_id: q.page_id, revision_id: q.revision_id });
            if (!listed.ok) return false;
            for (var i = 0; i < listed.items.length; i++) {
                if (listed.items[i].question_key === q.question_key) {
                    return true;
                }
            }
            return false;
        }

        function addReview(siteId, entry) {
            var sid = parsePositiveInt(siteId);
            var key = buildKey("reviews", sid);
            if (!key) {
                return { ok: false, reason: "invalid_site_id" };
            }
            if (!isPlainObject(entry)) {
                return { ok: false, reason: "invalid_entry" };
            }
            var pid = parsePositiveInt(entry.page_id);
            var revId = parseNonNegativeInt(entry.revision_id, 0);
            var qKey = normalizeQuestionKey(entry.question_key);
            if (!pid || revId === null || !qKey) {
                return { ok: false, reason: "invalid_entry" };
            }

            var current = readRaw(key);
            if (!current.ok) {
                return { ok: false, reason: current.reason };
            }
            var validated = validateReviewsPayload(current.raw);
            if (!validated.ok) {
                return { ok: false, reason: validated.reason };
            }

            var items = validated.data.items;
            var existingIdx = -1;
            for (var i = 0; i < items.length; i++) {
                if (
                    items[i].page_id === pid &&
                    items[i].revision_id === revId &&
                    items[i].question_key === qKey
                ) {
                    existingIdx = i;
                    break;
                }
            }

            if (existingIdx === -1 && items.length >= MAX_REVIEW_ITEMS) {
                return {
                    ok: false,
                    reason: "limit_exceeded",
                    limit: MAX_REVIEW_ITEMS,
                    count: items.length
                };
            }

            // 严格白名单：仅保存编号与可选白名单题号，绝不保存题干、答案、标题、URL 或用户信息
            var savedEntry = {
                page_id: pid,
                revision_id: revId,
                question_key: qKey,
                marked_at: normalizeTimestamp(entry.marked_at, clockFn)
            };
            var existed = existingIdx !== -1;
            var safeLabel = normalizeReviewLabel(entry.label);
            if (!safeLabel && existed && items[existingIdx].label) {
                // 重复标记未提供有效 label 时保留既有合法白名单题号
                safeLabel = normalizeReviewLabel(items[existingIdx].label);
            }
            if (safeLabel) {
                savedEntry.label = safeLabel;
            }
            if (existed) {
                items[existingIdx] = savedEntry;
            } else {
                items.push(savedEntry);
            }

            var writeRes = writeRaw(key, JSON.stringify({ version: SCHEMA_VERSION, items: items }));
            if (!writeRes.ok) {
                return { ok: false, reason: writeRes.reason };
            }
            notifySubscribers({ kind: "reviews", siteId: sid, key: key, source: "local" });
            return {
                ok: true,
                item: cloneReviewItem(savedEntry),
                count: items.length,
                already_existed: existed
            };
        }

        function removeReview(siteId, queryOrPageId, revisionId, questionKey) {
            var sid = parsePositiveInt(siteId);
            var key = buildKey("reviews", sid);
            if (!key) {
                return { ok: false, reason: "invalid_site_id" };
            }
            var q = normalizeReviewQuery(queryOrPageId, revisionId, questionKey);
            if (!q.page_id || q.revision_id === null || !q.question_key) {
                return { ok: false, reason: "invalid_entry" };
            }

            var current = readRaw(key);
            if (!current.ok) {
                return { ok: false, reason: current.reason };
            }
            var validated = validateReviewsPayload(current.raw);
            if (!validated.ok) {
                return { ok: false, reason: validated.reason };
            }

            var items = validated.data.items;
            var nextItems = [];
            var removed = false;
            for (var i = 0; i < items.length; i++) {
                var item = items[i];
                if (
                    item.page_id === q.page_id &&
                    item.revision_id === q.revision_id &&
                    item.question_key === q.question_key
                ) {
                    removed = true;
                    continue;
                }
                nextItems.push(item);
            }
            if (!removed) {
                return { ok: true, removed: false, count: items.length };
            }

            var nextRaw = nextItems.length === 0
                ? null
                : JSON.stringify({ version: SCHEMA_VERSION, items: nextItems });
            var writeRes = writeRaw(key, nextRaw);
            if (!writeRes.ok) {
                return { ok: false, reason: writeRes.reason };
            }
            notifySubscribers({ kind: "reviews", siteId: sid, key: key, source: "local" });
            return { ok: true, removed: true, count: nextItems.length };
        }

        function clearReviews(siteId, filter) {
            var sid = parsePositiveInt(siteId);
            var key = buildKey("reviews", sid);
            if (!key) {
                return { ok: false, reason: "invalid_site_id" };
            }
            var hasFilter = isPlainObject(filter) && (
                (filter.page_id !== undefined && filter.page_id !== null) ||
                (filter.revision_id !== undefined && filter.revision_id !== null)
            );
            if (!hasFilter) {
                // 仅删除当前站点复习标记键，严禁调用 localStorage.clear()
                var clearRes = writeRaw(key, null);
                if (!clearRes.ok) {
                    return { ok: false, reason: clearRes.reason };
                }
                notifySubscribers({ kind: "reviews", siteId: sid, key: key, source: "local" });
                return { ok: true };
            }

            var current = readRaw(key);
            if (!current.ok) {
                return { ok: false, reason: current.reason };
            }
            var validated = validateReviewsPayload(current.raw);
            if (!validated.ok) {
                return { ok: false, reason: validated.reason };
            }
            var hasPageFilter = filter.page_id !== undefined && filter.page_id !== null;
            var hasRevFilter = filter.revision_id !== undefined && filter.revision_id !== null;
            var filterPageId = hasPageFilter ? parsePositiveInt(filter.page_id) : null;
            var filterRevId = hasRevFilter ? parseNonNegativeInt(filter.revision_id, null) : null;

            var kept = [];
            for (var i = 0; i < validated.data.items.length; i++) {
                var item = validated.data.items[i];
                var matchPage = !hasPageFilter || item.page_id === filterPageId;
                var matchRev = !hasRevFilter || item.revision_id === filterRevId;
                if (matchPage && matchRev) continue;
                kept.push(item);
            }
            var nextRaw = kept.length === 0
                ? null
                : JSON.stringify({ version: SCHEMA_VERSION, items: kept });
            var writeRes = writeRaw(key, nextRaw);
            if (!writeRes.ok) {
                return { ok: false, reason: writeRes.reason };
            }
            notifySubscribers({ kind: "reviews", siteId: sid, key: key, source: "local" });
            return { ok: true, count: kept.length };
        }

        function subscribe(siteIdOrListener, maybeListener) {
            var siteId = null;
            var listener = null;
            if (typeof siteIdOrListener === "function") {
                listener = siteIdOrListener;
            } else {
                siteId = parsePositiveInt(siteIdOrListener);
                listener = maybeListener;
            }
            if (typeof listener !== "function") {
                return function () {};
            }
            var entry = { siteId: siteId, listener: listener };
            subscribers.push(entry);
            ensureStorageListener();

            return function unsubscribe() {
                var idx = subscribers.indexOf(entry);
                if (idx !== -1) {
                    subscribers.splice(idx, 1);
                }
                teardownStorageListenerIfIdle();
            };
        }

        return {
            SCHEMA_VERSION: SCHEMA_VERSION,
            LIMITS: {
                MAX_PROGRESS_ITEMS: MAX_PROGRESS_ITEMS,
                MAX_REVIEW_ITEMS: MAX_REVIEW_ITEMS,
                MAX_REVIEW_LABEL_LENGTH: MAX_REVIEW_LABEL_LENGTH
            },
            getKey: buildKey,
            normalizeReviewLabel: normalizeReviewLabel,
            getPreferences: getPreferences,
            setAutoRecord: setAutoRecord,
            getProgress: getProgress,
            saveProgress: saveProgress,
            removeProgress: removeProgress,
            clearProgress: clearProgress,
            listReviews: listReviews,
            hasReview: hasReview,
            addReview: addReview,
            removeReview: removeReview,
            clearReviews: clearReviews,
            subscribe: subscribe
        };
    }

    var defaultStore = createReadingStore();
    defaultStore.createReadingStore = createReadingStore;

    if (typeof window !== "undefined") {
        window.MyBlogReadingStore = defaultStore;
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = defaultStore;
    }
})(typeof window !== "undefined" ? window : globalThis);
