"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const JS_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_blocks/static/content_blocks/js/admin-vditor-markdown.js"
);
const CONTENT_BODY_CSS_PATH = path.resolve(
    __dirname,
    "../../myblog/static/css/content-body.css"
);
const ADMIN_SPLIT_CSS_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_blocks/static/content_blocks/css/admin-split-editors.css"
);

const vditorHelpers = require(JS_PATH);

function createMemoryStorage(initial = {}) {
    const map = new Map(Object.entries(initial));
    return {
        getItem(key) {
            return map.has(key) ? map.get(key) : null;
        },
        setItem(key, val) {
            map.set(key, String(val));
        },
        removeItem(key) {
            map.delete(key);
        },
        dump() {
            return Object.fromEntries(map.entries());
        }
    };
}

function createMockClassList() {
    const set = new Set();
    return {
        add(...names) {
            for (const n of names) if (n) set.add(n);
        },
        remove(...names) {
            for (const n of names) set.delete(n);
        },
        toggle(name, force) {
            if (force === undefined) {
                if (set.has(name)) {
                    set.delete(name);
                    return false;
                }
                set.add(name);
                return true;
            }
            if (force) {
                set.add(name);
                return true;
            }
            set.delete(name);
            return false;
        },
        contains(name) {
            return set.has(name);
        }
    };
}

function createMockElement(tagName, opts = {}) {
    const attrs = new Map(Object.entries(opts.attrs || {}));
    const listeners = { capture: new Map(), bubble: new Map() };
    const children = [];
    const styleProps = new Map();
    const style = {
        height: "",
        setProperty(name, value) {
            styleProps.set(name, String(value));
            if (name === "height") this.height = String(value);
        },
        removeProperty(name) {
            styleProps.delete(name);
            if (name === "height") this.height = "";
        },
        getPropertyValue(name) {
            if (name === "height") return this.height || "";
            return styleProps.get(name) || "";
        }
    };
    const el = {
        tagName: String(tagName || "DIV").toUpperCase(),
        id: opts.id || "",
        name: opts.name || "",
        value: opts.value || "",
        textContent: opts.textContent || "",
        innerHTML: "",
        hidden: Boolean(opts.hidden),
        disabled: Boolean(opts.disabled),
        isConnected: true,
        parentElement: null,
        dataset: Object.assign({}, opts.dataset || {}),
        style,
        classList: createMockClassList(),
        children,
        _selectors: Object.assign({}, opts.selectors || {}),
        _selectorAll: Object.assign({}, opts.selectorAll || {}),
        _dispatchedEvents: [],
        setAttribute(k, v) {
            attrs.set(k, String(v));
        },
        getAttribute(k) {
            return attrs.has(k) ? attrs.get(k) : null;
        },
        removeAttribute(k) {
            attrs.delete(k);
        },
        hasAttribute(k) {
            return attrs.has(k);
        },
        appendChild(child) {
            child.parentElement = el;
            children.push(child);
            return child;
        },
        insertAdjacentElement(_pos, node) {
            node.parentElement = el;
            children.push(node);
            return node;
        },
        querySelector(sel) {
            if (el._selectors[sel]) return el._selectors[sel];
            for (const c of children) {
                if (c.querySelector) {
                    const hit = c.querySelector(sel);
                    if (hit) return hit;
                }
            }
            return null;
        },
        querySelectorAll(sel) {
            if (el._selectorAll[sel]) return el._selectorAll[sel];
            return [];
        },
        closest(sel) {
            if (opts.closestMap && Object.prototype.hasOwnProperty.call(opts.closestMap, sel)) {
                return opts.closestMap[sel];
            }
            if (el.parentElement && typeof el.parentElement.closest === "function") {
                return el.parentElement.closest(sel);
            }
            return null;
        },
        addEventListener(type, fn, capture = false) {
            const bucket = capture ? listeners.capture : listeners.bubble;
            if (!bucket.has(type)) bucket.set(type, []);
            bucket.get(type).push(fn);
        },
        removeEventListener(type, fn, capture = false) {
            const bucket = capture ? listeners.capture : listeners.bubble;
            if (!bucket.has(type)) return;
            bucket.set(type, bucket.get(type).filter((item) => item !== fn));
        },
        dispatchEvent(evt) {
            const eventObj = Object.assign({
                defaultPrevented: false,
                propagationStopped: false,
                immediatePropagationStopped: false,
                preventDefault() {
                    this.defaultPrevented = true;
                },
                stopPropagation() {
                    this.propagationStopped = true;
                },
                stopImmediatePropagation() {
                    this.immediatePropagationStopped = true;
                    this.propagationStopped = true;
                }
            }, evt || {});
            el._dispatchedEvents.push(eventObj);

            const capHandlers = listeners.capture.get(eventObj.type) || [];
            for (const fn of capHandlers) {
                fn(eventObj);
                if (eventObj.immediatePropagationStopped) return !eventObj.defaultPrevented;
            }
            if (eventObj.propagationStopped) return !eventObj.defaultPrevented;

            const bubHandlers = listeners.bubble.get(eventObj.type) || [];
            for (const fn of bubHandlers) {
                fn(eventObj);
                if (eventObj.immediatePropagationStopped) return !eventObj.defaultPrevented;
            }
            return !eventObj.defaultPrevented;
        }
    };
    return el;
}

function setupWidgetHarness({ initialMarkdown = "", preferredMode = null, datasetMode = "sv" } = {}) {
    const storage = createMemoryStorage(preferredMode !== null ? { [vditorHelpers.MODE_STORAGE_KEY]: preferredMode } : {});
    const textarea = createMockElement("textarea", {
        id: "id_body",
        name: "body",
        value: initialMarkdown,
        dataset: {
            vditorCdn: "/static/vendor/vditor",
            vditorMode: datasetMode,
            vditorLocale: "zh_CN"
        }
    });
    const statusEl = createMockElement("div", { hidden: true });

    const editModeHint = createMockElement("div");
    const editModeToggleBtn = createMockElement("button", {
        attrs: { "data-type": "edit-mode" },
        closestMap: {}
    });
    editModeToggleBtn.closest = (sel) => (sel === '.vditor-toolbar button[data-type="edit-mode"]' ? editModeToggleBtn : null);

    const editModeWrap = createMockElement("div", {
        selectors: { ".vditor-hint": editModeHint }
    });
    editModeWrap.appendChild(editModeToggleBtn);
    editModeWrap.appendChild(editModeHint);

    const makeModeBtn = (mode) => {
        const btn = createMockElement("button", { attrs: { "data-mode": mode } });
        btn.closest = (sel) => (sel === ".vditor-toolbar button[data-mode]" ? btn : null);
        return btn;
    };
    const wysiwygBtn = makeModeBtn("wysiwyg");
    const irBtn = makeModeBtn("ir");
    const svBtn = makeModeBtn("sv");

    const editorEl = createMockElement("div", {
        selectors: {
            '.vditor-toolbar button[data-type="edit-mode"]': editModeToggleBtn,
            '.vditor-toolbar button[data-mode="sv"]': svBtn,
            '.vditor-toolbar button[data-mode="ir"]': irBtn
        },
        selectorAll: {
            '.vditor-toolbar button[data-mode="wysiwyg"]': [wysiwygBtn]
        }
    });
    for (const btn of [wysiwygBtn, irBtn, svBtn]) {
        btn.click = () => editorEl.dispatchEvent({ type: "click", target: btn });
    }

    const root = createMockElement("div", {
        selectors: {
            'textarea[name="body"]': textarea,
            "[data-cb-vditor-editor]": editorEl,
            "[data-cb-vditor-status]": statusEl
        }
    });

    let capturedOptions = null;
    let editorState = {
        value: initialMarkdown,
        selection: "",
        mode: "sv"
    };
    let mockVditorInstance = null;

    class MockVditor {
        constructor(el, options) {
            capturedOptions = options;
            editorState.value = options.value || "";
            editorState.mode = options.mode || "sv";
            mockVditorInstance = this;
            if (el && el.classList) {
                el.classList.add("vditor");
            }
            if (el && el.style && typeof options.height === "number") {
                el.style.setProperty("height", `${options.height}px`);
            }
            if (typeof options.after === "function") {
                options.after();
            }
        }
        getValue() {
            return editorState.value;
        }
        setValue(val) {
            editorState.value = String(val);
        }
        insertValue(val) {
            editorState.value += String(val);
        }
        insertMD(val) {
            editorState.value += String(val);
        }
        getSelection() {
            return editorState.selection;
        }
        deleteValue() {
            if (editorState.selection) {
                editorState.value = editorState.value.replace(editorState.selection, "");
                editorState.selection = "";
            }
        }
        getCurrentMode() {
            return editorState.mode;
        }
        focus() {}
    }

    const prevWindow = globalThis.window;
    const prevDocument = globalThis.document;

    const mockDoc = {
        documentElement: createMockElement("html"),
        body: createMockElement("body"),
        cookie: "",
        createElement(tag) {
            return createMockElement(tag);
        },
        querySelector() {
            return null;
        },
        getElementById() {
            return null;
        }
    };

    globalThis.document = mockDoc;
    globalThis.window = {
        document: mockDoc,
        localStorage: storage,
        Vditor: MockVditor,
        Event: globalThis.Event,
        innerWidth: 1440,
        innerHeight: 778
    };

    // 模拟 Vditor 内部气泡阶段模式切换监听（只有未被 capture 拦截才会执行）
    editorEl.addEventListener("click", (e) => {
        const modeBtn = e.target && e.target.closest && e.target.closest(".vditor-toolbar button[data-mode]");
        if (modeBtn) {
            editorState.mode = modeBtn.getAttribute("data-mode");
        }
    }, false);

    const widget = new vditorHelpers.BoundVditorMarkdownWidget(root, "body");

    function cleanup() {
        globalThis.window = prevWindow;
        globalThis.document = prevDocument;
    }

    return {
        widget,
        root,
        textarea,
        statusEl,
        editorEl,
        storage,
        editModeToggleBtn,
        editModeHint,
        wysiwygBtn,
        irBtn,
        svBtn,
        editorState,
        get capturedOptions() {
            return capturedOptions;
        },
        get vditor() {
            return mockVditorInstance;
        },
        cleanup
    };
}

test("mode preference: defaults to sv and only accepts sv or ir", () => {
    const emptyStorage = createMemoryStorage();
    assert.equal(vditorHelpers.readPreferredVditorMode(emptyStorage), null);
    assert.equal(vditorHelpers.resolveInitialVditorMode("# Hello", { storage: emptyStorage }).mode, "sv");

    assert.equal(vditorHelpers.writePreferredVditorMode("ir", emptyStorage), true);
    assert.equal(vditorHelpers.readPreferredVditorMode(emptyStorage), "ir");
    assert.equal(vditorHelpers.resolveInitialVditorMode("# Hello", { storage: emptyStorage }).mode, "ir");

    assert.equal(vditorHelpers.writePreferredVditorMode("sv", emptyStorage), true);
    assert.equal(vditorHelpers.readPreferredVditorMode(emptyStorage), "sv");

    // 拒绝非法值（含 wysiwyg）
    assert.equal(vditorHelpers.writePreferredVditorMode("wysiwyg", emptyStorage), false);
    assert.equal(vditorHelpers.writePreferredVditorMode("preview", emptyStorage), false);
    assert.equal(vditorHelpers.readPreferredVditorMode(emptyStorage), "sv");

    const badStorage = createMemoryStorage({ [vditorHelpers.MODE_STORAGE_KEY]: "wysiwyg" });
    assert.equal(vditorHelpers.readPreferredVditorMode(badStorage), null);
    assert.equal(vditorHelpers.resolveInitialVditorMode("plain text", { storage: badStorage }).mode, "sv");

    const throwingStorage = {
        getItem() {
            throw new Error("QuotaExceededError");
        },
        setItem() {
            throw new Error("QuotaExceededError");
        }
    };
    assert.equal(vditorHelpers.readPreferredVditorMode(throwingStorage), null);
    assert.equal(vditorHelpers.writePreferredVditorMode("ir", throwingStorage), false);
    assert.equal(vditorHelpers.resolveInitialVditorMode("plain text", { storage: throwingStorage }).mode, "sv");
});

test("IR safety guard: allows clean Markdown and whitelisted semantic spans", () => {
    const cleanDoc = [
        "# 章节标题",
        "",
        "这是一段普通文本，包含 **加粗**、*斜体*、价格 $99 与转义 \\$100。",
        "包含合法语义色：<span class=\"cb-semantic-red\">重点</span> 和 <span class=\"cb-semantic-blue\">参考</span><br>",
        "自动链接：<https://example.com/docs>",
        "",
        "行内代码不应误报：`<div>$E=mc^2$ asset://image/abc</div>`",
        "",
        "```python",
        "# 代码块里的符号也不应误报",
        "html = '<table><td rowspan=\"2\">$x$</td></table>'",
        "marker = '::: align-center'",
        "```",
        "",
        "| 字段 | 说明 |",
        "| --- | --- |",
        "| mode | sv / ir |"
    ].join("\n");

    const result = vditorHelpers.detectComplexMarkdownForIr(cleanDoc);
    assert.equal(result.safe, true);
    assert.deepEqual(result.reasons, []);
    assert.equal(result.message, "");
});

test("IR safety guard: blocks all 6 complex Markdown categories", () => {
    // 1. ::: 容器块
    const rDirective = vditorHelpers.detectComplexMarkdownForIr("::: align-center\n居中文本\n:::");
    assert.equal(rDirective.safe, false);
    assert.ok(rDirective.reasons.includes("directive"));

    // 2. rowspan / colspan
    const rSpan = vditorHelpers.detectComplexMarkdownForIr("<table><tr><th rowspan=\"2\">模块</th><td colspan=\"2\">内容</td></tr></table>");
    assert.equal(rSpan.safe, false);
    assert.ok(rSpan.reasons.includes("table_span"));

    // 3. mermaid
    const rMermaid = vditorHelpers.detectComplexMarkdownForIr("```mermaid\nflowchart LR\nA --> B\n```");
    assert.equal(rMermaid.safe, false);
    assert.ok(rMermaid.reasons.includes("mermaid"));

    // 4. math（行内、块级、围栏）
    const rInlineMath = vditorHelpers.detectComplexMarkdownForIr("质能方程 $E = mc^2$ 很重要。");
    assert.equal(rInlineMath.safe, false);
    assert.ok(rInlineMath.reasons.includes("math"));

    const rBlockMath = vditorHelpers.detectComplexMarkdownForIr("$$\n\\sum_{i=1}^n x_i\n$$");
    assert.equal(rBlockMath.safe, false);
    assert.ok(rBlockMath.reasons.includes("math"));

    const rFenceMath = vditorHelpers.detectComplexMarkdownForIr("```math\nx^2 + y^2 = z^2\n```");
    assert.equal(rFenceMath.safe, false);
    assert.ok(rFenceMath.reasons.includes("math"));

    // 5. asset://
    const rAsset = vditorHelpers.detectComplexMarkdownForIr("![图注](asset://image/12345678-1234-1234-1234-123456789abc)");
    assert.equal(rAsset.safe, false);
    assert.ok(rAsset.reasons.includes("asset_uri"));

    // 6. 未知 raw HTML（含非白名单 span、内联 style、多余属性、未闭合语义 span）
    for (const htmlSample of [
        "<div>自定义容器</div>",
        "<details><summary>展开</summary>内容</details>",
        "<span style=\"color:red\">内联样式</span>",
        "<span class=\"cb-semantic-purple\">非白名单色</span>",
        "<span class=\"cb-semantic-red\" onclick=\"alert(1)\">带事件属性</span>",
        "<span class=\"cb-semantic-red\">未闭合语义标签",
        "孤立闭合</span>"
    ]) {
        const res = vditorHelpers.detectComplexMarkdownForIr(htmlSample);
        assert.equal(res.safe, false, `expected blocked for: ${htmlSample}`);
        assert.ok(res.reasons.includes("raw_html"), `expected raw_html reason for: ${htmlSample}`);
    }
});

test("resolveInitialVditorMode falls back to sv when preference is ir but content is complex", () => {
    const storage = createMemoryStorage({ [vditorHelpers.MODE_STORAGE_KEY]: "ir" });
    const complex = "::: align-center\n居中\n:::\n![图](asset://image/12345678-1234-1234-1234-123456789abc)";
    const resolved = vditorHelpers.resolveInitialVditorMode(complex, { storage });
    assert.equal(resolved.mode, "sv");
    assert.equal(resolved.forcedFallback, true);
    assert.ok(resolved.check.reasons.includes("directive"));
    assert.ok(resolved.check.reasons.includes("asset_uri"));
    assert.ok(resolved.message.includes("SV"));
    // 不覆盖本地偏好，下一篇普通文档仍按偏好运行
    assert.equal(storage.getItem(vditorHelpers.MODE_STORAGE_KEY), "ir");
});

test("semantic color helper: enforces five-color whitelist, avoids nesting, and escapes raw HTML", () => {
    const expected = [
        ["red", "cb-semantic-red"],
        ["orange", "cb-semantic-orange"],
        ["yellow", "cb-semantic-yellow"],
        ["green", "cb-semantic-green"],
        ["blue", "cb-semantic-blue"]
    ];
    for (const [shortKey, cls] of expected) {
        assert.equal(vditorHelpers.normalizeSemanticColorClass(shortKey), cls);
        assert.equal(vditorHelpers.normalizeSemanticColorClass(cls), cls);
        assert.equal(
            vditorHelpers.wrapSemanticColor("关键结论", shortKey),
            `<span class="${cls}">关键结论</span>`
        );
    }

    // 拒绝非法色名与注入尝试
    assert.equal(vditorHelpers.normalizeSemanticColorClass("purple"), null);
    assert.equal(vditorHelpers.normalizeSemanticColorClass("cb-semantic-bg-red"), null);
    assert.equal(vditorHelpers.normalizeSemanticColorClass('red" onclick="alert(1)'), null);
    assert.equal(vditorHelpers.wrapSemanticColor("文本", "purple"), null);

    // 空文本使用安全占位，且不含内联 style
    const fallbackWrapped = vditorHelpers.wrapSemanticColor("   ", "yellow");
    assert.match(fallbackWrapped, /^<span class="cb-semantic-yellow">[^<>]+<\/span>$/);
    assert.equal(fallbackWrapped.includes("style="), false);

    // 替换语义色不嵌套
    const replaced = vditorHelpers.wrapSemanticColor('<span class="cb-semantic-red">原重点</span>', "blue");
    assert.equal(replaced, '<span class="cb-semantic-blue">原重点</span>');

    // 清除语义色
    assert.equal(
        vditorHelpers.stripSemanticColorWrapper('前缀 <span class="cb-semantic-green">强调</span> 与 <span class="cb-semantic-orange">提醒</span>'),
        "前缀 强调 与 提醒"
    );

    // 转义尖括号防止 raw HTML / XSS 注入
    assert.equal(
        vditorHelpers.wrapSemanticColor('<img src=x onerror="alert(1)">', "red"),
        '<span class="cb-semantic-red">&lt;img src=x onerror="alert(1)"&gt;</span>'
    );
});

test("BoundVditorMarkdownWidget: default sv, official edit-mode toolbar, IR block on complex content, and textarea sync", async () => {
    const complexMd = "# 标题\n\n```mermaid\nflowchart LR\nA-->B\n```\n";
    const h = setupWidgetHarness({ initialMarkdown: complexMd, preferredMode: null });
    try {
        assert.equal(h.capturedOptions.mode, "sv");
        assert.ok(h.capturedOptions.toolbar.includes("edit-mode"));

        const semanticToolbarItem = h.capturedOptions.toolbar.find(
            (item) => item && typeof item === "object" && item.name === "cb-semantic-color"
        );
        assert.ok(semanticToolbarItem, "semantic color toolbar dropdown should be registered");
        assert.equal(semanticToolbarItem.toolbar.length, 6);

        // wysiwyg 按钮被隐藏禁用
        assert.equal(h.wysiwygBtn.hidden, true);
        assert.equal(h.wysiwygBtn.disabled, true);

        // 点击 IR 按钮 -> 复杂正文被阻止并提示 warning
        const allowed = h.editorEl.dispatchEvent({ type: "click", target: h.irBtn });
        assert.equal(allowed, false);
        assert.equal(h.editorState.mode, "sv");
        assert.equal(h.widget.currentMode, "sv");
        assert.equal(h.statusEl.hidden, false);
        assert.equal(h.statusEl.classList.contains("is-warning"), true);
        assert.ok(h.statusEl.textContent.includes("Mermaid"));
        assert.equal(h.storage.getItem(vditorHelpers.MODE_STORAGE_KEY), null);

        // 快捷键 Alt+Ctrl+Digit8 (IR) 同样被阻止
        const hotkeyIr = h.editorEl.dispatchEvent({
            type: "keydown",
            ctrlKey: true,
            altKey: true,
            shiftKey: false,
            code: "Digit8"
        });
        assert.equal(hotkeyIr, false);
        assert.equal(h.editorState.mode, "sv");

        // 快捷键 Alt+Ctrl+Digit7 (WYSIWYG) 一律阻止
        const hotkeyWysiwyg = h.editorEl.dispatchEvent({
            type: "keydown",
            ctrlKey: true,
            altKey: true,
            shiftKey: false,
            code: "Digit7"
        });
        assert.equal(hotkeyWysiwyg, false);
        assert.ok(h.statusEl.textContent.includes("WYSIWYG"));

        // 替换为普通 Markdown 后允许切换到 IR，写入偏好并同步 textarea
        h.widget.setState("# 简洁正文\n\n普通段落");
        const allowedClean = h.editorEl.dispatchEvent({ type: "click", target: h.irBtn });
        assert.equal(allowedClean, true);
        assert.equal(h.editorState.mode, "ir");
        assert.equal(h.widget.currentMode, "ir");
        assert.equal(h.storage.getItem(vditorHelpers.MODE_STORAGE_KEY), "ir");

        await new Promise((r) => setTimeout(r, 10));
        assert.equal(h.textarea.value, "# 简洁正文\n\n普通段落");

        // 语义色按钮插入并同步 textarea
        h.editorState.selection = "普通段落";
        semanticToolbarItem.toolbar[0].click(); // cb-semantic-red
        assert.ok(h.textarea.value.includes('<span class="cb-semantic-red">普通段落</span>'));

        // 上传中锁定 edit-mode 切换
        h.widget._adjustLocalPendingUploads(1);
        assert.equal(h.root.getAttribute("data-cb-vditor-uploading"), "true");
        const blockedWhileUploading = h.editorEl.dispatchEvent({ type: "click", target: h.svBtn });
        assert.equal(blockedWhileUploading, false);
        assert.ok(h.statusEl.textContent.includes("上传中"));

        h.widget._adjustLocalPendingUploads(-1);
        assert.equal(h.root.hasAttribute("data-cb-vditor-uploading"), false);

        // input 回调仍正确同步 textarea 且剥离临时上传占位符
        h.capturedOptions.input("更新内容 <!--cb-vditor-upload:abc123-->");
        assert.equal(h.textarea.value, "更新内容 ");
    } finally {
        h.cleanup();
    }
});

test("BoundVditorMarkdownWidget: ir preference falls back to sv on complex initial doc with warning", () => {
    const h = setupWidgetHarness({
        initialMarkdown: "查看附件 [PDF](asset://document/12345678-1234-1234-1234-123456789abc)",
        preferredMode: "ir"
    });
    try {
        assert.equal(h.capturedOptions.mode, "sv");
        assert.equal(h.widget.currentMode, "sv");
        assert.equal(h.statusEl.hidden, false);
        assert.equal(h.statusEl.classList.contains("is-warning"), true);
        assert.ok(h.statusEl.textContent.includes("asset://"));
    } finally {
        h.cleanup();
    }
});

test("BoundVditorMarkdownWidget: ir preference opens in ir for clean Markdown", () => {
    const h = setupWidgetHarness({
        initialMarkdown: "# 干净文档\n\n<span class=\"cb-semantic-green\">允许语义色</span>",
        preferredMode: "ir"
    });
    try {
        assert.equal(h.capturedOptions.mode, "ir");
        assert.equal(h.widget.currentMode, "ir");
        assert.equal(h.statusEl.hidden, true);
    } finally {
        h.cleanup();
    }
});

test("IR safety guard edge cases: fences, backticks, LaTeX, case-sensitive class, and URL dollar signs", () => {
    // 1. 未闭合代码围栏不得吞噬后续数学公式与 raw HTML
    const rUnclosed = vditorHelpers.detectComplexMarkdownForIr("```python\n$x$\n<div>\n");
    assert.equal(rUnclosed.safe, false);
    assert.ok(rUnclosed.reasons.includes("math"));
    assert.ok(rUnclosed.reasons.includes("raw_html"));

    const rUnclosedMermaid = vditorHelpers.detectComplexMarkdownForIr("```mermaid\nflowchart LR\nA-->B\n");
    assert.equal(rUnclosedMermaid.safe, false);
    assert.ok(rUnclosedMermaid.reasons.includes("mermaid"));

    // 2. 反引号围栏 info string 中含反引号时不视为围栏起始
    const rBadInfo = vditorHelpers.detectComplexMarkdownForIr("```js `x`\n<div>raw</div>\n```");
    assert.equal(rBadInfo.safe, false);
    assert.ok(rBadInfo.reasons.includes("raw_html"));

    // 3. 闭合围栏行含尾随文本时不得闭合围栏
    const rTrailingCloseOpen = vditorHelpers.detectComplexMarkdownForIr("```python\n$x$\n``` not-a-close\n<div>raw</div>");
    assert.equal(rTrailingCloseOpen.safe, false);
    assert.ok(rTrailingCloseOpen.reasons.includes("math"));
    assert.ok(rTrailingCloseOpen.reasons.includes("raw_html"));

    const rTrailingCloseThenClosed = vditorHelpers.detectComplexMarkdownForIr(
        "```python\n$x$\n``` not-a-close\n<div>still inside fence</div>\n```"
    );
    assert.equal(rTrailingCloseThenClosed.safe, true);

    // 4. 未配对行内反引号不得吞噬后续 raw HTML；双反引号精确配对正常放行
    const rUnpairedTick = vditorHelpers.detectComplexMarkdownForIr("前缀 ` 未闭合反引号 <div>raw</div>");
    assert.equal(rUnpairedTick.safe, false);
    assert.ok(rUnpairedTick.reasons.includes("raw_html"));

    const rMixedTicks = vditorHelpers.detectComplexMarkdownForIr("`ok` 之后 ` 未配对 <div>raw</div>");
    assert.equal(rMixedTicks.safe, false);
    assert.ok(rMixedTicks.reasons.includes("raw_html"));

    const rDoubleTickCode = vditorHelpers.detectComplexMarkdownForIr("行内代码 ``foo `<div>$x$</div>` bar`` 安全。");
    assert.equal(rDoubleTickCode.safe, true);

    // 5. LaTeX \(...\) 与 \[...\] 公式检测，且转义 \\(...\\) 不误报
    const rLatexInline = vditorHelpers.detectComplexMarkdownForIr("行内公式 \\(a^2 + b^2 = c^2\\) 成立。");
    assert.equal(rLatexInline.safe, false);
    assert.ok(rLatexInline.reasons.includes("math"));

    const rLatexBlock = vditorHelpers.detectComplexMarkdownForIr("\\[\n\\int_0^1 x^2 dx = \\frac{1}{3}\n\\]");
    assert.equal(rLatexBlock.safe, false);
    assert.ok(rLatexBlock.reasons.includes("math"));

    const rEscapedParen = vditorHelpers.detectComplexMarkdownForIr("转义括号 \\\\(不是公式\\\\) 与 \\\\[也不是\\\\]。");
    assert.equal(rEscapedParen.safe, true);

    // 6. 大写或混合大小写语义类名触发 raw_html（与后端 sanitizer.py 大小写敏感白名单一致）
    for (const badCase of [
        '<span class="CB-SEMANTIC-RED">大写类名</span>',
        '<span class="Cb-Semantic-Blue">混合大小写</span>'
    ]) {
        const res = vditorHelpers.detectComplexMarkdownForIr(badCase);
        assert.equal(res.safe, false, `expected raw_html for ${badCase}`);
        assert.ok(res.reasons.includes("raw_html"));
    }

    // 7. URL 中的 $ 不误报 math；但 asset:// 仍被捕获
    const rUrlDollar = vditorHelpers.detectComplexMarkdownForIr(
        "参考链接 https://example.com/a$b$c 与 [文档](https://example.com/x$y$z) 说明。"
    );
    assert.equal(rUrlDollar.safe, true);

    const rAssetDollar = vditorHelpers.detectComplexMarkdownForIr("![img](asset://image/a$b$c)");
    assert.equal(rAssetDollar.safe, false);
    assert.ok(rAssetDollar.reasons.includes("asset_uri"));

    // 8. 闭合 $ 前带转义反斜杠（偶数个反斜杠不转义 $，奇数个反斜杠才转义 $）
    const rEscapedBackslashMath = vditorHelpers.detectComplexMarkdownForIr("公式 $a\\\\$ 结束。");
    assert.equal(rEscapedBackslashMath.safe, false);
    assert.ok(rEscapedBackslashMath.reasons.includes("math"));

    const rBlockEscapedBackslashMath = vditorHelpers.detectComplexMarkdownForIr("行内双美元 $$a\\\\$$ 结束。");
    assert.equal(rBlockEscapedBackslashMath.safe, false);
    assert.ok(rBlockEscapedBackslashMath.reasons.includes("math"));

    const rOddBackslashDollar = vditorHelpers.detectComplexMarkdownForIr("非公式 $a\\$ 普通文本。");
    assert.equal(rOddBackslashDollar.safe, true);

    // 9. 引用块内嵌围栏（> ```mermaid / > > ```math）及离开引用块后不再吞噬正文
    const rQuotedMermaid = vditorHelpers.detectComplexMarkdownForIr("> ```mermaid\n> A-->B\n> ```");
    assert.equal(rQuotedMermaid.safe, false);
    assert.ok(rQuotedMermaid.reasons.includes("mermaid"));

    const rNestedQuotedMath = vditorHelpers.detectComplexMarkdownForIr("> > ```math\n> > x^2 + y^2\n> > ```");
    assert.equal(rNestedQuotedMath.safe, false);
    assert.ok(rNestedQuotedMath.reasons.includes("math"));

    const rQuotedUnclosedThenHtml = vditorHelpers.detectComplexMarkdownForIr("> ```python\n> x = 1\n\n<div>outside</div>");
    assert.equal(rQuotedUnclosedThenHtml.safe, false);
    assert.ok(rQuotedUnclosedThenHtml.reasons.includes("raw_html"));
});

test("BoundVditorMarkdownWidget.setState in ir mode switches to sv BEFORE setValue, preserves preference, and ignores upload lock", () => {
    const h = setupWidgetHarness({
        initialMarkdown: "# 干净初始正文",
        preferredMode: "ir"
    });
    try {
        assert.equal(h.widget.currentMode, "ir");
        assert.equal(h.editorState.mode, "ir");
        assert.equal(h.storage.getItem(vditorHelpers.MODE_STORAGE_KEY), "ir");

        const events = [];
        const origSetValue = h.vditor.setValue.bind(h.vditor);
        h.vditor.setValue = (val, clearStack) => {
            events.push({ type: "setValue", modeAtCall: h.editorState.mode, val });
            return origSetValue(val, clearStack);
        };
        const origSvClick = h.svBtn.click;
        h.svBtn.click = () => {
            events.push({ type: "svClick", modeBefore: h.editorState.mode });
            return origSvClick();
        };

        // 即使存在进行中的上传任务，setState 载入复杂正文时也必须安全回落至 SV
        h.widget._adjustLocalPendingUploads(1);
        const complexDoc = "::: align-center\n复杂容器\n:::\n$E = mc^2$";
        h.widget.setState(complexDoc);

        assert.equal(events.length, 2);
        assert.equal(events[0].type, "svClick");
        assert.equal(events[1].type, "setValue");
        assert.equal(events[1].modeAtCall, "sv", "setValue must run AFTER switching out of ir mode");
        assert.equal(h.editorState.mode, "sv");
        assert.equal(h.widget.currentMode, "sv");
        assert.equal(h.storage.getItem(vditorHelpers.MODE_STORAGE_KEY), "ir", "must preserve user ir preference");
        assert.equal(h.textarea.value, complexDoc);
        assert.equal(h.statusEl.hidden, false);
        assert.equal(h.statusEl.classList.contains("is-warning"), true);

        // 清理上传计数，确认 _programmaticSvFallback 已正确复位
        assert.equal(h.widget._programmaticSvFallback, false);
        h.widget._adjustLocalPendingUploads(-1);
    } finally {
        h.cleanup();
    }
});

test("semantic color helper & widget reject inline code, code fences, and bare URLs", () => {
    for (const unsafeText of [
        "`inlineCode`",
        "``code with `tick` inside``",
        "```js\nconst a = 1;\n```",
        "~~~\nblock\n~~~",
        "https://example.com/docs?q=1",
        "http://example.com",
        "mailto:test@example.com",
        "asset://image/12345678-1234-1234-1234-123456789abc",
        "<https://example.com>",
        "<http://example.com/docs>",
        "<mailto:test@example.com>"
    ]) {
        assert.equal(vditorHelpers.wrapSemanticColor(unsafeText, "red"), null, `should reject: ${unsafeText}`);
    }

    // 不平衡嵌套语义 span 不得残留孤立 <span>，同时保留非语义 span
    assert.equal(
        vditorHelpers.stripSemanticColorWrapper('<span class="cb-semantic-red">a <span class="cb-semantic-blue">b</span>'),
        "a b"
    );
    assert.equal(
        vditorHelpers.stripSemanticColorWrapper('<span class="cb-semantic-red">a <span class="hljs-keyword">b</span> c</span>'),
        'a <span class="hljs-keyword">b</span> c'
    );
    assert.equal(
        vditorHelpers.stripSemanticColorWrapper('<span class="hljs-keyword">const</span>'),
        '<span class="hljs-keyword">const</span>'
    );

    const h = setupWidgetHarness({ initialMarkdown: "示例 `foo` 与 https://example.com", preferredMode: "ir" });
    try {
        const before = h.vditor.getValue();
        h.editorState.selection = "`foo`";
        assert.equal(h.widget._applySemanticColor("cb-semantic-red"), null);
        assert.equal(h.vditor.getValue(), before);
        assert.equal(h.statusEl.hidden, false);
        assert.equal(h.statusEl.classList.contains("is-warning"), true);

        h.editorState.selection = "https://example.com";
        assert.equal(h.widget._applySemanticColor("cb-semantic-blue"), null);
        assert.equal(h.vditor.getValue(), before);
    } finally {
        h.cleanup();
    }
});

test("_insertInlineHtmlSafely: prevents blind first-match corruption and restores beforeVal on IR failure", () => {
    // 1. SV 模式无活跃 DOM 选区但存在重复选中文本：绝不盲目替换全文首处匹配
    const dupDoc = "# 重点\n\n正文中的第二个 重点 词项。";
    const hSv = setupWidgetHarness({ initialMarkdown: dupDoc, preferredMode: "sv" });
    try {
        hSv.editorState.selection = "重点";
        const ok = hSv.widget._insertInlineHtmlSafely('<span class="cb-semantic-red">重点</span>');
        assert.equal(ok, false);
        assert.equal(hSv.vditor.getValue(), dupDoc);
        assert.equal(hSv.textarea.value, dupDoc);
        assert.equal(hSv.statusEl.hidden, false);
        assert.equal(hSv.statusEl.classList.contains("is-warning"), true);

        // 无选区时允许在末尾追加安全占位
        hSv.editorState.selection = "";
        const okAppend = hSv.widget._insertInlineHtmlSafely('<span class="cb-semantic-blue">参考内容</span>');
        assert.equal(okAppend, true);
        assert.ok(hSv.vditor.getValue().endsWith('<span class="cb-semantic-blue">参考内容</span>'));
    } finally {
        hSv.cleanup();
    }

    // 2. IR 模式 insertMD 抛异常时回滚 deleteValue 删除的原文，且不触发末尾追加
    const irDoc = "第一段 关键句 结尾。";
    const hIr = setupWidgetHarness({ initialMarkdown: irDoc, preferredMode: "ir" });
    try {
        hIr.editorState.selection = "关键句";
        hIr.vditor.insertMD = () => {
            throw new Error("IR insert failed");
        };
        const ok = hIr.widget._insertInlineHtmlSafely('<span class="cb-semantic-red">关键句</span>');
        assert.equal(ok, false);
        assert.equal(hIr.vditor.getValue(), irDoc, "beforeVal must be restored without data loss or duplicate append");
        assert.equal(hIr.statusEl.classList.contains("is-warning"), true);

        // IR 模式 insertMD 静默空操作时同样回滚 deleteValue
        hIr.editorState.selection = "关键句";
        hIr.vditor.insertMD = () => {};
        const okNoop = hIr.widget._insertInlineHtmlSafely('<span class="cb-semantic-green">关键句</span>');
        assert.equal(okNoop, false);
        assert.equal(hIr.vditor.getValue(), irDoc);
    } finally {
        hIr.cleanup();
    }
});

test("_insertInlineHtmlSafely: IR re-apply identical snippet succeeds without paste fallthrough or duplication", () => {
    const initialDoc = '前缀 <span class="cb-semantic-red">重点</span>';
    const snippet = '<span class="cb-semantic-red">重点</span>';
    const h = setupWidgetHarness({ initialMarkdown: initialDoc, preferredMode: "ir" });
    try {
        let pasteCount = 0;
        const mockEditable = createMockElement("div");
        mockEditable.contains = () => true;
        mockEditable.addEventListener("paste", () => {
            pasteCount += 1;
            h.editorState.value += snippet;
        });
        h.widget._findVisibleEditableEl = () => mockEditable;
        globalThis.window.DataTransfer = class {
            constructor() {
                this.data = {};
            }
            setData(k, v) {
                this.data[k] = v;
            }
        };
        globalThis.window.ClipboardEvent = class {
            constructor(type, init) {
                this.type = type;
                this.clipboardData = init && init.clipboardData;
            }
        };
        globalThis.window.getSelection = () => ({ rangeCount: 1, anchorNode: mockEditable });

        h.editorState.selection = snippet;
        const ok = h.widget._insertInlineHtmlSafely(snippet);
        assert.equal(ok, true);
        assert.equal(pasteCount, 0, "must not fall through to paste fallback when deleteValue+insertMD succeeded");
        assert.equal(h.vditor.getValue(), initialDoc, "must not duplicate snippet on identical re-apply");
        assert.equal(h.textarea.value, initialDoc);
        assert.equal(h.statusEl.hidden, true);
        assert.equal(h.statusEl.classList.contains("is-warning"), false);
    } finally {
        h.cleanup();
    }
});

test("BoundVditorMarkdownWidget.setState in ir mode defers setValue if fallback to sv fails (missing svBtn or mode stays ir)", async () => {
    const complexDoc = "::: align-center\n复杂内容\n:::\n$E = mc^2$";

    // 场景 1：缺少 SV 按钮
    const hMissing = setupWidgetHarness({ initialMarkdown: "# 初始干净正文", preferredMode: "ir" });
    try {
        delete hMissing.editorEl._selectors['.vditor-toolbar button[data-mode="sv"]'];
        let setValueCalls = 0;
        const origSetValue = hMissing.vditor.setValue.bind(hMissing.vditor);
        hMissing.vditor.setValue = (val, clearStack) => {
            setValueCalls += 1;
            return origSetValue(val, clearStack);
        };

        hMissing.widget.setState(complexDoc);
        assert.equal(setValueCalls, 0, "must not call editor.setValue while still in ir mode");
        assert.equal(hMissing.vditor.getValue(), "# 初始干净正文");
        assert.equal(hMissing.textarea.value, complexDoc);
        assert.equal(hMissing.widget.pendingValue, complexDoc);
        assert.equal(hMissing.widget.currentMode, "ir");
        assert.equal(hMissing.storage.getItem(vditorHelpers.MODE_STORAGE_KEY), "ir");
        assert.equal(hMissing.statusEl.hidden, false);
        assert.equal(hMissing.statusEl.classList.contains("is-warning"), true);
    } finally {
        hMissing.cleanup();
    }

    // 场景 2：点击 SV 按钮但 getCurrentMode() 仍停留在 ir（未同步切出 IR）
    const hStuck = setupWidgetHarness({ initialMarkdown: "# 初始干净正文", preferredMode: "ir" });
    try {
        let svClicked = false;
        let setValueCalls = 0;
        const origSvClick = hStuck.svBtn.click;
        hStuck.svBtn.click = () => {
            svClicked = true;
            return origSvClick();
        };
        hStuck.vditor.getCurrentMode = () => "ir";
        const origSetValue = hStuck.vditor.setValue.bind(hStuck.vditor);
        hStuck.vditor.setValue = (val, clearStack) => {
            setValueCalls += 1;
            return origSetValue(val, clearStack);
        };

        hStuck.widget.setState(complexDoc);
        await new Promise((r) => setTimeout(r, 10));

        assert.equal(svClicked, true);
        assert.equal(setValueCalls, 0, "must not call editor.setValue when live mode remains ir");
        assert.equal(hStuck.vditor.getValue(), "# 初始干净正文");
        assert.equal(hStuck.textarea.value, complexDoc, "deferred textarea value must not be overwritten asynchronously");
        assert.equal(hStuck.widget.pendingValue, complexDoc);
        assert.equal(hStuck.widget.currentMode, "ir");
        assert.equal(hStuck.storage.getItem(vditorHelpers.MODE_STORAGE_KEY), "ir");
        assert.equal(hStuck.statusEl.hidden, false);
        assert.equal(hStuck.statusEl.classList.contains("is-warning"), true);
    } finally {
        hStuck.cleanup();
    }
});

test("CSS semantic contract: content-body drops dead bg/fg classes and admin-split-editors covers all light/dark Draftail+Vditor themes", () => {
    const contentBodyCss = fs.readFileSync(CONTENT_BODY_CSS_PATH, "utf8");
    assert.equal(/\.cb-semantic-(?:bg|fg)-/.test(contentBodyCss), false, "content-body.css must not keep dead .cb-semantic-bg-* / .cb-semantic-fg-* rules");
    for (const color of ["red", "orange", "yellow", "green", "blue"]) {
        assert.ok(contentBodyCss.includes(`.cb-semantic-${color}`), `content-body.css must keep .cb-semantic-${color}`);
    }

    const adminCss = fs.readFileSync(ADMIN_SPLIT_CSS_PATH, "utf8");
    const semanticTokens = [
        "--cb-semantic-red-fg", "--cb-semantic-red-bg",
        "--cb-semantic-orange-fg", "--cb-semantic-orange-bg",
        "--cb-semantic-yellow-fg", "--cb-semantic-yellow-bg",
        "--cb-semantic-green-fg", "--cb-semantic-green-bg",
        "--cb-semantic-blue-fg", "--cb-semantic-blue-bg"
    ];

    const baseBlockMatch = adminCss.match(/\.cb-vditor-field,\s*\.Draftail-Editor,\s*\.Draftail-Toolbar\s*\{([^}]+)\}/);
    assert.ok(baseBlockMatch, "admin-split-editors.css must define base scoped semantic defaults for Draftail-only pages");
    assert.ok(baseBlockMatch[1].includes("color-scheme: light;"));
    for (const tok of semanticTokens) {
        assert.ok(baseBlockMatch[1].includes(tok), `base block missing ${tok}`);
    }

    const darkExplicitMatch = adminCss.match(/html\.w-theme-dark \.cb-vditor-field,\s*html\.w-theme-dark \.Draftail-Editor,\s*html\.w-theme-dark \.Draftail-Toolbar\s*\{([^}]+)\}/);
    assert.ok(darkExplicitMatch, "admin-split-editors.css must define explicit html.w-theme-dark semantic overrides");
    assert.ok(darkExplicitMatch[1].includes("color-scheme: dark;"));
    for (const tok of semanticTokens) {
        assert.ok(darkExplicitMatch[1].includes(tok), `html.w-theme-dark block missing ${tok}`);
    }

    const darkSystemMatch = adminCss.match(/html:not\(\.w-theme-light\) \.cb-vditor-field,\s*html:not\(\.w-theme-light\) \.Draftail-Editor,\s*html:not\(\.w-theme-light\) \.Draftail-Toolbar\s*\{([^}]+)\}/);
    assert.ok(darkSystemMatch, "admin-split-editors.css must define OS-dark fallback for Draftail-only pages");
    assert.ok(darkSystemMatch[1].includes("color-scheme: dark;"));
    for (const tok of semanticTokens) {
        assert.ok(darkSystemMatch[1].includes(tok), `html:not(.w-theme-light) block missing ${tok}`);
    }

    const lightOverrideMatch = adminCss.match(/html\.w-theme-light \.cb-vditor-field,\s*html\.w-theme-light \.Draftail-Editor,\s*html\.w-theme-light \.Draftail-Toolbar\s*\{([^}]+)\}/);
    assert.ok(lightOverrideMatch, "admin-split-editors.css must define explicit html.w-theme-light semantic overrides under prefers-color-scheme: dark");
    assert.ok(lightOverrideMatch[1].includes("color-scheme: light;"));
    for (const tok of semanticTokens) {
        assert.ok(lightOverrideMatch[1].includes(tok), `html.w-theme-light block missing ${tok}`);
    }

    // Draft.js 不对行内样式叶子节点施加 className，不得保留死 .Draftail-Editor .cb-semantic-* 选择器
    assert.equal(/\.Draftail-Editor\s*(?::is\([^)]*\.cb-semantic-|\.cb-semantic-)/.test(adminCss), false, "admin-split-editors.css must not keep dead .Draftail-Editor .cb-semantic-* selectors");
    for (const color of ["red", "orange", "yellow", "green", "blue"]) {
        assert.ok(adminCss.includes(`.cb-vditor-editor .vditor-reset .cb-semantic-${color}`), `admin-split-editors.css must keep Vditor IR .cb-semantic-${color}`);
        const btnRule = adminCss.match(new RegExp(`\\.Draftail-ToolbarButton\\[name="CB_SEMANTIC_${color.toUpperCase()}"\\]\\s*\\{([^}]+)\\}`));
        assert.ok(btnRule, `admin-split-editors.css must keep Draftail toolbar button rule for ${color}`);
        assert.ok(
            btnRule[1].includes("color-mix(in srgb,") && btnRule[1].includes("var(--w-color-white)"),
            `Draftail toolbar button ${color} must use bright Wagtail var(--w-color-white) color-mix for dark toolbar contrast`
        );
        assert.equal(btnRule[1].includes(`--cb-semantic-${color}-fg`), false, `Draftail toolbar button ${color} must not reuse dark light-mode --cb-semantic-${color}-fg`);
        assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(btnRule[1]), false, `Draftail toolbar button ${color} must not contain bare hex`);
        assert.equal(btnRule[1].includes("!important"), false, `Draftail toolbar button ${color} must not contain !important`);
    }
    const activeRule = adminCss.match(/\.Draftail-ToolbarButton\[name\^="CB_SEMANTIC_"\]\.Draftail-ToolbarButton--active\s*\{([^}]+)\}/);
    assert.ok(activeRule, "admin-split-editors.css must style active Draftail semantic toolbar buttons");
    assert.ok(activeRule[1].includes("color-mix(in srgb, var(--cb-toolbar-semantic) 24%, transparent)"));
    assert.ok(activeRule[1].includes("box-shadow: inset 0 -2px 0 currentColor"));
});

test("Vditor non-fullscreen adaptive height: clears inline 460px on init and fullscreen exit while preserving fullscreen geometry and drag-resize", () => {
    const h = setupWidgetHarness({ initialMarkdown: "# 高度自适应", preferredMode: "sv" });
    try {
        // 1. 初始化后 Vditor 写入的内联 460px 已被清除，让 CSS clamp(460px, 65vh, 800px) 生效
        assert.equal(h.capturedOptions.height, 460);
        assert.equal(h.editorEl.style.height, "");
        assert.equal(h.editorEl.style.getPropertyValue("height"), "");

        // 2. 非全屏下若用户拖拽调整高度（如 620px），常规布局同步不得覆盖用户拖拽高度
        h.editorEl.style.setProperty("height", "620px");
        h.widget._updateFullscreenBounds();
        assert.equal(h.editorEl.style.height, "620px");

        // 3. 进入全屏时写入全屏边界变量且不破坏全屏内联高度
        h.editorEl.classList.add("vditor--fullscreen");
        h.editorEl.style.setProperty("height", "100%");
        h.widget._updateFullscreenBounds();
        assert.equal(h.editorEl.style.getPropertyValue("--cb-vditor-fullscreen-height"), "778px");
        assert.equal(h.editorEl.style.height, "100%");

        // 4. 退出全屏时即便 Vditor 回写 460px，也应清除内联 height 并恢复自适应 clamp
        h.editorEl.classList.remove("vditor--fullscreen");
        h.editorEl.style.setProperty("height", "460px");
        h.widget._updateFullscreenBounds();
        assert.equal(h.editorEl.style.getPropertyValue("--cb-vditor-fullscreen-height"), "");
        assert.equal(h.editorEl.style.height, "");
        assert.equal(h.editorEl.style.getPropertyValue("height"), "");
    } finally {
        h.cleanup();
    }
});

test("transformPreviewMathNodes & transformTableMath: convert .language-math (inline/block/pre-code/table) to .cb-math[data-tex] and drop .language-math", () => {
    const makeNode = (tag, text = "", extra = {}) => {
        const node = createMockElement(tag, { textContent: text, attrs: extra.attrs });
        node.parentNode = null;
        node.className = extra.className || "";
        node.replaceWith = (next) => {
            const p = node.parentNode;
            const idx = p.children.indexOf(node);
            if (idx !== -1) p.children.splice(idx, 1, next);
            next.parentNode = p;
            next.parentElement = p;
            node.parentNode = null;
        };
        return node;
    };
    const doc = {
        createElement: (tag) => makeNode(tag),
        createTextNode: (v) => ({ nodeType: 3, nodeValue: String(v) }),
        createDocumentFragment: () => ({ children: [], appendChild(c) { this.children.push(c); return c; } }),
        createTreeWalker: (tbl) => {
            let i = 0;
            return { nextNode: () => (i < tbl._texts.length ? tbl._texts[i++] : null) };
        }
    };

    // 1. 表格公式解析：行内 span、块级 div、跳过货币与 code
    const td = makeNode("td");
    const textMath = { nodeValue: "$E=mc^2$ 与 $$\\bbox[yellow]{x}$$ 和 $100 - $200", parentElement: td, replaceWith(frag) { this.out = frag.children; } };
    const codeEl = makeNode("code");
    codeEl.closest = (s) => (s.includes("code") ? codeEl : null);
    const textCode = { nodeValue: "$skip$", parentElement: codeEl, replaceWith() { throw new Error("code must be skipped"); } };
    vditorHelpers.transformTableMath({ _texts: [textMath, textCode] }, doc);
    const tblNodes = textMath.out.filter((n) => n.tagName);
    assert.equal(tblNodes.length, 2);
    assert.equal(tblNodes[0].tagName, "SPAN");
    assert.equal(tblNodes[0].textContent, "E=mc^2");
    assert.equal(tblNodes[1].tagName, "DIV");
    assert.equal(tblNodes[1].getAttribute("data-type"), "math-block");
    assert.equal(tblNodes[1].textContent, "\\bbox[yellow]{x}");

    // 2. preview.transform 节点转换：覆盖行内、块级、pre > code、表格块级与空节点
    const root = makeNode("div");
    const attach = (p, c) => { p.appendChild(c); c.parentNode = p; return c; };
    const inlineEl = attach(root, makeNode("span", "a+b", { className: "language-math" }));
    const blockEl = attach(root, makeNode("div", "\\begin{eqnarray}a&=&b\\end{eqnarray}", { className: "language-math" }));
    const preEl = attach(root, makeNode("pre"));
    const codeMath = attach(preEl, makeNode("code", "\\bbox[5px]{y}\u00a0", { className: "language-math" }));
    preEl.textContent = codeMath.textContent; // 轻量 DOM 不会自动汇总子节点文本。
    const tblBlock = attach(root, tblNodes[1]);
    const emptyEl = attach(root, makeNode("span", "   ", { className: "language-math" }));
    emptyEl.classList.add("language-math");
    root._selectorAll[".language-math"] = [inlineEl, blockEl, codeMath, tblBlock, emptyEl];

    assert.equal(vditorHelpers.transformPreviewMathNodes(root, doc), 4);
    assert.equal(emptyEl.classList.contains("language-math"), false);
    const converted = root.children.filter((n) => n.className.includes("cb-math"));
    assert.equal(converted.length, 4);
    assert.equal(converted[0].className, "cb-math cb-math-inline");
    assert.equal(converted[0].getAttribute("data-tex"), "a+b");
    assert.equal(converted[1].className, "cb-math cb-math-block");
    assert.equal(converted[1].getAttribute("data-tex"), "\\begin{eqnarray}a&=&b\\end{eqnarray}");
    assert.equal(converted[2].tagName, "DIV");
    assert.equal(converted[2].className, "cb-math cb-math-block");
    assert.equal(converted[2].getAttribute("data-tex"), "\\bbox[5px]{y}");
    assert.equal(converted[3].className, "cb-math cb-math-block");
    assert.equal(converted[3].getAttribute("data-tex"), "\\bbox[yellow]{x}");
    assert.equal(converted.every((n) => !n.className.includes("language-math")), true);
    const mixed = attach(root, makeNode("pre", "说明 x"));
    const code = attach(mixed, makeNode("code", "x", { className: "language-math" }));
    root._selectorAll[".language-math"] = [code];
    vditorHelpers.transformPreviewMathNodes(root, doc);
    assert.ok(root.children.includes(mixed), "保留含其他文字的 pre 容器");
});

test("BoundVditorMarkdownWidget._renderPreviewMath: dispatches previewRoot once, deduplicates nodes, and never touches editable source", () => {
    const md = "正文 $E=mc^2$ 与 $$\\bbox[yellow]{x}$$";
    const h = setupWidgetHarness({ initialMarkdown: md, preferredMode: "sv" });
    try {
        const previewReset = createMockElement("div");
        const cb1 = createMockElement("span", { attrs: { "data-tex": "E=mc^2" } });
        const cb2 = createMockElement("div", { attrs: { "data-tex": "\\bbox[yellow]{x}" } });
        const svNode = createMockElement("span", { attrs: { "data-tex": "in_sv" }, closestMap: { ".vditor-sv, .vditor-ir, .vditor-wysiwyg": {} } });
        previewReset._selectorAll[".cb-math[data-tex]"] = [cb1, cb2, svNode];
        h.editorEl._selectors[".vditor-preview .vditor-reset"] = previewReset;

        const calls = [];
        globalThis.window.renderContentMath = (target) => {
            calls.push(target);
            cb1.setAttribute("data-math-rendered", "true");
            cb2.setAttribute("data-math-rendered", "true");
        };

        assert.equal(typeof h.capturedOptions.preview.parse, "function");
        assert.equal(h.widget._renderPreviewMath(), 2);
        assert.deepEqual(calls, [previewReset]);
        assert.equal(cb1.getAttribute("data-cb-math-dispatched"), "1");
        assert.equal(cb2.getAttribute("data-cb-math-dispatched"), "1");
        assert.equal(svNode.getAttribute("data-cb-math-dispatched"), null);

        // 再次触发（如 MutationObserver 回写）严格去重不死循环，编辑源不变
        assert.equal(h.widget._renderPreviewMath(), 0);
        assert.equal(calls.length, 1);
        assert.equal(h.textarea.value, md);
        assert.equal(h.widget.getValue(), md);

        // 预览刷新出现新节点后重新派发一次
        const cb3 = createMockElement("div", { attrs: { "data-tex": "\\begin{multline}a\\\\b\\end{multline}" } });
        previewReset._selectorAll[".cb-math[data-tex]"] = [cb3];
        assert.equal(h.widget._renderPreviewMath(), 1);
        assert.equal(calls.length, 2);
    } finally {
        h.cleanup();
    }
});
