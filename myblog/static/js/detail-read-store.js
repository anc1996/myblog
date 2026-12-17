/**
 * 详情页手动已读集合存储公共模块 (detail-read-store.js)
 * 1. 严格负责独立键 localStorage["myblog:detail-read:v1:<site_id>"]（逗号分隔规范 base36 正整数，上限 4096 条）；
 * 2. 与 reading-store.js 严格隔离，绝不触碰 reading-* 键，绝不调用 localStorage.clear()；
 * 3. 解析阶段实施严格规范校验（禁止前导零、空白、大写、非法字符、重复或超限），遇坏数据不静默覆盖；
 * 4. 供详情页连读（detail-series.js）读写与学习目录（study_toc_progress.js）只读复用。
 */
(function (root) {
    "use strict";

    var KEY_PREFIX = "myblog:detail-read:v1:";
    var MAX_STORED_IDS = 4096;
    var BASE36_RE = /^[0-9a-z]+$/;

    function parsePositiveInt(raw) {
        if (raw === null || raw === undefined || raw === "") return null;
        if (typeof raw === "boolean") return null;
        var n = Number(raw);
        if (!Number.isSafeInteger(n) || n <= 0) return null;
        return n;
    }

    function getStorageKey(siteId) {
        var sid = parsePositiveInt(siteId);
        if (!sid) return null;
        return KEY_PREFIX + String(sid);
    }

    function isReadStorageKey(key, siteId) {
        var expected = getStorageKey(siteId);
        return Boolean(expected && typeof key === "string" && key === expected);
    }

    function parseStorageKey(key) {
        if (typeof key !== "string" || key.indexOf(KEY_PREFIX) !== 0) {
            return null;
        }
        var rawSiteId = key.slice(KEY_PREFIX.length);
        if (!/^[1-9]\d*$/.test(rawSiteId)) {
            return null;
        }
        var sid = parsePositiveInt(rawSiteId);
        return sid ? { siteId: sid, key: key } : null;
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

    function resolveStorage(options) {
        if (options && Object.prototype.hasOwnProperty.call(options, "storage")) {
            return options.storage;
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

    function parseReadPayload(raw) {
        if (raw === null || raw === undefined || raw === "") {
            return { ok: true, reason: "", ids: new Set() };
        }
        if (typeof raw !== "string") {
            return { ok: false, reason: "corrupt", ids: new Set() };
        }
        var parts = raw.split(",");
        if (parts.length > MAX_STORED_IDS) {
            return { ok: false, reason: "corrupt", ids: new Set() };
        }
        var ids = new Set();
        for (var i = 0; i < parts.length; i++) {
            var token = parts[i];
            if (!token || !BASE36_RE.test(token)) {
                return { ok: false, reason: "corrupt", ids: new Set() };
            }
            var num = parseInt(token, 36);
            if (!Number.isSafeInteger(num) || num <= 0 || num.toString(36) !== token) {
                return { ok: false, reason: "corrupt", ids: new Set() };
            }
            ids.add(num);
            if (ids.size > MAX_STORED_IDS) {
                return { ok: false, reason: "corrupt", ids: new Set() };
            }
        }
        return { ok: true, reason: "", ids: ids };
    }

    function serializeReadIds(idsIterable) {
        var unique = new Set();
        if (idsIterable && typeof idsIterable.forEach === "function") {
            idsIterable.forEach(function (val) {
                var num = parsePositiveInt(val);
                if (num) unique.add(num);
            });
        } else if (Array.isArray(idsIterable)) {
            for (var i = 0; i < idsIterable.length; i++) {
                var num = parsePositiveInt(idsIterable[i]);
                if (num) unique.add(num);
            }
        }
        var sorted = Array.from(unique).sort(function (a, b) {
            return a - b;
        });
        return sorted.map(function (n) {
            return n.toString(36);
        }).join(",");
    }

    function readIds(siteId, options) {
        var key = getStorageKey(siteId);
        if (!key) {
            return { ok: false, reason: "invalid_site_id", ids: new Set() };
        }
        var storage = resolveStorage(options);
        if (!storage || typeof storage.getItem !== "function") {
            return { ok: false, reason: "unavailable", ids: new Set() };
        }
        var raw;
        try {
            raw = storage.getItem(key);
        } catch (_err) {
            return { ok: false, reason: "unavailable", ids: new Set() };
        }
        return parseReadPayload(raw);
    }

    function writeIds(siteId, nextIds, options) {
        var key = getStorageKey(siteId);
        if (!key) {
            return { ok: false, reason: "invalid_site_id" };
        }
        var normalized = new Set();
        if (nextIds && typeof nextIds.forEach === "function") {
            nextIds.forEach(function (val) {
                var num = parsePositiveInt(val);
                if (num) normalized.add(num);
            });
        } else if (Array.isArray(nextIds)) {
            for (var i = 0; i < nextIds.length; i++) {
                var num = parsePositiveInt(nextIds[i]);
                if (num) normalized.add(num);
            }
        }
        if (normalized.size > MAX_STORED_IDS) {
            return { ok: false, reason: "limit" };
        }

        var storage = resolveStorage(options);
        if (!storage || typeof storage.setItem !== "function" || typeof storage.removeItem !== "function") {
            return { ok: false, reason: "unavailable" };
        }
        try {
            if (normalized.size === 0) {
                storage.removeItem(key);
            } else {
                storage.setItem(key, serializeReadIds(normalized));
            }
            return { ok: true, reason: "" };
        } catch (err) {
            return {
                ok: false,
                reason: isQuotaError(err) ? "quota" : "unavailable"
            };
        }
    }

    var api = {
        KEY_PREFIX: KEY_PREFIX,
        MAX_STORED_IDS: MAX_STORED_IDS,
        parsePositiveInt: parsePositiveInt,
        getStorageKey: getStorageKey,
        isReadStorageKey: isReadStorageKey,
        parseStorageKey: parseStorageKey,
        parseReadPayload: parseReadPayload,
        serializeReadIds: serializeReadIds,
        readIds: readIds,
        writeIds: writeIds
    };

    if (typeof window !== "undefined") {
        window.MyBlogDetailReadStore = api;
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = api;
    }
})(typeof window !== "undefined" ? window : globalThis);
