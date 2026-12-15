/**
 * 全站详情页系列章节连读与本地已读进度控制器 (detail-series.js)
 * 1. 按站点读写本地已读集合（localStorage: myblog:detail-read:v1:<site_id>，逗号分隔 base36，上限 4096 条不静默淘汰）；
 * 2. 写前重读、监听跨标签页 storage 事件，同步桌面左栏 / 手机抽屉 / 文末完成条三处 DOM；
 * 3. 存储禁用、坏数据或超配额时保留连读，给出清晰状态提示，不谎报已保存、不覆盖坏数据；
 * 4. 会话内排序切换（sessionStorage 按 site_id + parent_id 记忆），翻转实际 DOM 顺序但不改固定篇号与上下篇跳转；
 * 5. 原地内联二次确认清空当前系列 N 篇进度（禁止 window.confirm）、触底轻提示与当前篇居中 scrollTop 对齐（禁止 scrollIntoView）。
 */
(function () {
    "use strict";

    var MAX_STORED_IDS = 4096;
    var BASE36_RE = /^[0-9a-z]+$/;

    function parsePositiveInt(raw) {
        if (raw === null || raw === undefined || raw === "") return null;
        var n = Number(raw);
        if (!Number.isSafeInteger(n) || n <= 0) return null;
        return n;
    }

    function parseReadPayload(raw) {
        if (raw === null || raw === undefined || raw === "") {
            return { ok: true, ids: new Set() };
        }
        if (typeof raw !== "string") {
            return { ok: false, reason: "corrupt", ids: new Set() };
        }
        var parts = raw.split(",");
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
        return { ok: true, ids: ids };
    }

    function serializeReadIds(idsSet) {
        var sorted = Array.from(idsSet).sort(function (a, b) {
            return a - b;
        });
        return sorted.map(function (n) {
            return n.toString(36);
        }).join(",");
    }

    function getErrorMessage(reason) {
        if (reason === "unavailable") {
            return "当前浏览器禁止本地存储，已读进度无法保存（连读导航不受影响）。";
        }
        if (reason === "corrupt") {
            return "本地已读记录格式异常，为避免误清暂未覆盖；清理站点本地存储后可恢复保存。";
        }
        if (reason === "limit") {
            return "本地已读记录已达 4,096 篇上限，请先清空部分系列进度后再标记。";
        }
        if (reason === "quota") {
            return "浏览器本地存储空间不足，本次进度未能保存。";
        }
        return "";
    }

    function initDetailSeries() {
        var shell = document.querySelector("[data-detail-shell].has-series");
        if (!shell) return;

        var siteId = parsePositiveInt(shell.getAttribute("data-series-site-id"));
        var parentId = parsePositiveInt(shell.getAttribute("data-series-parent-id"));
        var currentPageId = parsePositiveInt(shell.getAttribute("data-series-page-id"));
        var total = parsePositiveInt(shell.getAttribute("data-series-total"));
        if (!siteId || !parentId || !currentPageId || !total) return;

        var allowReverse = shell.getAttribute("data-series-allow-reverse") !== "0";
        var orderMode = shell.getAttribute("data-series-order-mode") === "official" ? "official" : "legacy";
        var ORDER_LABELS = orderMode === "official"
            ? {
                asc: "目录正序",
                desc: "目录逆序",
                ascHint: "当前按目录正序排序，点击切换为目录逆序",
                descHint: "当前按目录逆序排序，点击切换为目录正序",
                ascAnnounce: "已切换为目录正序排序",
                descAnnounce: "已切换为目录逆序排序",
            }
            : {
                asc: "首篇优先",
                desc: "最新优先",
                ascHint: "当前按首篇优先排序，点击切换为最新优先",
                descHint: "当前按最新优先排序，点击切换为首篇优先",
                ascAnnounce: "已切换为首篇优先排序",
                descAnnounce: "已切换为最新优先排序",
            };

        var READ_STORAGE_KEY = "myblog:detail-read:v1:" + siteId;
        var ORDER_SESSION_KEY = "myblog:detail-series-order:v1:" + siteId + ":" + parentId;

        var liveRegion = shell.querySelector("[data-detail-live-region]");
        var interactivePanels = Array.prototype.slice.call(
            shell.querySelectorAll('[data-series-panel]:not([data-series-variant="nojs"])')
        );
        var allLists = Array.prototype.slice.call(shell.querySelectorAll("[data-series-list]"));
        var interactiveLists = interactivePanels
            .map(function (panel) { return panel.querySelector("[data-series-list]"); })
            .filter(Boolean);
        var sortButtons = Array.prototype.slice.call(shell.querySelectorAll("[data-series-sort-btn]"));
        var progressRows = Array.prototype.slice.call(shell.querySelectorAll("[data-series-progress-row]"));
        var progressBars = Array.prototype.slice.call(shell.querySelectorAll("[data-series-progressbar]"));
        var progressTexts = Array.prototype.slice.call(shell.querySelectorAll("[data-series-progress-text]"));

        var completionEl = document.getElementById("detail-series-completion");
        var completionCountEl = completionEl ? completionEl.querySelector("[data-series-completion-count]") : null;
        var actionsDefaultEl = completionEl ? completionEl.querySelector("[data-series-actions-default]") : null;
        var toggleReadBtn = completionEl ? completionEl.querySelector("[data-series-toggle-read]") : null;
        var toggleReadLabel = completionEl ? completionEl.querySelector("[data-series-toggle-label]") : null;
        var clearTriggerBtn = completionEl ? completionEl.querySelector("[data-series-clear-trigger]") : null;
        var clearConfirmBox = completionEl ? completionEl.querySelector("[data-series-clear-confirm]") : null;
        var clearConfirmYesBtn = completionEl ? completionEl.querySelector("[data-series-clear-confirm-yes]") : null;
        var clearConfirmCancelBtn = completionEl ? completionEl.querySelector("[data-series-clear-confirm-cancel]") : null;
        var nudgeEl = completionEl ? completionEl.querySelector("[data-series-nudge]") : null;
        var storageNoteEl = completionEl ? completionEl.querySelector("[data-series-storage-note]") : null;

        // 收集当前系列全部 page_id（按正序）
        var seriesPageIds = [];
        var seenIds = new Set();
        var seedList = interactiveLists[0] || allLists[0];
        if (seedList) {
            Array.prototype.slice.call(seedList.querySelectorAll("[data-series-item]")).forEach(function (li) {
                var pid = parsePositiveInt(li.getAttribute("data-page-id"));
                if (pid && !seenIds.has(pid)) {
                    seenIds.add(pid);
                    seriesPageIds.push(pid);
                }
            });
        }
        var seriesTotal = seriesPageIds.length || total;

        var state = {
            storageOk: true,
            readAvailable: true,
            errorReason: "",
            readIds: new Set(),
            order: "asc",
            confirmingClear: false,
            hasUserScrolled: false,
            completionInView: false,
        };

        function announce(message) {
            if (!liveRegion || !message) return;
            liveRegion.textContent = "";
            window.requestAnimationFrame(function () {
                liveRegion.textContent = message;
            });
        }

        function readStore() {
            var raw;
            try {
                if (!window.localStorage) {
                    return { ok: false, reason: "unavailable", ids: new Set() };
                }
                raw = window.localStorage.getItem(READ_STORAGE_KEY);
            } catch (_e) {
                return { ok: false, reason: "unavailable", ids: new Set() };
            }
            return parseReadPayload(raw);
        }

        function writeStore(nextIds) {
            try {
                if (!window.localStorage) {
                    return { ok: false, reason: "unavailable" };
                }
                if (nextIds.size === 0) {
                    window.localStorage.removeItem(READ_STORAGE_KEY);
                } else {
                    window.localStorage.setItem(READ_STORAGE_KEY, serializeReadIds(nextIds));
                }
                return { ok: true, reason: "" };
            } catch (err) {
                var isQuota = Boolean(
                    err &&
                    (err.name === "QuotaExceededError" ||
                     err.name === "NS_ERROR_DOM_QUOTA_REACHED" ||
                     err.code === 22 ||
                     err.code === 1014)
                );
                return { ok: false, reason: isQuota ? "quota" : "unavailable" };
            }
        }

        function setStorageNote(reason) {
            if (!storageNoteEl) return;
            var text = getErrorMessage(reason);
            if (text) {
                storageNoteEl.textContent = text;
                storageNoteEl.hidden = false;
            } else {
                storageNoteEl.textContent = "";
                storageNoteEl.hidden = true;
            }
        }

        function syncNudge() {
            if (!nudgeEl) return;
            var isCurrentRead = state.readIds.has(currentPageId);
            var shouldShow = Boolean(
                state.storageOk &&
                !state.errorReason &&
                !isCurrentRead &&
                state.hasUserScrolled &&
                state.completionInView
            );
            nudgeEl.classList.toggle("is-visible", shouldShow);
        }

        function countReadInSeries(idsSet) {
            var count = 0;
            for (var i = 0; i < seriesPageIds.length; i++) {
                if (idsSet.has(seriesPageIds[i])) count++;
            }
            return count;
        }

        function closeClearConfirm(focusTarget) {
            if (!state.confirmingClear) return;
            state.confirmingClear = false;
            if (clearConfirmBox) clearConfirmBox.hidden = true;
            if (actionsDefaultEl) actionsDefaultEl.hidden = false;
            if (focusTarget && !focusTarget.hidden) {
                focusTarget.focus({ preventScroll: true });
            }
        }

        function syncReadUi() {
            var readInSeries = countReadInSeries(state.readIds);
            var isCurrentRead = state.readIds.has(currentPageId);
            var progressLabel = state.readAvailable
                ? "本系列已读 " + readInSeries + "/" + seriesTotal + " 篇"
                : "本地进度不可用";

            allLists.forEach(function (listEl) {
                Array.prototype.slice.call(listEl.querySelectorAll("[data-series-item]")).forEach(function (li) {
                    var pid = parsePositiveInt(li.getAttribute("data-page-id"));
                    var isRead = Boolean(state.readAvailable && pid && state.readIds.has(pid));
                    li.classList.toggle("is-read", isRead);
                    var mark = li.querySelector("[data-series-read-mark]");
                    if (mark) {
                        mark.hidden = !isRead;
                    }
                });
            });

            progressRows.forEach(function (row) {
                row.hidden = false;
            });

            progressBars.forEach(function (bar) {
                bar.max = seriesTotal;
                if (state.readAvailable) {
                    bar.hidden = false;
                    bar.value = readInSeries;
                } else {
                    bar.hidden = true;
                    bar.value = 0;
                }
                bar.setAttribute("aria-valuetext", progressLabel);
            });

            progressTexts.forEach(function (el) {
                el.textContent = progressLabel;
            });

            if (completionCountEl) {
                completionCountEl.textContent = progressLabel;
            }

            if (toggleReadBtn) {
                var activeRead = state.readAvailable && isCurrentRead;
                toggleReadBtn.classList.toggle("is-read", activeRead);
                toggleReadBtn.setAttribute("aria-pressed", activeRead ? "true" : "false");
            }

            if (toggleReadLabel) {
                toggleReadLabel.textContent = (state.readAvailable && isCurrentRead)
                    ? "已读（取消标记）"
                    : "标记本篇已读";
            }

            if (clearTriggerBtn) {
                clearTriggerBtn.hidden = !state.readAvailable || readInSeries === 0 || !state.storageOk;
            }

            if ((!state.readAvailable || readInSeries === 0) && state.confirmingClear) {
                closeClearConfirm(toggleReadBtn);
            }

            setStorageNote(state.errorReason);
            syncNudge();
        }

        function refreshFromStore() {
            var res = readStore();
            state.storageOk = res.ok;
            state.readAvailable = res.ok;
            state.errorReason = res.ok ? "" : res.reason;
            state.readIds = res.ok ? res.ids : new Set();
            syncReadUi();
        }

        function mutateReadStore(mutator, successAnnouncement) {
            var latest = readStore();
            if (!latest.ok) {
                state.storageOk = false;
                state.readAvailable = false;
                state.errorReason = latest.reason;
                state.readIds = new Set();
                syncReadUi();
                announce(getErrorMessage(latest.reason));
                return false;
            }

            var nextIds = new Set(latest.ids);
            var outcome = mutator(nextIds);
            if (outcome && outcome.error) {
                state.storageOk = true;
                state.readAvailable = true;
                state.errorReason = outcome.error;
                state.readIds = latest.ids;
                syncReadUi();
                announce(getErrorMessage(outcome.error));
                return false;
            }

            var writeRes = writeStore(nextIds);
            if (!writeRes.ok) {
                // 写失败不谎报已保存：保持写前真实状态并提示
                state.storageOk = writeRes.reason !== "unavailable";
                state.readAvailable = true;
                state.errorReason = writeRes.reason;
                state.readIds = latest.ids;
                syncReadUi();
                announce(getErrorMessage(writeRes.reason));
                return false;
            }

            state.storageOk = true;
            state.readAvailable = true;
            state.errorReason = "";
            state.readIds = nextIds;
            syncReadUi();
            if (successAnnouncement) {
                announce(successAnnouncement(nextIds));
            }
            return true;
        }

        // 当前篇居中对齐：仅通过直接设置滚动容器 scrollTop 完成，严禁使用 scrollIntoView
        function centerCurrentInContainer(scrollContainer) {
            if (!scrollContainer) return;
            if (scrollContainer.clientHeight <= 0 || scrollContainer.scrollHeight <= scrollContainer.clientHeight) {
                return;
            }
            var panel = scrollContainer.querySelector("[data-series-panel]");
            if (!panel) return;
            var tabPanel = panel.closest("[data-left-panel]");
            if (tabPanel && tabPanel.hidden) return;
            var currentItem = panel.querySelector("[data-series-item].is-current");
            if (!currentItem) return;
            var boxRect = scrollContainer.getBoundingClientRect();
            var itemRect = currentItem.getBoundingClientRect();
            if (boxRect.height <= 0 || itemRect.height <= 0) return;
            var offsetInScroll = (itemRect.top - boxRect.top) + scrollContainer.scrollTop;
            var targetTop = offsetInScroll - (scrollContainer.clientHeight - itemRect.height) / 2;
            var maxTop = Math.max(0, scrollContainer.scrollHeight - scrollContainer.clientHeight);
            scrollContainer.scrollTop = Math.max(0, Math.min(maxTop, Math.round(targetTop)));
        }

        function centerAllVisibleSeriesContainers() {
            interactivePanels.forEach(function (panel) {
                var scrollBox = panel.closest(".detail-toc-scroll");
                if (scrollBox) {
                    centerCurrentInContainer(scrollBox);
                }
            });
        }

        // 排序切换（会话内按 site_id + parent_id 记忆，翻转真实 DOM 顺序，不改固定篇号与上下篇）
        function readSavedOrder() {
            try {
                var saved = window.sessionStorage ? window.sessionStorage.getItem(ORDER_SESSION_KEY) : null;
                return saved === "desc" ? "desc" : "asc";
            } catch (_e) {
                return "asc";
            }
        }

        function saveOrder(order) {
            try {
                if (window.sessionStorage) {
                    window.sessionStorage.setItem(ORDER_SESSION_KEY, order);
                }
            } catch (_e) {}
        }

        function applyOrder(order, persist) {
            var normalized = (allowReverse && order === "desc") ? "desc" : "asc";
            state.order = normalized;
            var isDesc = normalized === "desc";

            interactiveLists.forEach(function (listEl) {
                var items = Array.prototype.slice.call(listEl.querySelectorAll(":scope > [data-series-item]"));
                items.sort(function (a, b) {
                    var posA = parsePositiveInt(a.getAttribute("data-position")) || 0;
                    var posB = parsePositiveInt(b.getAttribute("data-position")) || 0;
                    return isDesc ? posB - posA : posA - posB;
                });
                var frag = document.createDocumentFragment();
                items.forEach(function (item) {
                    frag.appendChild(item);
                });
                listEl.appendChild(frag);
                listEl.reversed = isDesc;
            });

            var labelText = isDesc ? ORDER_LABELS.desc : ORDER_LABELS.asc;
            var hintText = isDesc ? ORDER_LABELS.descHint : ORDER_LABELS.ascHint;

            sortButtons.forEach(function (btn) {
                btn.setAttribute("aria-pressed", isDesc ? "true" : "false");
                btn.setAttribute("title", hintText);
                btn.setAttribute("aria-label", hintText);
                var span = btn.querySelector("[data-series-sort-label]");
                if (span) span.textContent = labelText;
            });

            if (persist && allowReverse) {
                saveOrder(normalized);
            }
        }

        if (allowReverse) {
            sortButtons.forEach(function (btn) {
                btn.addEventListener("click", function () {
                    var nextOrder = state.order === "asc" ? "desc" : "asc";
                    applyOrder(nextOrder, true);
                    centerAllVisibleSeriesContainers();
                    announce(nextOrder === "desc" ? ORDER_LABELS.descAnnounce : ORDER_LABELS.ascAnnounce);
                });
            });
        }

        // 文末标记/取消本篇已读
        if (toggleReadBtn) {
            toggleReadBtn.addEventListener("click", function () {
                mutateReadStore(function (nextIds) {
                    if (nextIds.has(currentPageId)) {
                        nextIds.delete(currentPageId);
                        return { action: "removed" };
                    }
                    if (nextIds.size >= MAX_STORED_IDS) {
                        return { error: "limit" };
                    }
                    nextIds.add(currentPageId);
                    return { action: "added" };
                }, function (nextIds) {
                    var readCount = countReadInSeries(nextIds);
                    return nextIds.has(currentPageId)
                        ? "已标记本篇已读，本系列已读 " + readCount + "/" + seriesTotal + " 篇"
                        : "已取消本篇已读标记，本系列已读 " + readCount + "/" + seriesTotal + " 篇";
                });
            });
        }

        // 原地内联二次确认清空当前系列这 N 篇（绝不使用 window.confirm）
        var blurCloseTimer = null;
        var pointerInsideConfirm = false;

        function cancelBlurClose() {
            if (blurCloseTimer) {
                clearTimeout(blurCloseTimer);
                blurCloseTimer = null;
            }
        }

        if (clearTriggerBtn && clearConfirmBox && actionsDefaultEl) {
            clearTriggerBtn.addEventListener("click", function () {
                cancelBlurClose();
                state.confirmingClear = true;
                actionsDefaultEl.hidden = true;
                clearConfirmBox.hidden = false;
                if (clearConfirmCancelBtn) {
                    clearConfirmCancelBtn.focus({ preventScroll: true });
                }
            });
        }

        if (clearConfirmCancelBtn) {
            clearConfirmCancelBtn.addEventListener("click", function () {
                cancelBlurClose();
                closeClearConfirm(clearTriggerBtn);
            });
        }

        if (clearConfirmYesBtn) {
            clearConfirmYesBtn.addEventListener("click", function () {
                cancelBlurClose();
                var ok = mutateReadStore(function (nextIds) {
                    for (var i = 0; i < seriesPageIds.length; i++) {
                        nextIds.delete(seriesPageIds[i]);
                    }
                    return { action: "cleared" };
                }, function () {
                    return "已清空当前 " + seriesTotal + " 篇的本地阅读进度";
                });
                if (ok) {
                    closeClearConfirm(toggleReadBtn);
                } else {
                    closeClearConfirm(clearTriggerBtn && !clearTriggerBtn.hidden ? clearTriggerBtn : toggleReadBtn);
                }
            });
        }

        if (clearConfirmBox) {
            clearConfirmBox.addEventListener("pointerdown", function () {
                // 兼容点击按钮不自动聚焦的浏览器，避免按下与抬起之间误触发失焦关闭
                pointerInsideConfirm = true;
                cancelBlurClose();
            });

            document.addEventListener("pointerup", function () {
                if (!pointerInsideConfirm) return;
                pointerInsideConfirm = false;
            });

            document.addEventListener("pointercancel", function () {
                pointerInsideConfirm = false;
            });

            clearConfirmBox.addEventListener("keydown", function (evt) {
                if (evt.key === "Escape") {
                    evt.preventDefault();
                    evt.stopPropagation();
                    cancelBlurClose();
                    closeClearConfirm(clearTriggerBtn);
                }
            });

            clearConfirmBox.addEventListener("focusout", function (evt) {
                if (!state.confirmingClear || pointerInsideConfirm) return;
                var nextTarget = evt.relatedTarget;
                if (nextTarget && clearConfirmBox.contains(nextTarget)) {
                    return;
                }
                cancelBlurClose();
                blurCloseTimer = setTimeout(function () {
                    blurCloseTimer = null;
                    if (
                        state.confirmingClear &&
                        !pointerInsideConfirm &&
                        !clearConfirmBox.contains(document.activeElement)
                    ) {
                        closeClearConfirm(null);
                    }
                }, 0);
            });
        }

        // 触底轻提示：经过实际滚动且完成条进入视口时淡入
        function checkScrollProgress() {
            if (!state.hasUserScrolled && window.scrollY > 40) {
                state.hasUserScrolled = true;
                syncNudge();
            }
        }
        window.addEventListener("scroll", checkScrollProgress, { passive: true });

        if (completionEl && "IntersectionObserver" in window) {
            var observer = new window.IntersectionObserver(function (entries) {
                for (var i = 0; i < entries.length; i++) {
                    state.completionInView = Boolean(entries[i].isIntersecting);
                }
                syncNudge();
            }, { threshold: 0.35 });
            observer.observe(completionEl);
        }

        // 监听左栏 Tab 切换 / 抽屉打开 / 左栏展开事件，居中对齐当前篇
        shell.addEventListener("myblog:detail-left-panel-visible", function (evt) {
            var detail = evt && evt.detail;
            if (!detail || detail.panel !== "series") return;
            centerCurrentInContainer(detail.container);
        });

        // 跨标签页同步
        window.addEventListener("storage", function (evt) {
            if (evt.storageArea !== window.localStorage) return;
            if (evt.key !== null && evt.key !== READ_STORAGE_KEY) return;
            refreshFromStore();
        });

        // 初始化：允许客户端反转时恢复会话排序，否则固定使用服务端正式目录顺序 -> 读取进度并同步三处 DOM -> 居中对齐当前篇
        if (allowReverse) {
            applyOrder(readSavedOrder(), false);
        } else {
            state.order = "asc";
        }
        refreshFromStore();
        window.requestAnimationFrame(centerAllVisibleSeriesContainers);
    }

    document.addEventListener("DOMContentLoaded", initDetailSeries);
})();
