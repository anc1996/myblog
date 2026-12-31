"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const WordCount = require("../../myblog/static/js/detail-word-count.js");

function createClassList(initialClasses = []) {
    const items = [];
    for (const cls of initialClasses) {
        if (cls && !items.includes(cls)) items.push(cls);
    }
    return {
        get length() {
            return items.length;
        },
        add(cls) {
            if (cls && !items.includes(cls)) items.push(cls);
        },
        remove(cls) {
            const idx = items.indexOf(cls);
            if (idx !== -1) items.splice(idx, 1);
        },
        contains(cls) {
            return items.includes(cls);
        },
        toArray() {
            return items.slice();
        },
        [Symbol.iterator]() {
            return items[Symbol.iterator]();
        },
    };
}

class MockNode {
    constructor(nodeType) {
        this.nodeType = nodeType;
        this.parentNode = null;
        this.childNodes = [];
        this.ownerDocument = null;
    }

    get firstChild() {
        return this.childNodes.length ? this.childNodes[0] : null;
    }

    get lastChild() {
        return this.childNodes.length ? this.childNodes[this.childNodes.length - 1] : null;
    }

    appendChild(child) {
        if (child.parentNode) {
            child.parentNode.removeChild(child);
        }
        child.parentNode = this;
        child.ownerDocument = this.ownerDocument;
        this.childNodes.push(child);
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

    contains(other) {
        let cur = other;
        while (cur) {
            if (cur === this) return true;
            cur = cur.parentNode;
        }
        return false;
    }
}

class MockText extends MockNode {
    constructor(value) {
        super(3);
        this.nodeValue = String(value);
    }

    get textContent() {
        return this.nodeValue;
    }

    set textContent(v) {
        this.nodeValue = String(v);
    }
}

class MockElement extends MockNode {
    constructor(tagName, attrs = {}, children = []) {
        super(1);
        this.tagName = tagName.toUpperCase();
        this.attrs = new Map();
        const initialClasses = [];
        for (const [k, v] of Object.entries(attrs)) {
            if (k === "class" || k === "className") {
                for (const token of String(v).trim().split(/\s+/).filter(Boolean)) {
                    initialClasses.push(token);
                }
            } else {
                this.attrs.set(k.toLowerCase(), String(v));
            }
        }
        this._classList = createClassList(initialClasses);
        this.classList = new Proxy(this._classList, {
            get(target, prop) {
                if (typeof prop === "string" && /^\d+$/.test(prop)) {
                    return target.toArray()[Number(prop)];
                }
                return target[prop];
            },
        });
        for (const child of children) {
            this.appendChild(typeof child === "string" ? new MockText(child) : child);
        }
    }

    get className() {
        return this._classList.toArray().join(" ");
    }

    set className(val) {
        for (const existing of this._classList.toArray()) {
            this._classList.remove(existing);
        }
        for (const token of String(val || "").trim().split(/\s+/).filter(Boolean)) {
            this._classList.add(token);
        }
    }

    getAttribute(name) {
        const key = String(name).toLowerCase();
        if (key === "class") return this.className;
        return this.attrs.has(key) ? this.attrs.get(key) : null;
    }

    setAttribute(name, value) {
        const key = String(name).toLowerCase();
        if (key === "class") {
            this.className = value;
            return;
        }
        this.attrs.set(key, String(value));
    }

    get textContent() {
        return this.childNodes.map((c) => c.textContent).join("");
    }

    set textContent(val) {
        while (this.firstChild) this.removeChild(this.firstChild);
        if (val !== "" && val !== null && val !== undefined) {
            this.appendChild(new MockText(val));
        }
    }

    querySelector(selector) {
        const attrMatch = selector.match(/^\[([a-z0-9-]+)\]$/i);
        const matchFn = (el) => {
            if (attrMatch) return el.attrs.has(attrMatch[1].toLowerCase());
            if (selector.startsWith("#")) return el.getAttribute("id") === selector.slice(1);
            if (selector.startsWith(".")) return el.classList.contains(selector.slice(1));
            return el.tagName === selector.toUpperCase();
        };
        const stack = [...this.childNodes];
        while (stack.length) {
            const node = stack.shift();
            if (node.nodeType !== 1) continue;
            if (matchFn(node)) return node;
            stack.unshift(...node.childNodes);
        }
        return null;
    }
}

function el(tag, attrs, children) {
    if (Array.isArray(attrs)) {
        return new MockElement(tag, {}, attrs);
    }
    return new MockElement(tag, attrs || {}, children || []);
}

function txt(value) {
    return new MockText(value);
}

/**
 * 构建树路径用于标准 DOM 边界点比较：
 * 将任意 (container, offset) 映射到可字典序比较的树坐标，以实现与浏览器一致的 Range.intersectsNode。
 */
function getRoot(node) {
    let cur = node;
    while (cur && cur.parentNode) cur = cur.parentNode;
    return cur;
}

function getAncestors(node) {
    const chain = [];
    let cur = node;
    while (cur) {
        chain.push(cur);
        cur = cur.parentNode;
    }
    return chain.reverse();
}

function comparePoints(containerA, offsetA, containerB, offsetB) {
    if (containerA === containerB) {
        if (offsetA < offsetB) return -1;
        if (offsetA > offsetB) return 1;
        return 0;
    }
    const chainA = getAncestors(containerA);
    const chainB = getAncestors(containerB);
    assert.equal(chainA[0], chainB[0], "Range boundary points must share a common root");

    let common = 0;
    while (
        common + 1 < chainA.length &&
        common + 1 < chainB.length &&
        chainA[common + 1] === chainB[common + 1]
    ) {
        common += 1;
    }
    const lca = chainA[common];
    if (lca === containerA) {
        const idxB = lca.childNodes.indexOf(chainB[common + 1]);
        return offsetA <= idxB ? -1 : 1;
    }
    if (lca === containerB) {
        const idxA = lca.childNodes.indexOf(chainA[common + 1]);
        return idxA < offsetB ? -1 : 1;
    }
    const idxA = lca.childNodes.indexOf(chainA[common + 1]);
    const idxB = lca.childNodes.indexOf(chainB[common + 1]);
    return idxA < idxB ? -1 : 1;
}

function createMockRange(startContainer, startOffset, endContainer, endOffset) {
    const collapsed = comparePoints(startContainer, startOffset, endContainer, endOffset) === 0;
    return {
        startContainer,
        startOffset,
        endContainer,
        endOffset,
        collapsed,
        intersectsNode(node) {
            if (!node || getRoot(node) !== getRoot(startContainer)) return false;
            const parent = node.parentNode;
            if (!parent) {
                // 根节点：只要选区在同棵树内即相交
                return true;
            }
            const idx = parent.childNodes.indexOf(node);
            const cmpEndVsNodeStart = comparePoints(endContainer, endOffset, parent, idx);
            if (cmpEndVsNodeStart <= 0) return false;
            const cmpStartVsNodeEnd = comparePoints(startContainer, startOffset, parent, idx + 1);
            if (cmpStartVsNodeEnd >= 0) return false;
            return true;
        },
    };
}

function createMockSelection(ranges) {
    const list = ranges || [];
    return {
        get rangeCount() {
            return list.length;
        },
        get isCollapsed() {
            return list.length === 0 || list.every((r) => r.collapsed);
        },
        getRangeAt(i) {
            return list[i];
        },
    };
}

function createMockDocument(rootElement) {
    const listeners = new Map();
    const doc = {
        createElement(tag) {
            const node = new MockElement(tag);
            node.ownerDocument = doc;
            return node;
        },
        createTextNode(value) {
            const node = new MockText(value);
            node.ownerDocument = doc;
            return node;
        },
        getElementById(id) {
            return rootElement.querySelector("#" + id);
        },
        querySelector(sel) {
            return rootElement.querySelector(sel);
        },
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, new Set());
            listeners.get(type).add(fn);
        },
        removeEventListener(type, fn) {
            if (listeners.has(type)) listeners.get(type).delete(fn);
        },
        dispatchEvent(type) {
            const set = listeners.get(type);
            if (!set) return;
            for (const fn of [...set]) fn({ type });
        },
    };
    const assignDoc = (n) => {
        n.ownerDocument = doc;
        for (const c of n.childNodes) assignDoc(c);
    };
    assignDoc(rootElement);
    return doc;
}

test("countUnits 精准匹配后端 word-count-v1 词元正则", () => {
    assert.equal(WordCount.countUnits(""), 0);
    assert.equal(WordCount.countUnits(null), 0);
    assert.equal(WordCount.countUnits("   \n\t ，。！？——“”‘’()[]{}—…  🚀✨"), 0);

    // 中文单字（含基本区、扩展 A、兼容汉字）
    assert.equal(WordCount.countUnits("你好世界"), 4);
    assert.equal(WordCount.countUnits("\u3400\u4E00\u9FFF\uF900"), 4);

    // 英文、数字、下划线连续词各计 1
    assert.equal(WordCount.countUnits("hello_world Python3 2026"), 3);
    assert.equal(WordCount.countUnits("foo-bar"), 2); // 连字符不属 \w，拆为 foo 和 bar

    // 中英混排
    // 使(1)用(2) Django(3) 5(4) 2(5) 与(6) Wagtail(7) 7(8) 0(9) 构(10)建(11) my_blog(12)
    assert.equal(WordCount.countUnits("使用 Django 5.2 与 Wagtail 7.0 构建 my_blog！"), 12);
});

test("formatNumber 与 formatPercent 格式化及 100.0% 钳制", () => {
    assert.equal(WordCount.formatNumber(0), "0");
    assert.equal(WordCount.formatNumber(86), "86");
    assert.equal(WordCount.formatNumber(1280), "1,280");
    assert.equal(WordCount.formatNumber(1234567), "1,234,567");

    assert.equal(WordCount.formatPercent(86, 1280), "6.7%");
    assert.equal(WordCount.formatPercent(1280, 1280), "100.0%");
    assert.equal(WordCount.formatPercent(1500, 1280), "100.0%");
    assert.equal(WordCount.formatPercent(0, 1280), "");
    assert.equal(WordCount.formatPercent(86, 0), "");
    assert.equal(WordCount.formatPercent(86, -10), "");
});

test("isExcludedElement 与 isMathElement 覆盖全部约定标签、类名与 aria-hidden", () => {
    const excludedTags = [
        "PRE", "SCRIPT", "STYLE", "SVG", "NOSCRIPT",
        "TEMPLATE", "BUTTON", "SELECT", "OPTION", "TEXTAREA",
    ];
    for (const tag of excludedTags) {
        assert.equal(WordCount.isExcludedElement(el(tag)), true, `tag ${tag} should be excluded`);
    }

    assert.equal(WordCount.isExcludedElement(el("code")), false);
    assert.equal(WordCount.isExcludedElement(el("details")), false);
    assert.equal(WordCount.isExcludedElement(el("span", { "aria-hidden": "true" })), true);
    assert.equal(WordCount.isExcludedElement(el("span", { "aria-hidden": " TRUE " })), true);
    assert.equal(WordCount.isExcludedElement(el("span", { "aria-hidden": "false" })), false);

    const excludedClasses = [
        "cb-mermaid-header",
        "cb-mermaid-source-wrapper",
        "cb-mermaid-status",
        "cb-mermaid-viewport",
        "cb-table-toolbar",
        "cb-table-source-pane",
        "cb-table-copy-btn",
        "cb-table-split-btn",
        "code-header",
        "code-body",
        "step-code-container",
        "cb-cell-code",
        "katex-mathml",
    ];
    for (const cls of excludedClasses) {
        assert.equal(WordCount.isExcludedElement(el("div", { class: cls })), true, `class ${cls} should be excluded`);
    }

    for (const cls of ["cb-math", "cb-math-inline", "cb-math-display", "cb-math-block"]) {
        assert.equal(WordCount.isMathElement(el("span", { class: cls })), true, `class ${cls} should be math`);
    }
});

test("部分选入文本、跨正文边界裁剪、正文外与纯标点选区返回正确字数", () => {
    const outsideText = txt("文章标题不算入");
    const p1Text = txt("Hello world 你好世界");
    const p2Text = txt("，。！？   ");
    const article = el("section", { id: "article-start" }, [
        el("p", [p1Text]),
        el("p", [p2Text]),
    ]);
    const page = el("div", [el("h1", [outsideText]), article]);

    // 1. 仅部分选中 "world 你好" (offsets 6..14) -> world(1) + 你(1) + 好(1) = 3
    const partialRange = createMockRange(p1Text, 6, p1Text, 14);
    assert.equal(WordCount.countRangeUnits(partialRange, article), 3);

    // 2. 跨标题到正文第一段开头 "Hello" -> 仅计正文内 Hello (1)
    const crossInRange = createMockRange(outsideText, 0, p1Text, 5);
    assert.equal(WordCount.countRangeUnits(crossInRange, article), 1);

    // 3. 完全在正文外部 -> 0
    const outsideRange = createMockRange(outsideText, 0, outsideText, outsideText.nodeValue.length);
    assert.equal(WordCount.countRangeUnits(outsideRange, article), 0);

    // 4. 仅选中标点空白 -> 0
    const punctRange = createMockRange(p2Text, 0, p2Text, p2Text.nodeValue.length);
    assert.equal(WordCount.countRangeUnits(punctRange, article), 0);

    // 5. 折叠光标 -> 0
    const collapsedRange = createMockRange(p1Text, 3, p1Text, 3);
    assert.equal(WordCount.countSelectionUnits(createMockSelection([collapsedRange]), article), 0);

    assert.ok(page);
});

test("跨块级边界、表格单元格与换行不粘词", () => {
    const t1 = txt("foo");
    const t2 = txt("bar");
    const t3 = txt("alpha");
    const t4 = txt("beta");
    const t5 = txt("line1");
    const t6 = txt("line2");
    const t7 = txt("left");
    const t8 = txt("right");

    const article = el("section", { id: "article-start" }, [
        el("p", [t1]),
        el("p", [t2]),
        el("table", [el("tr", [el("td", [t3]), el("td", [t4])])]),
        el("p", [t5, el("br"), t6]),
        el("p", [t7, el("button", ["Copy"]), t8]),
    ]);

    const fullRange = createMockRange(article, 0, article, article.childNodes.length);
    // foo, bar, alpha, beta, line1, line2, left, right = 8（button Copy 跳过且不让 left/right 粘连）
    assert.equal(WordCount.countRangeUnits(fullRange, article), 8);
});

test("跳过排除子树，但保留行内 <code> 与折叠 <details> 文本", () => {
    const article = el("section", { id: "article-start" }, [
        el("p", ["调用 ", el("code", ["my_func"]), " 方法"]), // 调(1)用(2) my_func(3) 方(4)法(5) = 5
        el("pre", [el("code", ["const ignored_var = 42;"])]), // 整棵 <pre> 跳过 = 0
        el("div", { class: "code-header" }, ["Python 代码"]), // 跳过 = 0
        el("div", { class: "code-body" }, ["print(123)"]), // 跳过 = 0
        el("div", { class: "cb-mermaid-viewport" }, ["graph TD; A-->B"]), // 跳过 = 0
        el("div", { class: "cb-table-toolbar" }, ["导出 CSV"]), // 跳过 = 0
        el("div", { "aria-hidden": "True" }, ["屏幕阅读器隐藏内容"]), // 跳过 = 0
        el("details", [
            el("summary", ["答案"]), // 答(1)案(2) = 2
            el("p", ["选A"]), // 选(1)A(2) = 2
        ]),
    ]);

    const fullRange = createMockRange(article, 0, article, article.childNodes.length);
    assert.equal(WordCount.countRangeUnits(fullRange, article), 9);
});

test("最外层公式容器相交计 1、跳过内部文本、嵌套去重、不粘连且边界零重叠不误计", () => {
    const beforeTxt = txt("foo");
    const mathInner = txt("\\frac{alpha}{beta}");
    const inlineMath = el("span", { class: "cb-math cb-math-inline" }, [
        el("span", { class: "katex" }, [mathInner]),
        el("span", { class: "katex-mathml" }, ["alpha over beta"]),
    ]);
    const afterTxt = txt("bar");

    const nestedMathBlock = el("div", { class: "cb-math-block" }, [
        el("div", { class: "cb-math" }, ["E = mc^2"]),
    ]);

    const article = el("section", { id: "article-start" }, [
        el("p", [beforeTxt, inlineMath, afterTxt]),
        nestedMathBlock,
    ]);

    // 1. 全选正文：foo(1) + inlineMath(1) + bar(1) + nestedMathBlock(1) = 4
    const fullRange = createMockRange(article, 0, article, article.childNodes.length);
    assert.equal(WordCount.countRangeUnits(fullRange, article), 4);

    // 2. 选区从 foo 开始，恰好停在公式内部最起始 offset 0 -> 不应误计公式，仅计 foo(1)
    const stopAtMathStart = createMockRange(beforeTxt, 0, mathInner, 0);
    assert.equal(WordCount.countRangeUnits(stopAtMathStart, article), 1);

    // 3. 选区从 foo 开始，进入公式 1 个字符 -> foo(1) + inlineMath(1) = 2
    const enterMathOneChar = createMockRange(beforeTxt, 0, mathInner, 1);
    assert.equal(WordCount.countRangeUnits(enterMathOneChar, article), 2);

    // 3b. 选区从公式内部最末尾开始到 bar -> 不应误计公式，仅计 bar(1)
    const mathmlText = inlineMath.childNodes[1].childNodes[0];
    const startAtMathEnd = createMockRange(mathmlText, mathmlText.nodeValue.length, afterTxt, afterTxt.nodeValue.length);
    assert.equal(WordCount.countRangeUnits(startAtMathEnd, article), 1);

    // 4. 多选区重复覆盖同一公式 -> 去重，仅计 1（foo + inlineMath + bar = 3）
    const r1 = createMockRange(beforeTxt, 0, mathInner, 4);
    const r2 = createMockRange(mathInner, 2, afterTxt, 3);
    assert.equal(WordCount.countSelectionUnits(createMockSelection([r1, r2]), article), 3);
});

test("renderSelectionState 安全构建 DOM 并在无总字数/未选态下正确切换", () => {
    const selectionEl = el("p", { "data-word-count-selection": "" }, [WordCount.DEFAULT_HINT_TEXT]);
    const root = el("div", [selectionEl]);
    const doc = createMockDocument(root);

    // 选中 86 / 1280 -> 选中 <strong class="detail-stats-num">86</strong> 字 · 占全文 <span class="detail-stats-num">6.7%</span>
    WordCount.renderSelectionState(selectionEl, 86, 1280, doc);
    assert.equal(selectionEl.classList.contains("is-active"), true);
    assert.equal(selectionEl.textContent, "选中 86 字 · 占全文 6.7%");
    assert.equal(selectionEl.childNodes[1].tagName, "STRONG");
    assert.equal(selectionEl.childNodes[1].className, "detail-stats-num");
    assert.equal(selectionEl.childNodes[1].textContent, "86");
    assert.equal(selectionEl.childNodes[3].tagName, "SPAN");
    assert.equal(selectionEl.childNodes[3].className, "detail-stats-num");
    assert.equal(selectionEl.childNodes[3].textContent, "6.7%");

    // 选中 > 总字数 -> 占比钳制 100.0%
    WordCount.renderSelectionState(selectionEl, 1500, 1280, doc);
    assert.equal(selectionEl.textContent, "选中 1,500 字 · 占全文 100.0%");

    // totalUnits <= 0 -> 不显示百分比
    WordCount.renderSelectionState(selectionEl, 42, 0, doc);
    assert.equal(selectionEl.textContent, "选中 42 字");
    assert.equal(selectionEl.childNodes.length, 3);

    // 回到 0 -> 恢复默认提示并移除 is-active
    WordCount.renderSelectionState(selectionEl, 0, 1280, doc);
    assert.equal(selectionEl.classList.contains("is-active"), false);
    assert.equal(selectionEl.textContent, WordCount.DEFAULT_HINT_TEXT);
});

test("initDetailWordCount 响应 selectionchange、防抖无障碍播报且零副作用", async () => {
    const pText = txt("前端正文划选统计测试 demo_1"); // 10 汉字 + 1 词 = 11
    const article = el("section", { id: "article-start" }, [el("p", [pText])]);
    const selectionEl = el("p", { "data-word-count-selection": "" }, [WordCount.DEFAULT_HINT_TEXT]);
    const cardEl = el("section", {
        "data-word-count-card": "",
        "data-total-units": "100",
    }, [selectionEl]);
    const liveRegion = el("div", { "data-detail-live-region": "" });
    const root = el("div", [article, cardEl, liveRegion]);
    const doc = createMockDocument(root);

    let currentSelection = createMockSelection([]);
    let localStorageTouched = false;
    const mockWin = {
        get localStorage() {
            localStorageTouched = true;
            throw new Error("localStorage must not be accessed");
        },
        getSelection() {
            return currentSelection;
        },
    };

    const controller = WordCount.initDetailWordCount({
        doc,
        win: mockWin,
        throttleMs: 0,
        announceDebounceMs: 30,
    });
    assert.ok(controller);

    // 1. 划选正文全部 11 词
    currentSelection = createMockSelection([createMockRange(pText, 0, pText, pText.nodeValue.length)]);
    doc.dispatchEvent("selectionchange");
    assert.equal(selectionEl.textContent, "选中 11 字 · 占全文 11.0%");
    assert.equal(liveRegion.textContent, ""); // 防抖尚未到期

    await new Promise((resolve) => setTimeout(resolve, 60));
    assert.equal(liveRegion.textContent, "已选中正文 11 字，占全文 11.0%");

    // 2. 相同字数重复触发 selectionchange 不改写 liveRegion
    liveRegion.textContent = "SENTINEL";
    doc.dispatchEvent("selectionchange");
    await new Promise((resolve) => setTimeout(resolve, 60));
    assert.equal(liveRegion.textContent, "SENTINEL");

    // 3. 取消选区恢复默认提示并清空 liveRegion
    currentSelection = createMockSelection([]);
    doc.dispatchEvent("selectionchange");
    assert.equal(selectionEl.textContent, WordCount.DEFAULT_HINT_TEXT);
    await new Promise((resolve) => setTimeout(resolve, 60));
    assert.equal(liveRegion.textContent, "");

    assert.equal(localStorageTouched, false);
    controller.destroy();
});
