const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");

function makeElement(tag, attrs = {}) {
    const listeners = {};
    const attrMap = new Map(Object.entries(attrs));
    const classes = new Set((attrs.class || "").split(/\s+/).filter(Boolean));
    const el = {
        tagName: tag.toUpperCase(),
        dataset: {},
        hidden: Boolean(attrs.hidden),
        tabIndex: attrs.tabindex !== undefined ? Number(attrs.tabindex) : 0,
        focused: false,
        children: [],
        parentNode: null,
        style: {},
        classList: {
            add: (...c) => c.forEach((x) => classes.add(x)),
            remove: (...c) => c.forEach((x) => classes.delete(x)),
            contains: (c) => classes.has(c),
            toggle: (c, force) => {
                el._toggleCalls += 1;
                const next = force === undefined ? !classes.has(c) : Boolean(force);
                if (next) classes.add(c);
                else classes.delete(c);
                return next;
            },
        },
        _toggleCalls: 0,
        getAttribute: (k) => (attrMap.has(k) ? String(attrMap.get(k)) : null),
        setAttribute: (k, v) => attrMap.set(k, String(v)),
        removeAttribute: (k) => attrMap.delete(k),
        addEventListener: (type, fn) => {
            if (!listeners[type]) listeners[type] = [];
            listeners[type].push(fn);
        },
        dispatch: (type, evt = {}) => {
            const e = Object.assign({ preventDefault() {}, stopPropagation() {} }, evt);
            (listeners[type] || []).forEach((fn) => fn(e));
        },
        focus: () => {
            el.focused = true;
            if (el._ownerDoc) el._ownerDoc.activeElement = el;
        },
        appendChild: (child) => {
            child.parentNode = el;
            el.children.push(child);
            return child;
        },
        querySelector: () => null,
        querySelectorAll: () => [],
        closest: () => null,
    };
    return el;
}

test("ui-components.js native author tabs support click, keyboard and node migration, and header scroll is rAF-throttled & deduplicated", () => {
    const src = fs.readFileSync(path.join(ROOT, "myblog/static/js/ui-components.js"), "utf8");

    const winListeners = {};
    const docListeners = {};
    const rafQueue = [];

    const header = makeElement("header", { class: "site-header" });
    const tabArticles = makeElement("button", {
        role: "tab",
        class: "author-tab-btn is-active",
        "aria-selected": "true",
        "data-author-tab": "articles",
        tabindex: "0",
    });
    const tabComments = makeElement("button", {
        role: "tab",
        class: "author-tab-btn",
        "aria-selected": "false",
        "data-author-tab": "comments",
        tabindex: "-1",
    });
    const panelArticles = makeElement("div", {
        role: "tabpanel",
        "data-author-panel": "articles",
    });
    const panelComments = makeElement("div", {
        role: "tabpanel",
        "data-author-panel": "comments",
        hidden: true,
    });
    const tablist = makeElement("div", { role: "tablist" });
    const card = makeElement("section", { "data-author-tabs": "" });
    card.querySelector = (sel) => (sel === '[role="tablist"]' ? tablist : null);
    card.querySelectorAll = (sel) => {
        if (sel === "[data-author-tab]") return [tabArticles, tabComments];
        if (sel === "[data-author-panel]") return [panelArticles, panelComments];
        return [];
    };

    const document = {
        activeElement: null,
        documentElement: makeElement("html"),
        body: makeElement("body"),
        cookie: "",
        getElementById: () => null,
        querySelector: (sel) => (sel === ".site-header" ? header : null),
        querySelectorAll: (sel) => (sel === "[data-author-tabs]" ? [card] : []),
        addEventListener: (type, fn) => {
            if (!docListeners[type]) docListeners[type] = [];
            docListeners[type].push(fn);
        },
    };
    tabArticles._ownerDoc = document;
    tabComments._ownerDoc = document;

    const window = {
        scrollY: 0,
        document,
        __myblogTheme: {
            getState: () => ({ theme: "light", mode: "system", palette: "botanical-editorial", inPreview: false }),
            sync: () => ({ theme: "light", mode: "system", palette: "botanical-editorial", inPreview: false }),
            setMode: () => ({ theme: "light", mode: "system", palette: "botanical-editorial", inPreview: false }),
            reset: () => ({ theme: "light", mode: "system", palette: "botanical-editorial", inPreview: false }),
        },
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        requestAnimationFrame: (cb) => {
            rafQueue.push(cb);
            return rafQueue.length;
        },
        addEventListener: (type, fn) => {
            if (!winListeners[type]) winListeners[type] = [];
            winListeners[type].push(fn);
        },
    };

    vm.runInNewContext(src, { window, document, Event: function Event(t) { this.type = t; } });
    assert.equal(typeof window.MyblogUI.mount, "function");
    (docListeners.DOMContentLoaded || []).forEach((fn) => fn());

    // 1. Header scroll: initial sync ran once; multiple scroll events coalesce into 1 rAF & deduplicate unchanged state
    assert.equal(header._toggleCalls, 1);
    assert.equal(header.classList.contains("is-scrolled"), false);
    window.scrollY = 4;
    winListeners.scroll.forEach((fn) => fn());
    winListeners.scroll.forEach((fn) => fn());
    assert.equal(rafQueue.length, 1);
    rafQueue.shift()();
    assert.equal(header._toggleCalls, 1, "unchanged scrolled state must not call classList.toggle again");

    window.scrollY = 40;
    winListeners.scroll.forEach((fn) => fn());
    rafQueue.shift()();
    assert.equal(header._toggleCalls, 2);
    assert.equal(header.classList.contains("is-scrolled"), true);

    // 2. Author tabs: click switches panel & ARIA state
    tabComments.dispatch("click");
    assert.equal(tabComments.classList.contains("is-active"), true);
    assert.equal(tabComments.getAttribute("aria-selected"), "true");
    assert.equal(tabComments.tabIndex, 0);
    assert.equal(panelComments.hidden, false);
    assert.equal(tabArticles.classList.contains("is-active"), false);
    assert.equal(tabArticles.getAttribute("aria-selected"), "false");
    assert.equal(tabArticles.tabIndex, -1);
    assert.equal(panelArticles.hidden, true);

    // 3. Simulate DOM reparenting (detail-toc popover migration) and keyboard ArrowLeft back to articles
    const popoverBody = makeElement("div");
    popoverBody.appendChild(card);
    assert.equal(panelComments.hidden, false, "active tab state must survive node migration");
    document.activeElement = tabComments;
    tablist.dispatch("keydown", { key: "ArrowLeft" });
    assert.equal(tabArticles.classList.contains("is-active"), true);
    assert.equal(tabArticles.getAttribute("aria-selected"), "true");
    assert.equal(panelArticles.hidden, false);
    assert.equal(panelComments.hidden, true);
    assert.equal(document.activeElement, tabArticles);
});

test("comments_widget.js lazy-loads via IntersectionObserver and eager-loads on #comments hash", () => {
    const src = fs.readFileSync(path.join(ROOT, "myblog/static/comments/js/comments_widget.js"), "utf8");

    function bootComments(initialHash) {
        const docListeners = {};
        const winListeners = {};
        const fetchCalls = [];
        let ioCallback = null;
        let ioDisconnected = false;
        let ioObserved = null;

        const section = makeElement("section", {
            id: "comments-section",
            "data-is-preview": "false",
            "data-list-url": "/api/v1/pages/1/comments/",
            "data-post-url": "/api/v1/pages/1/comments/post/",
            "data-allow-comments": "true",
        });
        const itemsList = makeElement("div", { id: "comments-items-list" });

        const document = {
            cookie: "",
            getElementById: (id) => {
                if (id === "comments-section") return section;
                if (id === "comments-items-list") return itemsList;
                return null;
            },
            addEventListener: (t, fn) => {
                if (!docListeners[t]) docListeners[t] = [];
                docListeners[t].push(fn);
            },
            createElement: (tag) => makeElement(tag),
        };

        class FakeIntersectionObserver {
            constructor(cb) {
                ioCallback = cb;
            }
            observe(target) {
                ioObserved = target;
            }
            disconnect() {
                ioDisconnected = true;
            }
        }

        const window = {
            document,
            location: { hash: initialHash },
            IntersectionObserver: FakeIntersectionObserver,
            addEventListener: (t, fn) => {
                if (!winListeners[t]) winListeners[t] = [];
                winListeners[t].push(fn);
            },
        };

        const fetch = (url) => {
            fetchCalls.push(url);
            return Promise.resolve({
                ok: true,
                status: 200,
                text: () => Promise.resolve(JSON.stringify({ status: "success", data: [], total: 0, total_pages: 1 })),
            });
        };

        vm.runInNewContext(src, {
            window,
            document,
            fetch,
            encodeURIComponent,
            parseInt,
            console,
            Promise,
        });
        (docListeners.DOMContentLoaded || []).forEach((fn) => fn());
        return {
            fetchCalls,
            section,
            triggerIntersect: (isIntersecting) => ioCallback && ioCallback([{ isIntersecting, target: section }]),
            get ioObserved() { return ioObserved; },
            get ioDisconnected() { return ioDisconnected; },
        };
    }

    // Default load: zero initial fetch until intersecting
    const lazy = bootComments("");
    assert.equal(lazy.fetchCalls.length, 0);
    assert.equal(lazy.ioObserved, lazy.section);
    lazy.triggerIntersect(false);
    assert.equal(lazy.fetchCalls.length, 0);
    lazy.triggerIntersect(true);
    assert.equal(lazy.fetchCalls.length, 1);
    assert.equal(lazy.ioDisconnected, true);
    // Second intersection must not double-fetch
    lazy.triggerIntersect(true);
    assert.equal(lazy.fetchCalls.length, 1);

    // Hash targeting #comments-section or #comment-12 loads immediately without waiting for IO
    const eager1 = bootComments("#comments-section");
    assert.equal(eager1.fetchCalls.length, 1);
    const eager2 = bootComments("#comment-42");
    assert.equal(eager2.fetchCalls.length, 1);
});

test("runtime JS performance & vendor URL injection static contracts hold", () => {
    const tocSrc = fs.readFileSync(path.join(ROOT, "myblog/static/js/detail-toc.js"), "utf8");
    assert.match(tocSrc, /if\s*\(\s*activeId\s*===\s*lastActiveId\s*\)\s*return\s*;/);

    const trackerSrc = fs.readFileSync(path.join(ROOT, "myblog/apps/analytics/static/analytics/js/analytics-tracker.js"), "utf8");
    assert.match(trackerSrc, /requestAnimationFrame/);
    assert.doesNotMatch(trackerSrc, /addEventListener\("scroll",\s*updateScrollProgress/);

    const imagesSrc = fs.readFileSync(path.join(ROOT, "myblog/apps/content_blocks/static/content_blocks/js/content-images.js"), "utf8");
    assert.match(imagesSrc, /requestAnimationFrame\(flushDrag\)/);

    const ihSrc = fs.readFileSync(path.join(ROOT, "myblog/apps/content_blocks/static/content_blocks/js/interactive-html.js"), "utf8");
    assert.doesNotMatch(ihSrc, /window\.addEventListener\("resize",\s*onViewportChange\)/);

    const hljsSrc = fs.readFileSync(path.join(ROOT, "myblog/apps/content_blocks/static/content_blocks/js/code-highlighting.js"), "utf8");
    assert.match(hljsSrc, /data-hljs-core-url/);
    assert.match(hljsSrc, /data-hljs-lang-base-url/);
    assert.match(hljsSrc, /NON_HLJS_LANGUAGES/);
    assert.match(hljsSrc, /"mermaid"/);
    assert.match(hljsSrc, /NON_HLJS_LANGUAGES\.has\(language\)/);

    const runnerSrc = fs.readFileSync(path.join(ROOT, "myblog/apps/content_blocks/static/content_blocks/js/code-runner-engine.js"), "utf8");
    assert.match(runnerSrc, /data-ace-base-url/);

    const mathSrc = fs.readFileSync(path.join(ROOT, "myblog/apps/content_blocks/static/content_blocks/js/math-render.js"), "utf8");
    assert.match(mathSrc, /data-katex-url/);

    const mmdSrc = fs.readFileSync(path.join(ROOT, "myblog/apps/content_blocks/static/content_blocks/js/mermaid-renderer.js"), "utf8");
    assert.match(mmdSrc, /data-mermaid-url/);
});

test("code-highlighting.js skips non-hljs language packs like mermaid while keeping real language loads", async () => {
    const hljsSrc = fs.readFileSync(path.join(ROOT, "myblog/apps/content_blocks/static/content_blocks/js/code-highlighting.js"), "utf8");
    const appendedSrcs = [];
    const makeEl = (tag) => {
        const attrs = new Map();
        const classes = new Set();
        const el = {
            tagName: tag.toUpperCase(),
            className: "",
            textContent: "",
            innerHTML: "",
            children: [],
            parentNode: null,
            parentElement: null,
            classList: {
                add: (...names) => names.forEach((n) => classes.add(n)),
                contains: (n) => classes.has(n),
                toggle: (n) => (classes.has(n) ? (classes.delete(n), false) : (classes.add(n), true)),
            },
            setAttribute: (k, v) => attrs.set(k, String(v)),
            getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
            hasAttribute: (k) => attrs.has(k),
            closest: () => null,
            querySelector: () => null,
            append: (...nodes) => { el.children.push(...nodes); },
            appendChild: (node) => { el.children.push(node); },
            prepend: (node) => { el.children.unshift(node); },
            insertBefore: (node) => { el.children.push(node); },
            insertAdjacentElement: () => {},
            addEventListener: () => {},
        };
        return el;
    };
    const makeCodeNode = (lang, text) => {
        const pre = makeEl("pre");
        const code = makeEl("code");
        code.className = `language-${lang}`;
        code.textContent = text;
        code.parentElement = pre;
        code.parentNode = pre;
        pre.parentNode = makeEl("div");
        return code;
    };
    const mermaidCode = makeCodeNode("mermaid", "graph TD; A-->B;");
    const pythonCode = makeCodeNode("python", "print(1)");
    const autoCalls = [];
    const window = {
        hljs: {
            getLanguage: (l) => (l === "python" ? {} : null),
            highlight: (txt, opts) => ({ value: `[${opts.language}]${txt}` }),
            highlightAuto: (txt) => { autoCalls.push(txt); return { value: `[auto]${txt}` }; },
        },
    };
    const document = {
        readyState: "complete",
        currentScript: null,
        head: {
            appendChild: (script) => {
                appendedSrcs.push(script.src);
                if (typeof script.onload === "function") script.onload();
            },
        },
        querySelector: () => null,
        querySelectorAll: () => [mermaidCode, pythonCode],
        createElement: makeEl,
        addEventListener: () => {},
    };
    vm.runInNewContext(hljsSrc, { window, document, Promise, Set, Map, console });
    await new Promise((r) => setImmediate(r));
    assert.equal(appendedSrcs.some((s) => s.includes("mermaid.min.js")), false);
    assert.equal(autoCalls.length, 1);
    assert.equal(mermaidCode.innerHTML, "[auto]graph TD; A-->B;");
    assert.equal(pythonCode.innerHTML, "[python]print(1)");
});
