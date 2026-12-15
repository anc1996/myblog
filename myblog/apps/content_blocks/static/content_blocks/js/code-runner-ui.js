/**
 * 公共代码演练场前台交互工作台 (code-runner-ui.js)
 *
 * 契约与安全边界：
 * 1. 默认不自动执行：首屏展示静态高亮代码，按需点击「编辑」「运行」「放大并排」后再懒加载 Ace / 沙箱；
 * 2. 零 innerHTML 注入：所有源码与控制台输出均以 textContent / textarea.value 安全读写；
 * 3. 与 code-copy.js 零冲突：可运行块复制按钮使用 data-cb-cr-copy，始终复制最新编辑代码；
 * 4. Ace 1.45.2 加载失败时无感回退为带行号、4 空格缩进与快捷键的增强文本域；
 * 5. 原生 <dialog> 放大并排态与内嵌态严格互斥，关闭时双向同步代码、释放沙箱并还原焦点与滚动位置。
 */

(function (window, document) {
    "use strict";

    var instanceCounter = 0;
    var liveAceEditors = new Set();
    var themeWatcherStarted = false;

    function getEngine() {
        return window.CBCodeRunnerEngine || null;
    }

    function ensureThemeWatcher() {
        if (themeWatcherStarted) return;
        themeWatcherStarted = true;

        function syncAllAceThemes() {
            var engine = getEngine();
            if (!engine) return;
            var theme = engine.getAceThemeName();
            liveAceEditors.forEach(function (ed) {
                try {
                    ed.setTheme(theme);
                } catch (_) {}
            });
        }

        if (typeof MutationObserver === "function" && document.documentElement) {
            var observer = new MutationObserver(syncAllAceThemes);
            observer.observe(document.documentElement, {
                attributes: true,
                attributeFilter: ["data-theme", "class"]
            });
        }
        if (typeof window.matchMedia === "function") {
            var mq = window.matchMedia("(prefers-color-scheme: dark)");
            if (typeof mq.addEventListener === "function") {
                mq.addEventListener("change", syncAllAceThemes);
            } else if (typeof mq.addListener === "function") {
                mq.addListener(syncAllAceThemes);
            }
        }
    }

    function isPointerOutsideDialog(event, dialog) {
        var rect = dialog.getBoundingClientRect();
        return (
            event.clientX < rect.left ||
            event.clientX > rect.right ||
            event.clientY < rect.top ||
            event.clientY > rect.bottom
        );
    }

    function copyTextWithExecCommand(text, container) {
        var host = container || document.body;
        if (!host) return false;
        var helper = document.createElement("textarea");
        helper.value = text;
        helper.setAttribute("readonly", "");
        helper.className = "cb-cr-copy-helper";
        host.appendChild(helper);
        helper.focus();
        helper.select();
        var ok = false;
        try {
            ok = document.execCommand("copy");
        } catch (_) {
            ok = false;
        }
        helper.remove();
        return ok;
    }

    function copyText(text, container) {
        if (navigator.clipboard && window.isSecureContext && typeof navigator.clipboard.writeText === "function") {
            return navigator.clipboard.writeText(text).then(
                function () { return true; },
                function () { return copyTextWithExecCommand(text, container); }
            );
        }
        return Promise.resolve(copyTextWithExecCommand(text, container));
    }

    function dispatchCopyAnalytics(blockEl, fallbackIndex) {
        try {
            var blockRoot = blockEl.closest("[data-cb-block-id]");
            var blockId = blockRoot ? (blockRoot.getAttribute("data-cb-block-id") || "") : "";
            var targetKey = blockId ? ("code:" + blockId.slice(0, 36)) : ("code-runner:" + String(fallbackIndex));
            window.dispatchEvent(new CustomEvent("myblog:analytics:conversion", {
                detail: { conversion_key: "code_copy", target_key: targetKey }
            }));
        } catch (_) {}
    }

    function updateGutter(gutterEl, value) {
        if (!gutterEl) return;
        var normalized = String(value || "").replace(/\r\n?/g, "\n");
        var lineCount = Math.max(1, normalized.split("\n").length);
        var lines = [];
        for (var i = 1; i <= lineCount; i += 1) {
            lines.push(String(i));
        }
        gutterEl.textContent = lines.join("\n");
    }

    function handleEnhancedTextareaKeydown(event, textarea, language, onRunShortcut, onMutate) {
        if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
            event.preventDefault();
            if (typeof onRunShortcut === "function") onRunShortcut();
            return;
        }

        if (event.key === "Tab") {
            event.preventDefault();
            var val = textarea.value;
            var start = textarea.selectionStart;
            var end = textarea.selectionEnd;

            if (event.shiftKey) {
                var lineStart = val.lastIndexOf("\n", Math.max(0, start - 1)) + 1;
                var selectedBlock = val.slice(lineStart, end);
                var lines = selectedBlock.split("\n");
                var removedTotal = 0;
                var removedFirst = 0;
                var outdented = lines.map(function (line, idx) {
                    var m = line.match(/^( {1,4}|\t)/);
                    if (!m) return line;
                    var len = m[0].length;
                    removedTotal += len;
                    if (idx === 0) removedFirst = len;
                    return line.slice(len);
                }).join("\n");

                if (removedTotal > 0) {
                    textarea.value = val.slice(0, lineStart) + outdented + val.slice(end);
                    textarea.selectionStart = Math.max(lineStart, start - removedFirst);
                    textarea.selectionEnd = Math.max(textarea.selectionStart, end - removedTotal);
                    if (typeof onMutate === "function") onMutate();
                }
            } else if (start !== end && val.slice(start, end).indexOf("\n") !== -1) {
                var multiStart = val.lastIndexOf("\n", Math.max(0, start - 1)) + 1;
                var blockText = val.slice(multiStart, end);
                var blockLines = blockText.split("\n");
                var indented = blockLines.map(function (line) {
                    return "    " + line;
                }).join("\n");
                textarea.value = val.slice(0, multiStart) + indented + val.slice(end);
                textarea.selectionStart = start + 4;
                textarea.selectionEnd = end + blockLines.length * 4;
                if (typeof onMutate === "function") onMutate();
            } else {
                textarea.value = val.slice(0, start) + "    " + val.slice(end);
                textarea.selectionStart = textarea.selectionEnd = start + 4;
                if (typeof onMutate === "function") onMutate();
            }
            return;
        }

        if (event.key === "Enter" && !event.ctrlKey && !event.metaKey && !event.altKey) {
            var text = textarea.value;
            var pos = textarea.selectionStart;
            var selEnd = textarea.selectionEnd;
            var prevLineStart = text.lastIndexOf("\n", Math.max(0, pos - 1)) + 1;
            var currentLine = text.slice(prevLineStart, pos);
            var indentMatch = currentLine.match(/^[ \t]*/);
            var indent = indentMatch ? indentMatch[0] : "";
            var trimmed = currentLine.trim();
            var extra = "";
            if (language === "python" && /:\s*$/.test(trimmed)) {
                extra = "    ";
            } else if ((language === "javascript" || language === "html") && /\{\s*$/.test(trimmed)) {
                extra = "    ";
            }
            if (indent || extra) {
                event.preventDefault();
                var insertion = "\n" + indent + extra;
                textarea.value = text.slice(0, pos) + insertion + text.slice(selEnd);
                textarea.selectionStart = textarea.selectionEnd = pos + insertion.length;
                if (typeof onMutate === "function") onMutate();
            }
        }
    }

    function createEditorMount(cfg) {
        var aceEditor = null;
        var mode = "none"; // "none" | "ace" | "fallback"
        var mounting = false;
        var silent = false;
        var fallbackBound = false;
        var pendingValue = cfg.initialValue || "";

        function setBadge(text) {
            if (cfg.modeBadge) cfg.modeBadge.textContent = text;
        }

        function emitChange(val) {
            if (silent) return;
            pendingValue = val;
            if (typeof cfg.onChange === "function") {
                cfg.onChange(val);
            }
        }

        function activateFallback(val) {
            mode = "fallback";
            if (cfg.aceHost) cfg.aceHost.hidden = true;
            if (cfg.fallbackWrap) cfg.fallbackWrap.hidden = false;
            setBadge("增强文本域");

            if (cfg.fallbackInput) {
                silent = true;
                cfg.fallbackInput.value = val;
                silent = false;
                updateGutter(cfg.gutter, val);

                if (!fallbackBound) {
                    fallbackBound = true;
                    cfg.fallbackInput.addEventListener("input", function () {
                        updateGutter(cfg.gutter, cfg.fallbackInput.value);
                        emitChange(cfg.fallbackInput.value);
                    });
                    cfg.fallbackInput.addEventListener("scroll", function () {
                        if (cfg.gutter) cfg.gutter.scrollTop = cfg.fallbackInput.scrollTop;
                    });
                    cfg.fallbackInput.addEventListener("keydown", function (ev) {
                        handleEnhancedTextareaKeydown(
                            ev,
                            cfg.fallbackInput,
                            cfg.language,
                            cfg.onRunShortcut,
                            function () {
                                updateGutter(cfg.gutter, cfg.fallbackInput.value);
                                emitChange(cfg.fallbackInput.value);
                            }
                        );
                    });
                }
            }
        }

        function mount(currentValue) {
            pendingValue = String(currentValue == null ? "" : currentValue);
            if (mode === "ace" && aceEditor) {
                setValue(pendingValue);
                aceEditor.resize();
                return Promise.resolve("ace");
            }
            if (mode === "fallback") {
                setValue(pendingValue);
                return Promise.resolve("fallback");
            }
            if (mounting) {
                return Promise.resolve(mode);
            }
            mounting = true;
            setBadge("加载编辑器…");

            var engine = getEngine();
            if (!engine || !cfg.aceHost) {
                mounting = false;
                activateFallback(pendingValue);
                return Promise.resolve("fallback");
            }

            return engine.loadAce(cfg.aceBaseUrl).then(function (aceObj) {
                mounting = false;
                if (!aceObj || !cfg.aceHost || !cfg.aceHost.isConnected) {
                    activateFallback(pendingValue);
                    return "fallback";
                }
                if (cfg.shouldAbort && cfg.shouldAbort()) {
                    return "none";
                }
                try {
                    cfg.fallbackWrap && (cfg.fallbackWrap.hidden = true);
                    cfg.aceHost.hidden = false;
                    var editor = aceObj.edit(cfg.aceHost);
                    var session = editor.getSession();
                    session.setUseWorker(false);
                    session.setMode(engine.getAceModeForLanguage(cfg.language));
                    session.setTabSize(4);
                    session.setUseSoftTabs(true);
                    editor.setTheme(engine.getAceThemeName());
                    editor.setShowPrintMargin(false);
                    editor.setOptions({
                        fontSize: "13.5px",
                        highlightActiveLine: true,
                        scrollPastEnd: 0.2
                    });

                    silent = true;
                    editor.setValue(pendingValue, -1);
                    silent = false;

                    session.on("change", function () {
                        emitChange(editor.getValue());
                    });
                    editor.commands.addCommand({
                        name: "cbCodeRunnerExecute",
                        bindKey: { win: "Ctrl-Enter", mac: "Command-Enter" },
                        exec: function () {
                            if (typeof cfg.onRunShortcut === "function") {
                                cfg.onRunShortcut();
                            }
                        }
                    });

                    aceEditor = editor;
                    mode = "ace";
                    liveAceEditors.add(editor);
                    ensureThemeWatcher();
                    setBadge("Ace 编辑器");
                    window.requestAnimationFrame(function () {
                        if (aceEditor) aceEditor.resize();
                    });
                    return "ace";
                } catch (_) {
                    activateFallback(pendingValue);
                    return "fallback";
                }
            });
        }

        function setValue(val) {
            var next = String(val == null ? "" : val);
            pendingValue = next;
            if (mode === "ace" && aceEditor) {
                if (aceEditor.getValue() !== next) {
                    silent = true;
                    aceEditor.setValue(next, -1);
                    silent = false;
                }
            } else if (mode === "fallback" && cfg.fallbackInput) {
                if (cfg.fallbackInput.value !== next) {
                    silent = true;
                    cfg.fallbackInput.value = next;
                    silent = false;
                    updateGutter(cfg.gutter, next);
                }
            }
        }

        function getValue() {
            if (mode === "ace" && aceEditor) return aceEditor.getValue();
            if (mode === "fallback" && cfg.fallbackInput) return cfg.fallbackInput.value;
            return pendingValue;
        }

        function focus() {
            if (mode === "ace" && aceEditor) {
                aceEditor.focus();
            } else if (mode === "fallback" && cfg.fallbackInput) {
                cfg.fallbackInput.focus();
            }
        }

        function resize() {
            if (mode === "ace" && aceEditor) {
                aceEditor.resize();
            }
        }

        function destroy() {
            if (aceEditor) {
                liveAceEditors.delete(aceEditor);
                try { aceEditor.destroy(); } catch (_) {}
                aceEditor = null;
            }
            if (cfg.aceHost) {
                cfg.aceHost.textContent = "";
                cfg.aceHost.hidden = true;
            }
            mode = "none";
            mounting = false;
        }

        return {
            mount: mount,
            setValue: setValue,
            getValue: getValue,
            focus: focus,
            resize: resize,
            destroy: destroy
        };
    }

    function appendConsoleLine(consoleEl, kind, text) {
        if (!consoleEl) return;
        var placeholder = consoleEl.querySelector(".cb-cr-log-line--placeholder");
        if (placeholder) placeholder.remove();

        var line = document.createElement("div");
        line.className = "cb-cr-log-line cb-cr-log-line--" + (kind || "stdout");
        line.textContent = String(text == null ? "" : text);
        consoleEl.appendChild(line);
        consoleEl.scrollTop = consoleEl.scrollHeight;
    }

    function bindCodeRunnerBlock(block) {
        if (!block || block.getAttribute("data-cb-cr-bound") === "1") return;
        if (block.getAttribute("data-cb-cr-runnable") !== "1") return;

        var sourceTextarea = block.querySelector("[data-cb-cr-textarea]");
        if (!sourceTextarea) return;

        block.setAttribute("data-cb-cr-bound", "1");
        instanceCounter += 1;
        var blockIndex = instanceCounter;

        var language = (block.getAttribute("data-language") || "").trim().toLowerCase();
        var isHtml = language === "html";
        var displayTitle = block.getAttribute("data-cb-cr-title") || language;
        var sandboxJsUrl = block.getAttribute("data-cb-cr-sandbox-js") || "";
        var sandboxPyUrl = block.getAttribute("data-cb-cr-sandbox-py") || "";
        var aceBaseUrl = block.getAttribute("data-cb-cr-ace-base") || "";
        var initialCode = sourceTextarea.value;

        // 内嵌视图元素
        var statusEl = block.querySelector("[data-cb-cr-status]");
        var runBtn = block.querySelector("[data-cb-cr-run]");
        var stopBtn = block.querySelector("[data-cb-cr-stop]");
        var editToggleBtn = block.querySelector("[data-cb-cr-edit-toggle]");
        var editLabel = block.querySelector("[data-cb-cr-edit-label]");
        var resetBtn = block.querySelector("[data-cb-cr-reset]");
        var copyBtn = block.querySelector("[data-cb-cr-copy]");
        var copyLabel = block.querySelector("[data-cb-cr-copy-label]");
        var expandBtn = block.querySelector("[data-cb-cr-expand]");

        var staticView = block.querySelector("[data-cb-cr-static-view]");
        var editorPanel = block.querySelector("[data-cb-cr-editor-panel]");
        var editorModeBadge = block.querySelector("[data-cb-cr-editor-mode]");
        var aceHost = block.querySelector("[data-cb-cr-ace-host]");
        var fallbackWrap = block.querySelector("[data-cb-cr-fallback-wrap]");
        var fallbackInput = block.querySelector("[data-cb-cr-fallback-input]");
        var fallbackGutter = block.querySelector("[data-cb-cr-gutter]");

        var stdinInput = block.querySelector("[data-cb-cr-stdin]");
        var outputPanel = block.querySelector("[data-cb-cr-output-panel]");
        var runMetaEl = block.querySelector("[data-cb-cr-run-meta]");
        var clearBtn = block.querySelector("[data-cb-cr-clear]");
        var consoleEl = block.querySelector("[data-cb-cr-console]");
        var htmlPreviewHost = block.querySelector("[data-cb-cr-html-preview]");
        var htmlConsoleDetails = block.querySelector("[data-cb-cr-html-console-details]");
        var htmlConsoleCount = block.querySelector("[data-cb-cr-console-count]");
        var liveRegion = block.querySelector("[data-cb-cr-live]");

        // 原生模态 <dialog> 元素
        var dialog = block.querySelector("[data-cb-cr-dialog]");
        var dialogTitle = dialog ? dialog.querySelector("[data-cb-cr-dialog-title]") : null;
        var modalStatusEl = dialog ? dialog.querySelector("[data-cb-cr-modal-status]") : null;
        var modalRunBtn = dialog ? dialog.querySelector("[data-cb-cr-modal-run]") : null;
        var modalStopBtn = dialog ? dialog.querySelector("[data-cb-cr-modal-stop]") : null;
        var modalResetBtn = dialog ? dialog.querySelector("[data-cb-cr-modal-reset]") : null;
        var modalCopyBtn = dialog ? dialog.querySelector("[data-cb-cr-modal-copy]") : null;
        var modalCopyLabel = dialog ? dialog.querySelector("[data-cb-cr-modal-copy-label]") : null;
        var modalEditorModeBadge = dialog ? dialog.querySelector("[data-cb-cr-modal-editor-mode]") : null;
        var modalAceHost = dialog ? dialog.querySelector("[data-cb-cr-modal-ace-host]") : null;
        var modalFallbackWrap = dialog ? dialog.querySelector("[data-cb-cr-modal-fallback-wrap]") : null;
        var modalFallbackInput = dialog ? dialog.querySelector("[data-cb-cr-modal-fallback-input]") : null;
        var modalFallbackGutter = dialog ? dialog.querySelector("[data-cb-cr-modal-gutter]") : null;
        var modalStdinInput = dialog ? dialog.querySelector("[data-cb-cr-modal-stdin]") : null;
        var modalRunMetaEl = dialog ? dialog.querySelector("[data-cb-cr-modal-run-meta]") : null;
        var modalClearBtn = dialog ? dialog.querySelector("[data-cb-cr-modal-clear]") : null;
        var modalConsoleEl = dialog ? dialog.querySelector("[data-cb-cr-modal-console]") : null;
        var modalHtmlPreviewHost = dialog ? dialog.querySelector("[data-cb-cr-modal-html-preview]") : null;
        var modalHtmlConsoleDetails = dialog ? dialog.querySelector("[data-cb-cr-modal-html-console-details]") : null;
        var modalHtmlConsoleCount = dialog ? dialog.querySelector("[data-cb-cr-modal-console-count]") : null;

        if (dialog && dialogTitle) {
            if (!dialogTitle.id) {
                dialogTitle.id = "cb-cr-dialog-title-" + String(blockIndex);
            }
            dialog.setAttribute("aria-labelledby", dialogTitle.id);
            dialog.removeAttribute("aria-label");
        }

        // 延迟捕获初始静态高亮快照（首次改写 staticView 前再克隆，保留异步 code-highlighting.js 行号与高亮）
        var initialStaticClone = null;
        var isEditingInline = false;
        var savedScrollY = 0;
        var lastInvoker = null;
        var copyTimerInline = null;
        var copyTimerModal = null;
        var activeOwner = { id: "cb-cr-" + String(blockIndex) };
        var localRunSeq = 0;
        var inlineHtmlCount = 0;
        var modalHtmlCount = 0;

        function announce(msg) {
            if (liveRegion) liveRegion.textContent = msg;
        }

        function getCurrentCode() {
            return sourceTextarea.value;
        }

        function updateDirtyUi() {
            var dirty = getCurrentCode() !== initialCode;
            if (resetBtn) {
                resetBtn.disabled = !dirty;
                resetBtn.hidden = !dirty;
            }
            if (modalResetBtn) {
                modalResetBtn.disabled = !dirty;
                modalResetBtn.hidden = !dirty;
            }
        }

        function syncStaticViewText() {
            if (!staticView) return;
            var cur = getCurrentCode();
            if (cur === initialCode) {
                if (initialStaticClone) {
                    staticView.textContent = "";
                    var restored = initialStaticClone.cloneNode(true);
                    while (restored.firstChild) {
                        staticView.appendChild(restored.firstChild);
                    }
                }
                return;
            }
            if (!initialStaticClone) {
                initialStaticClone = staticView.cloneNode(true);
            }
            var codeEl = staticView.querySelector("code");
            var preEl = staticView.querySelector("pre");
            if (codeEl) {
                codeEl.textContent = cur;
                var normalized = cur.replace(/\r\n?/g, "\n").replace(/\n$/, "");
                var lines = normalized ? normalized.split("\n") : [""];
                if (preEl) {
                    var gutter = preEl.querySelector(".hljs-line-numbers");
                    if (gutter) {
                        var nums = [];
                        for (var i = 1; i <= lines.length; i += 1) nums.push(String(i));
                        gutter.textContent = nums.join("\n");
                    }
                }
                var countEl = block.querySelector(".code-line-count");
                if (countEl) {
                    countEl.textContent = String(lines.length) + " 行";
                }
            }
        }

        function setCodeValue(nextCode, origin) {
            sourceTextarea.value = nextCode;
            if (origin !== "inline") {
                inlineEditor.setValue(nextCode);
            }
            if (origin !== "modal") {
                modalEditor.setValue(nextCode);
            }
            updateDirtyUi();
        }

        var inlineEditor = createEditorMount({
            aceHost: aceHost,
            fallbackWrap: fallbackWrap,
            fallbackInput: fallbackInput,
            gutter: fallbackGutter,
            modeBadge: editorModeBadge,
            aceBaseUrl: aceBaseUrl,
            language: language,
            initialValue: initialCode,
            onChange: function (val) {
                setCodeValue(val, "inline");
            },
            onRunShortcut: function () {
                executeCode("inline");
            }
        });

        var modalEditor = createEditorMount({
            aceHost: modalAceHost,
            fallbackWrap: modalFallbackWrap,
            fallbackInput: modalFallbackInput,
            gutter: modalFallbackGutter,
            modeBadge: modalEditorModeBadge,
            aceBaseUrl: aceBaseUrl,
            language: language,
            initialValue: initialCode,
            shouldAbort: function () {
                return !(dialog && dialog.open);
            },
            onChange: function (val) {
                setCodeValue(val, "modal");
            },
            onRunShortcut: function () {
                executeCode("modal");
            }
        });

        function setStatus(target, state, text) {
            var el = target === "modal" ? modalStatusEl : statusEl;
            if (!el) return;
            el.setAttribute("data-state", state || "idle");
            el.textContent = text;
        }

        function setRunningButtons(target, isRunning) {
            var rBtn = target === "modal" ? modalRunBtn : runBtn;
            var sBtn = target === "modal" ? modalStopBtn : stopBtn;
            if (rBtn) rBtn.disabled = false;
            if (sBtn) sBtn.hidden = !isRunning;
        }

        function setRunMeta(target, text) {
            var el = target === "modal" ? modalRunMetaEl : runMetaEl;
            if (el) el.textContent = text || "";
        }

        function clearOutput(target, stopFirst) {
            var engine = getEngine();
            if (stopFirst && engine) {
                localRunSeq += 1;
                engine.stop(activeOwner, { silent: true });
            }
            var cEl = target === "modal" ? modalConsoleEl : consoleEl;
            var hHost = target === "modal" ? modalHtmlPreviewHost : htmlPreviewHost;
            var hCount = target === "modal" ? modalHtmlConsoleCount : htmlConsoleCount;

            if (isHtml && hHost && engine) {
                engine.clearHtmlPreview(hHost);
                if (target === "modal") {
                    var placeholder = document.createElement("div");
                    placeholder.className = "cb-cr-empty-state";
                    placeholder.textContent = "已清空预览。点击上方「运行」或按 Ctrl/⌘ + Enter 重新渲染。";
                    hHost.appendChild(placeholder);
                }
            }
            if (cEl) {
                cEl.textContent = "";
                if (target === "modal" && !isHtml) {
                    var ph = document.createElement("div");
                    ph.className = "cb-cr-log-line cb-cr-log-line--placeholder";
                    ph.textContent = "已清空输出。点击上方「运行」或按 Ctrl/⌘ + Enter 再次执行。";
                    cEl.appendChild(ph);
                }
            }
            if (target === "modal") {
                modalHtmlCount = 0;
            } else {
                inlineHtmlCount = 0;
            }
            if (hCount) hCount.textContent = "0";
            setRunMeta(target, "");
            if (stopFirst) {
                setRunningButtons(target, false);
                setStatus(target, "idle", "待运行");
            }
        }

        function executeCode(target) {
            var engine = getEngine();
            if (!engine) {
                if (target === "inline" && outputPanel) outputPanel.hidden = false;
                var fallbackConsole = target === "modal" ? modalConsoleEl : consoleEl;
                appendConsoleLine(fallbackConsole, "error", "执行引擎未就绪，请刷新页面后重试。");
                setStatus(target, "error", "引擎缺失");
                return;
            }

            var isModal = target === "modal";
            if (!isModal && outputPanel) {
                outputPanel.hidden = false;
            }

            var mySeq = ++localRunSeq;
            engine.stop(activeOwner, { silent: true });
            clearOutput(target, false);

            var cEl = isModal ? modalConsoleEl : consoleEl;
            var hHost = isModal ? modalHtmlPreviewHost : htmlPreviewHost;
            var hDetails = isModal ? modalHtmlConsoleDetails : htmlConsoleDetails;
            var hCountEl = isModal ? modalHtmlConsoleCount : htmlConsoleCount;
            var stdinVal = isModal
                ? (modalStdinInput ? modalStdinInput.value : "")
                : (stdinInput ? stdinInput.value : "");

            var hasOutput = false;
            var hasError = false;
            var endedByStopOrTimeout = false;

            setRunningButtons(target, true);
            setStatus(target, "running", isHtml ? "渲染预览中…" : "运行中…");
            setRunMeta(target, "");
            announce("开始运行 " + displayTitle);

            engine.run({
                language: language,
                code: getCurrentCode(),
                stdin: stdinVal,
                title: displayTitle,
                owner: activeOwner,
                previewHost: isHtml ? hHost : null,
                sandboxJsUrl: sandboxJsUrl,
                sandboxPyUrl: sandboxPyUrl,
                onEvent: function (ev) {
                    if (!ev || mySeq !== localRunSeq) return;
                    if (ev.kind === "status") {
                        setStatus(target, ev.status || "running", ev.text || "运行中…");
                        if (ev.status === "loading") {
                            appendConsoleLine(cEl, "system", ev.text || "正在加载离线运行时…");
                        }
                    } else if (ev.kind === "py_ready") {
                        setStatus(target, "running", "运行中…");
                        appendConsoleLine(
                            cEl,
                            "system",
                            "离线 Python 3.14 运行时已就绪（" + String(ev.bootMs || 0) + " ms）"
                        );
                    } else if (ev.kind === "html_ready") {
                        var readyMs = String(ev.runMs || 0);
                        if (hasError) {
                            setStatus(target, "error", "预览含脚本错误 · " + readyMs + " ms");
                            setRunMeta(target, "沙箱已渲染（存在脚本错误）· " + readyMs + " ms");
                        } else {
                            setStatus(target, "done", "已预览 · " + readyMs + " ms");
                            setRunMeta(target, "沙箱已渲染 · " + readyMs + " ms");
                        }
                        // HTML 预览允许随时点击停止释放 iframe
                        setRunningButtons(target, true);
                        announce(hasError ? "HTML 预览已就绪，但包含脚本错误" : "HTML 预览已就绪");
                    } else if (ev.kind === "stdout" || ev.kind === "stderr" || ev.kind === "error" || ev.kind === "truncated") {
                        hasOutput = true;
                        if (ev.kind === "error") hasError = true;
                        appendConsoleLine(cEl, ev.kind, ev.text);
                        if (isHtml) {
                            if (isModal) {
                                modalHtmlCount += 1;
                                if (hCountEl) hCountEl.textContent = String(modalHtmlCount);
                            } else {
                                inlineHtmlCount += 1;
                                if (hCountEl) hCountEl.textContent = String(inlineHtmlCount);
                            }
                            if (ev.kind === "error" && hDetails) {
                                hDetails.open = true;
                            }
                            if (ev.kind === "error") {
                                setStatus(target, "error", "预览含脚本错误");
                                setRunMeta(target, "沙箱脚本报错，详见控制台");
                            }
                        }
                    } else if (ev.kind === "timeout") {
                        endedByStopOrTimeout = true;
                        hasError = true;
                        appendConsoleLine(cEl, "error", ev.text || "执行超时，已终止。");
                        setRunningButtons(target, false);
                        setStatus(target, "timeout", "执行超时");
                        setRunMeta(target, "已超时终止");
                        announce("代码执行超时，已强制终止");
                    } else if (ev.kind === "stopped") {
                        endedByStopOrTimeout = true;
                        appendConsoleLine(cEl, "system", ev.text || "已停止执行。");
                        setRunningButtons(target, false);
                        setStatus(target, "stopped", "已停止");
                        setRunMeta(target, "已停止");
                        announce("已停止执行");
                    } else if (ev.kind === "done") {
                        setRunningButtons(target, false);
                        if (endedByStopOrTimeout) return;
                        var ms = String(ev.runMs || 0);
                        if (!hasOutput && !hasError && !isHtml) {
                            appendConsoleLine(cEl, "system", "运行完成（无输出）· " + ms + " ms");
                        }
                        if (hasError) {
                            setStatus(target, "error", "运行出错 · " + ms + " ms");
                            setRunMeta(target, "出错 · " + ms + " ms");
                            announce("代码运行出错");
                        } else {
                            setStatus(target, "done", "完成 · " + ms + " ms");
                            setRunMeta(target, "耗时 " + ms + " ms");
                            announce("代码运行完成");
                        }
                    }
                }
            });
        }

        function setInlineEditing(open) {
            isEditingInline = !!open;
            if (editToggleBtn) {
                editToggleBtn.setAttribute("aria-expanded", String(isEditingInline));
            }
            if (editLabel) {
                editLabel.textContent = isEditingInline ? "收起编辑" : "编辑";
            }
            if (staticView) {
                staticView.hidden = isEditingInline;
            }
            if (editorPanel) {
                editorPanel.hidden = !isEditingInline;
            }
            if (isEditingInline) {
                inlineEditor.mount(getCurrentCode()).then(function () {
                    inlineEditor.focus();
                });
            } else {
                syncStaticViewText();
            }
        }

        function handleReset(target) {
            // 重置原文时必须先中止旧执行并清空旧输出/旧预览，避免旧任务结果与重置后的代码混淆
            clearOutput(target, true);
            setCodeValue(initialCode, "reset");
            if (!isEditingInline) {
                syncStaticViewText();
            }
            announce("已重置为文章初始代码");
            if (target === "modal") {
                modalEditor.focus();
            } else if (isEditingInline) {
                inlineEditor.focus();
            }
        }

        function handleCopy(target) {
            var labelEl = target === "modal" ? modalCopyLabel : copyLabel;
            var container = target === "modal" && dialog ? dialog : document.body;
            copyText(getCurrentCode(), container).then(function (ok) {
                if (ok) dispatchCopyAnalytics(block, blockIndex);
                if (labelEl) labelEl.textContent = ok ? "已复制" : "复制失败";
                announce(ok ? "当前代码已复制到剪贴板" : "复制代码失败");
                if (target === "modal") {
                    window.clearTimeout(copyTimerModal);
                    copyTimerModal = window.setTimeout(function () {
                        if (labelEl) labelEl.textContent = "复制";
                    }, 1800);
                } else {
                    window.clearTimeout(copyTimerInline);
                    copyTimerInline = window.setTimeout(function () {
                        if (labelEl) labelEl.textContent = "复制";
                    }, 1800);
                }
            });
        }

        // 内嵌工具栏事件绑定
        if (runBtn) {
            runBtn.addEventListener("click", function () {
                executeCode("inline");
            });
        }
        if (stopBtn) {
            stopBtn.addEventListener("click", function () {
                var engine = getEngine();
                if (engine) engine.stop(activeOwner);
                if (isHtml && htmlPreviewHost && engine) {
                    engine.clearHtmlPreview(htmlPreviewHost);
                }
                setRunningButtons("inline", false);
                setStatus("inline", "stopped", "已停止");
            });
        }
        if (editToggleBtn) {
            editToggleBtn.addEventListener("click", function () {
                setInlineEditing(!isEditingInline);
            });
        }
        if (resetBtn) {
            resetBtn.addEventListener("click", function () {
                handleReset("inline");
            });
        }
        if (copyBtn) {
            copyBtn.addEventListener("click", function () {
                handleCopy("inline");
            });
        }
        if (clearBtn) {
            clearBtn.addEventListener("click", function () {
                clearOutput("inline", isHtml);
            });
        }

        // 双向同步标准输入（内嵌 <-> 放大弹窗）
        if (stdinInput && modalStdinInput) {
            stdinInput.addEventListener("input", function () {
                if (modalStdinInput.value !== stdinInput.value) {
                    modalStdinInput.value = stdinInput.value;
                }
            });
            modalStdinInput.addEventListener("input", function () {
                if (stdinInput.value !== modalStdinInput.value) {
                    stdinInput.value = modalStdinInput.value;
                }
            });
        }

        // 放大并排模态 <dialog>
        if (expandBtn && dialog && typeof dialog.showModal === "function") {
            expandBtn.addEventListener("click", function () {
                if (dialog.open) return;
                var engine = getEngine();
                // 与内嵌运行严格互斥：打开放大并排前停止内嵌运行并释放内嵌 HTML 预览
                if (engine) {
                    localRunSeq += 1;
                    engine.stop(activeOwner, { silent: true });
                    if (isHtml && htmlPreviewHost) {
                        engine.clearHtmlPreview(htmlPreviewHost);
                    }
                }
                setRunningButtons("inline", false);
                if (stdinInput && modalStdinInput) {
                    modalStdinInput.value = stdinInput.value;
                }
                updateDirtyUi();
                setStatus("modal", "idle", "待运行");
                setRunningButtons("modal", false);
                setRunMeta("modal", "");

                lastInvoker = expandBtn;
                savedScrollY = window.scrollY;

                try {
                    dialog.showModal();
                } catch (_) {
                    return;
                }

                modalEditor.mount(getCurrentCode()).then(function () {
                    modalEditor.resize();
                });
            });

            if (modalRunBtn) {
                modalRunBtn.addEventListener("click", function () {
                    executeCode("modal");
                });
            }
            if (modalStopBtn) {
                modalStopBtn.addEventListener("click", function () {
                    var engine = getEngine();
                    if (engine) engine.stop(activeOwner);
                    if (isHtml && modalHtmlPreviewHost && engine) {
                        engine.clearHtmlPreview(modalHtmlPreviewHost);
                    }
                    setRunningButtons("modal", false);
                    setStatus("modal", "stopped", "已停止");
                });
            }
            if (modalResetBtn) {
                modalResetBtn.addEventListener("click", function () {
                    handleReset("modal");
                });
            }
            if (modalCopyBtn) {
                modalCopyBtn.addEventListener("click", function () {
                    handleCopy("modal");
                });
            }
            if (modalClearBtn) {
                modalClearBtn.addEventListener("click", function () {
                    clearOutput("modal", isHtml);
                });
            }

            dialog.addEventListener("close", function () {
                // 清空 returnValue，防止跨次打开残留（Modern Web Guidance）
                dialog.returnValue = "";

                var latestCode = modalEditor.getValue();
                setCodeValue(latestCode, "modal-close");
                if (!isEditingInline) {
                    syncStaticViewText();
                }
                if (stdinInput && modalStdinInput) {
                    stdinInput.value = modalStdinInput.value;
                }

                var engine = getEngine();
                if (engine) {
                    localRunSeq += 1;
                    engine.stop(activeOwner, { silent: true });
                    if (isHtml && modalHtmlPreviewHost) {
                        engine.clearHtmlPreview(modalHtmlPreviewHost);
                    }
                }
                setRunningButtons("modal", false);
                modalEditor.destroy();

                if (Math.abs(window.scrollY - savedScrollY) > 2) {
                    try {
                        window.scrollTo({ top: savedScrollY, behavior: "instant" });
                    } catch (_) {
                        window.scrollTo(0, savedScrollY);
                    }
                }

                if (lastInvoker && typeof lastInvoker.focus === "function" && document.activeElement !== lastInvoker) {
                    try {
                        lastInvoker.focus({ preventScroll: true });
                    } catch (_) {
                        lastInvoker.focus();
                    }
                }
            });

            // closedby="any" 渐进增强回退（Safari 等尚未支持 HTMLDialogElement.prototype.closedBy 时）
            if (!("closedBy" in HTMLDialogElement.prototype)) {
                var pressedOutside = false;
                dialog.addEventListener("pointerdown", function (ev) {
                    pressedOutside = isPointerOutsideDialog(ev, dialog);
                });
                dialog.addEventListener("pointerup", function (ev) {
                    if (pressedOutside && isPointerOutsideDialog(ev, dialog)) {
                        dialog.close("backdrop");
                    }
                    pressedOutside = false;
                });
            }
        }

        updateDirtyUi();
    }

    function initCodeRunners(root) {
        var scope = root && typeof root.querySelectorAll === "function" ? root : document;
        var blocks = scope.querySelectorAll("[data-cb-code-runner]");
        for (var i = 0; i < blocks.length; i += 1) {
            bindCodeRunnerBlock(blocks[i]);
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () {
            initCodeRunners(document);
        });
    } else {
        initCodeRunners(document);
    }

    window.initCodeRunners = initCodeRunners;
})(window, document);
