"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const ROOT = path.resolve(__dirname, "..", "..");
const MATH_RENDER_SRC = fs.readFileSync(
    path.join(ROOT, "myblog/apps/content_blocks/static/content_blocks/js/math-render.js"),
    "utf8"
);

function makeNode(tag, attrs = {}, textContent = "") {
    const attrMap = new Map(Object.entries(attrs));
    const classes = new Set((attrs.class || "").split(/\s+/).filter(Boolean));
    const node = {
        tagName: tag.toUpperCase(),
        children: [],
        parentNode: null,
        isConnected: true,
        _text: textContent,
        dataset: {},
        classList: {
            contains: (c) => classes.has(c),
            add: (c) => classes.add(c),
            remove: (c) => classes.delete(c),
        },
        get className() {
            return [...classes].join(" ");
        },
        set className(val) {
            classes.clear();
            String(val || "").split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
            attrMap.set("class", [...classes].join(" "));
        },
        get textContent() {
            return this.children.length > 0 ? this.children.map((c) => c.textContent).join("") : this._text;
        },
        set textContent(val) {
            this.children = [];
            this._text = String(val);
        },
        get id() {
            return attrMap.get("id") || "";
        },
        set id(val) {
            attrMap.set("id", String(val));
        },
        get src() {
            return attrMap.get("src") || "";
        },
        set src(val) {
            attrMap.set("src", String(val));
        },
        getAttribute(name) {
            return attrMap.has(name) ? attrMap.get(name) : null;
        },
        setAttribute(name, val) {
            attrMap.set(name, String(val));
            if (name === "class") this.className = String(val);
        },
        removeAttribute(name) {
            attrMap.delete(name);
        },
        appendChild(child) {
            child.parentNode = this;
            child.isConnected = this.isConnected;
            this.children.push(child);
            return child;
        },
        replaceChildren(...next) {
            for (const c of this.children) {
                c.parentNode = null;
                c.isConnected = false;
            }
            this.children = [];
            this._text = "";
            for (const c of next) this.appendChild(c);
        },
        remove() {
            if (this.parentNode) {
                const idx = this.parentNode.children.indexOf(this);
                if (idx !== -1) this.parentNode.children.splice(idx, 1);
                this.parentNode = null;
            }
            this.isConnected = false;
        },
        contains(target) {
            let cur = target;
            while (cur) {
                if (cur === this) return true;
                cur = cur.parentNode;
            }
            return false;
        },
        matches(sel) {
            if (sel === ".cb-math") return classes.has("cb-math");
            if (sel === "svg") return this.tagName === "SVG";
            if (sel.includes("merror") || sel.includes("data-mjx-error")) {
                return (
                    this.tagName === "MERROR" ||
                    this.tagName === "MJX-MERROR" ||
                    attrMap.get("data-mml-node") === "merror" ||
                    attrMap.has("data-mjx-error")
                );
            }
            return false;
        },
        querySelectorAll(sel) {
            const out = [];
            const walk = (el) => {
                for (const child of el.children) {
                    if (child.matches(sel)) out.push(child);
                    walk(child);
                }
            };
            walk(this);
            return out;
        },
        querySelector(sel) {
            return this.querySelectorAll(sel)[0] || null;
        },
    };
    if (attrs["data-katex-url"]) node.dataset.katexUrl = attrs["data-katex-url"];
    return node;
}

function createHarness({
    href = "https://blog.example.test/posts/demo/",
    currentScriptAttrs = null,
    preexistingHeadNodes = [],
    preexistingMathJax = undefined,
    preexistingKatex = undefined,
    onScriptAppend = null,
} = {}) {
    const head = makeNode("head");
    for (const node of preexistingHeadNodes) head.appendChild(node);
    const body = makeNode("body");
    const root = makeNode("div");
    body.appendChild(root);
    const appendedScripts = [];
    const currentScript = currentScriptAttrs ? makeNode("script", currentScriptAttrs) : null;

    const origHeadAppend = head.appendChild.bind(head);
    head.appendChild = (el) => {
        origHeadAppend(el);
        if (el.tagName === "SCRIPT") {
            appendedScripts.push(el);
            if (typeof onScriptAppend === "function") onScriptAppend(el, ctx);
        }
        return el;
    };

    const document = {
        readyState: "complete",
        currentScript,
        head,
        body,
        createElement: (tag) => makeNode(tag),
        getElementById: (id) => {
            const find = (el) => {
                if (el.id === id) return el;
                for (const c of el.children) {
                    const hit = find(c);
                    if (hit) return hit;
                }
                return null;
            };
            return find(head) || find(body);
        },
        querySelectorAll: (sel) => body.querySelectorAll(sel),
        querySelector: (sel) => body.querySelector(sel),
        addEventListener: () => {},
    };

    const window = { location: { href }, katex: preexistingKatex, MathJax: preexistingMathJax, document };
    const ctx = {
        window,
        document,
        URL,
        console: { error: () => {}, warn: () => {}, log: () => {} },
    };
    vm.createContext(ctx);
    vm.runInContext(MATH_RENDER_SRC, ctx);
    return { window, document, head, body, root, appendedScripts };
}

function makeFakeSvgOutput({ hasMerror = false, errorMsg = "Undefined control sequence", hasSvg = true } = {}) {
    const mjx = makeNode("mjx-container", { jax: "SVG" });
    if (hasSvg) {
        const svg = makeNode("svg");
        if (hasMerror) {
            svg.appendChild(makeNode("g", { "data-mml-node": "merror", "data-mjx-error": errorMsg }, errorMsg));
        }
        mjx.appendChild(svg);
    }
    return mjx;
}

test("KaTeX primary path uses throwOnError:true, trust:false, fresh macros, never loads MathJax, and leaves siblings untouched", async () => {
    const katexCalls = [];
    const h = createHarness({
        currentScriptAttrs: { "data-katex-url": "/static/vendor/katex/katex.min.js" },
        preexistingKatex: {
            render(tex, el, opts) {
                katexCalls.push({ tex, opts });
                el.replaceChildren(makeNode("span", { class: "katex" }, tex));
            },
        },
    });
    const sibling = makeNode("p", {}, "普通段落 $100 不应被扰动");
    const m1 = makeNode("span", { class: "cb-math cb-math-inline", "data-tex": "e^{i\\pi}+1=0" }, "$e^{i\\pi}+1=0$");
    const m2 = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "x^2" }, "$$x^2$$");
    for (const n of [sibling, m1, m2]) h.root.appendChild(n);

    await h.window.renderContentMath(h.root);

    assert.equal(katexCalls.length, 2);
    assert.equal(katexCalls[0].opts.throwOnError, true);
    assert.equal(katexCalls[0].opts.trust, false);
    assert.equal(katexCalls[0].opts.displayMode, false);
    assert.equal(katexCalls[1].opts.displayMode, true);
    assert.notEqual(katexCalls[0].opts.macros, katexCalls[1].opts.macros);
    assert.equal(m1.getAttribute("data-math-engine"), "katex");
    assert.equal(m2.getAttribute("data-math-engine"), "katex");
    assert.equal(h.appendedScripts.length, 0);
    assert.equal(h.window.MathJax, undefined);
    assert.equal(sibling.textContent, "普通段落 $100 不应被扰动");
});

test("empty data-tex uses the visible source and clears the pending state", async () => {
    const calls = [];
    const h = createHarness({ preexistingKatex: { render(tex) { calls.push(tex); } } });
    const node = makeNode("span", { class: "cb-math", "data-tex": " " }, "$x$");
    h.root.appendChild(node);
    await h.window.renderContentMath(h.root);
    assert.deepEqual(calls, ["x"]);
    assert.equal(node.getAttribute("data-math-state"), null);
});

test("derives same-origin MathJax & NewCM from hashed ManifestStaticFilesStorage katex URL and configures closed safe bundle", async () => {
    let capturedConfig = null;
    const h = createHarness({
        href: "https://blog.example.test/sub/posts/1/",
        currentScriptAttrs: { "data-katex-url": "/sub/static/vendor/katex/katex.min.9f8e7d6c5b4a.js?v=1" },
        preexistingKatex: { render() { throw new Error("KaTeX unsupported macro"); } },
        onScriptAppend(script, ctx) {
            capturedConfig = JSON.parse(JSON.stringify(ctx.window.MathJax));
            ctx.window.MathJax = {
                startup: { promise: Promise.resolve() },
                svgStylesheet: () => makeNode("style", { id: "MJX-SVG-styles" }, "mjx-container{}"),
                texReset: () => {},
                tex2svgPromise: async () => makeFakeSvgOutput(),
            };
            queueMicrotask(() => script.onload());
        },
    });
    const node = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "\\bbox[6px]{E=mc^2}" });
    h.root.appendChild(node);

    await h.window.renderContentMath(h.root);

    assert.equal(h.appendedScripts.length, 1);
    assert.equal(h.appendedScripts[0].src, "https://blog.example.test/sub/static/vendor/mathjax/startup.js");
    assert.equal(capturedConfig.loader.paths.mathjax, "https://blog.example.test/sub/static/vendor/mathjax");
    assert.equal(capturedConfig.loader.paths["mathjax-newcm"], "https://blog.example.test/sub/static/vendor/mathjax-newcm");
    assert.equal(capturedConfig.loader.paths.fonts, "https://blog.example.test/sub/static/vendor/mathjax-newcm");
    assert.deepEqual(capturedConfig.loader.load, ["input/tex-base", "output/svg", "[tex]/ams", "ui/safe", "[tex]/bbox"]);
    assert.deepEqual(capturedConfig.tex.packages, ["base", "ams", "bbox"]);
    assert.equal(capturedConfig.svg.fontPath, "[mathjax-newcm]");
    assert.equal(capturedConfig.svg.fontCache, "local");
    assert.equal(capturedConfig.startup.typeset, false);
    assert.equal("enableMenu" in capturedConfig.options, false);
    assert.deepEqual(capturedConfig.options.safeOptions.allow, {
        URLs: "none",
        classes: "none",
        cssIDs: "none",
        styles: "none",
    });
    assert.ok(h.document.getElementById("MJX-SVG-styles"));
    assert.equal(node.getAttribute("data-math-engine"), "mathjax");
    assert.equal(node.getAttribute("data-math-rendered"), "true");
});

test("ignores cross-origin data-katex-url and Vditor scripts, falling back to default local /static/vendor paths", async () => {
    const h = createHarness({
        currentScriptAttrs: { "data-katex-url": "https://cdn.evil.example/vendor/katex/katex.min.js" },
        preexistingHeadNodes: [
            makeNode("script", { src: "/static/vendor/vditor/dist/js/katex/katex.min.js" }),
        ],
        preexistingKatex: { render() { throw new Error("fallback"); } },
        onScriptAppend(script, ctx) {
            ctx.window.MathJax = {
                startup: { promise: Promise.resolve() },
                tex2svgPromise: async () => makeFakeSvgOutput(),
            };
            queueMicrotask(() => script.onload());
        },
    });
    const node = makeNode("span", { class: "cb-math cb-math-inline", "data-tex": "\\bbox{x}" });
    h.root.appendChild(node);

    await h.window.renderContentMath(h.root);

    assert.equal(h.appendedScripts.length, 1);
    assert.equal(h.appendedScripts[0].src, "https://blog.example.test/static/vendor/mathjax/startup.js");
    assert.equal(node.getAttribute("data-math-engine"), "mathjax");
});

test("rejects merror and macro definitions in MathJax fallback while preserving source and isolating texReset", async () => {
    let resetCalls = 0;
    const mjCalls = [];
    const h = createHarness({
        preexistingKatex: {
            render(tex, el) {
                if (tex === "a+b") {
                    el.replaceChildren(makeNode("span", { class: "katex" }, tex));
                    return;
                }
                throw new Error("KaTeX reject");
            },
        },
        onScriptAppend(script, ctx) {
            ctx.window.MathJax = {
                startup: { promise: Promise.resolve() },
                texReset: () => { resetCalls += 1; },
                tex2svgPromise: async (tex) => {
                    mjCalls.push(tex);
                    if (tex.includes("bad")) return makeFakeSvgOutput({ hasMerror: true, errorMsg: "Bad macro" });
                    return makeFakeSvgOutput();
                },
            };
            queueMicrotask(() => script.onload());
        },
    });
    const nKatex = makeNode("span", { class: "cb-math cb-math-inline", "data-tex": "a+b" });
    const nMj = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "\\bbox{y}" });
    const nMerror = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "\\bad{" });
    const nMacro = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "\\DeclareMathOperator{\\myop}{MyOp}\\myop(x)" });
    for (const n of [nKatex, nMj, nMerror, nMacro]) h.root.appendChild(n);

    await h.window.renderContentMath(h.root);

    assert.equal(nKatex.getAttribute("data-math-engine"), "katex");
    assert.equal(nMj.getAttribute("data-math-engine"), "mathjax");
    assert.equal(nMerror.getAttribute("data-math-engine"), "source");
    assert.equal(nMerror.children[0].className, "cb-math-source-fallback");
    assert.equal(nMerror.textContent, "\\bad{");
    assert.equal(nMacro.getAttribute("data-math-engine"), "source");
    assert.equal(nMacro.textContent, "\\DeclareMathOperator{\\myop}{MyOp}\\myop(x)");
    assert.deepEqual(mjCalls, ["\\bbox{y}", "\\bad{"]);
    assert.equal(resetCalls, 4);
});

test("deduplicates concurrent renderContentMath calls and prevents stale async overwrite on mutation or detach", async () => {
    let releaseSlowMj;
    let mjCount = 0;
    const h = createHarness({
        preexistingKatex: {
            render(tex, el) {
                if (tex === "x^2") {
                    el.replaceChildren(makeNode("span", { class: "katex" }, "x^2"));
                    return;
                }
                throw new Error("fallback");
            },
        },
        onScriptAppend(script, ctx) {
            ctx.window.MathJax = {
                startup: { promise: Promise.resolve() },
                tex2svgPromise: async (tex) => {
                    mjCount += 1;
                    if (tex === "\\bbox{slow}") {
                        await new Promise((r) => { releaseSlowMj = r; });
                    }
                    return makeFakeSvgOutput();
                },
            };
            queueMicrotask(() => script.onload());
        },
    });

    const nShared = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "\\bbox{once}" });
    h.root.appendChild(nShared);
    await Promise.all([h.window.renderContentMath(h.root), h.window.renderContentMath(h.root)]);
    assert.equal(h.appendedScripts.length, 1);
    assert.equal(mjCount, 1);

    const nMutated = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "\\bbox{slow}" });
    const nDetached = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "\\bbox{detach}" });
    h.root.appendChild(nMutated);
    h.root.appendChild(nDetached);
    const slowPromise = h.window.renderContentMath(h.root);
    await new Promise((r) => setTimeout(r, 10));

    nMutated.setAttribute("data-tex", "x^2");
    nDetached.remove();
    await h.window.renderContentMath(h.root);
    releaseSlowMj();
    await slowPromise;

    assert.equal(nMutated.getAttribute("data-math-engine"), "katex");
    assert.equal(nMutated.textContent, "x^2");
    assert.equal(nDetached.getAttribute("data-math-engine"), null);
});

test("refuses untrusted preexisting window.MathJax and preserves source without calling foreign API", async () => {
    let foreignCalled = false;
    const h = createHarness({
        preexistingKatex: { render() { throw new Error("fallback"); } },
        preexistingMathJax: {
            tex2svgPromise: async () => {
                foreignCalled = true;
                return makeFakeSvgOutput();
            },
        },
    });
    const node = makeNode("div", { class: "cb-math cb-math-block", "data-tex": "\\bbox{z}" });
    h.root.appendChild(node);

    await h.window.renderContentMath(h.root);

    assert.equal(foreignCalled, false);
    assert.equal(h.appendedScripts.length, 0);
    assert.equal(node.getAttribute("data-math-engine"), "source");
    assert.equal(node.textContent, "\\bbox{z}");
});

test("does not retry MathJax script per formula within the same batch on load failure, but allows later retry", async () => {
    let shouldFail = true;
    const h = createHarness({
        preexistingKatex: { render() { throw new Error("fallback"); } },
        onScriptAppend(script, ctx) {
            if (shouldFail) {
                queueMicrotask(() => script.onerror());
                return;
            }
            ctx.window.MathJax = {
                startup: { promise: Promise.resolve() },
                tex2svgPromise: async () => makeFakeSvgOutput(),
            };
            queueMicrotask(() => script.onload());
        },
    });
    const nodes = [1, 2, 3].map((i) => makeNode("div", { class: "cb-math cb-math-block", "data-tex": `\\bbox{${i}}` }));
    for (const n of nodes) h.root.appendChild(n);

    await h.window.renderContentMath(h.root);
    assert.equal(h.appendedScripts.length, 1);
    for (const n of nodes) {
        assert.equal(n.getAttribute("data-math-engine"), "source");
        assert.equal(n.getAttribute("data-math-rendered"), null);
    }

    shouldFail = false;
    await h.window.renderContentMath(h.root);
    assert.equal(h.appendedScripts.length, 2);
    for (const n of nodes) {
        assert.equal(n.getAttribute("data-math-engine"), "mathjax");
        assert.equal(n.getAttribute("data-math-rendered"), "true");
    }
});
