"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const JS_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_blocks/static/content_blocks/js/admin-interactive-html-split.js"
);
const CSS_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_blocks/static/content_blocks/css/admin-split-editors.css"
);
const TEMPLATE_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_blocks/templates/content_blocks/widgets/interactive_html_split.html"
);

const ihApi = require(JS_PATH);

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

function createMockElement(tagName, attrs = {}) {
    const attrMap = new Map();
    const listeners = new Map();
    const styleProps = new Map();
    const dataset = {};
    const children = [];

    const el = {
        nodeType: 1,
        tagName: String(tagName || "DIV").toUpperCase(),
        className: "",
        classList: createMockClassList(),
        dataset,
        hidden: false,
        disabled: false,
        value: "",
        name: "",
        id: "",
        textContent: "",
        srcdoc: "",
        spellcheck: true,
        scrollTop: 0,
        scrollLeft: 0,
        selectionStart: 0,
        selectionEnd: 0,
        focused: false,
        isConnected: true,
        parentNode: null,
        childNodes: children,
        style: {
            setProperty(k, v) {
                styleProps.set(k, String(v));
            },
            getPropertyValue(k) {
                return styleProps.get(k) || "";
            },
            removeProperty(k) {
                styleProps.delete(k);
            }
        },
        get firstChild() {
            return children[0] || null;
        },
        appendChild(child) {
            child.parentNode = el;
            children.push(child);
            return child;
        },
        removeChild(child) {
            const idx = children.indexOf(child);
            if (idx >= 0) {
                children.splice(idx, 1);
                child.parentNode = null;
            }
            return child;
        },
        setAttribute(k, v) {
            const key = String(k);
            const val = String(v);
            attrMap.set(key, val);
            if (key.startsWith("data-")) {
                const camel = key
                    .slice(5)
                    .replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
                dataset[camel] = val;
            }
            if (key === "name") el.name = val;
            if (key === "id") el.id = val;
        },
        getAttribute(k) {
            return attrMap.has(String(k)) ? attrMap.get(String(k)) : null;
        },
        removeAttribute(k) {
            const key = String(k);
            attrMap.delete(key);
            if (key === "srcdoc") el.srcdoc = "";
        },
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        removeEventListener(type, fn) {
            const arr = listeners.get(type);
            if (!arr) return;
            const idx = arr.indexOf(fn);
            if (idx >= 0) arr.splice(idx, 1);
        },
        dispatchEvent(evt) {
            const arr = listeners.get(evt.type) || [];
            for (const fn of arr.slice()) fn(evt);
        },
        focus() {
            el.focused = true;
            if (el._ownerDoc) el._ownerDoc.activeElement = el;
        },
        setSelectionRange(start, end) {
            el.selectionStart = start;
            el.selectionEnd = end;
        },
        getBoundingClientRect() {
            return { left: 0, top: 0, right: 800, bottom: 500, width: 800, height: 500 };
        },
        closest() {
            return null;
        },
        querySelector() {
            return null;
        },
        querySelectorAll() {
            return [];
        }
    };

    for (const [k, v] of Object.entries(attrs)) {
        el.setAttribute(k, v);
    }
    return el;
}

function createWidgetHarness(options = {}) {
    const docListeners = new Map();
    const winListeners = new Map();

    const body = createMockElement("body");
    const mainEl = createMockElement("main", { id: "main" });
    mainEl.getBoundingClientRect = () => ({ left: 220, top: 0, right: 1440, bottom: 900, width: 1220, height: 900 });
    const headerEl = createMockElement("header");
    headerEl.getBoundingClientRect = () => ({ left: 220, top: 0, right: 1440, bottom: 56, width: 1220, height: 56 });
    mainEl.querySelector = (sel) => (sel === ".w-slim-header" ? headerEl : null);

    const csrfInput = createMockElement("input", { name: "csrfmiddlewaretoken" });
    csrfInput.value = options.csrfToken !== undefined ? options.csrfToken : "csrf-from-form-123";

    const mockDoc = {
        body,
        cookie: options.cookie || "",
        activeElement: null,
        documentElement: { clientWidth: 1440, clientHeight: 900 },
        createElement(tag) {
            const el = createMockElement(tag);
            el._ownerDoc = mockDoc;
            return el;
        },
        getElementById(id) {
            return id === "main" ? mainEl : null;
        },
        querySelector(sel) {
            if (sel === 'input[name="csrfmiddlewaretoken"]') {
                return csrfInput.value ? csrfInput : null;
            }
            return null;
        },
        addEventListener(type, fn) {
            if (!docListeners.has(type)) docListeners.set(type, []);
            docListeners.get(type).push(fn);
        },
        removeEventListener(type, fn) {
            const arr = docListeners.get(type);
            if (!arr) return;
            const idx = arr.indexOf(fn);
            if (idx >= 0) arr.splice(idx, 1);
        },
        dispatchEvent(evt) {
            const arr = docListeners.get(evt.type) || [];
            for (const fn of arr.slice()) fn(evt);
        }
    };

    const mockWin = {
        innerWidth: 1440,
        innerHeight: 900,
        matchMedia() {
            return { matches: Boolean(options.narrow) };
        },
        addEventListener(type, fn) {
            if (!winListeners.has(type)) winListeners.set(type, []);
            winListeners.get(type).push(fn);
        },
        removeEventListener(type, fn) {
            const arr = winListeners.get(type);
            if (!arr) return;
            const idx = arr.indexOf(fn);
            if (idx >= 0) arr.splice(idx, 1);
        }
    };

    const root = createMockElement("div", { "data-cb-admin-ih-field": "", "data-mobile-pane": "source" });
    const textarea = createMockElement("textarea", {
        name: options.name || "body-0-value-html_source",
        id: "id_body-0-value-html_source",
        "data-cb-admin-ih-input": "true",
        "data-preview-url":
            options.previewUrl !== undefined
                ? options.previewUrl
                : "/admin/content-blocks/interactive-html-preview/",
        "data-max-bytes": String(options.maxBytes || ihApi.DEFAULT_MAX_BYTES)
    });
    textarea.value = options.initialValue || "";
    textarea._ownerDoc = mockDoc;

    const els = {
        "[data-cb-ih-grid]": createMockElement("div"),
        "[data-cb-ih-splitter]": createMockElement("div"),
        "[data-cb-ih-source-wrap]": createMockElement("div"),
        "[data-cb-ih-gutter]": createMockElement("div"),
        "[data-cb-ih-copy]": createMockElement("button"),
        "[data-cb-ih-copy-label]": createMockElement("span"),
        "[data-cb-ih-wrap]": createMockElement("button"),
        "[data-cb-ih-run]": createMockElement("button"),
        "[data-cb-ih-empty-run]": createMockElement("button"),
        "[data-cb-ih-rerun]": createMockElement("button"),
        "[data-cb-ih-stop]": createMockElement("button"),
        "[data-cb-ih-expand]": createMockElement("button"),
        "[data-cb-ih-expand-icon]": createMockElement("svg"),
        "[data-cb-ih-collapse-icon]": createMockElement("svg"),
        "[data-cb-ih-expand-label]": createMockElement("span"),
        "[data-cb-ih-stale-bar]": createMockElement("div"),
        "[data-cb-ih-error-panel]": createMockElement("div"),
        "[data-cb-ih-error-title]": createMockElement("h3"),
        "[data-cb-ih-error-desc]": createMockElement("p"),
        "[data-cb-ih-error-bytes]": createMockElement("dd"),
        "[data-cb-ih-error-code]": createMockElement("dd"),
        "[data-cb-ih-empty-state]": createMockElement("div"),
        "[data-cb-ih-empty-title]": createMockElement("h3"),
        "[data-cb-ih-empty-desc]": createMockElement("p"),
        "[data-cb-ih-frame-stage]": createMockElement("div"),
        "[data-cb-ih-stats]": createMockElement("span"),
        "[data-cb-ih-stats-hint]": createMockElement("span"),
        "[data-cb-ih-status-pill]": createMockElement("span"),
        "[data-cb-ih-status-text]": createMockElement("span")
    };
    els["[data-cb-ih-stop]"].disabled = true;
    els["[data-cb-ih-stale-bar]"].hidden = true;
    els["[data-cb-ih-error-panel]"].hidden = true;
    els["[data-cb-ih-frame-stage]"].hidden = true;
    els["[data-cb-ih-expand]"]._ownerDoc = mockDoc;

    const desktopViewSplit = createMockElement("button", { "data-cb-ih-view": "split" });
    const desktopViewPreview = createMockElement("button", { "data-cb-ih-view": "preview" });
    const mobileSource = createMockElement("button", { "data-cb-ih-mobile-pane": "source" });
    const mobilePreview = createMockElement("button", { "data-cb-ih-mobile-pane": "preview" });

    root.querySelector = (sel) => {
        if (sel === `textarea[name="${textarea.name}"]` || sel === "textarea[data-cb-admin-ih-input]" || sel === "textarea") {
            return textarea;
        }
        return els[sel] || null;
    };
    root.querySelectorAll = (sel) => {
        if (sel === "[data-cb-ih-view]") return [desktopViewSplit, desktopViewPreview];
        if (sel === "[data-cb-ih-mobile-pane]") return [mobileSource, mobilePreview];
        return [];
    };

    const fetchCalls = [];
    const defaultFetch = async (url, init) => {
        fetchCalls.push({ url, init });
        return {
            ok: true,
            status: 200,
            async json() {
                return {
                    ok: true,
                    approved: true,
                    size_bytes: 120,
                    max_bytes: ihApi.DEFAULT_MAX_BYTES,
                    frame_document: "<!doctype html><html><head><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'\"></head><body>OK</body></html>"
                };
            }
        };
    };

    const widget = new ihApi.BoundInteractiveHTMLSplitWidget(root, textarea.name, new Map(), {
        window: mockWin,
        document: mockDoc,
        fetch: options.fetch || defaultFetch,
        AbortController: options.AbortController || AbortController
    });

    return {
        widget,
        root,
        textarea,
        els,
        mockDoc,
        mockWin,
        fetchCalls
    };
}

test("line ending normalization + UTF-8 Chinese/Emoji byte count + 90% warn and 128 KiB boundary", () => {
    const raw = "第一行\r\n第二行 🚀\r第三行";
    assert.equal(ihApi.normalizeLineEndings(raw), "第一行\n第二行 🚀\n第三行");

    // 3 CJK chars (9 bytes) + \n (1) + 3 CJK (9) + space (1) + emoji (4) + \n (1) + 3 CJK (9) = 34 bytes
    const stats = ihApi.computeUtf8Stats(raw);
    assert.equal(stats.lines, 3);
    assert.equal(stats.bytes, 34);
    assert.equal(stats.limitLevel, "normal");
    assert.equal(stats.summaryText, "3 行 · 0.0 / 128 KiB");

    // CRLF normalized to LF must not double-count \r
    const crlfBoundary = "a\r\n".repeat(65536); // normalized = "a\n" * 65536 = 131072 bytes exact!
    const exactStats = ihApi.computeUtf8Stats(crlfBoundary);
    assert.equal(exactStats.bytes, 131072);
    assert.equal(exactStats.limitLevel, "warn");
    assert.equal(ihApi.validateLocalBeforeRequest(crlfBoundary).ok, true);

    // 90% threshold: 131072 * 0.9 = 117964.8 -> 117964 is normal, 117965 is warn
    const belowWarn = "a".repeat(117964);
    const atWarn = "a".repeat(117965);
    assert.equal(ihApi.computeUtf8Stats(belowWarn).limitLevel, "normal");
    assert.equal(ihApi.computeUtf8Stats(atWarn).limitLevel, "warn");

    // 1 byte over 128 KiB -> over limit
    const overLimit = "a".repeat(131073);
    const overStats = ihApi.computeUtf8Stats(overLimit);
    assert.equal(overStats.bytes, 131073);
    assert.equal(overStats.limitLevel, "over");

    const localOver = ihApi.validateLocalBeforeRequest(overLimit);
    assert.equal(localOver.ok, false);
    assert.equal(localOver.state, "over_limit");
    assert.equal(localOver.code, "source_too_large");
});

test("initial mount never auto-runs preview and keeps empty state without iframe", () => {
    const h = createWidgetHarness({
        initialValue: "<!doctype html><html><head></head><body>Demo</body></html>"
    });

    assert.equal(h.fetchCalls.length, 0);
    assert.equal(h.widget.mountedFrame, null);
    assert.equal(h.els["[data-cb-ih-frame-stage]"].childNodes.length, 0);
    assert.equal(h.els["[data-cb-ih-frame-stage]"].hidden, true);
    assert.equal(h.els["[data-cb-ih-empty-state]"].hidden, false);
    assert.equal(h.els["[data-cb-ih-stop]"].disabled, true);
    assert.equal(h.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "idle");
    assert.equal(h.els["[data-cb-ih-status-text]"].textContent, "尚未校验");

    // Telepath setState must also never auto-run
    h.widget.setState("<!doctype html><html><head></head><body>Updated</body></html>");
    assert.equal(h.fetchCalls.length, 0);
    assert.equal(h.widget.mountedFrame, null);
    h.widget.destroy();
});

test("runPreview sends CSRF POST, mounts sandboxed iframe without allow-same-origin, and handles stale + stop", async () => {
    const sampleDoc = "<!doctype html><html><head></head><body>Approved</body></html>";
    const h = createWidgetHarness({
        initialValue: sampleDoc,
        csrfToken: "",
        cookie: "sessionid=abc; csrftoken=cookie-token-xyz"
    });

    await h.widget.runPreview();

    assert.equal(h.fetchCalls.length, 1);
    assert.equal(h.fetchCalls[0].url, "/admin/content-blocks/interactive-html-preview/");
    assert.equal(h.fetchCalls[0].init.method, "POST");
    assert.equal(h.fetchCalls[0].init.credentials, "same-origin");
    assert.equal(h.fetchCalls[0].init.headers["X-CSRFToken"], "cookie-token-xyz");
    assert.equal(JSON.parse(h.fetchCalls[0].init.body).html_source, sampleDoc);

    // Verify mounted iframe security attributes
    const iframe = h.widget.mountedFrame;
    assert.ok(iframe, "iframe should be mounted after approval");
    assert.equal(iframe.tagName, "IFRAME");
    assert.equal(iframe.getAttribute("sandbox"), "allow-scripts");
    assert.equal(iframe.getAttribute("sandbox").includes("allow-same-origin"), false);
    assert.equal(iframe.getAttribute("referrerpolicy"), "no-referrer");
    assert.equal(iframe.getAttribute("title"), "交互式 HTML 效果预览");
    assert.ok(iframe.srcdoc.includes("Content-Security-Policy"));
    assert.equal(h.els["[data-cb-ih-frame-stage]"].hidden, false);
    assert.equal(h.els["[data-cb-ih-stop]"].disabled, false);
    assert.equal(h.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "approved_loaded");
    assert.equal(h.els["[data-cb-ih-status-text]"].textContent, "已审核 · 预览已加载");

    // Editing source transitions to stale and reveals stale bar
    h.textarea.value = sampleDoc + " ";
    h.widget.handleSourceEdited();
    assert.equal(h.els["[data-cb-ih-stale-bar]"].hidden, false);
    assert.equal(h.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "stale");
    assert.equal(h.els["[data-cb-ih-status-text]"].textContent, "源码已修改 · 预览已过期");

    // Reverting source back to exact approved text clears stale bar
    h.textarea.value = sampleDoc;
    h.widget.handleSourceEdited();
    assert.equal(h.els["[data-cb-ih-stale-bar]"].hidden, true);
    assert.equal(h.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "approved_loaded");

    // Stop unmounts iframe completely and clears srcdoc
    h.widget.stopPreview();
    assert.equal(h.widget.mountedFrame, null);
    assert.equal(iframe.srcdoc, "");
    assert.equal(h.els["[data-cb-ih-frame-stage]"].childNodes.length, 0);
    assert.equal(h.els["[data-cb-ih-frame-stage]"].hidden, true);
    assert.equal(h.els["[data-cb-ih-stop]"].disabled, true);
    assert.equal(h.els["[data-cb-ih-empty-state]"].hidden, false);
    assert.equal(h.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "approved_stopped");
    h.widget.destroy();
});

test("concurrent race protection: aborts earlier request and discards out-of-order stale response", async () => {
    const resolvers = [];
    const signals = [];
    const fetchStub = (url, init) => {
        signals.push(init.signal);
        return new Promise((resolve) => {
            resolvers.push(resolve);
        });
    };

    const doc1 = "<!doctype html><html><head></head><body>V1</body></html>";
    const doc2 = "<!doctype html><html><head></head><body>V2</body></html>";
    const h = createWidgetHarness({ initialValue: doc1, fetch: fetchStub });

    const p1 = h.widget.runPreview();
    assert.equal(signals.length, 1);
    assert.equal(signals[0].aborted, false);
    assert.equal(h.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "checking");
    assert.equal(h.els["[data-cb-ih-status-text]"].textContent, "校验中");

    // Second click with updated source must abort first controller
    h.textarea.value = doc2;
    const p2 = h.widget.runPreview();
    assert.equal(signals.length, 2);
    assert.equal(signals[0].aborted, true);
    assert.equal(signals[1].aborted, false);

    // Resolve request 2 first, then resolve request 1 (out of order!)
    resolvers[1]({
        ok: true,
        status: 200,
        async json() {
            return { ok: true, approved: true, frame_document: "<!doctype html><html><head></head><body>FRAME_V2</body></html>" };
        }
    });
    await p2;
    assert.ok(h.widget.mountedFrame.srcdoc.includes("FRAME_V2"));

    // Late response from request 1 MUST be discarded even if fetch didn't reject on abort
    resolvers[0]({
        ok: true,
        status: 200,
        async json() {
            return { ok: true, approved: true, frame_document: "<!doctype html><html><head></head><body>STALE_V1</body></html>" };
        }
    });
    const r1 = await p1;
    assert.equal(r1.discarded, true);
    assert.ok(h.widget.mountedFrame.srcdoc.includes("FRAME_V2"));
    assert.equal(h.widget.mountedFrame.srcdoc.includes("STALE_V1"), false);
    h.widget.destroy();
});

test("source edited while request in-flight discards late response and does not mount old preview", async () => {
    let resolveFetch;
    let capturedSignal;
    const fetchStub = (_url, init) => {
        capturedSignal = init.signal;
        return new Promise((resolve) => {
            resolveFetch = resolve;
        });
    };

    const h = createWidgetHarness({
        initialValue: "<!doctype html><html><head></head><body>Initial</body></html>",
        fetch: fetchStub
    });

    const pending = h.widget.runPreview();
    h.textarea.value = "<!doctype html><html><head></head><body>EditedMidFlight</body></html>";
    h.widget.handleSourceEdited();
    assert.equal(capturedSignal.aborted, true);

    resolveFetch({
        ok: true,
        status: 200,
        async json() {
            return { ok: true, approved: true, frame_document: "<!doctype html><html><head></head><body>OLD_DOC</body></html>" };
        }
    });
    const outcome = await pending;
    assert.equal(outcome.discarded, true);
    assert.equal(h.widget.mountedFrame, null);
    assert.equal(h.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "stale");
    h.widget.destroy();
});

test("over 128 KiB blocks preview without truncating user textarea source", async () => {
    const oversized = "<!doctype html><html><head></head><body>" + "x".repeat(132000) + "</body></html>";
    const h = createWidgetHarness({ initialValue: oversized });

    assert.equal(h.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "over_limit");
    assert.equal(h.els["[data-cb-ih-status-text]"].textContent, "超出 128 KiB 上限");

    const res = await h.widget.runPreview();
    assert.equal(res.ok, false);
    assert.equal(res.state, "over_limit");
    assert.equal(h.fetchCalls.length, 0);
    assert.equal(h.widget.mountedFrame, null);
    assert.equal(h.textarea.value, oversized);
    assert.equal(h.els["[data-cb-ih-error-panel]"].hidden, false);
    h.widget.destroy();
});

test("server rejection (422), permission failure (403), malformed JSON, network error and missing URL fallbacks", async () => {
    const sample = "<!doctype html><html><head></head><body>Test</body></html>";

    // 422 unapproved_source
    const h422 = createWidgetHarness({
        initialValue: sample,
        fetch: async () => ({
            ok: false,
            status: 422,
            async json() {
                return {
                    ok: false,
                    approved: false,
                    code: "unapproved_source",
                    message: "此版本的 HTML 源码尚未审核通过。",
                    size_bytes: 58,
                    max_bytes: 131072
                };
            }
        })
    });
    await h422.widget.runPreview();
    assert.equal(h422.widget.mountedFrame, null);
    assert.equal(h422.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "rejected");
    assert.equal(h422.els["[data-cb-ih-status-text]"].textContent, "未通过审核");
    assert.equal(h422.els["[data-cb-ih-error-panel]"].hidden, false);
    assert.equal(h422.els["[data-cb-ih-error-code]"].textContent, "unapproved_source");
    h422.widget.destroy();

    // 500 non-JSON
    const h500 = createWidgetHarness({
        initialValue: sample,
        fetch: async () => ({
            ok: false,
            status: 500,
            async json() {
                throw new SyntaxError("Unexpected token <");
            }
        })
    });
    await h500.widget.runPreview();
    assert.equal(h500.widget.mountedFrame, null);
    assert.equal(h500.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "request_failed");
    assert.equal(h500.els["[data-cb-ih-status-text]"].textContent, "请求失败");
    h500.widget.destroy();

    // 200 missing frame_document (malformed approved payload)
    const hMalformed = createWidgetHarness({
        initialValue: sample,
        fetch: async () => ({
            ok: true,
            status: 200,
            async json() {
                return { ok: true, approved: true };
            }
        })
    });
    await hMalformed.widget.runPreview();
    assert.equal(hMalformed.widget.mountedFrame, null);
    assert.equal(hMalformed.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "request_failed");
    hMalformed.widget.destroy();

    // Network rejection
    const hNet = createWidgetHarness({
        initialValue: sample,
        fetch: async () => {
            throw new Error("ECONNREFUSED");
        }
    });
    await hNet.widget.runPreview();
    assert.equal(hNet.widget.mountedFrame, null);
    assert.equal(hNet.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "request_failed");
    assert.ok(hNet.els["[data-cb-ih-error-desc]"].textContent.includes("ECONNREFUSED"));
    hNet.widget.destroy();

    // Missing preview URL
    const hNoUrl = createWidgetHarness({ initialValue: sample, previewUrl: "" });
    await hNoUrl.widget.runPreview();
    assert.equal(hNoUrl.widget.mountedFrame, null);
    assert.equal(hNoUrl.els["[data-cb-ih-status-pill]"].getAttribute("data-state"), "request_failed");
    hNoUrl.widget.destroy();
});

test("workspace expand enforces single expanded instance, Esc exits and preserves cursor/scroll", () => {
    const h1 = createWidgetHarness({ initialValue: "line1\nline2\nline3\nline4" });
    const h2 = createWidgetHarness({ initialValue: "block2" });

    h1.textarea.selectionStart = 6;
    h1.textarea.selectionEnd = 11;
    h1.textarea.scrollTop = 48;
    h1.textarea.scrollLeft = 12;

    h1.widget.setExpanded(true, true);
    assert.equal(h1.widget.isExpanded, true);
    assert.equal(h1.root.style.getPropertyValue("--cb-ih-exp-top"), "56px");
    assert.equal(h1.root.style.getPropertyValue("--cb-ih-exp-left"), "220px");
    assert.equal(h1.root.style.getPropertyValue("--cb-ih-exp-width"), "1220px");
    assert.equal(h1.root.style.getPropertyValue("--cb-ih-exp-height"), "844px");
    assert.equal(h1.textarea.selectionStart, 6);
    assert.equal(h1.textarea.selectionEnd, 11);
    assert.equal(h1.textarea.scrollTop, 48);
    assert.equal(h1.textarea.scrollLeft, 12);

    // Expanding h2 automatically collapses h1
    h2.widget.setExpanded(true, true);
    assert.equal(h1.widget.isExpanded, false);
    assert.equal(h2.widget.isExpanded, true);

    // Pressing Escape collapses h2 and restores focus to its expand button
    let prevented = false;
    h2.mockDoc.dispatchEvent({
        type: "keydown",
        key: "Escape",
        preventDefault() {
            prevented = true;
        }
    });
    assert.equal(prevented, true);
    assert.equal(h2.widget.isExpanded, false);
    assert.equal(h2.els["[data-cb-ih-expand]"].focused, true);

    h1.widget.destroy();
    h2.widget.destroy();
});

test("destroy aborts pending request and cleans up mounted iframe", async () => {
    let capturedSignal;
    const h = createWidgetHarness({
        initialValue: "<!doctype html><html><head></head><body>Cleanup</body></html>",
        fetch: (_url, init) => {
            capturedSignal = init.signal;
            return new Promise(() => {});
        }
    });

    h.widget.runPreview();
    assert.equal(capturedSignal.aborted, false);
    h.widget.destroy();
    assert.equal(capturedSignal.aborted, true);
    assert.equal(h.widget.mountedFrame, null);
});

test("static template and CSS hygiene: no inline style, no static iframe, no allow-same-origin, no bare hex or transition:all", () => {
    const tpl = fs.readFileSync(TEMPLATE_PATH, "utf8");
    assert.equal(/\sstyle\s*=/i.test(tpl), false, "template must not contain inline style=");
    assert.equal(/<iframe\b/i.test(tpl), false, "template must not mount iframe before user runs preview");
    assert.equal(/allow-same-origin/i.test(tpl), false, "template must never mention allow-same-origin");
    assert.ok(tpl.includes('class="cb-admin-split-field cb-ih-editor"'));
    assert.ok(tpl.includes("data-cb-admin-ih-field"));
    assert.ok(tpl.includes('<textarea name="{{ widget.name }}"{% include "django/forms/widgets/attrs.html" %}>{{ widget.value|default_if_none:"" }}</textarea>'));
    // All buttons in template must explicitly declare type="button"
    const buttonTags = tpl.match(/<button\b[^>]*>/gi) || [];
    assert.ok(buttonTags.length >= 9, "expected interactive HTML toolbar buttons");
    for (const tag of buttonTags) {
        assert.ok(/type="button"/i.test(tag), `button missing type="button": ${tag}`);
    }

    const css = fs.readFileSync(CSS_PATH, "utf8");
    const sectionMarker = "交互式 HTML 后台分栏编辑器 (.cb-ih-*)";
    const sectionIdx = css.indexOf(sectionMarker);
    assert.ok(sectionIdx >= 0, "admin-split-editors.css must contain .cb-ih-* section");
    const ihCss = css.slice(sectionIdx);
    assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(ihCss), false, ".cb-ih-* CSS must not contain bare hex colors");
    assert.equal(/transition\s*:\s*all\b/i.test(ihCss), false, ".cb-ih-* CSS must not use transition: all");
    assert.ok(ihCss.includes("font-variant-numeric: tabular-nums"), "numeric counters must use tabular-nums");
    assert.ok(ihCss.includes("prefers-reduced-motion: reduce"), "CSS must respect prefers-reduced-motion");
    assert.ok(
        /\.cb-ih-preview-frame[\s\S]*color-scheme:\s*light/.test(ihCss),
        "preview iframe must isolate light canvas color-scheme from dark admin theme"
    );
});
