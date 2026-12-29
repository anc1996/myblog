"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const API_JS_PATH = path.resolve(__dirname, "../../tools/userscript/src/core/api.js");
const EXTRACT_JS_PATH = path.resolve(__dirname, "../../tools/userscript/src/core/extract.js");
const TURNDOWN_JS_PATH = path.resolve(__dirname, "../../tools/userscript/src/vendor/turndown_gfm.js");
const UI_JS_PATH = path.resolve(__dirname, "../../tools/userscript/src/core/ui_shadow.js");
const BUILT_JS_PATH = path.resolve(__dirname, "../../tools/userscript/myblog_markdown_importer.user.js");
const WECHAT_FOOTER_PATTERN = "本微信平台部分图片与视频可能源于网络[，,、\\s]*如涉(?:权属争议|侵权)[，,、\\s]*联系即删";

function createMiniDom() {
    const matchSimpleSelector = (el, part) => {
        if (!el || el.nodeType !== 1) return false;
        const token = part.trim();
        if (!token || token === "*") return true;
        let rest = token;
        const tagMatch = rest.match(/^[a-zA-Z][a-zA-Z0-9_-]*/);
        if (tagMatch) {
            if (el.nodeName !== tagMatch[0].toUpperCase()) return false;
            rest = rest.slice(tagMatch[0].length);
        }
        while (rest.length > 0) {
            if (rest.startsWith("#")) {
                const m = rest.match(/^#([a-zA-Z0-9_-]+)/);
                if (!m || el.id !== m[1]) return false;
                rest = rest.slice(m[0].length);
            } else if (rest.startsWith(".")) {
                const m = rest.match(/^\.([a-zA-Z0-9_-]+)/);
                if (!m || !el.classList.contains(m[1])) return false;
                rest = rest.slice(m[0].length);
            } else if (rest.startsWith("[")) {
                const m = rest.match(/^\[([a-zA-Z0-9_:-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/);
                if (!m) return false;
                const attrName = m[1];
                if (!el.hasAttribute(attrName)) return false;
                const expected = m[2] !== undefined ? m[2] : (m[3] !== undefined ? m[3] : m[4]);
                if (expected !== undefined && el.getAttribute(attrName) !== expected) return false;
                rest = rest.slice(m[0].length);
            } else {
                return false;
            }
        }
        return true;
    };

    const matchesSelector = (el, selector) => {
        return selector.split(",").some((raw) => {
            const parts = raw.trim().split(/\s+/).filter(Boolean);
            if (!parts.length) return false;
            if (!matchSimpleSelector(el, parts[parts.length - 1])) return false;
            let cur = el.parentNode;
            for (let i = parts.length - 2; i >= 0; i -= 1) {
                while (cur && cur.nodeType === 1 && !matchSimpleSelector(cur, parts[i])) {
                    cur = cur.parentNode;
                }
                if (!cur || cur.nodeType !== 1) return false;
                cur = cur.parentNode;
            }
            return true;
        });
    };

    class MiniNode {
        constructor(nodeType, ownerDocument) {
            this.nodeType = nodeType;
            this.ownerDocument = ownerDocument;
            this.parentNode = null;
            this.childNodes = [];
        }
        get parentElement() {
            return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null;
        }
        get firstChild() {
            return this.childNodes[0] || null;
        }
        get lastChild() {
            return this.childNodes[this.childNodes.length - 1] || null;
        }
        get previousSibling() {
            if (!this.parentNode) return null;
            const idx = this.parentNode.childNodes.indexOf(this);
            return idx > 0 ? this.parentNode.childNodes[idx - 1] : null;
        }
        get nextSibling() {
            if (!this.parentNode) return null;
            const idx = this.parentNode.childNodes.indexOf(this);
            return idx >= 0 && idx < this.parentNode.childNodes.length - 1
                ? this.parentNode.childNodes[idx + 1]
                : null;
        }
        appendChild(child) {
            if (child.nodeType === 11) {
                for (const c of [...child.childNodes]) this.appendChild(c);
                return child;
            }
            if (child.parentNode) child.parentNode.removeChild(child);
            child.parentNode = this;
            this.childNodes.push(child);
            return child;
        }
        insertBefore(child, refNode) {
            if (!refNode) return this.appendChild(child);
            if (child.nodeType === 11) {
                for (const c of [...child.childNodes]) this.insertBefore(c, refNode);
                return child;
            }
            if (child.parentNode) child.parentNode.removeChild(child);
            const idx = this.childNodes.indexOf(refNode);
            if (idx === -1) return this.appendChild(child);
            child.parentNode = this;
            this.childNodes.splice(idx, 0, child);
            return child;
        }
        removeChild(child) {
            const idx = this.childNodes.indexOf(child);
            if (idx !== -1) {
                this.childNodes.splice(idx, 1);
                child.parentNode = null;
            }
            return child;
        }
        replaceChild(newChild, oldChild) {
            this.insertBefore(newChild, oldChild);
            this.removeChild(oldChild);
            return oldChild;
        }
        replaceWith(newNode) {
            if (!this.parentNode) return;
            this.parentNode.insertBefore(newNode, this);
            this.parentNode.removeChild(this);
        }
        remove() {
            if (this.parentNode) this.parentNode.removeChild(this);
        }
    }

    class MiniText extends MiniNode {
        constructor(text, ownerDocument) {
            super(3, ownerDocument);
            this.nodeName = "#text";
            this._data = String(text);
        }
        get data() { return this._data; }
        set data(v) { this._data = String(v); }
        get nodeValue() { return this._data; }
        set nodeValue(v) { this._data = String(v); }
        get textContent() { return this._data; }
        set textContent(v) { this._data = String(v); }
        cloneNode() {
            return new MiniText(this._data, this.ownerDocument);
        }
    }

    class MiniFragment extends MiniNode {
        constructor(ownerDocument) {
            super(11, ownerDocument);
            this.nodeName = "#document-fragment";
        }
        cloneNode(deep) {
            const frag = new MiniFragment(this.ownerDocument);
            if (deep) {
                for (const c of this.childNodes) frag.appendChild(c.cloneNode(true));
            }
            return frag;
        }
    }

    class MiniElement extends MiniNode {
        constructor(tagName, ownerDocument) {
            super(1, ownerDocument);
            this.nodeName = String(tagName).toUpperCase();
            this.tagName = this.nodeName;
            this._attrs = new Map();
            this.classList = {
                contains: (cls) => this.className.split(/\s+/).filter(Boolean).includes(cls),
                add: (...cls) => {
                    const set = new Set(this.className.split(/\s+/).filter(Boolean));
                    cls.forEach((c) => set.add(c));
                    this.setAttribute("class", [...set].join(" "));
                },
                remove: (...cls) => {
                    const set = new Set(this.className.split(/\s+/).filter(Boolean));
                    cls.forEach((c) => set.delete(c));
                    this.setAttribute("class", [...set].join(" "));
                },
            };
        }
        get id() { return this.getAttribute("id") || ""; }
        set id(v) { this.setAttribute("id", String(v)); }
        get className() { return this.getAttribute("class") || ""; }
        set className(v) { this.setAttribute("class", String(v)); }
        get href() { return this.getAttribute("href") || ""; }
        get src() { return this.getAttribute("src") || ""; }
        get content() { return this.getAttribute("content") || ""; }
        get attributes() {
            return [...this._attrs.entries()].map(([name, value]) => ({ name, value }));
        }
        getAttribute(name) {
            const key = String(name).toLowerCase();
            return this._attrs.has(key) ? this._attrs.get(key) : null;
        }
        setAttribute(name, value) {
            this._attrs.set(String(name).toLowerCase(), String(value));
        }
        removeAttribute(name) {
            this._attrs.delete(String(name).toLowerCase());
        }
        hasAttribute(name) {
            return this._attrs.has(String(name).toLowerCase());
        }
        get textContent() {
            return this.childNodes.map((c) => c.textContent).join("");
        }
        set textContent(v) {
            for (const c of [...this.childNodes]) this.removeChild(c);
            if (v !== null && v !== undefined && String(v) !== "") {
                this.appendChild(new MiniText(String(v), this.ownerDocument));
            }
        }
        get rows() {
            return this.querySelectorAll("tr");
        }
        get cells() {
            return this.childNodes.filter((c) => c.nodeType === 1 && (c.nodeName === "TH" || c.nodeName === "TD"));
        }
        get outerHTML() {
            const tag = this.nodeName.toLowerCase();
            const attrs = [...this._attrs.entries()].map(([k, v]) => ` ${k}="${v}"`).join("");
            const inner = this.childNodes.map((c) => (c.nodeType === 3 ? c.data : c.outerHTML)).join("");
            return `<${tag}${attrs}>${inner}</${tag}>`;
        }
        querySelectorAll(selector) {
            const out = [];
            const walk = (node) => {
                for (const c of node.childNodes) {
                    if (c.nodeType === 1) {
                        if (matchesSelector(c, selector)) out.push(c);
                        walk(c);
                    }
                }
            };
            walk(this);
            return out;
        }
        querySelector(selector) {
            return this.querySelectorAll(selector)[0] || null;
        }
        getElementsByTagName(tagName) {
            const target = String(tagName || "").toUpperCase();
            const out = [];
            const walk = (node) => {
                for (const c of node.childNodes) {
                    if (c.nodeType === 1) {
                        if (target === "*" || c.nodeName === target) out.push(c);
                        walk(c);
                    }
                }
            };
            walk(this);
            return out;
        }
        cloneNode(deep) {
            const copy = new MiniElement(this.nodeName, this.ownerDocument);
            for (const [k, v] of this._attrs.entries()) copy._attrs.set(k, v);
            if (deep) {
                for (const c of this.childNodes) copy.appendChild(c.cloneNode(true));
            }
            return copy;
        }
    }

    const doc = {
        nodeType: 9,
        createElement(tag) { return new MiniElement(tag, doc); },
        createTextNode(text) { return new MiniText(text, doc); },
        createDocumentFragment() { return new MiniFragment(doc); },
        querySelector() { return null; },
        querySelectorAll() { return []; },
    };

    const h = (tag, attrs = {}, children = []) => {
        const el = doc.createElement(tag);
        for (const [k, v] of Object.entries(attrs || {})) {
            el.setAttribute(k, v);
        }
        const list = Array.isArray(children) ? children : [children];
        for (const child of list) {
            if (child === null || child === undefined) continue;
            if (typeof child === "string") el.appendChild(doc.createTextNode(child));
            else el.appendChild(child);
        }
        return el;
    };

    return { doc, h };
}

function loadExtractEngine() {
    const context = {
        URL,
        URLSearchParams,
        console,
        SITE_RULES_CONFIG: {
            version: "1.0.8",
            default_image_attrs: ["data-original", "data-actualsrc", "data-src", "data-lazy-src", "src"],
            default_remove_selectors: ["script", "style", "noscript", "iframe", "nav", "footer", "aside"],
            sites: [],
        },
    };
    context.window = context;
    context.globalThis = context;
    vm.createContext(context);
    const turndownCode = fs.readFileSync(TURNDOWN_JS_PATH, "utf8");
    const extractCode = fs.readFileSync(EXTRACT_JS_PATH, "utf8");
    vm.runInContext(
        `${turndownCode}\n${extractCode}\nglobalThis.__exports = { _trimFooterByPatterns, _removeImageAndCleanAncestors, convertTargetToMarkdown };`,
        context,
        { filename: "userscript_extract_sandbox.js" }
    );
    return context.__exports;
}

function loadUserscriptCore(gmRequestImpl) {
    const context = {
        URL,
        URLSearchParams,
        Blob,
        Uint8Array,
        ArrayBuffer,
        btoa: (str) => Buffer.from(str, "binary").toString("base64"),
        console,
        setTimeout,
        clearTimeout,
        GM_xmlhttpRequest: gmRequestImpl,
        GM_getValue: (_k, fallback) => fallback,
        GM_setValue: () => {},
        SITE_RULES_CONFIG: { version: "1.0.8", sites: [] },
    };
    vm.createContext(context);
    const apiCode = fs.readFileSync(API_JS_PATH, "utf8");
    const uiCode = fs.readFileSync(UI_JS_PATH, "utf8");
    vm.runInContext(
        `${apiCode}\n${uiCode}\nglobalThis.__exports = { MyblogImportApiClient, filterParentsLocally, formatParentLabel, createParentSearchController, buildConversionOptions, mountUserscriptUI };`,
        context,
        { filename: "userscript_core_sandbox.js" }
    );
    return context.__exports;
}

function createDeferred() {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => {
        resolve = res;
        reject = rej;
    });
    return { promise, resolve, reject };
}

test("fetchCatalog builds backward-compatible and lightweight parents query params", async () => {
    const requestedUrls = [];
    const { MyblogImportApiClient } = loadUserscriptCore((opts) => {
        requestedUrls.push(opts.url);
        opts.onload({
            status: 200,
            responseText: JSON.stringify({ api_version: 1, parents: [], parents_has_more: false, parents_total: 0 }),
        });
    });

    const client = new MyblogImportApiClient("http://192.168.20.5:8000", "mdimp_test_token_123");

    // 1. 默认完整 catalog 请求保持向后兼容（不附加 mode 与 include_child_types）
    await client.fetchCatalog();
    const defaultUrl = new URL(requestedUrls[0]);
    assert.equal(defaultUrl.pathname, "/api/markdown-import/catalog/");
    assert.equal(defaultUrl.searchParams.get("limit"), "100");
    assert.equal(defaultUrl.searchParams.get("offset"), "0");
    assert.equal(defaultUrl.searchParams.get("containers_only"), "1");
    assert.equal(defaultUrl.searchParams.has("mode"), false);
    assert.equal(defaultUrl.searchParams.has("include_child_types"), false);

    // 2. 轻量 parents 模式透传 mode=parents 与 include_child_types=0
    await client.fetchCatalog({
        typeKey: "blog_page",
        q: "  算法笔记  ",
        containersOnly: false,
        limit: 200,
        offset: 20,
        mode: "parents",
        includeChildTypes: false,
    });
    const lightUrl = new URL(requestedUrls[1]);
    assert.equal(lightUrl.searchParams.get("type_key"), "blog_page");
    assert.equal(lightUrl.searchParams.get("q"), "算法笔记");
    assert.equal(lightUrl.searchParams.get("containers_only"), "0");
    assert.equal(lightUrl.searchParams.get("limit"), "200");
    assert.equal(lightUrl.searchParams.get("offset"), "20");
    assert.equal(lightUrl.searchParams.get("mode"), "parents");
    assert.equal(lightUrl.searchParams.get("include_child_types"), "0");
});

test("containersOnly && !parentsHasMore performs 0ms local memory filtering without remote requests", async () => {
    const { createParentSearchController } = loadUserscriptCore(() => {});
    const remoteCalls = [];
    const containers = [
        { id: 101, title: "技术专栏", breadcrumb_path: "首页 / 技术专栏", url_path: "/tech/articles/" },
        { id: 202, title: "算法与数据结构", breadcrumb_path: "首页 / 学习 / 算法与数据结构", url_path: "/study/algo/" },
        { id: 303, title: "Book Notes", breadcrumb_path: "首页 / 读书 / Book Notes", url_path: "/reading/books/" },
    ];

    let rendered = null;
    const ctrl = createParentSearchController({
        fetchParents: async (params) => {
            remoteCalls.push(params);
            return {
                api_version: 1,
                mode: "parents",
                parents: containers,
                parents_has_more: false,
                parents_total: containers.length,
            };
        },
        onRender: (snap) => {
            rendered = snap;
        },
    });

    // 切换类型触发 1 次轻量请求并缓存全部容器（parents_has_more = false）
    await ctrl.switchType("blog_page", true);
    assert.equal(remoteCalls.length, 1);
    assert.equal(remoteCalls[0].mode, "parents");
    assert.equal(remoteCalls[0].includeChildTypes, false);
    assert.equal(remoteCalls[0].containersOnly, true);
    assert.equal(remoteCalls[0].q, "");
    assert.equal(ctrl.canLocalFilter("blog_page"), true);

    // 按 id 匹配（0ms 本地，不发请求）
    const byId = ctrl.handleSearchInput("202");
    assert.equal(byId.mode, "local");
    assert.deepEqual(Array.from(byId.parents, (p) => p.id), [202]);
    assert.equal(remoteCalls.length, 1);

    // 按 title 大小写不敏感匹配
    const byTitle = ctrl.handleSearchInput("book notes");
    assert.equal(byTitle.mode, "local");
    assert.deepEqual(Array.from(byTitle.parents, (p) => p.id), [303]);
    assert.equal(remoteCalls.length, 1);

    // 按 breadcrumb_path 匹配
    const byBreadcrumb = ctrl.handleSearchInput("学习 / 算法");
    assert.equal(byBreadcrumb.mode, "local");
    assert.deepEqual(Array.from(byBreadcrumb.parents, (p) => p.id), [202]);
    assert.equal(remoteCalls.length, 1);

    // 按 url_path 大小写不敏感匹配
    const byUrl = ctrl.handleSearchInput("/TECH/");
    assert.equal(byUrl.mode, "local");
    assert.deepEqual(Array.from(byUrl.parents, (p) => p.id), [101]);
    assert.equal(remoteCalls.length, 1);

    // 无命中时直接渲染空列表且不发请求
    const noHit = ctrl.handleSearchInput("不存在的栏目XYZ");
    assert.equal(noHit.mode, "local");
    assert.equal(noHit.parents.length, 0);
    assert.equal(rendered.loadState, "loaded");
    assert.equal(rendered.parentsList.length, 0);
    assert.equal(remoteCalls.length, 1);

    // 清空关键词后瞬时恢复全部缓存栏目
    const cleared = ctrl.handleSearchInput("");
    assert.equal(cleared.mode, "local");
    assert.equal(cleared.parents.length, 3);
    assert.equal(remoteCalls.length, 1);
});

test("parentRequestSeq discards stale out-of-order responses and stale errors", async () => {
    const { createParentSearchController } = loadUserscriptCore(() => {});
    const pending = new Map();
    const errors = [];

    const ctrl = createParentSearchController({
        fetchParents: (params) => {
            const d = createDeferred();
            pending.set(params.q, d);
            return d.promise;
        },
        onError: (err) => errors.push(err.message),
    });

    // 先后发起慢请求 #1 (q="slow") 和快请求 #2 (q="fast")
    const p1 = ctrl.loadParents({ typeKey: "blog_page", q: "slow", containersOnly: false, autoSelect: false });
    const p2 = ctrl.loadParents({ typeKey: "blog_page", q: "fast", containersOnly: false, autoSelect: false });

    // 请求 #2 先返回
    pending.get("fast").resolve({
        parents: [{ id: 2, title: "最新结果", breadcrumb_path: "首页 / 最新结果", url_path: "/fast/" }],
        parents_has_more: true,
    });
    const res2 = await p2;
    assert.equal(res2.discarded, false);
    assert.deepEqual(Array.from(ctrl.getSnapshot().parentsList, (p) => p.id), [2]);
    assert.equal(ctrl.getSnapshot().loadState, "loaded");

    // 请求 #1 较晚返回，必须被丢弃，不能覆盖请求 #2 的结果
    pending.get("slow").resolve({
        parents: [{ id: 1, title: "过期慢结果", breadcrumb_path: "首页 / 过期慢结果", url_path: "/slow/" }],
        parents_has_more: false,
    });
    const res1 = await p1;
    assert.equal(res1.discarded, true);
    assert.deepEqual(Array.from(ctrl.getSnapshot().parentsList, (p) => p.id), [2]);
    assert.equal(ctrl.getSnapshot().loadState, "loaded");

    // 过期请求的报错也必须被丢弃
    const p3 = ctrl.loadParents({ typeKey: "blog_page", q: "will-fail", containersOnly: false, autoSelect: false });
    const p4 = ctrl.loadParents({ typeKey: "blog_page", q: "will-win", containersOnly: false, autoSelect: false });
    pending.get("will-win").resolve({
        parents: [{ id: 4, title: "最终成功", breadcrumb_path: "首页 / 最终成功", url_path: "/win/" }],
        parents_has_more: false,
    });
    await p4;
    pending.get("will-fail").reject(new Error("旧请求超时"));
    const res3 = await p3;
    assert.equal(res3.discarded, true);
    assert.equal(errors.length, 0);
    assert.equal(ctrl.getSnapshot().loadState, "loaded");
    assert.deepEqual(Array.from(ctrl.getSnapshot().parentsList, (p) => p.id), [4]);
});

test("remote search and filter toggles never overwrite user input text", async () => {
    const { createParentSearchController, formatParentLabel } = loadUserscriptCore(() => {});
    const scheduled = [];
    const remoteCalls = [];
    let inputVal = "";

    const ctrl = createParentSearchController({
        fetchParents: async (params) => {
            remoteCalls.push(params);
            if (params.q === "算法") {
                return {
                    parents: [
                        { id: 10, title: "算法专栏", breadcrumb_path: "首页 / 算法专栏", url_path: "/algo/" },
                        { id: 11, title: "算法题解", breadcrumb_path: "首页 / 算法题解", url_path: "/algo-qa/" },
                    ],
                    parents_has_more: true,
                };
            }
            return {
                parents: [{ id: 1, title: "默认栏目", breadcrumb_path: "首页 / 默认栏目", url_path: "/default/" }],
                parents_has_more: true,
            };
        },
        onSelect: (parent, { updateInput }) => {
            if (updateInput) {
                inputVal = parent ? formatParentLabel(parent) : "";
            }
        },
        setTimer: (fn) => {
            scheduled.push(fn);
            return scheduled.length;
        },
        clearTimer: () => {},
    });

    // 首次切换类型允许选中默认父栏目并填充输入框
    await ctrl.switchType("blog_page", true);
    assert.equal(inputVal, "首页 / 默认栏目 (ID 1)");
    assert.equal(ctrl.getSnapshot().selectedParent.id, 1);

    // 用户开始在输入框打字（此时 parents_has_more=true，需走远端轻量搜索）
    inputVal = "算法";
    const searchRes = ctrl.handleSearchInput(inputVal, { debounceMs: 280 });
    assert.equal(searchRes.mode, "remote-debounced");
    assert.equal(ctrl.getSnapshot().loadState, "loading");
    assert.equal(scheduled.length, 1);

    // 触发防抖回调完成远程搜索
    await scheduled[0]();
    assert.equal(remoteCalls.length, 2);
    assert.equal(remoteCalls[1].mode, "parents");
    assert.equal(remoteCalls[1].includeChildTypes, false);
    assert.equal(remoteCalls[1].q, "算法");

    // 关键断言：返回候选项仅刷新列表，绝对不能覆盖用户输入中的 "算法"
    assert.equal(inputVal, "算法");
    assert.deepEqual(Array.from(ctrl.getSnapshot().parentsList, (p) => p.id), [10, 11]);
    assert.equal(ctrl.getSnapshot().selectedParent.id, 1);

    // 搜索状态下切换 containersOnly 同样不得覆盖用户输入文本
    await ctrl.setContainersOnly(false, inputVal);
    assert.equal(inputVal, "算法");
    assert.equal(remoteCalls[2].containersOnly, false);
    assert.equal(remoteCalls[2].q, "算法");
    assert.equal(remoteCalls[2].mode, "parents");
    assert.equal(remoteCalls[2].includeChildTypes, false);

    // 仅当用户主动点击选中候选栏目时，才回填完整标签
    ctrl.selectParent(ctrl.getSnapshot().parentsList[1], { updateInput: true, fromAuto: false });
    assert.equal(inputVal, "首页 / 算法题解 (ID 11)");
    assert.equal(ctrl.getSnapshot().selectedParent.id, 11);
    assert.equal(ctrl.getSnapshot().isUserSearching, false);
});

test("error state exposes retryable last load and recovers cleanly", async () => {
    const { createParentSearchController } = loadUserscriptCore(() => {});
    let attempt = 0;

    const ctrl = createParentSearchController({
        fetchParents: async () => {
            attempt += 1;
            if (attempt === 1) {
                throw new Error("网络超时");
            }
            return {
                parents: [{ id: 88, title: "恢复栏目", breadcrumb_path: "首页 / 恢复栏目", url_path: "/ok/" }],
                parents_has_more: false,
            };
        },
    });

    await ctrl.switchType("guide_page", true);
    assert.equal(ctrl.getSnapshot().loadState, "error");
    assert.equal(ctrl.getSnapshot().loadError, "网络超时");

    await ctrl.retryLastLoad();
    assert.equal(attempt, 2);
    assert.equal(ctrl.getSnapshot().loadState, "loaded");
    assert.deepEqual(Array.from(ctrl.getSnapshot().parentsList, (p) => p.id), [88]);
    assert.equal(ctrl.getSnapshot().selectedParent.id, 88);
});

test("userscript source and built bundle respect style hygiene and v1.0.8 markers", () => {
    const uiSrc = fs.readFileSync(UI_JS_PATH, "utf8");
    const built = fs.readFileSync(BUILT_JS_PATH, "utf8");

    assert.doesNotMatch(uiSrc, /transition\s*:\s*all\b/i);
    assert.doesNotMatch(uiSrc, /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}]/u);
    assert.match(built, /\/\/ @version\s+1\.0\.8/);
    assert.match(built, /cutoffFooterPatterns/);
    assert.match(built, /_trimFooterByPatterns/);
    assert.match(built, /取消则不保留图片链接/);
    assert.match(built, /mode:\s*'parents'/);
    assert.match(built, /includeChildTypes:\s*false/);
    assert.match(built, /加载父栏目中…/);
    assert.match(built, /未找到匹配父栏目/);
    assert.match(built, /点击重试/);
});

test("_trimFooterByPatterns trims divider + disclaimer + trailing junk while preserving signature", () => {
    const { _trimFooterByPatterns } = loadExtractEngine();
    const { h } = createMiniDom();

    const root = h("div", { id: "js_content" }, [
        h("p", {}, "这是一篇足够长的正文内容，介绍 PostgreSQL 索引与执行计划优化。"),
        h("p", {}, "责任编辑：张三"),
        h("hr"),
        h("p", {}, "   "),
        h("section", {}, [
            h("p", {}, [
                h("span", {}, "本微信平台部分图片与视频可能源于网络，如涉权属争议，联系即删。"),
            ]),
        ]),
        h("p", {}, [h("img", { src: "https://mmbiz.qpic.cn/footer-qr.png" })]),
        h("p", {}, "长按二维码关注"),
    ]);

    const removed = _trimFooterByPatterns(root, [WECHAT_FOOTER_PATTERN]);
    assert.ok(removed >= 4);
    assert.match(root.textContent, /这是一篇足够长的正文内容/);
    assert.match(root.textContent, /责任编辑：张三/);
    assert.doesNotMatch(root.textContent, /本微信平台部分图片与视频/);
    assert.doesNotMatch(root.textContent, /长按二维码关注/);
    assert.equal(root.querySelectorAll("hr").length, 0);
    assert.equal(root.querySelectorAll("img").length, 0);
});

test("_trimFooterByPatterns does not bubble up into short container and swallow preceding img or closing paragraph", () => {
    const { _trimFooterByPatterns } = loadExtractEngine();
    const { h } = createMiniDom();

    // 场景 1：短容器内包含前置 <img> + 声明 <p>（容器总文本与声明完全相等，但存在前置图片）
    const rootWithImg = h("div", { id: "js_content" }, [
        h("p", {}, "主体文章正文段落。"),
        h("section", { class: "ending" }, [
            h("p", {}, [h("img", { src: "https://mmbiz.qpic.cn/article-chart.png", alt: "正文图表" })]),
            h("p", {}, [h("span", {}, "本微信平台部分图片与视频可能源于网络，如涉侵权，联系即删")]),
            h("p", {}, [h("img", { src: "https://mmbiz.qpic.cn/footer-banner.gif" })]),
        ]),
    ]);
    const removed1 = _trimFooterByPatterns(rootWithImg, [WECHAT_FOOTER_PATTERN]);
    assert.ok(removed1 >= 2);
    const keptImgs = rootWithImg.querySelectorAll("img");
    assert.equal(keptImgs.length, 1);
    assert.equal(keptImgs[0].getAttribute("src"), "https://mmbiz.qpic.cn/article-chart.png");
    assert.doesNotMatch(rootWithImg.textContent, /如涉侵权/);

    // 场景 2：短容器内包含前置结语 <p> + 声明 <p>（总长 < 160 字，旧逻辑会误吞结语）
    const rootWithClosing = h("div", { id: "js_content" }, [
        h("p", {}, "主体文章正文段落。"),
        h("section", { class: "ending" }, [
            h("p", {}, "结语：欢迎留言交流。"),
            h("p", {}, "本微信平台部分图片与视频可能源于网络，如涉权属争议，联系即删"),
        ]),
    ]);
    const removed2 = _trimFooterByPatterns(rootWithClosing, [WECHAT_FOOTER_PATTERN]);
    assert.equal(removed2, 1);
    assert.match(rootWithClosing.textContent, /结语：欢迎留言交流/);
    assert.doesNotMatch(rootWithClosing.textContent, /如涉权属争议/);
});

test("_trimFooterByPatterns aborts when disclaimer is quoted mid-article and never treats <pre><code>---</code></pre> as divider", () => {
    const { _trimFooterByPatterns, convertTargetToMarkdown } = loadExtractEngine();
    const { h } = createMiniDom();

    // 场景 1：正文中段引用了免责声明，后方紧跟大量正文（> 200 字）
    const trailingBody = "后续深入分析段落，讨论公众号排版规则与版权合规实务细节。".repeat(12);
    const midQuoteRoot = h("div", { id: "js_content" }, [
        h("p", {}, "开篇介绍微信公众号常见的版权声明格式。"),
        h("blockquote", {}, [
            h("p", {}, "本微信平台部分图片与视频可能源于网络，如涉权属争议，联系即删"),
        ]),
        h("p", {}, trailingBody),
    ]);
    const removedMid = _trimFooterByPatterns(midQuoteRoot, [WECHAT_FOOTER_PATTERN]);
    assert.equal(removedMid, 0);
    assert.match(midQuoteRoot.textContent, /如涉权属争议/);
    assert.match(midQuoteRoot.textContent, /后续深入分析段落/);

    // 场景 2：声明前紧邻 <pre><code>---</code></pre> 与 <svg> 图标，不能被当作分隔线或空节点删除
    const codeBeforeFooter = h("div", { id: "js_content" }, [
        h("p", {}, "YAML Frontmatter 分隔符示例："),
        h("pre", {}, [h("code", { class: "language-yaml" }, "---")]),
        h("p", {}, "本微信平台部分图片与视频可能源于网络，如涉侵权，联系即删"),
    ]);
    const removedCode = _trimFooterByPatterns(codeBeforeFooter, [WECHAT_FOOTER_PATTERN]);
    assert.equal(removedCode, 1);
    assert.equal(codeBeforeFooter.querySelectorAll("pre").length, 1);
    assert.equal(codeBeforeFooter.querySelector("code").textContent, "---");

    // 场景 3：声明前紧邻 <svg> 块，前置 <hr> 跨过 <svg> 时不能把 <svg> 视为空节点删掉
    const svgBeforeFooter = h("div", { id: "js_content" }, [
        h("p", {}, "正文说明"),
        h("hr"),
        h("section", {}, [h("svg", {}, [h("path", { d: "M0 0h10" })])]),
        h("p", {}, "本微信平台部分图片与视频可能源于网络，如涉侵权，联系即删"),
    ]);
    _trimFooterByPatterns(svgBeforeFooter, [WECHAT_FOOTER_PATTERN]);
    assert.equal(svgBeforeFooter.querySelectorAll("svg").length, 1);
    assert.equal(svgBeforeFooter.querySelectorAll("hr").length, 1);

    // 场景 4：用户手动选中文本（:selection）跳过自动尾部裁剪
    const selectionEl = h("div", {}, [
        h("p", {}, "节选文字"),
        h("p", {}, "本微信平台部分图片与视频可能源于网络，如涉侵权，联系即删"),
    ]);
    const selResult = convertTargetToMarkdown(
        {
            title: "划选测试",
            element: selectionEl,
            sourceUrl: "https://mp.weixin.qq.com/s/demo",
            matchedSelector: ":selection",
            siteRule: { cutoffFooterPatterns: [WECHAT_FOOTER_PATTERN] },
        },
        { importRemoteImages: false, stripImages: false }
    );
    assert.match(selResult.markdown, /本微信平台部分图片与视频/);
});

test("convertTargetToMarkdown separates stripImages from importRemoteImages and cleans empty <a> / orphan <figure>", () => {
    const { convertTargetToMarkdown } = loadExtractEngine();
    const { h } = createMiniDom();

    const buildArticle = () => h("article", {}, [
        h("p", {}, "第一段正文内容，用于验证图片处理模式。"),
        h("p", {}, [
            h("a", { href: "https://example.com/only-img" }, [
                h("img", { src: "https://cdn.example.com/banner.png", alt: "横幅" }),
            ]),
        ]),
        h("p", {}, [
            "请阅读 ",
            h("a", { href: "https://example.com/docs" }, [
                h("img", { src: "https://cdn.example.com/icon.png", alt: "图标" }),
                "官方文档",
            ]),
            " 了解详情。",
        ]),
        h("figure", {}, [
            h("a", { href: "https://example.com/fig-link" }, [
                h("img", { src: "https://cdn.example.com/diagram.png", alt: "架构图" }),
            ]),
            h("figcaption", {}, [
                "图 1：调用 ",
                h("code", {}, "init()"),
                " 流程",
            ]),
        ]),
        h("figure", {}, [
            h("img", { src: "https://cdn.example.com/badge.png", alt: "装饰" }),
            h("pre", {}, [h("code", { class: "language-js" }, "const ok = true;")]),
            h("figcaption", {}, "清单 1：保留含代码的 figure"),
        ]),
        h("p", {}, [
            h("a", { href: "https://example.com/svg-link" }, [
                h("img", { src: "https://cdn.example.com/tiny.png", alt: "小图" }),
                h("svg", {}, [h("path", { d: "M0 0h10" })]),
            ]),
        ]),
    ]);

    // 1. stripImages: true -> 移除所有图片、清理空 <a> 与孤立 <figure>，保留带文字 <a> 和含代码的 <figure>
    const stripped = convertTargetToMarkdown(
        {
            title: "去图测试",
            element: buildArticle(),
            sourceUrl: "https://example.com/post/1",
            matchedSelector: "article",
            siteRule: null,
        },
        { importRemoteImages: false, stripImages: true }
    );
    assert.equal(stripped.images.length, 0);
    assert.doesNotMatch(stripped.markdown, /cdn\.example\.com/);
    assert.doesNotMatch(stripped.markdown, /\[\]\(https:\/\/example\.com\/only-img\)/);
    assert.doesNotMatch(stripped.markdown, /https:\/\/example\.com\/only-img/);
    assert.doesNotMatch(stripped.markdown, /https:\/\/example\.com\/fig-link/);
    assert.doesNotMatch(stripped.markdown, /图 1：调用/);
    assert.match(stripped.markdown, /\[官方文档\]\(https:\/\/example\.com\/docs\)/);
    assert.match(stripped.markdown, /const ok = true;/);
    assert.match(stripped.markdown, /清单 1：保留含代码的 figure/);
    // 包含其他媒体（<svg>）的 <a> 不应被误删
    assert.match(stripped.markdown, /https:\/\/example\.com\/svg-link/);

    // 2. importRemoteImages: false, stripImages: false -> 保留原图片外链地址（用于勾选图片时的本地下载 .md）
    const keepExternal = convertTargetToMarkdown(
        {
            title: "外链保留测试",
            element: buildArticle(),
            sourceUrl: "https://example.com/post/1",
            matchedSelector: "article",
            siteRule: null,
        },
        { importRemoteImages: false, stripImages: false }
    );
    assert.equal(keepExternal.images.length, 0);
    assert.match(keepExternal.markdown, /!\[横幅\]\(https:\/\/cdn\.example\.com\/banner\.png\)/);
    assert.match(keepExternal.markdown, /!\[架构图\]\(https:\/\/cdn\.example\.com\/diagram\.png\)/);
    assert.match(keepExternal.markdown, /图 1：调用/);

    // 3. importRemoteImages: true -> 收集转存清单并替换为相对 asset_key
    const imported = convertTargetToMarkdown(
        {
            title: "转存测试",
            element: buildArticle(),
            sourceUrl: "https://example.com/post/1",
            matchedSelector: "article",
            siteRule: null,
        },
        { importRemoteImages: true, stripImages: false }
    );
    assert.equal(imported.images.length, 5);
    assert.match(imported.markdown, /!\[横幅\]\(images\/web-001\.png\)/);
});

test("ui_shadow.js passes accurate stripImages semantics in runExtraction, #mb-btn-dl, and #mb-btn-preflight", async () => {
    // 1. 纯函数 buildConversionOptions 行为覆盖
    const { buildConversionOptions } = loadUserscriptCore(() => {});
    assert.deepEqual(
        { ...buildConversionOptions(true, { maxImages: 50 }) },
        { importRemoteImages: true, stripImages: false, maxImages: 50 }
    );
    assert.deepEqual(
        { ...buildConversionOptions(false, { maxImages: 50 }) },
        { importRemoteImages: false, stripImages: true, maxImages: 50 }
    );
    assert.deepEqual(
        { ...buildConversionOptions(true, { forLocalDownload: true }) },
        { importRemoteImages: false, stripImages: false }
    );
    assert.deepEqual(
        { ...buildConversionOptions(false, { forLocalDownload: true }) },
        { importRemoteImages: false, stripImages: true }
    );

    // 2. 真实挂载 mountUserscriptUi，模拟切换 #mb-fetch-img、点击 #mb-btn-dl 与 #mb-btn-preflight
    const makeStubEl = (id = "") => {
        const listeners = new Map();
        const classes = new Set();
        return {
            id,
            value: "",
            checked: false,
            disabled: false,
            textContent: "",
            innerHTML: "",
            placeholder: "",
            href: "",
            className: "",
            dataset: {},
            style: {},
            options: [],
            classList: {
                add: (...c) => c.forEach((x) => classes.add(x)),
                remove: (...c) => c.forEach((x) => classes.delete(x)),
                contains: (c) => classes.has(c),
                toggle: (c, force) => {
                    const next = force === undefined ? !classes.has(c) : Boolean(force);
                    if (next) classes.add(c);
                    else classes.delete(c);
                },
            },
            addEventListener(evt, fn) {
                if (!listeners.has(evt)) listeners.set(evt, []);
                listeners.get(evt).push(fn);
            },
            async dispatch(evt, eventObj = {}) {
                const list = listeners.get(evt) || [];
                for (const fn of list) {
                    await fn(eventObj);
                }
            },
            replaceChildren() {},
            appendChild() {},
            setAttribute() {},
            removeAttribute() {},
            querySelectorAll() { return []; },
            click() {},
        };
    };

    const elements = new Map();
    const shadow = {
        innerHTML: "",
        getElementById(id) {
            if (!elements.has(id)) elements.set(id, makeStubEl(id));
            return elements.get(id);
        },
        querySelectorAll() {
            return [];
        },
    };
    const convertCalls = [];
    const downloaded = [];
    const docStub = {
        body: { appendChild() {} },
        documentElement: { appendChild() {} },
        getElementById() { return null; },
        createElement(tag) {
            const el = makeStubEl(tag);
            el.attachShadow = () => shadow;
            return el;
        },
        querySelectorAll() { return []; },
    };

    const uiContext = {
        URL,
        URLSearchParams,
        Blob,
        console,
        setTimeout: () => 1,
        clearTimeout: () => {},
        location: { host: "mp.weixin.qq.com", href: "https://mp.weixin.qq.com/s/test", pathname: "/s/test" },
        document: docStub,
        window: { matchMedia: () => ({ matches: false }) },
        GM_getValue: (_k, fallback) => fallback,
        GM_setValue: () => {},
        GM_xmlhttpRequest: (opts) => {
            const u = new URL(opts.url);
            if (u.pathname.endsWith("/catalog/")) {
                const payload = u.searchParams.get("mode") === "parents"
                    ? {
                        api_version: 1,
                        mode: "parents",
                        parents: [{ id: 101, title: "技术文章", breadcrumb_path: "首页 / 技术文章", url_path: "/tech/" }],
                        parents_has_more: false,
                        parents_total: 1,
                    }
                    : {
                        api_version: 1,
                        actor: { username: "admin", is_superuser: true, can_use_ai: true },
                        limits: { max_assets_per_job: 50, max_image_bytes: 10 * 1024 * 1024 },
                        ai_enabled: false,
                        types: [{ type_key: "blog_page", label: "博客文章", fields: [{ name: "intro" }] }],
                    };
                opts.onload({ status: 200, responseText: JSON.stringify(payload) });
                return;
            }
            if (u.pathname.endsWith("/ai/templates/")) {
                opts.onload({ status: 200, responseText: JSON.stringify({ templates: [] }) });
                return;
            }
            if (u.pathname.endsWith("/preflight/")) {
                opts.onload({
                    status: 200,
                    responseText: JSON.stringify({
                        plan_token: "plan_tok_1",
                        normalized_slug: "test-article",
                        estimated_blocks: 2,
                        warnings: [],
                        errors: [],
                    }),
                });
                return;
            }
            opts.onload({ status: 200, responseText: "{}" });
        },
        SITE_RULES_CONFIG: { version: "1.0.8", sites: [] },
        resolveArticleTarget: () => ({
            title: "测试文章",
            element: {},
            sourceUrl: "https://mp.weixin.qq.com/s/test",
            authoredOn: "",
            matchedRuleId: "wechat_mp",
            matchedVariant: "微信公众号正文",
            matchedSelector: "#js_content",
            siteRule: null,
        }),
        convertTargetToMarkdown: (_target, opts) => {
            convertCalls.push({ ...opts });
            return {
                markdown: opts.stripImages ? "纯文本正文" : "![图](https://cdn.example.com/1.png)\n\n纯文本正文",
                introGuess: "纯文本正文",
                images: opts.importRemoteImages ? [{ asset_key: "images/web-001.png" }] : [],
                overflowImages: 0,
                charCount: 10,
            };
        },
        revertFailedImagesInMarkdown: (md) => md,
        downloadRemoteImagesForImport: async () => ({ readyAssets: [], failedMap: {}, warnings: [] }),
        buildDiagnosticReport: () => ({}),
    };
    vm.createContext(uiContext);
    const apiCode = fs.readFileSync(API_JS_PATH, "utf8");
    const uiCode = fs.readFileSync(UI_JS_PATH, "utf8");
    vm.runInContext(
        `${apiCode}\n${uiCode}\ntriggerMarkdownDownload = (md, title) => globalThis.__downloaded.push({ md, title });\nmountUserscriptUI();`,
        Object.assign(uiContext, { __downloaded: downloaded }),
        { filename: "userscript_ui_mount_sandbox.js" }
    );

    // 场景 A：#mb-fetch-img 勾选时点「下载 .md」-> 先触发 runExtraction(importRemoteImages:true, stripImages:false)，
    // 再调用本地下载转换(importRemoteImages:false, stripImages:false) 并提示保留原图片外链
    shadow.getElementById("mb-fetch-img").checked = true;
    await shadow.getElementById("mb-btn-dl").dispatch("click");
    assert.equal(convertCalls.length, 2);
    assert.equal(convertCalls[0].importRemoteImages, true);
    assert.equal(convertCalls[0].stripImages, false);
    assert.equal(convertCalls[1].importRemoteImages, false);
    assert.equal(convertCalls[1].stripImages, false);
    assert.match(downloaded[0].md, /https:\/\/cdn\.example\.com\/1\.png/);
    assert.equal(
        shadow.getElementById("mb-status").textContent,
        "已开始下载本地 .md 文件（保留原图片外链）。"
    );

    // 场景 B：取消勾选 #mb-fetch-img -> change 触发 runExtraction(importRemoteImages:false, stripImages:true)
    shadow.getElementById("mb-fetch-img").checked = false;
    await shadow.getElementById("mb-fetch-img").dispatch("change");
    assert.equal(convertCalls.length, 3);
    assert.equal(convertCalls[2].importRemoteImages, false);
    assert.equal(convertCalls[2].stripImages, true);

    // 场景 C：未勾选 #mb-fetch-img 时点「下载 .md」-> (importRemoteImages:false, stripImages:true) 并提示已按设置移除图片
    await shadow.getElementById("mb-btn-dl").dispatch("click");
    assert.equal(convertCalls.length, 4);
    assert.equal(convertCalls[3].importRemoteImages, false);
    assert.equal(convertCalls[3].stripImages, true);
    assert.equal(downloaded[1].md, "纯文本正文");
    assert.equal(
        shadow.getElementById("mb-status").textContent,
        "已开始下载本地 .md 文件（已按设置移除图片）。"
    );

    // 场景 D：连接站点并点击「1) 预检」，分别验证未勾选/勾选 #mb-fetch-img 时的 stripImages 语义
    shadow.getElementById("mb-site-url").value = "http://192.168.20.5:8000";
    shadow.getElementById("mb-auth-input").value = "mdimp_test_token";
    await shadow.getElementById("mb-btn-do-connect").dispatch("click");

    // 连接时会触发一次 runExtraction（当前 #mb-fetch-img 为 false）
    const callsBeforePreflight = convertCalls.length;
    shadow.getElementById("mb-fetch-img").checked = false;
    await shadow.getElementById("mb-btn-preflight").dispatch("click");
    assert.equal(convertCalls.length, callsBeforePreflight + 1);
    assert.equal(convertCalls[callsBeforePreflight].importRemoteImages, false);
    assert.equal(convertCalls[callsBeforePreflight].stripImages, true);

    shadow.getElementById("mb-fetch-img").checked = true;
    await shadow.getElementById("mb-btn-preflight").dispatch("click");
    assert.equal(convertCalls.length, callsBeforePreflight + 2);
    assert.equal(convertCalls[callsBeforePreflight + 1].importRemoteImages, true);
    assert.equal(convertCalls[callsBeforePreflight + 1].stripImages, false);
});
