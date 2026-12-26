/**
 * 交互 HTML 沙盒块交互控制 (interactive-html.js)
 *
 * 职责与安全边界：
 * 1. 全站默认折叠、按需挂载：初始化时仅从受信任阅读态 iframe 读取一次
 *    `data-cb-ih-srcdoc`（兼容回退 `srcdoc`）存入闭包 `trustedDoc` 并移除 DOM 属性；
 *    所有挂载前均核验固定 `sandbox="allow-scripts"` 与 `referrerpolicy="no-referrer"`；
 * 2. 多实例 3D 资源生命周期管理：页面级 LRU 并发上限 `MAX_ACTIVE_INLINE = 2`，
 *    收起或被回收时主动卸载 iframe（移除 `srcdoc` 并跳转 `about:blank`）释放 WebGL/动画；
 * 3. 内嵌与原生 <dialog> 放大态严格互斥（绝不双跑 3D）：放大前卸载内嵌帧、关闭时
 *    立即卸载弹窗帧并按 `<details>.open` 状态决定是否恢复内嵌帧；弹窗内切换视图
 *    模式只切显隐，绝不重载运行中的弹窗帧；
 * 4. 不建立跨框 postMessage 通道，只读源码严格纯文本渲染（零 innerHTML 注入）。
 */

(function () {
    "use strict";

    var SPLIT_MEDIA_QUERY = "(min-width: 960px)";
    var REQUIRED_SANDBOX = "allow-scripts";
    var REQUIRED_REFERRER_POLICY = "no-referrer";
    var MAX_ACTIVE_INLINE = 2;
    var instanceCounter = 0;
    var activeInlineControllers = [];

    function isPointerOutsideDialog(event, dialog) {
        var rect = dialog.getBoundingClientRect();
        return (
            event.clientX < rect.left ||
            event.clientX > rect.right ||
            event.clientY < rect.top ||
            event.clientY > rect.bottom
        );
    }

    function copyTextInsideContainer(text, container) {
        if (navigator.clipboard && window.isSecureContext && typeof navigator.clipboard.writeText === "function") {
            return navigator.clipboard.writeText(text).then(
                function () {
                    return true;
                },
                function () {
                    return copyTextWithExecCommand(text, container);
                }
            );
        }
        return Promise.resolve(copyTextWithExecCommand(text, container));
    }

    function copyTextWithExecCommand(text, container) {
        var host = container || document.body;
        if (!host) return false;
        var textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.setAttribute("readonly", "");
        textarea.className = "cb-ih-copy-helper";
        host.appendChild(textarea);
        textarea.focus();
        textarea.select();
        var ok = false;
        try {
            ok = document.execCommand("copy");
        } catch (_err) {
            ok = false;
        }
        textarea.remove();
        return ok;
    }

    function computeByteLength(text) {
        if (typeof TextEncoder === "function") {
            return new TextEncoder().encode(text).length;
        }
        if (typeof Blob === "function") {
            return new Blob([text]).size;
        }
        return text.length;
    }

    function hasLockedIframeAttributes(frame) {
        return (
            frame instanceof HTMLIFrameElement &&
            frame.getAttribute("sandbox") === REQUIRED_SANDBOX &&
            frame.getAttribute("referrerpolicy") === REQUIRED_REFERRER_POLICY
        );
    }

    function mountFrame(frame, doc) {
        if (!hasLockedIframeAttributes(frame)) {
            return false;
        }
        if (typeof doc !== "string" || doc.length === 0) {
            return false;
        }
        frame.removeAttribute("src");
        frame.srcdoc = doc;
        return true;
    }

    function unmountFrame(frame) {
        if (!(frame instanceof HTMLIFrameElement)) {
            return;
        }
        frame.removeAttribute("srcdoc");
        frame.src = "about:blank";
    }

    function removeActiveInline(controller) {
        var idx = activeInlineControllers.indexOf(controller);
        if (idx !== -1) {
            activeInlineControllers.splice(idx, 1);
        }
    }

    function registerActiveInline(controller) {
        removeActiveInline(controller);
        activeInlineControllers.push(controller);

        var evictedTitles = [];
        while (activeInlineControllers.length > MAX_ACTIVE_INLINE) {
            var oldest = activeInlineControllers.shift();
            if (oldest && oldest !== controller) {
                oldest.collapseAndRelease();
                if (oldest.title) {
                    evictedTitles.push(oldest.title);
                }
            }
        }
        return evictedTitles;
    }

    function bindInteractiveHtmlBlock(block) {
        if (!block || block.getAttribute("data-cb-ih-bound") === "1") {
            return;
        }

        var details = block.querySelector("[data-cb-ih-details]");
        var openBtn = block.querySelector("[data-cb-ih-open]");
        var inlineFrame = block.querySelector("[data-cb-ih-inline-frame]");
        var inlineStatusEl = block.querySelector("[data-cb-ih-inline-status]");
        var titleEl = block.querySelector(".cb-ih-title");
        var dialog = block.querySelector("[data-cb-ih-dialog]");
        var modalFrame = dialog ? dialog.querySelector("[data-cb-ih-modal-frame]") : null;
        var dialogTitle = dialog ? dialog.querySelector("[data-cb-ih-dialog-title]") : null;
        var statusEl = dialog ? dialog.querySelector("[data-cb-ih-status]") : null;
        var previewPane = dialog ? dialog.querySelector("[data-cb-ih-preview-pane]") : null;

        if (!openBtn || !(inlineFrame instanceof HTMLIFrameElement) || !(dialog instanceof HTMLDialogElement) || !modalFrame || !previewPane) {
            return;
        }

        block.setAttribute("data-cb-ih-bound", "1");
        instanceCounter += 1;
        var hasDetails = details instanceof HTMLDetailsElement;
        var blockTitle = (titleEl && titleEl.textContent ? titleEl.textContent.trim() : "") || "交互 HTML 演示";

        // 为多实例页面动态绑定唯一 aria-labelledby，避免模板写死重复 id
        if (dialogTitle) {
            if (!dialogTitle.id) {
                dialogTitle.id = "cb-ih-dialog-title-" + String(instanceCounter);
            }
            dialog.setAttribute("aria-labelledby", dialogTitle.id);
            dialog.removeAttribute("aria-label");
        }

        var hasSource = block.getAttribute("data-cb-ih-has-source") === "1";
        var layoutSwitch = hasSource ? dialog.querySelector("[data-cb-ih-layout-switch]") : null;
        var modeBtns = layoutSwitch ? Array.prototype.slice.call(layoutSwitch.querySelectorAll("[data-cb-ih-mode]")) : [];
        var modeSplitBtn = layoutSwitch ? layoutSwitch.querySelector('[data-cb-ih-mode="split"]') : null;
        var sourcePane = hasSource ? dialog.querySelector("[data-cb-ih-source-pane]") : null;
        var sourceScroll = sourcePane ? sourcePane.querySelector("[data-cb-ih-source-scroll]") : null;
        var sourcePre = sourcePane ? sourcePane.querySelector("[data-cb-ih-source-pre]") : null;
        var sourceCodeEl = sourcePane ? sourcePane.querySelector("[data-cb-ih-source-code]") : null;
        var sourceTable = sourcePane ? sourcePane.querySelector("[data-cb-ih-source-table]") : null;
        var sourceTbody = sourcePane ? sourcePane.querySelector("[data-cb-ih-source-tbody]") : null;
        var sourceLinesEl = sourcePane ? sourcePane.querySelector("[data-cb-ih-source-lines]") : null;
        var sourceSizeEl = sourcePane ? sourcePane.querySelector("[data-cb-ih-source-size]") : null;
        var wrapBtn = sourcePane ? sourcePane.querySelector("[data-cb-ih-wrap]") : null;
        var copyBtn = sourcePane ? sourcePane.querySelector("[data-cb-ih-copy]") : null;
        var copyLabel = copyBtn ? copyBtn.querySelector("[data-cb-ih-copy-label]") : null;

        var rawSource = sourceCodeEl ? sourceCodeEl.textContent : "";
        var sourceTableRendered = false;
        var inlineMounted = false;
        var modalMounted = false;
        var savedScrollY = 0;
        var lastInvoker = null;
        var copyTimer = null;
        var preferredMode = "preview";
        var lastEffectiveMode = "preview";
        var splitMedia = typeof window.matchMedia === "function" ? window.matchMedia(SPLIT_MEDIA_QUERY) : null;

        // 仅在初始化时从受信任内嵌 iframe 提取一次文档并移出 DOM 属性，避免大文本常驻属性节点
        var trustedDoc = "";
        if (hasLockedIframeAttributes(inlineFrame)) {
            var deferredDoc = inlineFrame.getAttribute("data-cb-ih-srcdoc");
            if (typeof deferredDoc === "string" && deferredDoc.length > 0) {
                trustedDoc = deferredDoc;
            } else {
                var legacyDoc = inlineFrame.getAttribute("srcdoc");
                if (typeof legacyDoc === "string" && legacyDoc.length > 0) {
                    trustedDoc = legacyDoc;
                }
            }
        }
        inlineFrame.removeAttribute("data-cb-ih-srcdoc");
        if (inlineFrame.hasAttribute("srcdoc")) {
            if (hasDetails && !details.open) {
                unmountFrame(inlineFrame);
            } else {
                inlineMounted = true;
            }
        }

        var controller = {
            title: blockTitle,
            collapseAndRelease: collapseAndRelease
        };

        function mountInline() {
            if (dialog.open) {
                return false;
            }
            if (inlineMounted) {
                return true;
            }
            if (mountFrame(inlineFrame, trustedDoc)) {
                inlineMounted = true;
                return true;
            }
            return false;
        }

        function unmountInline() {
            if (inlineMounted || inlineFrame.hasAttribute("srcdoc")) {
                unmountFrame(inlineFrame);
                inlineMounted = false;
            }
            removeActiveInline(controller);
        }

        function unmountModal() {
            if (modalMounted || modalFrame.hasAttribute("srcdoc")) {
                unmountFrame(modalFrame);
                modalMounted = false;
            }
        }

        function activateInline() {
            if (dialog.open) {
                return;
            }
            if (!mountInline()) {
                return;
            }
            var evictedTitles = registerActiveInline(controller);
            if (evictedTitles.length > 0 && inlineStatusEl) {
                inlineStatusEl.textContent = "已自动收起较早展开的「" + evictedTitles.join("」「") + "」以释放 3D 资源";
            }
        }

        function collapseAndRelease() {
            unmountInline();
            if (hasDetails && details.open) {
                details.open = false;
            }
        }

        function isWideViewport() {
            if (splitMedia) {
                return splitMedia.matches;
            }
            return window.innerWidth >= 960;
        }

        function ensureSourceRendered() {
            if (!hasSource || sourceTableRendered || !sourceTable || !sourceTbody) {
                return;
            }
            sourceTableRendered = true;

            var normalized = rawSource.replace(/\r\n?/g, "\n");
            var lines = normalized.split("\n");
            var bytes = computeByteLength(rawSource);

            if (sourceLinesEl) {
                sourceLinesEl.textContent = String(lines.length) + " 行";
            }
            if (sourceSizeEl) {
                sourceSizeEl.textContent = " · " + (bytes / 1024).toFixed(1) + " KB";
            }

            var fragment = document.createDocumentFragment();
            for (var i = 0; i < lines.length; i += 1) {
                var tr = document.createElement("tr");
                var tdNum = document.createElement("td");
                tdNum.className = "cb-ih-source-ln";
                tdNum.setAttribute("aria-hidden", "true");
                tdNum.textContent = String(i + 1);

                var tdCode = document.createElement("td");
                tdCode.className = "cb-ih-source-cell";
                tdCode.textContent = lines[i].length > 0 ? lines[i] : " ";

                tr.appendChild(tdNum);
                tr.appendChild(tdCode);
                fragment.appendChild(tr);
            }

            sourceTbody.appendChild(fragment);
            sourceTable.hidden = false;
            if (sourcePre) {
                sourcePre.hidden = true;
            }
        }

        function getEffectiveMode() {
            if (!hasSource) {
                return "preview";
            }
            if (preferredMode === "split" && !isWideViewport()) {
                return "preview";
            }
            return preferredMode;
        }

        function applyLayoutMode(options) {
            if (!hasSource || !sourcePane) {
                dialog.setAttribute("data-layout", "preview");
                previewPane.hidden = false;
                return;
            }

            var opts = options || {};
            var wide = isWideViewport();
            if (modeSplitBtn) {
                modeSplitBtn.hidden = !wide;
            }

            var effectiveMode = getEffectiveMode();
            var modeChanged = effectiveMode !== lastEffectiveMode;
            lastEffectiveMode = effectiveMode;

            dialog.setAttribute("data-layout", effectiveMode);
            sourcePane.hidden = effectiveMode === "preview";
            previewPane.hidden = effectiveMode === "source";

            if (effectiveMode !== "preview") {
                ensureSourceRendered();
            }

            var activeBtn = null;
            for (var i = 0; i < modeBtns.length; i += 1) {
                var btn = modeBtns[i];
                var isActive = !btn.hidden && btn.getAttribute("data-cb-ih-mode") === effectiveMode;
                btn.setAttribute("aria-checked", String(isActive));
                btn.tabIndex = isActive ? 0 : -1;
                if (isActive) {
                    activeBtn = btn;
                }
            }

            // 桌面并排缩窄隐藏「并排」按钮时，把焦点平滑交接给当前激活项
            if (!wide && modeSplitBtn && document.activeElement === modeSplitBtn && activeBtn) {
                activeBtn.focus();
            } else if (opts.moveFocus && activeBtn) {
                activeBtn.focus();
            }

            if (opts.announce && modeChanged && dialog.open && statusEl) {
                var labels = {
                    preview: "已切换到效果视图",
                    source: "已切换到源码视图",
                    split: "已切换到左码右效果并排视图"
                };
                statusEl.textContent = (!wide && preferredMode === "split")
                    ? "视口较窄，已自动回退为效果视图"
                    : (labels[effectiveMode] || "");
            }
        }

        function selectLayoutMode(mode, moveFocus) {
            if (!hasSource) return;
            if (mode !== "preview" && mode !== "source" && mode !== "split") return;
            if (mode === "split" && !isWideViewport()) return;
            preferredMode = mode;
            applyLayoutMode({ moveFocus: Boolean(moveFocus), announce: true });
        }

        if (hasSource && layoutSwitch) {
            for (var b = 0; b < modeBtns.length; b += 1) {
                (function (btn) {
                    btn.addEventListener("click", function () {
                        selectLayoutMode(btn.getAttribute("data-cb-ih-mode"), false);
                    });
                })(modeBtns[b]);
            }

            layoutSwitch.addEventListener("keydown", function (event) {
                var visibleBtns = modeBtns.filter(function (btn) {
                    return !btn.hidden;
                });
                if (!visibleBtns.length) return;

                var currentIdx = -1;
                for (var idx = 0; idx < visibleBtns.length; idx += 1) {
                    if (visibleBtns[idx].getAttribute("aria-checked") === "true") {
                        currentIdx = idx;
                        break;
                    }
                }

                var nextIdx = -1;
                if (event.key === "ArrowRight" || event.key === "ArrowDown") {
                    nextIdx = (currentIdx + 1 + visibleBtns.length) % visibleBtns.length;
                } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
                    nextIdx = (currentIdx - 1 + visibleBtns.length) % visibleBtns.length;
                } else if (event.key === "Home") {
                    nextIdx = 0;
                } else if (event.key === "End") {
                    nextIdx = visibleBtns.length - 1;
                }

                if (nextIdx !== -1) {
                    event.preventDefault();
                    selectLayoutMode(visibleBtns[nextIdx].getAttribute("data-cb-ih-mode"), true);
                }
            });

            var onViewportChange = function () {
                applyLayoutMode({ announce: true });
            };
            if (splitMedia && typeof splitMedia.addEventListener === "function") {
                splitMedia.addEventListener("change", onViewportChange);
            } else if (splitMedia && typeof splitMedia.addListener === "function") {
                splitMedia.addListener(onViewportChange);
            } else {
                var resizeRafId = 0;
                window.addEventListener("resize", function () {
                    if (resizeRafId) return;
                    if (typeof window.requestAnimationFrame === "function") {
                        resizeRafId = window.requestAnimationFrame(function () {
                            resizeRafId = 0;
                            onViewportChange();
                        });
                    } else {
                        onViewportChange();
                    }
                }, { passive: true });
            }
        }

        if (wrapBtn && sourceScroll) {
            wrapBtn.addEventListener("click", function () {
                var wrapped = sourceScroll.classList.toggle("is-wrapped");
                wrapBtn.setAttribute("aria-pressed", String(wrapped));
            });
        }

        if (copyBtn && copyLabel) {
            copyBtn.addEventListener("click", function () {
                copyTextInsideContainer(rawSource, dialog).then(function (ok) {
                    copyLabel.textContent = ok ? "已复制" : "复制失败";
                    if (statusEl) {
                        statusEl.textContent = ok ? "源码已复制到剪贴板" : "复制源码失败";
                    }
                    window.clearTimeout(copyTimer);
                    copyTimer = window.setTimeout(function () {
                        copyLabel.textContent = "复制源码";
                    }, 1800);
                });
            });
        }

        // 初始化默认视图状态（始终先以「效果」视图打开）
        applyLayoutMode({ announce: false });

        if (hasDetails) {
            details.addEventListener("toggle", function () {
                if (details.open) {
                    if (dialog.open) {
                        return;
                    }
                    activateInline();
                } else {
                    unmountInline();
                }
            });

            // 若用户在 defer 脚本就绪前已点击展开，初始化时补齐挂载与 LRU 管控
            if (details.open) {
                activateInline();
            }
        } else {
            activateInline();
        }

        // 按钮位于 <summary> 内，阻断键盘空格/回车冒泡以免误触折叠切换
        openBtn.addEventListener("keydown", function (event) {
            if (event.key === "Enter" || event.key === " ") {
                event.stopPropagation();
            }
        });
        openBtn.addEventListener("keyup", function (event) {
            if (event.key === " ") {
                event.stopPropagation();
            }
        });

        openBtn.addEventListener("click", function (event) {
            event.preventDefault();
            event.stopPropagation();

            if (typeof dialog.showModal !== "function" || dialog.open) {
                return;
            }
            lastInvoker = openBtn;
            savedScrollY = window.scrollY;
            applyLayoutMode({ announce: false });

            // 与内嵌演示严格互斥：放大前先释放内嵌 3D，但不改变 details.open 状态
            unmountInline();
            modalMounted = mountFrame(modalFrame, trustedDoc);

            try {
                dialog.showModal();
            } catch (_err) {
                unmountModal();
                if (!hasDetails || details.open) {
                    activateInline();
                }
            }
        });

        dialog.addEventListener("close", function () {
            // 读取并清空 returnValue，避免跨次打开残留（Modern Web Guidance）
            dialog.returnValue = "";

            // 立即释放弹窗内的 3D 实例；仅当块本身处于展开态时恢复内嵌实例
            unmountModal();
            if (!hasDetails || details.open) {
                activateInline();
            }

            if (Math.abs(window.scrollY - savedScrollY) > 2) {
                try {
                    window.scrollTo({ top: savedScrollY, behavior: "instant" });
                } catch (_err) {
                    window.scrollTo(0, savedScrollY);
                }
            }

            // 原生 showModal 在多数场景会自动还原焦点；若焦点因 iframe 交互落空，补回入口按钮
            if (lastInvoker && typeof lastInvoker.focus === "function" && document.activeElement !== lastInvoker) {
                try {
                    lastInvoker.focus({ preventScroll: true });
                } catch (_err) {
                    lastInvoker.focus();
                }
            }
        });

        // closedby="any" 渐进增强回退（仅当浏览器尚未支持 HTMLDialogElement.prototype.closedBy）
        if (!("closedBy" in HTMLDialogElement.prototype)) {
            var pressedOutside = false;
            dialog.addEventListener("pointerdown", function (event) {
                pressedOutside = isPointerOutsideDialog(event, dialog);
            });
            dialog.addEventListener("pointerup", function (event) {
                if (pressedOutside && isPointerOutsideDialog(event, dialog)) {
                    dialog.close("backdrop");
                }
                pressedOutside = false;
            });
        }
    }

    function initInteractiveHtmlBlocks(root) {
        var scope = root && typeof root.querySelectorAll === "function" ? root : document;
        var blocks = scope.querySelectorAll("[data-cb-ih-block]");
        for (var i = 0; i < blocks.length; i += 1) {
            bindInteractiveHtmlBlock(blocks[i]);
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () {
            initInteractiveHtmlBlocks(document);
        });
    } else {
        initInteractiveHtmlBlocks(document);
    }

    window.initInteractiveHtmlBlocks = initInteractiveHtmlBlocks;
})();
