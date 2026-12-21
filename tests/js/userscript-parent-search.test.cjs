"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const API_JS_PATH = path.resolve(__dirname, "../../tools/userscript/src/core/api.js");
const UI_JS_PATH = path.resolve(__dirname, "../../tools/userscript/src/core/ui_shadow.js");
const BUILT_JS_PATH = path.resolve(__dirname, "../../tools/userscript/myblog_markdown_importer.user.js");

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
        SITE_RULES_CONFIG: { version: "1.0.7", sites: [] },
    };
    vm.createContext(context);
    const apiCode = fs.readFileSync(API_JS_PATH, "utf8");
    const uiCode = fs.readFileSync(UI_JS_PATH, "utf8");
    vm.runInContext(
        `${apiCode}\n${uiCode}\nglobalThis.__exports = { MyblogImportApiClient, filterParentsLocally, formatParentLabel, createParentSearchController };`,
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

test("userscript source and built bundle respect style hygiene and v1.0.7 markers", () => {
    const uiSrc = fs.readFileSync(UI_JS_PATH, "utf8");
    const built = fs.readFileSync(BUILT_JS_PATH, "utf8");

    assert.doesNotMatch(uiSrc, /transition\s*:\s*all\b/i);
    assert.doesNotMatch(uiSrc, /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}]/u);
    assert.match(built, /\/\/ @version\s+1\.0\.7/);
    assert.match(built, /mode:\s*'parents'/);
    assert.match(built, /includeChildTypes:\s*false/);
    assert.match(built, /加载父栏目中…/);
    assert.match(built, /未找到匹配父栏目/);
    assert.match(built, /点击重试/);
});
