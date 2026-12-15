/**
 * 全站快捷键入口。详情组件通过注册表与页面上下文接入，不另挂全局键盘监听。
 */
(function () {
    "use strict";

    const singleKeyPreference = "myblog_single_key_shortcuts";
    const hintSeenPreference = "myblog_shortcuts_hint_seen";
    const overlaySelector = "dialog[open], .cb-stage-dialog[open], .cb-lightbox[open], .cb-lightbox.is-open";
    const groups = [
        ["global", "全站通用"],
        ["layout", "视野布局"],
        ["study", "刷题答案"],
        ["navigation", "长文导航"],
    ];
    const entries = new Map();
    const pageContext = { detailStats: { tocCount: 0, collapsibleCount: 0 } };
    let singleKeyEnabled = readPreference(singleKeyPreference) !== "0";
    let toastTimer;
    let toastAnnouncement;
    let dismissHint = () => {};
    let lastHelpTrigger = null;

    function isFocusableVisible(el) {
        if (!el || !el.isConnected || el.hidden || el.disabled) return false;
        if (el.closest?.("[hidden], [inert]")) return false;
        const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
        if (style && (style.display === "none" || style.visibility === "hidden")) return false;
        return Boolean(el.getClientRects && el.getClientRects().length > 0);
    }

    function restoreHelpFocus() {
        const trigger = lastHelpTrigger;
        lastHelpTrigger = null;
        if (!trigger) return;
        const permanentEntry = document.querySelector(".footer-shortcuts-btn[data-shortcuts-open]");
        const mainContent = document.getElementById("main-content");
        const candidates = [trigger, permanentEntry, mainContent];
        for (const target of candidates) {
            if (!isFocusableVisible(target)) continue;
            try {
                target.focus({ preventScroll: true });
            } catch {
                target.focus();
            }
            return;
        }
    }

    function readPreference(key) {
        try {
            return window.localStorage.getItem(key);
        } catch {
            return null;
        }
    }

    function writePreference(key, value) {
        try {
            window.localStorage.setItem(key, value);
        } catch {
            // 禁用本地存储时，单键开关仍在当前页面生效。
        }
    }

    function helpDialog() {
        return document.getElementById("site-shortcuts-dialog");
    }

    function pageType() {
        return pageContext.type || (document.querySelector("[data-detail-shell]") ? "detail" : "general");
    }

    function isEditableTarget(target) {
        return Boolean(target && (target.isContentEditable || target.closest?.(
            "input, textarea, select, [contenteditable], [role='textbox'], .vditor"
        )));
    }

    function isFullscreen() {
        return Boolean(document.fullscreenElement || document.webkitFullscreenElement);
    }

    function isBlockingOverlayOpen() {
        return isFullscreen() || Boolean(document.querySelector(overlaySelector));
    }

    function isAvailable(entry) {
        return (entry.scope === "global" || pageType() === "detail")
            && (singleKeyEnabled || entry.allowWhenSingleKeyDisabled)
            && (!entry.when || entry.when());
    }

    function refreshHelp() {
        const dialog = helpDialog();
        if (dialog?.open) renderHelp(dialog);
    }

    function setPageContext(patch) {
        const { detailStats, ...context } = patch;
        Object.assign(pageContext, context);
        Object.assign(pageContext.detailStats, detailStats);
        refreshHelp();
    }

    function setSingleKeyEnabled(enabled) {
        singleKeyEnabled = Boolean(enabled);
        writePreference(singleKeyPreference, singleKeyEnabled ? "1" : "0");
        refreshHelp();
    }

    function notify(message) {
        const toast = document.querySelector("[data-shortcuts-toast]");
        if (!toast) return;
        window.clearTimeout(toastTimer);
        window.clearTimeout(toastAnnouncement);
        toast.hidden = false;
        toast.textContent = "";
        // 先让 live region 进入无障碍树，再更新内容，同一条反馈也能重复播报。
        toastAnnouncement = window.setTimeout(() => {
            toast.textContent = message;
            toastTimer = window.setTimeout(() => {
                toast.hidden = true;
                toast.textContent = "";
            }, 1300);
        }, 50);
    }

    function createTextElement(tag, text, className) {
        const node = document.createElement(tag);
        node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function renderHelp(dialog) {
        const active = Array.from(entries.values()).filter(isAvailable)
            .sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
        const detail = pageType() === "detail";
        const answers = singleKeyEnabled ? pageContext.detailStats.collapsibleCount : 0;
        dialog.querySelector("[data-shortcuts-context]").textContent = detail
            ? `当前位于文章详情页 · 已启用 ${active.length} 项快捷键${answers > 0 ? `（含 ${answers} 处折叠答案控制）` : ""}`
            : `当前位于全站浏览页 · 已启用 ${active.length} 项全站快捷键`;
        dialog.querySelector("[data-shortcuts-single-toggle]").checked = singleKeyEnabled;

        const body = dialog.querySelector("[data-shortcuts-body]");
        body.replaceChildren();
        const pageGroups = document.createElement("section");
        for (const [group, heading] of groups) {
            const items = active.filter((entry) => entry.group === group);
            if (!items.length) continue;
            const section = document.createElement("section");
            section.append(createTextElement(group === "global" ? "h3" : "h4", heading));
            const list = document.createElement("ul");
            list.className = "shortcuts-list";
            list.setAttribute("role", "list");
            for (const entry of items) {
                const row = document.createElement("li");
                const copy = createTextElement("div", entry.label);
                if (entry.description) {
                    copy.append(createTextElement("small", entry.description));
                }
                const keys = document.createElement("span");
                keys.className = "shortcuts-keys";
                for (const key of entry.displayKeys) keys.append(createTextElement("kbd", key));
                row.append(copy, keys);
                list.append(row);
            }
            section.append(list);
            (group === "global" ? body : pageGroups).append(section);
        }
        if (pageGroups.childElementCount) {
            pageGroups.prepend(createTextElement("h3", "本页专属"));
            body.append(pageGroups);
        }
    }

    function openHelp(triggerEl) {
        const dialog = helpDialog();
        if (typeof dialog?.showModal !== "function" || isBlockingOverlayOpen()) return;
        const activeEl = document.activeElement;
        lastHelpTrigger = (triggerEl instanceof Element)
            ? triggerEl
            : ((activeEl && activeEl !== document.body && activeEl !== document.documentElement) ? activeEl : null);
        renderHelp(dialog);
        dialog.scrollTop = 0;
        const body = dialog.querySelector("[data-shortcuts-body]");
        if (body) body.scrollTop = 0;
        dialog.showModal();
        if (body) body.scrollTop = 0;
        dismissHint();
        writePreference(hintSeenPreference, "1");
    }

    function closeHelp() {
        const dialog = helpDialog();
        if (dialog?.open) dialog.close();
    }

    function toggleHelp() {
        if (helpDialog()?.open) closeHelp();
        else openHelp();
    }

    function eventKey(evt) {
        const key = evt.key;
        if (evt.altKey || !key) return "";
        if (evt.ctrlKey || evt.metaKey) {
            return !evt.shiftKey && key.toLowerCase() === "k" ? "Mod+K" : "";
        }
        if (key === "?") return key; // 部分键盘需要 Shift 才能输入问号。
        if (evt.shiftKey) {
            if (key.toLowerCase() === "a") return "Shift+A";
            if (key === "ArrowLeft" || key === "ArrowRight") return `Shift+${key}`;
            return "";
        }
        return key.length === 1 ? key.toLowerCase() : "";
    }

    function onKeyDown(evt) {
        if (evt.defaultPrevented || evt.isComposing || evt.keyCode === 229 || isFullscreen()) return;
        const key = eventKey(evt);
        if (!key) return; // Esc 仅供速查面板展示，由浏览器和组件自行处理。

        const overlays = document.querySelectorAll(overlaySelector);
        const onlyOverlay = overlays.length === 1 ? overlays[0] : null;
        const closingHelp = key === "?" && onlyOverlay?.id === "site-shortcuts-dialog";
        const closingSearch = key === "Mod+K" && onlyOverlay?.id === "quick-search-dialog";
        if (overlays.length && !closingHelp && !closingSearch) return;

        // 搜索框默认聚焦输入框，唯有关闭它的组合键可以穿过编辑区保护。
        const target = evt.composedPath()[0] || evt.target;
        if (
            isEditableTarget(target)
            && !(closingSearch && onlyOverlay.contains(target))
            && !(closingHelp && onlyOverlay.contains(target))
        ) return;

        for (const entry of entries.values()) {
            if (!entry.keys.includes(key) || !isAvailable(entry)) continue;
            evt.preventDefault();
            if (!evt.repeat) entry.handler(evt);
            return;
        }
    }

    function initDiscoveryHint() {
        const hint = document.querySelector("[data-shortcuts-discover-hint]");
        if (!hint || !document.querySelector("[data-detail-shell]")
            || readPreference(hintSeenPreference) === "1") return;
        const desktop = window.matchMedia("(min-width: 1025px) and (hover: hover) and (pointer: fine)");
        if (!desktop.matches) return;

        let timer;
        let deadline;
        let remaining = 4800;
        dismissHint = () => {
            window.clearTimeout(timer);
            hint.hidden = true;
        };
        function resumeHint() {
            if (hint.hidden || hint.matches(":hover, :focus-within")) return;
            window.clearTimeout(timer);
            deadline = Date.now() + remaining;
            timer = window.setTimeout(dismissHint, remaining);
        }
        function pauseHint() {
            window.clearTimeout(timer);
            if (deadline) remaining = Math.max(0, deadline - Date.now());
            deadline = null;
        }
        hint.addEventListener("mouseenter", pauseHint);
        hint.addEventListener("mouseleave", resumeHint);
        hint.addEventListener("focusin", pauseHint);
        hint.addEventListener("focusout", (evt) => {
            if (!hint.contains(evt.relatedTarget)) window.setTimeout(resumeHint, 0);
        });
        hint.querySelector("[data-shortcuts-discover-close]").addEventListener("click", dismissHint);

        timer = window.setTimeout(() => {
            if (!desktop.matches || isBlockingOverlayOpen()
                || isEditableTarget(document.activeElement)) return;
            hint.hidden = false;
            writePreference(hintSeenPreference, "1");
            resumeHint();
        }, 1200);
    }

    function init() {
        const dialog = helpDialog();
        if (dialog) {
            const toggle = dialog.querySelector("[data-shortcuts-single-toggle]");
            toggle.checked = singleKeyEnabled;
            toggle.addEventListener("change", () => setSingleKeyEnabled(toggle.checked));
            dialog.querySelector("[data-shortcuts-close]").addEventListener("click", closeHelp);
            dialog.addEventListener("close", restoreHelpFocus);
            document.querySelectorAll("[data-shortcuts-open]").forEach((button) => {
                button.addEventListener("click", () => openHelp(button));
            });
        }
        initDiscoveryHint();
    }

    const api = window.__myblogShortcuts = {
        register(entry) {
            entries.set(entry.id, entry);
            refreshHelp();
        },
        unregister(id) {
            entries.delete(id);
            refreshHelp();
        },
        setPageContext,
        notify,
        openHelp,
        closeHelp,
        toggleHelp,
        isSingleKeyEnabled: () => singleKeyEnabled,
        setSingleKeyEnabled,
        isEditableTarget,
        isBlockingOverlayOpen,
    };

    api.register({
        id: "back-to-top", keys: ["t"], displayKeys: ["T"], scope: "global", group: "global",
        label: "回到顶部", order: 40,
        handler() {
            const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
            window.scrollTo({ top: 0, behavior: reducedMotion ? "instant" : "smooth" });
            notify("已回到顶部");
        },
    });
    api.register({
        id: "shortcuts-help", keys: ["?"], displayKeys: ["?"], scope: "global", group: "global",
        label: "打开或关闭快捷键指南", order: 50,
        when: () => typeof helpDialog()?.showModal === "function",
        handler: toggleHelp,
    });
    api.register({
        id: "escape", keys: ["Esc"], displayKeys: ["Esc"], scope: "global", group: "global",
        label: "退出当前弹窗或全屏", order: 60, allowWhenSingleKeyDisabled: true,
        handler() {}, // 展示条目，不参与按键调度。
    });

    document.addEventListener("keydown", onKeyDown);
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init, { once: true });
    } else {
        init();
    }
    (window.__myblogShortcutsQueue || []).splice(0).forEach((callback) => callback(api));
})();
