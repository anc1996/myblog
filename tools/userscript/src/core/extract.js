// 三层抗改版正文提取引擎 + DOM 安全清洗 + Turndown Markdown 转换
// 依赖由构建脚本前置注入的 SITE_RULES_CONFIG、TurndownService、turndownPluginGfm

// 统一受保护内容标签集合：用于空节点判定、装饰分隔行排除、免责声明上浮保护与空链接/图注清理，
// 避免各清洗步骤对媒体、代码或嵌入元素的口径不一致导致误删。
const PROTECTED_CONTENT_TAGS = new Set([
    'IMG', 'VIDEO', 'AUDIO', 'SVG', 'IFRAME', 'TABLE', 'PRE', 'CODE', 'CANVAS', 'OBJECT', 'EMBED',
]);
const PROTECTED_CONTENT_SELECTOR = 'img, video, audio, svg, iframe, table, pre, code, canvas, object, embed';

function _hasProtectedContent(node) {
    if (!node || node.nodeType !== 1) return false;
    if (PROTECTED_CONTENT_TAGS.has(String(node.nodeName || '').toUpperCase())) return true;
    return Boolean(node.querySelector && node.querySelector(PROTECTED_CONTENT_SELECTOR));
}

function _hostMatchesSuffix(currentHost, suffix) {
    const h = String(currentHost || '').toLowerCase().split(':')[0];
    const s = String(suffix || '').toLowerCase().split(':')[0];
    return Boolean(h && s && (h === s || h.endsWith(`.${s}`)));
}

function findMatchingSiteRules(currentHost) {
    const sites = (SITE_RULES_CONFIG && Array.isArray(SITE_RULES_CONFIG.sites)) ? SITE_RULES_CONFIG.sites : [];
    return sites.filter((site) => (site.hosts || []).some((h) => _hostMatchesSuffix(currentHost, h)));
}

function _cleanTitleText(rawTitle, cutStr) {
    const text = String(rawTitle || '').replace(/\s+/g, ' ').trim();
    if (!text) return '';
    if (cutStr && text.includes(cutStr)) {
        const head = text.split(cutStr)[0].trim();
        if (head) return head;
    }
    return text;
}

function _extractDateIso(doc, dateSelectors) {
    const candidates = [];
    for (const sel of (dateSelectors || [])) {
        try {
            doc.querySelectorAll(sel).forEach((el) => {
                if (el && el.textContent && el.textContent.trim()) {
                    candidates.push(el.textContent.trim());
                }
            });
        } catch (_err) { /* ignore invalid selector */ }
    }
    const metaDate = doc.querySelector('meta[property="article:published_time"], meta[name="publishdate"], meta[name="pubdate"]');
    if (metaDate && metaDate.content) candidates.push(metaDate.content.trim());
    const timeEl = doc.querySelector('time[datetime]');
    if (timeEl && timeEl.getAttribute('datetime')) candidates.push(timeEl.getAttribute('datetime').trim());

    for (const raw of candidates) {
        const m = raw.match(/(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})/);
        if (m) {
            const y = m[1];
            const mo = m[2].padStart(2, '0');
            const d = m[3].padStart(2, '0');
            return `${y}-${mo}-${d}`;
        }
    }
    return '';
}

function findLargestTextBlock(doc) {
    const candidates = [...doc.querySelectorAll('article, main, section, div')];
    let bestEl = null;
    let bestScore = 0;
    for (const el of candidates) {
        if (el.id === 'myblog-userscript-host') continue;
        const tag = el.tagName.toLowerCase();
        const text = (el.textContent || '').replace(/\s+/g, ' ').trim();
        if (text.length < 80) continue;
        const pCount = el.querySelectorAll('p').length;
        const linkLen = [...el.querySelectorAll('a')].reduce((acc, a) => acc + (a.textContent || '').trim().length, 0);
        const linkRatio = linkLen / Math.max(text.length, 1);
        if (linkRatio > 0.65) continue;
        // 偏好 <article>/<main> 与段落丰富的叶级容器，抑制直接选中整个 wrapper
        const bonus = (tag === 'article' || tag === 'main') ? 1.35 : 1.0;
        const score = (text.length * (1 - linkRatio) + pCount * 40) * bonus / (1 + Math.max(0, el.querySelectorAll('article, main').length));
        if (score > bestScore) {
            bestScore = score;
            bestEl = el;
        }
    }
    return bestEl;
}

function resolveArticleTarget(options = {}) {
    const doc = options.doc || document;
    const currentHost = options.host || (typeof location !== 'undefined' ? location.host : '');
    const sourceUrl = options.sourceUrl || (typeof location !== 'undefined' ? location.href : 'https://example.invalid/');
    const customSelector = String(options.customSelector || '').trim();
    const useSelection = Boolean(options.useSelection);
    const forceFallback = Boolean(options.forceFallback);

    const siteMatches = findMatchingSiteRules(currentHost);
    const firstSite = siteMatches[0] || null;

    // 应急模式 1：用户选中文本
    if (useSelection && typeof window !== 'undefined' && window.getSelection) {
        const sel = window.getSelection();
        if (sel && sel.rangeCount > 0 && !sel.isCollapsed) {
            const frag = sel.getRangeAt(0).cloneContents();
            const box = doc.createElement('div');
            box.appendChild(frag);
            if ((box.textContent || '').trim().length > 0) {
                const rawTitle = _cleanTitleText(doc.title, firstSite?.variants?.[0]?.cutTitle || '');
                return {
                    title: rawTitle || '网页摘录文章',
                    element: box,
                    sourceUrl,
                    authoredOn: _extractDateIso(doc, []),
                    matchedRuleId: firstSite ? firstSite.id : 'selection',
                    matchedVariant: '当前鼠标选中文本',
                    matchedSelector: ':selection',
                    siteRule: firstSite,
                };
            }
        }
        throw new Error('当前未选中任何网页文字，请先在原页面拖选正文后再点「用当前选中文本」。');
    }

    // 应急模式 2：临时 CSS 选择器覆盖
    if (customSelector) {
        let el = null;
        try {
            el = doc.querySelector(customSelector);
        } catch (_err) {
            throw new Error(`CSS 选择器语法无效：${customSelector}`);
        }
        if (!el) throw new Error(`当前页面未找到匹配选择器「${customSelector}」的元素。`);
        const v0 = firstSite?.variants?.[0] || {};
        const titleEl = (v0.titleSelectors || ['h1']).map((s) => doc.querySelector(s)).find(Boolean);
        const title = _cleanTitleText(titleEl?.textContent || doc.title, v0.cutTitle || '');
        return {
            title: title || '未命名网页文章',
            element: el,
            sourceUrl,
            authoredOn: _extractDateIso(doc, v0.dateSelectors || []),
            matchedRuleId: firstSite ? firstSite.id : 'custom_selector',
            matchedVariant: '临时选择器热修',
            matchedSelector: customSelector,
            siteRule: firstSite,
        };
    }

    // 第 1 层：声明式站点规则 + 多版式套件成套联动探测
    if (!forceFallback && siteMatches.length > 0) {
        const candidateVariants = [];
        for (const site of siteMatches) {
            for (const v of (site.variants || [])) {
                candidateVariants.push({ site, variant: v });
            }
        }
        // 第一轮：严格有效正文检测（> 20 字）
        for (const { site, variant } of candidateVariants) {
            for (const sel of (variant.contentSelectors || [])) {
                const el = doc.querySelector(sel);
                if (!el) continue;
                if ((el.textContent || '').trim().length > 20) {
                    const titleEl = (variant.titleSelectors || ['h1']).map((s) => doc.querySelector(s)).find(Boolean);
                    const title = _cleanTitleText(titleEl?.textContent || doc.title, variant.cutTitle || '');
                    return {
                        title: title || _cleanTitleText(doc.title, '') || '未命名网页文章',
                        element: el,
                        sourceUrl,
                        authoredOn: _extractDateIso(doc, variant.dateSelectors || []),
                        matchedRuleId: site.id,
                        matchedVariant: variant.name || site.name,
                        matchedSelector: sel,
                        siteRule: site,
                    };
                }
            }
        }
        // 第二轮：宽松节点命中
        for (const { site, variant } of candidateVariants) {
            for (const sel of (variant.contentSelectors || [])) {
                const el = doc.querySelector(sel);
                if (el) {
                    const titleEl = (variant.titleSelectors || ['h1']).map((s) => doc.querySelector(s)).find(Boolean);
                    const title = _cleanTitleText(titleEl?.textContent || doc.title, variant.cutTitle || '');
                    return {
                        title: title || _cleanTitleText(doc.title, '') || '未命名网页文章',
                        element: el,
                        sourceUrl,
                        authoredOn: _extractDateIso(doc, variant.dateSelectors || []),
                        matchedRuleId: site.id,
                        matchedVariant: `${variant.name || site.name}（弱命中）`,
                        matchedSelector: sel,
                        siteRule: site,
                    };
                }
            }
        }
    }

    // 第 2 层：最大文本块启发式兜底
    const fallbackEl = findLargestTextBlock(doc);
    if (!fallbackEl) {
        throw new Error('未找到正文容器，请点击右上角「调整抓取」手动输入 CSS 选择器或拖选文本。');
    }
    const h1 = doc.querySelector('h1');
    const fallbackTitle = _cleanTitleText(h1?.textContent || doc.title, '');
    return {
        title: fallbackTitle || '未命名网页文章',
        element: fallbackEl,
        sourceUrl,
        authoredOn: _extractDateIso(doc, []),
        matchedRuleId: firstSite ? firstSite.id : 'heuristic',
        matchedVariant: '最大文本块启发式兜底',
        matchedSelector: fallbackEl.id ? `#${fallbackEl.id}` : fallbackEl.tagName.toLowerCase(),
        siteRule: firstSite,
    };
}

function _guessImageExtFromUrl(urlStr) {
    try {
        const u = new URL(urlStr);
        const m = u.pathname.toLowerCase().match(/\.(png|jpe?g|gif|webp|bmp|avif)(?:$|\?)/);
        if (m) return m[1] === 'jpeg' ? 'jpg' : m[1];
        const fmt = (u.searchParams.get('wx_fmt') || u.searchParams.get('format') || '').toLowerCase();
        if (['png', 'jpg', 'jpeg', 'gif', 'webp'].includes(fmt)) return fmt === 'jpeg' ? 'jpg' : fmt;
    } catch (_err) { /* ignore */ }
    return 'png';
}

function _extractImageUrl(imgNode, imageAttrs, sourceUrl) {
    for (const attr of imageAttrs) {
        const val = imgNode.getAttribute(attr);
        if (val && val.trim()) {
            const trimmed = val.trim();
            if (trimmed.startsWith('data:image/svg+xml')) continue;
            try {
                const abs = new URL(trimmed, sourceUrl).href;
                if (abs.startsWith('http://') || abs.startsWith('https://')) return abs;
            } catch (_err) { /* continue */ }
        }
    }
    const srcset = imgNode.getAttribute('srcset');
    if (srcset) {
        const first = srcset.split(',')[0].trim().split(/\s+/)[0];
        if (first) {
            try {
                const abs = new URL(first, sourceUrl).href;
                if (abs.startsWith('http://') || abs.startsWith('https://')) return abs;
            } catch (_err) { /* ignore */ }
        }
    }
    return '';
}

function _sanitizeComplexHtmlTable(tableNode) {
    // 保留合法表格标签与合并单元格属性，彻底清除宿主脚本、事件属性与内联 style
    const allowedTags = new Set(['TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TR', 'TH', 'TD', 'CAPTION']);
    const allowedAttrs = {
        TH: new Set(['rowspan', 'colspan', 'align', 'scope']),
        TD: new Set(['rowspan', 'colspan', 'align']),
    };
    const clone = tableNode.cloneNode(true);
    // 先清理根 <table> 自身的所有非白名单属性（如 onclick/style/class）
    for (const attr of [...clone.attributes]) {
        clone.removeAttribute(attr.name);
    }
    const walk = (node) => {
        const children = [...node.childNodes];
        for (const child of children) {
            if (child.nodeType === 1) {
                const tag = child.tagName.toUpperCase();
                if (!allowedTags.has(tag)) {
                    // 将单元格内非表格装饰标签压平保留文本与换行
                    if (tag === 'BR') continue;
                    if (tag === 'CODE') {
                        const txt = child.ownerDocument.createTextNode(`\`${child.textContent || ''}\``);
                        child.replaceWith(txt);
                        continue;
                    }
                    walk(child);
                    while (child.firstChild) node.insertBefore(child.firstChild, child);
                    child.remove();
                    continue;
                }
                const keepSet = allowedAttrs[tag] || new Set();
                for (const attr of [...child.attributes]) {
                    if (!keepSet.has(attr.name.toLowerCase())) {
                        child.removeAttribute(attr.name);
                    }
                }
                walk(child);
            }
        }
    };
    walk(clone);
    return clone.outerHTML.replace(/\s*\n\s*/g, '');
}

function _isComplexTable(tableNode) {
    if (!tableNode || tableNode.nodeName !== 'TABLE') return false;
    if (tableNode.querySelector('[rowspan], [colspan]')) return true;
    const firstRow = tableNode.rows && tableNode.rows[0];
    if (!firstRow) return true;
    const hasHeader = firstRow.parentNode?.nodeName === 'THEAD'
        || [...firstRow.cells].every((c) => c.nodeName === 'TH');
    return !hasHeader;
}

function _recoverMathExpressions(clone) {
    const doc = clone.ownerDocument;
    const makePlaceholder = (tex, isBlock) => {
        const el = doc.createElement(isBlock ? 'div' : 'span');
        el.setAttribute(isBlock ? 'data-mb-math-block' : 'data-mb-math-inline', tex);
        // Turndown 会跳过空内容元素，写入文本确保必定命中 myblogMathInline / myblogMathBlock 规则
        el.textContent = tex;
        return el;
    };
    // 1. 知乎公式节点 span.ztext-math[data-tex] / img[eeimg][alt]
    clone.querySelectorAll('span.ztext-math[data-tex]').forEach((node) => {
        const tex = (node.getAttribute('data-tex') || '').trim();
        if (!tex) return;
        const isBlock = node.classList.contains('ztext-math-block') || node.parentElement?.classList?.contains('ztext-math-block');
        node.replaceWith(makePlaceholder(tex, isBlock));
    });
    clone.querySelectorAll('img[eeimg][alt]').forEach((node) => {
        const tex = (node.getAttribute('alt') || '').trim();
        if (!tex) return;
        const isBlock = node.getAttribute('eeimg') === '2';
        node.replaceWith(makePlaceholder(tex, isBlock));
    });
    // 2. KaTeX / MathJax annotation[encoding="application/x-tex"]
    clone.querySelectorAll('.katex-display, .katex, mjx-container').forEach((node) => {
        const ann = node.querySelector('annotation[encoding="application/x-tex"]');
        if (!ann || !ann.textContent) return;
        const tex = ann.textContent.trim();
        if (!tex) return;
        const isBlock = node.classList.contains('katex-display') || node.getAttribute('display') === 'true';
        node.replaceWith(makePlaceholder(tex, isBlock));
    });
}

function _trimFooterByPatterns(clone, patterns, options = {}) {
    if (!Array.isArray(patterns) || !patterns.length) return 0;
    const trimSignatureDividers = Boolean(options && options.trimSignatureDividers);
    const regexes = [];
    for (const raw of patterns) {
        if (typeof raw !== 'string' || !raw.trim()) continue;
        try {
            regexes.push(new RegExp(raw, 'i'));
        } catch (_err) { /* ignore invalid rule pattern */ }
    }
    if (!regexes.length) return 0;

    const norm = (node) => {
        if (!node) return '';
        const raw = node.nodeType === 3 ? node.nodeValue : node.textContent;
        return String(raw || '').replace(/[\u200B\uFEFF]+/g, '').replace(/\s+/g, ' ').trim();
    };
    const isEmptyNode = (node) => {
        if (!node) return true;
        if (node.nodeType === 3) return !norm(node);
        if (node.nodeType !== 1) return true;
        const tag = String(node.nodeName || '').toUpperCase();
        if (tag === 'HR') return false;
        if (_hasProtectedContent(node)) return false;
        if (node.querySelector && node.querySelector('hr')) return false;
        return !norm(node);
    };
    const isDividerNode = (node) => {
        if (!node || node.nodeType !== 1) return false;
        const tag = String(node.nodeName || '').toUpperCase();
        if (tag === 'HR') return true;
        if (_hasProtectedContent(node)) return false;
        const t = norm(node);
        if (!t) {
            return Boolean(node.querySelector && node.querySelector('hr'));
        }
        const compact = t.replace(/[\s\u200B\uFEFF]+/g, '');
        return /^([-—─_=*·])\1{2,}$/u.test(compact);
    };
    const hasProtectedNodeOutside = (container, excludedSubtree) => {
        const walk = (node) => {
            for (const child of (node.childNodes || [])) {
                if (child === excludedSubtree) continue;
                if (child.nodeType !== 1) continue;
                if (PROTECTED_CONTENT_TAGS.has(String(child.nodeName || '').toUpperCase())) {
                    return true;
                }
                if (walk(child)) return true;
            }
            return false;
        };
        return walk(container);
    };

    // 仅识别独立短署名行（文 /、作者：、记者：、编辑：、责任编辑：、排版：、版式：、审核：、终审：、总监：等），
    // 避免误跨正文短句、标题或媒体容器。
    const SIGNATURE_LINE_RE = /^(?:(?:文\s*[/／]\s*图|图\s*[/／]\s*文|文|图)\s*[:：/／|｜]|(?:文字|图片|摄影|摄像|视频|采写|撰文|撰稿|作者|记者|通讯员|编辑|责编|责任编辑|执行编辑|值班编辑|美编|排版|版式|校对|审校|审核|初审|复审|终审|编审|总监|监制|签发|统筹|策划|来源|供稿)\s*(?:[:：/／|｜]|\s+))\S/u;
    const stripOuterParens = (text) => text.replace(/^[（(]\s*/, '').replace(/\s*[）)]$/, '').trim();
    const extractLogicalLines = (node) => {
        const lines = [''];
        const walk = (cur) => {
            if (!cur) return;
            if (cur.nodeType === 3) {
                lines[lines.length - 1] += String(cur.nodeValue || '');
                return;
            }
            if (cur.nodeType !== 1) return;
            if (String(cur.nodeName || '').toUpperCase() === 'BR') {
                lines.push('');
                return;
            }
            for (const child of (cur.childNodes || [])) {
                walk(child);
            }
        };
        walk(node);
        return lines
            .map((line) => line.replace(/[\u200B\uFEFF]+/g, '').replace(/\s+/g, ' ').trim())
            .filter(Boolean);
    };
    const isSignatureNode = (node) => {
        if (!node || (node.nodeType !== 1 && node.nodeType !== 3)) return false;
        if (node.nodeType === 1) {
            const tag = String(node.nodeName || '').toUpperCase();
            if (/^H[1-6]$/.test(tag)) return false;
            if (_hasProtectedContent(node)) return false;
        }
        const lines = node.nodeType === 3 ? [norm(node)].filter(Boolean) : extractLogicalLines(node);
        if (!lines.length || lines.length > 6) return false;
        return lines.every((line) => {
            if (line.length > 60 || /[。！？；]/.test(line)) return false;
            return SIGNATURE_LINE_RE.test(stripOuterParens(line));
        });
    };

    const DESCEND_CONTAINER_TAGS = new Set(['SECTION', 'DIV', 'ARTICLE', 'MAIN']);
    const WRAPPER_CONTAINER_TAGS = new Set(['SECTION', 'DIV']);
    const BLOCK_CHILD_SELECTOR = 'p, div, section, article, main, hr, h1, h2, h3, h4, h5, h6, ul, ol, blockquote, table, pre, figure';
    const shouldDescendContainer = (node) => {
        if (!node || node.nodeType !== 1) return false;
        const tag = String(node.nodeName || '').toUpperCase();
        if (!DESCEND_CONTAINER_TAGS.has(tag)) return false;
        if (isEmptyNode(node) || isDividerNode(node)) return false;
        return Boolean(node.querySelector && node.querySelector(BLOCK_CHILD_SELECTOR));
    };
    const findPrevCandidate = (fromNode, root) => {
        let cur = fromNode;
        while (cur && cur !== root) {
            let prev = cur.previousSibling;
            while (prev) {
                if (prev.nodeType === 3 && !norm(prev)) {
                    prev = prev.previousSibling;
                    continue;
                }
                if (prev.nodeType !== 1 && prev.nodeType !== 3) {
                    prev = prev.previousSibling;
                    continue;
                }
                if (prev.nodeType === 1 && shouldDescendContainer(prev)) {
                    cur = prev;
                    prev = cur.lastChild;
                    continue;
                }
                return prev;
            }
            cur = cur.parentNode;
        }
        return null;
    };

    // 从文末向前查找命中的短声明节点，避免误伤包裹整篇文章的大容器
    const allEls = [...clone.querySelectorAll('*')];
    let hit = null;
    for (let i = allEls.length - 1; i >= 0; i -= 1) {
        const el = allEls[i];
        const txt = norm(el);
        if (!txt || txt.length > 120) continue;
        if (regexes.some((re) => re.test(txt))) {
            hit = el;
            break;
        }
    }
    if (!hit) return 0;

    // 仅当父容器文本与命中节点严格一致且不包含 cutoff 之外的媒体/代码块时才上浮，
    // 防止短容器上浮误吞前置图片、表格或结语段落。
    const hitText = norm(hit);
    let cutoff = hit;
    while (cutoff.parentNode && cutoff.parentNode !== clone) {
        const p = cutoff.parentNode;
        if (p.nodeType !== 1) break;
        if (norm(p) !== hitText) break;
        if (hasProtectedNodeOutside(p, cutoff)) break;
        cutoff = p;
    }

    // 文末位置守卫：统计 cutoff 之后（含祖先层后续兄弟）的可见纯文本总量。
    // 若命中位置后仍跟着大量正文（> 200 字，或 > 80 字且占全文 > 20%），
    // 视为正文中段引用了该声明，直接放弃裁剪以避免误截后半篇。
    const totalTextLen = norm(clone).length;
    let afterTextLen = 0;
    let anc = cutoff;
    while (anc && anc !== clone) {
        let sib = anc.nextSibling;
        while (sib) {
            afterTextLen += norm(sib).length;
            sib = sib.nextSibling;
        }
        anc = anc.parentNode;
    }
    if (afterTextLen > 200 || (afterTextLen > 80 && afterTextLen / Math.max(totalTextLen, 1) > 0.2)) {
        return 0;
    }

    let removed = 0;
    const touchedParents = new Set();

    if (trimSignatureDividers) {
        // 仅在站点显式启用且文末免责声明已定位时，从 cutoff 向前做有界扫描（最多 12 个节点）：
        // 跨过独立短署名行，清理署名区前后/之间的纯装饰分隔行与紧邻冗余空白节点，绝对保留署名行与正文。
        const MAX_SIGNATURE_SCAN_STEPS = 12;
        const pendingEmpty = [];
        let justRemovedDivider = false;
        let steps = 0;
        let candidate = findPrevCandidate(cutoff, clone);
        while (candidate && steps < MAX_SIGNATURE_SCAN_STEPS) {
            steps += 1;
            const nextCandidate = findPrevCandidate(candidate, clone);
            if (isDividerNode(candidate)) {
                if (candidate.parentNode && candidate.parentNode !== clone) {
                    touchedParents.add(candidate.parentNode);
                }
                candidate.remove();
                removed += 1;
                for (const emp of pendingEmpty) {
                    if (emp.parentNode && emp.parentNode !== clone) {
                        touchedParents.add(emp.parentNode);
                    }
                    emp.remove();
                    removed += 1;
                }
                pendingEmpty.length = 0;
                justRemovedDivider = true;
                candidate = nextCandidate;
                continue;
            }
            if (isEmptyNode(candidate)) {
                if (justRemovedDivider) {
                    if (candidate.parentNode && candidate.parentNode !== clone) {
                        touchedParents.add(candidate.parentNode);
                    }
                    candidate.remove();
                    removed += 1;
                } else {
                    pendingEmpty.push(candidate);
                }
                candidate = nextCandidate;
                continue;
            }
            if (isSignatureNode(candidate)) {
                // 保留署名行本身，不删除署名行与非分隔行之间的空白
                pendingEmpty.length = 0;
                justRemovedDivider = false;
                candidate = nextCandidate;
                continue;
            }
            break;
        }
    } else {
        // 默认保守模式：若声明紧邻前置分割线（<hr> 或纯装饰分隔行，中间仅隔空段落），一并移除
        const pendingEmpty = [];
        let prev = cutoff.previousSibling;
        while (prev) {
            if (isDividerNode(prev)) {
                const dividerToRemove = prev;
                prev = prev.previousSibling;
                dividerToRemove.remove();
                removed += 1;
                for (const emp of pendingEmpty) {
                    emp.remove();
                    removed += 1;
                }
                break;
            }
            if (isEmptyNode(prev)) {
                pendingEmpty.push(prev);
                prev = prev.previousSibling;
                continue;
            }
            break;
        }
    }

    if (trimSignatureDividers && cutoff.parentNode && cutoff.parentNode !== clone) {
        touchedParents.add(cutoff.parentNode);
    }

    // 删除声明块及其后全部兄弟节点（如公众号版权图、引导关注 GIF、隐藏样式节点等）
    let cur = cutoff;
    while (cur) {
        const next = cur.nextSibling;
        cur.remove();
        removed += 1;
        cur = next;
    }

    // 仅清理因移除分隔行或尾部声明而变成空的无内容包装容器，绝不删除含正文的父容器
    for (const parent of touchedParents) {
        let p = parent;
        while (p && p !== clone && p.parentNode && p.nodeType === 1) {
            const tag = String(p.nodeName || '').toUpperCase();
            if (!WRAPPER_CONTAINER_TAGS.has(tag)) break;
            if (!isEmptyNode(p)) break;
            const nextP = p.parentNode;
            p.remove();
            p = nextP;
        }
    }
    return removed;
}

function _removeImageAndCleanAncestors(imgNode, root) {
    const normText = (node) => {
        if (!node) return '';
        const raw = node.nodeType === 3 ? node.nodeValue : node.textContent;
        return String(raw || '').replace(/\s+/g, ' ').trim();
    };
    const hasNonFigcaptionContent = (node) => {
        for (const child of (node.childNodes || [])) {
            if (child.nodeType === 3) {
                if (String(child.nodeValue || '').trim()) return true;
            } else if (child.nodeType === 1) {
                const tag = String(child.nodeName || '').toUpperCase();
                if (tag === 'FIGCAPTION') continue;
                if (PROTECTED_CONTENT_TAGS.has(tag)) return true;
                if (hasNonFigcaptionContent(child)) return true;
            }
        }
        return false;
    };

    const startParent = imgNode.parentNode;
    imgNode.remove();

    // 沿父级链清理因去图产生的空 <a>（防止 Turndown 输出 [](url)）与仅剩 <figcaption> 的孤立 <figure>
    let cur = startParent;
    while (cur && cur !== root && cur.nodeType === 1) {
        const parent = cur.parentNode;
        const tag = String(cur.nodeName || '').toUpperCase();
        if (tag === 'A') {
            const hasProtectedContent = Boolean(cur.querySelector && cur.querySelector(PROTECTED_CONTENT_SELECTOR));
            if (!normText(cur) && !hasProtectedContent) {
                cur.remove();
            }
        } else if (tag === 'FIGURE') {
            if (!hasNonFigcaptionContent(cur)) {
                cur.remove();
            }
        }
        cur = parent;
    }
}

function convertTargetToMarkdown(articleTarget, options = {}) {
    const importRemoteImages = options.importRemoteImages !== false;
    const stripImages = options.stripImages === true;
    const maxImages = Number(options.maxImages || 50);
    const siteRule = articleTarget.siteRule || null;
    const imageAttrs = [
        ...(siteRule?.imageAttrs || []),
        ...(SITE_RULES_CONFIG?.default_image_attrs || ['data-original', 'data-actualsrc', 'data-src', 'data-lazy-src', 'src']),
    ];
    const removeSelectors = [
        ...(SITE_RULES_CONFIG?.default_remove_selectors || ['script', 'style', 'noscript', 'iframe', 'nav', 'footer', 'aside']),
        ...(siteRule?.removeSelectors || []),
    ];

    // 严格克隆清洗，绝不修改宿主网页原始 DOM
    const clone = articleTarget.element.cloneNode(true);
    for (const sel of removeSelectors) {
        try {
            clone.querySelectorAll(sel).forEach((n) => n.remove());
        } catch (_err) { /* ignore */ }
    }
    clone.querySelectorAll('picture source').forEach((s) => s.remove());

    // 裁剪站点规则声明的尾部版权/免责声明及其下方全部冗余图片与节点（用户手动划选文本时跳过自动裁剪）
    if (articleTarget.matchedSelector !== ':selection') {
        _trimFooterByPatterns(clone, siteRule?.cutoffFooterPatterns || [], {
            trimSignatureDividers: Boolean(siteRule?.trimSignatureDividers),
        });
    }

    // 公式提前还原为 TeX 文本，避免 Turndown 拆成乱码
    _recoverMathExpressions(clone);

    // 拆解人民网/政府网常见的单列图片排版布局表（如 table.pci_c），避免图片被当作复杂数据表剥离
    clone.querySelectorAll('table').forEach((tbl) => {
        if (!tbl.querySelector('img')) return;
        const hasComplexSpan = Boolean(tbl.querySelector('[rowspan], [colspan]'));
        const hasThead = Boolean(tbl.querySelector('thead, th'));
        const maxCols = Math.max(0, ...[...tbl.rows].map((r) => r.cells.length));
        if (tbl.classList.contains('pci_c') || (!hasComplexSpan && !hasThead && maxCols <= 1)) {
            const frag = clone.ownerDocument.createDocumentFragment();
            [...tbl.querySelectorAll('td')].forEach((td) => {
                const p = clone.ownerDocument.createElement('p');
                while (td.firstChild) p.appendChild(td.firstChild);
                frag.appendChild(p);
            });
            tbl.replaceWith(frag);
        }
    });

    // 扫描并标记图片（本地化转存上限 maxImages 张，超出部分优雅保留外链）
    const imageItems = [];
    const urlToKey = new Map();
    let overflowImages = 0;

    clone.querySelectorAll('img').forEach((img) => {
        const w = Number(img.getAttribute('width') || 0);
        const h = Number(img.getAttribute('height') || 0);
        if ((w === 1 && h === 1) || img.getAttribute('aria-hidden') === 'true') {
            _removeImageAndCleanAncestors(img, clone);
            return;
        }
        const absUrl = _extractImageUrl(img, imageAttrs, articleTarget.sourceUrl);
        if (!absUrl) {
            _removeImageAndCleanAncestors(img, clone);
            return;
        }
        if (importRemoteImages) {
            let assetKey = urlToKey.get(absUrl);
            if (!assetKey) {
                if (imageItems.length < maxImages) {
                    const ext = _guessImageExtFromUrl(absUrl);
                    assetKey = `images/web-${String(imageItems.length + 1).padStart(3, '0')}.${ext}`;
                    urlToKey.set(absUrl, assetKey);
                    imageItems.push({
                        asset_key: assetKey,
                        remote_url: absUrl,
                        filename: assetKey.split('/').pop(),
                        ext,
                    });
                } else {
                    overflowImages += 1;
                }
            }
            if (assetKey) {
                img.setAttribute('data-mb-target', assetKey);
                img.setAttribute('data-mb-remote', absUrl);
            } else {
                img.setAttribute('data-mb-target', absUrl);
            }
        } else if (stripImages) {
            // 未勾选「抓图转存到博客媒体库」且明确去图时，移除图片并清理空 <a> 与孤立 <figure>
            _removeImageAndCleanAncestors(img, clone);
            return;
        } else {
            // 不抓图转存但保留图片（如勾选抓图时的本地「下载 .md」）：保留原图片外链地址
            img.setAttribute('data-mb-target', absUrl);
        }
        img.removeAttribute('src');
        img.removeAttribute('srcset');
    });

    const service = new TurndownService({ headingStyle: 'atx', codeBlockStyle: 'fenced' });
    service.use(turndownPluginGfm.gfm);
    service.remove(['style', 'script', 'noscript']);

    // 数学公式直出规则：绕过 Turndown 文本转义，杜绝 \log / x_1 被二次转义成 \\log / x\_1
    service.addRule('myblogMathInline', {
        filter: (node) => node.nodeType === 1 && node.hasAttribute('data-mb-math-inline'),
        replacement: (_content, node) => `$${node.getAttribute('data-mb-math-inline') || ''}$`,
    });
    service.addRule('myblogMathBlock', {
        filter: (node) => node.nodeType === 1 && node.hasAttribute('data-mb-math-block'),
        replacement: (_content, node) => `\n\n$$\n${node.getAttribute('data-mb-math-block') || ''}\n$$\n\n`,
    });

    // 增强代码块语言识别（兼容 data-lang / language-xxx / lang-xxx）
    service.addRule('myblogFencedCode', {
        filter: (node) => node.nodeName === 'PRE' && node.querySelector('code'),
        replacement: (_content, node, opts) => {
            const codeEl = node.querySelector('code');
            const cls = `${node.className || ''} ${codeEl.className || ''}`;
            const m = cls.match(/(?:language-|lang-)([a-zA-Z0-9_+#-]+)/);
            const lang = (codeEl.getAttribute('data-lang') || node.getAttribute('data-lang') || (m ? m[1] : '') || '').toLowerCase();
            const rawCode = (codeEl.textContent || '').replace(/\r\n/g, '\n').replace(/\n$/, '');
            const fence = opts.fence || '```';
            return `\n\n${fence}${lang}\n${rawCode}\n${fence}\n\n`;
        },
    });

    // 复杂跨行/跨列或无表头表格保留清理后的原生 HTML <table>（myblog MarkdownBlock 原生渲染）
    service.addRule('myblogComplexTable', {
        filter: (node) => _isComplexTable(node),
        replacement: (_content, node) => `\n\n${_sanitizeComplexHtmlTable(node)}\n\n`,
    });

    // 图片规则：输出 asset_key 相对路径或外链，并保留 alt 与 title
    service.addRule('myblogImportImage', {
        filter: 'img',
        replacement: (_content, node) => {
            const target = node.getAttribute('data-mb-target') || '';
            if (!target) return '';
            const alt = String(node.getAttribute('alt') || '').replace(/[\r\n]+/g, ' ').replace(/[\[\]]/g, '\\$&').trim();
            const title = String(node.getAttribute('title') || '').replace(/[\r\n]+/g, ' ').replace(/"/g, '\\"').trim();
            return `![${alt}](${target}${title ? ` "${title}"` : ''})`;
        },
    });

    const bodyMd = service.turndown(clone).trim();
    if (!bodyMd) throw new Error('正文转换结果为空，请尝试「调整抓取」切换选择器。');

    const markdown = bodyMd;
    const firstPara = [...clone.querySelectorAll('p')].map((p) => (p.textContent || '').replace(/\s+/g, ' ').trim()).find((t) => t.length >= 15) || '';
    const metaDesc = (articleTarget.element.ownerDocument?.querySelector('meta[name="description"]')?.content || '').trim();
    const introGuess = String(metaDesc || firstPara || '').slice(0, 300);

    return {
        markdown,
        introGuess,
        images: imageItems,
        overflowImages,
        charCount: bodyMd.length,
    };
}

function revertFailedImagesInMarkdown(markdown, failedImageMap) {
    // 当单张防盗链图下载失败或超过单图大小上限时，把相对占位键安全回退为原始外链，不阻断整篇导入
    let out = String(markdown || '');
    for (const [assetKey, remoteUrl] of Object.entries(failedImageMap || {})) {
        if (!assetKey || !remoteUrl) continue;
        out = out.split(`](${assetKey})`).join(`](${remoteUrl})`);
        out = out.split(`](${assetKey} `).join(`](${remoteUrl} `);
    }
    return out;
}

function buildDiagnosticReport(articleTarget, doc = document) {
    const currentHost = typeof location !== 'undefined' ? location.host : '';
    const currentPath = typeof location !== 'undefined' ? location.pathname : '';
    const matchedSites = findMatchingSiteRules(currentHost);
    const selectorCounts = {};
    for (const s of matchedSites) {
        for (const v of (s.variants || [])) {
            for (const sel of (v.contentSelectors || [])) {
                try {
                    const el = doc.querySelector(sel);
                    selectorCounts[sel] = el ? (el.textContent || '').trim().length : 0;
                } catch (_err) {
                    selectorCounts[sel] = -1;
                }
            }
        }
    }
    const topContainers = [...doc.querySelectorAll('article, main, section, div')]
        .filter((el) => el.id !== 'myblog-userscript-host')
        .map((el) => ({
            tag: el.tagName.toLowerCase(),
            id: el.id || '',
            className: String(el.className || '').trim().slice(0, 80),
            textLength: (el.textContent || '').replace(/\s+/g, ' ').trim().length,
            imgCount: el.querySelectorAll('img').length,
        }))
        .filter((item) => item.textLength > 100)
        .sort((a, b) => b.textLength - a.textLength)
        .slice(0, 5);

    const imgAttrStats = {};
    if (articleTarget?.element) {
        const attrs = ['src', 'data-src', 'data-original', 'data-actualsrc', 'data-lazy-src', 'srcset'];
        for (const a of attrs) imgAttrStats[a] = 0;
        articleTarget.element.querySelectorAll('img').forEach((img) => {
            for (const a of attrs) {
                if (img.getAttribute(a)) imgAttrStats[a] += 1;
            }
        });
    }

    return {
        script_version: SITE_RULES_CONFIG?.version || '1.0.0',
        host: currentHost,
        path_prefix: currentPath.split('/').slice(0, 3).join('/'),
        matched_rule_id: articleTarget?.matchedRuleId || null,
        matched_variant: articleTarget?.matchedVariant || null,
        matched_selector: articleTarget?.matchedSelector || null,
        extracted_text_length: articleTarget?.element ? (articleTarget.element.textContent || '').trim().length : 0,
        selector_text_lengths: selectorCounts,
        top_containers: topContainers,
        image_attr_stats: imgAttrStats,
    };
}
