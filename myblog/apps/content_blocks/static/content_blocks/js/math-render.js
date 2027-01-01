/**
 * LaTeX 数学公式公共渲染引擎 (math-render.js)
 * KaTeX 主渲染（throwOnError: true, trust: false）+ 失败逐式按需单例 MathJax 4.1.3 回退。
 */

(() => {
    "use strict";

    const DEFAULT_KATEX_URL = "/static/vendor/katex/katex.min.js";
    const MATHJAX_SCRIPT_ID = "MathJax-script";
    const MATHJAX_STYLESHEET_ID = "MJX-SVG-styles";
    const DISALLOWED_MJ_MACRO_RE =
        /(?:^|[^\\])(?:\\\\)*\\(?:DeclareMathOperator\*?|newcommand|renewcommand|newenvironment|renewenvironment|providecommand|def|edef|gdef|xdef|let)\b/;

    const currentScriptEl = document.currentScript;
    const nodeStates = new WeakMap();
    let katexPromise = null;
    let mathJaxPromise = null;
    let mathJaxQueue = Promise.resolve();
    let renderSeq = 0;

    function resolveSameOriginUrl(rawUrl) {
        if (typeof rawUrl !== "string" || !rawUrl.trim()) return null;
        try {
            const base = new URL(window.location.href);
            const resolved = new URL(rawUrl.trim(), base);
            if ((resolved.protocol !== "http:" && resolved.protocol !== "https:") || resolved.origin !== base.origin) return null;
            return resolved;
        } catch {
            return null;
        }
    }

    function resolveVendorAssets() {
        // 仅读取当前脚本 data-katex-url 或默认路径，避免误命中 Vditor 等其他脚本路径
        const rawUrl = currentScriptEl?.dataset?.katexUrl || currentScriptEl?.getAttribute?.("data-katex-url");
        const katexUrlObj = resolveSameOriginUrl(rawUrl) || resolveSameOriginUrl(DEFAULT_KATEX_URL);
        if (!katexUrlObj) return null;
        // 兼容 ManifestStaticFilesStorage（katex.min.<hash>.js）与静态前缀推导同源 vendor 目录
        const match =
            katexUrlObj.pathname.match(/^(.*\/vendor)\/katex(?:\/.*)?$/i) ||
            katexUrlObj.pathname.match(/^(.*)\/katex(?:\/[^/]*)?$/i);
        const vendorRoot = (match ? match[1] : "/static/vendor").replace(/\/+$/, "");
        const mathjaxBase = `${katexUrlObj.origin}${vendorRoot}/mathjax`;
        const mathjaxNewcmBase = `${katexUrlObj.origin}${vendorRoot}/mathjax-newcm`;
        return { katexUrl: katexUrlObj.href, mathjaxBase, mathjaxStartupUrl: `${mathjaxBase}/startup.js`, mathjaxNewcmBase };
    }

    function loadScript(src, id) {
        return new Promise((resolve, reject) => {
            const script = document.createElement("script");
            if (id) script.id = id;
            script.src = src;
            script.async = true;
            script.onload = () => resolve(script);
            script.onerror = () => {
                script.remove();
                reject(new Error(`Script load failed: ${src}`));
            };
            document.head.appendChild(script);
        });
    }

    function loadKatex() {
        if (typeof window.katex?.render === "function") return Promise.resolve(window.katex);
        if (katexPromise) return katexPromise;
        const assets = resolveVendorAssets();
        if (!assets) return Promise.reject(new Error("Same-origin KaTeX URL unavailable"));
        katexPromise = loadScript(assets.katexUrl)
            .then(() => {
                if (typeof window.katex?.render !== "function") throw new Error("KaTeX render API unavailable");
                return window.katex;
            })
            .catch((err) => {
                katexPromise = null;
                throw err;
            });
        return katexPromise;
    }

    function ensureMathJaxStylesheet(mj) {
        if (typeof mj?.svgStylesheet !== "function" || document.getElementById(MATHJAX_STYLESHEET_ID)) return;
        const sheet = mj.svgStylesheet();
        if (sheet) document.head.appendChild(sheet);
    }

    function loadMathJax() {
        if (mathJaxPromise) return mathJaxPromise;
        // 拒绝复用未知外部 window.MathJax，防止外部不安全配置被静默信任
        if (window.MathJax !== undefined) {
            return Promise.reject(Object.assign(new Error("Untrusted existing window.MathJax instance"), { isMathJaxLoadError: true }));
        }
        const assets = resolveVendorAssets();
        if (!assets) {
            return Promise.reject(Object.assign(new Error("Same-origin MathJax URL unavailable"), { isMathJaxLoadError: true }));
        }
        const ownConfig = {
            loader: {
                paths: { mathjax: assets.mathjaxBase, "mathjax-newcm": assets.mathjaxNewcmBase, fonts: assets.mathjaxNewcmBase },
                load: ["input/tex-base", "output/svg", "[tex]/ams", "ui/safe", "[tex]/bbox"]
            },
            tex: { packages: ["base", "ams", "bbox"], maxBuffer: 5120 },
            svg: { fontPath: "[mathjax-newcm]", fontCache: "local" },
            options: { safeOptions: { allow: { URLs: "none", classes: "none", cssIDs: "none", styles: "none" } } },
            startup: { typeset: false }
        };
        window.MathJax = ownConfig;
        mathJaxPromise = loadScript(assets.mathjaxStartupUrl, MATHJAX_SCRIPT_ID)
            .then(async () => {
                if (!window.MathJax?.startup?.promise) throw new Error("MathJax startup unavailable");
                await window.MathJax.startup.promise;
                if (typeof window.MathJax?.tex2svgPromise !== "function") throw new Error("MathJax.tex2svgPromise unavailable");
                // 样式附加失败不应让已成功初始化的引擎永久不可用。
                try { ensureMathJaxStylesheet(window.MathJax); }
                catch { console.warn("MathJax SVG stylesheet unavailable"); }
                return window.MathJax;
            })
            .catch((cause) => {
                mathJaxPromise = null;
                document.getElementById(MATHJAX_SCRIPT_ID)?.remove();
                if (window.MathJax === ownConfig || (window.MathJax && typeof window.MathJax.tex2svgPromise !== "function")) {
                    window.MathJax = undefined;
                }
                throw Object.assign(new Error("Local MathJax load failed", { cause }), { isMathJaxLoadError: true });
            });
        return mathJaxPromise;
    }

    function renderWithMathJax(tex, display, isCurrent) {
        const task = mathJaxQueue.then(async () => {
            if (!isCurrent()) return null;
            if (DISALLOWED_MJ_MACRO_RE.test(tex)) throw new Error("Macro definitions are disabled in MathJax fallback");
            const mj = await loadMathJax();
            if (!isCurrent()) return null;
            mj.texReset?.(0);
            try {
                const svgNode = await mj.tex2svgPromise(tex, { display });
                const merror =
                    svgNode?.querySelector('[data-mml-node="merror"], merror, mjx-merror, [data-mjx-error]') ||
                    (svgNode?.getAttribute("data-mml-node") === "merror" || svgNode?.getAttribute("data-mjx-error") ? svgNode : null);
                if (merror) throw new Error((merror.getAttribute("data-mjx-error") || merror.textContent || "MathJax parse error").trim());
                if (!svgNode || (svgNode.tagName !== "SVG" && !svgNode.querySelector("svg"))) throw new Error("Empty MathJax SVG");
                return svgNode;
            } finally {
                mj.texReset?.(0);
            }
        });
        mathJaxQueue = task.catch(() => {});
        return task;
    }

    function extractTex(node) {
        const attr = node.getAttribute("data-tex")?.trim();
        if (attr) return attr;
        return (node.textContent || "").trim()
            .replace(/^\$\$|\$\$$/g, "").replace(/^\\\[|\\\]$/g, "")
            .replace(/^\$|\$$/g, "").replace(/^\\\(|\\\)$/g, "").trim();
    }

    function isDisplayNode(node) {
        return node.classList.contains("cb-math-block") || node.classList.contains("cb-math-display") ||
            node.getAttribute("data-cb-math") === "display" || node.getAttribute("data-cb-math") === "block";
    }

    function isItemCurrent(item) {
        const state = nodeStates.get(item.node);
        if (!state || state.token !== item.token) return false;
        if (item.wasConnected && !item.node.isConnected) return false;
        if (item.rootIsElement && !item.root.contains(item.node)) return false;
        const attr = item.node.getAttribute("data-tex");
        return attr?.trim() ? attr.trim() === item.tex : item.node.textContent === (item.postKatexText ?? item.initialText);
    }

    function finishItem(item, status, engine, markRendered) {
        markRendered ? item.node.setAttribute("data-math-rendered", "true") : item.node.removeAttribute("data-math-rendered");
        item.node.setAttribute("data-math-engine", engine);
        item.node.removeAttribute("data-math-state");
        nodeStates.set(item.node, { token: item.token, status, engine, tex: item.tex, display: item.isDisplay, promise: null });
    }

    function showSource(node, tex) {
        const code = document.createElement("code");
        code.className = "cb-math-source-fallback";
        code.textContent = tex;
        node.replaceChildren(code);
    }

    async function renderAllMath(root = document) {
        const container = root || document;
        const nodes = new Set(container.matches?.(".cb-math") ? [container] : []);
        for (const el of container.querySelectorAll(".cb-math")) nodes.add(el);
        if (nodes.size === 0) return;

        const rootIsElement = Boolean(root && root !== document && typeof root.contains === "function");
        const pendingPromises = [];
        const workItems = [];

        for (const node of nodes) {
            const tex = extractTex(node);
            if (!tex) continue;
            const isDisplay = isDisplayNode(node);
            const prev = nodeStates.get(node);
            if (node.getAttribute("data-math-rendered") === "true" && (!prev || (prev.tex === tex && prev.display === isDisplay))) continue;
            if (prev?.status === "pending" && prev.tex === tex && prev.display === isDisplay) {
                if (prev.promise) pendingPromises.push(prev.promise);
                continue;
            }
            let resolveItem;
            const promise = new Promise((r) => { resolveItem = r; });
            const token = ++renderSeq;
            const item = {
                node, tex, isDisplay, token, root: container, rootIsElement,
                wasConnected: Boolean(node.isConnected), initialText: node.textContent,
                resolve() {
                    // 被移走或改写的节点若稍后恢复，下一次扫描必须能重新渲染。
                    const state = nodeStates.get(node);
                    if (state?.token === token && state.status === "pending") {
                        nodeStates.delete(node);
                        node.removeAttribute("data-math-state");
                    }
                    resolveItem();
                }
            };
            nodeStates.set(node, { token, status: "pending", engine: null, tex, display: isDisplay, promise });
            node.setAttribute("data-math-state", "pending");
            workItems.push(item);
            pendingPromises.push(promise);
        }

        if (workItems.length === 0) {
            await Promise.all(pendingPromises);
            return;
        }

        let katex;
        try {
            katex = await loadKatex();
        } catch (err) {
            console.error("Failed to render math:", err);
            for (const item of workItems) {
                if (isItemCurrent(item)) { showSource(item.node, item.tex); finishItem(item, "failed", "source", false); }
                item.resolve();
            }
            await Promise.all(pendingPromises);
            return;
        }

        const fallbackItems = [];
        for (const item of workItems) {
            if (!isItemCurrent(item)) { item.resolve(); continue; }
            try {
                katex.render(item.tex, item.node, { displayMode: item.isDisplay, throwOnError: true, strict: "ignore", trust: false, macros: {} });
                finishItem(item, "done", "katex", true);
                item.resolve();
            } catch {
                item.postKatexText = item.node.textContent;
                item.node.removeAttribute("data-math-rendered");
                item.node.setAttribute("data-math-state", "fallback-pending");
                fallbackItems.push(item);
            }
        }

        let batchMjLoadFailed = false;
        for (const item of fallbackItems) {
            if (batchMjLoadFailed) {
                if (isItemCurrent(item)) { showSource(item.node, item.tex); finishItem(item, "failed", "source", false); }
                item.resolve();
                continue;
            }
            try {
                const svgNode = await renderWithMathJax(item.tex, item.isDisplay, () => isItemCurrent(item));
                if (svgNode && isItemCurrent(item)) { item.node.replaceChildren(svgNode); finishItem(item, "done", "mathjax", true); }
            } catch (mjErr) {
                if (mjErr?.isMathJaxLoadError) batchMjLoadFailed = true;
                if (isItemCurrent(item)) {
                    showSource(item.node, item.tex);
                    finishItem(item, mjErr?.isMathJaxLoadError ? "failed" : "done", "source", !mjErr?.isMathJaxLoadError);
                }
            } finally {
                item.resolve();
            }
        }

        await Promise.all(pendingPromises);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", () => renderAllMath(document), { once: true });
    } else {
        renderAllMath(document);
    }

    window.renderContentMath = renderAllMath;
})();
