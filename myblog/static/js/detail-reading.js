/**
 * 详情页阅读进度追踪、位置恢复与收藏渐进增强控制器 (detail-reading.js)
 * 1. 复用 window.MyBlogReadingStore，仅保存白名单字段，不持久化标题/URL/正文；
 * 2. 有效阅读门槛：页面可见 + 正文进入视口 + 累计活跃阅读 >= 15 秒（30 秒无交互暂停）+ 有效滚动或短文达标；
 * 3. 停止滚动 800ms 计算目录锚点 / section_ratio / article_ratio，每 5 秒节流写入 + pagehide/visibilitychange 刷写；
 *    每次写入前强制重读 auto_record 偏好，避免其他标签页关闭或清除记录后被旧页面回写；
 * 4. 支持 ?resume=1 四级降级恢复与普通直达「继续上次阅读」轻提示条，用户手动滚动即停自动调整；
 * 5. 收藏按钮渐进增强：拦截原生表单，显式提交 {"bookmarked": true|false}，妥善处理 401/403 与网络异常回滚。
 */
(function (root) {
    "use strict";

    var MIN_ACTIVE_READING_MS = 15000;
    var IDLE_PAUSE_MS = 30000;
    var TICK_INTERVAL_MS = 1000;
    var SCROLL_DEBOUNCE_MS = 800;
    var WRITE_THROTTLE_MS = 5000;
    var MEANINGFUL_SCROLL_PX = 80;
    var SHORT_ARTICLE_VIEWPORT_RATIO = 1.15;
    var MIN_RESUME_RATIO = 0.05;
    var DEFAULT_TOP_OCCLUSION = 92;
    var RESUME_SETTLE_DELAY_MS = 350;

    var USER_SCROLL_KEYS = {
        ArrowUp: true,
        ArrowDown: true,
        PageUp: true,
        PageDown: true,
        Home: true,
        End: true,
        " ": true
    };

    function parsePositiveInt(raw) {
        if (raw === null || raw === undefined || raw === "") return null;
        if (typeof raw === "boolean") return null;
        var n = Number(raw);
        if (!Number.isSafeInteger(n) || n <= 0) return null;
        return n;
    }

    function parseNonNegativeInt(raw, fallback) {
        if (raw === null || raw === undefined || raw === "") {
            return fallback !== undefined ? fallback : 0;
        }
        if (typeof raw === "boolean") return fallback !== undefined ? fallback : 0;
        var n = Number(raw);
        if (!Number.isSafeInteger(n) || n < 0) {
            return fallback !== undefined ? fallback : 0;
        }
        return n;
    }

    function clamp01(num) {
        if (!Number.isFinite(num)) return 0;
        if (num < 0) return 0;
        if (num > 1) return 1;
        return Math.round(num * 10000) / 10000;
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
            // 忽略非法编码或受限 cookie 读取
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

    function getScrollY(win, doc) {
        if (win && typeof win.scrollY === "number" && Number.isFinite(win.scrollY)) {
            return Math.max(0, win.scrollY);
        }
        if (win && typeof win.pageYOffset === "number" && Number.isFinite(win.pageYOffset)) {
            return Math.max(0, win.pageYOffset);
        }
        if (doc && doc.documentElement && typeof doc.documentElement.scrollTop === "number") {
            return Math.max(0, doc.documentElement.scrollTop);
        }
        return 0;
    }

    function getViewportHeight(win, doc) {
        if (win && typeof win.innerHeight === "number" && win.innerHeight > 0) {
            return win.innerHeight;
        }
        if (doc && doc.documentElement && typeof doc.documentElement.clientHeight === "number" && doc.documentElement.clientHeight > 0) {
            return doc.documentElement.clientHeight;
        }
        return 800;
    }

    function getTopOcclusion(doc, win) {
        var headerHeight = 0;
        var mobileBarHeight = 0;
        if (doc && doc.querySelector) {
            var header = doc.querySelector(".site-header");
            if (header && typeof header.getBoundingClientRect === "function") {
                var hRect = header.getBoundingClientRect();
                if (hRect && hRect.height > 0) {
                    headerHeight = Math.ceil(hRect.height);
                }
            }
            var mobileBar = doc.querySelector(".detail-toc-mobile-bar");
            if (mobileBar && typeof mobileBar.getBoundingClientRect === "function") {
                var mRect = mobileBar.getBoundingClientRect();
                if (mRect && mRect.height > 0) {
                    mobileBarHeight = Math.ceil(mRect.height);
                }
            }
        }
        var measured = headerHeight + mobileBarHeight;
        if (measured > 0) {
            return measured + 20;
        }
        return DEFAULT_TOP_OCCLUSION;
    }

    function getElementDocTop(el, scrollY) {
        if (!el || typeof el.getBoundingClientRect !== "function") return null;
        var rect = el.getBoundingClientRect();
        if (!rect || typeof rect.top !== "number" || !Number.isFinite(rect.top)) return null;
        return rect.top + scrollY;
    }

    function getArticleBounds(doc, win) {
        if (!doc || typeof doc.getElementById !== "function") return null;
        var startEl = doc.getElementById("article-start");
        if (!startEl || typeof startEl.getBoundingClientRect !== "function") return null;

        var scrollY = getScrollY(win, doc);
        var startRect = startEl.getBoundingClientRect();
        var articleTop = startRect.top + scrollY;
        var endEl = doc.getElementById("article-end");
        var articleBottom;
        if (endEl && typeof endEl.getBoundingClientRect === "function") {
            var endRect = endEl.getBoundingClientRect();
            articleBottom = endRect.top + scrollY;
        } else {
            articleBottom = startRect.bottom + scrollY;
        }
        if (!Number.isFinite(articleBottom) || articleBottom <= articleTop) {
            articleBottom = articleTop + Math.max(1, startRect.height || 1);
        }
        return {
            startEl: startEl,
            endEl: endEl || null,
            top: articleTop,
            bottom: articleBottom,
            height: Math.max(1, articleBottom - articleTop),
            viewportTop: startRect.top,
            viewportBottom: articleBottom - scrollY
        };
    }

    function isArticleInViewport(doc, win) {
        var bounds = getArticleBounds(doc, win);
        if (!bounds) return false;
        var vh = getViewportHeight(win, doc);
        return bounds.viewportBottom > 0 && bounds.viewportTop < vh;
    }

    function collectArticleHeadings(startEl, scrollY) {
        if (!startEl || typeof startEl.querySelectorAll !== "function") return [];
        var raw = startEl.querySelectorAll("h1[id], h2[id], h3[id], h4[id], h5[id], h6[id]");
        var list = [];
        for (var i = 0; i < raw.length; i++) {
            var el = raw[i];
            var id = el.getAttribute ? (el.getAttribute("id") || "") : (el.id || "");
            id = String(id).trim();
            if (!id) continue;
            var top = getElementDocTop(el, scrollY);
            if (top === null) continue;
            list.push({
                id: id,
                el: el,
                top: top,
                text: String(el.textContent || "").trim()
            });
        }
        list.sort(function (a, b) {
            return a.top - b.top;
        });
        return list;
    }

    /**
     * 计算当前阅读位置的锚点、章节相对进度与正文整体进度。
     */
    function computeReadingPosition(doc, win) {
        var bounds = getArticleBounds(doc, win);
        if (!bounds) return null;

        var scrollY = getScrollY(win, doc);
        var vh = getViewportHeight(win, doc);
        var occlusion = getTopOcclusion(doc, win);
        var readingLineY = scrollY + occlusion;
        var headings = collectArticleHeadings(bounds.startEl, scrollY);

        var activeIdx = -1;
        for (var i = 0; i < headings.length; i++) {
            if (headings[i].top <= readingLineY + 4) {
                activeIdx = i;
            } else {
                break;
            }
        }

        var anchor = "";
        var sectionRatio = 0;
        if (activeIdx !== -1) {
            var activeHeading = headings[activeIdx];
            anchor = activeHeading.id;
            var nextBoundaryTop = (activeIdx + 1 < headings.length)
                ? headings[activeIdx + 1].top
                : bounds.bottom;
            var sectionSpan = Math.max(1, nextBoundaryTop - activeHeading.top);
            sectionRatio = clamp01((readingLineY - activeHeading.top) / sectionSpan);
        }

        var articleRatio;
        if (scrollY + vh >= bounds.bottom - 4) {
            articleRatio = 1;
        } else if (readingLineY <= bounds.top) {
            articleRatio = 0;
        } else {
            articleRatio = clamp01((readingLineY - bounds.top) / bounds.height);
        }

        return {
            anchor: anchor,
            section_ratio: sectionRatio,
            article_ratio: articleRatio,
            article_height: bounds.height,
            viewport_height: vh
        };
    }

    function findHeadingById(doc, startEl, anchorId) {
        if (!anchorId) return null;
        var el = typeof doc.getElementById === "function" ? doc.getElementById(anchorId) : null;
        if (!el) return null;
        if (startEl && typeof startEl.contains === "function" && !startEl.contains(el)) {
            return null;
        }
        return el;
    }

    /**
     * 根据保存的阅读进度与当前页面版本，规划 4 级降级恢复目标：
     * 1) 同 revision 且目录锚点存在 -> 锚点 + 章节相对进度；
     * 2) 同 revision 且无匹配锚点 -> 正文整体比例；
     * 3) 版本变更且原锚点仍在 -> 原锚点开头（不套旧比例）并提示；
     * 4) 版本变更且原锚点不存在 -> 正文开头并提示。
     */
    function planRestoreTarget(saved, currentRevisionId, doc, win) {
        if (!saved) return null;
        var bounds = getArticleBounds(doc, win);
        if (!bounds) return null;

        var scrollY = getScrollY(win, doc);
        var occlusion = getTopOcclusion(doc, win);
        var sameRevision = Number(saved.revision_id) === Number(currentRevisionId);
        var anchorId = typeof saved.anchor === "string" ? saved.anchor.trim() : "";
        var headings = collectArticleHeadings(bounds.startEl, scrollY);

        var matchedIdx = -1;
        if (anchorId) {
            for (var i = 0; i < headings.length; i++) {
                if (headings[i].id === anchorId) {
                    matchedIdx = i;
                    break;
                }
            }
        }
        var matchedEl = matchedIdx !== -1
            ? headings[matchedIdx].el
            : findHeadingById(doc, bounds.startEl, anchorId);

        if (sameRevision) {
            if (matchedEl) {
                var headingTop = matchedIdx !== -1
                    ? headings[matchedIdx].top
                    : getElementDocTop(matchedEl, scrollY);
                var nextTop = (matchedIdx !== -1 && matchedIdx + 1 < headings.length)
                    ? headings[matchedIdx + 1].top
                    : bounds.bottom;
                var sectionSpan = Math.max(1, nextTop - headingTop);
                var secRatio = clamp01(saved.section_ratio);
                var ySection = Math.max(0, Math.round(headingTop + secRatio * sectionSpan - occlusion));
                return {
                    strategy: "same_revision_anchor",
                    targetY: ySection,
                    anchor: anchorId,
                    notice: "已恢复到上次阅读位置。",
                    isWarning: false
                };
            }
            var artRatio = clamp01(saved.article_ratio);
            var yRatio = Math.max(0, Math.round(bounds.top + artRatio * bounds.height - occlusion));
            return {
                strategy: "same_revision_ratio",
                targetY: yRatio,
                anchor: "",
                notice: "已按上次阅读进度恢复位置。",
                isWarning: false
            };
        }

        if (matchedEl) {
            var changedHeadingTop = matchedIdx !== -1
                ? headings[matchedIdx].top
                : getElementDocTop(matchedEl, scrollY);
            return {
                strategy: "changed_revision_anchor",
                targetY: Math.max(0, Math.round(changedHeadingTop - occlusion)),
                anchor: anchorId,
                notice: "原文已更新，已为你定位到原章节开头。",
                isWarning: true
            };
        }

        return {
            strategy: "changed_revision_start",
            targetY: Math.max(0, Math.round(bounds.top - occlusion)),
            anchor: "",
            notice: "原文已更新且原章节位置变动，已为你定位到正文开头。",
            isWarning: true
        };
    }

    function parseUrlState(win) {
        var search = (win && win.location && typeof win.location.search === "string") ? win.location.search : "";
        var hash = (win && win.location && typeof win.location.hash === "string") ? win.location.hash : "";
        var resume = false;
        try {
            var params = new URLSearchParams(search);
            resume = params.get("resume") === "1";
        } catch (_err) {
            resume = /(?:^|[?&])resume=1(?:&|$)/.test(search);
        }
        var hasExplicitHash = Boolean(hash && hash !== "#");
        return {
            resume: resume,
            hasExplicitHash: hasExplicitHash,
            search: search,
            hash: hash
        };
    }

    function stripResumeParam(win) {
        if (!win || !win.history || typeof win.history.replaceState !== "function" || !win.location) {
            return;
        }
        try {
            var params = new URLSearchParams(win.location.search || "");
            if (!params.has("resume")) return;
            params.delete("resume");
            var nextSearch = params.toString();
            var nextUrl = (win.location.pathname || "/") +
                (nextSearch ? "?" + nextSearch : "") +
                (win.location.hash || "");
            win.history.replaceState(win.history.state, "", nextUrl);
        } catch (_err) {
            // 忽略受限历史栈环境
        }
    }

    function formatResumeBannerText(saved, doc, startEl) {
        var pct = Math.round(clamp01(saved.article_ratio) * 100);
        var headingTitle = "";
        if (saved.anchor) {
            var el = findHeadingById(doc, startEl, saved.anchor);
            if (el && el.textContent) {
                headingTitle = String(el.textContent).trim().replace(/\s+/g, " ");
                if (headingTitle.length > 28) {
                    headingTitle = headingTitle.slice(0, 28) + "…";
                }
            }
        }
        if (headingTitle && pct > 0) {
            return "上次读到「" + headingTitle + "」（约 " + pct + "%）";
        }
        if (headingTitle) {
            return "上次读到「" + headingTitle + "」";
        }
        if (pct > 0) {
            return "上次已阅读至约 " + pct + "%";
        }
        return "检测到上次阅读位置";
    }

    function initDetailReading(options) {
        var opts = options || {};
        var win = opts.window || (typeof window !== "undefined" ? window : null);
        var doc = opts.document || (typeof document !== "undefined" ? document : null);
        if (!win || !doc) return null;

        var shell = opts.shell || doc.querySelector("[data-detail-shell]");
        if (!shell) return null;
        if (shell.getAttribute("data-reading-enabled") !== "1") return null;

        var siteId = parsePositiveInt(shell.getAttribute("data-reading-site-id"));
        var pageId = parsePositiveInt(shell.getAttribute("data-reading-page-id"));
        var revisionId = parseNonNegativeInt(shell.getAttribute("data-reading-revision-id"), 0);
        if (!siteId || !pageId) return null;

        var store = opts.store || (win.MyBlogReadingStore || null);
        var fetchFn = opts.fetch || (typeof win.fetch === "function" ? win.fetch.bind(win) : null);
        var nowFn = typeof opts.now === "function" ? opts.now : function () { return Date.now(); };
        var navigateFn = typeof opts.navigate === "function"
            ? opts.navigate
            : function (url) {
                if (win.location && url) {
                    win.location.assign(url);
                }
            };

        var minActiveMs = typeof opts.minActiveReadingMs === "number" ? opts.minActiveReadingMs : MIN_ACTIVE_READING_MS;
        var idlePauseMs = typeof opts.idlePauseMs === "number" ? opts.idlePauseMs : IDLE_PAUSE_MS;
        var tickIntervalMs = typeof opts.tickIntervalMs === "number" ? opts.tickIntervalMs : TICK_INTERVAL_MS;
        var scrollDebounceMs = typeof opts.scrollDebounceMs === "number" ? opts.scrollDebounceMs : SCROLL_DEBOUNCE_MS;
        var writeThrottleMs = typeof opts.writeThrottleMs === "number" ? opts.writeThrottleMs : WRITE_THROTTLE_MS;
        var meaningfulScrollPx = typeof opts.meaningfulScrollPx === "number" ? opts.meaningfulScrollPx : MEANINGFUL_SCROLL_PX;
        var resumeSettleDelayMs = typeof opts.resumeSettleDelayMs === "number" ? opts.resumeSettleDelayMs : RESUME_SETTLE_DELAY_MS;

        var statusEl = shell.querySelector("[data-reading-status]");
        var resumeBanner = shell.querySelector("[data-reading-resume-banner]");
        var resumeTextEl = shell.querySelector("[data-reading-resume-text]");
        var resumeGoBtn = shell.querySelector("[data-reading-resume-go]");
        var resumeDismissBtn = shell.querySelector("[data-reading-resume-dismiss]");
        var bookmarkForm = shell.querySelector("[data-reading-bookmark-form]");

        var initialScrollY = getScrollY(win, doc);
        var state = {
            activeReadingMs: 0,
            lastTickAt: nowFn(),
            lastActivityAt: nowFn(),
            hasMeaningfulScroll: false,
            lastWriteAt: 0,
            pendingPosition: null,
            hasUnsavedProgress: false,
            clearedExternally: false,
            userInteractedAfterRestore: false,
            restoreInFlight: false,
            bookmarkBusy: false,
            tickTimer: null,
            scrollDebounceTimer: null,
            throttleTimer: null,
            restoreSettleTimer: null,
            unsubscribeStore: null,
            savedAtBoot: null
        };

        function setStatus(message, isWarning) {
            if (!statusEl) return;
            statusEl.textContent = message || "";
            if (statusEl.classList) {
                statusEl.classList.toggle("is-warning", Boolean(isWarning && message));
            }
        }

        function isPageVisible() {
            return doc.visibilityState !== "hidden";
        }

        function isShortArticle() {
            var bounds = getArticleBounds(doc, win);
            if (!bounds) return false;
            var vh = getViewportHeight(win, doc);
            return bounds.height <= vh * SHORT_ARTICLE_VIEWPORT_RATIO;
        }

        function isEligibleToPersist() {
            if (state.activeReadingMs < minActiveMs) return false;
            return state.hasMeaningfulScroll || isShortArticle();
        }

        function cancelRestoreAdjustments() {
            state.userInteractedAfterRestore = true;
            state.restoreInFlight = false;
            if (state.restoreSettleTimer) {
                win.clearTimeout(state.restoreSettleTimer);
                state.restoreSettleTimer = null;
            }
        }

        function scrollWindowTo(y, smooth) {
            if (typeof win.scrollTo !== "function") return;
            var reduceMotion = Boolean(
                win.matchMedia && win.matchMedia("(prefers-reduced-motion: reduce)").matches
            );
            var behavior = (smooth && !reduceMotion) ? "smooth" : "auto";
            try {
                win.scrollTo({ top: y, behavior: behavior });
            } catch (_err) {
                win.scrollTo(0, y);
            }
        }

        function executeRestore(saved, smooth) {
            var plan = planRestoreTarget(saved, revisionId, doc, win);
            if (!plan) return null;

            state.userInteractedAfterRestore = false;
            state.restoreInFlight = true;
            scrollWindowTo(plan.targetY, smooth);
            setStatus(plan.notice, plan.isWarning);

            // 图片等延迟撑开布局后微调一次，但若期间用户主动滚动则立即放弃调整
            if (resumeSettleDelayMs > 0) {
                if (state.restoreSettleTimer) {
                    win.clearTimeout(state.restoreSettleTimer);
                }
                state.restoreSettleTimer = win.setTimeout(function () {
                    state.restoreSettleTimer = null;
                    if (state.userInteractedAfterRestore || !state.restoreInFlight) {
                        return;
                    }
                    var rePlan = planRestoreTarget(saved, revisionId, doc, win);
                    if (rePlan && Math.abs(rePlan.targetY - getScrollY(win, doc)) > 24) {
                        scrollWindowTo(rePlan.targetY, false);
                    }
                    state.restoreInFlight = false;
                }, resumeSettleDelayMs);
            } else {
                state.restoreInFlight = false;
            }

            return plan;
        }

        function hideResumeBanner() {
            if (resumeBanner) {
                resumeBanner.hidden = true;
            }
        }

        function bootResumeBehavior() {
            if (!store || typeof store.getProgress !== "function") return;
            var res = store.getProgress(siteId, pageId);
            if (!res.ok || !res.item) return;
            var saved = res.item;
            state.savedAtBoot = saved;

            var hasMeaningfulSaved = Boolean(saved.anchor) || Number(saved.article_ratio) >= MIN_RESUME_RATIO;
            if (!hasMeaningfulSaved) return;

            var urlState = parseUrlState(win);
            if (urlState.hasExplicitHash) {
                return;
            }

            if (urlState.resume) {
                hideResumeBanner();
                executeRestore(saved, false);
                stripResumeParam(win);
                return;
            }

            // 普通直达不强行打断阅读，仅按需展示「继续上次阅读」轻提示条
            if (resumeBanner) {
                var startEl = typeof doc.getElementById === "function" ? doc.getElementById("article-start") : null;
                if (resumeTextEl) {
                    resumeTextEl.textContent = formatResumeBannerText(saved, doc, startEl);
                }
                resumeBanner.hidden = false;
            }
        }

        /**
         * 写前强制重读 auto_record 偏好，防止多标签页关闭记录或清除记录后回写。
         */
        function flushProgress(force) {
            if (!store || typeof store.getPreferences !== "function" || typeof store.saveProgress !== "function") {
                return { ok: false, skipped: true, reason: "store_unavailable" };
            }
            if (!isEligibleToPersist()) {
                return { ok: false, skipped: true, reason: "threshold_not_met" };
            }
            if (state.clearedExternally && !state.hasUnsavedProgress) {
                return { ok: false, skipped: true, reason: "cleared_externally" };
            }

            var prefsRes = store.getPreferences(siteId);
            if (!prefsRes.ok || !prefsRes.preferences || prefsRes.preferences.auto_record !== true) {
                state.hasUnsavedProgress = false;
                return { ok: false, skipped: true, reason: "auto_record_disabled" };
            }

            var now = nowFn();
            if (!force && state.lastWriteAt > 0 && (now - state.lastWriteAt) < writeThrottleMs) {
                scheduleThrottleFlush(writeThrottleMs - (now - state.lastWriteAt));
                return { ok: false, skipped: true, reason: "throttled" };
            }

            var pos = state.pendingPosition || computeReadingPosition(doc, win);
            if (!pos) {
                return { ok: false, skipped: true, reason: "no_article_bounds" };
            }

            var saveRes = store.saveProgress(siteId, {
                page_id: pageId,
                revision_id: revisionId,
                anchor: pos.anchor,
                section_ratio: pos.section_ratio,
                article_ratio: pos.article_ratio
            });
            if (saveRes.ok) {
                state.lastWriteAt = now;
                state.hasUnsavedProgress = false;
                state.clearedExternally = false;
            }
            return saveRes;
        }

        function scheduleThrottleFlush(delayMs) {
            if (state.throttleTimer) return;
            state.throttleTimer = win.setTimeout(function () {
                state.throttleTimer = null;
                if (state.hasUnsavedProgress) {
                    flushProgress(true);
                }
            }, Math.max(0, delayMs));
        }

        function recordPositionSample() {
            var pos = computeReadingPosition(doc, win);
            if (!pos) return null;
            state.pendingPosition = pos;
            state.hasUnsavedProgress = true;
            if (isEligibleToPersist()) {
                flushProgress(false);
            }
            return pos;
        }

        function onTick() {
            var now = nowFn();
            var delta = Math.max(0, now - state.lastTickAt);
            state.lastTickAt = now;

            // 超过 30 秒无交互暂停计时，避免后台开着页面虚增活跃时长
            var idleElapsed = now - state.lastActivityAt;
            if (!isPageVisible() || idleElapsed > idlePauseMs || !isArticleInViewport(doc, win)) {
                return;
            }

            // 限制单次 tick 上限，防止休眠唤醒跳变一次灌满
            var boundedDelta = Math.min(delta, Math.max(tickIntervalMs * 2, 2500));
            state.activeReadingMs += boundedDelta;

            if (isEligibleToPersist() && (state.hasUnsavedProgress || isShortArticle())) {
                if (!state.pendingPosition) {
                    state.pendingPosition = computeReadingPosition(doc, win);
                    state.hasUnsavedProgress = true;
                }
                flushProgress(false);
            }
        }

        function markUserActivity() {
            state.lastActivityAt = nowFn();
        }

        function onUserScrollInterrupt(evt) {
            if (evt && evt.type === "keydown" && !USER_SCROLL_KEYS[evt.key]) {
                markUserActivity();
                return;
            }
            markUserActivity();
            cancelRestoreAdjustments();
        }

        function onScroll() {
            markUserActivity();
            var curY = getScrollY(win, doc);
            if (Math.abs(curY - initialScrollY) >= meaningfulScrollPx) {
                state.hasMeaningfulScroll = true;
            }
            if (state.scrollDebounceTimer) {
                win.clearTimeout(state.scrollDebounceTimer);
            }
            state.scrollDebounceTimer = win.setTimeout(function () {
                state.scrollDebounceTimer = null;
                recordPositionSample();
            }, scrollDebounceMs);
        }

        function onVisibilityChange() {
            state.lastTickAt = nowFn();
            if (!isPageVisible()) {
                if (state.hasUnsavedProgress && isEligibleToPersist()) {
                    flushProgress(true);
                }
            } else {
                markUserActivity();
            }
        }

        function onPageHide() {
            if (state.hasUnsavedProgress && isEligibleToPersist()) {
                flushProgress(true);
            }
        }

        function onResumeGoClick() {
            if (!state.savedAtBoot) return;
            hideResumeBanner();
            executeRestore(state.savedAtBoot, true);
        }

        function onResumeDismissClick() {
            hideResumeBanner();
        }

        // ---- 收藏按钮渐进增强 ----
        function applyBookmarkUi(formEl, bookmarked) {
            if (!formEl) return;
            var flag = Boolean(bookmarked);
            formEl.setAttribute("data-bookmarked", flag ? "1" : "0");
            var input = formEl.querySelector("[data-reading-bookmark-input]");
            if (input) {
                input.value = flag ? "0" : "1";
            }
            var btn = formEl.querySelector("[data-reading-bookmark-btn]");
            if (btn) {
                btn.setAttribute("aria-pressed", flag ? "true" : "false");
                if (btn.classList) {
                    btn.classList.toggle("is-bookmarked", flag);
                }
            }
            var labelEl = formEl.querySelector("[data-reading-bookmark-label]");
            if (labelEl) {
                labelEl.textContent = flag ? "已收藏" : "收藏";
            }
        }

        function handleBookmarkSubmit(evt) {
            if (!bookmarkForm || !fetchFn) return;
            var apiUrl = bookmarkForm.getAttribute("data-bookmark-api-url") || "";
            if (!apiUrl) return;

            evt.preventDefault();
            if (state.bookmarkBusy) return;

            var prevBookmarked = bookmarkForm.getAttribute("data-bookmarked") === "1";
            var nextBookmarked = !prevBookmarked;
            var loginNextUrl = bookmarkForm.getAttribute("data-login-next-url") || "";
            var btn = bookmarkForm.querySelector("[data-reading-bookmark-btn]");
            var csrfToken = getCsrfToken(doc, bookmarkForm);

            state.bookmarkBusy = true;
            if (btn) btn.disabled = true;
            setStatus(nextBookmarked ? "正在保存收藏…" : "正在取消收藏…", false);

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
                        body: JSON.stringify({ bookmarked: nextBookmarked })
                    });
                })
                .then(function (response) {
                    if (!response) {
                        throw new Error("network_error");
                    }
                    if (response.status === 401) {
                        applyBookmarkUi(bookmarkForm, prevBookmarked);
                        setStatus("登录状态已失效，正在前往登录页面…", true);
                        if (loginNextUrl) {
                            navigateFn(loginNextUrl);
                        }
                        return null;
                    }
                    if (response.status === 403) {
                        applyBookmarkUi(bookmarkForm, prevBookmarked);
                        setStatus("请求未通过安全校验或无权限，请刷新页面后重试。", true);
                        return null;
                    }
                    if (!response.ok) {
                        throw new Error("http_" + response.status);
                    }
                    return response.json();
                })
                .then(function (data) {
                    if (!data) return;
                    if (data.status !== "ok" || typeof data.bookmarked !== "boolean") {
                        throw new Error("invalid_payload");
                    }
                    applyBookmarkUi(bookmarkForm, data.bookmarked);
                    setStatus(
                        data.bookmarked
                            ? "已加入「我的收藏」，可跨设备同步。"
                            : "已取消收藏。",
                        false
                    );
                })
                .catch(function () {
                    applyBookmarkUi(bookmarkForm, prevBookmarked);
                    setStatus("收藏操作未能完成，请检查网络后重试。", true);
                })
                .then(function () {
                    state.bookmarkBusy = false;
                    if (btn) btn.disabled = false;
                });
        }

        // 绑定事件与定时器
        win.addEventListener("scroll", onScroll, { passive: true });
        win.addEventListener("wheel", onUserScrollInterrupt, { passive: true });
        win.addEventListener("touchstart", onUserScrollInterrupt, { passive: true });
        win.addEventListener("pointerdown", onUserScrollInterrupt, { passive: true });
        win.addEventListener("keydown", onUserScrollInterrupt);
        win.addEventListener("pagehide", onPageHide);
        doc.addEventListener("visibilitychange", onVisibilityChange);

        if (resumeGoBtn) {
            resumeGoBtn.addEventListener("click", onResumeGoClick);
        }
        if (resumeDismissBtn) {
            resumeDismissBtn.addEventListener("click", onResumeDismissClick);
        }
        if (bookmarkForm) {
            bookmarkForm.addEventListener("submit", handleBookmarkSubmit);
        }

        var studyAssetsRequested = false;
        function isReviewHash() {
            var rawHash = (win.location && typeof win.location.hash === "string") ? win.location.hash : "";
            return rawHash.indexOf("#review=") === 0;
        }
        function ensureStudyAssetsForReviewHash() {
            if (studyAssetsRequested || !isReviewHash()) return false;
            if (win.__myblogDetailStudyInstance || win.MyBlogDetailStudy) {
                studyAssetsRequested = true;
                return false;
            }
            var jsUrl = shell.getAttribute("data-study-js-url");
            if (!jsUrl) return false;
            var cssUrl = shell.getAttribute("data-study-css-url");
            var head = doc.head || doc.getElementsByTagName("head")[0] || doc.documentElement;
            if (!head || typeof doc.createElement !== "function") return false;
            studyAssetsRequested = true;
            if (cssUrl && !doc.querySelector('link[data-study-lazy-css="1"]')) {
                var link = doc.createElement("link");
                link.rel = "stylesheet";
                link.type = "text/css";
                link.href = cssUrl;
                link.setAttribute("data-study-lazy-css", "1");
                head.appendChild(link);
            }
            if (!doc.querySelector('script[data-study-lazy-js="1"]')) {
                var script = doc.createElement("script");
                script.type = "text/javascript";
                script.src = jsUrl;
                script.async = false;
                script.setAttribute("data-study-lazy-js", "1");
                script.onerror = function () {
                    studyAssetsRequested = false;
                    if (script.parentNode) script.parentNode.removeChild(script);
                };
                head.appendChild(script);
            }
            return true;
        }
        function onHashChangeForStudy() {
            ensureStudyAssetsForReviewHash();
        }
        if (typeof win.addEventListener === "function") {
            win.addEventListener("hashchange", onHashChangeForStudy);
        }
        ensureStudyAssetsForReviewHash();

        if (store && typeof store.subscribe === "function") {
            state.unsubscribeStore = store.subscribe(siteId, function (evt) {
                if (!evt) return;
                if (evt.kind === "prefs" || evt.kind === "all") {
                    var prefsRes = store.getPreferences(siteId);
                    if (!prefsRes.ok || !prefsRes.preferences || !prefsRes.preferences.auto_record) {
                        state.hasUnsavedProgress = false;
                    }
                }
                if (evt.kind === "progress" || evt.kind === "all") {
                    var check = store.getProgress(siteId, pageId);
                    if (check.ok && !check.item) {
                        state.clearedExternally = true;
                        state.hasUnsavedProgress = false;
                        state.pendingPosition = null;
                        hideResumeBanner();
                    }
                }
            });
        }

        state.tickTimer = win.setInterval(onTick, tickIntervalMs);
        bootResumeBehavior();

        function destroy() {
            win.removeEventListener("scroll", onScroll);
            win.removeEventListener("wheel", onUserScrollInterrupt);
            win.removeEventListener("touchstart", onUserScrollInterrupt);
            win.removeEventListener("pointerdown", onUserScrollInterrupt);
            win.removeEventListener("keydown", onUserScrollInterrupt);
            win.removeEventListener("pagehide", onPageHide);
            if (typeof win.removeEventListener === "function") {
                win.removeEventListener("hashchange", onHashChangeForStudy);
            }
            doc.removeEventListener("visibilitychange", onVisibilityChange);
            if (resumeGoBtn) resumeGoBtn.removeEventListener("click", onResumeGoClick);
            if (resumeDismissBtn) resumeDismissBtn.removeEventListener("click", onResumeDismissClick);
            if (bookmarkForm) bookmarkForm.removeEventListener("submit", handleBookmarkSubmit);
            if (state.tickTimer) { win.clearInterval(state.tickTimer); state.tickTimer = null; }
            if (state.scrollDebounceTimer) { win.clearTimeout(state.scrollDebounceTimer); state.scrollDebounceTimer = null; }
            if (state.throttleTimer) { win.clearTimeout(state.throttleTimer); state.throttleTimer = null; }
            if (state.restoreSettleTimer) { win.clearTimeout(state.restoreSettleTimer); state.restoreSettleTimer = null; }
            if (state.unsubscribeStore) { state.unsubscribeStore(); state.unsubscribeStore = null; }
        }

        return {
            getState: function () {
                return {
                    activeReadingMs: state.activeReadingMs,
                    hasMeaningfulScroll: state.hasMeaningfulScroll,
                    hasUnsavedProgress: state.hasUnsavedProgress,
                    eligible: isEligibleToPersist()
                };
            },
            tick: onTick,
            recordPositionSample: recordPositionSample,
            flushProgress: flushProgress,
            handleBookmarkSubmit: handleBookmarkSubmit,
            executeRestore: executeRestore,
            destroy: destroy
        };
    }

    var api = {
        MIN_ACTIVE_READING_MS: MIN_ACTIVE_READING_MS,
        IDLE_PAUSE_MS: IDLE_PAUSE_MS,
        SCROLL_DEBOUNCE_MS: SCROLL_DEBOUNCE_MS,
        WRITE_THROTTLE_MS: WRITE_THROTTLE_MS,
        computeReadingPosition: computeReadingPosition,
        planRestoreTarget: planRestoreTarget,
        parseUrlState: parseUrlState,
        initDetailReading: initDetailReading
    };

    if (typeof window !== "undefined") {
        window.MyBlogDetailReading = api;
        if (typeof document !== "undefined") {
            var autoBoot = function () {
                window.__myblogDetailReadingInstance = initDetailReading();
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
