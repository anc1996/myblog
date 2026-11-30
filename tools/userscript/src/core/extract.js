// 三层抗改版正文提取引擎 + DOM 安全清洗 + Turndown Markdown 转换
// 依赖由构建脚本前置注入的 SITE_RULES_CONFIG、TurndownService、turndownPluginGfm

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

function convertTargetToMarkdown(articleTarget, options = {}) {
    const importRemoteImages = options.importRemoteImages !== false;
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
            img.remove();
            return;
        }
        const absUrl = _extractImageUrl(img, imageAttrs, articleTarget.sourceUrl);
        if (!absUrl) {
            img.remove();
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
        } else {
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
