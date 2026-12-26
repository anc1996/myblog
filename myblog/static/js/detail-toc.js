/**
 * 全站详情页共享大纲目录交互控制器 (detail-toc.js)
 * 1. 动态测量顶部导航与粘性目录栏高度，写入 CSS 变量，杜绝写死像素导致遮挡标题；
 * 2. 桌面端左侧目录整体折叠/展开 + 二/三/四级分支独立展开收起；
 * 3. 手机/iPad 原生 <dialog> 抽屉打开、关闭与锚点跳转（含顶部导航汉堡菜单自动收起）；
 * 4. 宽屏右侧栏贴边双格竖胶囊 + 交互 A 原地 popover 抽屉（唯一节点迁移保护 Alpine.js 状态）；
 * 5. 切换左右栏时锁定当前阅读行 + View Transition 平滑过渡，详情页快捷键统一注册；
 * 6. 精准阅读线高亮（支持长章节、快速/向上滚动、文末到达、图片加载与自动展开祖先分支）。
 */
(function () {
    "use strict";

    var STORAGE_KEY = "myblog_detail_toc_collapsed";
    var STORAGE_RIGHT_KEY = "myblog_detail_right_collapsed";
    var SESSION_HINT_KEY = "myblog_detail_right_dock_hint_seen";
    var ATTR_TOC_COLLAPSED = "data-detail-toc-collapsed";
    var ATTR_RIGHT_COLLAPSED = "data-detail-right-collapsed";
    var NEAR_TOP_THRESHOLD = 260;
    var cachedHeaderHeight = 64;
    var cachedOcclusion = 82;
    var cachedDisplayTransition = null;

    function measureTopOcclusion(mobileBar) {
        var header = document.querySelector(".site-header");
        var headerHeight = 0;
        if (header) {
            var navContainer = header.querySelector(".site-nav-container");
            var barEl = navContainer || header;
            var rect = barEl.getBoundingClientRect();
            if (rect.height > 0 && getComputedStyle(header).position !== "static") {
                headerHeight = Math.ceil(rect.height);
            }
        }

        var mobileBarHeight = 0;
        if (mobileBar && getComputedStyle(mobileBar).display !== "none") {
            var mRect = mobileBar.getBoundingClientRect();
            if (mRect.height > 0) {
                mobileBarHeight = Math.ceil(mRect.height);
            }
        }

        var rootStyle = document.documentElement.style;
        rootStyle.setProperty("--detail-header-height", headerHeight + "px");
        rootStyle.setProperty("--detail-mobile-bar-height", mobileBarHeight + "px");
        cachedHeaderHeight = headerHeight;
        cachedOcclusion = headerHeight + mobileBarHeight + 18;
        return cachedOcclusion;
    }

    function prefersReducedMotion() {
        return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    }

    function isEditableTarget(target) {
        if (!target || !(target instanceof Element)) return false;
        var tag = target.tagName;
        return (
            tag === "INPUT" ||
            tag === "TEXTAREA" ||
            tag === "SELECT" ||
            target.isContentEditable ||
            Boolean(target.closest("[contenteditable='true'], [contenteditable='']"))
        );
    }

    /**
     * 探测浏览器是否真正支持离散 display 过渡（规避 Firefox 解析通过但不执行过渡的差异）。
     */
    function canTransitionDisplay() {
        if (cachedDisplayTransition !== null) return cachedDisplayTransition;
        if (
            !window.CSS ||
            typeof window.CSS.supports !== "function" ||
            !window.CSS.supports("transition-behavior", "allow-discrete") ||
            !document.body
        ) {
            cachedDisplayTransition = false;
            return false;
        }
        var probe = document.createElement("div");
        probe.className = "mwg-display-probe";
        document.body.appendChild(probe);
        window.getComputedStyle(probe).display;
        probe.classList.add("is-hidden");
        cachedDisplayTransition = window.getComputedStyle(probe).display === "block";
        probe.remove();
        return cachedDisplayTransition;
    }

    function supportsTopLayerExit() {
        return Boolean(
            window.CSS &&
            typeof window.CSS.supports === "function" &&
            window.CSS.supports("overlay", "auto") &&
            canTransitionDisplay()
        );
    }

    function initDetailToc() {
        var shell = document.querySelector("[data-detail-shell]");
        if (!shell) {
            return;
        }

        shell.classList.add("js-toc-ready");
        var mobileBar = shell.querySelector(".detail-toc-mobile-bar");
        var detailMain = shell.querySelector(".detail-main");
        var liveRegion = shell.querySelector("[data-detail-live-region]");
        var desktopMq = window.matchMedia ? window.matchMedia("(min-width: 1280px)") : null;
        var supportsPopover = Boolean(
            window.HTMLElement &&
            Object.prototype.hasOwnProperty.call(window.HTMLElement.prototype, "popover")
        );
        var onHeaderHeightChange = null;

        measureTopOcclusion(mobileBar);

        function handleOcclusionRefresh() {
            var prevHeader = cachedHeaderHeight;
            measureTopOcclusion(mobileBar);
            if (cachedHeaderHeight !== prevHeader && typeof onHeaderHeightChange === "function") {
                onHeaderHeightChange();
            }
        }

        if ("ResizeObserver" in window) {
            var ro = new window.ResizeObserver(handleOcclusionRefresh);
            var headerEl = document.querySelector(".site-header .site-nav-container") || document.querySelector(".site-header");
            if (headerEl) ro.observe(headerEl);
            if (mobileBar) ro.observe(mobileBar);
        } else {
            window.addEventListener("resize", handleOcclusionRefresh);
        }

        function isNarrowViewport() {
            return Boolean(window.matchMedia && window.matchMedia("(max-width: 1024px)").matches);
        }

        function isWideDesktopViewport() {
            return Boolean(desktopMq ? desktopMq.matches : window.innerWidth >= 1280);
        }

        function announce(message) {
            if (!liveRegion || !message) return;
            liveRegion.textContent = "";
            window.requestAnimationFrame(function () {
                liveRegion.textContent = message;
            });
        }

        function notifyShortcut(message) {
            var shortcuts = window.__myblogShortcuts;
            if (shortcuts) {
                shortcuts.notify(message);
            } else {
                announce(message);
            }
        }

        function scrollToTop() {
            window.scrollTo({
                top: 0,
                behavior: prefersReducedMotion() ? "auto" : "smooth",
            });
        }

        /**
         * 阅读位置锚定：切换左/右栏前后锁定视口顶部附近正文块，补偿一次性位移，避免阅读行跳动。
         */
        function captureReadingAnchor() {
            var refY = cachedOcclusion + 6;
            var candidates = shell.querySelectorAll(
                ".detail-body-section h1, .detail-body-section h2, .detail-body-section h3, .detail-body-section h4, " +
                ".detail-body-section p, .detail-body-section li, .detail-body-section pre, .detail-body-section blockquote, " +
                ".detail-body-section table, .detail-body-section ul, .detail-body-section ol, " +
                ".detail-body-section figure, .detail-body-section .cb-bq-collapsible, .detail-body-section .cb-mermaid, .detail-body-section .block-step"
            );
            var best = null;
            var bestDist = Infinity;
            for (var i = 0; i < candidates.length; i++) {
                var el = candidates[i];
                var rect = el.getBoundingClientRect();
                if (rect.height <= 0 || rect.bottom < refY) continue;
                if (rect.top <= refY && rect.bottom >= refY) {
                    return { el: el, beforeTop: rect.top };
                }
                var dist = Math.abs(rect.top - refY);
                if (dist < bestDist) {
                    bestDist = dist;
                    best = { el: el, beforeTop: rect.top };
                }
            }
            return best;
        }

        function restoreReadingAnchor(anchor) {
            if (!anchor || !anchor.el) return;
            var afterTop = anchor.el.getBoundingClientRect().top;
            var delta = afterTop - anchor.beforeTop;
            if (Math.abs(delta) > 0.5) {
                try {
                    window.scrollBy({ top: delta, behavior: "instant" });
                } catch (_e) {
                    window.scrollBy(0, delta);
                }
            }
        }

        var vtSeq = 0;

        function runLayoutTransition(updateFn, options) {
            var opts = options || {};
            var preserveAnchor = opts.preserveAnchor !== false;
            var afterCommit = typeof opts.afterCommit === "function" ? opts.afterCommit : null;
            var anchor = preserveAnchor ? captureReadingAnchor() : null;
            var commit = function () {
                updateFn();
                if (preserveAnchor) {
                    restoreReadingAnchor(anchor);
                }
                if (afterCommit) {
                    afterCommit();
                }
            };

            if (typeof document.startViewTransition === "function" && !prefersReducedMotion()) {
                var seq = ++vtSeq;
                document.documentElement.dataset.vtRight = "active";
                var cleanup = function () {
                    if (vtSeq === seq) {
                        delete document.documentElement.dataset.vtRight;
                    }
                };
                try {
                    var vt = document.startViewTransition(commit);
                    if (vt && vt.finished && typeof vt.finished.then === "function") {
                        vt.finished.then(cleanup, cleanup);
                    } else {
                        cleanup();
                    }
                } catch (_e) {
                    cleanup();
                    commit();
                }
            } else {
                commit();
            }
        }

        var skipDrawerFocusRestore = false;

        function focusHashTarget(targetEl) {
            if (!targetEl || !targetEl.isConnected) return;
            if (!targetEl.hasAttribute("tabindex")) {
                targetEl.setAttribute("tabindex", "-1");
                targetEl.addEventListener(
                    "blur",
                    function () {
                        targetEl.removeAttribute("tabindex");
                    },
                    { once: true }
                );
            }
            try {
                targetEl.focus({ preventScroll: true });
            } catch (_e) {
                targetEl.focus();
            }
        }

        function navigateToHash(href, options) {
            if (!href || href.charAt(0) !== "#") return;
            var opts = options || {};
            var targetId = href.slice(1);
            var targetEl = document.getElementById(targetId);
            var navCheck = document.getElementById("nav-toggle-check");
            if (navCheck && navCheck.checked) {
                navCheck.checked = false;
            }
            var tocDialog = document.getElementById("detail-toc-dialog");
            var tocOpenBtn = shell.querySelector("[data-toc-open]");
            var closedFromDrawer = Boolean(tocDialog && tocDialog.open);
            if (closedFromDrawer) {
                skipDrawerFocusRestore = true;
                tocDialog.close();
                if (tocOpenBtn) tocOpenBtn.setAttribute("aria-expanded", "false");
            }
            if (!targetEl) return;
            var offset = measureTopOcclusion(mobileBar);
            var prefersReduce = prefersReducedMotion();
            if (targetId === "page-top") {
                window.scrollTo({ top: 0, behavior: prefersReduce ? "auto" : "smooth" });
            } else {
                var targetTop = window.scrollY + targetEl.getBoundingClientRect().top - offset;
                window.scrollTo({ top: Math.max(0, targetTop), behavior: prefersReduce ? "auto" : "smooth" });
            }
            if (closedFromDrawer || opts.focusTarget) {
                focusHashTarget(targetEl);
                window.requestAnimationFrame(function () {
                    if (document.activeElement !== targetEl && (
                        document.activeElement === tocOpenBtn ||
                        document.activeElement === document.body ||
                        document.activeElement === document.documentElement
                    )) {
                        focusHashTarget(targetEl);
                    }
                });
            }
            if (window.history && typeof window.history.pushState === "function") {
                try {
                    window.history.pushState(null, "", "#" + targetId);
                } catch (_e) {}
            }
        }

        var quickLinks = Array.prototype.slice.call(shell.querySelectorAll("[data-toc-quick]"));
        quickLinks.forEach(function (link) {
            link.addEventListener("click", function (evt) {
                var href = link.getAttribute("href") || "";
                if (href.charAt(0) === "#") {
                    evt.preventDefault();
                    navigateToHash(href);
                }
            });
        });

        var toggleLeftTocAction = null;
        var handleRightKeyAction = null;
        var handleEscapeKeyAction = null;
        var setTocForLayout = null;
        var setRightForLayout = null;
        var dismissRightPopover = null;
        var targetIds = [];
        var targets = [];

        // A. 右侧信息栏可折叠、宽屏贴边双格竖胶囊、交互 A 原地 popover 与窄屏快捷入口
        if (shell.classList.contains("has-right")) {
            var rightCollapseBtn = shell.querySelector("[data-right-collapse]");
            var rightAside = document.getElementById("detail-right-aside");
            var rightBody = document.getElementById("detail-right-body");
            var rightSentinel = shell.querySelector("[data-right-sentinel]");
            var rightMobileJump = shell.querySelector("[data-right-mobile-jump]");

            var edgeDock = shell.querySelector("[data-detail-edge-dock]");
            var dockRightToggleBtn = shell.querySelector("[data-dock-right-toggle]");
            var dockBackTopBtn = shell.querySelector("[data-dock-back-top]");
            var dockOnboarding = shell.querySelector("[data-dock-onboarding]");
            var dockTooltip = shell.querySelector("[data-dock-tooltip]");
            var dockTooltipText = shell.querySelector("[data-dock-tooltip-text]");
            var dockTooltipKbd = shell.querySelector("[data-dock-tooltip-kbd]");
            var dockStatus = shell.querySelector("[data-dock-status]");
            var dockStatusText = shell.querySelector("[data-dock-status-text]");
            var dockStatusTopBtn = shell.querySelector("[data-dock-status-top]");

            var infoPopover = document.getElementById("detail-info-popover");
            var popoverBody = shell.querySelector("[data-right-popover-body]");
            var popoverCloseBtn = shell.querySelector("[data-right-popover-close]");
            var popoverRestoreBtn = shell.querySelector("[data-right-popover-restore]");
            var popoverTopBtn = shell.querySelector("[data-right-popover-top]");
            var popoverScrim = shell.querySelector("[data-right-popover-scrim]");

            var isRightScrolledOut = false;
            var isPopoverOpen = false;
            var lastPopoverTrigger = null;
            var popoverDismissedByEscape = false;
            var onboardingTimer = null;
            var onboardingHoverLock = false;
            var toastTimer = null;
            var toastHoverLock = false;
            var tooltipHideTimer = null;
            var rightSentinelObserver = null;
            var deferredRestoreTimer = null;
            var popoverOpenOnPointerDown = false;

            function hasSeenOnboarding() {
                try {
                    return window.sessionStorage.getItem(SESSION_HINT_KEY) === "1";
                } catch (_e) {
                    return false;
                }
            }

            function markOnboardingSeen() {
                try {
                    window.sessionStorage.setItem(SESSION_HINT_KEY, "1");
                } catch (_e) {}
            }

            function isDesktopRightCollapsed() {
                return shell.classList.contains("is-right-collapsed");
            }

            function checkSentinelScrolledOut() {
                if (!rightSentinel || isDesktopRightCollapsed() || !isWideDesktopViewport()) {
                    return false;
                }
                return rightSentinel.getBoundingClientRect().bottom <= cachedHeaderHeight + 8;
            }

            function cancelDeferredRestore() {
                if (deferredRestoreTimer) {
                    clearTimeout(deferredRestoreTimer);
                    deferredRestoreTimer = null;
                }
            }

            /**
             * 唯一节点迁移：打开 popover 时将真实 #detail-right-body 移入面板（优先 moveBefore 保活 Alpine.js），
             * 任何路径关闭或断点缩放时立即归位至 #detail-right-aside 内哨兵之前，杜绝重复 ID。
             */
            function mountRightBodyToPopover() {
                cancelDeferredRestore();
                if (!rightBody || !popoverBody || rightBody.parentNode === popoverBody) return;
                if (typeof popoverBody.moveBefore === "function") {
                    try {
                        popoverBody.moveBefore(rightBody, null);
                        return;
                    } catch (_e) {}
                }
                popoverBody.appendChild(rightBody);
            }

            function restoreRightBodyToAside() {
                cancelDeferredRestore();
                if (!rightBody || !rightAside || rightBody.parentNode === rightAside) return;
                var refNode = rightSentinel && rightSentinel.parentNode === rightAside ? rightSentinel : null;
                if (typeof rightAside.moveBefore === "function") {
                    try {
                        rightAside.moveBefore(rightBody, refNode);
                        return;
                    } catch (_e) {}
                }
                rightAside.insertBefore(rightBody, refNode);
            }

            function scheduleDeferredRestore() {
                cancelDeferredRestore();
                if (!rightBody || !rightAside || rightBody.parentNode === rightAside) return;
                // 常规退出动画（~220ms）结束后再归位节点，避免抽屉滑出瞬间内容闪空
                if (!supportsTopLayerExit() || prefersReducedMotion()) {
                    restoreRightBodyToAside();
                    return;
                }
                deferredRestoreTimer = setTimeout(function () {
                    deferredRestoreTimer = null;
                    if (!isInfoPopoverCurrentlyOpen()) {
                        restoreRightBodyToAside();
                    }
                }, 260);
            }

            function updateHintSide() {
                if (!edgeDock) return;
                edgeDock.setAttribute("data-hint-side", isDesktopRightCollapsed() ? "left" : "right");
            }

            function updateDockCopy() {
                if (!dockRightToggleBtn) return;
                if (!isDesktopRightCollapsed()) {
                    dockRightToggleBtn.setAttribute("aria-label", "隐藏右栏并拓宽正文（快捷键 ]）");
                    dockRightToggleBtn.setAttribute("aria-expanded", "false");
                } else {
                    var nearTop = window.scrollY < NEAR_TOP_THRESHOLD;
                    dockRightToggleBtn.setAttribute(
                        "aria-label",
                        nearTop ? "恢复常驻三栏（快捷键 ]）" : "查看页面信息或展开右栏（快捷键 ]）"
                    );
                    dockRightToggleBtn.setAttribute("aria-expanded", isPopoverOpen ? "true" : "false");
                }
            }

            function hideOnboarding() {
                clearTimeout(onboardingTimer);
                onboardingTimer = null;
                if (dockOnboarding) {
                    dockOnboarding.classList.remove("is-visible");
                }
            }

            function scheduleOnboardingHide() {
                clearTimeout(onboardingTimer);
                onboardingTimer = setTimeout(function () {
                    if (!onboardingHoverLock) {
                        hideOnboarding();
                    }
                }, 2800);
            }

            function maybeShowOnboarding() {
                if (
                    !dockOnboarding ||
                    !isWideDesktopViewport() ||
                    hasSeenOnboarding() ||
                    isDesktopRightCollapsed() ||
                    !isRightScrolledOut
                ) {
                    return;
                }
                markOnboardingSeen();
                hideTooltip();
                hideStatusToast();
                updateHintSide();
                dockOnboarding.classList.add("is-visible");
                scheduleOnboardingHide();
            }

            function hideStatusToast() {
                clearTimeout(toastTimer);
                toastTimer = null;
                if (dockStatus) {
                    dockStatus.classList.remove("is-visible");
                }
            }

            function showStatusToast(message, options) {
                var opts = options || {};
                var withTopAction = Boolean(opts.withTopAction);
                var duration = typeof opts.duration === "number" ? opts.duration : 2200;
                if (!dockStatus || !dockStatusText) {
                    announce(message);
                    return;
                }
                hideOnboarding();
                hideTooltip();
                updateHintSide();
                dockStatusText.textContent = message;
                if (dockStatusTopBtn) {
                    dockStatusTopBtn.hidden = !withTopAction;
                }
                dockStatus.classList.add("is-visible");
                announce(message);
                clearTimeout(toastTimer);
                toastTimer = setTimeout(function () {
                    if (!toastHoverLock) {
                        hideStatusToast();
                    }
                }, duration);
            }

            function hideTooltip() {
                clearTimeout(tooltipHideTimer);
                tooltipHideTimer = null;
                if (dockTooltip) {
                    dockTooltip.classList.remove("is-visible");
                }
            }

            function scheduleTooltipHide() {
                clearTimeout(tooltipHideTimer);
                tooltipHideTimer = setTimeout(hideTooltip, 120);
            }

            function showTooltipFor(btn) {
                if (!edgeDock || !dockTooltip || !dockTooltipText) return;
                if (edgeDock.getAttribute("data-dock-visible") !== "true") return;
                clearTimeout(tooltipHideTimer);
                hideOnboarding();
                hideStatusToast();
                updateHintSide();
                updateDockCopy();

                if (btn === dockRightToggleBtn) {
                    dockTooltip.setAttribute("data-anchor-slot", "top");
                    if (dockTooltipKbd) dockTooltipKbd.hidden = false;
                    if (!isDesktopRightCollapsed()) {
                        dockTooltipText.textContent = "隐藏右栏 · 拓宽正文";
                    } else if (window.scrollY < NEAR_TOP_THRESHOLD) {
                        dockTooltipText.textContent = "恢复常驻三栏";
                    } else {
                        dockTooltipText.textContent = "查看页面信息 / 展开右栏";
                    }
                } else {
                    dockTooltip.setAttribute("data-anchor-slot", "bottom");
                    if (dockTooltipKbd) dockTooltipKbd.hidden = true;
                    dockTooltipText.textContent = "回到顶部";
                }
                dockTooltip.classList.add("is-visible");
            }

            function focusFallbackAfterDockHide() {
                if (!isDesktopRightCollapsed() && rightCollapseBtn && rightCollapseBtn.offsetParent !== null) {
                    rightCollapseBtn.focus({ preventScroll: true });
                    return;
                }
                if (detailMain) {
                    if (!detailMain.hasAttribute("tabindex")) {
                        detailMain.setAttribute("tabindex", "-1");
                    }
                    detailMain.focus({ preventScroll: true });
                }
            }

            function syncEdgeDockVisibility() {
                if (!edgeDock) return;
                var shouldShow = isWideDesktopViewport() && (isDesktopRightCollapsed() || isRightScrolledOut);
                var wasVisible = edgeDock.getAttribute("data-dock-visible") === "true";

                updateHintSide();
                updateDockCopy();

                if (shouldShow) {
                    edgeDock.setAttribute("data-dock-visible", "true");
                    if (!wasVisible && !isDesktopRightCollapsed() && isRightScrolledOut) {
                        maybeShowOnboarding();
                    }
                } else {
                    // 滚回顶部隐藏胶囊前，如焦点正落在胶囊内则安全回收焦点避免悬空
                    if (document.activeElement && edgeDock.contains(document.activeElement)) {
                        focusFallbackAfterDockHide();
                    }
                    edgeDock.setAttribute("data-dock-visible", "false");
                    hideOnboarding();
                    hideTooltip();
                    hideStatusToast();
                }
            }

            function syncRightUi() {
                var narrow = isNarrowViewport();
                var collapsed = narrow
                    ? shell.classList.contains("is-mobile-right-collapsed")
                    : isDesktopRightCollapsed();
                if (rightCollapseBtn) {
                    rightCollapseBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
                    var label = collapsed ? "展开右侧信息栏" : "收起右侧信息栏";
                    rightCollapseBtn.setAttribute("title", label + " ]");
                    rightCollapseBtn.setAttribute("aria-label", label);
                }
                syncEdgeDockVisibility();
            }

            function setDesktopRightCollapsed(collapsed, persist) {
                shell.classList.toggle("is-right-collapsed", collapsed);
                if (collapsed) {
                    document.documentElement.setAttribute(ATTR_RIGHT_COLLAPSED, "1");
                } else {
                    document.documentElement.removeAttribute(ATTR_RIGHT_COLLAPSED);
                }
                if (persist) {
                    try {
                        localStorage.setItem(STORAGE_RIGHT_KEY, collapsed ? "1" : "0");
                    } catch (_e) {}
                }
                isRightScrolledOut = checkSentinelScrolledOut();
                syncRightUi();
            }

            function isInfoPopoverCurrentlyOpen() {
                if (!infoPopover) return false;
                if (supportsPopover) {
                    try {
                        return infoPopover.matches(":popover-open");
                    } catch (_e) {
                        return isPopoverOpen;
                    }
                }
                return infoPopover.hasAttribute("data-fallback-open");
            }

            function openInfoPopover(triggerEl) {
                if (!infoPopover) return;
                lastPopoverTrigger = triggerEl || dockRightToggleBtn || rightCollapseBtn;
                infoPopover.removeAttribute("data-closing");
                hideOnboarding();
                hideTooltip();
                hideStatusToast();
                mountRightBodyToPopover();

                if (supportsPopover) {
                    if (!isInfoPopoverCurrentlyOpen()) {
                        infoPopover.showPopover();
                    }
                    isPopoverOpen = true;
                    updateDockCopy();
                } else {
                    infoPopover.setAttribute("data-fallback-open", "");
                    if (popoverScrim) popoverScrim.classList.add("is-open");
                    isPopoverOpen = true;
                    updateDockCopy();
                }

                window.requestAnimationFrame(function () {
                    if (popoverCloseBtn && popoverCloseBtn.offsetParent !== null) {
                        popoverCloseBtn.focus({ preventScroll: true });
                    }
                });
            }

            function finishCloseInfoPopover(restoreFocus, immediate) {
                if (infoPopover) {
                    infoPopover.removeAttribute("data-closing");
                    if (supportsPopover) {
                        if (isInfoPopoverCurrentlyOpen()) {
                            infoPopover.hidePopover();
                        }
                    } else {
                        infoPopover.removeAttribute("data-fallback-open");
                        if (popoverScrim) popoverScrim.classList.remove("is-open");
                    }
                }
                isPopoverOpen = false;
                if (immediate || !isDesktopRightCollapsed()) {
                    restoreRightBodyToAside();
                } else {
                    scheduleDeferredRestore();
                }
                updateDockCopy();
                if (restoreFocus && lastPopoverTrigger && lastPopoverTrigger.offsetParent !== null) {
                    lastPopoverTrigger.focus({ preventScroll: true });
                }
            }

            function closeInfoPopover(options) {
                var opts = options || {};
                var restoreFocus = opts.restoreFocus !== false;
                var immediate = Boolean(opts.immediate);
                if (!infoPopover || !isInfoPopoverCurrentlyOpen()) {
                    restoreRightBodyToAside();
                    isPopoverOpen = false;
                    updateDockCopy();
                    return Promise.resolve();
                }

                if (!immediate && !supportsTopLayerExit() && !prefersReducedMotion() && typeof infoPopover.getAnimations === "function") {
                    infoPopover.setAttribute("data-closing", "");
                    var animations = infoPopover.getAnimations({ subtree: true });
                    if (animations.length > 0) {
                        return Promise.race([
                            Promise.all(animations.map(function (a) {
                                return a.finished.then(function () {}, function () {});
                            })),
                            new Promise(function (resolve) {
                                setTimeout(resolve, 350);
                            }),
                        ]).then(function () {
                            if (!infoPopover.hasAttribute("data-closing")) return;
                            finishCloseInfoPopover(restoreFocus, true);
                        });
                    }
                }

                finishCloseInfoPopover(restoreFocus, immediate);
                return Promise.resolve();
            }

            if (infoPopover && supportsPopover) {
                infoPopover.addEventListener("toggle", function (evt) {
                    var nextOpen = evt.newState === "open";
                    isPopoverOpen = nextOpen;
                    if (nextOpen) {
                        popoverDismissedByEscape = false;
                        mountRightBodyToPopover();
                    } else {
                        infoPopover.removeAttribute("data-closing");
                        if (!isDesktopRightCollapsed() || !isWideDesktopViewport()) {
                            restoreRightBodyToAside();
                        } else {
                            scheduleDeferredRestore();
                        }
                        if (popoverDismissedByEscape) {
                            popoverDismissedByEscape = false;
                            var escRestoreTarget = (lastPopoverTrigger && lastPopoverTrigger.isConnected && lastPopoverTrigger.offsetParent !== null)
                                ? lastPopoverTrigger
                                : ((dockRightToggleBtn && dockRightToggleBtn.offsetParent !== null) ? dockRightToggleBtn : rightCollapseBtn);
                            if (escRestoreTarget && escRestoreTarget.offsetParent !== null) {
                                escRestoreTarget.focus({ preventScroll: true });
                            }
                        }
                    }
                    updateDockCopy();
                });
            }

            if (popoverScrim) {
                popoverScrim.addEventListener("click", function () {
                    closeInfoPopover({ restoreFocus: true });
                });
            }

            function collapseRightAside(options) {
                var opts = options || {};
                var showFeedback = opts.showFeedback !== false;
                if (isDesktopRightCollapsed()) return;

                runLayoutTransition(
                    function () {
                        setDesktopRightCollapsed(true, true);
                    },
                    {
                        afterCommit: function () {
                            if (showFeedback && isWideDesktopViewport()) {
                                showStatusToast("已隐藏右侧栏 · 随时可点此查看", { duration: 2200 });
                            } else {
                                announce("已收起右侧信息栏");
                            }
                        },
                    }
                );
            }

            function expandRightAside(options) {
                var opts = options || {};
                var showRestoreToast = Boolean(opts.showRestoreToast);
                var focusTopBtn = Boolean(opts.focusTopBtn);
                if (!isDesktopRightCollapsed()) return;

                if (isInfoPopoverCurrentlyOpen()) {
                    closeInfoPopover({ restoreFocus: false, immediate: true });
                }
                restoreRightBodyToAside();
                runLayoutTransition(
                    function () {
                        setDesktopRightCollapsed(false, true);
                    },
                    {
                        afterCommit: function () {
                            if (focusTopBtn && rightCollapseBtn && rightCollapseBtn.offsetParent !== null) {
                                rightCollapseBtn.focus({ preventScroll: true });
                            }
                            if (showRestoreToast && isWideDesktopViewport() && isRightScrolledOut) {
                                showStatusToast("已恢复右侧信息栏", { withTopAction: true, duration: 3800 });
                            } else {
                                announce("已恢复常驻三栏布局");
                            }
                        },
                    }
                );
            }

            function handleRightToggleAction(triggerEl) {
                if (isNarrowViewport()) {
                    shell.classList.toggle("is-mobile-right-collapsed");
                    syncRightUi();
                    return;
                }

                if (!isWideDesktopViewport()) {
                    if (isDesktopRightCollapsed()) {
                        expandRightAside({ showRestoreToast: false });
                    } else {
                        collapseRightAside({ showFeedback: false });
                    }
                    return;
                }

                if (!isDesktopRightCollapsed()) {
                    collapseRightAside({ showFeedback: true });
                    return;
                }

                // 已处于收起宽屏态：在顶部附近直接恢复三栏，在中部则弹出交互 A 原地信息抽屉
                if (window.scrollY < NEAR_TOP_THRESHOLD) {
                    expandRightAside({ showRestoreToast: false, focusTopBtn: true });
                    return;
                }

                if (isInfoPopoverCurrentlyOpen()) {
                    closeInfoPopover({ restoreFocus: true });
                } else {
                    openInfoPopover(triggerEl || dockRightToggleBtn);
                }
            }

            function setupRightSentinelObserver() {
                if (rightSentinelObserver) {
                    rightSentinelObserver.disconnect();
                    rightSentinelObserver = null;
                }
                if (!rightSentinel || !("IntersectionObserver" in window)) {
                    isRightScrolledOut = checkSentinelScrolledOut();
                    syncEdgeDockVisibility();
                    return;
                }
                rightSentinelObserver = new window.IntersectionObserver(
                    function (entries) {
                        if (isDesktopRightCollapsed() || !isWideDesktopViewport()) return;
                        var entry = entries[0];
                        if (!entry) return;
                        var scrolledPast = !entry.isIntersecting && entry.boundingClientRect.bottom <= cachedHeaderHeight + 8;
                        if (scrolledPast !== isRightScrolledOut) {
                            isRightScrolledOut = scrolledPast;
                            syncEdgeDockVisibility();
                        }
                    },
                    {
                        root: null,
                        rootMargin: "-" + cachedHeaderHeight + "px 0px 0px 0px",
                        threshold: 0,
                    }
                );
                rightSentinelObserver.observe(rightSentinel);
            }

            onHeaderHeightChange = setupRightSentinelObserver;

            // 桌面端恢复偏好；窄屏默认收起为单行条避免把评论顶到几屏之后
            var initialDesktopCollapsed = false;
            try {
                initialDesktopCollapsed = localStorage.getItem(STORAGE_RIGHT_KEY) === "1";
            } catch (_e) {}
            setDesktopRightCollapsed(initialDesktopCollapsed, false);
            shell.classList.add("is-mobile-right-collapsed");
            setupRightSentinelObserver();
            syncRightUi();

            if (rightCollapseBtn) {
                rightCollapseBtn.addEventListener("click", function () {
                    if (isNarrowViewport()) {
                        shell.classList.toggle("is-mobile-right-collapsed");
                        syncRightUi();
                    } else if (isWideDesktopViewport()) {
                        if (!isDesktopRightCollapsed()) {
                            collapseRightAside({ showFeedback: true });
                            window.requestAnimationFrame(function () {
                                if (edgeDock && edgeDock.getAttribute("data-dock-visible") === "true" && dockRightToggleBtn) {
                                    dockRightToggleBtn.focus({ preventScroll: true });
                                }
                            });
                        } else {
                            expandRightAside({ showRestoreToast: false });
                        }
                    } else {
                        if (isDesktopRightCollapsed()) {
                            expandRightAside({ showRestoreToast: false });
                        } else {
                            collapseRightAside({ showFeedback: false });
                        }
                    }
                });
            }

            if (dockRightToggleBtn) {
                dockRightToggleBtn.addEventListener("pointerdown", function () {
                    popoverOpenOnPointerDown = isInfoPopoverCurrentlyOpen();
                });
                dockRightToggleBtn.addEventListener("click", function () {
                    // 原生 popover="auto" 会在 pointerup 阶段先触发 light-dismiss，避免二次点击贴边按钮时闪闭重开
                    if (popoverOpenOnPointerDown && !isInfoPopoverCurrentlyOpen()) {
                        popoverOpenOnPointerDown = false;
                        return;
                    }
                    popoverOpenOnPointerDown = false;
                    handleRightToggleAction(dockRightToggleBtn);
                });
            }

            if (dockBackTopBtn) {
                dockBackTopBtn.addEventListener("click", function () {
                    hideTooltip();
                    scrollToTop();
                });
            }

            if (dockOnboarding) {
                dockOnboarding.addEventListener("click", function () {
                    hideOnboarding();
                    collapseRightAside({ showFeedback: true });
                });
                dockOnboarding.addEventListener("mouseenter", function () {
                    onboardingHoverLock = true;
                });
                dockOnboarding.addEventListener("mouseleave", function () {
                    onboardingHoverLock = false;
                    scheduleOnboardingHide();
                });
                dockOnboarding.addEventListener("focus", function () {
                    onboardingHoverLock = true;
                });
                dockOnboarding.addEventListener("blur", function () {
                    onboardingHoverLock = false;
                    scheduleOnboardingHide();
                });
            }

            if (dockStatus) {
                dockStatus.addEventListener("mouseenter", function () {
                    toastHoverLock = true;
                });
                dockStatus.addEventListener("mouseleave", function () {
                    toastHoverLock = false;
                    clearTimeout(toastTimer);
                    toastTimer = setTimeout(hideStatusToast, 1200);
                });
            }

            if (dockStatusTopBtn) {
                dockStatusTopBtn.addEventListener("click", function () {
                    hideStatusToast();
                    scrollToTop();
                });
            }

            [dockRightToggleBtn, dockBackTopBtn].forEach(function (btn) {
                if (!btn) return;
                btn.addEventListener("mouseenter", function () {
                    showTooltipFor(btn);
                });
                btn.addEventListener("mouseleave", scheduleTooltipHide);
                btn.addEventListener("focus", function () {
                    showTooltipFor(btn);
                });
                btn.addEventListener("blur", scheduleTooltipHide);
            });

            if (dockTooltip) {
                dockTooltip.addEventListener("mouseenter", function () {
                    clearTimeout(tooltipHideTimer);
                });
                dockTooltip.addEventListener("mouseleave", scheduleTooltipHide);
            }

            if (popoverCloseBtn) {
                popoverCloseBtn.addEventListener("click", function () {
                    closeInfoPopover({ restoreFocus: true });
                });
            }

            if (popoverRestoreBtn) {
                popoverRestoreBtn.addEventListener("click", function () {
                    closeInfoPopover({ restoreFocus: false, immediate: true }).then(function () {
                        expandRightAside({ showRestoreToast: true });
                    });
                });
            }

            if (popoverTopBtn) {
                popoverTopBtn.addEventListener("click", function () {
                    closeInfoPopover({ restoreFocus: false, immediate: true }).then(function () {
                        scrollToTop();
                    });
                });
            }

            if (popoverBody) {
                popoverBody.addEventListener("click", function (evt) {
                    var link = evt.target && evt.target.closest ? evt.target.closest("a[href^='#']") : null;
                    if (link) {
                        closeInfoPopover({ restoreFocus: false });
                    }
                });
            }

            if (rightMobileJump && rightAside) {
                rightMobileJump.addEventListener("click", function () {
                    restoreRightBodyToAside();
                    shell.classList.remove("is-mobile-right-collapsed");
                    syncRightUi();
                    var navCheck = document.getElementById("nav-toggle-check");
                    if (navCheck && navCheck.checked) {
                        navCheck.checked = false;
                    }
                    var offset = measureTopOcclusion(mobileBar);
                    var prefersReduce = prefersReducedMotion();
                    var targetTop = window.scrollY + rightAside.getBoundingClientRect().top - offset;
                    window.scrollTo({ top: Math.max(0, targetTop), behavior: prefersReduce ? "auto" : "smooth" });
                });
            }

            function handleBreakpointChange() {
                if (!isWideDesktopViewport()) {
                    // 跌破 1280px 断点时立即关闭 popover 并归位唯一节点，确保中屏/移动端右栏完整可见
                    closeInfoPopover({ restoreFocus: false, immediate: true });
                    restoreRightBodyToAside();
                    isRightScrolledOut = false;
                } else {
                    isRightScrolledOut = checkSentinelScrolledOut();
                }
                syncRightUi();
            }

            if (desktopMq && typeof desktopMq.addEventListener === "function") {
                desktopMq.addEventListener("change", handleBreakpointChange);
            } else if (desktopMq && typeof desktopMq.addListener === "function") {
                desktopMq.addListener(handleBreakpointChange);
            }
            window.addEventListener("resize", handleBreakpointChange, { passive: true });

            handleRightKeyAction = function () {
                var activeEl = document.activeElement;
                var defaultTrigger =
                    edgeDock && edgeDock.getAttribute("data-dock-visible") === "true"
                        ? dockRightToggleBtn
                        : rightCollapseBtn;
                var trigger = (
                    activeEl &&
                    activeEl !== document.body &&
                    activeEl !== document.documentElement &&
                    (!infoPopover || !infoPopover.contains(activeEl)) &&
                    activeEl.offsetParent !== null
                ) ? activeEl : defaultTrigger;
                handleRightToggleAction(trigger);
            };

            dismissRightPopover = function () {
                closeInfoPopover({ restoreFocus: false, immediate: true });
            };

            setRightForLayout = function (collapsed) {
                setDesktopRightCollapsed(collapsed, true);
            };

            handleEscapeKeyAction = function () {
                if (
                    (dockTooltip && dockTooltip.classList.contains("is-visible")) ||
                    (dockOnboarding && dockOnboarding.classList.contains("is-visible")) ||
                    (dockStatus && dockStatus.classList.contains("is-visible"))
                ) {
                    hideTooltip();
                    hideOnboarding();
                    hideStatusToast();
                }
                if (!supportsPopover && infoPopover && infoPopover.hasAttribute("data-fallback-open")) {
                    closeInfoPopover({ restoreFocus: true });
                } else if (supportsPopover && isInfoPopoverCurrentlyOpen()) {
                    // 原生 popover="auto" 自行处理 Esc 关闭，仅记录按键来源以在 toggle 关闭时归还焦点，不抢占点击正文时的焦点
                    popoverDismissedByEscape = true;
                    window.setTimeout(function () {
                        popoverDismissedByEscape = false;
                    }, 120);
                }
            };
        }

        // B. 左侧栏两层解耦控制器：
        //    外层 has-left 管理左栏折叠、双 Tab 切换、<dialog> 抽屉与 [ / \ 快捷键；
        //    内层 has-toc 仅管理目录分支折叠、锚点跳转、Scroll Spy 与 j / k 快捷键。
        var hasLeftSidebar = shell.classList.contains("has-left") || shell.classList.contains("has-toc");
        var hasToc = shell.classList.contains("has-toc");
        var hasSeries = shell.classList.contains("has-series");
        var seriesLabel = shell.getAttribute("data-series-label") || "本系列";

        function getLeftSidebarLabel() {
            if (hasToc && hasSeries) return "左侧导航";
            if (hasSeries) return seriesLabel;
            return "本文大纲";
        }

        function notifyLeftPanelVisible(panelName, scrollContainer) {
            if (!panelName || !scrollContainer || typeof window.CustomEvent !== "function") return;
            try {
                shell.dispatchEvent(new CustomEvent("myblog:detail-left-panel-visible", {
                    detail: { panel: panelName, container: scrollContainer },
                }));
            } catch (_e) {}
        }

        if (hasLeftSidebar) {
            var leftAside = document.getElementById("detail-toc-aside");
            var desktopScroll = document.getElementById("detail-toc-scroll");
            var collapseBtn = shell.querySelector("[data-toc-collapse]");
            var openBtn = shell.querySelector("[data-toc-open]");
            var dialog = document.getElementById("detail-toc-dialog");
            var closeBtn = dialog ? dialog.querySelector("[data-toc-close]") : null;
            var drawerScroll = dialog ? dialog.querySelector(".detail-toc-scroll") : null;
            var leftLabel = getLeftSidebarLabel();

            // 1. 桌面折叠状态恢复与切换
            function setCollapsed(collapsed, persist) {
                shell.classList.toggle("is-toc-collapsed", collapsed);
                if (collapsed) {
                    document.documentElement.setAttribute(ATTR_TOC_COLLAPSED, "1");
                } else {
                    document.documentElement.removeAttribute(ATTR_TOC_COLLAPSED);
                }
                if (collapseBtn) {
                    collapseBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
                    collapseBtn.setAttribute("title", (collapsed ? "展开" : "收起") + leftLabel + " [");
                    collapseBtn.setAttribute("aria-label", (collapsed ? "展开" : "收起") + leftLabel);
                }
                if (collapsed && leftAside && collapseBtn) {
                    var active = document.activeElement;
                    if (active && active !== collapseBtn && leftAside.contains(active)) {
                        collapseBtn.focus({ preventScroll: true });
                    }
                }
                if (persist) {
                    try {
                        localStorage.setItem(STORAGE_KEY, collapsed ? "1" : "0");
                    } catch (_e) {}
                }
            }

            setTocForLayout = function (collapsed) {
                setCollapsed(collapsed, true);
            };

            try {
                if (localStorage.getItem(STORAGE_KEY) === "1") {
                    setCollapsed(true);
                }
            } catch (_e) {}

            function notifyVisiblePanelIn(scrollContainer) {
                if (!scrollContainer) return;
                var activePanel = scrollContainer.querySelector("[data-left-panel]:not([hidden])");
                if (!activePanel) return;
                notifyLeftPanelVisible(activePanel.getAttribute("data-left-panel"), scrollContainer);
            }

            // 1.2 双 Tab 切换（大纲 / 系列或连读，支持 ArrowLeft / ArrowRight / Home / End）
            function bindTablist(tablistEl, scrollContainer) {
                if (!tablistEl || !scrollContainer) return;
                var tabs = Array.prototype.slice.call(tablistEl.querySelectorAll('[role="tab"][data-left-tab]'));
                if (tabs.length < 2) return;

                function activateTab(targetTab, shouldFocus) {
                    var targetPanelName = targetTab.getAttribute("data-left-tab");
                    tabs.forEach(function (tab) {
                        var selected = tab === targetTab;
                        tab.setAttribute("aria-selected", selected ? "true" : "false");
                        tab.setAttribute("tabindex", selected ? "0" : "-1");
                        var panelId = tab.getAttribute("aria-controls");
                        var panelEl = panelId ? document.getElementById(panelId) : null;
                        if (panelEl) {
                            panelEl.hidden = !selected;
                        }
                    });
                    if (shouldFocus) {
                        targetTab.focus({ preventScroll: true });
                    }
                    window.requestAnimationFrame(function () {
                        notifyLeftPanelVisible(targetPanelName, scrollContainer);
                    });
                }

                tabs.forEach(function (tab, idx) {
                    tab.addEventListener("click", function () {
                        activateTab(tab, false);
                    });
                    tab.addEventListener("keydown", function (evt) {
                        var nextIdx = -1;
                        if (evt.key === "ArrowRight") {
                            nextIdx = (idx + 1) % tabs.length;
                        } else if (evt.key === "ArrowLeft") {
                            nextIdx = (idx - 1 + tabs.length) % tabs.length;
                        } else if (evt.key === "Home") {
                            nextIdx = 0;
                        } else if (evt.key === "End") {
                            nextIdx = tabs.length - 1;
                        }
                        if (nextIdx >= 0) {
                            evt.preventDefault();
                            activateTab(tabs[nextIdx], true);
                        }
                    });
                });
            }

            if (leftAside && desktopScroll) {
                bindTablist(leftAside.querySelector('[data-left-tablist="desktop"]'), desktopScroll);
            }
            if (dialog && drawerScroll) {
                bindTablist(dialog.querySelector('[data-left-tablist="drawer"]'), drawerScroll);
            }

            function openDrawer() {
                if (!dialog || typeof dialog.showModal !== "function" || dialog.open) return;
                document.querySelectorAll("dialog[open]").forEach(function (other) {
                    if (other === dialog) return;
                    if (typeof other.close === "function") {
                        other.close();
                    } else {
                        other.removeAttribute("open");
                    }
                    if (other.id) {
                        document.querySelectorAll('[aria-controls="' + other.id + '"]').forEach(function (ctrl) {
                            ctrl.setAttribute("aria-expanded", "false");
                        });
                    }
                });
                var navCheck = document.getElementById("nav-toggle-check");
                if (navCheck && navCheck.checked) {
                    navCheck.checked = false;
                }
                dialog.showModal();
                if (openBtn) openBtn.setAttribute("aria-expanded", "true");
                window.requestAnimationFrame(function () {
                    notifyVisiblePanelIn(drawerScroll);
                });
            }

            function closeDrawer() {
                if (dialog && dialog.open) {
                    dialog.close();
                }
                if (openBtn) {
                    openBtn.setAttribute("aria-expanded", "false");
                }
            }

            function toggleLeftToc(report) {
                var next;
                var announceCollapsed = "已收起" + leftLabel;
                var announceExpanded = "已展开" + leftLabel;
                if (isNarrowViewport()) {
                    if (!dialog || typeof dialog.showModal !== "function") return;
                    if (dialog.open) {
                        closeDrawer();
                    } else {
                        openDrawer();
                    }
                    if (report) report(dialog.open ? announceExpanded : announceCollapsed);
                    return;
                }
                next = !shell.classList.contains("is-toc-collapsed");
                var focusWasInLeft = Boolean(
                    next &&
                    leftAside &&
                    document.activeElement &&
                    leftAside.contains(document.activeElement)
                );
                runLayoutTransition(function () {
                    setTocForLayout(next);
                }, {
                    afterCommit: function () {
                        if (focusWasInLeft && collapseBtn) {
                            collapseBtn.focus({ preventScroll: true });
                        }
                        if (!next) {
                            notifyVisiblePanelIn(desktopScroll);
                        }
                        (report || announce)(next ? announceCollapsed : announceExpanded);
                    },
                });
            }

            toggleLeftTocAction = function () {
                toggleLeftToc(notifyShortcut);
            };

            if (collapseBtn) {
                collapseBtn.addEventListener("click", function () {
                    toggleLeftToc();
                });
            }

            // 2. 手机/iPad <dialog> 抽屉控制
            if (openBtn && dialog && typeof dialog.showModal === "function") {
                openBtn.addEventListener("click", openDrawer);
            }

            if (closeBtn) {
                closeBtn.addEventListener("click", closeDrawer);
            }

            if (dialog) {
                dialog.addEventListener("click", function (evt) {
                    if (evt.target === dialog) {
                        closeDrawer();
                    }
                });
                dialog.addEventListener("close", function () {
                    if (openBtn) {
                        openBtn.setAttribute("aria-expanded", "false");
                    }
                    if (skipDrawerFocusRestore) {
                        skipDrawerFocusRestore = false;
                        return;
                    }
                    if (openBtn && openBtn.offsetParent !== null) {
                        openBtn.focus({ preventScroll: true });
                    }
                });
            }
        }

        // 内层 has-toc：仅管目录分支、锚点跳转、Scroll Spy（绝不触碰系列链接）
        if (hasToc) {
            var tocLinks = Array.prototype.slice.call(shell.querySelectorAll("[data-toc-link]"));
            var branchToggles = Array.prototype.slice.call(shell.querySelectorAll("[data-toc-branch-toggle]"));

            function setBranchExpanded(itemEl, expanded) {
                if (!itemEl) return;
                var btn = itemEl.querySelector(":scope > .detail-toc-row > [data-toc-branch-toggle]");
                var sub = itemEl.querySelector(":scope > [data-toc-sublist]");
                if (btn && sub) {
                    btn.setAttribute("aria-expanded", expanded ? "true" : "false");
                    sub.hidden = !expanded;
                }
            }

            branchToggles.forEach(function (btn) {
                btn.addEventListener("click", function (evt) {
                    evt.preventDefault();
                    evt.stopPropagation();
                    var itemEl = btn.closest("[data-toc-node]");
                    if (!itemEl) return;
                    var isExp = btn.getAttribute("aria-expanded") !== "false";
                    setBranchExpanded(itemEl, !isExp);
                });
            });

            tocLinks.forEach(function (link) {
                link.addEventListener("click", function (evt) {
                    var href = link.getAttribute("href") || "";
                    if (href.charAt(0) === "#") {
                        evt.preventDefault();
                        navigateToHash(href, { focusTarget: true });
                    }
                });
            });

            tocLinks.forEach(function (link) {
                var href = link.getAttribute("href") || "";
                if (href.charAt(0) === "#") {
                    var id = href.slice(1);
                    if (targetIds.indexOf(id) === -1) {
                        targetIds.push(id);
                    }
                }
            });

            targets = targetIds
                .map(function (id) { return document.getElementById(id); })
                .filter(Boolean);

            function expandAncestorsForLink(link) {
                var parent = link.closest("[data-toc-node]");
                while (parent) {
                    var parentNode = parent.parentElement ? parent.parentElement.closest("[data-toc-node]") : null;
                    if (parentNode) {
                        setBranchExpanded(parentNode, true);
                    }
                    parent = parentNode;
                }
            }

            var lastActiveId = null;

            function setActiveLink(activeId) {
                if (activeId === lastActiveId) return;
                lastActiveId = activeId;
                tocLinks.forEach(function (link) {
                    var match = activeId && link.getAttribute("href") === "#" + activeId;
                    link.classList.toggle("is-active", !!match);
                    if (match) {
                        link.setAttribute("aria-current", "location");
                        expandAncestorsForLink(link);
                    } else {
                        link.removeAttribute("aria-current");
                    }
                });
            }

            function updateActiveFromScroll() {
                if (!targets.length) return;
                var readingLine = cachedOcclusion + 24;
                var activeId = "";

                for (var i = 0; i < targets.length; i++) {
                    var rect = targets[i].getBoundingClientRect();
                    if (rect.top <= readingLine) {
                        activeId = targets[i].id;
                    } else {
                        break;
                    }
                }

                var nearBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 16;
                if (nearBottom && targets.length) {
                    var lastEl = targets[targets.length - 1];
                    if (lastEl.getBoundingClientRect().top < window.innerHeight) {
                        activeId = lastEl.id;
                    }
                }

                setActiveLink(activeId);
            }

            if (targets.length) {
                var rafPending = false;
                var scheduleUpdate = function () {
                    if (rafPending) return;
                    rafPending = true;
                    window.requestAnimationFrame(function () {
                        rafPending = false;
                        updateActiveFromScroll();
                    });
                };
                window.addEventListener("scroll", scheduleUpdate, { passive: true });
                window.addEventListener("resize", scheduleUpdate, { passive: true });
                window.addEventListener("load", updateActiveFromScroll);
                updateActiveFromScroll();
            }
        }

        // C. 详情页快捷键：布局操作复用折叠状态与阅读锚定，快捷键中心统一处理按键。
        var focusRestoreSnapshot = null;
        var focusLayoutPending = false;

        function toggleFocusLayout() {
            if (focusLayoutPending) return;
            var tocCollapsed = !setTocForLayout || shell.classList.contains("is-toc-collapsed");
            var rightCollapsed = !setRightForLayout || shell.classList.contains("is-right-collapsed");
            var entering = !tocCollapsed || !rightCollapsed;
            // 快照仅用于当前页面；实际布局仍与两侧各自的持久化偏好同步。
            var restore = focusRestoreSnapshot;
            focusRestoreSnapshot = entering ? { toc: tocCollapsed, right: rightCollapsed } : null;
            if (dismissRightPopover) dismissRightPopover();
            focusLayoutPending = true;
            runLayoutTransition(function () {
                if (setTocForLayout) setTocForLayout(entering || Boolean(restore && restore.toc));
                if (setRightForLayout) setRightForLayout(entering || Boolean(restore && restore.right));
            }, {
                afterCommit: function () {
                    focusLayoutPending = false;
                    notifyShortcut(entering ? "已进入双栏专注模式 · 按 \\ 恢复" : "已恢复侧栏布局");
                },
            });
        }

        function jumpSection(direction) {
            // 过滤折叠块内不可见或零尺寸标题，避免零坐标导致正文顶部误报「已在最后一节」
            var visibleTargets = targets.filter(function (el) {
                if (!el || el.offsetParent === null) return false;
                var rect = el.getBoundingClientRect();
                return rect.width > 0 || rect.height > 0;
            });
            if (!visibleTargets.length) return;

            var readingLine = cachedOcclusion + 24;
            var currentIdx = -1;
            for (var i = 0; i < visibleTargets.length; i++) {
                if (visibleTargets[i].getBoundingClientRect().top <= readingLine + 4) currentIdx = i;
            }

            // 若已滚到页面最底部且末节在视口内，把末节视为当前所在节，避免连续按 j 反复跳同一锚点
            var nearBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 16;
            if (nearBottom) {
                var lastVisible = visibleTargets[visibleTargets.length - 1];
                if (lastVisible.getBoundingClientRect().top < window.innerHeight) {
                    currentIdx = visibleTargets.length - 1;
                }
            }

            var nextIdx = currentIdx + direction;
            if (nextIdx >= visibleTargets.length) {
                notifyShortcut("已在最后一节");
                return;
            }
            if (nextIdx < 0) {
                // 只在已读入第一节时跳回标题；对齐锚点后再次按 k 只提示。
                if (currentIdx === 0 && visibleTargets[0].getBoundingClientRect().top < cachedOcclusion - 4) {
                    nextIdx = 0;
                } else {
                    notifyShortcut("已在第一节");
                    return;
                }
            }

            var target = visibleTargets[nextIdx];
            navigateToHash("#" + target.id);
            notifyShortcut(target.textContent.trim() + "（" + (nextIdx + 1) + "/" + visibleTargets.length + "）");
        }

        var commentFocusFrame = 0;

        function jumpToComments() {
            var section = document.getElementById("comments-section");
            if (!section) return;

            navigateToHash("#comments-section");
            var previousFocus = document.activeElement;
            var destination = window.scrollY + section.getBoundingClientRect().top - cachedOcclusion;
            var deadline = window.performance.now() + 2000;
            window.cancelAnimationFrame(commentFocusFrame);

            function focusOnArrival(now) {
                var maxScroll = document.scrollingElement.scrollHeight - document.scrollingElement.clientHeight;
                var top = Math.max(0, Math.min(destination, maxScroll));
                if (Math.abs(window.scrollY - top) > 2) {
                    // 滚动若被打断，不在过时的位置抢走焦点。
                    if (now < deadline) commentFocusFrame = window.requestAnimationFrame(focusOnArrival);
                    return;
                }
                if (document.activeElement === previousFocus) {
                    var fields = section.querySelectorAll("textarea:enabled");
                    for (var i = 0; i < fields.length; i++) {
                        var field = fields[i];
                        if (field.getClientRects().length && getComputedStyle(field).visibility === "visible" &&
                            !field.closest("[inert]")) {
                            field.focus({ preventScroll: true });
                            break;
                        }
                    }
                }
                notifyShortcut("已定位到评论区");
            }

            commentFocusFrame = window.requestAnimationFrame(focusOnArrival);
        }

        var prevLinkSelector = "a.detail-pn-prev[href]";
        var nextLinkSelector = "a.detail-pn-next[href]";

        function navigateAdjacent(selector, message) {
            var link = shell.querySelector(selector);
            if (!link) return;
            notifyShortcut(message);
            window.location.assign(link.href);
        }

        function registerDetailShortcuts(shortcuts) {
            shortcuts = shortcuts || window.__myblogShortcuts;
            if (!shortcuts) return;
            var leftShortcutLabel = hasToc && hasSeries
                ? "切换左侧导航"
                : (hasSeries ? "切换" + seriesLabel : "切换本文大纲");
            var leftShortcutDesc = hasToc && hasSeries
                ? "收起或展开本文大纲与" + seriesLabel
                : (hasSeries ? "收起或展开" + seriesLabel : "收起或展开本文大纲");
            shortcuts.setPageContext({ type: "detail", detailStats: { tocCount: targetIds.length } });
            [
                {
                    id: "detail-toggle-toc", keys: ["["], displayKeys: ["["], group: "layout", order: 10,
                    label: leftShortcutLabel, description: leftShortcutDesc,
                    when: function () { return hasLeftSidebar; },
                    handler: function () { if (toggleLeftTocAction) toggleLeftTocAction(); },
                },
                {
                    id: "detail-toggle-info", keys: ["]"], displayKeys: ["]"], group: "layout", order: 20,
                    label: "切换右侧信息栏", description: "收起右栏、恢复右栏或查看信息抽屉",
                    when: function () { return shell.classList.contains("has-right"); },
                    handler: function () { if (handleRightKeyAction) handleRightKeyAction(); },
                },
                {
                    id: "detail-focus-layout", keys: ["\\"], displayKeys: ["\\"], group: "layout", order: 30,
                    label: "双栏专注模式", description: "一键收起两侧侧栏或恢复原布局",
                    when: function () {
                        return isWideDesktopViewport() &&
                            (hasLeftSidebar || shell.classList.contains("has-right"));
                    },
                    handler: toggleFocusLayout,
                },
                {
                    id: "detail-next-section", keys: ["j"], displayKeys: ["j"], group: "navigation", order: 10,
                    label: "下一节大纲标题", description: "从当前阅读位置跳到下一节",
                    when: function () { return targets.length > 0; },
                    handler: function () { jumpSection(1); },
                },
                {
                    id: "detail-prev-section", keys: ["k"], displayKeys: ["k"], group: "navigation", order: 20,
                    label: "上一节大纲标题", description: "从当前阅读位置跳到上一节",
                    when: function () { return targets.length > 0; },
                    handler: function () { jumpSection(-1); },
                },
                {
                    id: "detail-comments", keys: ["c"], displayKeys: ["c"], group: "navigation", order: 30,
                    label: "直达评论区", description: "滚动到评论区并聚焦可用的评论输入框",
                    when: function () { return Boolean(document.getElementById("comments-section")); },
                    handler: jumpToComments,
                },
                {
                    id: "detail-prev-page", keys: ["Shift+ArrowLeft"], displayKeys: ["Shift", "←"], group: "navigation", order: 40,
                    label: "上一篇", description: "在当前页面打开上一篇文章",
                    when: function () { return Boolean(shell.querySelector(prevLinkSelector)); },
                    handler: function () { navigateAdjacent(prevLinkSelector, "正在前往上一篇…"); },
                },
                {
                    id: "detail-next-page", keys: ["Shift+ArrowRight"], displayKeys: ["Shift", "→"], group: "navigation", order: 50,
                    label: "下一篇", description: "在当前页面打开下一篇文章",
                    when: function () { return Boolean(shell.querySelector(nextLinkSelector)); },
                    handler: function () { navigateAdjacent(nextLinkSelector, "正在前往下一篇…"); },
                },
            ].forEach(function (entry) {
                entry.scope = "detail";
                shortcuts.register(entry);
            });
        }

        if (window.__myblogShortcuts) {
            registerDetailShortcuts(window.__myblogShortcuts);
        } else {
            (window.__myblogShortcutsQueue = window.__myblogShortcutsQueue || []).push(registerDetailShortcuts);
            document.addEventListener("keydown", function (evt) {
                // 注册中心晚到时，旧监听不再处理方括号，避免一个按键切换两次。
                if (window.__myblogShortcuts || evt.defaultPrevented || evt.isComposing || evt.repeat ||
                    evt.metaKey || evt.ctrlKey || evt.altKey || evt.shiftKey || isEditableTarget(evt.target)) return;
                if (evt.key === "[" && toggleLeftTocAction) {
                    evt.preventDefault();
                    toggleLeftTocAction();
                } else if (evt.key === "]" && handleRightKeyAction) {
                    evt.preventDefault();
                    handleRightKeyAction();
                }
            });
        }

        // Escape 仍留给气泡/降级浮层；原生 popover 与 dialog 继续使用自身的关闭行为。
        if (handleEscapeKeyAction) {
            document.addEventListener("keydown", function (evt) {
                if (evt.key === "Escape") handleEscapeKeyAction();
            });
        }
    }

    document.addEventListener("DOMContentLoaded", initDetailToc);
})();
