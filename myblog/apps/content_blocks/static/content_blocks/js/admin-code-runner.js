/**
 * Wagtail 后台代码块分栏试运行控制器 (admin-code-runner.js)
 *
 * 契约与安全边界：
 * 1. 完整保留 Wagtail 原生 title / language / mode / code 字段（位于 data-contentpath 内），
 *    支持校验报错、表单提交、草稿自动保存与 Wagtail 8.0 / 8.1 Telepath；
 * 2. 复用共享执行引擎 CBCodeRunnerEngine 在纯浏览器隔离沙箱中试运行 Python / JavaScript / HTML；
 * 3. 切换 mode=display 或切换至非运行语言时自动停止运行并置灰/收起试运行面板，绝不清空作者代码；
 * 4. 可选开启 Ace 1.45.2 增强编辑，每次输入立即回写原生 textarea.value 并触发 input/change 事件，
 *    未开启或加载失败时保留增强原生 textarea（4 空格 Tab / Shift+Tab / 自动缩进 / Ctrl+Enter）；
 * 5. 通过 MutationObserver 支持 StreamField 动态新增、复制、拖动排序与删除（删除即停止运行并销毁 Ace）。
 */

(function (window, document) {
    "use strict";

    var controllers = new WeakMap();
    var liveAdminAceEditors = new Set();
    var adminThemeWatcherStarted = false;

    function getEngine() {
        return window.CBCodeRunnerEngine || null;
    }

    function utf8ByteLength(text) {
        var str = String(text == null ? "" : text);
        if (typeof TextEncoder === "function") {
            return new TextEncoder().encode(str).length;
        }
        if (typeof Blob === "function") {
            return new Blob([str]).size;
        }
        return str.length * 2;
    }

    function dispatchNativeFieldEvents(el) {
        if (!el) return;
        try {
            el.dispatchEvent(new Event("input", { bubbles: true }));
            el.dispatchEvent(new Event("change", { bubbles: true }));
        } catch (_) {}
    }

    function ensureAdminThemeWatcher() {
        if (adminThemeWatcherStarted) return;
        adminThemeWatcherStarted = true;

        function syncThemes() {
            var engine = getEngine();
            if (!engine) return;
            var theme = engine.getAceThemeName();
            liveAdminAceEditors.forEach(function (ed) {
                try {
                    ed.setTheme(theme);
                } catch (_) {}
            });
        }

        if (typeof MutationObserver === "function") {
            var obs = new MutationObserver(syncThemes);
            if (document.documentElement) {
                obs.observe(document.documentElement, {
                    attributes: true,
                    attributeFilter: ["data-theme", "class"]
                });
            }
            if (document.body) {
                obs.observe(document.body, {
                    attributes: true,
                    attributeFilter: ["class"]
                });
            }
        }
        if (typeof window.matchMedia === "function") {
            var mq = window.matchMedia("(prefers-color-scheme: dark)");
            if (typeof mq.addEventListener === "function") {
                mq.addEventListener("change", syncThemes);
            } else if (typeof mq.addListener === "function") {
                mq.addListener(syncThemes);
            }
        }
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

    function handleNativeTextareaKeydown(event, textarea, getLanguage, onRunShortcut, onMutate) {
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
                    dispatchNativeFieldEvents(textarea);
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
                dispatchNativeFieldEvents(textarea);
                if (typeof onMutate === "function") onMutate();
            } else {
                textarea.value = val.slice(0, start) + "    " + val.slice(end);
                textarea.selectionStart = textarea.selectionEnd = start + 4;
                dispatchNativeFieldEvents(textarea);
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
            var lang = typeof getLanguage === "function" ? getLanguage() : "";
            var extra = "";
            if (lang === "python" && /:\s*$/.test(trimmed)) {
                extra = "    ";
            } else if ((lang === "javascript" || lang === "html") && /\{\s*$/.test(trimmed)) {
                extra = "    ";
            }
            if (indent || extra) {
                event.preventDefault();
                var insertion = "\n" + indent + extra;
                textarea.value = text.slice(0, pos) + insertion + text.slice(selEnd);
                textarea.selectionStart = textarea.selectionEnd = pos + insertion.length;
                dispatchNativeFieldEvents(textarea);
                if (typeof onMutate === "function") onMutate();
            }
        }
    }

    function AdminCodeSplitController(root) {
        this.root = root;
        this.sandboxJsUrl = root.getAttribute("data-sandbox-js-url") || "";
        this.sandboxPyUrl = root.getAttribute("data-sandbox-py-url") || "";
        this.aceBaseUrl = root.getAttribute("data-ace-base-url") || "";
        var rawLangs = (root.getAttribute("data-runnable-languages") || "python,javascript,html").split(",");
        this.runnableSet = {};
        for (var i = 0; i < rawLangs.length; i += 1) {
            var k = rawLangs[i].trim().toLowerCase();
            if (k) this.runnableSet[k] = true;
        }
        var parsedLimit = parseInt(root.getAttribute("data-max-code-bytes") || "", 10);
        this.maxCodeBytes = Number.isFinite(parsedLimit) && parsedLimit > 0 ? parsedLimit : (128 * 1024);

        this.titleWrap = root.querySelector('[data-contentpath="title"]');
        this.langWrap = root.querySelector('[data-contentpath="language"]');
        this.modeWrap = root.querySelector('[data-contentpath="mode"]');
        this.codeWrap = root.querySelector('[data-contentpath="code"]');

        this.titleInput = this.titleWrap ? this.titleWrap.querySelector("input, textarea") : null;
        this.langSelect = this.langWrap ? this.langWrap.querySelector("select") : null;
        this.modeSelect = this.modeWrap ? this.modeWrap.querySelector("select") : null;
        this.codeTextarea = this.codeWrap ? this.codeWrap.querySelector("textarea:not(.ace_text-input)") : null;

        this.aceToggleBtn = root.querySelector("[data-cb-acr-ace-toggle]");
        this.aceToggleLabel = root.querySelector("[data-cb-acr-ace-label]");
        this.editorBadge = root.querySelector("[data-cb-acr-editor-badge]");
        this.aceHost = root.querySelector("[data-cb-acr-ace-host]");

        this.statusEl = root.querySelector("[data-cb-acr-status]");
        this.runBtn = root.querySelector("[data-cb-acr-run]");
        this.stopBtn = root.querySelector("[data-cb-acr-stop]");
        this.clearBtn = root.querySelector("[data-cb-acr-clear]");
        this.restoreBtn = root.querySelector("[data-cb-acr-restore]");
        this.noticeEl = root.querySelector("[data-cb-acr-notice]");
        this.runnerBody = root.querySelector("[data-cb-acr-runner-body]");
        this.stdinDetails = root.querySelector("[data-cb-acr-stdin-details]");
        this.stdinInput = root.querySelector("[data-cb-acr-stdin]");
        this.htmlSection = root.querySelector("[data-cb-acr-html-section]");
        this.htmlMetaEl = root.querySelector("[data-cb-acr-html-meta]");
        this.htmlPreviewHost = root.querySelector("[data-cb-acr-html-preview]");
        this.consoleTitleEl = root.querySelector("[data-cb-acr-console-title]");
        this.runMetaEl = root.querySelector("[data-cb-acr-run-meta]");
        this.consoleEl = root.querySelector("[data-cb-acr-console]");

        this.initialCode = this.codeTextarea ? this.codeTextarea.value : "";
        this.aceEditor = null;
        this.aceActive = false;
        this.aceMounting = false;
        this.syncingFromAce = false;
        this.syncingToAce = false;
        this.destroyed = false;
        this.lastLanguage = this._getLanguage();
        this._runSeq = 0;
        this._ac = typeof AbortController === "function" ? new AbortController() : null;

        this._bindEvents();
        this._syncState(false);
        this._updateRestoreButton();
    }

    AdminCodeSplitController.prototype._getLanguage = function () {
        return this.langSelect ? String(this.langSelect.value || "").trim().toLowerCase() : "";
    };

    AdminCodeSplitController.prototype._getLanguageLabel = function () {
        if (!this.langSelect) return this._getLanguage();
        var opt = this.langSelect.options[this.langSelect.selectedIndex];
        return opt ? opt.textContent.trim() : this._getLanguage();
    };

    AdminCodeSplitController.prototype._getMode = function () {
        return this.modeSelect ? String(this.modeSelect.value || "display").trim().toLowerCase() : "display";
    };

    AdminCodeSplitController.prototype._getCode = function () {
        return this.codeTextarea ? this.codeTextarea.value : "";
    };

    AdminCodeSplitController.prototype._isRunnableNow = function () {
        var mode = this._getMode();
        var lang = this._getLanguage();
        var bytes = utf8ByteLength(this._getCode());
        return mode === "runner" && !!this.runnableSet[lang] && bytes <= this.maxCodeBytes;
    };

    AdminCodeSplitController.prototype._setStatus = function (state, text) {
        if (!this.statusEl) return;
        this.statusEl.setAttribute("data-state", state || "idle");
        this.statusEl.textContent = text;
    };

    AdminCodeSplitController.prototype._setRunningUi = function (running) {
        if (this.stopBtn) this.stopBtn.hidden = !running;
    };

    AdminCodeSplitController.prototype._updateRestoreButton = function () {
        if (!this.restoreBtn) return;
        this.restoreBtn.disabled = this._getCode() === this.initialCode;
    };

    AdminCodeSplitController.prototype._stopActiveRun = function (silent) {
        var engine = getEngine();
        if (silent) {
            this._runSeq += 1;
        }
        if (engine) {
            engine.stop(this, { silent: !!silent });
            if (this.htmlPreviewHost) {
                engine.clearHtmlPreview(this.htmlPreviewHost);
            }
        }
        this._setRunningUi(false);
    };

    AdminCodeSplitController.prototype._clearOutput = function (stopFirst) {
        var engine = getEngine();
        if (stopFirst) {
            this._stopActiveRun(true);
        } else if (this.htmlPreviewHost && engine) {
            engine.clearHtmlPreview(this.htmlPreviewHost);
        }
        if (this.htmlPreviewHost && this._getLanguage() === "html" && stopFirst) {
            var empty = document.createElement("div");
            empty.className = "cb-cr-empty-state";
            empty.textContent = "已清空预览。点击「运行」或按 Ctrl/⌘ + Enter 重新渲染。";
            this.htmlPreviewHost.appendChild(empty);
        }
        if (this.consoleEl) {
            this.consoleEl.textContent = "";
            if (stopFirst) {
                var ph = document.createElement("div");
                ph.className = "cb-cr-log-line cb-cr-log-line--placeholder";
                ph.textContent = "点击「运行」或按 Ctrl/⌘ + Enter 在纯浏览器隔离沙箱中验证代码。";
                this.consoleEl.appendChild(ph);
            }
        }
        if (this.runMetaEl) this.runMetaEl.textContent = "";
        if (this.htmlMetaEl) this.htmlMetaEl.textContent = "";
        if (stopFirst && this._isRunnableNow()) {
            this._setStatus("idle", "待运行");
        }
    };

    AdminCodeSplitController.prototype._syncState = function (stopOnChange) {
        var mode = this._getMode();
        var lang = this._getLanguage();
        var langLabel = this._getLanguageLabel();
        var bytes = utf8ByteLength(this._getCode());
        var isDisplay = mode !== "runner";
        var langSupported = !!this.runnableSet[lang];
        var exceedsLimit = bytes > this.maxCodeBytes;
        var canRun = !isDisplay && langSupported && !exceedsLimit;

        if (stopOnChange && (!canRun || lang !== this.lastLanguage)) {
            this._stopActiveRun();
        }
        this.lastLanguage = lang;

        // 同步 Ace 语言高亮模式（不清空任何代码）
        if (this.aceEditor && getEngine()) {
            try {
                this.aceEditor.getSession().setMode(getEngine().getAceModeForLanguage(lang));
            } catch (_) {}
        }

        this.root.classList.toggle("is-mode-display", isDisplay);
        this.root.classList.toggle("is-runner-disabled", !canRun);

        if (this.runBtn) this.runBtn.disabled = !canRun;
        if (this.clearBtn) this.clearBtn.disabled = !canRun;

        if (!canRun) {
            if (this.runnerBody) this.runnerBody.hidden = true;
            if (this.noticeEl) {
                this.noticeEl.hidden = false;
                if (isDisplay) {
                    this.noticeEl.textContent =
                        "当前为“展示模式”。切换上方“运行模式”并选择 Python / JavaScript / HTML 即可在此处直接沙箱试运行（切换不会清空已写代码）。";
                    this._setStatus("idle", "仅展示");
                } else if (!langSupported) {
                    this.noticeEl.textContent =
                        "当前语言（" + (langLabel || lang || "未知") + "）仅支持展示；仅 Python / JavaScript / HTML 支持浏览器在线运行（切换不会清空已写代码）。";
                    this._setStatus("idle", "不支持运行");
                } else {
                    this.noticeEl.textContent =
                        "当前代码体积超过 128 KiB 运行上限，已暂停试运行，请精简后再试。";
                    this._setStatus("error", "超出上限");
                }
            }
            return;
        }

        if (this.noticeEl) this.noticeEl.hidden = true;
        if (this.runnerBody) this.runnerBody.hidden = false;

        var isHtml = lang === "html";
        if (this.stdinDetails) this.stdinDetails.hidden = isHtml;
        if (this.htmlSection) this.htmlSection.hidden = !isHtml;
        if (this.consoleTitleEl) {
            this.consoleTitleEl.textContent = isHtml ? "HTML 控制台输出" : "控制台输出";
        }
        if (this.statusEl && (this.statusEl.textContent === "仅展示" || this.statusEl.textContent === "不支持运行" || this.statusEl.textContent === "超出上限")) {
            this._setStatus("idle", "待运行");
        }
    };

    AdminCodeSplitController.prototype._run = function () {
        this._syncState(false);
        if (!this._isRunnableNow()) return;

        var engine = getEngine();
        if (!engine) {
            appendConsoleLine(this.consoleEl, "error", "执行引擎未就绪，请刷新后台页面后重试。");
            this._setStatus("error", "引擎缺失");
            return;
        }

        var lang = this._getLanguage();
        var isHtml = lang === "html";
        var title = (this.titleInput && this.titleInput.value.trim()) || this._getLanguageLabel() || lang;
        var stdinVal = (!isHtml && this.stdinInput) ? this.stdinInput.value : "";

        this._stopActiveRun(true);
        var mySeq = ++this._runSeq;
        this._clearOutput(false);
        this._setRunningUi(true);
        this._setStatus("running", isHtml ? "渲染预览中…" : "运行中…");

        var self = this;
        var hasOutput = false;
        var hasError = false;
        var endedEarly = false;

        engine.run({
            language: lang,
            code: this._getCode(),
            stdin: stdinVal,
            title: title,
            owner: this,
            previewHost: isHtml ? this.htmlPreviewHost : null,
            sandboxJsUrl: this.sandboxJsUrl,
            sandboxPyUrl: this.sandboxPyUrl,
            onEvent: function (ev) {
                if (self.destroyed || !ev || mySeq !== self._runSeq) return;
                if (ev.kind === "status") {
                    self._setStatus(ev.status || "running", ev.text || "运行中…");
                    if (ev.status === "loading") {
                        appendConsoleLine(self.consoleEl, "system", ev.text || "正在加载离线运行时…");
                    }
                } else if (ev.kind === "py_ready") {
                    self._setStatus("running", "运行中…");
                    appendConsoleLine(
                        self.consoleEl,
                        "system",
                        "离线 Python 3.14 运行时已就绪（" + String(ev.bootMs || 0) + " ms）"
                    );
                } else if (ev.kind === "html_ready") {
                    var ms = String(ev.runMs || 0);
                    self._setStatus("done", "已预览 · " + ms + " ms");
                    if (self.htmlMetaEl) self.htmlMetaEl.textContent = "沙箱已渲染 · " + ms + " ms";
                    self._setRunningUi(true);
                } else if (ev.kind === "stdout" || ev.kind === "stderr" || ev.kind === "error" || ev.kind === "truncated") {
                    hasOutput = true;
                    if (ev.kind === "error") hasError = true;
                    appendConsoleLine(self.consoleEl, ev.kind, ev.text);
                } else if (ev.kind === "timeout") {
                    endedEarly = true;
                    hasError = true;
                    appendConsoleLine(self.consoleEl, "error", ev.text || "执行超时，已终止。");
                    self._setRunningUi(false);
                    self._setStatus("timeout", "执行超时");
                    if (self.runMetaEl) self.runMetaEl.textContent = "已超时终止";
                } else if (ev.kind === "stopped") {
                    endedEarly = true;
                    appendConsoleLine(self.consoleEl, "system", ev.text || "已停止执行。");
                    self._setRunningUi(false);
                    self._setStatus("stopped", "已停止");
                    if (self.runMetaEl) self.runMetaEl.textContent = "已停止";
                } else if (ev.kind === "done") {
                    self._setRunningUi(false);
                    if (endedEarly) return;
                    var runMs = String(ev.runMs || 0);
                    if (!hasOutput && !hasError && !isHtml) {
                        appendConsoleLine(self.consoleEl, "system", "运行完成（无输出）· " + runMs + " ms");
                    }
                    if (hasError) {
                        self._setStatus("error", "运行出错 · " + runMs + " ms");
                        if (self.runMetaEl) self.runMetaEl.textContent = "出错 · " + runMs + " ms";
                    } else {
                        self._setStatus("done", "完成 · " + runMs + " ms");
                        if (self.runMetaEl) self.runMetaEl.textContent = "耗时 " + runMs + " ms";
                    }
                }
            }
        });
    };

    AdminCodeSplitController.prototype._enableAce = function () {
        if (this.destroyed || this.aceActive || this.aceMounting || !this.aceHost || !this.codeTextarea) {
            return;
        }
        var engine = getEngine();
        if (!engine) {
            if (this.editorBadge) this.editorBadge.textContent = "原生文本域（增强）";
            return;
        }
        this.aceMounting = true;
        if (this.editorBadge) this.editorBadge.textContent = "加载 Ace 中…";

        var self = this;
        engine.loadAce(this.aceBaseUrl).then(function (aceObj) {
            self.aceMounting = false;
            if (self.destroyed || !self.aceHost || !self.aceHost.isConnected) return;
            if (!aceObj) {
                if (self.editorBadge) this.editorBadge.textContent = "原生文本域（Ace 加载失败）";
                return;
            }
            try {
                self.aceHost.hidden = false;
                if (self.codeWrap) self.codeWrap.classList.add("is-ace-active");

                var editor = aceObj.edit(self.aceHost);
                var session = editor.getSession();
                session.setUseWorker(false);
                session.setMode(engine.getAceModeForLanguage(self._getLanguage()));
                session.setTabSize(4);
                session.setUseSoftTabs(true);
                editor.setTheme(engine.getAceThemeName());
                editor.setShowPrintMargin(false);
                editor.setOptions({
                    fontSize: "13.5px",
                    highlightActiveLine: true,
                    scrollPastEnd: 0.2
                });

                self.syncingToAce = true;
                editor.setValue(self.codeTextarea.value, -1);
                self.syncingToAce = false;

                session.on("change", function () {
                    if (self.syncingToAce || self.destroyed) return;
                    var nextVal = editor.getValue();
                    if (self.codeTextarea.value !== nextVal) {
                        self.syncingFromAce = true;
                        self.codeTextarea.value = nextVal;
                        dispatchNativeFieldEvents(self.codeTextarea);
                        self.syncingFromAce = false;
                    }
                    self._updateRestoreButton();
                    self._syncState(false);
                });

                editor.commands.addCommand({
                    name: "cbAdminCodeRunnerExecute",
                    bindKey: { win: "Ctrl-Enter", mac: "Command-Enter" },
                    exec: function () {
                        self._run();
                    }
                });

                self.aceEditor = editor;
                self.aceActive = true;
                liveAdminAceEditors.add(editor);
                ensureAdminThemeWatcher();

                if (self.aceToggleBtn) self.aceToggleBtn.setAttribute("aria-pressed", "true");
                if (self.aceToggleLabel) self.aceToggleLabel.textContent = "切回原生文本域";
                if (self.editorBadge) self.editorBadge.textContent = "Ace 编辑器";

                window.requestAnimationFrame(function () {
                    if (self.aceEditor && !self.destroyed) {
                        self.aceEditor.resize();
                        self.aceEditor.focus();
                    }
                });
            } catch (_) {
                self._disableAce();
                if (self.editorBadge) self.editorBadge.textContent = "原生文本域（增强）";
            }
        });
    };

    AdminCodeSplitController.prototype._disableAce = function () {
        if (this.aceEditor) {
            liveAdminAceEditors.delete(this.aceEditor);
            try {
                var latest = this.aceEditor.getValue();
                if (this.codeTextarea && this.codeTextarea.value !== latest) {
                    this.codeTextarea.value = latest;
                    dispatchNativeFieldEvents(this.codeTextarea);
                }
                this.aceEditor.destroy();
            } catch (_) {}
            this.aceEditor = null;
        }
        this.aceActive = false;
        this.aceMounting = false;
        if (this.aceHost) {
            this.aceHost.textContent = "";
            this.aceHost.hidden = true;
        }
        if (this.codeWrap) this.codeWrap.classList.remove("is-ace-active");
        if (this.aceToggleBtn) this.aceToggleBtn.setAttribute("aria-pressed", "false");
        if (this.aceToggleLabel) this.aceToggleLabel.textContent = "开启 Ace 增强";
        if (this.editorBadge) this.editorBadge.textContent = "原生文本域";
    };

    AdminCodeSplitController.prototype._bindEvents = function () {
        var self = this;
        var listenerOpts = this._ac ? { signal: this._ac.signal } : undefined;

        if (this.modeSelect) {
            this.modeSelect.addEventListener("change", function () {
                if (self.destroyed) return;
                self._syncState(true);
            }, listenerOpts);
        }
        if (this.langSelect) {
            this.langSelect.addEventListener("change", function () {
                if (self.destroyed) return;
                self._syncState(true);
            }, listenerOpts);
        }
        if (this.codeTextarea) {
            this.codeTextarea.addEventListener("input", function () {
                if (self.destroyed || self.syncingFromAce) return;
                if (self.aceActive && self.aceEditor && self.aceEditor.getValue() !== self.codeTextarea.value) {
                    self.syncingToAce = true;
                    self.aceEditor.setValue(self.codeTextarea.value, -1);
                    self.syncingToAce = false;
                }
                self._updateRestoreButton();
                self._syncState(false);
            }, listenerOpts);
            this.codeTextarea.addEventListener("keydown", function (ev) {
                if (self.destroyed) return;
                handleNativeTextareaKeydown(
                    ev,
                    self.codeTextarea,
                    function () { return self._getLanguage(); },
                    function () { self._run(); },
                    function () {
                        self._updateRestoreButton();
                        self._syncState(false);
                    }
                );
            }, listenerOpts);
        }
        if (this.aceToggleBtn) {
            this.aceToggleBtn.addEventListener("click", function () {
                if (self.destroyed) return;
                if (self.aceActive) {
                    self._disableAce();
                    if (self.codeTextarea) self.codeTextarea.focus();
                } else {
                    self._enableAce();
                }
            }, listenerOpts);
        }
        if (this.runBtn) {
            this.runBtn.addEventListener("click", function () {
                if (self.destroyed) return;
                self._run();
            }, listenerOpts);
        }
        if (this.stopBtn) {
            this.stopBtn.addEventListener("click", function () {
                if (self.destroyed) return;
                self._stopActiveRun(false);
                self._setStatus("stopped", "已停止");
            }, listenerOpts);
        }
        if (this.clearBtn) {
            this.clearBtn.addEventListener("click", function () {
                if (self.destroyed) return;
                self._clearOutput(true);
            }, listenerOpts);
        }
        if (this.restoreBtn) {
            this.restoreBtn.addEventListener("click", function () {
                if (self.destroyed || !self.codeTextarea) return;
                self.codeTextarea.value = self.initialCode;
                dispatchNativeFieldEvents(self.codeTextarea);
                if (self.aceActive && self.aceEditor) {
                    self.syncingToAce = true;
                    self.aceEditor.setValue(self.initialCode, -1);
                    self.syncingToAce = false;
                }
                self._updateRestoreButton();
                self._syncState(false);
            }, listenerOpts);
        }
    };

    AdminCodeSplitController.prototype.destroy = function () {
        this.destroyed = true;
        if (this._ac) {
            try { this._ac.abort(); } catch (_) {}
            this._ac = null;
        }
        this._stopActiveRun(true);
        this._disableAce();
    };

    function isSoftDeleted(root) {
        var child = root && root.closest ? root.closest("[data-streamfield-child]") : null;
        if (!child) return false;
        if (child.getAttribute("aria-hidden") === "true") return true;
        var delInput = child.querySelector('input[name$="-deleted"]');
        return !!(delInput && delInput.value === "1");
    }

    function isReadyToBind(root) {
        var langWrap = root.querySelector('[data-contentpath="language"]');
        var modeWrap = root.querySelector('[data-contentpath="mode"]');
        var codeWrap = root.querySelector('[data-contentpath="code"]');
        return !!(
            langWrap && langWrap.querySelector("select") &&
            modeWrap && modeWrap.querySelector("select") &&
            codeWrap && codeWrap.querySelector("textarea:not(.ace_text-input)")
        );
    }

    function scanAndMount(scope) {
        var container = scope || document;
        container.querySelectorAll("[data-cb-admin-code-split]").forEach(function (root) {
            if (controllers.has(root)) return;
            if (isSoftDeleted(root)) return;
            if (!isReadyToBind(root)) return;
            controllers.set(root, new AdminCodeSplitController(root));
        });
    }

    function cleanupOrResizeSplit(el) {
        var ctrl = controllers.get(el);
        if (!ctrl) return;
        // Wagtail Sequence.moveBlock() 移动块时会在同一批变更里触发 removedNodes + addedNodes，
        // 若节点仍在文档中（isConnected）切勿销毁重绑，避免事件重复绑定与编辑态丢失。
        if (el.isConnected && !isSoftDeleted(el)) {
            if (ctrl.aceActive && ctrl.aceEditor) {
                window.requestAnimationFrame(function () {
                    if (!ctrl.destroyed && ctrl.aceEditor) {
                        ctrl.aceEditor.resize();
                    }
                });
            }
            return;
        }
        ctrl.destroy();
        controllers.delete(el);
    }

    function cleanupRemoved(node) {
        if (!node || node.nodeType !== 1) return;
        if (node.hasAttribute && node.hasAttribute("data-cb-admin-code-split")) {
            cleanupOrResizeSplit(node);
        }
        if (node.querySelectorAll) {
            node.querySelectorAll("[data-cb-admin-code-split]").forEach(function (child) {
                cleanupOrResizeSplit(child);
            });
        }
    }

    function cleanupSoftDeleted(target) {
        if (!target || target.nodeType !== 1) return;
        if (target.hasAttribute && target.hasAttribute("data-cb-admin-code-split")) {
            cleanupOrResizeSplit(target);
        }
        if (target.querySelectorAll) {
            target.querySelectorAll("[data-cb-admin-code-split]").forEach(function (child) {
                cleanupOrResizeSplit(child);
            });
        }
    }

    function startObserver() {
        scanAndMount(document);
        if (typeof MutationObserver !== "function" || !document.body) return;
        var observer = new MutationObserver(function (mutations) {
            var shouldScan = false;
            for (var i = 0; i < mutations.length; i += 1) {
                var m = mutations[i];
                if (m.type === "attributes") {
                    cleanupSoftDeleted(m.target);
                } else {
                    if (m.removedNodes && m.removedNodes.length) {
                        m.removedNodes.forEach(cleanupRemoved);
                    }
                    if (m.addedNodes && m.addedNodes.length) {
                        shouldScan = true;
                    }
                }
            }
            if (shouldScan) {
                scanAndMount(document);
            }
        });
        observer.observe(document.body, {
            childList: true,
            subtree: true,
            attributes: true,
            attributeFilter: ["aria-hidden"]
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", startObserver);
    } else {
        startObserver();
    }
})(window, document);
