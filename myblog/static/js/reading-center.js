/**
 * 「我的阅读」中心页交互控制器 (reading-center.js)
 * 1. 读取 window.MyBlogReadingStore 中的继续阅读与待复习记录，按每批 <= 50 个 page_id
 *    调用 POST /api/v1/reading/resolve/ 核验当前可见页面元信息；
 * 2. 严格使用 DOM API（createElement / textContent），全文件零 innerHTML，杜绝 XSS；
 * 3. 未返回的 page_id（下架/草稿/受限/跨站）绝不显示旧标题或可点击链接，仅提供安全清理操作；
 * 4. revision_id 变更的待复习题目明确提示「原文已更新，建议重新确认」；
 * 5. 支持自动记录开关、单条移除、独立二次确认清空（严禁 localStorage.clear()）与跨标签页实时同步。
 */
(function (root) {
    "use strict";

    var MAX_RESOLVE_BATCH_SIZE = 50;
    var QUESTION_KEY_V1_RE = /^q1:[^:]+:(\d+):(\d+)$/;

    function parsePositiveInt(raw) {
        if (raw === null || raw === undefined || raw === "") return null;
        if (typeof raw === "boolean") return null;
        var n = Number(raw);
        if (!Number.isSafeInteger(n) || n <= 0) return null;
        return n;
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
     * 仅接受站内相对路径（以单斜杠开头）或同源 http/https URL，拒绝 javascript:/data: 等危险协议。
     */
    function isSafePageUrl(rawUrl, win) {
        if (typeof rawUrl !== "string") return false;
        var trimmed = rawUrl.trim();
        if (!trimmed) return false;
        if (trimmed.charAt(0) === "/" && trimmed.charAt(1) !== "/") {
            return true;
        }
        try {
            var baseOrigin = (win && win.location && win.location.origin) ? win.location.origin : "http://localhost";
            var parsed = new URL(trimmed, baseOrigin);
            if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
                return false;
            }
            if (win && win.location && win.location.origin && parsed.origin !== win.location.origin) {
                return false;
            }
            return true;
        } catch (_err) {
            return false;
        }
    }

    function buildResumeUrl(rawUrl, win) {
        if (!isSafePageUrl(rawUrl, win)) return "";
        var trimmed = rawUrl.trim();
        var hashIdx = trimmed.indexOf("#");
        var withoutHash = hashIdx === -1 ? trimmed : trimmed.slice(0, hashIdx);
        var sep = withoutHash.indexOf("?") === -1 ? "?" : "&";
        return withoutHash + sep + "resume=1";
    }

    function buildReviewUrl(rawUrl, questionKey, win) {
        if (!isSafePageUrl(rawUrl, win)) return "";
        var trimmed = rawUrl.trim();
        var hashIdx = trimmed.indexOf("#");
        var withoutHash = hashIdx === -1 ? trimmed : trimmed.slice(0, hashIdx);
        return withoutHash + "#review=" + encodeURIComponent(String(questionKey || ""));
    }

    function formatQuestionKeyLabel(questionKey) {
        var raw = String(questionKey || "").trim();
        var match = QUESTION_KEY_V1_RE.exec(raw);
        if (match) {
            var qNum = Number(match[1]);
            var subNum = Number(match[2]);
            if (subNum > 0) {
                return "第 " + qNum + " 题 · 小题（" + subNum + "）";
            }
            return "第 " + qNum + " 题";
        }
        return raw ? "题目 " + raw : "待复习题目";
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

    /**
     * 分批调用 POST /api/v1/reading/resolve/，合并返回 Map<page_id, item>。
     */
    function resolvePagesInBatches(pageIds, options) {
        var opts = options || {};
        var apiUrl = opts.resolveApiUrl || "/api/v1/reading/resolve/";
        var fetchFn = opts.fetch;
        var csrfToken = opts.csrfToken || "";
        var batches = chunkPageIds(pageIds, opts.batchSize || MAX_RESOLVE_BATCH_SIZE);
        var resolvedMap = new Map();

        if (batches.length === 0) {
            return Promise.resolve({ ok: true, resolvedMap: resolvedMap, batchesSent: 0 });
        }
        if (typeof fetchFn !== "function") {
            return Promise.resolve({ ok: false, error: "fetch_unavailable", resolvedMap: resolvedMap, batchesSent: 0 });
        }

        var batchesSent = 0;
        var chain = Promise.resolve();
        var hadError = false;
        var lastError = "";

        batches.forEach(function (batch) {
            chain = chain.then(function () {
                batchesSent += 1;
                return Promise.resolve()
                    .then(function () {
                        return fetchFn(apiUrl, {
                            method: "POST",
                            credentials: "same-origin",
                            headers: {
                                "Content-Type": "application/json",
                                "Accept": "application/json",
                                "X-CSRFToken": csrfToken,
                                "X-Requested-With": "XMLHttpRequest"
                            },
                            body: JSON.stringify({ page_ids: batch })
                        });
                    })
                    .then(function (resp) {
                        if (!resp || !resp.ok) {
                            throw new Error("http_" + (resp ? resp.status : "error"));
                        }
                        return resp.json();
                    })
                    .then(function (payload) {
                        if (!payload || payload.status !== "ok" || !Array.isArray(payload.items)) {
                            throw new Error("invalid_payload");
                        }
                        for (var i = 0; i < payload.items.length; i++) {
                            var item = payload.items[i];
                            var pid = item ? parsePositiveInt(item.page_id) : null;
                            if (!pid) continue;
                            resolvedMap.set(pid, {
                                page_id: pid,
                                revision_id: Number.isSafeInteger(Number(item.revision_id)) ? Number(item.revision_id) : 0,
                                title: String(item.title || ""),
                                url: String(item.url || ""),
                                authored_on: item.authored_on ? String(item.authored_on) : ""
                            });
                        }
                    })
                    .catch(function (err) {
                        hadError = true;
                        lastError = err && err.message ? err.message : "network_error";
                    });
            });
        });

        return chain.then(function () {
            return {
                ok: !hadError,
                error: hadError ? lastError : "",
                resolvedMap: resolvedMap,
                batchesSent: batchesSent
            };
        });
    }

    function clearContainer(el) {
        while (el && el.firstChild) {
            el.removeChild(el.firstChild);
        }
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

        var ul = doc.createElement("ul");
        ul.className = "reading-list";
        ul.setAttribute("data-reading-continue-items", "1");

        for (var i = 0; i < entries.length; i++) {
            (function (entry) {
                var resolved = resolvedMap ? resolvedMap.get(entry.page_id) : null;
                var li = doc.createElement("li");
                li.className = "reading-list-item";
                li.setAttribute("data-page-id", String(entry.page_id));

                var main = doc.createElement("div");
                main.className = "reading-item-main";

                var actions = doc.createElement("div");
                actions.className = "reading-item-actions";

                if (resolved && isSafePageUrl(resolved.url, win)) {
                    var resumeUrl = buildResumeUrl(resolved.url, win);
                    var titleLink = doc.createElement("a");
                    titleLink.className = "reading-item-title";
                    titleLink.setAttribute("href", resumeUrl);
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
                        timeSpan.textContent = "上次阅读 " + timeText;
                        meta.appendChild(timeSpan);
                    }

                    if (resolved.authored_on) {
                        var dateSpan = doc.createElement("span");
                        dateSpan.className = "reading-meta-piece";
                        dateSpan.textContent = "发布于 " + resolved.authored_on;
                        meta.appendChild(dateSpan);
                    }

                    if (resolved.revision_id && entry.revision_id !== resolved.revision_id) {
                        var revNote = doc.createElement("span");
                        revNote.className = "reading-badge-warning";
                        revNote.textContent = "原文已更新";
                        meta.appendChild(revNote);
                    }

                    main.appendChild(meta);

                    var continueLink = doc.createElement("a");
                    continueLink.className = "reading-btn reading-btn--outline reading-btn--sm";
                    continueLink.setAttribute("href", resumeUrl);
                    continueLink.textContent = "继续阅读";
                    actions.appendChild(continueLink);
                } else {
                    // 未返回页面：下架/草稿/受限/跨站，绝不展示旧标题或有效链接，仅提供安全清理
                    li.classList.add("is-unavailable");
                    var unavailTitle = doc.createElement("span");
                    unavailTitle.className = "reading-item-title is-muted";
                    unavailTitle.textContent = "该内容已不可用或无权访问（编号 #" + entry.page_id + "）";
                    main.appendChild(unavailTitle);

                    var unavailMeta = doc.createElement("div");
                    unavailMeta.className = "reading-item-meta";
                    var unavailNote = doc.createElement("span");
                    unavailNote.className = "reading-meta-piece";
                    unavailNote.textContent = "原页面可能已下架、转为草稿或权限变更，可安全清理本条记录。";
                    unavailMeta.appendChild(unavailNote);
                    main.appendChild(unavailMeta);
                }

                var removeBtn = doc.createElement("button");
                removeBtn.type = "button";
                removeBtn.className = "reading-btn reading-btn--ghost reading-btn--sm";
                removeBtn.setAttribute("data-reading-remove-progress", String(entry.page_id));
                removeBtn.textContent = resolved ? "移除" : "清理";
                removeBtn.addEventListener("click", function () {
                    if (handlers && typeof handlers.onRemoveProgress === "function") {
                        handlers.onRemoveProgress(entry.page_id);
                    }
                });
                actions.appendChild(removeBtn);

                li.appendChild(main);
                li.appendChild(actions);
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
                var resolved = resolvedMap ? resolvedMap.get(group.page_id) : null;
                var section = doc.createElement("section");
                section.className = "reading-review-group";
                section.setAttribute("data-review-group-page-id", String(group.page_id));

                var header = doc.createElement("div");
                header.className = "reading-review-group-header";

                var headerMain = doc.createElement("div");
                headerMain.className = "reading-review-group-title-wrap";

                if (resolved && isSafePageUrl(resolved.url, win)) {
                    var articleLink = doc.createElement("a");
                    articleLink.className = "reading-item-title";
                    articleLink.setAttribute("href", resolved.url);
                    articleLink.textContent = resolved.title || ("文章 #" + group.page_id);
                    headerMain.appendChild(articleLink);

                    var countSpan = doc.createElement("span");
                    countSpan.className = "reading-group-count";
                    countSpan.textContent = group.items.length + " 道待复习";
                    headerMain.appendChild(countSpan);
                } else {
                    section.classList.add("is-unavailable");
                    var mutedTitle = doc.createElement("span");
                    mutedTitle.className = "reading-item-title is-muted";
                    mutedTitle.textContent = "该内容已不可用或无权访问（编号 #" + group.page_id + "）";
                    headerMain.appendChild(mutedTitle);

                    var unavailCount = doc.createElement("span");
                    unavailCount.className = "reading-group-count";
                    unavailCount.textContent = group.items.length + " 条待清理";
                    headerMain.appendChild(unavailCount);
                }

                header.appendChild(headerMain);

                if (!resolved) {
                    var clearGroupBtn = doc.createElement("button");
                    clearGroupBtn.type = "button";
                    clearGroupBtn.className = "reading-btn reading-btn--ghost reading-btn--sm";
                    clearGroupBtn.setAttribute("data-reading-clear-review-page", String(group.page_id));
                    clearGroupBtn.textContent = "清理该篇标记";
                    clearGroupBtn.addEventListener("click", function () {
                        if (handlers && typeof handlers.onClearReviewPage === "function") {
                            handlers.onClearReviewPage(group.page_id);
                        }
                    });
                    header.appendChild(clearGroupBtn);
                }

                section.appendChild(header);

                var qList = doc.createElement("ul");
                qList.className = "reading-review-item-list";

                for (var k = 0; k < group.items.length; k++) {
                    (function (revItem) {
                        var qLi = doc.createElement("li");
                        qLi.className = "reading-review-item";
                        qLi.setAttribute("data-question-key", revItem.question_key);

                        var isStaleRevision = Boolean(
                            resolved &&
                            resolved.revision_id &&
                            revItem.revision_id !== resolved.revision_id
                        );
                        if (isStaleRevision) {
                            qLi.classList.add("is-stale-revision");
                        }

                        var qInfo = doc.createElement("div");
                        qInfo.className = "reading-review-item-info";

                        var qLabel = doc.createElement("span");
                        qLabel.className = "reading-review-question-label";
                        qLabel.textContent = formatQuestionKeyLabel(revItem.question_key);
                        qInfo.appendChild(qLabel);

                        var markedTime = formatShortTime(revItem.marked_at);
                        if (markedTime) {
                            var markedSpan = doc.createElement("span");
                            markedSpan.className = "reading-meta-piece";
                            markedSpan.textContent = "标记于 " + markedTime;
                            qInfo.appendChild(markedSpan);
                        }

                        if (isStaleRevision) {
                            var staleWarn = doc.createElement("span");
                            staleWarn.className = "reading-badge-warning";
                            staleWarn.setAttribute("data-review-stale-warning", "1");
                            staleWarn.textContent = "原文已更新，建议重新确认";
                            qInfo.appendChild(staleWarn);
                        }

                        var qActions = doc.createElement("div");
                        qActions.className = "reading-item-actions";

                        if (resolved && isSafePageUrl(resolved.url, win)) {
                            var goLink = doc.createElement("a");
                            goLink.className = "reading-btn reading-btn--outline reading-btn--sm";
                            goLink.setAttribute("href", buildReviewUrl(resolved.url, revItem.question_key, win));
                            goLink.textContent = "去复习";
                            qActions.appendChild(goLink);
                        }

                        var doneBtn = doc.createElement("button");
                        doneBtn.type = "button";
                        doneBtn.className = "reading-btn reading-btn--ghost reading-btn--sm";
                        doneBtn.setAttribute("data-reading-remove-review", revItem.question_key);
                        doneBtn.textContent = resolved ? "完成复习" : "清理";
                        doneBtn.addEventListener("click", function () {
                            if (handlers && typeof handlers.onRemoveReview === "function") {
                                handlers.onRemoveReview(revItem);
                            }
                        });
                        qActions.appendChild(doneBtn);

                        qLi.appendChild(qInfo);
                        qLi.appendChild(qActions);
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

        var continueCountEl = rootEl.querySelector('[data-reading-tab-count="continue"]');
        var reviewCountEl = rootEl.querySelector('[data-reading-tab-count="review"]');

        var autoRecordToggle = rootEl.querySelector("[data-reading-auto-record-toggle]");
        var clearProgressConfirmBtn = rootEl.querySelector("[data-reading-clear-progress-confirm]");
        var continueStatusEl = rootEl.querySelector("[data-reading-continue-status]");
        var continueListEl = rootEl.querySelector("[data-reading-continue-list]");

        var clearReviewsConfirmBtn = rootEl.querySelector("[data-reading-clear-reviews-confirm]");
        var reviewSummaryEl = rootEl.querySelector("[data-reading-review-summary]");
        var reviewStatusEl = rootEl.querySelector("[data-reading-review-status]");
        var reviewListEl = rootEl.querySelector("[data-reading-review-list]");

        var bookmarksStatusEl = rootEl.querySelector("[data-reading-bookmarks-status]");

        var unsubscribeStore = null;
        var renderSeq = 0;

        function setStatusEl(el, message, isWarning) {
            if (!el) return;
            el.textContent = message || "";
            if (el.classList) {
                el.classList.toggle("is-warning", Boolean(isWarning && message));
            }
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
                setStatusEl(continueStatusEl, getStorageErrorNotice(prefRes.reason), true);
                return;
            }
            autoRecordToggle.checked = Boolean(prefRes.preferences.auto_record);
        }

        function refreshContinuePanel() {
            if (!continueListEl || !store || !siteId) return Promise.resolve();
            syncAutoRecordToggle();
            updateTabBadges();

            var progRes = store.getProgress(siteId);
            if (!progRes.ok) {
                setStatusEl(continueStatusEl, getStorageErrorNotice(progRes.reason), true);
                appendEmptyState(doc, continueListEl, "无法读取本机阅读记录", getStorageErrorNotice(progRes.reason));
                return Promise.resolve();
            }

            var entries = Object.keys(progRes.items).map(function (k) { return progRes.items[k]; });
            entries.sort(function (a, b) {
                var ta = Date.parse(a.updated_at) || 0;
                var tb = Date.parse(b.updated_at) || 0;
                if (tb !== ta) return tb - ta;
                return b.page_id - a.page_id;
            });

            if (entries.length === 0) {
                renderContinueList(doc, continueListEl, [], new Map(), null, win);
                return Promise.resolve();
            }

            var seq = ++renderSeq;
            var pageIds = entries.map(function (e) { return e.page_id; });
            return resolvePagesInBatches(pageIds, {
                resolveApiUrl: resolveApiUrl,
                fetch: fetchFn,
                csrfToken: getCsrfToken(doc, rootEl)
            }).then(function (resolvedRes) {
                if (seq !== renderSeq) return;
                if (!resolvedRes.ok) {
                    setStatusEl(continueStatusEl, "部分文章信息核验失败，请稍后刷新重试。", true);
                }
                renderContinueList(doc, continueListEl, entries, resolvedRes.resolvedMap, {
                    onRemoveProgress: function (pid) {
                        var rm = store.removeProgress(siteId, pid);
                        if (!rm.ok) {
                            setStatusEl(continueStatusEl, getStorageErrorNotice(rm.reason), true);
                            return;
                        }
                        setStatusEl(continueStatusEl, "已移除该条阅读记录。", false);
                        refreshContinuePanel();
                    }
                }, win);
            });
        }

        function refreshReviewPanel() {
            if (!reviewListEl || !store || !siteId) return Promise.resolve();
            updateTabBadges();

            var revRes = store.listReviews(siteId);
            if (!revRes.ok) {
                setStatusEl(reviewStatusEl, getStorageErrorNotice(revRes.reason), true);
                appendEmptyState(doc, reviewListEl, "无法读取本机待复习标记", getStorageErrorNotice(revRes.reason));
                return Promise.resolve();
            }

            var items = revRes.items;
            if (reviewSummaryEl) {
                if (items.length === 0) {
                    reviewSummaryEl.textContent = "当前浏览器暂无待复习题目。";
                } else {
                    var distinctPages = new Set(items.map(function (it) { return it.page_id; })).size;
                    reviewSummaryEl.textContent = "共 " + distinctPages + " 篇文章 · " + items.length + " 道待复习题（保存在当前浏览器）。";
                }
            }

            if (items.length === 0) {
                renderReviewList(doc, reviewListEl, [], new Map(), null, win);
                return Promise.resolve();
            }

            var seq = ++renderSeq;
            var pageIds = items.map(function (it) { return it.page_id; });
            return resolvePagesInBatches(pageIds, {
                resolveApiUrl: resolveApiUrl,
                fetch: fetchFn,
                csrfToken: getCsrfToken(doc, rootEl)
            }).then(function (resolvedRes) {
                if (seq !== renderSeq) return;
                if (!resolvedRes.ok) {
                    setStatusEl(reviewStatusEl, "部分文章信息核验失败，请稍后刷新重试。", true);
                }
                renderReviewList(doc, reviewListEl, items, resolvedRes.resolvedMap, {
                    onRemoveReview: function (revItem) {
                        var rm = store.removeReview(siteId, {
                            page_id: revItem.page_id,
                            revision_id: revItem.revision_id,
                            question_key: revItem.question_key
                        });
                        if (!rm.ok) {
                            setStatusEl(reviewStatusEl, getStorageErrorNotice(rm.reason), true);
                            return;
                        }
                        setStatusEl(reviewStatusEl, "已移除该题的待复习标记。", false);
                        refreshReviewPanel();
                    },
                    onClearReviewPage: function (pid) {
                        var clr = store.clearReviews(siteId, { page_id: pid });
                        if (!clr.ok) {
                            setStatusEl(reviewStatusEl, getStorageErrorNotice(clr.reason), true);
                            return;
                        }
                        setStatusEl(reviewStatusEl, "已清理该不可用页面的待复习标记。", false);
                        refreshReviewPanel();
                    }
                }, win);
            });
        }

        function onAutoRecordChange() {
            if (!autoRecordToggle || !store || !siteId) return;
            var desired = Boolean(autoRecordToggle.checked);
            var res = store.setAutoRecord(siteId, desired);
            if (!res.ok) {
                autoRecordToggle.checked = !desired;
                setStatusEl(continueStatusEl, getStorageErrorNotice(res.reason), true);
                return;
            }
            setStatusEl(
                continueStatusEl,
                desired
                    ? "已开启自动记录阅读位置。"
                    : "已关闭自动记录阅读位置，后续阅读不再写入新进度。",
                false
            );
        }

        function onClearProgressConfirm() {
            if (!store || !siteId) return;
            var res = store.clearProgress(siteId);
            closeConfirmDisclosures("progress");
            if (!res.ok) {
                setStatusEl(continueStatusEl, getStorageErrorNotice(res.reason), true);
                return;
            }
            setStatusEl(continueStatusEl, "已清除当前浏览器的全部阅读记录。", false);
            refreshContinuePanel();
        }

        function onClearReviewsConfirm() {
            if (!store || !siteId) return;
            var res = store.clearReviews(siteId);
            closeConfirmDisclosures("reviews");
            if (!res.ok) {
                setStatusEl(reviewStatusEl, getStorageErrorNotice(res.reason), true);
                return;
            }
            setStatusEl(reviewStatusEl, "已清除当前浏览器的全部待复习标记。", false);
            refreshReviewPanel();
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
                updateTabBadges();
                if (activeTab === "continue" && (evt.kind === "progress" || evt.kind === "prefs" || evt.kind === "all")) {
                    refreshContinuePanel();
                } else if (activeTab === "review" && (evt.kind === "reviews" || evt.kind === "all")) {
                    refreshReviewPanel();
                }
            });
        }

        updateTabBadges();
        var initialLoad = Promise.resolve();
        if (activeTab === "continue") {
            initialLoad = refreshContinuePanel();
        } else if (activeTab === "review") {
            initialLoad = refreshReviewPanel();
        }

        function destroy() {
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
            refreshContinuePanel: refreshContinuePanel,
            refreshReviewPanel: refreshReviewPanel,
            updateTabBadges: updateTabBadges,
            destroy: destroy
        };
    }

    var api = {
        MAX_RESOLVE_BATCH_SIZE: MAX_RESOLVE_BATCH_SIZE,
        chunkPageIds: chunkPageIds,
        resolvePagesInBatches: resolvePagesInBatches,
        isSafePageUrl: isSafePageUrl,
        buildResumeUrl: buildResumeUrl,
        buildReviewUrl: buildReviewUrl,
        formatQuestionKeyLabel: formatQuestionKeyLabel,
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
