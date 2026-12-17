/**
 * 「我的阅读」中心页交互控制器 (reading-center.js)
 * 1. 读取 window.MyBlogReadingStore 中的继续阅读与待复习记录，按每批 <= 50 个 page_id
 *    调用 POST /api/v1/reading/resolve/ 执行三态核验（available / unavailable / failed）：
 *    - 严格校验 HTTP 200、JSON、status==="ok"、items 数组与单条结构；
 *    - 非空请求返回空 items 或非法载荷一律视为 failed（防止后端异常/断网误判为不可用）；
 *    - 仅在合法非空批次中未返回的 page_id 才判定为 unavailable；
 * 2. 严格使用 DOM API（createElement / textContent），全文件零 innerHTML，杜绝 XSS；
 * 3. failed / pending 记录绝不显示删除按钮，顶部提供仅重试失败批次的「重试核验」；
 *    存在 failed 或 pending 时禁用对应页签的「一键清空」；
 * 4. UX-18：复用 reading-store.js 集中白名单题号，旧记录回退「原标记第 N 题」，
 *    同篇同版本重复题号自动附加「· 题组 A / B」；版本一致允许跳题（附 &rev= 防竞态，答案保持折叠），
 *    版本变更或未知时绝不生成旧 hash / ?resume=1，降级为打开新版原文并支持精准移除；
 * 5. 支持自动记录开关、确认不可用安全清理、独立二次确认清空（严禁 localStorage.clear()）与跨标签页实时同步。
 */
(function (root) {
    "use strict";

    var MAX_RESOLVE_BATCH_SIZE = 50;
    var DEFAULT_RESOLVE_TIMEOUT_MS = 10000;
    var MAX_VERIFY_FOLLOWUPS = 5;
    var QUESTION_KEY_V1_RE = /^q1:([^:]+):(\d+):(\d+)$/;
    var SVG_NS = "http://www.w3.org/2000/svg";

    var fallbackReadingStore = null;
    if (typeof module !== "undefined" && module.exports && typeof require === "function") {
        try {
            fallbackReadingStore = require("./reading-store.js");
        } catch (_err) {
            fallbackReadingStore = null;
        }
    }

    function parsePositiveInt(raw) {
        if (raw === null || raw === undefined || raw === "") return null;
        if (typeof raw === "boolean") return null;
        var n = Number(raw);
        if (!Number.isSafeInteger(n) || n <= 0) return null;
        return n;
    }

    function sanitizeReviewLabel(raw, store) {
        var candidateStore = store || (root && root.MyBlogReadingStore) || fallbackReadingStore;
        if (candidateStore && typeof candidateStore.normalizeReviewLabel === "function") {
            return candidateStore.normalizeReviewLabel(raw);
        }
        return "";
    }

    function isSameKnownRevision(localRevisionId, resolvedMeta) {
        var localRev = parsePositiveInt(localRevisionId);
        var serverRev = resolvedMeta ? parsePositiveInt(resolvedMeta.revision_id) : null;
        return Boolean(localRev && serverRev && localRev === serverRev);
    }

    function getCookie(doc, name) {
        try {
            var cookieStr = doc && typeof doc.cookie === "string" ? doc.cookie : "";
            if (!cookieStr) return "";
            var parts = cookieStr.split(";");
            var prefix = name + "=";
            for (var i = 0; i < parts.length; i++) {
                var item = parts[i].trim();
                if (item.indexOf(prefix) === 0) {
                    return decodeURIComponent(item.slice(prefix.length));
                }
            }
        } catch (_err) {
            // 忽略受限 cookie 环境
        }
        return "";
    }

    function getCsrfToken(doc, scopeEl) {
        if (scopeEl && typeof scopeEl.querySelector === "function") {
            var scopedInput = scopeEl.querySelector('input[name="csrfmiddlewaretoken"]');
            if (scopedInput && scopedInput.value) {
                return String(scopedInput.value);
            }
        }
        var cookieToken = getCookie(doc, "csrftoken");
        if (cookieToken) return cookieToken;
        if (doc && typeof doc.querySelector === "function") {
            var globalInput = doc.querySelector('input[name="csrfmiddlewaretoken"]');
            if (globalInput && globalInput.value) {
                return String(globalInput.value);
            }
        }
        return "";
    }

    function getStorageErrorNotice(reason) {
        if (reason === "storage_unavailable") {
            return "当前浏览器限制了本地存储访问，无法读取或更新本机记录。";
        }
        if (reason === "corrupt_data") {
            return "检测到本地阅读数据格式异常，已停止覆盖写入；你可以通过右侧按钮独立清除对应数据后重新使用。";
        }
        if (reason === "unsupported_version") {
            return "检测到更新版本的本地阅读数据，当前页面暂不自动修改。";
        }
        if (reason === "quota_exceeded") {
            return "浏览器本地存储空间不足，请清理部分旧记录后重试。";
        }
        return "本地存储操作未能完成，请稍后重试。";
    }

    /**
     * 仅接受站内根相对路径（以单斜杠开头且非 // 或 /\）或同源 http/https URL，
     * 拒绝控制字符、跨源 URL 及 javascript:/data: 等危险协议。
     */
    function isSafePageUrl(rawUrl, win) {
        if (typeof rawUrl !== "string") return false;
        var trimmed = rawUrl.trim();
        if (!trimmed || /[\u0000-\u001f\u007f]/.test(trimmed)) return false;
        var winOrigin = (win && win.location && typeof win.location.origin === "string" && win.location.origin !== "null")
            ? win.location.origin
            : "";
        var isRootRelative = trimmed.charAt(0) === "/" && trimmed.charAt(1) !== "/" && trimmed.charAt(1) !== "\\";
        var isHttpAbsolute = /^https?:\/\//i.test(trimmed);
        if (!isRootRelative && !(winOrigin && isHttpAbsolute)) {
            return false;
        }
        var baseOrigin = winOrigin || "http://localhost";
        try {
            var parsed = new URL(trimmed, baseOrigin);
            if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
                return false;
            }
            if (parsed.origin !== baseOrigin) {
                return false;
            }
            return true;
        } catch (_err) {
            return false;
        }
    }

    function buildArticleUrl(rawUrl, win) {
        if (!isSafePageUrl(rawUrl, win)) return "";
        var trimmed = rawUrl.trim();
        var hashIdx = trimmed.indexOf("#");
        return hashIdx === -1 ? trimmed : trimmed.slice(0, hashIdx);
    }

    function buildResumeUrl(rawUrl, win) {
        var base = buildArticleUrl(rawUrl, win);
        if (!base) return "";
        var sep = base.indexOf("?") === -1 ? "?" : "&";
        return base + sep + "resume=1";
    }

    function buildReviewUrl(rawUrl, questionKey, win, revisionId) {
        var base = buildArticleUrl(rawUrl, win);
        if (!base) return "";
        var hash = "#review=" + encodeURIComponent(String(questionKey || ""));
        var rev = parsePositiveInt(revisionId);
        if (rev) {
            hash += "&rev=" + String(rev);
        }
        return base + hash;
    }

    function formatQuestionKeyLabel(questionKey) {
        var raw = String(questionKey || "").trim();
        var match = QUESTION_KEY_V1_RE.exec(raw);
        if (match) {
            var qNum = Number(match[2]);
            var subNum = Number(match[3]);
            if (subNum > 0) {
                return "原标记第 " + qNum + " 题 · 小题（" + subNum + "）";
            }
            return "原标记第 " + qNum + " 题";
        }
        return "原标记待复习题目";
    }

    function parseQuestionKeyParts(questionKey) {
        var raw = String(questionKey || "").trim();
        var match = QUESTION_KEY_V1_RE.exec(raw);
        if (!match) {
            return { blockKey: "", ordinal: 0, subOrdinal: 0, raw: raw };
        }
        return {
            blockKey: match[1],
            ordinal: Number(match[2]),
            subOrdinal: Number(match[3]),
            raw: raw
        };
    }

    function getReviewItemIdentity(item) {
        return String(item.page_id) + "::" + String(item.revision_id) + "::" + String(item.question_key);
    }

    function getBaseQuestionLabel(item, store) {
        var safeLabel = sanitizeReviewLabel(item && item.label, store);
        if (safeLabel) return safeLabel;
        return formatQuestionKeyLabel(item && item.question_key);
    }

    /**
     * 同篇文章同版本出现重复题号（如多 Markdown 积木均存在「习题 17」）时，
     * 按确定性顺序自动附加「· 题组 A / B」以消除歧义。
     */
    function buildDisplayLabelsForGroup(items, store) {
        var buckets = new Map();
        for (var i = 0; i < items.length; i++) {
            var it = items[i];
            var base = getBaseQuestionLabel(it, store);
            var bucketKey = String(it.revision_id) + "::" + base;
            var list = buckets.get(bucketKey);
            if (!list) {
                list = [];
                buckets.set(bucketKey, list);
            }
            list.push(it);
        }

        var labelMap = new Map();
        var letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";
        buckets.forEach(function (list) {
            if (list.length <= 1) {
                labelMap.set(getReviewItemIdentity(list[0]), getBaseQuestionLabel(list[0], store));
                return;
            }
            var sorted = list.slice().sort(function (a, b) {
                var pa = parseQuestionKeyParts(a.question_key);
                var pb = parseQuestionKeyParts(b.question_key);
                if (pa.blockKey !== pb.blockKey) return pa.blockKey < pb.blockKey ? -1 : 1;
                if (pa.ordinal !== pb.ordinal) return pa.ordinal - pb.ordinal;
                if (pa.subOrdinal !== pb.subOrdinal) return pa.subOrdinal - pb.subOrdinal;
                if (pa.raw !== pb.raw) return pa.raw < pb.raw ? -1 : 1;
                return 0;
            });
            for (var j = 0; j < sorted.length; j++) {
                var suffix = j < letters.length ? letters.charAt(j) : String(j + 1);
                labelMap.set(
                    getReviewItemIdentity(sorted[j]),
                    getBaseQuestionLabel(sorted[j], store) + " · 题组 " + suffix
                );
            }
        });
        return labelMap;
    }

    function formatShortTime(isoStr) {
        if (typeof isoStr !== "string" || !isoStr.trim()) return "";
        var ts = Date.parse(isoStr);
        if (Number.isNaN(ts)) return "";
        var d = new Date(ts);
        var pad = function (n) { return n < 10 ? "0" + n : String(n); };
        return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
            " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
    }

    function formatProgressPercent(ratio) {
        var num = Number(ratio);
        if (!Number.isFinite(num) || num < 0) num = 0;
        if (num > 1) num = 1;
        return Math.round(num * 100) + "%";
    }

    /**
     * 去重、过滤正整数并按每批 <= 50 切分 page_ids。
     */
    function chunkPageIds(pageIds, batchSize) {
        var limit = parsePositiveInt(batchSize) || MAX_RESOLVE_BATCH_SIZE;
        if (limit > MAX_RESOLVE_BATCH_SIZE) {
            limit = MAX_RESOLVE_BATCH_SIZE;
        }
        var seen = new Set();
        var unique = [];
        var list = Array.isArray(pageIds) ? pageIds : [];
        for (var i = 0; i < list.length; i++) {
            var pid = parsePositiveInt(list[i]);
            if (!pid || seen.has(pid)) continue;
            seen.add(pid);
            unique.push(pid);
        }
        var batches = [];
        for (var start = 0; start < unique.length; start += limit) {
            batches.push(unique.slice(start, start + limit));
        }
        return batches;
    }

    function validateResolvedItem(rawItem, batchSet, win) {
        if (!rawItem || typeof rawItem !== "object" || Array.isArray(rawItem)) {
            return null;
        }
        if (typeof rawItem.page_id !== "number" || typeof rawItem.revision_id !== "number") {
            return null;
        }
        var pid = parsePositiveInt(rawItem.page_id);
        if (!pid || (batchSet && !batchSet.has(pid))) {
            return null;
        }
        if (typeof rawItem.title !== "string" || typeof rawItem.url !== "string") {
            return null;
        }
        if (!isSafePageUrl(rawItem.url, win)) {
            return null;
        }
        var revId = parsePositiveInt(rawItem.revision_id);
        if (!revId) {
            return null;
        }
        var authoredOn;
        if (rawItem.authored_on === null || rawItem.authored_on === undefined) {
            authoredOn = "";
        } else if (typeof rawItem.authored_on === "string") {
            authoredOn = rawItem.authored_on.trim();
        } else {
            return null;
        }
        return {
            page_id: pid,
            revision_id: revId,
            title: rawItem.title,
            url: rawItem.url.trim(),
            authored_on: authoredOn
        };
    }

    /**
     * 分批调用 POST /api/v1/reading/resolve/，按每批 <= 50 产出三态结果：
     *   - available: 合法非空批次中成功返回；
     *   - unavailable: 合法非空批次中明确未返回；
     *   - failed: HTTP 非 200 / 超时 / 网络异常 / JSON 非法 / 载荷结构非法（含不安全 URL、非正版本、重复项）/ 非空请求返回空 items。
     */
    function resolvePagesInBatches(pageIds, options) {
        var opts = options || {};
        var apiUrl = opts.resolveApiUrl || "/api/v1/reading/resolve/";
        var fetchFn = opts.fetch;
        var csrfToken = opts.csrfToken || "";
        var win = opts.window || (typeof window !== "undefined" ? window : null);
        var timeoutMs = parsePositiveInt(opts.timeoutMs) || DEFAULT_RESOLVE_TIMEOUT_MS;
        var externalSignal = opts.signal || null;
        var batches = chunkPageIds(pageIds, opts.batchSize || MAX_RESOLVE_BATCH_SIZE);
        var resolvedMap = new Map();
        var statusByPageId = new Map();
        var availableIds = new Set();
        var unavailableIds = new Set();
        var failedIds = new Set();

        if (batches.length === 0) {
            return Promise.resolve({
                ok: true,
                error: "",
                resolvedMap: resolvedMap,
                statusByPageId: statusByPageId,
                availableIds: availableIds,
                unavailableIds: unavailableIds,
                failedIds: failedIds,
                batchesSent: 0,
                failedBatches: 0
            });
        }
        if (typeof fetchFn !== "function") {
            for (var b = 0; b < batches.length; b++) {
                for (var idx = 0; idx < batches[b].length; idx++) {
                    failedIds.add(batches[b][idx]);
                    statusByPageId.set(batches[b][idx], "failed");
                }
            }
            return Promise.resolve({
                ok: false,
                error: "fetch_unavailable",
                resolvedMap: resolvedMap,
                statusByPageId: statusByPageId,
                availableIds: availableIds,
                unavailableIds: unavailableIds,
                failedIds: failedIds,
                batchesSent: 0,
                failedBatches: batches.length
            });
        }

        var batchesSent = 0;
        var failedBatches = 0;
        var chain = Promise.resolve();
        var hadError = false;
        var lastError = "";

        function fetchBatchJsonWithTimeout(batch) {
            var controller = typeof AbortController === "function" ? new AbortController() : null;
            var timerId = null;
            var timedOut = false;
            var cancelled = false;
            var setTimerFn = (win && typeof win.setTimeout === "function")
                ? win.setTimeout.bind(win)
                : setTimeout;
            var clearTimerFn = (win && typeof win.clearTimeout === "function")
                ? win.clearTimeout.bind(win)
                : clearTimeout;

            function abortInternal() {
                if (!controller) return;
                try {
                    controller.abort();
                } catch (_abortErr) {
                    // 忽略受限环境 abort 异常
                }
            }

            function clearBatchTimer() {
                if (timerId !== null) {
                    clearTimerFn(timerId);
                    timerId = null;
                }
            }

            var fetchInit = {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "X-CSRFToken": csrfToken,
                    "X-Requested-With": "XMLHttpRequest"
                },
                body: JSON.stringify({ page_ids: batch })
            };
            if (controller) {
                fetchInit.signal = controller.signal;
            }

            var onExternalAbort = null;
            var timeoutPromise = new Promise(function (_resolve, reject) {
                if (externalSignal && externalSignal.aborted) {
                    cancelled = true;
                    abortInternal();
                    reject(new Error("aborted"));
                    return;
                }
                if (externalSignal && typeof externalSignal.addEventListener === "function") {
                    onExternalAbort = function () {
                        cancelled = true;
                        clearBatchTimer();
                        abortInternal();
                        reject(new Error("aborted"));
                    };
                    externalSignal.addEventListener("abort", onExternalAbort, { once: true });
                }
                timerId = setTimerFn(function () {
                    timedOut = true;
                    abortInternal();
                    reject(new Error("timeout"));
                }, timeoutMs);
            });

            function cleanup() {
                clearBatchTimer();
                if (externalSignal && onExternalAbort && typeof externalSignal.removeEventListener === "function") {
                    externalSignal.removeEventListener("abort", onExternalAbort);
                    onExternalAbort = null;
                }
            }

            var requestPromise = Promise.resolve()
                .then(function () {
                    if (cancelled) {
                        throw new Error("aborted");
                    }
                    return fetchFn(apiUrl, fetchInit);
                })
                .then(function (resp) {
                    if (cancelled || timedOut) {
                        throw new Error(timedOut ? "timeout" : "aborted");
                    }
                    if (!resp || resp.status !== 200 || resp.ok === false) {
                        throw new Error("http_" + (resp ? resp.status : "error"));
                    }
                    if (typeof resp.json !== "function") {
                        throw new Error("invalid_payload");
                    }
                    return resp.json();
                });

            // 超时后若底层 fetch/json 迟到拒绝，吞掉悬空 rejection 防止未捕获异常
            requestPromise.catch(function () {});

            return Promise.race([requestPromise, timeoutPromise]).then(
                function (payload) {
                    cleanup();
                    return payload;
                },
                function (err) {
                    cleanup();
                    throw err;
                }
            );
        }

        batches.forEach(function (batch) {
            chain = chain.then(function () {
                batchesSent += 1;
                var batchSet = new Set(batch);
                return fetchBatchJsonWithTimeout(batch)
                    .then(function (payload) {
                        if (
                            !payload ||
                            typeof payload !== "object" ||
                            Array.isArray(payload) ||
                            payload.status !== "ok" ||
                            !Array.isArray(payload.items)
                        ) {
                            throw new Error("invalid_payload");
                        }
                        // 非空批次返回空 items 一律按 failed 保护（后端查库异常同样可能返回空列表）
                        if (batch.length > 0 && payload.items.length === 0) {
                            throw new Error("empty_batch");
                        }
                        if (payload.items.length > batch.length) {
                            throw new Error("malformed_item");
                        }
                        var batchItems = new Map();
                        for (var i = 0; i < payload.items.length; i++) {
                            var validated = validateResolvedItem(payload.items[i], batchSet, win);
                            if (!validated) {
                                throw new Error("malformed_item");
                            }
                            if (batchItems.has(validated.page_id)) {
                                throw new Error("duplicate_item");
                            }
                            batchItems.set(validated.page_id, validated);
                        }
                        if (batchItems.size === 0) {
                            throw new Error("empty_batch");
                        }
                        for (var j = 0; j < batch.length; j++) {
                            var reqPid = batch[j];
                            if (batchItems.has(reqPid)) {
                                resolvedMap.set(reqPid, batchItems.get(reqPid));
                                availableIds.add(reqPid);
                                statusByPageId.set(reqPid, "available");
                            } else {
                                unavailableIds.add(reqPid);
                                statusByPageId.set(reqPid, "unavailable");
                            }
                        }
                    })
                    .catch(function (err) {
                        hadError = true;
                        failedBatches += 1;
                        lastError = err && err.message ? err.message : "network_error";
                        for (var k = 0; k < batch.length; k++) {
                            failedIds.add(batch[k]);
                            statusByPageId.set(batch[k], "failed");
                        }
                    });
            });
        });

        return chain.then(function () {
            return {
                ok: !hadError,
                error: hadError ? lastError : "",
                resolvedMap: resolvedMap,
                statusByPageId: statusByPageId,
                availableIds: availableIds,
                unavailableIds: unavailableIds,
                failedIds: failedIds,
                batchesSent: batchesSent,
                failedBatches: failedBatches
            };
        });
    }

    function clearContainer(el) {
        while (el && el.firstChild) {
            el.removeChild(el.firstChild);
        }
    }

    var ICON_PATHS = {
        alert: [["path", "m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"], ["path", "M12 9v4"], ["path", "M12 17h.01"]],
        info: [["circle", "12,12,10"], ["path", "M12 16v-4"], ["path", "M12 8h.01"]],
        slash: [["circle", "12,12,10"], ["path", "m4.9 4.9 14.2 14.2"]],
        refresh: [["path", "M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"], ["path", "M3 3v5h5"]],
        calendar: [["path", "M8 2v4"], ["path", "M16 2v4"], ["rect", "3,4,18,18,2"], ["path", "M3 10h18"]],
        clock: [["circle", "12,12,10"], ["polyline", "12 6 12 12 16 14"]]
    };

    function createIconNode(doc, name) {
        var shapes = ICON_PATHS[name];
        if (!shapes || !doc || typeof doc.createElementNS !== "function") return null;
        var svg = doc.createElementNS(SVG_NS, "svg");
        svg.setAttribute("width", "16");
        svg.setAttribute("height", "16");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "1.75");
        svg.setAttribute("stroke-linecap", "round");
        svg.setAttribute("stroke-linejoin", "round");
        svg.setAttribute("aria-hidden", "true");
        svg.setAttribute("class", "ui-icon");
        for (var i = 0; i < shapes.length; i++) {
            var tag = shapes[i][0];
            var val = shapes[i][1];
            var node = doc.createElementNS(SVG_NS, tag);
            if (tag === "path") {
                node.setAttribute("d", val);
            } else if (tag === "polyline") {
                node.setAttribute("points", val);
            } else if (tag === "circle") {
                var c = val.split(",");
                node.setAttribute("cx", c[0]);
                node.setAttribute("cy", c[1]);
                node.setAttribute("r", c[2]);
            } else if (tag === "rect") {
                var r = val.split(",");
                node.setAttribute("x", r[0]);
                node.setAttribute("y", r[1]);
                node.setAttribute("width", r[2]);
                node.setAttribute("height", r[3]);
                node.setAttribute("rx", r[4]);
            }
            svg.appendChild(node);
        }
        return svg;
    }

    function appendIcon(doc, parent, name) {
        var icon = createIconNode(doc, name);
        if (icon) parent.appendChild(icon);
    }

    function safeFocus(el) {
        if (!el || typeof el.focus !== "function") return;
        try {
            el.focus({ preventScroll: true });
        } catch (_err) {
            el.focus();
        }
    }

    function resolveEffectiveStatus(pageId, resolvedMap, statusByPageId, win) {
        var resolved = resolvedMap ? resolvedMap.get(pageId) : null;
        if (statusByPageId) {
            var rawStatus = statusByPageId.get(pageId);
            if (!rawStatus || rawStatus === "pending") {
                return { status: "pending", meta: null };
            }
            if (rawStatus === "failed") {
                return { status: "failed", meta: null };
            }
            if (rawStatus === "unavailable") {
                return { status: "unavailable", meta: null };
            }
            if (rawStatus === "available" && resolved && isSafePageUrl(resolved.url, win)) {
                return { status: "available", meta: resolved };
            }
            return { status: "failed", meta: null };
        }
        if (resolved && isSafePageUrl(resolved.url, win)) {
            return { status: "available", meta: resolved };
        }
        return { status: "unavailable", meta: null };
    }

    function appendEmptyState(doc, container, titleText, descText) {
        clearContainer(container);
        var box = doc.createElement("div");
        box.className = "reading-empty-state";

        var title = doc.createElement("h2");
        title.className = "reading-empty-title";
        title.textContent = titleText;

        var desc = doc.createElement("p");
        desc.className = "reading-empty-desc";
        desc.textContent = descText;

        box.appendChild(title);
        box.appendChild(desc);
        container.appendChild(box);
    }

    function renderVerifyBanner(doc, bannerEl, opts) {
        if (!bannerEl) return;
        clearContainer(bannerEl);
        if (!opts || !opts.failedCount) {
            bannerEl.hidden = true;
            return;
        }
        bannerEl.hidden = false;

        var main = doc.createElement("div");
        main.className = "reading-verify-banner-main";
        appendIcon(doc, main, "alert");

        var text = doc.createElement("p");
        text.className = "reading-verify-banner-text";
        if (opts.allFailed) {
            text.textContent = "核验接口返回异常或整批空响应，已触发全量保护：全部 " +
                opts.failedCount + " " + opts.unit +
                "本机记录均已保留，未将任何文章判定为不可用，请稍后重试。";
        } else {
            text.textContent = "部分文章核验失败（" + opts.failedCount + " " + opts.unit +
                "），本机记录已保留，未判定为不可用，请稍后重试。";
        }
        main.appendChild(text);
        bannerEl.appendChild(main);

        var actions = doc.createElement("div");
        actions.className = "reading-verify-banner-actions";

        var retryBtn = doc.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "reading-btn reading-btn--warning reading-btn--sm";
        retryBtn.setAttribute("data-reading-retry-verify", "1");
        retryBtn.disabled = Boolean(opts.retrying);
        retryBtn.setAttribute("aria-busy", opts.retrying ? "true" : "false");
        appendIcon(doc, retryBtn, "refresh");
        var labelSpan = doc.createElement("span");
        labelSpan.textContent = opts.retrying ? "核验中…" : "重试核验";
        retryBtn.appendChild(labelSpan);
        retryBtn.addEventListener("click", function () {
            if (typeof opts.onRetry === "function") {
                opts.onRetry();
            }
        });
        actions.appendChild(retryBtn);
        bannerEl.appendChild(actions);
    }

    /**
     * 纯 DOM API 渲染「继续阅读」列表，严禁任何 innerHTML。
     */
    function renderContinueList(doc, container, entries, resolvedMap, handlers, win) {
        clearContainer(container);
        if (!entries || entries.length === 0) {
            appendEmptyState(
                doc,
                container,
                "暂无继续阅读记录",
                "在开启自动记录的状态下，于文章详情页有效阅读满 15 秒后，进度会自动保存在当前浏览器。"
            );
            return;
        }

        var statusByPageId = handlers && handlers.statusByPageId ? handlers.statusByPageId : null;
        var ul = doc.createElement("ul");
        ul.className = "reading-list";
        ul.setAttribute("data-reading-continue-items", "1");

        for (var i = 0; i < entries.length; i++) {
            (function (entry) {
                var ver = resolveEffectiveStatus(entry.page_id, resolvedMap, statusByPageId, win);
                var li = doc.createElement("li");
                li.className = "reading-list-item";
                li.setAttribute("data-page-id", String(entry.page_id));
                li.setAttribute("data-verify-status", ver.status);

                var main = doc.createElement("div");
                main.className = "reading-item-main";

                var actions = doc.createElement("div");
                actions.className = "reading-item-actions";

                if (ver.status === "available" && ver.meta) {
                    var resolved = ver.meta;
                    var sameRev = isSameKnownRevision(entry.revision_id, resolved);
                    var targetUrl = sameRev
                        ? buildResumeUrl(resolved.url, win)
                        : buildArticleUrl(resolved.url, win);

                    var titleLink = doc.createElement("a");
                    titleLink.className = "reading-item-title";
                    titleLink.setAttribute("href", targetUrl);
                    titleLink.textContent = resolved.title || ("文章 #" + entry.page_id);
                    main.appendChild(titleLink);

                    var meta = doc.createElement("div");
                    meta.className = "reading-item-meta";

                    var pctSpan = doc.createElement("span");
                    pctSpan.className = "reading-meta-piece reading-progress-pill";
                    pctSpan.textContent = "已读约 " + formatProgressPercent(entry.article_ratio);
                    meta.appendChild(pctSpan);

                    var timeText = formatShortTime(entry.updated_at);
                    if (timeText) {
                        var timeSpan = doc.createElement("span");
                        timeSpan.className = "reading-meta-piece";
                        appendIcon(doc, timeSpan, "clock");
                        var timeLabel = doc.createElement("span");
                        timeLabel.textContent = "上次阅读 " + timeText;
                        timeSpan.appendChild(timeLabel);
                        meta.appendChild(timeSpan);
                    }

                    if (resolved.authored_on) {
                        var dateSpan = doc.createElement("span");
                        dateSpan.className = "reading-meta-piece";
                        appendIcon(doc, dateSpan, "calendar");
                        var dateLabel = doc.createElement("span");
                        dateLabel.textContent = "成文于 " + resolved.authored_on;
                        dateSpan.appendChild(dateLabel);
                        meta.appendChild(dateSpan);
                    }

                    main.appendChild(meta);

                    if (!sameRev) {
                        li.classList.add("is-stale-revision");
                        var staleNote = doc.createElement("div");
                        staleNote.className = "reading-stale-note";
                        staleNote.setAttribute("data-continue-stale-warning", "1");
                        appendIcon(doc, staleNote, "info");
                        var staleText = doc.createElement("span");
                        staleText.textContent = (parsePositiveInt(entry.revision_id) && parsePositiveInt(resolved.revision_id))
                            ? "原文已更新，原阅读位置可能已变化，已改为打开新版原文。"
                            : "文章版本信息不完整，已改为打开原文顶部。";
                        staleNote.appendChild(staleText);
                        main.appendChild(staleNote);
                    }

                    var continueLink = doc.createElement("a");
                    continueLink.className = "reading-btn reading-btn--outline reading-btn--sm";
                    continueLink.setAttribute("href", targetUrl);
                    continueLink.textContent = sameRev ? "继续阅读" : "查看新版原文";
                    actions.appendChild(continueLink);

                    var removeBtn = doc.createElement("button");
                    removeBtn.type = "button";
                    removeBtn.className = "reading-btn reading-btn--ghost reading-btn--sm";
                    removeBtn.setAttribute("data-reading-remove-progress", String(entry.page_id));
                    removeBtn.textContent = "移除";
                    removeBtn.addEventListener("click", function () {
                        if (handlers && typeof handlers.onRemoveProgress === "function") {
                            handlers.onRemoveProgress(entry.page_id, resolved.title || ("文章 #" + entry.page_id));
                        }
                    });
                    actions.appendChild(removeBtn);
                } else if (ver.status === "failed") {
                    // 核验失败：温和警告态，保护本机记录，绝不提供删除按钮
                    li.classList.add("is-failed");
                    var failRow = doc.createElement("div");
                    failRow.className = "reading-item-title-row";
                    appendIcon(doc, failRow, "alert");
                    var failTitle = doc.createElement("span");
                    failTitle.className = "reading-item-title is-warning";
                    failTitle.textContent = "暂时无法核验这篇文章（编号 #" + entry.page_id + "）";
                    failRow.appendChild(failTitle);
                    main.appendChild(failRow);

                    var failMeta = doc.createElement("div");
                    failMeta.className = "reading-item-meta";
                    var failDesc = doc.createElement("span");
                    failDesc.className = "reading-meta-piece";
                    failDesc.textContent = "本机记录已保留，请稍后重试";
                    failMeta.appendChild(failDesc);

                    var failTime = formatShortTime(entry.updated_at);
                    var failPct = doc.createElement("span");
                    failPct.className = "reading-meta-piece";
                    failPct.textContent = "已读约 " + formatProgressPercent(entry.article_ratio) +
                        (failTime ? " · 上次阅读 " + failTime : "");
                    failMeta.appendChild(failPct);
                    main.appendChild(failMeta);
                } else if (ver.status === "pending") {
                    // 核验进行中：保护本机记录，不显示删除按钮
                    li.classList.add("is-pending");
                    var pendRow = doc.createElement("div");
                    pendRow.className = "reading-item-title-row";
                    appendIcon(doc, pendRow, "clock");
                    var pendTitle = doc.createElement("span");
                    pendTitle.className = "reading-item-title is-muted";
                    pendTitle.textContent = "正在核验文章状态（编号 #" + entry.page_id + "）…";
                    pendRow.appendChild(pendTitle);
                    main.appendChild(pendRow);

                    var pendMeta = doc.createElement("div");
                    pendMeta.className = "reading-item-meta";
                    var pendDesc = doc.createElement("span");
                    pendDesc.className = "reading-meta-piece";
                    pendDesc.textContent = "已读约 " + formatProgressPercent(entry.article_ratio);
                    pendMeta.appendChild(pendDesc);
                    main.appendChild(pendMeta);
                } else {
                    // 确认不可用（合法非空批次未返回或 URL 非法）：弱化灰态 + 行内二次确认清理
                    li.classList.add("is-unavailable");
                    var unavailRow = doc.createElement("div");
                    unavailRow.className = "reading-item-title-row";
                    appendIcon(doc, unavailRow, "slash");
                    var unavailTitle = doc.createElement("span");
                    unavailTitle.className = "reading-item-title is-muted";
                    unavailTitle.textContent = "该文章当前不可访问（编号 #" + entry.page_id + "）";
                    unavailRow.appendChild(unavailTitle);
                    main.appendChild(unavailRow);

                    var unavailMeta = doc.createElement("div");
                    unavailMeta.className = "reading-item-meta";
                    var unavailNote = doc.createElement("span");
                    unavailNote.className = "reading-meta-piece";
                    unavailNote.textContent = "文章可能已下架、转为非公开或访问权限发生变化";
                    unavailMeta.appendChild(unavailNote);
                    var unavailTime = formatShortTime(entry.updated_at);
                    if (unavailTime) {
                        var unavailTimeSpan = doc.createElement("span");
                        unavailTimeSpan.className = "reading-meta-piece";
                        unavailTimeSpan.textContent = "上次阅读 " + unavailTime;
                        unavailMeta.appendChild(unavailTimeSpan);
                    }
                    main.appendChild(unavailMeta);

                    var cleanupBtn = doc.createElement("button");
                    cleanupBtn.type = "button";
                    cleanupBtn.className = "reading-btn reading-btn--outline reading-btn--sm";
                    cleanupBtn.setAttribute("data-reading-remove-progress", String(entry.page_id));
                    cleanupBtn.textContent = "清理本条记录";
                    cleanupBtn.addEventListener("click", function () {
                        if (handlers && typeof handlers.onRemoveProgress === "function") {
                            handlers.onRemoveProgress(entry.page_id, "");
                        }
                    });
                    actions.appendChild(cleanupBtn);
                }

                li.appendChild(main);
                if (actions.childNodes.length > 0) {
                    li.appendChild(actions);
                }
                ul.appendChild(li);
            })(entries[i]);
        }

        container.appendChild(ul);
    }

    /**
     * 纯 DOM API 按文章分组渲染「待复习」列表，严禁任何 innerHTML。
     */
    function renderReviewList(doc, container, reviewItems, resolvedMap, handlers, win) {
        clearContainer(container);
        if (!reviewItems || reviewItems.length === 0) {
            appendEmptyState(
                doc,
                container,
                "暂无待复习题目",
                "阅读含习题的文章时，进入「学习模式」并点击「标记复习」，题目会集中归类到这里。"
            );
            return;
        }

        var statusByPageId = handlers && handlers.statusByPageId ? handlers.statusByPageId : null;
        var storeRef = handlers && handlers.store ? handlers.store : null;

        // 按 page_id 分组，保留每组最近标记时间用于倒序排列
        var groupsByPage = new Map();
        for (var i = 0; i < reviewItems.length; i++) {
            var item = reviewItems[i];
            var group = groupsByPage.get(item.page_id);
            if (!group) {
                group = { page_id: item.page_id, latestTs: 0, items: [] };
                groupsByPage.set(item.page_id, group);
            }
            var ts = Date.parse(item.marked_at) || 0;
            if (ts > group.latestTs) group.latestTs = ts;
            group.items.push(item);
        }

        var groups = Array.from(groupsByPage.values());
        groups.sort(function (a, b) {
            if (b.latestTs !== a.latestTs) return b.latestTs - a.latestTs;
            return a.page_id - b.page_id;
        });

        var wrapper = doc.createElement("div");
        wrapper.className = "reading-review-groups";
        wrapper.setAttribute("data-reading-review-groups", "1");

        for (var g = 0; g < groups.length; g++) {
            (function (group) {
                var ver = resolveEffectiveStatus(group.page_id, resolvedMap, statusByPageId, win);
                var displayLabels = buildDisplayLabelsForGroup(group.items, storeRef);

                var section = doc.createElement("section");
                section.className = "reading-review-group";
                section.setAttribute("data-review-group-page-id", String(group.page_id));
                section.setAttribute("data-verify-status", ver.status);

                var header = doc.createElement("div");
                header.className = "reading-review-group-header";

                var headerMain = doc.createElement("div");
                headerMain.className = "reading-review-group-title-wrap";

                var headingRow = doc.createElement("div");
                headingRow.className = "reading-review-group-heading";

                var headerActions = doc.createElement("div");
                headerActions.className = "reading-item-actions";

                if (ver.status === "available" && ver.meta) {
                    var resolved = ver.meta;
                    var articleLink = doc.createElement("a");
                    articleLink.className = "reading-item-title";
                    articleLink.setAttribute("href", buildArticleUrl(resolved.url, win));
                    articleLink.textContent = resolved.title || ("文章 #" + group.page_id);
                    headingRow.appendChild(articleLink);

                    var countSpan = doc.createElement("span");
                    countSpan.className = "reading-group-count";
                    countSpan.textContent = group.items.length + " 道待复习";
                    headingRow.appendChild(countSpan);
                    headerMain.appendChild(headingRow);

                    if (resolved.authored_on) {
                        var metaNote = doc.createElement("p");
                        metaNote.className = "reading-review-group-note";
                        metaNote.textContent = "成文于 " + resolved.authored_on;
                        headerMain.appendChild(metaNote);
                    }
                } else if (ver.status === "failed") {
                    // 核验失败分组：保留全部记录，绝不提供删除按钮
                    section.classList.add("is-failed");
                    appendIcon(doc, headingRow, "alert");
                    var failTitle = doc.createElement("span");
                    failTitle.className = "reading-item-title is-warning";
                    failTitle.textContent = "暂时无法核验这篇文章（编号 #" + group.page_id + "）";
                    headingRow.appendChild(failTitle);

                    var failCount = doc.createElement("span");
                    failCount.className = "reading-group-count";
                    failCount.textContent = group.items.length + " 道标记已保留";
                    headingRow.appendChild(failCount);
                    headerMain.appendChild(headingRow);

                    var failNote = doc.createElement("p");
                    failNote.className = "reading-review-group-note";
                    failNote.textContent = "本机记录已保留，未判定为不可用，请点击上方「重试核验」。";
                    headerMain.appendChild(failNote);
                } else if (ver.status === "pending") {
                    section.classList.add("is-pending");
                    appendIcon(doc, headingRow, "clock");
                    var pendTitle = doc.createElement("span");
                    pendTitle.className = "reading-item-title is-muted";
                    pendTitle.textContent = "正在核验文章状态（编号 #" + group.page_id + "）…";
                    headingRow.appendChild(pendTitle);

                    var pendCount = doc.createElement("span");
                    pendCount.className = "reading-group-count";
                    pendCount.textContent = group.items.length + " 道标记";
                    headingRow.appendChild(pendCount);
                    headerMain.appendChild(headingRow);
                } else {
                    // 确认不可用分组：弱化灰态 + 组头行内确认清理
                    section.classList.add("is-unavailable");
                    appendIcon(doc, headingRow, "slash");
                    var mutedTitle = doc.createElement("span");
                    mutedTitle.className = "reading-item-title is-muted";
                    mutedTitle.textContent = "该文章当前不可访问（编号 #" + group.page_id + "）";
                    headingRow.appendChild(mutedTitle);

                    var unavailCount = doc.createElement("span");
                    unavailCount.className = "reading-group-count";
                    unavailCount.textContent = group.items.length + " 道标记";
                    headingRow.appendChild(unavailCount);
                    headerMain.appendChild(headingRow);

                    var unavailNote = doc.createElement("p");
                    unavailNote.className = "reading-review-group-note";
                    unavailNote.textContent = "文章可能已下架、转为非公开或访问权限发生变化";
                    headerMain.appendChild(unavailNote);

                    var clearGroupBtn = doc.createElement("button");
                    clearGroupBtn.type = "button";
                    clearGroupBtn.className = "reading-btn reading-btn--outline reading-btn--sm";
                    clearGroupBtn.setAttribute("data-reading-clear-review-page", String(group.page_id));
                    clearGroupBtn.textContent = "清理本题组标记";
                    clearGroupBtn.addEventListener("click", function () {
                        if (handlers && typeof handlers.onClearReviewPage === "function") {
                            handlers.onClearReviewPage(group.page_id);
                        }
                    });
                    headerActions.appendChild(clearGroupBtn);
                }

                header.appendChild(headerMain);
                if (headerActions.childNodes.length > 0) {
                    header.appendChild(headerActions);
                }
                section.appendChild(header);

                var qList = doc.createElement("ul");
                qList.className = "reading-review-item-list";

                for (var k = 0; k < group.items.length; k++) {
                    (function (revItem) {
                        var displayLabel = displayLabels.get(getReviewItemIdentity(revItem)) ||
                            getBaseQuestionLabel(revItem, storeRef);
                        var sameRev = ver.status === "available" && ver.meta
                            ? isSameKnownRevision(revItem.revision_id, ver.meta)
                            : false;
                        var isStaleRevision = ver.status === "available" && ver.meta && !sameRev;

                        var qLi = doc.createElement("li");
                        qLi.className = "reading-review-item";
                        qLi.setAttribute("data-question-key", revItem.question_key);
                        qLi.setAttribute("data-revision-id", String(revItem.revision_id));
                        if (isStaleRevision) {
                            qLi.classList.add("is-stale-revision");
                        }

                        var qInfo = doc.createElement("div");
                        qInfo.className = "reading-review-item-info";

                        var primaryRow = doc.createElement("div");
                        primaryRow.className = "reading-review-item-primary";

                        var qLabel = doc.createElement("span");
                        qLabel.className = "reading-review-question-label";
                        qLabel.textContent = displayLabel;
                        primaryRow.appendChild(qLabel);

                        var markedTime = formatShortTime(revItem.marked_at);
                        if (markedTime) {
                            var markedSpan = doc.createElement("span");
                            markedSpan.className = "reading-review-item-time";
                            markedSpan.textContent = "标记于 " + markedTime;
                            primaryRow.appendChild(markedSpan);
                        }
                        qInfo.appendChild(primaryRow);

                        if (isStaleRevision) {
                            var staleWarn = doc.createElement("div");
                            staleWarn.className = "reading-stale-note";
                            staleWarn.setAttribute("data-review-stale-warning", "1");
                            appendIcon(doc, staleWarn, "info");
                            var staleText = doc.createElement("span");
                            staleText.textContent = (parsePositiveInt(revItem.revision_id) && parsePositiveInt(ver.meta.revision_id))
                                ? "原文已更新，原定位可能已变化。请在新版中确认题目，按需重新标记。"
                                : "文章版本信息不完整，暂不自动跳题。请打开原文确认题目，按需重新标记。";
                            staleWarn.appendChild(staleText);
                            qInfo.appendChild(staleWarn);
                        }

                        qLi.appendChild(qInfo);

                        // available 显示正常跳题或新版降级按钮；unavailable 统一在组头确认清理；failed/pending 绝无删除按钮
                        if (ver.status === "available" && ver.meta) {
                            var qActions = doc.createElement("div");
                            qActions.className = "reading-item-actions";

                            if (isStaleRevision) {
                                var openNewLink = doc.createElement("a");
                                openNewLink.className = "reading-btn reading-btn--outline reading-btn--sm";
                                openNewLink.setAttribute("href", buildArticleUrl(ver.meta.url, win));
                                openNewLink.textContent = "查看新版原文";
                                qActions.appendChild(openNewLink);

                                var removeOldBtn = doc.createElement("button");
                                removeOldBtn.type = "button";
                                removeOldBtn.className = "reading-btn reading-btn--ghost reading-btn--sm";
                                removeOldBtn.setAttribute("data-reading-remove-review", revItem.question_key);
                                removeOldBtn.setAttribute("data-reading-remove-revision", String(revItem.revision_id));
                                removeOldBtn.textContent = "移除旧标记";
                                removeOldBtn.addEventListener("click", function () {
                                    if (handlers && typeof handlers.onRemoveReview === "function") {
                                        handlers.onRemoveReview(revItem, displayLabel, true);
                                    }
                                });
                                qActions.appendChild(removeOldBtn);
                            } else {
                                var goLink = doc.createElement("a");
                                goLink.className = "reading-btn reading-btn--outline reading-btn--sm";
                                goLink.setAttribute(
                                    "href",
                                    buildReviewUrl(ver.meta.url, revItem.question_key, win, revItem.revision_id)
                                );
                                goLink.textContent = "去复习";
                                qActions.appendChild(goLink);

                                var doneBtn = doc.createElement("button");
                                doneBtn.type = "button";
                                doneBtn.className = "reading-btn reading-btn--ghost reading-btn--sm";
                                doneBtn.setAttribute("data-reading-remove-review", revItem.question_key);
                                doneBtn.setAttribute("data-reading-remove-revision", String(revItem.revision_id));
                                doneBtn.textContent = "完成复习";
                                doneBtn.addEventListener("click", function () {
                                    if (handlers && typeof handlers.onRemoveReview === "function") {
                                        handlers.onRemoveReview(revItem, displayLabel, false);
                                    }
                                });
                                qActions.appendChild(doneBtn);
                            }

                            qLi.appendChild(qActions);
                        }

                        qList.appendChild(qLi);
                    })(group.items[k]);
                }

                section.appendChild(qList);
                wrapper.appendChild(section);
            })(groups[g]);
        }

        container.appendChild(wrapper);
    }

    function initReadingCenter(options) {
        var opts = options || {};
        var win = opts.window || (typeof window !== "undefined" ? window : null);
        var doc = opts.document || (typeof document !== "undefined" ? document : null);
        if (!win || !doc) return null;

        var rootEl = opts.rootEl || doc.querySelector("[data-reading-center]");
        if (!rootEl) return null;

        var siteId = parsePositiveInt(rootEl.getAttribute("data-reading-site-id"));
        var resolveApiUrl = rootEl.getAttribute("data-resolve-api-url") || "/api/v1/reading/resolve/";
        var activeTab = rootEl.getAttribute("data-active-tab") || "bookmarks";
        var store = opts.store || (win.MyBlogReadingStore || null);
        var fetchFn = opts.fetch || (typeof win.fetch === "function" ? win.fetch.bind(win) : null);
        var resolveTimeoutMs = parsePositiveInt(opts.resolveTimeoutMs) || DEFAULT_RESOLVE_TIMEOUT_MS;

        var continueCountEl = rootEl.querySelector('[data-reading-tab-count="continue"]');
        var reviewCountEl = rootEl.querySelector('[data-reading-tab-count="review"]');

        var autoRecordToggle = rootEl.querySelector("[data-reading-auto-record-toggle]");
        var clearProgressConfirmBtn = rootEl.querySelector("[data-reading-clear-progress-confirm]");
        var continueSummaryEl = rootEl.querySelector("[data-reading-continue-summary]");
        var continueVerifyBannerEl = rootEl.querySelector("[data-reading-continue-verify-banner]");
        var continueStatusEl = rootEl.querySelector("[data-reading-continue-status]");
        var continueListEl = rootEl.querySelector("[data-reading-continue-list]");

        var clearReviewsConfirmBtn = rootEl.querySelector("[data-reading-clear-reviews-confirm]");
        var reviewSummaryEl = rootEl.querySelector("[data-reading-review-summary]");
        var reviewVerifyBannerEl = rootEl.querySelector("[data-reading-review-verify-banner]");
        var reviewStatusEl = rootEl.querySelector("[data-reading-review-status]");
        var reviewListEl = rootEl.querySelector("[data-reading-review-list]");

        var bookmarksStatusEl = rootEl.querySelector("[data-reading-bookmarks-status]");

        var unsubscribeStore = null;
        var destroyed = false;
        var mutatingLocally = false;
        var destroyController = typeof AbortController === "function" ? new AbortController() : null;

        function runLocalMutation(fn) {
            mutatingLocally = true;
            try {
                return fn();
            } finally {
                mutatingLocally = false;
            }
        }

        function setStatusEl(el, message, tone) {
            if (!el) return;
            var normalizedTone = tone === true ? "warning" : (tone === false ? "" : String(tone || ""));
            el.textContent = message || "";
            if (el.classList) {
                el.classList.toggle("is-warning", Boolean(message && normalizedTone === "warning"));
                el.classList.toggle("is-success", Boolean(message && normalizedTone === "success"));
            }
        }

        function focusStatusRegion(el) {
            if (!el) return;
            if (el.setAttribute) {
                el.setAttribute("tabindex", "-1");
            }
            safeFocus(el);
        }

        function closeConfirmDisclosures(kind) {
            var selector = kind
                ? '[data-reading-confirm-clear="' + kind + '"]'
                : "[data-reading-confirm-clear]";
            var list = rootEl.querySelectorAll(selector);
            for (var i = 0; i < list.length; i++) {
                list[i].open = false;
            }
        }

        function syncClearControl(kind, opts) {
            var details = rootEl.querySelector('[data-reading-confirm-clear="' + kind + '"]');
            var disabledBtn = rootEl.querySelector('[data-reading-clear-disabled="' + kind + '"]');
            var reasonEl = rootEl.querySelector('[data-reading-clear-guard-reason="' + kind + '"]');
            var confirmBtn = kind === "progress" ? clearProgressConfirmBtn : clearReviewsConfirmBtn;

            var blocked = Boolean(opts.hasPending || opts.hasFailed);
            var hideAll = !opts.allowOnError && opts.itemCount === 0 && !blocked;

            if (hideAll) {
                if (details) {
                    details.open = false;
                    details.hidden = true;
                }
                if (disabledBtn) disabledBtn.hidden = true;
                if (reasonEl) {
                    reasonEl.textContent = "";
                    reasonEl.hidden = true;
                }
                if (confirmBtn) {
                    confirmBtn.disabled = false;
                    confirmBtn.removeAttribute("aria-disabled");
                }
                return;
            }

            if (blocked) {
                if (details) {
                    details.open = false;
                    details.hidden = true;
                }
                if (confirmBtn) {
                    confirmBtn.disabled = true;
                    confirmBtn.setAttribute("aria-disabled", "true");
                }
                if (disabledBtn) {
                    disabledBtn.hidden = false;
                    disabledBtn.disabled = true;
                    disabledBtn.setAttribute("aria-disabled", "true");
                }
                if (reasonEl) {
                    reasonEl.textContent = opts.hasPending
                        ? "正在核验文章状态，核验完成后可清除记录。"
                        : "存在核验失败的记录，为防止误删已禁用清空，请先重试核验。";
                    reasonEl.hidden = false;
                }
                return;
            }

            if (details) details.hidden = false;
            if (disabledBtn) disabledBtn.hidden = true;
            if (reasonEl) {
                reasonEl.textContent = "";
                reasonEl.hidden = true;
            }
            if (confirmBtn) {
                confirmBtn.disabled = false;
                confirmBtn.removeAttribute("aria-disabled");
            }
        }

        function countStatusesForIds(ids, panelState) {
            var available = 0;
            var unavailable = 0;
            var failed = 0;
            var pending = 0;
            for (var i = 0; i < ids.length; i++) {
                var ver = resolveEffectiveStatus(ids[i], panelState.resolvedMap, panelState.statusByPageId, win);
                if (ver.status === "available") available += 1;
                else if (ver.status === "failed") failed += 1;
                else if (ver.status === "pending") pending += 1;
                else unavailable += 1;
            }
            return {
                available: available,
                unavailable: unavailable,
                failed: failed,
                pending: pending
            };
        }

        function getFailedIdsForPanel(ids, panelState) {
            var seen = new Set();
            var out = [];
            for (var i = 0; i < ids.length; i++) {
                var pid = ids[i];
                if (seen.has(pid)) continue;
                seen.add(pid);
                if (panelState.statusByPageId.get(pid) === "failed") {
                    out.push(pid);
                }
            }
            return out;
        }

        function getUnverifiedIdsForPanel(ids, panelState) {
            var seen = new Set();
            var out = [];
            for (var i = 0; i < ids.length; i++) {
                var pid = ids[i];
                if (seen.has(pid)) continue;
                seen.add(pid);
                var st = panelState.statusByPageId.get(pid);
                if (!st || st === "pending") {
                    out.push(pid);
                }
            }
            return out;
        }

        function pruneRemovedIds(ids, panelState) {
            var activeSet = new Set(ids);
            panelState.statusByPageId.forEach(function (_st, pid) {
                if (!activeSet.has(pid)) {
                    panelState.statusByPageId.delete(pid);
                    panelState.resolvedMap.delete(pid);
                }
            });
        }

        function updateTabBadges() {
            if (!store || !siteId) return;
            if (continueCountEl) {
                var progRes = store.getProgress(siteId);
                var progCount = progRes.ok && progRes.items ? Object.keys(progRes.items).length : 0;
                if (progCount > 0) {
                    continueCountEl.textContent = String(progCount);
                    continueCountEl.hidden = false;
                } else {
                    continueCountEl.textContent = "";
                    continueCountEl.hidden = true;
                }
            }
            if (reviewCountEl) {
                var revRes = store.listReviews(siteId);
                var revCount = revRes.ok ? revRes.items.length : 0;
                if (revCount > 0) {
                    reviewCountEl.textContent = String(revCount);
                    reviewCountEl.hidden = false;
                } else {
                    reviewCountEl.textContent = "";
                    reviewCountEl.hidden = true;
                }
            }
        }

        function syncAutoRecordToggle() {
            if (!autoRecordToggle || !store || !siteId) return;
            var prefRes = store.getPreferences(siteId);
            if (!prefRes.ok) {
                autoRecordToggle.checked = false;
                if (continuePanel) {
                    continuePanel.setStorageStatus(getStorageErrorNotice(prefRes.reason), "warning");
                } else {
                    setStatusEl(continueStatusEl, getStorageErrorNotice(prefRes.reason), "warning");
                }
                return;
            }
            autoRecordToggle.checked = Boolean(prefRes.preferences.auto_record);
        }

        function readSortedContinueEntries() {
            var progRes = store.getProgress(siteId);
            if (!progRes.ok) return progRes;
            var entries = Object.keys(progRes.items).map(function (k) { return progRes.items[k]; });
            entries.sort(function (a, b) {
                var ta = Date.parse(a.updated_at) || 0;
                var tb = Date.parse(b.updated_at) || 0;
                if (tb !== ta) return tb - ta;
                return b.page_id - a.page_id;
            });
            return { ok: true, items: entries };
        }

        /**
         * 统一封装「继续阅读 / 待复习」面板的三态核验、仅重试失败批次、过期响应防护与清空保护。
         */
        function createVerifiedPanel(spec) {
            var state = {
                resolvedMap: new Map(),
                statusByPageId: new Map(),
                pending: false,
                retrying: false,
                statusKind: "",
                seq: 0
            };

            function syncStatusVisibility() {
                if (!spec.statusEl || !spec.statusEl.classList) return;
                // 当顶部核验异常条已展示且状态区为同义核验播报时，改用 sr-only 保留无障碍 live 播报并消除视觉重复告警
                var duplicateWithVerifyBanner = Boolean(
                    spec.verifyBannerEl &&
                    !spec.verifyBannerEl.hidden &&
                    state.statusKind === "verify"
                );
                spec.statusEl.classList.toggle("sr-only", duplicateWithVerifyBanner);
            }

            function setPanelStatus(message, tone, kind) {
                state.statusKind = message ? (kind || "verify") : "";
                setStatusEl(spec.statusEl, message, tone);
                syncStatusVisibility();
            }

            function clearVerifyStatusIfStale() {
                if (state.statusKind === "verify" || state.statusKind === "storage") {
                    setPanelStatus("", "", "");
                }
            }

            function renderStorageReadError(reason) {
                state.pending = false;
                state.retrying = false;
                state.resolvedMap.clear();
                state.statusByPageId.clear();
                renderVerifyBanner(doc, spec.verifyBannerEl, { failedCount: 0 });
                syncClearControl(spec.clearKind, { itemCount: 0, hasPending: false, hasFailed: false, allowOnError: true });
                setPanelStatus(getStorageErrorNotice(reason), "warning", "storage");
                appendEmptyState(doc, spec.listEl, spec.readErrorTitle, getStorageErrorNotice(reason));
            }

            function paint(items) {
                var ids = items.map(function (it) { return it.page_id; });
                var counts = countStatusesForIds(ids, state);
                var hasPending = state.pending || state.retrying || counts.pending > 0;
                var hasFailed = counts.failed > 0;

                if (spec.summaryEl) {
                    if (items.length === 0) {
                        spec.summaryEl.textContent = spec.emptySummary;
                    } else if (state.pending && counts.pending > 0) {
                        spec.summaryEl.textContent = "正在核验 " + items.length + " " + spec.unit + spec.pendingLabel + "…";
                    } else {
                        var parts = [counts.available + " " + spec.unit + "可访问"];
                        if (counts.unavailable > 0 || counts.failed > 0) {
                            parts.push(counts.unavailable + " " + spec.unit + "当前不可用");
                        }
                        if (counts.failed > 0) {
                            parts.push(counts.failed + " " + spec.unit + "核验失败");
                        }
                        spec.summaryEl.textContent = parts.join(" · ");
                    }
                }

                renderVerifyBanner(doc, spec.verifyBannerEl, {
                    failedCount: counts.failed,
                    allFailed: counts.failed > 0 && counts.available === 0 && counts.unavailable === 0,
                    unit: spec.unit,
                    retrying: state.retrying,
                    onRetry: retryFailed
                });
                syncStatusVisibility();

                syncClearControl(spec.clearKind, {
                    itemCount: items.length,
                    hasPending: hasPending,
                    hasFailed: hasFailed,
                    allowOnError: false
                });

                spec.renderList(items, state, function repaintAfterMutation() {
                    updateTabBadges();
                    var latest = spec.readItems();
                    if (!latest.ok) {
                        state.seq += 1;
                        renderStorageReadError(latest.reason);
                        return;
                    }
                    var latestIds = latest.items.map(function (it) { return it.page_id; });
                    pruneRemovedIds(latestIds, state);
                    var missingIds = getUnverifiedIdsForPanel(latestIds, state);
                    if (missingIds.length > 0 && !state.pending && !state.retrying) {
                        var nextSeq = ++state.seq;
                        verifyIdsForSeq(missingIds, nextSeq, {
                            mode: "followup",
                            originMode: "followup",
                            pass: 0,
                            preserveActionStatus: true,
                            initialItems: latest.items
                        });
                    } else {
                        paint(latest.items);
                    }
                    focusStatusRegion(spec.statusEl);
                });
            }

            function applyResolveResult(resolvedRes) {
                resolvedRes.statusByPageId.forEach(function (st, pid) {
                    state.statusByPageId.set(pid, st);
                    if (st === "available" && resolvedRes.resolvedMap.has(pid)) {
                        state.resolvedMap.set(pid, resolvedRes.resolvedMap.get(pid));
                    } else {
                        state.resolvedMap.delete(pid);
                    }
                });
            }

            function verifyIdsForSeq(targetIds, seq, runCtx) {
                var mode = runCtx.mode || "refresh";
                var pass = runCtx.pass || 0;
                var isRetry = mode === "retry";

                if (isRetry) {
                    state.retrying = true;
                    state.pending = false;
                } else {
                    state.pending = true;
                    state.retrying = false;
                    for (var i = 0; i < targetIds.length; i++) {
                        state.statusByPageId.set(targetIds[i], "pending");
                    }
                }

                if (runCtx.initialItems) {
                    paint(runCtx.initialItems);
                } else {
                    var preRead = spec.readItems();
                    if (preRead.ok) paint(preRead.items);
                }

                return resolvePagesInBatches(targetIds, {
                    resolveApiUrl: resolveApiUrl,
                    fetch: fetchFn,
                    csrfToken: getCsrfToken(doc, rootEl),
                    window: win,
                    timeoutMs: resolveTimeoutMs,
                    signal: destroyController ? destroyController.signal : null
                }).then(function (resolvedRes) {
                    if (destroyed || seq !== state.seq) return;
                    applyResolveResult(resolvedRes);

                    if (isRetry && runCtx.retrySummary) {
                        runCtx.retrySummary.recoveredAvailable += resolvedRes.availableIds.size;
                        runCtx.retrySummary.confirmedUnavailable += resolvedRes.unavailableIds.size;
                    }

                    var latest = spec.readItems();
                    if (!latest.ok) {
                        renderStorageReadError(latest.reason);
                        return;
                    }

                    var latestIds = latest.items.map(function (it) { return it.page_id; });
                    pruneRemovedIds(latestIds, state);
                    var missingIds = getUnverifiedIdsForPanel(latestIds, state);
                    if (missingIds.length > 0 && pass < MAX_VERIFY_FOLLOWUPS) {
                        return verifyIdsForSeq(missingIds, seq, {
                            mode: "followup",
                            pass: pass + 1,
                            originMode: runCtx.originMode || mode,
                            hadRetryFocus: runCtx.hadRetryFocus,
                            retrySummary: runCtx.retrySummary,
                            preserveActionStatus: runCtx.preserveActionStatus,
                            initialItems: latest.items
                        });
                    }

                    state.pending = false;
                    state.retrying = false;

                    var finalCounts = countStatusesForIds(latestIds, state);
                    var originMode = runCtx.originMode || mode;
                    if (originMode === "retry") {
                        if (finalCounts.failed > 0) {
                            setPanelStatus(
                                "仍有 " + finalCounts.failed + " " + spec.unit + "核验失败，已继续保留本机记录，请稍后重试。",
                                "warning",
                                "verify"
                            );
                        } else if (finalCounts.pending > 0) {
                            setPanelStatus("仍有新增记录尚未完成核验，请稍后刷新重试。", "warning", "verify");
                        } else {
                            var summary = runCtx.retrySummary || { recoveredAvailable: 0, confirmedUnavailable: 0 };
                            if (summary.recoveredAvailable > 0 && summary.confirmedUnavailable === 0) {
                                setPanelStatus("核验完成：已恢复可访问文章状态，异常提示已解除。", "success", "verify");
                            } else if (summary.recoveredAvailable > 0 && summary.confirmedUnavailable > 0) {
                                setPanelStatus("核验完成：已恢复部分可访问文章，其余已确认当前不可访问。", "success", "verify");
                            } else if (summary.confirmedUnavailable > 0) {
                                setPanelStatus("核验完成：重试的文章已确认当前不可访问，异常提示已解除。", "", "verify");
                            } else {
                                setPanelStatus("核验完成：异常提示已解除。", "success", "verify");
                            }
                        }
                    } else if (finalCounts.failed > 0) {
                        var allFailed = finalCounts.available === 0 && finalCounts.unavailable === 0 && finalCounts.pending === 0;
                        setPanelStatus(
                            allFailed
                                ? "文章核验失败，本机记录已保留，请稍后点击重试核验。"
                                : "部分文章核验失败，本机记录已保留，请点击重试核验。",
                            "warning",
                            "verify"
                        );
                    } else if (finalCounts.pending > 0) {
                        setPanelStatus("仍有新增记录尚未完成核验，请稍后刷新重试。", "warning", "verify");
                    } else if (!runCtx.preserveActionStatus) {
                        clearVerifyStatusIfStale();
                    }

                    paint(latest.items);

                    if (runCtx.hadRetryFocus) {
                        var nextRetryBtn = spec.verifyBannerEl && typeof spec.verifyBannerEl.querySelector === "function"
                            ? spec.verifyBannerEl.querySelector("[data-reading-retry-verify]")
                            : null;
                        if (nextRetryBtn && !spec.verifyBannerEl.hidden) {
                            safeFocus(nextRetryBtn);
                        } else {
                            focusStatusRegion(spec.statusEl);
                        }
                    }
                });
            }

            function retryFailed() {
                if (destroyed || !spec.listEl || !store || !siteId) return Promise.resolve();
                if (state.pending || state.retrying) return Promise.resolve();

                var seq = ++state.seq;
                var before = spec.readItems();
                if (!before.ok) {
                    renderStorageReadError(before.reason);
                    return Promise.resolve();
                }
                var failedIds = getFailedIdsForPanel(before.items.map(function (it) { return it.page_id; }), state);
                if (failedIds.length === 0) {
                    clearVerifyStatusIfStale();
                    paint(before.items);
                    return Promise.resolve();
                }

                var activeEl = doc.activeElement || null;
                var hadRetryFocus = Boolean(
                    activeEl && spec.verifyBannerEl &&
                    typeof spec.verifyBannerEl.contains === "function" &&
                    spec.verifyBannerEl.contains(activeEl)
                );

                setPanelStatus("正在重新核验失败的文章…", "", "verify");
                return verifyIdsForSeq(failedIds, seq, {
                    mode: "retry",
                    originMode: "retry",
                    pass: 0,
                    hadRetryFocus: hadRetryFocus,
                    retrySummary: { recoveredAvailable: 0, confirmedUnavailable: 0 },
                    initialItems: before.items
                });
            }

            function refresh(refreshOpts) {
                if (destroyed || !spec.listEl || !store || !siteId) return Promise.resolve();
                var preserveActionStatus = Boolean(refreshOpts && refreshOpts.preserveActionStatus);
                // 必须在任何存储读取（含损坏早退）前递增 seq，彻底阻断旧异步回调覆盖
                var seq = ++state.seq;
                state.pending = false;
                state.retrying = false;
                if (!preserveActionStatus) {
                    clearVerifyStatusIfStale();
                }
                if (spec.beforeRefresh) spec.beforeRefresh();
                updateTabBadges();

                var res = spec.readItems();
                if (!res.ok) {
                    renderStorageReadError(res.reason);
                    return Promise.resolve();
                }

                var items = res.items;
                if (items.length === 0) {
                    state.resolvedMap.clear();
                    state.statusByPageId.clear();
                    paint([]);
                    return Promise.resolve();
                }

                var pageIds = items.map(function (it) { return it.page_id; });
                state.resolvedMap.clear();
                state.statusByPageId.clear();
                return verifyIdsForSeq(pageIds, seq, {
                    mode: "refresh",
                    originMode: "refresh",
                    pass: 0,
                    preserveActionStatus: preserveActionStatus,
                    initialItems: items
                });
            }

            function syncLocal() {
                if (destroyed || !spec.listEl || !store || !siteId) return Promise.resolve();
                if (spec.beforeRefresh) spec.beforeRefresh();
                updateTabBadges();

                var latest = spec.readItems();
                if (!latest.ok) {
                    state.seq += 1;
                    renderStorageReadError(latest.reason);
                    return Promise.resolve();
                }
                var latestIds = latest.items.map(function (it) { return it.page_id; });
                if (state.pending || state.retrying) {
                    // 正在核验中：先把新增 ID 渲染为 pending（无清理按钮、锁定清空），待当前批次结束后自动跟进核验
                    paint(latest.items);
                    return Promise.resolve();
                }
                pruneRemovedIds(latestIds, state);
                var missingIds = getUnverifiedIdsForPanel(latestIds, state);
                if (missingIds.length > 0) {
                    var seq = ++state.seq;
                    return verifyIdsForSeq(missingIds, seq, {
                        mode: "followup",
                        originMode: "followup",
                        pass: 0,
                        initialItems: latest.items
                    });
                }
                var counts = countStatusesForIds(latestIds, state);
                if (counts.failed === 0) {
                    clearVerifyStatusIfStale();
                }
                paint(latest.items);
                return Promise.resolve();
            }

            function isClearBlocked() {
                if (state.pending || state.retrying) return true;
                var latest = spec.readItems();
                if (!latest.ok) return false;
                var counts = countStatusesForIds(latest.items.map(function (it) { return it.page_id; }), state);
                return counts.failed > 0 || counts.pending > 0;
            }

            return {
                refresh: refresh,
                retryFailed: retryFailed,
                syncLocal: syncLocal,
                setStorageStatus: function (message, tone) { setPanelStatus(message, tone, "storage"); },
                setActionStatus: function (message, tone) { setPanelStatus(message, tone, "action"); },
                isClearBlocked: isClearBlocked,
                invalidate: function () { state.seq += 1; }
            };
        }

        var continuePanel = createVerifiedPanel({
            clearKind: "progress",
            unit: "篇",
            pendingLabel: "本机阅读记录",
            emptySummary: "当前浏览器暂无继续阅读记录。",
            readErrorTitle: "无法读取本机阅读记录",
            summaryEl: continueSummaryEl,
            verifyBannerEl: continueVerifyBannerEl,
            statusEl: continueStatusEl,
            listEl: continueListEl,
            beforeRefresh: syncAutoRecordToggle,
            readItems: readSortedContinueEntries,
            renderList: function (items, state, onMutated) {
                renderContinueList(doc, continueListEl, items, state.resolvedMap, {
                    statusByPageId: state.statusByPageId,
                    store: store,
                    onRemoveProgress: function (pid, titleText) {
                        var rm = runLocalMutation(function () { return store.removeProgress(siteId, pid); });
                        if (!rm.ok) {
                            continuePanel.setActionStatus(getStorageErrorNotice(rm.reason), "warning");
                            return;
                        }
                        state.resolvedMap.delete(pid);
                        state.statusByPageId.delete(pid);
                        continuePanel.setActionStatus(
                            titleText ? "已移除《" + titleText + "》的阅读记录。" : "已清理不可访问文章（编号 #" + pid + "）的继续阅读记录。",
                            ""
                        );
                        onMutated();
                    }
                }, win);
            }
        });

        var reviewPanel = createVerifiedPanel({
            clearKind: "reviews",
            unit: "道",
            pendingLabel: "待复习题目",
            emptySummary: "当前浏览器暂无待复习题目。",
            readErrorTitle: "无法读取本机待复习标记",
            summaryEl: reviewSummaryEl,
            verifyBannerEl: reviewVerifyBannerEl,
            statusEl: reviewStatusEl,
            listEl: reviewListEl,
            readItems: function () { return store.listReviews(siteId); },
            renderList: function (items, state, onMutated) {
                renderReviewList(doc, reviewListEl, items, state.resolvedMap, {
                    statusByPageId: state.statusByPageId,
                    store: store,
                    onRemoveReview: function (revItem, displayLabel, isOldMark) {
                        var rm = runLocalMutation(function () {
                            return store.removeReview(siteId, {
                                page_id: revItem.page_id,
                                revision_id: revItem.revision_id,
                                question_key: revItem.question_key
                            });
                        });
                        if (!rm.ok) {
                            reviewPanel.setActionStatus(getStorageErrorNotice(rm.reason), "warning");
                            return;
                        }
                        reviewPanel.setActionStatus(
                            isOldMark
                                ? "已移除旧版标记「" + displayLabel + "」，同篇下的其他版本标记不受影响。"
                                : "已完成「" + displayLabel + "」复习并移出列表。",
                            ""
                        );
                        onMutated();
                    },
                    onClearReviewPage: function (pid) {
                        var clr = runLocalMutation(function () { return store.clearReviews(siteId, { page_id: pid }); });
                        if (!clr.ok) {
                            reviewPanel.setActionStatus(getStorageErrorNotice(clr.reason), "warning");
                            return;
                        }
                        state.resolvedMap.delete(pid);
                        state.statusByPageId.delete(pid);
                        reviewPanel.setActionStatus("已清理不可访问文章（编号 #" + pid + "）的待复习标记。", "");
                        onMutated();
                    }
                }, win);
            }
        });

        function onAutoRecordChange() {
            if (!autoRecordToggle || !store || !siteId) return;
            var desired = Boolean(autoRecordToggle.checked);
            var res = runLocalMutation(function () { return store.setAutoRecord(siteId, desired); });
            if (!res.ok) {
                autoRecordToggle.checked = !desired;
                continuePanel.setActionStatus(getStorageErrorNotice(res.reason), "warning");
                return;
            }
            continuePanel.setActionStatus(
                desired
                    ? "已开启自动记录阅读位置。"
                    : "已关闭自动记录阅读位置，后续阅读不再写入新进度。",
                ""
            );
        }

        function onClearProgressConfirm() {
            if (!store || !siteId) return;
            if (continuePanel.isClearBlocked()) {
                closeConfirmDisclosures("progress");
                continuePanel.setActionStatus("存在核验中或核验失败的记录，为防止误删已禁用清空。", "warning");
                return;
            }
            var res = runLocalMutation(function () { return store.clearProgress(siteId); });
            closeConfirmDisclosures("progress");
            if (!res.ok) {
                continuePanel.setActionStatus(getStorageErrorNotice(res.reason), "warning");
                return;
            }
            continuePanel.setActionStatus("已清除当前浏览器的全部阅读记录。", "");
            continuePanel.refresh({ preserveActionStatus: true });
            focusStatusRegion(continueStatusEl);
        }

        function onClearReviewsConfirm() {
            if (!store || !siteId) return;
            if (reviewPanel.isClearBlocked()) {
                closeConfirmDisclosures("reviews");
                reviewPanel.setActionStatus("存在核验中或核验失败的记录，为防止误删已禁用清空。", "warning");
                return;
            }
            var res = runLocalMutation(function () { return store.clearReviews(siteId); });
            closeConfirmDisclosures("reviews");
            if (!res.ok) {
                reviewPanel.setActionStatus(getStorageErrorNotice(res.reason), "warning");
                return;
            }
            reviewPanel.setActionStatus("已清除当前浏览器的全部待复习标记。", "");
            reviewPanel.refresh({ preserveActionStatus: true });
            focusStatusRegion(reviewStatusEl);
        }

        function onRootClick(evt) {
            var target = evt && evt.target;
            if (!target || typeof target.closest !== "function") return;
            var cancelBtn = target.closest("[data-reading-confirm-cancel]");
            if (cancelBtn) {
                var details = cancelBtn.closest("details");
                if (details) details.open = false;
            }
        }

        function onBookmarkRemoveSubmit(evt) {
            var form = evt && evt.target;
            if (!form || typeof form.matches !== "function" || !form.matches("[data-reading-bookmark-remove-form]")) {
                return;
            }
            if (!fetchFn) return;
            var apiUrl = form.getAttribute("data-bookmark-api-url") || "";
            if (!apiUrl) return;

            evt.preventDefault();
            var submitBtn = form.querySelector('button[type="submit"]');
            if (submitBtn) submitBtn.disabled = true;

            fetchFn(apiUrl, {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "X-CSRFToken": getCsrfToken(doc, form),
                    "X-Requested-With": "XMLHttpRequest"
                },
                body: JSON.stringify({ bookmarked: false })
            })
                .then(function (resp) {
                    if (!resp || !resp.ok) throw new Error("http_error");
                    return resp.json();
                })
                .then(function (data) {
                    if (!data || data.status !== "ok") throw new Error("invalid_payload");
                    var li = form.closest("[data-bookmark-item]");
                    var list = li ? li.parentNode : null;
                    if (li && list) {
                        list.removeChild(li);
                    }
                    setStatusEl(bookmarksStatusEl, "已取消收藏。", false);
                    if (list && list.querySelectorAll("[data-bookmark-item]").length === 0) {
                        var panel = rootEl.querySelector('[data-reading-panel="bookmarks"]');
                        if (panel && !panel.querySelector(".reading-pagination")) {
                            var emptyWrap = doc.createElement("div");
                            appendEmptyState(
                                doc,
                                emptyWrap,
                                "还没有收藏任何文章",
                                "在文章详情页点击「收藏」，即可将文章同步保存在这里，随时跨设备回看。"
                            );
                            if (list.parentNode) {
                                list.parentNode.replaceChild(emptyWrap.firstChild, list);
                            }
                        }
                    }
                })
                .catch(function () {
                    if (submitBtn) submitBtn.disabled = false;
                    setStatusEl(bookmarksStatusEl, "取消收藏失败，请刷新页面后重试。", true);
                });
        }

        rootEl.addEventListener("click", onRootClick);
        rootEl.addEventListener("submit", onBookmarkRemoveSubmit);
        if (autoRecordToggle) {
            autoRecordToggle.addEventListener("change", onAutoRecordChange);
        }
        if (clearProgressConfirmBtn) {
            clearProgressConfirmBtn.addEventListener("click", onClearProgressConfirm);
        }
        if (clearReviewsConfirmBtn) {
            clearReviewsConfirmBtn.addEventListener("click", onClearReviewsConfirm);
        }

        if (store && siteId && typeof store.subscribe === "function") {
            unsubscribeStore = store.subscribe(siteId, function (evt) {
                if (!evt) return;
                if (evt.source === "local") {
                    updateTabBadges();
                    if (mutatingLocally) return;
                    // 同页外部本地写入（如新增记录）时增量核验新增 ID，不误判为不可用
                    if (activeTab === "continue" && (evt.kind === "progress" || evt.kind === "prefs" || evt.kind === "all")) {
                        continuePanel.syncLocal();
                    } else if (activeTab === "review" && (evt.kind === "reviews" || evt.kind === "all")) {
                        reviewPanel.syncLocal();
                    }
                    return;
                }
                updateTabBadges();
                if (activeTab === "continue" && (evt.kind === "progress" || evt.kind === "prefs" || evt.kind === "all")) {
                    continuePanel.refresh();
                } else if (activeTab === "review" && (evt.kind === "reviews" || evt.kind === "all")) {
                    reviewPanel.refresh();
                }
            });
        }

        updateTabBadges();
        var initialLoad = Promise.resolve();
        if (activeTab === "continue") {
            initialLoad = continuePanel.refresh();
        } else if (activeTab === "review") {
            initialLoad = reviewPanel.refresh();
        }

        function destroy() {
            destroyed = true;
            continuePanel.invalidate();
            reviewPanel.invalidate();
            if (destroyController) {
                try {
                    destroyController.abort();
                } catch (_abortErr) {
                    // 忽略受限环境 abort 异常
                }
                destroyController = null;
            }
            rootEl.removeEventListener("click", onRootClick);
            rootEl.removeEventListener("submit", onBookmarkRemoveSubmit);
            if (autoRecordToggle) autoRecordToggle.removeEventListener("change", onAutoRecordChange);
            if (clearProgressConfirmBtn) clearProgressConfirmBtn.removeEventListener("click", onClearProgressConfirm);
            if (clearReviewsConfirmBtn) clearReviewsConfirmBtn.removeEventListener("click", onClearReviewsConfirm);
            if (unsubscribeStore) {
                unsubscribeStore();
                unsubscribeStore = null;
            }
        }

        return {
            ready: initialLoad,
            refreshContinuePanel: continuePanel.refresh,
            refreshReviewPanel: reviewPanel.refresh,
            retryFailedContinue: continuePanel.retryFailed,
            retryFailedReview: reviewPanel.retryFailed,
            updateTabBadges: updateTabBadges,
            destroy: destroy
        };
    }

    var api = {
        MAX_RESOLVE_BATCH_SIZE: MAX_RESOLVE_BATCH_SIZE,
        DEFAULT_RESOLVE_TIMEOUT_MS: DEFAULT_RESOLVE_TIMEOUT_MS,
        chunkPageIds: chunkPageIds,
        resolvePagesInBatches: resolvePagesInBatches,
        isSafePageUrl: isSafePageUrl,
        buildArticleUrl: buildArticleUrl,
        buildResumeUrl: buildResumeUrl,
        buildReviewUrl: buildReviewUrl,
        sanitizeReviewLabel: sanitizeReviewLabel,
        formatQuestionKeyLabel: formatQuestionKeyLabel,
        buildDisplayLabelsForGroup: buildDisplayLabelsForGroup,
        renderContinueList: renderContinueList,
        renderReviewList: renderReviewList,
        initReadingCenter: initReadingCenter
    };

    if (typeof window !== "undefined") {
        window.MyBlogReadingCenter = api;
        if (typeof document !== "undefined") {
            var autoBoot = function () {
                window.__myblogReadingCenterInstance = initReadingCenter();
            };
            if (document.readyState === "loading") {
                document.addEventListener("DOMContentLoaded", autoBoot);
            } else {
                autoBoot();
            }
        }
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = api;
    }
})(typeof window !== "undefined" ? window : globalThis);
