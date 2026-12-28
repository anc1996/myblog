"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const JS_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_ai/static/content_ai/js/admin-content-suggestions.js"
);
const CSS_PATH = path.resolve(
    __dirname,
    "../../myblog/apps/content_ai/static/content_ai/css/admin-content-suggestions.css"
);

const api = require(JS_PATH);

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

function matchSimpleSelector(el, selector) {
    const sel = selector.trim();
    if (!sel) return false;
    if (sel.includes(",")) {
        return sel.split(",").some((part) => matchSimpleSelector(el, part));
    }
    let rest = sel;
    let tagPart = "";
    const tagMatch = rest.match(/^([a-zA-Z0-9_-]+)/);
    if (tagMatch) {
        tagPart = tagMatch[1].toUpperCase();
        rest = rest.slice(tagMatch[0].length);
    }
    if (tagPart && el.tagName !== tagPart) return false;

    while (rest.length > 0) {
        if (rest.startsWith("#")) {
            const m = rest.match(/^#([a-zA-Z0-9_-]+)/);
            if (!m || el.id !== m[1]) return false;
            rest = rest.slice(m[0].length);
        } else if (rest.startsWith(".")) {
            const m = rest.match(/^\.([a-zA-Z0-9_-]+)/);
            if (!m) return false;
            const clsList = String(el.className || "").split(/\s+/).filter(Boolean);
            if (!clsList.includes(m[1]) && !el.classList.contains(m[1])) return false;
            rest = rest.slice(m[0].length);
        } else if (rest.startsWith("[")) {
            const m = rest.match(/^\[([a-zA-Z0-9_-]+)(?:([\^$]?)=["']([^"']*)["'])?\]/);
            if (!m) return false;
            const attrName = m[1];
            const op = m[2] || "";
            const expected = m[3];
            const actual = attrName === "name" ? (el.name || el.getAttribute("name")) : el.getAttribute(attrName);
            if (expected === undefined) {
                if (actual === null || actual === undefined) return false;
            } else {
                if (actual === null || actual === undefined) return false;
                const strVal = String(actual);
                if (op === "^") {
                    if (!strVal.startsWith(expected)) return false;
                } else if (op === "$") {
                    if (!strVal.endsWith(expected)) return false;
                } else if (strVal !== expected) {
                    return false;
                }
            }
            rest = rest.slice(m[0].length);
        } else {
            return false;
        }
    }
    return true;
}

function createMockElement(tagName, attrs = {}, ownerDoc = null) {
    const attrMap = new Map();
    const listeners = new Map();
    const children = [];

    const el = {
        nodeType: 1,
        tagName: String(tagName || "DIV").toUpperCase(),
        className: "",
        classList: createMockClassList(),
        hidden: false,
        disabled: false,
        type: "",
        value: "",
        name: "",
        id: "",
        _textContent: "",
        focused: false,
        parentNode: null,
        childNodes: children,
        _ownerDoc: ownerDoc,
        get innerHTML() {
            throw new Error("innerHTML access is forbidden in admin-content-suggestions");
        },
        set innerHTML(_v) {
            throw new Error("innerHTML assignment is forbidden in admin-content-suggestions");
        },
        get textContent() {
            if (children.length === 0) return el._textContent;
            return el._textContent + children.map((c) => c.textContent || "").join("");
        },
        set textContent(v) {
            children.length = 0;
            el._textContent = String(v === null || v === undefined ? "" : v);
        },
        get firstChild() {
            return children[0] || null;
        },
        get nextSibling() {
            if (!el.parentNode) return null;
            const siblings = el.parentNode.childNodes;
            const idx = siblings.indexOf(el);
            return idx >= 0 && idx + 1 < siblings.length ? siblings[idx + 1] : null;
        },
        appendChild(child) {
            if (child.parentNode && child.parentNode !== el) {
                child.parentNode.removeChild(child);
            }
            child.parentNode = el;
            children.push(child);
            return child;
        },
        insertBefore(newChild, refChild) {
            if (newChild.parentNode) {
                newChild.parentNode.removeChild(newChild);
            }
            newChild.parentNode = el;
            if (!refChild) {
                children.push(newChild);
                return newChild;
            }
            const idx = children.indexOf(refChild);
            if (idx < 0) children.push(newChild);
            else children.splice(idx, 0, newChild);
            return newChild;
        },
        removeChild(child) {
            const idx = children.indexOf(child);
            if (idx >= 0) {
                children.splice(idx, 1);
                child.parentNode = null;
            }
            return child;
        },
        contains(node) {
            if (!node) return false;
            if (node === el) return true;
            for (const c of children) {
                if (typeof c.contains === "function" && c.contains(node)) return true;
            }
            return false;
        },
        setAttribute(k, v) {
            const key = String(k);
            const val = String(v);
            if (key.toLowerCase() === "style") {
                throw new Error("inline style attribute is forbidden");
            }
            attrMap.set(key, val);
            if (key === "id") el.id = val;
            if (key === "name") el.name = val;
            if (key === "type") el.type = val;
            if (key === "class") el.className = val;
        },
        getAttribute(k) {
            const key = String(k);
            if (key === "id" && el.id) return el.id;
            if (key === "name" && el.name) return el.name;
            if (key === "type" && el.type) return el.type;
            if (key === "class" && el.className) return el.className;
            return attrMap.has(key) ? attrMap.get(key) : null;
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
            if (evt.bubbles && el.parentNode && typeof el.parentNode.dispatchEvent === "function") {
                el.parentNode.dispatchEvent(evt);
            }
        },
        click() {
            if (el.disabled) return;
            el.dispatchEvent({ type: "click", bubbles: true, target: el, preventDefault() {} });
        },
        focus() {
            el.focused = true;
            if (el._ownerDoc) el._ownerDoc.activeElement = el;
        },
        querySelectorAll(sel) {
            const found = [];
            function walk(node) {
                for (const c of node.childNodes) {
                    if (matchSimpleSelector(c, sel)) found.push(c);
                    walk(c);
                }
            }
            walk(el);
            return found;
        },
        querySelector(sel) {
            const all = el.querySelectorAll(sel);
            return all.length > 0 ? all[0] : null;
        }
    };

    for (const [k, v] of Object.entries(attrs)) {
        if (k === "value") el.value = String(v);
        else el.setAttribute(k, v);
    }
    return el;
}

function createMockDocument(options = {}) {
    const docListeners = new Map();
    const doc = {
        cookie: options.cookie || "sessionid=secret-session; csrftoken=csrf-cookie-val",
        activeElement: null,
        readyState: "complete",
        body: null,
        createElement(tag) {
            return createMockElement(tag, {}, doc);
        },
        createElementNS(_ns, tag) {
            return createMockElement(tag, {}, doc);
        },
        getElementById(id) {
            if (!doc.body) return null;
            return doc.body.querySelector("#" + id);
        },
        querySelector(sel) {
            if (!doc.body) return null;
            return doc.body.querySelector(sel);
        },
        querySelectorAll(sel) {
            if (!doc.body) return [];
            return doc.body.querySelectorAll(sel);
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
    doc.body = createMockElement("body", {}, doc);
    return doc;
}

function createEditorHarness(options = {}) {
    const doc = createMockDocument({ cookie: options.cookie });
    const main = doc.createElement("main");
    main.id = "main";
    const form = doc.createElement("form");
    form.id = "page-edit-form";
    form.setAttribute("data-edit-form", "true");
    main.appendChild(form);
    doc.body.appendChild(main);

    const csrfInput = doc.createElement("input");
    csrfInput.setAttribute("type", "hidden");
    csrfInput.setAttribute("name", "csrfmiddlewaretoken");
    csrfInput.value = options.csrfToken !== undefined ? options.csrfToken : "csrf-form-token";
    form.appendChild(csrfInput);

    const titleInput = doc.createElement("input");
    titleInput.setAttribute("id", "id_title");
    titleInput.setAttribute("name", "title");
    titleInput.setAttribute("type", "text");
    titleInput.value = options.title || "Wagtail 标签推荐实战";
    form.appendChild(titleInput);

    const summaryInput = doc.createElement("textarea");
    summaryInput.setAttribute("id", "id_summary");
    summaryInput.setAttribute("name", "summary");
    summaryInput.value = options.summary || "记录 Django 与 Wagtail 后台建议面板的设计与验证。";
    form.appendChild(summaryInput);

    const tagsInput = doc.createElement("input");
    tagsInput.setAttribute("id", "id_tags");
    tagsInput.setAttribute("name", "tags");
    tagsInput.setAttribute("type", "text");
    tagsInput.value = options.tags !== undefined ? options.tags : "Django, Python";
    form.appendChild(tagsInput);

    const bodyCount = doc.createElement("input");
    bodyCount.setAttribute("type", "hidden");
    bodyCount.setAttribute("name", "body-count");
    bodyCount.value = "1";
    form.appendChild(bodyCount);

    const b0Type = doc.createElement("input");
    b0Type.setAttribute("type", "hidden");
    b0Type.setAttribute("name", "body-0-type");
    b0Type.value = "markdown";
    form.appendChild(b0Type);

    const b0Val = doc.createElement("textarea");
    b0Val.setAttribute("name", "body-0-value");
    b0Val.value = options.bodyText || "本文介绍 Wagtail StreamField 与标签词库匹配。";
    form.appendChild(b0Val);

    let storageTouched = false;
    const mockWin = {
        location: { pathname: options.pathname || "/admin/pages/123/edit/" },
        CONTENT_SUGGESTIONS_CONFIG:
            options.config !== undefined
                ? options.config
                : { previewUrl: "/admin/content-suggestions/editor/preview/", limits: { tags: 5, related: 6 } },
        get localStorage() {
            storageTouched = true;
            throw new Error("localStorage must never be accessed");
        },
        get sessionStorage() {
            storageTouched = true;
            throw new Error("sessionStorage must never be accessed");
        },
        Event: function MockEvent(type, init) {
            return { type, bubbles: Boolean(init && init.bubbles) };
        }
    };
    if (options.jQuery !== undefined) {
        mockWin.jQuery = options.jQuery;
    }

    const fetchCalls = [];
    const defaultFetch = async (url, init) => {
        fetchCalls.push({ url, init });
        const reqBody = JSON.parse(init.body);
        return {
            ok: true,
            status: 200,
            async json() {
                return {
                    ok: true,
                    snapshot_fingerprint: "sha256:test-fp-1",
                    session_nonce: reqBody.session_nonce,
                    type_key: "blog_page",
                    capabilities: {
                        tag_suggestions_enabled: true,
                        auto_related_enabled: true,
                        manual_related_supported: false
                    },
                    tags: [
                        { id: 1, name: "Django", slug: "django", score: 9.2, evidence: "标题命中 Django", exact_count: 2, source: "vocabulary" },
                        { id: 2, name: "Wagtail", slug: "wagtail", score: 8.6, evidence: "正文高频出现 Wagtail", exact_count: 3, source: "vocabulary" },
                        { id: 3, name: "PostgreSQL", slug: "postgresql", score: 6.4, evidence: "关联技术栈", exact_count: 1, source: "vocabulary" }
                    ],
                    related: [
                        { page_id: 456, title: "Wagtail 8.1 后台架构笔记", url: "/blog/wagtail-81-admin/", type_key: "blog", source: "tag", reason_label: "标签相关", authored_on: "2026-12-01" }
                    ],
                    limits: { tags: 5, related: 6 },
                    degraded: false,
                    warnings: []
                };
            }
        };
    };

    const controller = api.mountContentSuggestions({
        window: mockWin,
        document: doc,
        fetch: options.fetch || defaultFetch,
        AbortController: options.AbortController || AbortController,
        sessionNonce: options.sessionNonce || "nonce-fixed-01"
    });

    return {
        doc,
        win: mockWin,
        form,
        titleInput,
        summaryInput,
        tagsInput,
        b0Val,
        fetchCalls,
        controller,
        isStorageTouched: () => storageTouched
    };
}

// 1. parseEditorContext
test("parseEditorContext parses edit URL, create URL, and skips non-page URLs", () => {
    assert.deepEqual(api.parseEditorContext("/admin/pages/123/edit/"), {
        mode: "edit",
        pageId: 123,
        parentId: null,
        appLabel: null,
        model: null
    });
    assert.deepEqual(api.parseEditorContext("/cms/pages/42/edit?next=/admin/"), {
        mode: "edit",
        pageId: 42,
        parentId: null,
        appLabel: null,
        model: null
    });
    assert.deepEqual(api.parseEditorContext("/admin/pages/add/blog/BlogPage/7/"), {
        mode: "create",
        pageId: null,
        parentId: 7,
        appLabel: "blog",
        model: "BlogPage"
    });
    assert.equal(api.parseEditorContext("/admin/"), null);
    assert.equal(api.parseEditorContext("/admin/pages/"), null);
    assert.equal(api.parseEditorContext("/admin/pages/123/"), null);
    assert.equal(api.parseEditorContext("/admin/pages/123/delete/"), null);
    assert.equal(api.parseEditorContext("/admin/snippets/blog/tag/"), null);
    assert.equal(api.parseEditorContext("/admin/pages/0/edit/"), null);
    assert.equal(api.parseEditorContext(""), null);
    assert.equal(api.parseEditorContext(null), null);
});

// 2. extractSnapshotFromDocument: allowlist, exclusions, >=6 tags, and strict bounds
test("extractSnapshotFromDocument extracts semantic text, excludes unsafe blocks/inputs, and keeps >=6 tags", () => {
    const doc = createMockDocument({ cookie: "sessionid=SUPER_SECRET_COOKIE; csrftoken=CSRF_VAL" });
    const form = doc.createElement("form");
    form.id = "page-edit-form";
    doc.body.appendChild(form);

    function addEl(tag, attrs, value) {
        const el = doc.createElement(tag);
        for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
        if (value !== undefined) el.value = value;
        form.appendChild(el);
        return el;
    }

    addEl("input", { id: "id_title", name: "title", type: "text" }, "标题：Django 搜索优化");
    addEl(
        "input",
        { id: "id_intro", name: "intro", type: "hidden", "data-draftail-input": "true" },
        JSON.stringify({ blocks: [{ text: "这是来自 Draftail intro 的摘要。" }] })
    );
    addEl(
        "input",
        { id: "id_tags", name: "tags", type: "text" },
        "Django, Wagtail, Python, PostgreSQL, Search, Backend, Indexing, Caching"
    );
    addEl("input", { type: "file", name: "attachment" }, "C:\\secret\\file.pem");
    addEl("input", { type: "password", name: "secret_pass" }, "MY_SECRET_PASS");
    addEl("input", { type: "hidden", name: "api_key" }, "sk-secret-key-999");
    addEl("input", { type: "hidden", name: "csrfmiddlewaretoken" }, "CSRF_TOKEN_SHOULD_NOT_LEAK");

    // StreamField blocks: mix allowed and excluded
    const blocks = [
        { type: "markdown", value: "第一段 Markdown 正文<!--cb-vditor-upload:abc123-->" },
        { type: "interactive_html", sub: { title: "3D demo", html_source: "<script>alert(9)</script>", raw_html: "<b>NO</b>", html_document: "<html>NO</html>" } },
        { type: "code", sub: { language: "python", code: "SECRET_CODE_LINE = 1" } },
        { type: "code_block", value: "print('EXCLUDED_CODE_BLOCK')" },
        { type: "table", value: "EXCLUDED_TABLE_DATA" },
        { type: "image", sub: { caption: "EXCLUDED_IMAGE_CAPTION" } },
        { type: "embed", value: "https://video.example/excluded" },
        { type: "answer", value: "EXCLUDED_ANSWER_TEXT" },
        { type: "raw_html", value: "<div>EXCLUDED_RAW_HTML</div>" },
        { type: "rich_text", hiddenDraftail: true, value: JSON.stringify({ blocks: [{ text: "富文本段落一" }, { text: "富文本段落二" }] }) },
        { type: "callout", sub: { title: "注意事项", text: "语义提示正文", raw_html: "<script>bad</script>", html_source: "bad2" } },
        { type: "heading", value: "章节标题" },
        { type: "paragraph", deleted: true, value: "已删除块不应出现" }
    ];

    addEl("input", { type: "hidden", name: "body-count" }, String(blocks.length));
    blocks.forEach((b, idx) => {
        addEl("input", { type: "hidden", name: `body-${idx}-type` }, b.type);
        addEl("input", { type: "hidden", name: `body-${idx}-deleted` }, b.deleted ? "1" : "");
        if (b.sub) {
            for (const [sk, sv] of Object.entries(b.sub)) {
                addEl("textarea", { name: `body-${idx}-value-${sk}` }, sv);
            }
        } else if (b.hiddenDraftail) {
            addEl("input", { type: "hidden", name: `body-${idx}-value`, "data-draftail-input": "true" }, b.value);
        } else {
            addEl("textarea", { name: `body-${idx}-value` }, b.value);
        }
    });

    const snap = api.extractSnapshotFromDocument(doc);
    assert.equal(snap.title, "标题：Django 搜索优化");
    assert.equal(snap.summary, "这是来自 Draftail intro 的摘要。");
    // All 8 tags preserved (never truncated at 5 or 6)
    assert.equal(snap.selected_tags.length, 8);
    assert.equal(snap.selected_tags[7].name, "Caching");

    // Only allowed non-deleted blocks kept
    assert.deepEqual(
        snap.text_segments.map((s) => s.block_type),
        ["markdown", "rich_text", "callout", "heading"]
    );
    const allText = JSON.stringify(snap);
    assert.equal(allText.includes("cb-vditor-upload"), false);
    assert.equal(allText.includes("alert(9)"), false);
    assert.equal(allText.includes("SECRET_CODE_LINE"), false);
    assert.equal(allText.includes("EXCLUDED_CODE_BLOCK"), false);
    assert.equal(allText.includes("EXCLUDED_TABLE_DATA"), false);
    assert.equal(allText.includes("EXCLUDED_IMAGE_CAPTION"), false);
    assert.equal(allText.includes("video.example/excluded"), false);
    assert.equal(allText.includes("EXCLUDED_ANSWER_TEXT"), false);
    assert.equal(allText.includes("EXCLUDED_RAW_HTML"), false);
    assert.equal(allText.includes("已删除块不应出现"), false);
    assert.equal(allText.includes("SUPER_SECRET_COOKIE"), false);
    assert.equal(allText.includes("MY_SECRET_PASS"), false);
    assert.equal(allText.includes("sk-secret-key-999"), false);
    assert.equal(allText.includes("CSRF_TOKEN_SHOULD_NOT_LEAK"), false);
    assert.equal(allText.includes("<script>bad</script>"), false);
    assert.equal(allText.includes("bad2"), false);
    assert.ok(snap.text_segments[2].text.includes("注意事项"));
    assert.ok(snap.text_segments[2].text.includes("语义提示正文"));
});

test("extractSnapshotFromDocument enforces 64 segments, 4000 chars/segment, and 32000 total chars limits", () => {
    const doc = createMockDocument();
    const rootEl = doc.createElement("div");
    rootEl.id = "body-root";
    const manyBlocks = [];
    for (let i = 0; i < 80; i += 1) {
        manyBlocks.push({ type: "paragraph", value: "a".repeat(100) });
    }
    rootEl.rootBlock = { getValue: () => manyBlocks };
    doc.body.appendChild(rootEl);

    const snapCountLimited = api.extractSnapshotFromDocument(doc);
    assert.equal(snapCountLimited.text_segments.length, 64);
    assert.equal(snapCountLimited.text_segments[0].char_offset, 0);
    assert.equal(snapCountLimited.text_segments[1].char_offset, 100);
    assert.equal(snapCountLimited.text_segments[63].char_offset, 6300);

    // Oversized segments: each > 4000, total > 32000
    const hugeBlocks = [];
    for (let i = 0; i < 12; i += 1) {
        hugeBlocks.push({ type: "markdown", value: "x".repeat(5500) });
    }
    rootEl.rootBlock = { getValue: () => hugeBlocks };
    const snapCharLimited = api.extractSnapshotFromDocument(doc);
    let totalLen = 0;
    for (const seg of snapCharLimited.text_segments) {
        assert.ok(seg.text.length <= 4000, "each segment must be <= 4000 chars");
        assert.equal(seg.char_offset, totalLen);
        totalLen += seg.text.length;
    }
    assert.equal(totalLen, 32000);
    assert.equal(snapCharLimited.text_segments.length, 8);
});

// 3. isSafeRelativeUrl
test("isSafeRelativeUrl allows site-relative paths and rejects dangerous/external URLs", () => {
    assert.equal(api.isSafeRelativeUrl("/blog/a/"), true);
    assert.equal(api.isSafeRelativeUrl("/guides/setup/?ref=1#part-2"), true);
    assert.equal(api.isSafeRelativeUrl("/"), true);

    assert.equal(api.isSafeRelativeUrl("javascript:alert(1)"), false);
    assert.equal(api.isSafeRelativeUrl("JAVASCRIPT:alert(1)"), false);
    assert.equal(api.isSafeRelativeUrl("//evil.com/path"), false);
    assert.equal(api.isSafeRelativeUrl("/\\evil.com/path"), false);
    assert.equal(api.isSafeRelativeUrl("https://evil.com/a"), false);
    assert.equal(api.isSafeRelativeUrl("http://evil.com/a"), false);
    assert.equal(api.isSafeRelativeUrl("blog/a/"), false);
    assert.equal(api.isSafeRelativeUrl("/blog/../secret/"), false);
    assert.equal(api.isSafeRelativeUrl("/blog/%2e%2e/secret/"), false);
    assert.equal(api.isSafeRelativeUrl("/blog/%2E%2E/secret/"), false);
    assert.equal(api.isSafeRelativeUrl("/blog/a\nb"), false);
    assert.equal(api.isSafeRelativeUrl("/blog/a\u0000b"), false);
    assert.equal(api.isSafeRelativeUrl(" /blog/a/"), false);
    assert.equal(api.isSafeRelativeUrl(""), false);
    assert.equal(api.isSafeRelativeUrl(null), false);
});

// 4. mergeTagValue & applyTagsToInput
test("mergeTagValue appends without overwriting, deduplicates case-insensitively, and preserves >=6 tags", () => {
    const existing = ["Django", "Wagtail", "Python", "PostgreSQL", "Redis", "Nginx", "Linux"];
    const res = api.mergeTagValue(existing, ["django", "DOCKER", "Wagtail", "Search"]);
    assert.deepEqual(res.tags, [
        "Django", "Wagtail", "Python", "PostgreSQL", "Redis", "Nginx", "Linux", "DOCKER", "Search"
    ]);
    assert.deepEqual(res.added, ["DOCKER", "Search"]);
    assert.equal(res.tags.length, 9);

    // Plain input dispatch + jQuery tagit createTag compatibility (no removeAll)
    const events = [];
    const plainInput = {
        value: "Django, Python",
        dispatchEvent(evt) {
            events.push(evt.type);
        }
    };
    api.applyTagsToInput(plainInput, ["Wagtail", "django"], {});
    assert.equal(plainInput.value, "Django, Python, Wagtail");
    assert.deepEqual(events, ["input", "change"]);

    const createdByTagit = [];
    let removeAllCalled = false;
    const tagitInput = {
        value: "Django, Python",
        dispatchEvent() {}
    };
    const fakeJQuery = () => ({
        data(k) {
            return k === "ui-tagit" ? {} : null;
        },
        tagit(cmd, arg) {
            if (cmd === "assignedTags") return ["Django", "Python"];
            if (cmd === "createTag") createdByTagit.push(arg);
            if (cmd === "removeAll") removeAllCalled = true;
        }
    });
    fakeJQuery.fn = { tagit() {} };
    api.applyTagsToInput(tagitInput, ["Wagtail", "PYTHON", "Search"], { jQuery: fakeJQuery });
    assert.equal(removeAllCalled, false);
    assert.deepEqual(createdByTagit, ["Wagtail", "Search"]);
});

// 5. createSuggestionStore: in-memory ignore/undo, adoptable filtering, zero persistence
test("createSuggestionStore manages in-memory ignore/undo and filters adoptable tags without touching storage", () => {
    let storageAccessed = false;
    const guardedWin = {
        get localStorage() {
            storageAccessed = true;
            throw new Error("forbidden");
        },
        get sessionStorage() {
            storageAccessed = true;
            throw new Error("forbidden");
        }
    };
    const store = api.createSuggestionStore({ window: guardedWin, sessionNonce: "n-1" });
    const req = store.beginRequest("sig-1");
    store.commitResponse(
        req.requestSeq,
        {
            ok: true,
            session_nonce: "n-1",
            snapshot_fingerprint: "sha256:1",
            capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true },
            tags: [
                { id: 1, name: "Django" },
                { id: 2, name: "Wagtail" },
                { id: 3, name: "PostgreSQL" }
            ],
            related: [{ page_id: 99, title: "Demo", url: "/demo/" }]
        },
        "sig-1"
    );

    // Django is already selected; ignore Wagtail -> only PostgreSQL is adoptable
    store.ignoreTag("wagtail");
    assert.equal(store.isTagIgnored("Wagtail"), true);
    assert.deepEqual(
        store.getAdoptableTags(["django"]).map((t) => t.name),
        ["PostgreSQL"]
    );

    // Undo ignore restores Wagtail
    store.undoIgnoreTag("WAGTAIL");
    assert.equal(store.isTagIgnored("Wagtail"), false);
    assert.deepEqual(
        store.getAdoptableTags(["django"]).map((t) => t.name),
        ["Wagtail", "PostgreSQL"]
    );

    // Related ignore & undo
    store.ignoreRelated({ page_id: 99 });
    assert.equal(store.isRelatedIgnored({ page_id: 99 }), true);
    store.undoAllIgnored();
    assert.equal(store.isRelatedIgnored({ page_id: 99 }), false);
    assert.equal(storageAccessed, false);
});

// 6. XSS-safe rendering + link safety + panel adopt-all flow
test("panel renders untrusted payloads strictly as textContent without HTML injection and guards links", async () => {
    const xssPayload = "<img src=x onerror=alert(1)>";
    const xssScript = "<script>alert('xss')</script>";
    const h = createEditorHarness({
        fetch: async (_url, init) => {
            const req = JSON.parse(init.body);
            return {
                ok: true,
                status: 200,
                async json() {
                    return {
                        ok: true,
                        snapshot_fingerprint: "sha256:xss",
                        session_nonce: req.session_nonce,
                        type_key: "blog_page",
                        capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true, manual_related_supported: false },
                        tags: [
                            { id: 10, name: xssPayload, slug: "xss", score: 7.5, evidence: xssScript, exact_count: 1, source: "vocabulary" }
                        ],
                        related: [
                            { page_id: 1, title: xssPayload, url: "/blog/safe-post/", type_key: "blog", source: "tag", reason_label: xssScript, authored_on: "2026-12-01" },
                            { page_id: 2, title: "危险外部链接", url: "javascript:alert(1)", type_key: "blog", source: "tag", reason_label: "恶意", authored_on: "2026-12-02" }
                        ],
                        degraded: true,
                        warnings: [xssPayload]
                    };
                }
            };
        }
    });

    // Panel starts collapsed with zero auto-fetch
    assert.equal(h.fetchCalls.length, 0);
    assert.equal(h.controller.bodyEl.hidden, true);
    assert.equal(h.controller.toggleBtn.getAttribute("aria-expanded"), "false");

    h.controller.expand();
    await h.controller.fetchSuggestions();

    // No injected <img> or <script> tags exist anywhere inside panel
    assert.equal(h.controller.panel.querySelectorAll("img").length, 0);
    assert.equal(h.controller.panel.querySelectorAll("script").length, 0);

    // Payload appears verbatim as safe textContent
    assert.ok(h.controller.tagsList.textContent.includes(xssPayload));
    assert.ok(h.controller.tagsList.textContent.includes(xssScript));
    assert.ok(h.controller.noticesBox.textContent.includes(xssPayload));
    assert.ok(h.controller.noticesBox.textContent.includes("降级模式"));

    // Safe link renders <a href="/blog/safe-post/" target="_blank" rel="noopener noreferrer">, unsafe URL has NO <a>
    const links = h.controller.relatedList.querySelectorAll("a");
    assert.equal(links.length, 1);
    assert.equal(links[0].getAttribute("href"), "/blog/safe-post/");
    assert.equal(links[0].getAttribute("target"), "_blank");
    assert.equal(links[0].getAttribute("rel"), "noopener noreferrer");
    assert.ok(h.controller.relatedList.textContent.includes("危险外部链接"));
    assert.equal(h.isStorageTouched(), false);
    h.controller.destroy();
});

// 7. Stale response interception (concurrent race + mid-flight edit + post-load edit)
test("concurrent stale requestSeq is discarded and form edits mark results stale and disable adopt-all", async () => {
    const resolvers = [];
    const signals = [];
    const h = createEditorHarness({
        fetch: (_url, init) => {
            signals.push(init.signal);
            return new Promise((resolve) => {
                resolvers.push({ resolve, req: JSON.parse(init.body) });
            });
        }
    });

    h.controller.expand();
    const p1 = h.controller.fetchSuggestions();
    h.titleInput.value = "更新后的标题 V2";
    const p2 = h.controller.fetchSuggestions();

    assert.equal(signals[0].aborted, true);
    assert.equal(signals[1].aborted, false);

    // Resolve request 2 first
    resolvers[1].resolve({
        ok: true,
        status: 200,
        async json() {
            return {
                ok: true,
                snapshot_fingerprint: "sha256:v2",
                session_nonce: resolvers[1].req.session_nonce,
                capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true },
                tags: [{ id: 2, name: "Wagtail", score: 9.0, evidence: "V2" }],
                related: []
            };
        }
    });
    const r2 = await p2;
    assert.equal(r2.ok, true);
    assert.equal(r2.stale, false);
    assert.equal(h.controller.adoptAllBtn.disabled, false);

    // Late response from request 1 MUST be discarded
    resolvers[0].resolve({
        ok: true,
        status: 200,
        async json() {
            return {
                ok: true,
                snapshot_fingerprint: "sha256:v1-stale",
                session_nonce: resolvers[0].req.session_nonce,
                capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true },
                tags: [{ id: 99, name: "OldTag", score: 5.0, evidence: "V1" }],
                related: []
            };
        }
    });
    const r1 = await p1;
    assert.equal(r1.discarded, true);
    assert.equal(h.controller.tagsList.textContent.includes("OldTag"), false);
    assert.ok(h.controller.tagsList.textContent.includes("Wagtail"));

    // Post-load form mutation triggers stale banner and disables adoptAllBtn
    h.titleInput.value = "继续修改后的标题 V3";
    h.form.dispatchEvent({ type: "input", bubbles: true });
    assert.equal(h.controller.staleBanner.hidden, false);
    assert.equal(h.controller.adoptAllBtn.disabled, true);
    // Attempting adoptAll while stale must do nothing
    const blockedAdopt = h.controller.adoptAllTags();
    assert.equal(blockedAdopt.added.length, 0);
    assert.equal(h.tagsInput.value, "Django, Python");

    // Mid-flight form edit: response returns after form already changed -> marked stale & adopt-all disabled
    const p3 = h.controller.fetchSuggestions();
    h.summaryInput.value = "请求期间修改了摘要";
    resolvers[2].resolve({
        ok: true,
        status: 200,
        async json() {
            return {
                ok: true,
                snapshot_fingerprint: "sha256:v3-midflight",
                session_nonce: resolvers[2].req.session_nonce,
                capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true },
                tags: [{ id: 3, name: "Redis", score: 8.1, evidence: "V3" }],
                related: []
            };
        }
    });
    const r3 = await p3;
    assert.equal(r3.ok, true);
    assert.equal(r3.stale, true);
    assert.equal(h.controller.staleBanner.hidden, false);
    assert.equal(h.controller.adoptAllBtn.disabled, true);
    assert.equal(h.tagsInput.value, "Django, Python");

    h.controller.destroy();
});

// 8. Guide capability notice + Escape focus restoration + adopting tags does not trip false stale + silent skip
test("Guide manual_related notice, Escape keyboard collapse, tag adoption flow, and silent skip", async () => {
    const h = createEditorHarness({
        pathname: "/admin/pages/add/guides/GuidePage/15/",
        fetch: async (_url, init) => {
            const req = JSON.parse(init.body);
            assert.equal(req.page_id, null);
            assert.equal(req.parent_id, 15);
            assert.equal(req.app_label, "guides");
            assert.equal(req.model, "GuidePage");
            assert.equal(init.headers["X-CSRFToken"], "csrf-form-token");
            return {
                ok: true,
                status: 200,
                async json() {
                    return {
                        ok: true,
                        snapshot_fingerprint: "sha256:guide-1",
                        session_nonce: req.session_nonce,
                        type_key: "guide_page",
                        capabilities: {
                            tag_suggestions_enabled: true,
                            auto_related_enabled: false,
                            manual_related_supported: true
                        },
                        tags: [
                            { id: 2, name: "Wagtail", score: 8.8, evidence: "正文提及", exact_count: 2 },
                            { id: 3, name: "PostgreSQL", score: 7.2, evidence: "正文提及", exact_count: 1 }
                        ],
                        related: [
                            { page_id: 999, title: "不应展示的自动候选", url: "/blog/should-hide/" }
                        ],
                        degraded: false,
                        warnings: []
                    };
                }
            };
        }
    });

    h.controller.expand();
    await h.controller.fetchSuggestions();

    // Guide notice rendered and automatic related candidate suppressed
    const noteEl = h.controller.relatedList.querySelector("[data-cs-manual-related-note]");
    assert.ok(noteEl, "expected Guide manual related notice");
    assert.ok(noteEl.textContent.includes("GuideRelatedPage"));
    assert.equal(h.controller.relatedList.querySelectorAll("[data-cs-related-item]").length, 0);
    assert.equal(h.controller.relatedList.textContent.includes("不应展示的自动候选"), false);

    // Adopting a single tag appends cleanly without marking panel stale
    const wagtailAdoptBtn = h.controller.tagsList.querySelector('[data-cs-tag-adopt="wagtail"]');
    assert.ok(wagtailAdoptBtn, "expected single tag adopt button");
    wagtailAdoptBtn.click();
    assert.equal(h.tagsInput.value, "Django, Python, Wagtail");
    assert.equal(h.controller.staleBanner.hidden, true);

    // Click ignore on PostgreSQL -> adoptAll becomes disabled; click undo -> re-enabled; click adoptAll
    const pgIgnoreBtn = h.controller.tagsList.querySelector('[data-cs-tag-ignore="postgresql"]');
    assert.ok(pgIgnoreBtn, "expected single tag ignore button");
    pgIgnoreBtn.click();
    assert.equal(h.controller.adoptAllBtn.disabled, true);
    const pgUndoBtn = h.controller.tagsList.querySelector('[data-cs-tag-undo="postgresql"]');
    assert.ok(pgUndoBtn, "expected single tag undo button");
    pgUndoBtn.click();
    assert.equal(h.controller.adoptAllBtn.disabled, false);
    h.controller.adoptAllBtn.click();
    assert.equal(h.tagsInput.value, "Django, Python, Wagtail, PostgreSQL");

    // Escape collapses expanded panel and restores focus to toggleBtn
    let prevented = false;
    h.doc.dispatchEvent({
        type: "keydown",
        key: "Escape",
        preventDefault() {
            prevented = true;
        }
    });
    assert.equal(prevented, true);
    assert.equal(h.controller.bodyEl.hidden, true);
    assert.equal(h.controller.toggleBtn.getAttribute("aria-expanded"), "false");
    assert.equal(h.controller.toggleBtn.focused, true);
    h.controller.destroy();

    // Silent skip when config missing or URL is not an edit/create page
    const skippedNoCfg = api.mountContentSuggestions({
        window: { location: { pathname: "/admin/pages/123/edit/" } },
        document: createMockDocument(),
        fetch: async () => ({ ok: true, status: 200, async json() { return {}; } })
    });
    assert.equal(skippedNoCfg, null);

    const skippedNonEdit = api.mountContentSuggestions({
        window: {
            location: { pathname: "/admin/pages/" },
            CONTENT_SUGGESTIONS_CONFIG: { previewUrl: "/admin/content-suggestions/editor/preview/" }
        },
        document: createMockDocument(),
        fetch: async () => ({ ok: true, status: 200, async json() { return {}; } })
    });
    assert.equal(skippedNonEdit, null);
});

test("nonce mismatch response is discarded and restores non-loading state", async () => {
    const h = createEditorHarness({
        sessionNonce: "expected-nonce-abc",
        fetch: async () => ({
            ok: true,
            status: 200,
            async json() {
                return {
                    ok: true,
                    snapshot_fingerprint: "sha256:bad-nonce",
                    session_nonce: "different-nonce-xyz",
                    capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true },
                    tags: [{ id: 1, name: "ShouldDiscard" }],
                    related: []
                };
            }
        })
    });

    h.controller.expand();
    const res = await h.controller.fetchSuggestions();
    assert.equal(res.discarded, true);
    assert.equal(res.reason, "nonce_mismatch");
    assert.equal(h.controller.store.getState().loading, false);
    assert.equal(h.controller.tagsList.textContent.includes("ShouldDiscard"), false);
    h.controller.destroy();
});

test("missing or empty session_nonce in response is rejected as nonce_mismatch", async () => {
    // 1) Store-level direct verification for both omitted field and empty string
    const store = api.createSuggestionStore({ sessionNonce: "expected-nonce-strict" });
    const reqMissing = store.beginRequest("sig-missing");
    const resMissing = store.commitResponse(
        reqMissing.requestSeq,
        {
            ok: true,
            snapshot_fingerprint: "sha256:no-nonce",
            tags: [{ id: 1, name: "ShouldRejectMissing" }],
            related: []
        },
        "sig-missing"
    );
    assert.deepEqual(resMissing, { accepted: false, reason: "nonce_mismatch" });
    assert.equal(store.getState().loading, false);
    assert.equal(store.getState().lastResponse, null);

    const reqEmpty = store.beginRequest("sig-empty");
    const resEmpty = store.commitResponse(
        reqEmpty.requestSeq,
        {
            ok: true,
            session_nonce: "",
            snapshot_fingerprint: "sha256:empty-nonce",
            tags: [{ id: 2, name: "ShouldRejectEmpty" }],
            related: []
        },
        "sig-empty"
    );
    assert.deepEqual(resEmpty, { accepted: false, reason: "nonce_mismatch" });
    assert.equal(store.getState().loading, false);
    assert.equal(store.getState().lastResponse, null);

    // 2) Panel-level fetch verification for missing and empty session_nonce
    for (const badPayload of [
        {
            ok: true,
            snapshot_fingerprint: "sha256:panel-no-nonce",
            capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true },
            tags: [{ id: 3, name: "HiddenMissingNonce" }],
            related: []
        },
        {
            ok: true,
            session_nonce: "",
            snapshot_fingerprint: "sha256:panel-empty-nonce",
            capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true },
            tags: [{ id: 4, name: "HiddenEmptyNonce" }],
            related: []
        }
    ]) {
        const h = createEditorHarness({
            sessionNonce: "expected-panel-nonce",
            fetch: async () => ({
                ok: true,
                status: 200,
                async json() {
                    return badPayload;
                }
            })
        });
        h.controller.expand();
        const res = await h.controller.fetchSuggestions();
        assert.equal(res.discarded, true);
        assert.equal(res.reason, "nonce_mismatch");
        assert.equal(h.controller.store.getState().loading, false);
        assert.equal(h.controller.store.getState().lastResponse, null);
        assert.equal(h.controller.tagsList.textContent.includes("Hidden"), false);
        h.controller.destroy();
    }
});

test("malformed percent-encoded csrftoken cookie safely returns empty token without URIError", async () => {
    const seenHeaders = [];
    const h = createEditorHarness({
        csrfToken: "",
        cookie: "sessionid=abc; csrftoken=%E0%A4%A; other=1",
        fetch: async (_url, init) => {
            seenHeaders.push(init.headers);
            const req = JSON.parse(init.body);
            return {
                ok: true,
                status: 200,
                async json() {
                    return {
                        ok: true,
                        snapshot_fingerprint: "sha256:csrf-safe",
                        session_nonce: req.session_nonce,
                        capabilities: { tag_suggestions_enabled: true, auto_related_enabled: true },
                        tags: [{ id: 1, name: "Wagtail", score: 8.5, evidence: "命中" }],
                        related: []
                    };
                }
            };
        }
    });

    h.controller.expand();
    const res = await h.controller.fetchSuggestions();
    assert.equal(res.ok, true);
    assert.equal(seenHeaders.length, 1);
    assert.equal("X-CSRFToken" in seenHeaders[0], false);
    h.controller.destroy();
});

test("adoptTag and adoptAllTags recheck live signature, mark stale, and abort on silent form mutation", async () => {
    // 1) Silent mutation before adoptTag (no input/change event dispatched)
    const hSingle = createEditorHarness();
    hSingle.controller.expand();
    const rSingle = await hSingle.controller.fetchSuggestions();
    assert.equal(rSingle.ok, true);
    assert.equal(hSingle.controller.staleBanner.hidden, true);
    assert.equal(hSingle.controller.adoptAllBtn.disabled, false);

    hSingle.titleInput.value = "静默修改后的标题（未派发事件）";
    const blockedSingle = hSingle.controller.adoptTag("Wagtail");
    assert.deepEqual(blockedSingle, { added: [] });
    assert.equal(hSingle.tagsInput.value, "Django, Python");
    assert.equal(hSingle.controller.store.getState().stale, true);
    assert.equal(hSingle.controller.staleBanner.hidden, false);
    assert.equal(hSingle.controller.adoptAllBtn.disabled, true);
    const singleAdoptBtn = hSingle.controller.tagsList.querySelector('[data-cs-tag-adopt="wagtail"]');
    assert.ok(singleAdoptBtn);
    assert.equal(singleAdoptBtn.disabled, true);
    hSingle.controller.destroy();

    // 2) Silent mutation before adoptAllTags (no input/change event dispatched)
    const hAll = createEditorHarness();
    hAll.controller.expand();
    const rAll = await hAll.controller.fetchSuggestions();
    assert.equal(rAll.ok, true);
    assert.equal(hAll.controller.staleBanner.hidden, true);
    assert.equal(hAll.controller.adoptAllBtn.disabled, false);

    hAll.b0Val.value = "静默修改后的正文内容（未派发事件）";
    const blockedAll = hAll.controller.adoptAllTags();
    assert.deepEqual(blockedAll, { added: [] });
    assert.equal(hAll.tagsInput.value, "Django, Python");
    assert.equal(hAll.controller.store.getState().stale, true);
    assert.equal(hAll.controller.staleBanner.hidden, false);
    assert.equal(hAll.controller.adoptAllBtn.disabled, true);
    hAll.controller.destroy();
});

// 8b. jQuery change.contentSuggestions for Wagtail tag-it.js chip deletion & lifecycle
test("jQuery change.contentSuggestions marks panel stale on tagit removal, ignores adopt-time triggers, and cleans up on destroy", async () => {
    const onCalls = [];
    const offCalls = [];
    const bindings = new Map();
    let watchedNode = null;
    let tagitList = ["Django", "Python"];

    function triggerJQueryEvent(eventName) {
        const list = bindings.get(eventName) || [];
        for (const fn of list.slice()) {
            fn({ type: eventName });
        }
    }

    function mockJQuery(node) {
        if (node && node.id === "id_tags") {
            watchedNode = node;
        }
        return {
            on(eventName, handler) {
                onCalls.push({ node, eventName, handler });
                if (!bindings.has(eventName)) bindings.set(eventName, []);
                bindings.get(eventName).push(handler);
                return this;
            },
            off(eventName, handler) {
                offCalls.push({ node, eventName, handler });
                const list = bindings.get(eventName);
                if (list) {
                    const idx = list.indexOf(handler);
                    if (idx >= 0) list.splice(idx, 1);
                }
                return this;
            },
            data(key) {
                return key === "ui-tagit" || key === "uiTagit" ? { mock: true } : null;
            },
            tagit(cmd, value) {
                if (cmd === "assignedTags") {
                    return tagitList.slice();
                }
                if (cmd === "createTag") {
                    tagitList.push(value);
                    if (node) node.value = tagitList.join(", ");
                    // Simulate Wagtail tag-it.js _updateSingleTagsField triggering jQuery change during adoption
                    triggerJQueryEvent("change.contentSuggestions");
                }
            }
        };
    }
    mockJQuery.fn = { tagit() {} };

    const h = createEditorHarness({ jQuery: mockJQuery });
    assert.equal(watchedNode, h.tagsInput);
    assert.equal(onCalls.length, 1);
    assert.equal(onCalls[0].node, h.tagsInput);
    assert.equal(onCalls[0].eventName, "change.contentSuggestions");
    assert.equal(onCalls[0].handler, h.controller.handleFormMutation);

    h.controller.expand();
    const initialRes = await h.controller.fetchSuggestions();
    assert.equal(initialRes.ok, true);
    assert.equal(h.controller.staleBanner.hidden, true);
    assert.equal(h.controller.adoptAllBtn.disabled, false);

    // 1) Adopting a single tag triggers jQuery change while isApplyingTag=true -> must NOT mark stale
    const singleRes = h.controller.adoptTag("Wagtail");
    assert.deepEqual(singleRes.added, ["Wagtail"]);
    assert.equal(h.tagsInput.value, "Django, Python, Wagtail");
    assert.equal(h.controller.store.getState().stale, false);
    assert.equal(h.controller.staleBanner.hidden, true);

    // Trailing jQuery change with matching signature -> still must NOT mark stale
    triggerJQueryEvent("change.contentSuggestions");
    assert.equal(h.controller.store.getState().stale, false);
    assert.equal(h.controller.staleBanner.hidden, true);

    // 2) Adopting all remaining tags triggers jQuery change during adoptAllTags -> must NOT mark stale
    const allRes = h.controller.adoptAllTags();
    assert.deepEqual(allRes.added, ["PostgreSQL"]);
    assert.equal(h.tagsInput.value, "Django, Python, Wagtail, PostgreSQL");
    assert.equal(h.controller.store.getState().stale, false);
    assert.equal(h.controller.staleBanner.hidden, true);

    // Re-fetch so we have fresh adoptable candidates again before simulating tagit chip deletion
    tagitList = ["Django", "Python"];
    h.tagsInput.value = "Django, Python";
    const refreshed = await h.controller.fetchSuggestions();
    assert.equal(refreshed.ok, true);
    assert.equal(h.controller.staleBanner.hidden, true);
    assert.equal(h.controller.adoptAllBtn.disabled, false);

    // 3) Simulate tag-it × chip deletion: updates #id_tags value and fires jQuery change ONLY (no native DOM change)
    tagitList = ["Django"];
    h.tagsInput.value = "Django";
    triggerJQueryEvent("change.contentSuggestions");

    assert.equal(h.controller.store.getState().stale, true);
    assert.equal(h.controller.staleBanner.hidden, false);
    assert.equal(h.controller.adoptAllBtn.disabled, true);
    const wagtailAdoptBtn = h.controller.tagsList.querySelector('[data-cs-tag-adopt="wagtail"]');
    assert.ok(wagtailAdoptBtn);
    assert.equal(wagtailAdoptBtn.disabled, true);

    // 4) destroy() symmetrically unbinds change.contentSuggestions with the exact handler
    h.controller.destroy();
    assert.equal(offCalls.length, 1);
    assert.equal(offCalls[0].node, h.tagsInput);
    assert.equal(offCalls[0].eventName, "change.contentSuggestions");
    assert.equal(offCalls[0].handler, h.controller.handleFormMutation);
    assert.equal((bindings.get("change.contentSuggestions") || []).length, 0);
});

test("panel works identically without window.jQuery (native change listener fallback)", async () => {
    const h = createEditorHarness();
    assert.equal(h.win.jQuery, undefined);

    h.controller.expand();
    const res = await h.controller.fetchSuggestions();
    assert.equal(res.ok, true);
    assert.equal(h.controller.staleBanner.hidden, true);
    assert.equal(h.controller.adoptAllBtn.disabled, false);

    // Native change event on #id_tags still marks panel stale and disables adopt buttons
    h.tagsInput.value = "Django";
    h.tagsInput.dispatchEvent({ type: "change", bubbles: true });
    assert.equal(h.controller.store.getState().stale, true);
    assert.equal(h.controller.staleBanner.hidden, false);
    assert.equal(h.controller.adoptAllBtn.disabled, true);

    // destroy() cleanly tears down without jQuery
    assert.doesNotThrow(() => h.controller.destroy());
});

// 9. Static JS & CSS hygiene gate
test("static JS and CSS hygiene: no innerHTML, no storage APIs, no inline style, no bare hex, no transition:all", () => {
    const js = fs.readFileSync(JS_PATH, "utf8");
    const css = fs.readFileSync(CSS_PATH, "utf8");

    assert.equal(/\.innerHTML\b|\.outerHTML\b|insertAdjacentHTML\b|document\.write\b/.test(js), false, "JS must not use HTML injection sinks");
    assert.equal(/\blocalStorage\b|\bsessionStorage\b|\bindexedDB\b/.test(js), false, "JS must not persist state to browser storage");
    assert.equal(/\.style\b|setAttribute\(\s*["']style["']/.test(js), false, "JS must not set inline styles");
    assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(css), false, "CSS must not hardcode bare hex colors");
    assert.equal(/transition\s*:\s*all\b/i.test(css), false, "CSS must not use transition: all");
    assert.ok(css.includes("font-variant-numeric: tabular-nums"), "CSS must enable tabular-nums");
    assert.ok(css.includes("prefers-reduced-motion: reduce"), "CSS must honor prefers-reduced-motion");
    assert.ok(css.includes("--w-color-"), "CSS must reuse Wagtail admin CSS variables");
});
