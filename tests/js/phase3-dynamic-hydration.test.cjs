const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");

function flushMicrotasks(rounds = 8) {
    let p = Promise.resolve();
    for (let i = 0; i < rounds; i += 1) {
        p = p.then(() => Promise.resolve());
    }
    return p;
}

function makeDomNode(tag, attrs = {}) {
    const listeners = {};
    const attrMap = new Map(Object.entries(attrs));
    const classes = new Set((attrs.class || "").split(/\s+/).filter(Boolean));
    const dataset = {};
    for (const [k, v] of Object.entries(attrs)) {
        if (k.startsWith("data-")) {
            const camel = k
                .slice(5)
                .replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
            dataset[camel] = String(v);
        }
    }

    const node = {
        tagName: tag.toUpperCase(),
        id: attrs.id || "",
        name: attrs.name || "",
        type: attrs.type || "",
        value: attrs.value !== undefined ? String(attrs.value) : "",
        disabled: false,
        hidden: Boolean(attrs.hidden),
        dataset,
        style: {},
        children: [],
        parentNode: null,
        _textContent: "",
        _innerHTMLWrites: 0,
        get firstChild() {
            return node.children[0] || null;
        },
        get textContent() {
            return node._textContent;
        },
        set textContent(val) {
            node._textContent = String(val);
            if (val === "") {
                node.children = [];
            }
        },
        get innerHTML() {
            return node._innerHTML || "";
        },
        set innerHTML(val) {
            node._innerHTMLWrites += 1;
            node._innerHTML = String(val);
            if (val === "") {
                node.children = [];
            }
        },
        get className() {
            return Array.from(classes).join(" ");
        },
        set className(val) {
            classes.clear();
            String(val || "")
                .split(/\s+/)
                .filter(Boolean)
                .forEach((c) => classes.add(c));
        },
        classList: {
            add: (...c) => c.forEach((x) => classes.add(x)),
            remove: (...c) => c.forEach((x) => classes.delete(x)),
            contains: (c) => classes.has(c),
            toggle: (c, force) => {
                const next = force === undefined ? !classes.has(c) : Boolean(force);
                if (next) classes.add(c);
                else classes.delete(c);
                return next;
            },
        },
        getAttribute: (k) => {
            if (k === "id") return node.id || null;
            if (k === "name") return node.name || null;
            if (k === "class") return node.className || null;
            return attrMap.has(k) ? String(attrMap.get(k)) : null;
        },
        setAttribute: (k, v) => {
            const str = String(v);
            attrMap.set(k, str);
            if (k === "id") node.id = str;
            if (k === "name") node.name = str;
            if (k.startsWith("data-")) {
                const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
                dataset[camel] = str;
            }
        },
        removeAttribute: (k) => attrMap.delete(k),
        addEventListener: (type, fn) => {
            if (!listeners[type]) listeners[type] = [];
            listeners[type].push(fn);
        },
        dispatch: (type, evt = {}) => {
            const e = Object.assign(
                {
                    target: node,
                    preventDefault() {},
                    stopPropagation() {},
                },
                evt
            );
            (listeners[type] || []).forEach((fn) => fn(e));
        },
        focus: () => {},
        remove: () => {
            if (node.parentNode) {
                node.parentNode.children = node.parentNode.children.filter((c) => c !== node);
                node.parentNode = null;
            }
        },
        appendChild: (child) => {
            if (child.parentNode) {
                child.parentNode.children = child.parentNode.children.filter((c) => c !== child);
            }
            child.parentNode = node;
            node.children.push(child);
            return child;
        },
        insertBefore: (child, ref) => {
            if (child.parentNode) {
                child.parentNode.children = child.parentNode.children.filter((c) => c !== child);
            }
            child.parentNode = node;
            const idx = node.children.indexOf(ref);
            if (idx === -1) node.children.push(child);
            else node.children.splice(idx, 0, child);
            return child;
        },
        insertAdjacentElement: (pos, el) => {
            if (pos === "afterend" && node.parentNode) {
                const siblings = node.parentNode.children;
                const idx = siblings.indexOf(node);
                el.parentNode = node.parentNode;
                siblings.splice(idx + 1, 0, el);
            }
            return el;
        },
        contains: (other) => {
            let cur = other;
            while (cur) {
                if (cur === node) return true;
                cur = cur.parentNode;
            }
            return false;
        },
        matches: (sel) => {
            if (sel === 'input[name="csrfmiddlewaretoken"]') {
                return node.tagName === "INPUT" && node.name === "csrfmiddlewaretoken";
            }
            if (sel === 'textarea[name="content"]') {
                return node.tagName === "TEXTAREA" && node.name === "content";
            }
            if (sel === "[data-pv-text]") {
                return attrMap.has("data-pv-text");
            }
            if (sel === "[data-pv-url]") {
                return attrMap.has("data-pv-url");
            }
            if (sel.startsWith(".")) {
                return classes.has(sel.slice(1));
            }
            if (sel.startsWith("#")) {
                return node.id === sel.slice(1);
            }
            return false;
        },
        closest: (sel) => {
            let cur = node;
            while (cur) {
                if (typeof cur.matches === "function" && cur.matches(sel)) return cur;
                cur = cur.parentNode;
            }
            return null;
        },
        querySelector: (sel) => {
            const all = node.querySelectorAll(sel);
            return all[0] || null;
        },
        querySelectorAll: (sel) => {
            const out = [];
            function walk(cur) {
                for (const ch of cur.children) {
                    if (typeof ch.matches === "function" && ch.matches(sel)) {
                        out.push(ch);
                    }
                    walk(ch);
                }
            }
            walk(node);
            return out;
        },
    };
    return node;
}

class FakeFormData {
    constructor(form) {
        this.entriesMap = new Map();
        if (form && typeof form.querySelectorAll === "function") {
            const stack = [...form.children];
            while (stack.length) {
                const cur = stack.shift();
                if (cur.name && (cur.tagName === "INPUT" || cur.tagName === "TEXTAREA")) {
                    this.entriesMap.set(cur.name, cur.value);
                }
                if (cur.children && cur.children.length) {
                    stack.push(...cur.children);
                }
            }
        }
    }
    append(k, v) {
        this.entriesMap.set(k, String(v));
    }
    get(k) {
        return this.entriesMap.has(k) ? this.entriesMap.get(k) : null;
    }
}

function bootCommentsWidgetEnv({
    withForm = true,
    inlineCsrfValue = "",
    cookie = "",
    csrfUrl = "/api/v1/comments/csrf/",
    fetchImpl,
}) {
    const src = fs.readFileSync(
        path.join(ROOT, "myblog/static/comments/js/comments_widget.js"),
        "utf8"
    );
    const docListeners = {};
    const winListeners = {};

    const sectionAttrs = {
        id: "comments-section",
        "data-is-preview": "false",
        "data-list-url": "/api/v1/pages/1/comments/",
        "data-post-url": "/api/v1/pages/1/comments/post/",
        "data-preview-url": "/api/v1/pages/1/comments/preview/",
        "data-replies-url-tpl": "/api/v1/comments/0/replies/",
        "data-edit-url-tpl": "/api/v1/comments/0/edit/",
        "data-react-url-tpl": "/api/v1/comments/0/react/",
        "data-delete-url-tpl": "/api/v1/comments/0/delete/",
        "data-allow-comments": "true",
    };
    if (csrfUrl) {
        sectionAttrs["data-csrf-url"] = csrfUrl;
    }

    const section = makeDomNode("section", sectionAttrs);
    const itemsList = makeDomNode("div", { id: "comments-items-list" });
    const formAlert = makeDomNode("div", { id: "comment-form-alert" });
    const liveStatus = makeDomNode("p", { id: "comments-live-status" });
    section.appendChild(itemsList);
    section.appendChild(formAlert);
    section.appendChild(liveStatus);

    if (inlineCsrfValue) {
        const holder = makeDomNode("div", { id: "comments-csrf-holder" });
        const hiddenCsrf = makeDomNode("input", {
            type: "hidden",
            name: "csrfmiddlewaretoken",
            value: inlineCsrfValue,
        });
        holder.appendChild(hiddenCsrf);
        section.appendChild(holder);
    }

    let form = null;
    let textarea = null;
    let submitBtn = null;
    let requestKeyInput = null;
    if (withForm) {
        form = makeDomNode("form", {
            id: "comment-post-form",
            "data-post-url": "/api/v1/pages/1/comments/post/",
            "data-list-url": "/api/v1/pages/1/comments/",
        });
        if (inlineCsrfValue) {
            form.appendChild(
                makeDomNode("input", {
                    type: "hidden",
                    name: "csrfmiddlewaretoken",
                    value: inlineCsrfValue,
                })
            );
        }
        requestKeyInput = makeDomNode("input", {
            id: "comment-request-key-input",
            type: "hidden",
            name: "request_key",
            value: "",
        });
        const bodyWrap = makeDomNode("div", { class: "comment-form-body" });
        textarea = makeDomNode("textarea", {
            id: "comment-content-textarea",
            name: "content",
            value: "你好，测试匿名评论",
        });
        bodyWrap.appendChild(textarea);
        submitBtn = makeDomNode("button", {
            id: "comment-submit-btn",
            type: "submit",
        });
        form.appendChild(requestKeyInput);
        form.appendChild(bodyWrap);
        form.appendChild(submitBtn);
        section.appendChild(form);
    }

    const byId = new Map([
        ["comments-section", section],
        ["comments-items-list", itemsList],
        ["comment-form-alert", formAlert],
        ["comments-live-status", liveStatus],
    ]);
    if (form) {
        byId.set("comment-post-form", form);
        byId.set("comment-submit-btn", submitBtn);
        byId.set("comment-request-key-input", requestKeyInput);
    }

    const document = {
        readyState: "complete",
        cookie,
        getElementById: (id) => byId.get(id) || null,
        createElement: (tag) => makeDomNode(tag),
        addEventListener: (t, fn) => {
            if (!docListeners[t]) docListeners[t] = [];
            docListeners[t].push(fn);
        },
    };

    const window = {
        document,
        location: { hash: "" },
        confirm: () => true,
        IntersectionObserver: class {
            observe() {}
            disconnect() {}
        },
        addEventListener: (t, fn) => {
            if (!winListeners[t]) winListeners[t] = [];
            winListeners[t].push(fn);
        },
    };

    const unrefSetTimeout = (fn, ms) => {
        const handle = setTimeout(fn, ms);
        if (handle && typeof handle.unref === "function") {
            handle.unref();
        }
        return handle;
    };

    vm.runInNewContext(src, {
        window,
        document,
        fetch: fetchImpl,
        FormData: FakeFormData,
        Event: function Event(t) {
            this.type = t;
        },
        setTimeout: unrefSetTimeout,
        clearTimeout,
        encodeURIComponent,
        decodeURIComponent,
        parseInt,
        console,
        Promise,
    });

    return { section, form, textarea, submitBtn, formAlert, liveStatus, itemsList };
}

test("template static contract: anonymous _comment_section.html omits csrf_token, exposes data-csrf-url, and bumps asset versions", () => {
    const commentTpl = fs.readFileSync(
        path.join(ROOT, "myblog/templates/comments/partials/_comment_section.html"),
        "utf8"
    );
    assert.match(
        commentTpl,
        /data-csrf-url="\{%\s*url\s+'api_v1:comments_csrf'\s*%\}"/,
        "_comment_section.html must declare data-csrf-url"
    );
    assert.match(
        commentTpl,
        /comments_widget\.js'\s*%\}\?v=20261231a/,
        "_comment_section.html must bump comments_widget.js cache version to 20261231a"
    );
    for (const attr of [
        "data-cb-math-css-url",
        "data-cb-katex-css-url",
        "data-cb-math-js-url",
        "data-cb-katex-js-url",
        "data-cb-mermaid-css-url",
        "data-cb-stage-viewer-css-url",
        "data-cb-mermaid-renderer-js-url",
        "data-cb-mermaid-vendor-url",
        "data-cb-stage-viewer-js-url",
        "data-cb-panzoom-vendor-url",
        "data-cb-mermaid-block-js-url",
        "data-cb-code-css-url",
        "data-cb-code-copy-js-url",
        "data-cb-code-hl-js-url",
        "data-cb-hljs-core-url",
        "data-cb-hljs-lang-base-url",
    ]) {
        assert.match(commentTpl, new RegExp(`${attr}="\\{%\\s*static\\s+`), `_comment_section.html must emit ${attr} via {% static %}`);
    }
    assert.doesNotMatch(
        commentTpl,
        /\sstyle=/i,
        "_comment_section.html must not introduce inline style= attributes"
    );

    // Verify every {% csrf_token %} tag is strictly inside an authenticated branch (never rendered for anonymous)
    const tagRegex = /\{%\s*(if\s+[^%]+|elif\s+[^%]+|else|endif|csrf_token)\s*%\}/g;
    const stack = [];
    let csrfCount = 0;
    let match;
    while ((match = tagRegex.exec(commentTpl)) !== null) {
        const token = match[1].trim();
        if (token.startsWith("if ")) {
            stack.push({
                isAuthGuard: /^if\s+request\.user\.is_authenticated$/.test(token),
                inElse: false,
            });
        } else if (token === "else") {
            if (stack.length > 0) stack[stack.length - 1].inElse = true;
        } else if (token.startsWith("elif ")) {
            if (stack.length > 0) {
                stack[stack.length - 1].isAuthGuard = false;
                stack[stack.length - 1].inElse = false;
            }
        } else if (token === "endif") {
            stack.pop();
        } else if (token === "csrf_token") {
            csrfCount += 1;
            const guarded = stack.some((frame) => frame.isAuthGuard && !frame.inElse);
            assert.equal(
                guarded,
                true,
                "every {% csrf_token %} in _comment_section.html must be strictly gated by {% if request.user.is_authenticated %}"
            );
        }
    }
    assert.equal(csrfCount, 2, "authenticated holder and form must retain both {% csrf_token %} tags");

    const baseTpl = fs.readFileSync(path.join(ROOT, "myblog/templates/base.html"), "utf8");
    assert.match(
        baseTpl,
        /analytics-tracker\.js'\s*%\}\?v=20261226b/,
        "base.html must bump analytics-tracker.js cache version"
    );
});

test("comments editor exposes configurable formula and Mermaid example catalogs with mobile-safe menus", () => {
    const widgetJs = fs.readFileSync(
        path.join(ROOT, "myblog/static/comments/js/comments_widget.js"),
        "utf8"
    );
    const widgetCss = fs.readFileSync(
        path.join(ROOT, "myblog/static/comments/css/comments_widget.css"),
        "utf8"
    );
    for (const label of ["行内公式", "分数", "求和", "矩阵", "极限", "算法复杂度"]) {
        assert.match(widgetJs, new RegExp(label), `formula catalog must include ${label}`);
    }
    for (const label of ["流程图", "时序图", "状态图", "系统结构图"]) {
        assert.match(widgetJs, new RegExp(label), `Mermaid catalog must include ${label}`);
    }
    assert.match(widgetJs, /comment-rich-counter/, "editor must expose rich-content counters");
    assert.match(widgetJs, /预览已更新/, "preview must expose a successful state");
    assert.match(widgetJs, /原文已保留/, "preview failures must preserve the source");
    assert.match(widgetCss, /\.comment-template-menu/, "template menus must have a dedicated surface");
    assert.match(widgetCss, /overflow-x:\s*auto/, "mobile toolbar must scroll instead of overflowing the page");
});

test("comments_widget.js lazily fetches CSRF via data-csrf-url when missing, backfills form hidden input, and caches token", async () => {
    const calls = [];
    const env = bootCommentsWidgetEnv({
        withForm: true,
        inlineCsrfValue: "",
        cookie: "",
        fetchImpl: (url, opts = {}) => {
            calls.push({ url, opts });
            if (url === "/api/v1/comments/csrf/") {
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    text: () => Promise.resolve(JSON.stringify({ csrf_token: "lazy-csrf-token-1" })),
                });
            }
            if (url === "/api/v1/pages/1/comments/post/") {
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    text: () => Promise.resolve(JSON.stringify({ status: "success", data: { is_publicly_visible: false } })),
                });
            }
            return Promise.resolve({
                ok: true,
                status: 200,
                text: () => Promise.resolve(JSON.stringify({ status: "success", items: [], total_count: 0, current_page: 1, total_pages: 1 })),
            });
        },
    });

    assert.equal(env.form.querySelector('input[name="csrfmiddlewaretoken"]'), null);

    // First submit: triggers 1 CSRF fetch, backfills hidden input, and sends POST with token
    env.form.dispatch("submit");
    await flushMicrotasks();

    const csrfCalls = calls.filter((c) => c.url === "/api/v1/comments/csrf/");
    assert.equal(csrfCalls.length, 1);
    assert.equal(csrfCalls[0].opts.credentials, "same-origin");

    const postCalls = calls.filter((c) => c.url === "/api/v1/pages/1/comments/post/");
    assert.equal(postCalls.length, 1);
    assert.equal(postCalls[0].opts.headers["X-CSRFToken"], "lazy-csrf-token-1");
    assert.equal(postCalls[0].opts.body.get("csrfmiddlewaretoken"), "lazy-csrf-token-1");

    const backfilled = env.form.querySelector('input[name="csrfmiddlewaretoken"]');
    assert.ok(backfilled, "hidden csrfmiddlewaretoken input must be backfilled on form");
    assert.equal(backfilled.value, "lazy-csrf-token-1");

    // Second submit: reuses cached/backfilled token with zero extra CSRF requests
    env.textarea.value = "第二条评论";
    env.form.dispatch("submit");
    await flushMicrotasks();
    assert.equal(calls.filter((c) => c.url === "/api/v1/comments/csrf/").length, 1);
    assert.equal(calls.filter((c) => c.url === "/api/v1/pages/1/comments/post/").length, 2);
});

test("comments_widget.js deduplicates concurrent CSRF fetches and works cleanly on pages without a form", async () => {
    const calls = [];
    let resolveCsrf;
    const deferredCsrf = new Promise((resolve) => {
        resolveCsrf = resolve;
    });

    const env = bootCommentsWidgetEnv({
        withForm: false,
        inlineCsrfValue: "",
        cookie: "",
        fetchImpl: (url, opts = {}) => {
            calls.push({ url, opts });
            if (url === "/api/v1/comments/csrf/") {
                return deferredCsrf;
            }
            return Promise.resolve({
                ok: true,
                status: 200,
                text: () => Promise.resolve(JSON.stringify({ status: "success", data: { like_count: 2, dislike_count: 0 } })),
            });
        },
    });

    // Two separate comment cards clicked concurrently before CSRF fetch resolves
    function makeCard(id) {
        const card = makeDomNode("div", { class: "comment-card" });
        const footer = makeDomNode("div", { class: "comment-card-footer" });
        const btn = makeDomNode("button", {
            class: "react-btn react-like-btn",
            "data-id": String(id),
            "data-reaction": "1",
        });
        footer.appendChild(btn);
        card.appendChild(footer);
        env.itemsList.appendChild(card);
        return btn;
    }

    const btn1 = makeCard(11);
    const btn2 = makeCard(12);

    env.section.dispatch("click", { target: btn1 });
    env.section.dispatch("click", { target: btn2 });
    await flushMicrotasks(2);

    assert.equal(
        calls.filter((c) => c.url === "/api/v1/comments/csrf/").length,
        1,
        "concurrent callers must share a single in-flight CSRF request"
    );
    assert.equal(
        calls.filter((c) => c.url.includes("/react/")).length,
        0,
        "POST react requests must wait until CSRF token resolves"
    );

    resolveCsrf({
        ok: true,
        status: 200,
        text: () => Promise.resolve(JSON.stringify({ csrf_token: "shared-tok-2" })),
    });
    await flushMicrotasks();

    const reactCalls = calls.filter((c) => c.url.includes("/react/"));
    assert.equal(reactCalls.length, 2);
    assert.equal(reactCalls[0].opts.headers["X-CSRFToken"], "shared-tok-2");
    assert.equal(reactCalls[1].opts.headers["X-CSRFToken"], "shared-tok-2");
});

test("comments_widget.js surfaces clear error when CSRF fetch fails and retries cleanly on next attempt", async () => {
    const calls = [];
    let csrfAttempt = 0;
    const env = bootCommentsWidgetEnv({
        withForm: true,
        inlineCsrfValue: "",
        cookie: "",
        fetchImpl: (url, opts = {}) => {
            calls.push({ url, opts });
            if (url === "/api/v1/comments/csrf/") {
                csrfAttempt += 1;
                if (csrfAttempt === 1) {
                    return Promise.reject(new Error("csrf endpoint offline"));
                }
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    text: () => Promise.resolve(JSON.stringify({ csrf_token: "retry-tok-3" })),
                });
            }
            return Promise.resolve({
                ok: true,
                status: 200,
                text: () => Promise.resolve(JSON.stringify({ status: "success", data: { is_publicly_visible: true } })),
            });
        },
    });

    // Attempt 1: CSRF fetch fails -> no POST sent, button unlocked, alert shown
    env.form.dispatch("submit");
    await flushMicrotasks();

    assert.equal(calls.filter((c) => c.url === "/api/v1/comments/csrf/").length, 1);
    assert.equal(calls.filter((c) => c.url === "/api/v1/pages/1/comments/post/").length, 0);
    assert.equal(env.submitBtn.disabled, false);
    assert.match(env.formAlert.textContent, /安全校验/);

    // Attempt 2: user retries -> CSRF fetch runs again and POST succeeds
    env.form.dispatch("submit");
    await flushMicrotasks();

    assert.equal(calls.filter((c) => c.url === "/api/v1/comments/csrf/").length, 2);
    const postCalls = calls.filter((c) => c.url === "/api/v1/pages/1/comments/post/");
    assert.equal(postCalls.length, 1);
    assert.equal(postCalls[0].opts.headers["X-CSRFToken"], "retry-tok-3");
});

test("comments_widget.js skips CSRF fetch when inline input or csrftoken cookie already exists", async () => {
    // Case 1: Inline hidden input (authenticated page)
    const callsInline = [];
    const envInline = bootCommentsWidgetEnv({
        withForm: true,
        inlineCsrfValue: "inline-csrf-tok",
        cookie: "",
        fetchImpl: (url, opts = {}) => {
            callsInline.push({ url, opts });
            return Promise.resolve({
                ok: true,
                status: 200,
                text: () => Promise.resolve(JSON.stringify({ status: "success", data: { is_publicly_visible: true } })),
            });
        },
    });
    envInline.form.dispatch("submit");
    await flushMicrotasks();
    assert.equal(callsInline.filter((c) => c.url === "/api/v1/comments/csrf/").length, 0);
    const inlinePost = callsInline.find((c) => c.url === "/api/v1/pages/1/comments/post/");
    assert.equal(inlinePost.opts.headers["X-CSRFToken"], "inline-csrf-tok");

    // Case 2: Existing csrftoken cookie
    const callsCookie = [];
    const envCookie = bootCommentsWidgetEnv({
        withForm: true,
        inlineCsrfValue: "",
        cookie: "theme=light; csrftoken=cookie-csrf-tok; other=1",
        fetchImpl: (url, opts = {}) => {
            callsCookie.push({ url, opts });
            return Promise.resolve({
                ok: true,
                status: 200,
                text: () => Promise.resolve(JSON.stringify({ status: "success", data: { is_publicly_visible: true } })),
            });
        },
    });
    envCookie.form.dispatch("submit");
    await flushMicrotasks();
    assert.equal(callsCookie.filter((c) => c.url === "/api/v1/comments/csrf/").length, 0);
    const cookiePost = callsCookie.find((c) => c.url === "/api/v1/pages/1/comments/post/");
    assert.equal(cookiePost.opts.headers["X-CSRFToken"], "cookie-csrf-tok");
});

test("comments_widget.js preview, delete, and inline edit POSTs all lazily fetch CSRF token", async () => {
    const calls = [];
    const env = bootCommentsWidgetEnv({
        withForm: true,
        inlineCsrfValue: "",
        cookie: "",
        fetchImpl: (url, opts = {}) => {
            calls.push({ url, opts });
            if (url === "/api/v1/comments/csrf/") {
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    text: () => Promise.resolve(JSON.stringify({ csrf_token: "ops-csrf-tok" })),
                });
            }
            if (url === "/api/v1/pages/1/comments/preview/") {
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    text: () => Promise.resolve(JSON.stringify({ status: "success", is_empty: false, safe_html: "<p>ok</p>" })),
                });
            }
            return Promise.resolve({
                ok: true,
                status: 200,
                text: () => Promise.resolve(JSON.stringify({ status: "success", data: { status: "approved" } })),
            });
        },
    });

    // 1. Trigger preview mode button on editor toolbar
    const previewBtn = env.form
        .querySelectorAll(".comment-mode-btn")
        .find((b) => b.getAttribute("data-mode") === "preview");
    assert.ok(previewBtn, "preview mode button should exist");
    previewBtn.dispatch("click");
    await flushMicrotasks();

    // 2. Trigger delete action
    const delBtn = makeDomNode("button", { class: "delete-comment-btn", "data-id": "77" });
    env.itemsList.appendChild(delBtn);
    env.section.dispatch("click", { target: delBtn });
    await flushMicrotasks();

    // 3. Trigger inline edit open & submit
    const editCard = makeDomNode("div", { class: "comment-card" });
    const editFooter = makeDomNode("div", { class: "comment-card-footer" });
    const editBtn = makeDomNode("button", {
        class: "edit-comment-btn",
        "data-id": "88",
        "data-raw-content": "更新后的内容",
    });
    editFooter.appendChild(editBtn);
    editCard.appendChild(editFooter);
    env.itemsList.appendChild(editCard);
    env.section.dispatch("click", { target: editBtn });
    const editForm = editCard.querySelector(".comment-inline-edit-form");
    assert.ok(editForm, "inline edit form should mount");
    editForm.dispatch("submit");
    await flushMicrotasks();

    assert.equal(calls.filter((c) => c.url === "/api/v1/comments/csrf/").length, 1);
    const previewCall = calls.find((c) => c.url === "/api/v1/pages/1/comments/preview/");
    const deleteCall = calls.find((c) => c.url === "/api/v1/comments/77/delete/");
    const editCall = calls.find((c) => c.url === "/api/v1/comments/88/edit/");
    assert.equal(previewCall.opts.headers["X-CSRFToken"], "ops-csrf-tok");
    assert.equal(deleteCall.opts.headers["X-CSRFToken"], "ops-csrf-tok");
    assert.equal(editCall.opts.headers["X-CSRFToken"], "ops-csrf-tok");
});

test("analytics-tracker.js hydratePublicPvStats deduplicates URLs, updates via textContent, hides disabled, degrades silently, and has zero innerHTML", async () => {
    const trackerSrc = fs.readFileSync(
        path.join(ROOT, "myblog/apps/analytics/static/analytics/js/analytics-tracker.js"),
        "utf8"
    );
    assert.doesNotMatch(
        trackerSrc,
        /innerHTML|outerHTML|insertAdjacentHTML/,
        "analytics-tracker.js must have zero innerHTML/outerHTML/insertAdjacentHTML"
    );
    assert.doesNotMatch(trackerSrc, /transition\s*:\s*all/i);

    function makePvPill(url) {
        const pill = makeDomNode("span", { class: "detail-stat-pill", "data-pv-url": url });
        const textSpan = makeDomNode("span", { "data-pv-text": "" });
        textSpan.textContent = "累计阅读 — · 今日 —";
        pill.appendChild(textSpan);
        return { pill, textSpan };
    }

    const a1 = makePvPill("/api/v1/analytics/pages/10/public-stats/");
    const a2 = makePvPill("/api/v1/analytics/pages/10/public-stats/");
    const disabledPill = makePvPill("/api/v1/analytics/pages/20/public-stats/");
    const serverErrPill = makePvPill("/api/v1/analytics/pages/30/public-stats/");
    const networkErrPill = makePvPill("/api/v1/analytics/pages/40/public-stats/");
    const pills = [a1.pill, a2.pill, disabledPill.pill, serverErrPill.pill, networkErrPill.pill];

    const fetchCalls = [];
    const fetchMock = (url, opts = {}) => {
        fetchCalls.push({ url, opts });
        if (url === "/api/v1/analytics/pages/10/public-stats/") {
            return Promise.resolve({
                ok: true,
                status: 200,
                json: () => Promise.resolve({
                    enabled: true,
                    total_label: "1.2k",
                    today_label: "<b>34</b>",
                }),
            });
        }
        if (url === "/api/v1/analytics/pages/20/public-stats/") {
            return Promise.resolve({
                ok: true,
                status: 200,
                json: () => Promise.resolve({ enabled: false }),
            });
        }
        if (url === "/api/v1/analytics/pages/30/public-stats/") {
            return Promise.resolve({
                ok: false,
                status: 500,
                json: () => Promise.resolve({ detail: "server error" }),
            });
        }
        if (url === "/api/v1/analytics/pages/40/public-stats/") {
            return Promise.reject(new Error("network offline"));
        }
        return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
    };

    const document = {
        readyState: "complete",
        visibilityState: "visible",
        cookie: "",
        referrer: "",
        querySelector: () => null,
        querySelectorAll: (sel) => (sel === "[data-pv-url]" ? pills : []),
        addEventListener: () => {},
    };

    const window = {
        document,
        fetch: fetchMock,
        addEventListener: () => {},
        removeEventListener: () => {},
    };

    vm.runInNewContext(trackerSrc, {
        window,
        document,
        Promise,
        URL,
        console,
    });
    await flushMicrotasks();

    // Duplicate URL only fetched once with credentials: 'same-origin'
    const page10Calls = fetchCalls.filter((c) => c.url === "/api/v1/analytics/pages/10/public-stats/");
    assert.equal(page10Calls.length, 1);
    assert.equal(page10Calls[0].opts.credentials, "same-origin");
    assert.equal(fetchCalls.length, 4, "4 unique URLs should produce exactly 4 fetch calls");

    // Enabled pills updated strictly via textContent (no innerHTML writes, literal HTML not parsed)
    assert.equal(a1.textSpan.textContent, "累计阅读 1.2k · 今日 <b>34</b>");
    assert.equal(a2.textSpan.textContent, "累计阅读 1.2k · 今日 <b>34</b>");
    assert.equal(a1.textSpan._innerHTMLWrites, 0);
    assert.equal(a2.textSpan._innerHTMLWrites, 0);
    assert.equal(a1.pill.hidden, false);
    assert.equal(a2.pill.hidden, false);

    // Disabled pill hidden
    assert.equal(disabledPill.pill.hidden, true);

    // Non-200 and network failure silently preserve placeholder text and visibility
    assert.equal(serverErrPill.textSpan.textContent, "累计阅读 — · 今日 —");
    assert.equal(serverErrPill.pill.hidden, false);
    assert.equal(networkErrPill.textSpan.textContent, "累计阅读 — · 今日 —");
    assert.equal(networkErrPill.pill.hidden, false);
});

test("captcha_widget hydrates CSRF token on cold anonymous page before issuing challenge", async () => {
    const captchaSrc = fs.readFileSync(
        path.join(ROOT, "myblog", "static", "captcha", "js", "captcha_widget.js"),
        "utf8"
    );
    const calls = [];
    const imgEl = { src: "", hidden: true, addEventListener: () => {}, getAttribute: function (k) { return k === "src" ? this.src : null; } };
    const idInput = { value: "" };
    const codeInput = { value: "" };
    const refreshBtn = { disabled: false, addEventListener: () => {} };
    const statusEl = { textContent: "" };
    const root = {
        dataset: {},
        getAttribute: (k) => {
            if (k === "data-issue-url") return "/api/v1/captcha/challenges/";
            if (k === "data-csrf-url") return "/api/v1/comments/csrf/";
            if (k === "data-captcha-scope") return "comment_guest";
            if (k === "data-defer-load") return "false";
            return null;
        },
        closest: () => null,
        querySelector: (sel) => {
            if (sel === ".js-captcha-image") return imgEl;
            if (sel === 'input[name="captcha_id"]') return idInput;
            if (sel === 'input[name="captcha_code"]') return codeInput;
            if (sel === ".js-captcha-refresh") return refreshBtn;
            if (sel === ".js-captcha-status") return statusEl;
            return null;
        },
    };
    const listeners = {};
    const window = {};
    const document = {
        cookie: "",
        querySelectorAll: (sel) => (sel === ".js-captcha-widget" ? [root] : []),
        addEventListener: (name, fn) => { listeners[name] = fn; },
    };
    const fetch = async (url, opts) => {
        calls.push({ url, opts });
        if (url === "/api/v1/comments/csrf/") {
            document.cookie = "csrftoken=hydrated-csrf-token";
            return { ok: true, json: async () => ({ csrf_token: "hydrated-csrf-token" }) };
        }
        if (url === "/api/v1/captcha/challenges/") {
            assert.equal(opts.headers["X-CSRFToken"], "hydrated-csrf-token");
            return {
                ok: true,
                json: async () => ({
                    status: "success",
                    captcha_id: "cap-123",
                    image_data_url: "data:image/png;base64,abc",
                }),
            };
        }
        throw new Error(`Unexpected fetch: ${url}`);
    };
    vm.runInNewContext(captchaSrc, { window, document, fetch, Promise, console });
    assert.equal(typeof listeners.DOMContentLoaded, "function");
    listeners.DOMContentLoaded();
    await flushMicrotasks();
    assert.equal(calls.length, 2);
    assert.equal(calls[0].url, "/api/v1/comments/csrf/");
    assert.equal(calls[1].url, "/api/v1/captcha/challenges/");
    assert.equal(idInput.value, "cap-123");
    assert.equal(imgEl.hidden, false);
});

function bootRichAssetEnv({
    items = [],
    existingLinks = [],
    existingScripts = [],
    failUrls = [],
    preloadedGlobals = {},
} = {}) {
    const src = fs.readFileSync(
        path.join(ROOT, "myblog/static/comments/js/comments_widget.js"),
        "utf8"
    );
    const docListeners = {};
    const winListeners = {};
    const appended = [];
    const calls = { math: 0, mermaid: 0, code: 0 };
    const failSet = new Set(failUrls);

    const section = makeDomNode("section", {
        id: "comments-section",
        "data-is-preview": "false",
        "data-list-url": "/api/v1/pages/4564/comments/",
        "data-post-url": "/api/v1/pages/4564/comments/post/",
        "data-allow-comments": "true",
        "data-cb-math-css-url": "/static/content_blocks/css/math.css",
        "data-cb-katex-css-url": "/static/vendor/katex/katex.min.css",
        "data-cb-math-js-url": "/static/content_blocks/js/math-render.js?v=20261218a",
        "data-cb-katex-js-url": "/static/vendor/katex/katex.min.js",
        "data-cb-mermaid-css-url": "/static/content_blocks/css/mermaid-block.css?v=20261124a",
        "data-cb-stage-viewer-css-url": "/static/content_blocks/css/stage-viewer.css?v=20261127a",
        "data-cb-mermaid-renderer-js-url": "/static/content_blocks/js/mermaid-renderer.js?v=20261218a",
        "data-cb-mermaid-vendor-url": "/static/vendor/mermaid/mermaid.min.js",
        "data-cb-stage-viewer-js-url": "/static/content_blocks/js/stage-viewer.js?v=20261218a",
        "data-cb-panzoom-vendor-url": "/static/vendor/panzoom/panzoom.min.js",
        "data-cb-mermaid-block-js-url": "/static/content_blocks/js/mermaid-block.js?v=20261127a",
        "data-cb-code-css-url": "/static/content_blocks/css/code-highlighting.css?v=20261124a",
        "data-cb-code-copy-js-url": "/static/content_blocks/js/code-copy.js?v=20261223b",
        "data-cb-code-hl-js-url": "/static/content_blocks/js/code-highlighting.js?v=20261226a",
        "data-cb-hljs-core-url": "/static/vendor/highlightjs/highlight.min.js",
        "data-cb-hljs-lang-base-url": "/static/vendor/highlightjs/languages/",
    });
    const itemsList = makeDomNode("div", { id: "comments-items-list" });
    const state = { hasMath: false, hasMermaid: false, hasCode: false };
    itemsList.querySelector = (sel) => {
        if (sel.includes(".cb-math") && state.hasMath) return makeDomNode("span", { class: "cb-math" });
        if (sel.includes("data-cb-mermaid") && state.hasMermaid) return makeDomNode("div", { class: "cb-mermaid" });
        return null;
    };
    itemsList.querySelectorAll = (sel) => {
        if (sel.includes("pre > code") && state.hasCode) {
            const c = makeDomNode("code");
            c.closest = () => null;
            return [c];
        }
        if (sel.includes("pre > code") && state.hasMermaid) {
            const mmdCode = makeDomNode("code");
            mmdCode.closest = (s) => (s.includes("mermaid") ? {} : null);
            return [mmdCode];
        }
        return [];
    };

    const head = {
        children: [],
        appendChild: (el) => {
            const url = el.tagName === "LINK" ? el.href : el.src;
            const attrs = {};
            for (const attr of [
                "data-katex-url",
                "data-mermaid-url",
                "data-panzoom-url",
                "data-hljs-core-url",
                "data-hljs-lang-base-url",
            ]) {
                const val = el.getAttribute(attr);
                if (val) attrs[attr] = val;
            }
            appended.push({ tag: el.tagName, url, attrs, async: el.async });
            head.children.push(el);
            setImmediate(() => {
                if (failSet.has(url)) {
                    failSet.delete(url);
                    if (typeof el.onerror === "function") el.onerror(new Error("boom"));
                    return;
                }
                if (el.tagName === "SCRIPT") {
                    if (url.includes("math-render.js")) {
                        window.renderContentMath = () => { calls.math += 1; };
                    } else if (url.includes("mermaid-renderer.js")) {
                        window.CBMermaidRenderer = {};
                    } else if (url.includes("stage-viewer.js")) {
                        window.CBStageViewer = {};
                    } else if (url.includes("mermaid-block.js")) {
                        window.initMermaidBlocks = () => { calls.mermaid += 1; };
                    } else if (url.includes("code-copy.js")) {
                        window.initCodeCopy = () => {};
                    } else if (url.includes("code-highlighting.js")) {
                        window.enhanceCodeBlocks = () => { calls.code += 1; };
                    }
                }
                if (typeof el.onload === "function") el.onload();
            });
            return el;
        },
    };

    const window = Object.assign({
        location: { href: "http://192.168.20.5:18089/tech/tc-complex-markdown-qa/", hash: "#comments-section" },
        addEventListener: (t, fn) => {
            if (!winListeners[t]) winListeners[t] = [];
            winListeners[t].push(fn);
        },
    }, preloadedGlobals);
    const document = {
        readyState: "loading",
        cookie: "",
        head,
        getElementById: (id) => {
            if (id === "comments-section") return section;
            if (id === "comments-items-list") return itemsList;
            return null;
        },
        querySelectorAll: (sel) => {
            if (sel === 'link[rel="stylesheet"]') return existingLinks;
            if (sel === "script[src]") return existingScripts;
            return [];
        },
        createElement: (tag) => makeDomNode(tag),
        createTextNode: (txt) => ({ nodeType: 3, textContent: String(txt), parentNode: null }),
        addEventListener: (t, fn) => {
            if (!docListeners[t]) docListeners[t] = [];
            docListeners[t].push(fn);
        },
    };
    window.document = document;

    const fetch = async () => ({
        ok: true,
        status: 200,
        text: async () => JSON.stringify({
            status: "success",
            total_count: items.length,
            current_page: 1,
            total_pages: 1,
            items,
        }),
    });

    vm.runInNewContext(src, {
        window,
        document,
        fetch,
        URL,
        Map,
        Set,
        Promise,
        encodeURIComponent,
        parseInt,
        console,
    });
    return {
        state,
        appended,
        calls,
        itemsList,
        boot: () => (docListeners.DOMContentLoaded || []).forEach((fn) => fn()),
    };
}

test("comments_widget.js keeps plain comments asset-free and lazy-loads math/mermaid/code in dependency order", async () => {
    // 1. Plain comment: zero content_blocks assets loaded
    const plain = bootRichAssetEnv({
        items: [{ id: 1, author: { name: "u" }, safe_html: "<p>纯文本</p>", reply_count: 0 }],
    });
    plain.boot();
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(plain.itemsList.children.length, 1);
    assert.equal(plain.appended.length, 0);

    // 2. Math + Mermaid comment (with mermaid source code inside pre>code): loads math & mermaid+stage-viewer, skips code-highlighting
    const rich = bootRichAssetEnv({
        items: [{ id: 208, author: { name: "admin" }, safe_html: "<div class='cb-mermaid'></div>", reply_count: 0 }],
    });
    rich.state.hasMath = true;
    rich.state.hasMermaid = true;
    rich.boot();
    await new Promise((r) => setTimeout(r, 60));
    const urls = rich.appended.map((x) => x.url);
    assert.equal(urls.some((u) => u.includes("code-highlighting")), false, "mermaid source code must not trigger code-highlighting");
    assert.equal(urls.some((u) => u.includes("code-copy.js")), false);
    const mmdRendererIdx = urls.findIndex((u) => u.includes("mermaid-renderer.js"));
    const stageIdx = urls.findIndex((u) => u.includes("stage-viewer.js"));
    const mmdBlockIdx = urls.findIndex((u) => u.includes("mermaid-block.js"));
    const mmdCssIdx = urls.findIndex((u) => u.includes("mermaid-block.css"));
    assert.ok(mmdCssIdx >= 0 && mmdRendererIdx >= 0 && stageIdx >= 0 && mmdBlockIdx > mmdRendererIdx && mmdBlockIdx > stageIdx);
    assert.equal(rich.appended[mmdRendererIdx].attrs["data-mermaid-url"], "/static/vendor/mermaid/mermaid.min.js");
    assert.equal(rich.appended[stageIdx].attrs["data-panzoom-url"], "/static/vendor/panzoom/panzoom.min.js");
    const mathJsIdx = urls.findIndex((u) => u.includes("math-render.js"));
    assert.equal(rich.appended[mathJsIdx].attrs["data-katex-url"], "/static/vendor/katex/katex.min.js");
    assert.equal(rich.calls.math, 1);
    assert.equal(rich.calls.mermaid, 1);

    // 3. Code comment: loads code-highlighting.css + code-copy.js before code-highlighting.js
    const code = bootRichAssetEnv({
        items: [{ id: 2, author: { name: "u" }, safe_html: "<pre><code>x = 1</code></pre>", reply_count: 0 }],
    });
    code.state.hasCode = true;
    code.boot();
    await new Promise((r) => setTimeout(r, 60));
    const codeUrls = code.appended.map((x) => x.url);
    const copyIdx = codeUrls.findIndex((u) => u.includes("code-copy.js"));
    const hlIdx = codeUrls.findIndex((u) => u.includes("code-highlighting.js"));
    assert.ok(codeUrls.some((u) => u.includes("code-highlighting.css")));
    assert.ok(copyIdx >= 0 && hlIdx > copyIdx);
    assert.equal(code.appended[hlIdx].attrs["data-hljs-core-url"], "/static/vendor/highlightjs/highlight.min.js");
    assert.equal(code.appended[hlIdx].attrs["data-hljs-lang-base-url"], "/static/vendor/highlightjs/languages/");
    assert.equal(code.calls.code, 1);

    // 4. Optional stage-viewer failure must not block mermaid-block.js
    const stageFail = bootRichAssetEnv({
        items: [{ id: 3, author: { name: "u" }, safe_html: "<div class='cb-mermaid'></div>", reply_count: 0 }],
        failUrls: ["/static/content_blocks/js/stage-viewer.js?v=20261218a"],
    });
    stageFail.state.hasMermaid = true;
    stageFail.boot();
    await new Promise((r) => setTimeout(r, 60));
    assert.ok(stageFail.appended.some((x) => x.url.includes("mermaid-block.js")));
    assert.equal(stageFail.calls.mermaid, 1);

    // 5. Already-loaded globals + existing stylesheet avoid duplicate script/link injection
    let preloadedMathCalls = 0;
    const preloaded = bootRichAssetEnv({
        items: [{ id: 4, author: { name: "u" }, safe_html: "<span class='cb-math'></span>", reply_count: 0 }],
        existingLinks: [
            { getAttribute: (k) => (k === "href" ? "/static/content_blocks/css/math.css" : null), sheet: {} },
            { getAttribute: (k) => (k === "href" ? "/static/vendor/katex/katex.min.css" : null), sheet: {} },
        ],
        preloadedGlobals: { renderContentMath: () => { preloadedMathCalls += 1; } },
    });
    preloaded.state.hasMath = true;
    preloaded.boot();
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(preloaded.appended.length, 0);
    assert.equal(preloadedMathCalls, 1);

    // 6. Required mermaid-renderer failure must not inject broken mermaid-block.js
    const mmdFail = bootRichAssetEnv({
        items: [{ id: 5, author: { name: "u" }, safe_html: "<div class='cb-mermaid'></div>", reply_count: 0 }],
        failUrls: ["/static/content_blocks/js/mermaid-renderer.js?v=20261218a"],
    });
    mmdFail.state.hasMermaid = true;
    mmdFail.boot();
    await new Promise((r) => setTimeout(r, 60));
    assert.equal(mmdFail.appended.some((x) => x.url.includes("mermaid-block.js")), false);
    assert.equal(mmdFail.calls.mermaid, 0);
});
