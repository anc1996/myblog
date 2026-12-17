/**
 * 学习目录（study_toc）个人阅读进度渐进增强模块 (study_toc_progress.js)
 * 1. 只读汇总三类本机记录，严禁写入 localStorage，严禁 innerHTML 与内联样式；
 * 2. 单次渲染对每个站点仅读取一次存储并在内存建立索引，不逐行解析 localStorage；
 * 3. 状态优先级与版本隔离：
 *    - 手动已读（myblog:detail-read:v1:<site_id>）优先隐藏自动百分比，但可与「待复习 N 题」并列；
 *    - 自动进度仅在未手动已读、正式版本一致且存在有效锚点或 article_ratio >= 0.05 时展示；
 *      100% 展示「已读至 100%」，绝不自动转为「已读」；有锚点取整为 0 时展示「继续阅读」；
 *    - 待复习严格按当前站点 + page_id + 当前正式 revision_id 过滤并按 question_key 去重，
 *      绝不使用 listReviews().total；
 *    - 无状态时容器保持 hidden，绝不显示「未读」，不干扰 .study-toc-title-link::after 整行点击；
 * 4. 监听 MyBlogReadingStore.subscribe、storage（手动已读键）与 pageshow（BFCache），幂等挂载不重复订阅。
 */
(function (root) {
    "use strict";

    var MIN_PROGRESS_RATIO = 0.05;
    var SVG_NS = "http://www.w3.org/2000/svg";

    var fallbackDetailReadStore = null;
    var fallbackReadingStore = null;
    if (typeof module !== "undefined" && module.exports && typeof require === "function") {
        try {
            fallbackDetailReadStore = require("../../js/detail-read-store.js");
        } catch (_err1) {
            fallbackDetailReadStore = null;
        }
        try {
            fallbackReadingStore = require("../../js/reading-store.js");
        } catch (_err2) {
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

    function clamp01(raw) {
        var n = Number(raw);
        if (!Number.isFinite(n) || n < 0) return 0;
        if (n > 1) return 1;
        return n;
    }

    function buildSiteIndex(siteId, detailReadStore, readingStore, storageOptions) {
        var manualReadIds = new Set();
        if (detailReadStore && typeof detailReadStore.readIds === "function") {
            var readRes = detailReadStore.readIds(siteId, storageOptions);
            if (readRes && readRes.ok && readRes.ids) {
                manualReadIds = readRes.ids;
            }
        }

        var progressByPageId = Object.create(null);
        if (readingStore && typeof readingStore.getProgress === "function") {
            var progRes = readingStore.getProgress(siteId);
            if (progRes && progRes.ok && progRes.items && typeof progRes.items === "object") {
                progressByPageId = progRes.items;
            }
        }

        // 严格按 (page_id, revision_id) 分桶并按 question_key 去重，绝不使用 listReviews().total
        var reviewKeysByPageRev = new Map();
        if (readingStore && typeof readingStore.listReviews === "function") {
            var reviewRes = readingStore.listReviews(siteId);
            if (reviewRes && reviewRes.ok && Array.isArray(reviewRes.items)) {
                for (var i = 0; i < reviewRes.items.length; i++) {
                    var item = reviewRes.items[i];
                    if (!item) continue;
                    var pid = parsePositiveInt(item.page_id);
                    var revId = parsePositiveInt(item.revision_id);
                    var qKey = typeof item.question_key === "string" ? item.question_key.trim() : "";
                    if (!pid || !revId || !qKey) continue;
                    var bucketKey = pid + ":" + revId;
                    var keySet = reviewKeysByPageRev.get(bucketKey);
                    if (!keySet) {
                        keySet = new Set();
                        reviewKeysByPageRev.set(bucketKey, keySet);
                    }
                    keySet.add(qKey);
                }
            }
        }

        return {
            manualReadIds: manualReadIds,
            progressByPageId: progressByPageId,
            reviewKeysByPageRev: reviewKeysByPageRev
        };
    }

    function computeItemReadingState(pageId, revisionId, index) {
        var pid = parsePositiveInt(pageId);
        var revId = parsePositiveInt(revisionId);
        if (!pid || !index) {
            return { segments: [] };
        }

        var segments = [];
        var isManualRead = Boolean(index.manualReadIds && index.manualReadIds.has(pid));

        if (isManualRead) {
            segments.push({ kind: "read", text: "已读" });
        } else if (revId && index.progressByPageId) {
            var prog = index.progressByPageId[String(pid)];
            if (prog && parsePositiveInt(prog.revision_id) === revId) {
                var hasAnchor = typeof prog.anchor === "string" && prog.anchor.trim().length > 0;
                var ratio = clamp01(prog.article_ratio);
                if (hasAnchor || ratio >= MIN_PROGRESS_RATIO) {
                    var pct = Math.round(ratio * 100);
                    if (pct >= 100) {
                        segments.push({ kind: "finished-auto", text: "已读至 100%" });
                    } else if (pct > 0) {
                        segments.push({ kind: "progress", text: "继续阅读 " + pct + "%" });
                    } else {
                        segments.push({ kind: "progress", text: "继续阅读" });
                    }
                }
            }
        }

        if (revId && index.reviewKeysByPageRev) {
            var bucket = index.reviewKeysByPageRev.get(pid + ":" + revId);
            var reviewCount = bucket ? bucket.size : 0;
            if (reviewCount > 0) {
                segments.push({
                    kind: "review",
                    text: "待复习 " + reviewCount + " 题",
                    count: reviewCount
                });
            }
        }

        return { segments: segments };
    }

    function createIconNode(doc, templateRoot, kind) {
        if (templateRoot && typeof templateRoot.querySelector === "function") {
            var tpl = templateRoot.querySelector('template[data-study-toc-icon="' + kind + '"]');
            if (tpl && tpl.content && typeof tpl.content.cloneNode === "function") {
                return tpl.content.cloneNode(true);
            }
        }
        if (!doc || typeof doc.createElementNS !== "function") {
            return null;
        }
        var svg = doc.createElementNS(SVG_NS, "svg");
        svg.setAttribute("width", "14");
        svg.setAttribute("height", "14");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "1.75");
        svg.setAttribute("stroke-linecap", "round");
        svg.setAttribute("stroke-linejoin", "round");
        svg.setAttribute("aria-hidden", "true");
        svg.setAttribute("class", "ui-icon study-toc-reading-icon");

        if (kind === "read") {
            var pCheck = doc.createElementNS(SVG_NS, "path");
            pCheck.setAttribute("d", "M20 6 9 17l-5-5");
            svg.appendChild(pCheck);
        } else if (kind === "progress") {
            var cClock = doc.createElementNS(SVG_NS, "circle");
            cClock.setAttribute("cx", "12");
            cClock.setAttribute("cy", "12");
            cClock.setAttribute("r", "10");
            var pClock = doc.createElementNS(SVG_NS, "polyline");
            pClock.setAttribute("points", "12 6 12 12 16 14");
            svg.appendChild(cClock);
            svg.appendChild(pClock);
        } else if (kind === "finished-auto") {
            var pSpine = doc.createElementNS(SVG_NS, "path");
            pSpine.setAttribute("d", "M12 7v14");
            var pBook = doc.createElementNS(SVG_NS, "path");
            pBook.setAttribute("d", "M3 18a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h5a4 4 0 0 1 4 4 4 4 0 0 1 4-4h5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6a3 3 0 0 0-3 3 3 3 0 0 0-3-3z");
            svg.appendChild(pSpine);
            svg.appendChild(pBook);
        } else if (kind === "review") {
            var poly = doc.createElementNS(SVG_NS, "polygon");
            poly.setAttribute("points", "12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2");
            svg.appendChild(poly);
        }
        return svg;
    }

    function clearElement(el) {
        while (el.firstChild) {
            el.removeChild(el.firstChild);
        }
    }

    function renderStateContainer(doc, templateRoot, containerEl, stateResult) {
        if (!containerEl) return;
        clearElement(containerEl);
        var segments = stateResult && Array.isArray(stateResult.segments) ? stateResult.segments : [];
        if (segments.length === 0) {
            containerEl.hidden = true;
            return;
        }

        for (var i = 0; i < segments.length; i++) {
            if (i > 0) {
                var sep = doc.createElement("span");
                sep.className = "study-toc-reading-sep";
                sep.setAttribute("aria-hidden", "true");
                sep.textContent = "·";
                containerEl.appendChild(sep);
            }
            var seg = segments[i];
            var segEl = doc.createElement("span");
            segEl.className = "study-toc-reading-seg study-toc-reading-seg--" + seg.kind;
            segEl.setAttribute("data-reading-state-kind", seg.kind);
            var icon = createIconNode(doc, templateRoot, seg.kind);
            if (icon) {
                segEl.appendChild(icon);
            }
            var textEl = doc.createElement("span");
            textEl.textContent = seg.text;
            segEl.appendChild(textEl);
            containerEl.appendChild(segEl);
        }
        containerEl.hidden = false;
    }

    function collectTocLists(container) {
        if (!container) return [];
        var lists = [];
        if (typeof container.matches === "function" && container.matches("[data-study-toc-list]")) {
            lists.push(container);
        }
        if (typeof container.querySelectorAll === "function") {
            var found = container.querySelectorAll("[data-study-toc-list]");
            for (var i = 0; i < found.length; i++) {
                if (lists.indexOf(found[i]) === -1) {
                    lists.push(found[i]);
                }
            }
        }
        return lists;
    }

    function createStudyTocProgressController(options) {
        var opts = options || {};
        var listenersBound = false;
        var unsubscribeReadingStore = null;
        var activeSiteIds = new Set();

        function getDoc() {
            return opts.document || (typeof document !== "undefined" ? document : null);
        }

        function getWin() {
            return opts.window || (typeof window !== "undefined" ? window : null);
        }

        function getDetailReadStore() {
            return opts.detailReadStore ||
                (getWin() && getWin().MyBlogDetailReadStore) ||
                fallbackDetailReadStore ||
                null;
        }

        function getReadingStore() {
            return opts.readingStore ||
                (getWin() && getWin().MyBlogReadingStore) ||
                fallbackReadingStore ||
                null;
        }

        function getStorageOptions() {
            if (Object.prototype.hasOwnProperty.call(opts, "storage")) {
                return { storage: opts.storage };
            }
            return undefined;
        }

        function renderScope(container) {
            var doc = getDoc();
            if (!doc) return 0;
            var scope = container || doc;
            var lists = collectTocLists(scope);

            // 更新当前文档中活跃的站点集合，用于 storage / subscribe 精准过滤
            var allDocLists = scope === doc ? lists : collectTocLists(doc);
            activeSiteIds = new Set();
            for (var a = 0; a < allDocLists.length; a++) {
                var docSid = parsePositiveInt(allDocLists[a].getAttribute("data-reading-site-id"));
                if (docSid) {
                    activeSiteIds.add(docSid);
                }
            }

            if (lists.length === 0) {
                return 0;
            }

            var detailReadStore = getDetailReadStore();
            var readingStore = getReadingStore();
            var storageOpts = getStorageOptions();
            var indexBySiteId = new Map();
            var renderedLists = 0;

            for (var i = 0; i < lists.length; i++) {
                var listEl = lists[i];
                var siteId = parsePositiveInt(listEl.getAttribute("data-reading-site-id"));
                var items = typeof listEl.querySelectorAll === "function"
                    ? listEl.querySelectorAll("[data-study-toc-item]")
                    : [];

                if (!siteId) {
                    // 非公开/预览态或未声明站点 ID：保持全部状态容器隐藏且不读取存储
                    for (var k = 0; k < items.length; k++) {
                        var emptyStateEl = items[k].querySelector("[data-study-toc-reading-state]");
                        renderStateContainer(doc, listEl.parentNode || doc, emptyStateEl, { segments: [] });
                    }
                    continue;
                }

                var siteIndex = indexBySiteId.get(siteId);
                if (!siteIndex) {
                    siteIndex = buildSiteIndex(siteId, detailReadStore, readingStore, storageOpts);
                    indexBySiteId.set(siteId, siteIndex);
                }

                var tplRoot = listEl.parentNode || doc;
                for (var j = 0; j < items.length; j++) {
                    var itemEl = items[j];
                    var stateEl = itemEl.querySelector("[data-study-toc-reading-state]");
                    if (!stateEl) continue;
                    var pageId = parsePositiveInt(itemEl.getAttribute("data-page-id"));
                    var revisionId = parsePositiveInt(itemEl.getAttribute("data-revision-id"));
                    var computed = computeItemReadingState(pageId, revisionId, siteIndex);
                    renderStateContainer(doc, tplRoot, stateEl, computed);
                }
                renderedLists += 1;
            }

            return renderedLists;
        }

        function onReadingStoreChange(evt) {
            if (!evt) return;
            if (evt.kind !== "progress" && evt.kind !== "reviews" && evt.kind !== "all") {
                return;
            }
            if (evt.siteId !== null && evt.siteId !== undefined && activeSiteIds.size > 0 && !activeSiteIds.has(evt.siteId)) {
                return;
            }
            renderScope(getDoc());
        }

        function onStorageEvent(evt) {
            var win = getWin();
            if (evt && evt.storageArea) {
                var expectedStorage = null;
                if (Object.prototype.hasOwnProperty.call(opts, "storage")) {
                    expectedStorage = opts.storage;
                } else if (win) {
                    try {
                        expectedStorage = win.localStorage || null;
                    } catch (_err) {
                        expectedStorage = null;
                    }
                }
                if (expectedStorage && evt.storageArea !== expectedStorage) {
                    return;
                }
            }
            if (!evt || evt.key === null || evt.key === undefined) {
                renderScope(getDoc());
                return;
            }
            var detailReadStore = getDetailReadStore();
            if (detailReadStore && typeof detailReadStore.parseStorageKey === "function") {
                var parsed = detailReadStore.parseStorageKey(evt.key);
                if (parsed && (activeSiteIds.size === 0 || activeSiteIds.has(parsed.siteId))) {
                    renderScope(getDoc());
                }
            }
        }

        function onPageShow() {
            // 处理浏览器前进/后退 BFCache 恢复：重新读取最新本机状态并刷新目录
            renderScope(getDoc());
        }

        function bindListenersOnce() {
            if (listenersBound) return;
            listenersBound = true;

            var readingStore = getReadingStore();
            if (readingStore && typeof readingStore.subscribe === "function") {
                unsubscribeReadingStore = readingStore.subscribe(onReadingStoreChange);
            }

            var win = getWin();
            if (win && typeof win.addEventListener === "function") {
                win.addEventListener("storage", onStorageEvent);
                win.addEventListener("pageshow", onPageShow);
            }
        }

        function mount(container) {
            bindListenersOnce();
            return renderScope(container || getDoc());
        }

        function refresh() {
            return renderScope(getDoc());
        }

        function destroy() {
            if (!listenersBound) return;
            listenersBound = false;
            if (unsubscribeReadingStore) {
                unsubscribeReadingStore();
                unsubscribeReadingStore = null;
            }
            var win = getWin();
            if (win && typeof win.removeEventListener === "function") {
                win.removeEventListener("storage", onStorageEvent);
                win.removeEventListener("pageshow", onPageShow);
            }
            activeSiteIds.clear();
        }

        return {
            mount: mount,
            refresh: refresh,
            destroy: destroy
        };
    }

    var defaultController = createStudyTocProgressController();
    var api = {
        MIN_PROGRESS_RATIO: MIN_PROGRESS_RATIO,
        buildSiteIndex: buildSiteIndex,
        computeItemReadingState: computeItemReadingState,
        createStudyTocProgressController: createStudyTocProgressController,
        mount: defaultController.mount,
        refresh: defaultController.refresh,
        destroy: defaultController.destroy
    };

    if (typeof window !== "undefined") {
        window.MyBlogStudyTocProgress = api;
        if (typeof document !== "undefined") {
            var autoBoot = function () {
                api.mount(document);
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
