/**
 * 交互 HTML 沙盒块交互控制 (interactive-html.js)
 *
 * 职责与安全边界：
 * 1. 仅从同一块内受信任的阅读态 iframe 读取 DOM 属性 `srcdoc`，在首次放大时
 *    复制到已固定声明 `sandbox="allow-scripts"` 与 `referrerpolicy="no-referrer"`
 *    的 dialog iframe 中，后续切换视图模式只切样式/显隐，绝不重载该 iframe；
 * 2. 不建立跨框 postMessage 通道，不做阅读态与放大态之间的状态同步；
 * 3. 只读源码严格以纯文本（textContent + createElement）渲染，零 innerHTML 注入；
 * 4. 原生 <dialog> 放大层：默认只看效果；若启用源码，桌面支持效果/源码/并排，
 *    窄屏（<= 959px）自动隐藏并排并回退至效果；关闭后焦点返回入口按钮。
 */

(function () {
    "use strict";

    var SPLIT_MEDIA_QUERY = "(min-width: 960px)";
    var REQUIRED_SANDBOX = "allow-scripts";
    var REQUIRED_REFERRER_POLICY = "no-referrer";
    var instanceCounter = 0;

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

    function bindInteractiveHtmlBlock(block) {
        if (!block || block.getAttribute("data-cb-ih-bound") === "1") {
            return;
        }

        var openBtn = block.querySelector("[data-cb-ih-open]");
        var inlineFrame = block.querySelector("[data-cb-ih-inline-frame]");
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
        var modalFrameMounted = false;
        var savedScrollY = 0;
        var lastInvoker = null;
        var copyTimer = null;
        var preferredMode = "preview";
        var lastEffectiveMode = "preview";
        var splitMedia = typeof window.matchMedia === "function" ? window.matchMedia(SPLIT_MEDIA_QUERY) : null;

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
            }
            window.addEventListener("resize", onViewportChange);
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

        openBtn.addEventListener("click", function () {
            if (typeof dialog.showModal !== "function") {
                return;
            }
            lastInvoker = openBtn;
            savedScrollY = window.scrollY;
            applyLayoutMode({ announce: false });

            // 仅首次打开时从受信任阅读态 iframe DOM 属性复制 srcdoc，且核验固定沙盒属性
            if (!modalFrameMounted && hasLockedIframeAttributes(inlineFrame) && hasLockedIframeAttributes(modalFrame)) {
                var trustedDoc = inlineFrame.srcdoc;
                if (typeof trustedDoc === "string" && trustedDoc.length > 0) {
                    modalFrame.srcdoc = trustedDoc;
                    modalFrameMounted = true;
                }
            }

            dialog.showModal();
        });

        dialog.addEventListener("close", function () {
            // 读取并清空 returnValue，避免跨次打开残留（Modern Web Guidance）
            dialog.returnValue = "";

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
