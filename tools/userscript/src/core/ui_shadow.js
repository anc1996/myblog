// 闭模式 Shadow DOM 交互面板（完全隔离宿主 CSS 与恶意脚本，内置浅/深双套令牌与单色 SVG）

const STORAGE_KEY_CONFIG = 'myblog.webImporter.config.v1';
const STORAGE_KEY_HOTFIX = 'myblog.webImporter.hotfixSelectors.v1';
const AUTO_TPL_LABEL = '自动继承（按栏目 / 页面类型默认）';

const UI_ICONS = {
    upload: '<svg aria-hidden="true" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>',
    sparkle: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/></svg>',
    sliders: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>',
    sunMoon: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>',
    close: '<svg aria-hidden="true" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
    download: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
    external: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
    chevron: '<svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>',
    copy: '<svg aria-hidden="true" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
};

function _gmRead(key, fallback) {
    try {
        if (typeof GM_getValue === 'function') {
            const v = GM_getValue(key, fallback);
            return (v && typeof v === 'object') ? { ...fallback, ...v } : fallback;
        }
    } catch (_err) { /* ignore */ }
    return { ...fallback };
}

function _gmWrite(key, value) {
    try {
        if (typeof GM_setValue === 'function') GM_setValue(key, value);
    } catch (_err) { /* ignore */ }
}

function readStoredConfig() {
    return _gmRead(STORAGE_KEY_CONFIG, {
        siteUrl: '',
        token: '',
        rememberToken: false,
        importRemoteImages: true,
        allowNewTags: true,
        containersOnly: true,
        theme: '',
        lastTypeKey: '',
        lastParentsByType: {},
    });
}

function saveStoredConfig(cfg) {
    const safe = {
        siteUrl: String(cfg.siteUrl || '').trim(),
        rememberToken: Boolean(cfg.rememberToken),
        importRemoteImages: cfg.importRemoteImages !== false,
        allowNewTags: cfg.allowNewTags !== false,
        containersOnly: cfg.containersOnly !== false,
        theme: String(cfg.theme || ''),
        lastTypeKey: String(cfg.lastTypeKey || ''),
        lastParentsByType: (cfg.lastParentsByType && typeof cfg.lastParentsByType === 'object') ? cfg.lastParentsByType : {},
    };
    if (safe.rememberToken && cfg.token) {
        safe.token = String(cfg.token).trim();
    }
    _gmWrite(STORAGE_KEY_CONFIG, safe);
}

function readHotfixSelector(host) {
    const map = _gmRead(STORAGE_KEY_HOTFIX, {});
    return String(map[host] || '').trim();
}

function saveHotfixSelector(host, selector) {
    const map = _gmRead(STORAGE_KEY_HOTFIX, {});
    const clean = String(selector || '').trim();
    if (clean) map[host] = clean;
    else delete map[host];
    _gmWrite(STORAGE_KEY_HOTFIX, map);
}

function triggerMarkdownDownload(markdown, title) {
    const safeName = String(title || 'article').replace(/[\\/:*?"<>|]+/g, '_').slice(0, 80) || 'article';
    const blob = new Blob([markdown], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${safeName}.md`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
}

function buildConversionOptions(fetchImgEnabled, { forLocalDownload = false, maxImages } = {}) {
    const keepImages = Boolean(fetchImgEnabled);
    const opts = {
        importRemoteImages: forLocalDownload ? false : keepImages,
        stripImages: !keepImages,
    };
    if (maxImages !== undefined) {
        opts.maxImages = maxImages;
    }
    return opts;
}

function copyTextSafe(text) {
    if (typeof GM_setClipboard === 'function') {
        GM_setClipboard(text, 'text');
        return Promise.resolve();
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
        return navigator.clipboard.writeText(text);
    }
    return Promise.reject(new Error('浏览器不支持自动写入剪贴板'));
}

function _highlightHostElement(el) {
    document.querySelectorAll('[data-myblog-highlight="1"]').forEach((n) => {
        n.removeAttribute('data-myblog-highlight');
        n.style.outline = '';
        n.style.outlineOffset = '';
    });
    if (el && el.nodeType === 1 && el.isConnected) {
        el.setAttribute('data-myblog-highlight', '1');
        el.style.outline = '3px solid #2563eb';
        el.style.outlineOffset = '5px';
        try { el.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch (_err) { /* ignore */ }
    }
}

function formatParentLabel(parent) {
    if (!parent) return '';
    const pathText = parent.breadcrumb_path || parent.breadcrumb || parent.title || '';
    return `${pathText} (ID ${parent.id})`;
}

function filterParentsLocally(items, query) {
    const kw = String(query || '').trim().toLowerCase();
    if (!kw) return Array.isArray(items) ? [...items] : [];
    return (Array.isArray(items) ? items : []).filter((p) => {
        const haystack = [
            p && p.id !== undefined && p.id !== null ? String(p.id) : '',
            p?.title || '',
            p?.breadcrumb_path || p?.breadcrumb || '',
            p?.url_path || '',
        ].join(' ').toLowerCase();
        return haystack.includes(kw);
    });
}

/**
 * 父栏目搜索与缓存控制器（独立于 DOM，便于单测验证）：
 * - 切换类型 / 切换仅显示栏目 / 搜索关键词统一走 mode='parents' & includeChildTypes=false 轻量接口；
 * - 为每个 typeKey 缓存无搜索词时的栏目容器列表与 parents_has_more 标志，
 *   当 containersOnly && !parentsHasMore 时直接在内存 0ms 瞬时过滤，不再发远程请求；
 * - 通过递增 parentRequestSeq 丢弃过期乱序响应；
 * - 用户主动输入搜索时绝不自动 selectParent 覆盖输入框中的搜索词。
 */
function createParentSearchController({
    fetchParents,
    getRememberedParentId = () => 0,
    onRender = () => {},
    onSelect = () => {},
    onError = () => {},
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
} = {}) {
    let parentRequestSeq = 0;
    let currentTypeKey = '';
    let containersOnly = true;
    let cacheByType = Object.create(null);
    let parentsList = [];
    let selectedParent = null;
    let isUserSearching = false;
    let loadState = 'idle'; // 'idle' | 'loading' | 'loaded' | 'error'
    let loadError = '';
    let lastQuery = '';
    let lastFailedParams = null;
    let debounceTimer = null;

    function cancelPendingDebounce() {
        if (debounceTimer !== null) {
            clearTimer(debounceTimer);
            debounceTimer = null;
        }
    }

    function getSnapshot() {
        return {
            parentsList: [...parentsList],
            selectedParent,
            loadState,
            loadError,
            isUserSearching,
            parentRequestSeq,
            currentTypeKey,
            containersOnly,
        };
    }

    function canLocalFilter(typeKey = currentTypeKey) {
        const cache = typeKey ? cacheByType[typeKey] : null;
        return Boolean(containersOnly && cache && cache.parentsHasMore === false);
    }

    function selectParent(parent, { updateInput = true, fromAuto = false } = {}) {
        selectedParent = parent || null;
        if (!fromAuto) {
            isUserSearching = false;
            cancelPendingDebounce();
        }
        onSelect(selectedParent, { updateInput, fromAuto });
    }

    function resetAll({ nextContainersOnly } = {}) {
        cancelPendingDebounce();
        parentRequestSeq += 1;
        currentTypeKey = '';
        if (typeof nextContainersOnly === 'boolean') containersOnly = nextContainersOnly;
        cacheByType = Object.create(null);
        parentsList = [];
        selectedParent = null;
        isUserSearching = false;
        loadState = 'idle';
        loadError = '';
        lastQuery = '';
        lastFailedParams = null;
    }

    async function loadParents({
        typeKey = currentTypeKey,
        q = '',
        containersOnly: nextContainersOnly = containersOnly,
        autoSelect = false,
    } = {}) {
        if (!typeKey) return { skipped: true };
        cancelPendingDebounce();
        const trimmedQ = String(q || '').trim();
        currentTypeKey = typeKey;
        containersOnly = Boolean(nextContainersOnly);
        lastQuery = trimmedQ;

        const seq = ++parentRequestSeq;
        loadState = 'loading';
        loadError = '';
        lastFailedParams = null;
        onRender(getSnapshot());

        try {
            const res = await fetchParents({
                typeKey,
                q: trimmedQ,
                containersOnly,
                limit: 200,
                mode: 'parents',
                includeChildTypes: false,
            });
            if (seq !== parentRequestSeq) {
                return { discarded: true, seq };
            }
            const list = Array.isArray(res?.parents) ? res.parents : [];
            const parentsHasMore = typeof res?.parents_has_more === 'boolean' ? res.parents_has_more : true;
            if (containersOnly && trimmedQ === '') {
                cacheByType[typeKey] = {
                    allContainers: [...list],
                    parentsHasMore,
                };
            }
            parentsList = list;
            loadState = 'loaded';
            loadError = '';
            lastFailedParams = null;

            // 仅在非主动搜索状态（如初始化或切换类型）下自动选中合理默认父栏目，绝不覆盖用户正在输入的搜索词
            if (autoSelect && !isUserSearching) {
                const rememberedId = Number(getRememberedParentId(typeKey) || 0);
                const stillCurrent = selectedParent && list.find((p) => p.id === selectedParent.id);
                const hit = stillCurrent || list.find((p) => p.id === rememberedId) || list[0] || null;
                selectParent(hit, { updateInput: true, fromAuto: true });
            }
            onRender(getSnapshot());
            return { discarded: false, seq, parents: list, parentsHasMore };
        } catch (err) {
            if (seq !== parentRequestSeq) {
                return { discarded: true, seq };
            }
            loadState = 'error';
            loadError = err && err.message ? err.message : String(err || '加载失败');
            lastFailedParams = { typeKey, q: trimmedQ, containersOnly, autoSelect };
            onRender(getSnapshot());
            onError(err);
            return { discarded: false, seq, error: err };
        }
    }

    async function switchType(typeKey, nextContainersOnly = containersOnly) {
        currentTypeKey = typeKey;
        containersOnly = Boolean(nextContainersOnly);
        isUserSearching = false;
        selectedParent = null;
        parentsList = [];
        onSelect(null, { updateInput: true, fromAuto: true });
        return loadParents({
            typeKey,
            q: '',
            containersOnly,
            autoSelect: true,
        });
    }

    async function setContainersOnly(checked, currentInputValue = '') {
        containersOnly = Boolean(checked);
        const q = isUserSearching ? String(currentInputValue || '').trim() : '';
        const autoSelect = !isUserSearching;
        return loadParents({
            typeKey: currentTypeKey,
            q,
            containersOnly,
            autoSelect,
        });
    }

    function handleSearchInput(rawValue, { debounceMs = 280 } = {}) {
        isUserSearching = true;
        const trimmed = String(rawValue || '').trim();
        lastQuery = trimmed;
        cancelPendingDebounce();

        if (canLocalFilter(currentTypeKey)) {
            // 本地 0ms 瞬时过滤，并递增值废止此前未返回的远程请求
            parentRequestSeq += 1;
            parentsList = filterParentsLocally(cacheByType[currentTypeKey].allContainers, trimmed);
            loadState = 'loaded';
            loadError = '';
            lastFailedParams = null;
            onRender(getSnapshot());
            return { mode: 'local', parents: parentsList };
        }

        loadState = 'loading';
        loadError = '';
        onRender(getSnapshot());
        debounceTimer = setTimer(() => {
            debounceTimer = null;
            if (!currentTypeKey) return;
            return loadParents({
                typeKey: currentTypeKey,
                q: trimmed,
                containersOnly,
                autoSelect: false,
            });
        }, debounceMs);
        return { mode: 'remote-debounced' };
    }

    function openMenu() {
        if (!isUserSearching && canLocalFilter(currentTypeKey)) {
            parentsList = [...cacheByType[currentTypeKey].allContainers];
            loadState = 'loaded';
            loadError = '';
        }
        onRender(getSnapshot());
    }

    async function retryLastLoad() {
        if (lastFailedParams) {
            return loadParents({
                ...lastFailedParams,
                autoSelect: Boolean(lastFailedParams.autoSelect && !isUserSearching),
            });
        }
        return loadParents({
            typeKey: currentTypeKey,
            q: isUserSearching ? lastQuery : '',
            containersOnly,
            autoSelect: !isUserSearching,
        });
    }

    return {
        getSnapshot,
        canLocalFilter,
        resetAll,
        loadParents,
        switchType,
        setContainersOnly,
        handleSearchInput,
        selectParent,
        openMenu,
        retryLastLoad,
        getCacheForType: (typeKey) => cacheByType[typeKey] || null,
    };
}

function mountUserscriptUI() {
    if (document.getElementById('myblog-userscript-host')) return;
    const hostEl = document.createElement('div');
    hostEl.id = 'myblog-userscript-host';
    (document.documentElement || document.body).appendChild(hostEl);

    // 闭模式 Shadow DOM：防宿主站点 CSS 污染，也防陌生页面脚本读取输入框中的令牌
    const shadow = hostEl.attachShadow({ mode: 'closed' });
    const version = SITE_RULES_CONFIG?.version || '1.0.0';

    shadow.innerHTML = `
      <style>
        :host { all: initial; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }
        .mb-root {
          --bg: #ffffff; --surface: #f8fafc; --surface-hover: #f1f5f9;
          --text: #0f172a; --muted: #64748b; --border: #e2e8f0; --border-strong: #cbd5e1;
          --accent: #2563eb; --accent-hover: #1d4ed8; --accent-soft: #eff6ff;
          --success: #15803d; --warn: #b45309; --warn-soft: #fffbeb; --danger: #b91c1c;
          --shadow: 0 20px 48px rgba(15,23,42,0.16), 0 4px 12px rgba(15,23,42,0.08);
          color: var(--text); font-size: 13.5px; line-height: 1.5;
        }
        .mb-root[data-theme="dark"] {
          --bg: #0f172a; --surface: #1e293b; --surface-hover: #273549;
          --text: #f1f5f9; --muted: #94a3b8; --border: #334155; --border-strong: #475569;
          --accent: #3b82f6; --accent-hover: #60a5fa; --accent-soft: rgba(59,130,246,0.16);
          --success: #4ade80; --warn: #fbbf24; --warn-soft: rgba(245,158,11,0.15); --danger: #f87171;
          --shadow: 0 24px 56px rgba(0,0,0,0.55);
        }
        * { box-sizing: border-box; }
        .hidden { display: none !important; }
        .mb-fab {
          position: fixed; right: 20px; bottom: 76px; z-index: 2147483640;
          display: inline-flex; align-items: center; gap: 7px; height: 40px; padding: 0 14px;
          border-radius: 999px; border: 1px solid var(--border-strong); background: var(--bg);
          color: var(--text); font-size: 13px; font-weight: 600; cursor: pointer; box-shadow: var(--shadow);
          transition: transform 160ms cubic-bezier(0.22,1,0.36,1), border-color 160ms ease;
        }
        .mb-fab:hover { transform: translateY(-1px); border-color: var(--accent); color: var(--accent); }
        .mb-panel {
          position: fixed; right: 20px; bottom: 76px; z-index: 2147483641;
          width: min(440px, calc(100vw - 24px)); max-height: min(78vh, 740px);
          display: flex; flex-direction: column; background: var(--bg);
          border: 1px solid var(--border); border-radius: 12px; box-shadow: var(--shadow); overflow: hidden;
        }
        .mb-header {
          display: flex; align-items: center; justify-content: space-between;
          padding: 11px 14px; border-bottom: 1px solid var(--border); background: var(--surface);
        }
        .mb-brand { display: flex; align-items: center; gap: 7px; font-weight: 700; font-size: 14px; }
        .mb-version { font-size: 11px; font-weight: 500; color: var(--muted); font-variant-numeric: tabular-nums; }
        .mb-header-actions { display: flex; align-items: center; gap: 4px; }
        .mb-icon-btn {
          display: inline-flex; align-items: center; gap: 4px; height: 28px; padding: 0 8px;
          border-radius: 6px; border: 1px solid transparent; background: transparent;
          color: var(--muted); font-size: 12px; cursor: pointer;
          transition: background-color 150ms ease, color 150ms ease;
        }
        .mb-icon-btn:hover, .mb-icon-btn.active { background: var(--surface-hover); color: var(--text); border-color: var(--border); }
        .mb-conn-bar {
          display: flex; align-items: center; justify-content: space-between; gap: 8px;
          padding: 7px 14px; font-size: 12px; color: var(--muted); border-bottom: 1px solid var(--border);
        }
        .mb-conn-left { display: flex; align-items: center; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .mb-conn-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--success); margin-right: 6px; flex-shrink: 0; }
        .mb-link-btn { border: none; background: transparent; color: var(--accent); font-size: 12px; cursor: pointer; padding: 0; white-space: nowrap; }
        .mb-link-btn:hover { text-decoration: underline; }
        .mb-rescue { padding: 10px 14px; border-bottom: 1px solid var(--border); background: var(--surface); }
        .mb-rescue-title { font-size: 12px; font-weight: 600; margin-bottom: 6px; display: flex; justify-content: space-between; gap: 8px; }
        .mb-rescue-row { display: flex; gap: 6px; margin-bottom: 6px; }
        .mb-rescue-actions { display: flex; flex-wrap: wrap; gap: 6px; }
        .mb-body { padding: 12px 14px; overflow-y: auto; flex: 1; display: flex; flex-direction: column; gap: 10px; }
        .mb-field { display: flex; flex-direction: column; gap: 4px; }
        .mb-label { font-size: 12px; font-weight: 600; color: var(--muted); display: flex; justify-content: space-between; align-items: center; }
        .mb-input, .mb-select, .mb-textarea {
          width: 100%; border: 1px solid var(--border-strong); border-radius: 7px;
          background: var(--bg); color: var(--text); font-size: 13px; padding: 7px 10px; font-family: inherit;
          transition: border-color 150ms ease;
        }
        .mb-input:focus, .mb-select:focus, .mb-textarea:focus { outline: none; border-color: var(--accent); }
        .mb-textarea { resize: vertical; min-height: 88px; line-height: 1.5; }
        .mb-summary-count { font-weight: 400; font-variant-numeric: tabular-nums; }
        .mb-summary-count.is-warn { color: var(--warn); }
        .mb-seg { display: flex; flex-wrap: wrap; gap: 4px; padding: 3px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border); }
        .mb-seg button {
          flex: 1 1 90px; border: none; border-radius: 6px; padding: 6px 6px; background: transparent;
          color: var(--muted); font-size: 12.5px; font-weight: 600; cursor: pointer;
          transition: background-color 150ms ease, color 150ms ease;
        }
        .mb-seg button.active { background: var(--bg); color: var(--accent); box-shadow: 0 1px 2px rgba(15,23,42,0.08); }
        .mb-combo { position: relative; }
        .mb-combo-menu {
          position: absolute; left: 0; right: 0; top: calc(100% + 4px); max-height: 180px; overflow-y: auto;
          background: var(--bg); border: 1px solid var(--border-strong); border-radius: 8px; box-shadow: var(--shadow); z-index: 30;
        }
        .mb-combo-item { padding: 7px 10px; font-size: 12.5px; cursor: pointer; border-bottom: 1px solid var(--border); }
        .mb-combo-item:last-child { border-bottom: none; }
        .mb-combo-item:hover, .mb-combo-item.selected { background: var(--accent-soft); color: var(--accent); }
        .mb-combo-state {
          padding: 9px 10px; font-size: 12.5px; color: var(--muted);
          display: flex; align-items: center; justify-content: space-between; gap: 8px;
        }
        .mb-combo-state.is-error { color: var(--danger); }
        .mb-combo-retry {
          border: 1px solid var(--border-strong); border-radius: 5px; background: var(--bg);
          color: var(--accent); font-size: 12px; font-weight: 600; padding: 2px 8px; cursor: pointer;
          flex-shrink: 0; transition: background-color 150ms ease, border-color 150ms ease;
        }
        .mb-combo-retry:hover { background: var(--accent-soft); border-color: var(--accent); }
        .mb-ai-strip { padding: 9px 10px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border); display: flex; flex-direction: column; gap: 6px; }
        .mb-ai-row { display: flex; gap: 6px; align-items: center; }
        .mb-ai-note { font-size: 11.5px; color: var(--muted); }
        .mb-ai-diff { display: flex; flex-direction: column; gap: 6px; padding-top: 6px; border-top: 1px dashed var(--border-strong); }
        .mb-ai-diff-item { display: flex; flex-direction: column; gap: 4px; padding: 6px 8px; border-radius: 6px; background: var(--bg); border: 1px solid var(--border); font-size: 12px; }
        .mb-ai-diff-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
        .mb-ai-diff-label { font-weight: 600; color: var(--text); }
        .mb-ai-diff-val { color: var(--muted); overflow-wrap: anywhere; line-height: 1.45; }
        .mb-ai-diff-btns { display: flex; gap: 4px; flex-shrink: 0; }
        .mb-details { border-top: 1px solid var(--border); padding-top: 8px; }
        .mb-details summary { cursor: pointer; font-size: 12.5px; font-weight: 600; color: var(--muted); list-style: none; display: flex; align-items: center; justify-content: space-between; }
        .mb-details-body { margin-top: 8px; display: flex; flex-direction: column; gap: 8px; }
        .mb-warn-pill { font-size: 11px; color: var(--warn); background: var(--warn-soft); padding: 1px 6px; border-radius: 4px; font-weight: 600; margin-left: 6px; }
        .mb-check-row { display: flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--text); cursor: pointer; }
        .mb-btn {
          display: inline-flex; align-items: center; justify-content: center; gap: 5px; height: 32px; padding: 0 11px;
          border-radius: 7px; border: 1px solid var(--border-strong); background: var(--bg); color: var(--text);
          font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap;
          transition: background-color 150ms ease, border-color 150ms ease;
        }
        .mb-btn:hover { background: var(--surface-hover); }
        .mb-btn-sm { height: 27px; padding: 0 9px; font-size: 12px; }
        .mb-btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
        .mb-btn-primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
        .mb-btn-success { background: var(--success); border-color: var(--success); color: #fff; text-decoration: none; }
        .mb-btn:disabled { opacity: 0.5; cursor: not-allowed; }
        .mb-footer { border-top: 1px solid var(--border); background: var(--surface); padding: 10px 14px; display: flex; flex-direction: column; gap: 8px; }
        .mb-status { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
        .mb-status.ok { color: var(--success); font-weight: 600; }
        .mb-status.warn { color: var(--warn); }
        .mb-status.err { color: var(--danger); font-weight: 600; }
        .mb-progress { height: 4px; border-radius: 99px; background: var(--border); overflow: hidden; }
        .mb-progress-fill { height: 100%; background: var(--accent); width: 0%; transition: width 200ms ease; }
        .mb-footer-actions { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
        .mb-footer-right { display: flex; gap: 6px; }
        @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
      </style>

      <div class="mb-root" id="mb-root" data-theme="light">
        <button class="mb-fab" id="mb-fab" type="button" aria-label="打开 myblog 网页导入助手">
          ${UI_ICONS.upload}<span>导入到 myblog</span>
        </button>

        <section class="mb-panel hidden" id="mb-panel" aria-label="myblog 网页导入助手">
          <header class="mb-header">
            <div class="mb-brand">
              ${UI_ICONS.upload}
              <span>myblog 网页导入</span>
              <span class="mb-version">v${version}</span>
            </div>
            <div class="mb-header-actions">
              <button class="mb-icon-btn" id="mb-btn-rescue" type="button" title="网站改版时临时调整抓取区域">${UI_ICONS.sliders}<span>调整抓取</span></button>
              <button class="mb-icon-btn" id="mb-btn-theme" type="button" title="切换白天/黑夜模式">${UI_ICONS.sunMoon}</button>
              <button class="mb-icon-btn" id="mb-btn-close" type="button" title="收起面板">${UI_ICONS.close}</button>
            </div>
          </header>

          <div class="mb-conn-bar hidden" id="mb-conn-bar">
            <div class="mb-conn-left"><span class="mb-conn-dot"></span><span id="mb-conn-text"></span></div>
            <button class="mb-link-btn" id="mb-btn-reconnect" type="button">切换 / 重配</button>
          </div>

          <div class="mb-rescue hidden" id="mb-rescue">
            <div class="mb-rescue-title">
              <span>应急抓取覆盖（目标站改版时可临时热修）</span>
              <span id="mb-rescue-cur" style="color:var(--muted);font-weight:400"></span>
            </div>
            <div class="mb-rescue-row">
              <input class="mb-input" id="mb-selector-input" placeholder="输入 CSS 选择器，如 article.main 或 #content" />
              <button class="mb-btn mb-btn-sm" id="mb-btn-apply-sel" type="button">高亮重抓</button>
            </div>
            <div class="mb-rescue-actions">
              <button class="mb-btn mb-btn-sm" id="mb-btn-selection" type="button">选中文本</button>
              <button class="mb-btn mb-btn-sm" id="mb-btn-fallback" type="button">最大文本块</button>
              <button class="mb-btn mb-btn-sm" id="mb-btn-clear-hotfix" type="button">清除热修</button>
              <button class="mb-btn mb-btn-sm" id="mb-btn-diag" type="button">${UI_ICONS.copy}<span>复制诊断 JSON</span></button>
            </div>
          </div>

          <div class="mb-body" id="mb-view-pair">
            <div class="mb-field">
              <label class="mb-label">myblog 站点地址</label>
              <input class="mb-input" id="mb-site-url" placeholder="http://192.168.20.5:8000 或 https://your-blog.com" />
            </div>
            <div class="mb-field">
              <label class="mb-label">10 分钟配对码（PAIR-...）或导入令牌（mdimp_...）</label>
              <input class="mb-input" id="mb-auth-input" type="password" autocomplete="off" placeholder="从后台「Markdown 导入令牌」复制粘贴" />
            </div>
            <label class="mb-check-row">
              <input type="checkbox" id="mb-remember" />
              <span>记住令牌到油猴隔离存储（不勾选则仅本次页面有效）</span>
            </label>
            <div style="display:flex;gap:6px;">
              <button class="mb-btn mb-btn-primary" id="mb-btn-do-connect" type="button" style="flex:1">连接站点并拉取页面类型与 AI 模板</button>
              <button class="mb-btn" id="mb-btn-clear-tok" type="button">清令牌</button>
            </div>
            <div class="mb-status" id="mb-pair-status">请从后台「Markdown 导入令牌」生成配对码，全程经油猴特权通道通信，不受跨域限制。</div>
          </div>

          <div class="mb-body hidden" id="mb-view-main">
            <div class="mb-field">
              <div class="mb-label">
                <span>目标页面类型（服务端动态下发）</span>
                <span id="mb-extract-stats" style="font-weight:400"></span>
              </div>
              <div class="mb-seg" id="mb-type-seg"></div>
            </div>

            <div class="mb-field">
              <label class="mb-label">
                <span>目标父栏目（输入搜索或点击展开）</span>
                <label style="font-weight:400;display:inline-flex;align-items:center;gap:4px;cursor:pointer;">
                  <input type="checkbox" id="mb-containers-only" checked />仅显示栏目
                </label>
              </label>
              <div class="mb-combo">
                <input class="mb-input" id="mb-parent-input" autocomplete="off" placeholder="输入栏目名称或 ID 搜索…" />
                <div class="mb-combo-menu hidden" id="mb-parent-menu"></div>
              </div>
            </div>

            <div class="mb-field">
              <label class="mb-label">标题</label>
              <input class="mb-input" id="mb-title" maxlength="255" />
            </div>
            <div class="mb-field">
              <div class="mb-label">
                <label for="mb-summary" id="mb-summary-label">简介 / 摘要</label>
                <span id="mb-summary-count" class="mb-summary-count">0 字</span>
              </div>
              <textarea class="mb-textarea" id="mb-summary"></textarea>
            </div>
            <div class="mb-field">
              <label class="mb-label">
                <span>标签（逗号分隔，自动对齐全站词库）</span>
                <label style="font-weight:400;display:inline-flex;align-items:center;gap:4px;cursor:pointer;">
                  <input type="checkbox" id="mb-allow-new-tags" checked />允许新标签
                </label>
              </label>
              <input class="mb-input" id="mb-tags" />
            </div>

            <div class="mb-ai-strip">
              <div class="mb-ai-row">
                <select class="mb-select" id="mb-ai-tpl" style="flex:1"></select>
                <button class="mb-btn mb-btn-sm" id="mb-btn-ai" type="button">${UI_ICONS.sparkle}<span>AI 补全</span></button>
              </div>
              <input class="mb-input" id="mb-ai-inst" maxlength="300" placeholder="可选补充指令（如：偏公文提纲风、提炼 3 个核心标签）" />
              <div class="mb-ai-note" id="mb-ai-note">空框将自动填充；已有内容（如原文标题/日期）绝不直接覆盖，需确认后采用。</div>
              <div class="mb-ai-diff hidden" id="mb-ai-diff"></div>
            </div>

            <details class="mb-details" id="mb-extra-details">
              <summary>
                <span>更多页面字段<span class="mb-warn-pill hidden" id="mb-extra-warn">发布前需补齐</span></span>
                ${UI_ICONS.chevron}
              </summary>
              <div class="mb-details-body" id="mb-extra-fields"></div>
            </details>

            <label class="mb-check-row">
              <input type="checkbox" id="mb-fetch-img" checked />
              <span id="mb-fetch-img-label">抓图转存到博客媒体库（自动防盗链 · 单篇上限 50 图；取消则不保留图片链接）</span>
            </label>
          </div>

          <footer class="mb-footer hidden" id="mb-footer">
            <div class="mb-progress hidden" id="mb-progress"><div class="mb-progress-fill" id="mb-progress-fill"></div></div>
            <div class="mb-status" id="mb-status">准备就绪</div>
            <div class="mb-footer-actions">
              <button class="mb-btn mb-btn-sm" id="mb-btn-dl" type="button">${UI_ICONS.download}<span>下载 .md</span></button>
              <div class="mb-footer-right">
                <button class="mb-btn" id="mb-btn-preflight" type="button">1) 预检</button>
                <button class="mb-btn mb-btn-primary" id="mb-btn-commit" type="button" disabled>2) 创建草稿</button>
                <a class="mb-btn mb-btn-success hidden" id="mb-btn-open-admin" target="_blank" rel="noopener noreferrer">
                  ${UI_ICONS.external}<span>进入后台编辑</span>
                </a>
              </div>
            </div>
          </footer>
        </section>
      </div>
    `;

    const $ = (id) => shadow.getElementById(id);
    const cfg = readStoredConfig();
    const prefersDark = typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
    $('mb-root').dataset.theme = cfg.theme || (prefersDark ? 'dark' : 'light');
    $('mb-site-url').value = cfg.siteUrl || '';
    $('mb-auth-input').value = cfg.rememberToken ? (cfg.token || '') : '';
    $('mb-remember').checked = Boolean(cfg.rememberToken);
    $('mb-fetch-img').checked = cfg.importRemoteImages !== false;
    $('mb-allow-new-tags').checked = cfg.allowNewTags !== false;
    $('mb-containers-only').checked = cfg.containersOnly !== false;

    let client = null;
    let actorInfo = { username: '', is_superuser: false, can_use_ai: true };
    let catalogTypes = {};
    let catalogLimits = { max_assets_per_job: 50, max_image_bytes: 10 * 1024 * 1024 };
    let currentTypeKey = '';
    let selectedParent = null;
    let extraFieldRefs = {};
    let articleTarget = null;
    let converted = null;
    let preparedState = null;

    function updateSummaryCounter() {
        const len = $('mb-summary').value.trim().length;
        const countEl = $('mb-summary-count');
        if (!countEl) return;
        const isBlog = currentTypeKey === 'blog_page';
        if (isBlog && len > 500) {
            countEl.textContent = `${len} 字（超过 500 字建议精简）`;
            countEl.classList.add('is-warn');
        } else {
            countEl.textContent = `${len} 字`;
            countEl.classList.remove('is-warn');
        }
    }

    function syncAiButtonState() {
        $('mb-btn-ai').disabled = !selectedParent || !actorInfo.can_use_ai;
    }

    function setStatus(text, kind = '') {
        const el = $('mb-status');
        el.className = `mb-status${kind ? ` ${kind}` : ''}`;
        el.textContent = text;
    }
    function setPairStatus(text, kind = '') {
        const el = $('mb-pair-status');
        el.className = `mb-status${kind ? ` ${kind}` : ''}`;
        el.textContent = text;
    }
    function setProgress(pct, visible = true) {
        $('mb-progress').classList.toggle('hidden', !visible);
        $('mb-progress-fill').style.width = `${Math.max(0, Math.min(100, pct))}%`;
    }
    function resetPrepared() {
        preparedState = null;
        $('mb-btn-commit').disabled = true;
        $('mb-btn-commit').classList.remove('hidden');
        $('mb-btn-open-admin').classList.add('hidden');
        setProgress(0, false);
    }
    function clearAiDiff() {
        const box = $('mb-ai-diff');
        if (!box) return;
        box.replaceChildren();
        box.classList.add('hidden');
    }
    function showPairView() {
        $('mb-view-pair').classList.remove('hidden');
        $('mb-view-main').classList.add('hidden');
        $('mb-conn-bar').classList.add('hidden');
        $('mb-footer').classList.add('hidden');
    }
    function showMainView() {
        $('mb-view-pair').classList.add('hidden');
        $('mb-view-main').classList.remove('hidden');
        $('mb-conn-bar').classList.remove('hidden');
        $('mb-footer').classList.remove('hidden');
    }

    function runExtraction(opts = {}) {
        resetPrepared();
        const savedHotfix = (!opts.ignoreHotfix && !opts.customSelector && !opts.useSelection && !opts.forceFallback)
            ? readHotfixSelector(location.host)
            : '';
        articleTarget = resolveArticleTarget({
            customSelector: opts.customSelector || savedHotfix,
            useSelection: Boolean(opts.useSelection),
            forceFallback: Boolean(opts.forceFallback),
        });
        const fetchImgEnabled = $('mb-fetch-img').checked;
        converted = convertTargetToMarkdown(
            articleTarget,
            buildConversionOptions(fetchImgEnabled, {
                maxImages: Number(catalogLimits.max_assets_per_job || 50),
            })
        );
        $('mb-title').value = articleTarget.title;
        // 简介默认保持留空（将摘录提示放 placeholder），便于 AI 直接自动填充；若用户手动填过则保留不覆盖
        $('mb-summary').placeholder = converted.introGuess
            ? `留空可点「AI 补全」自动生成，或手动输入摘要（首段参考：${converted.introGuess.slice(0, 60)}…）`
            : '留空可点「AI 补全」自动生成摘要';
        if (opts.clearManualFields) {
            $('mb-summary').value = '';
            $('mb-tags').value = '';
        }
        updateSummaryCounter();
        clearAiDiff();
        if (extraFieldRefs.authored_on && articleTarget.authoredOn) {
            extraFieldRefs.authored_on.setValue(articleTarget.authoredOn);
        }
        const imgLabel = !fetchImgEnabled
            ? '已跳过图片（不保留外链）'
            : (converted.overflowImages > 0
                ? `${converted.images.length} 图（+${converted.overflowImages} 超限保留外链）`
                : `${converted.images.length} 图`);
        $('mb-extract-stats').textContent = `正文 ${converted.charCount} 字 · ${imgLabel}`;
        $('mb-rescue-cur').textContent = `当前: ${articleTarget.matchedSelector}`;
        $('mb-selector-input').value = articleTarget.matchedSelector.startsWith(':') ? '' : articleTarget.matchedSelector;
        if (client) {
            const userTag = actorInfo.username ? ` (${actorInfo.username})` : '';
            $('mb-conn-text').textContent = `已连接 ${client.origin}${userTag} · 命中「${articleTarget.matchedVariant}」`;
        }
        if (!fetchImgEnabled) {
            setStatus(`已提取正文（${converted.charCount} 字，已按设置跳过图片与外链），请点「1) 预检」。`);
        } else {
            const overflowNote = converted.overflowImages > 0
                ? `；超出单篇 ${catalogLimits.max_assets_per_job || 50} 图上限的 ${converted.overflowImages} 张将保留原外链`
                : '';
            setStatus(`已提取正文（${converted.charCount} 字、${converted.images.length} 张待转存图片${overflowNote}），请点「1) 预检」。`);
        }
    }

    function renderExtraFields(typeKey, autoExpand = false) {
        const schema = catalogTypes[typeKey];
        const box = $('mb-extra-fields');
        box.replaceChildren();
        extraFieldRefs = {};
        if (!schema) return;

        const coreNames = new Set(['title', 'intro', 'summary', 'tags', 'cover']);
        const hasIntro = (schema.fields || []).some((f) => f.name === 'intro');
        $('mb-summary-label').textContent = hasIntro ? '文章简介（intro）' : '摘要说明（summary）';

        let hasReqOrWarn = false;
        for (const f of (schema.fields || [])) {
            if (coreNames.has(f.name)) continue;
            const wrap = document.createElement('div');
            wrap.className = 'mb-field';
            const lbl = document.createElement('label');
            lbl.className = 'mb-label';
            lbl.textContent = `${f.label}${f.required ? ' *' : ''}`;
            wrap.appendChild(lbl);

            let getValue = () => '';
            let setValue = () => {};
            if (f.field_type === 'select') {
                const sel = document.createElement('select');
                sel.className = 'mb-select';
                if (!f.required) {
                    const emptyOpt = document.createElement('option');
                    emptyOpt.value = '';
                    emptyOpt.textContent = '（留空 / 默认）';
                    sel.appendChild(emptyOpt);
                }
                for (const c of (f.choices || [])) {
                    const opt = document.createElement('option');
                    opt.value = String(c[0]);
                    opt.textContent = c[1] && c[1] !== c[0] ? `${c[1]} (${c[0]})` : String(c[0]);
                    sel.appendChild(opt);
                }
                if (f.default !== null && f.default !== undefined) sel.value = String(f.default);
                sel.addEventListener('change', resetPrepared);
                wrap.appendChild(sel);
                getValue = () => sel.value;
                setValue = (v) => { sel.value = String(v || ''); };
            } else {
                const inp = document.createElement('input');
                inp.className = 'mb-input';
                inp.type = f.field_type === 'date' ? 'date' : (f.field_type === 'integer' ? 'number' : (f.field_type === 'url' ? 'url' : 'text'));
                if (f.name === 'authored_on') {
                    inp.value = articleTarget?.authoredOn || new Date().toISOString().slice(0, 10);
                } else if (f.default !== null && f.default !== undefined) {
                    inp.value = String(f.default);
                }
                inp.addEventListener('input', resetPrepared);
                wrap.appendChild(inp);
                getValue = () => inp.value.trim();
                setValue = (v) => { inp.value = String(v || ''); };
            }
            if (f.help_text) {
                const hint = document.createElement('div');
                hint.style.cssText = 'font-size:11px;color:var(--muted);';
                hint.textContent = f.help_text;
                wrap.appendChild(hint);
            }
            if (f.required) hasReqOrWarn = true;
            extraFieldRefs[f.name] = { def: f, getValue, setValue };
            box.appendChild(wrap);
        }
        $('mb-extra-warn').classList.toggle('hidden', !hasReqOrWarn);
        $('mb-extra-details').open = Boolean(autoExpand || hasReqOrWarn);
    }

    function renderParentMenu(snapshot) {
        const menu = $('mb-parent-menu');
        menu.replaceChildren();
        const state = snapshot || parentSearch.getSnapshot();

        if (state.loadState === 'loading') {
            const loadingRow = document.createElement('div');
            loadingRow.className = 'mb-combo-state';
            loadingRow.setAttribute('data-parent-state', 'loading');
            loadingRow.textContent = '加载父栏目中…';
            menu.appendChild(loadingRow);
            return;
        }

        if (state.loadState === 'error') {
            const errRow = document.createElement('div');
            errRow.className = 'mb-combo-state is-error';
            errRow.setAttribute('data-parent-state', 'error');
            const msgSpan = document.createElement('span');
            msgSpan.textContent = state.loadError
                ? `加载失败：${state.loadError}`
                : '加载失败（可点击重试）';
            const retryBtn = document.createElement('button');
            retryBtn.type = 'button';
            retryBtn.className = 'mb-combo-retry';
            retryBtn.textContent = '点击重试';
            retryBtn.addEventListener('mousedown', (e) => {
                e.preventDefault();
                parentSearch.retryLastLoad().catch(() => {});
            });
            errRow.appendChild(msgSpan);
            errRow.appendChild(retryBtn);
            menu.appendChild(errRow);
            return;
        }

        const items = state.parentsList || [];
        if (!items.length) {
            const empty = document.createElement('div');
            empty.className = 'mb-combo-state';
            empty.setAttribute('data-parent-state', 'empty');
            empty.textContent = '未找到匹配父栏目';
            menu.appendChild(empty);
            return;
        }

        items.forEach((p) => {
            const div = document.createElement('div');
            div.className = `mb-combo-item${selectedParent && selectedParent.id === p.id ? ' selected' : ''}`;
            div.dataset.parentId = String(p.id);
            div.textContent = formatParentLabel(p);
            div.addEventListener('mousedown', (e) => {
                e.preventDefault();
                parentSearch.selectParent(p, { updateInput: true, fromAuto: false });
                menu.classList.add('hidden');
            });
            menu.appendChild(div);
        });
    }

    function applySelectedParent(p, { updateInput = true } = {}) {
        selectedParent = p;
        if (updateInput) {
            $('mb-parent-input').value = p ? formatParentLabel(p) : '';
        }
        syncAiButtonState();
        if (p && currentTypeKey) {
            cfg.lastParentsByType = { ...(cfg.lastParentsByType || {}), [currentTypeKey]: p.id };
            saveStoredConfig(cfg);
        }
        resetPrepared();
    }

    const parentSearch = createParentSearchController({
        fetchParents: (params) => {
            if (!client) return Promise.reject(new Error('尚未连接站点'));
            return client.fetchCatalog(params);
        },
        getRememberedParentId: (typeKey) => Number((cfg.lastParentsByType || {})[typeKey] || 0),
        onRender: (snapshot) => {
            if (!$('mb-parent-menu').classList.contains('hidden')) {
                renderParentMenu(snapshot);
            }
        },
        onSelect: (parent, opts) => {
            applySelectedParent(parent, opts);
        },
        onError: (err) => {
            setStatus(`拉取父栏目失败：${err && err.message ? err.message : err}`, 'err');
        },
    });

    async function switchPageType(typeKey) {
        currentTypeKey = typeKey;
        cfg.lastTypeKey = typeKey;
        saveStoredConfig(cfg);
        shadow.querySelectorAll('#mb-type-seg button').forEach((b) => {
            b.classList.toggle('active', b.dataset.typeKey === typeKey);
        });
        clearAiDiff();
        renderExtraFields(typeKey, false);
        updateSummaryCounter();
        resetPrepared();
        await parentSearch.switchType(typeKey, $('mb-containers-only').checked);
    }

    function collectEdits() {
        const schema = catalogTypes[currentTypeKey] || {};
        const hasIntro = (schema.fields || []).some((f) => f.name === 'intro');
        const edits = { allow_new_tags: Boolean($('mb-allow-new-tags').checked) };
        const title = $('mb-title').value.trim();
        if (title) edits.title = title;
        const summary = $('mb-summary').value.trim();
        if (summary) edits[hasIntro ? 'intro' : 'summary'] = summary;
        const tags = $('mb-tags').value.trim();
        if (tags) edits.tags = tags;
        for (const [fname, ref] of Object.entries(extraFieldRefs)) {
            const v = ref.getValue();
            if (!v) continue;
            edits[fname] = ref.def.field_type === 'integer' ? (Number.parseInt(v, 10) || v) : v;
        }
        return edits;
    }

    async function connectSiteFlow() {
        const rawUrl = $('mb-site-url').value.trim();
        const secret = $('mb-auth-input').value.trim();
        if (!rawUrl || !secret) {
            setPairStatus('请先填写站点地址与配对码或导入令牌。', 'err');
            return;
        }
        $('mb-btn-do-connect').disabled = true;
        setPairStatus('正在经油猴特权通道连接站点…');
        try {
            const nextClient = new MyblogImportApiClient(rawUrl);
            if (secret.toUpperCase().startsWith('PAIR-')) {
                const pairRes = await nextClient.exchangePairCode(secret);
                $('mb-auth-input').value = pairRes.token;
            } else {
                nextClient.token = secret;
            }
            const [catalog, tplResp] = await Promise.all([
                nextClient.fetchCatalog(),
                nextClient.fetchAiTemplates(),
            ]);
            client = nextClient;
            parentSearch.resetAll({ nextContainersOnly: $('mb-containers-only').checked });
            actorInfo = catalog.actor || { username: '', is_superuser: false, can_use_ai: true };
            catalogLimits = catalog.limits || catalogLimits;
            $('mb-fetch-img-label').textContent = `抓图转存到博客媒体库（防盗链 · 上限 ${catalogLimits.max_assets_per_job || 50} 图 / 单图 ${Math.round((catalogLimits.max_image_bytes || 10485760) / 1048576)} MiB；取消则不保留图片链接）`;

            cfg.siteUrl = client.origin;
            cfg.rememberToken = Boolean($('mb-remember').checked);
            cfg.token = cfg.rememberToken ? client.token : '';
            saveStoredConfig(cfg);

            // 动态渲染页面类型切换器
            catalogTypes = {};
            const seg = $('mb-type-seg');
            seg.replaceChildren();
            for (const t of (catalog.types || [])) {
                catalogTypes[t.type_key] = t;
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.dataset.typeKey = t.type_key;
                btn.textContent = t.label.replace(/\s*\([^)]*\)\s*$/, '');
                btn.addEventListener('click', () => { switchPageType(t.type_key).catch((e) => setStatus(e.message, 'err')); });
                seg.appendChild(btn);
            }

            // 填充 AI 提示词模板下拉
            const tplSel = $('mb-ai-tpl');
            tplSel.replaceChildren();
            const addOpt = (lbl, key) => {
                const o = document.createElement('option');
                o.value = key;
                o.textContent = lbl;
                tplSel.appendChild(o);
            };
            addOpt(AUTO_TPL_LABEL, '');
            const tpls = tplResp.templates || [];
            tpls.forEach((t) => addOpt(`${t.label || t.id} (${t.id})`, t.id));
            if (!actorInfo.can_use_ai) {
                $('mb-ai-note').textContent = `当前令牌账号（${actorInfo.username || '未授权'}）没有 AI 助手权限，请用超管或已授权账号重新生成配对码连接。`;
            } else if (tplResp.error) {
                $('mb-ai-note').textContent = `AI 模板列表拉取失败（${tplResp.error}），仍可尝试按栏目默认模板补全。`;
            } else {
                $('mb-ai-note').textContent = catalog.ai_enabled
                    ? `已同步 ${tpls.length} 套 AI 模板；默认随所选栏目自动继承。`
                    : '站点外部 AI 未开启：博客简介需外部 AI 生成（不会本地截断填充），其余字段将按站点规则兜底。';
            }
            syncAiButtonState();

            showMainView();
            runExtraction();
            const typeKeys = Object.keys(catalogTypes);
            const preferredType = (cfg.lastTypeKey && catalogTypes[cfg.lastTypeKey]) ? cfg.lastTypeKey : typeKeys[0];
            if (preferredType) await switchPageType(preferredType);
        } catch (err) {
            setPairStatus(`连接失败：${err.message}`, 'err');
        } finally {
            $('mb-btn-do-connect').disabled = false;
        }
    }

    // 事件绑定
    $('mb-fab').addEventListener('click', () => {
        $('mb-fab').classList.add('hidden');
        $('mb-panel').classList.remove('hidden');
        if (!client && cfg.siteUrl && cfg.rememberToken && cfg.token) {
            connectSiteFlow();
        }
    });
    $('mb-btn-close').addEventListener('click', () => {
        _highlightHostElement(null);
        $('mb-panel').classList.add('hidden');
        $('mb-fab').classList.remove('hidden');
    });
    $('mb-btn-theme').addEventListener('click', () => {
        const next = $('mb-root').dataset.theme === 'dark' ? 'light' : 'dark';
        $('mb-root').dataset.theme = next;
        cfg.theme = next;
        saveStoredConfig(cfg);
    });
    $('mb-btn-reconnect').addEventListener('click', () => {
        _highlightHostElement(null);
        showPairView();
    });
    $('mb-btn-do-connect').addEventListener('click', connectSiteFlow);
    $('mb-btn-clear-tok').addEventListener('click', () => {
        cfg.token = '';
        cfg.rememberToken = false;
        saveStoredConfig(cfg);
        $('mb-auth-input').value = '';
        $('mb-remember').checked = false;
        client = null;
        parentSearch.resetAll({ nextContainersOnly: $('mb-containers-only').checked });
        setPairStatus('本地已保存的令牌已彻底清除。', 'ok');
    });

    $('mb-btn-rescue').addEventListener('click', () => {
        const opened = !$('mb-rescue').classList.toggle('hidden');
        $('mb-btn-rescue').classList.toggle('active', opened);
        _highlightHostElement(opened ? articleTarget?.element : null);
    });
    $('mb-btn-apply-sel').addEventListener('click', () => {
        const sel = $('mb-selector-input').value.trim();
        if (!sel) return setStatus('请输入 CSS 选择器后再点击「高亮重抓」。', 'warn');
        try {
            runExtraction({ customSelector: sel });
            saveHotfixSelector(location.host, sel);
            _highlightHostElement(articleTarget.element);
            setStatus(`已使用选择器「${sel}」重抓并保存为本域名热修（${converted.charCount} 字）。`, 'ok');
        } catch (err) {
            setStatus(err.message, 'err');
        }
    });
    $('mb-btn-selection').addEventListener('click', () => {
        try {
            runExtraction({ useSelection: true });
            _highlightHostElement(null);
            setStatus(`已按当前鼠标选中文本提取（${converted.charCount} 字）。`, 'ok');
        } catch (err) {
            setStatus(err.message, 'warn');
        }
    });
    $('mb-btn-fallback').addEventListener('click', () => {
        try {
            runExtraction({ forceFallback: true });
            _highlightHostElement(articleTarget.element);
            setStatus(`已使用最大文本块兜底提取（${converted.charCount} 字）。`, 'ok');
        } catch (err) {
            setStatus(err.message, 'err');
        }
    });
    $('mb-btn-clear-hotfix').addEventListener('click', () => {
        saveHotfixSelector(location.host, '');
        try {
            runExtraction({ ignoreHotfix: true });
            _highlightHostElement(articleTarget.element);
            setStatus('已清除本域名本地热修并恢复默认站点规则。', 'ok');
        } catch (err) {
            setStatus(err.message, 'err');
        }
    });
    $('mb-btn-diag').addEventListener('click', () => {
        const report = JSON.stringify(buildDiagnosticReport(articleTarget), null, 2);
        copyTextSafe(report)
            .then(() => setStatus('已复制脱敏 DOM 诊断 JSON，可用于更新 sites.json。', 'ok'))
            .catch((e) => setStatus(`复制失败：${e.message}`, 'err'));
    });

    $('mb-parent-input').addEventListener('focus', () => {
        $('mb-parent-menu').classList.remove('hidden');
        parentSearch.openMenu();
    });
    $('mb-parent-input').addEventListener('input', (e) => {
        const val = e.target.value;
        $('mb-parent-menu').classList.remove('hidden');
        if (client && currentTypeKey) {
            parentSearch.handleSearchInput(val, { debounceMs: 280 });
        }
    });
    $('mb-parent-input').addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            $('mb-parent-menu').classList.add('hidden');
        } else if (e.key === 'Enter') {
            e.preventDefault();
            const first = $('mb-parent-menu').querySelector('.mb-combo-item[data-parent-id]');
            if (first) first.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
        }
    });
    $('mb-parent-input').addEventListener('blur', () => {
        setTimeout(() => $('mb-parent-menu').classList.add('hidden'), 150);
    });
    $('mb-containers-only').addEventListener('change', () => {
        cfg.containersOnly = $('mb-containers-only').checked;
        saveStoredConfig(cfg);
        if (client && currentTypeKey) {
            parentSearch.setContainersOnly($('mb-containers-only').checked, $('mb-parent-input').value).catch(() => {});
        }
    });
    $('mb-fetch-img').addEventListener('change', () => {
        cfg.importRemoteImages = $('mb-fetch-img').checked;
        saveStoredConfig(cfg);
        if (articleTarget) runExtraction();
    });
    $('mb-allow-new-tags').addEventListener('change', () => {
        cfg.allowNewTags = $('mb-allow-new-tags').checked;
        saveStoredConfig(cfg);
        resetPrepared();
    });
    ['mb-title', 'mb-summary', 'mb-tags'].forEach((id) => $(id).addEventListener('input', resetPrepared));
    $('mb-summary').addEventListener('input', updateSummaryCounter);

    $('mb-btn-dl').addEventListener('click', () => {
        try {
            if (!articleTarget) runExtraction();
            const keepImages = $('mb-fetch-img').checked;
            const localMd = convertTargetToMarkdown(
                articleTarget,
                buildConversionOptions(keepImages, { forLocalDownload: true })
            ).markdown;
            triggerMarkdownDownload(localMd, $('mb-title').value.trim() || articleTarget.title);
            setStatus(
                keepImages
                    ? '已开始下载本地 .md 文件（保留原图片外链）。'
                    : '已开始下载本地 .md 文件（已按设置移除图片）。',
                'ok'
            );
        } catch (err) {
            setStatus(`下载失败：${err.message}`, 'err');
        }
    });

    $('mb-btn-ai').addEventListener('click', async () => {
        if (!actorInfo.can_use_ai) {
            return setStatus('当前令牌账号没有 AI 助手权限（需超管或授予 content_ai.use_ai_assistant）。', 'err');
        }
        if (!client || !selectedParent || !converted) return setStatus('请先连接站点并选择目标父栏目。', 'warn');
        $('mb-btn-ai').disabled = true;
        clearAiDiff();
        setStatus('AI 正在阅读全文并生成标题/摘要/标签…');
        try {
            const tplKey = $('mb-ai-tpl').value || '';
            const existingTags = $('mb-tags').value
                .split(/[,，、;；]+/)
                .map((x) => x.trim())
                .filter(Boolean);
            const res = await client.aiSuggest({
                typeKey: currentTypeKey,
                parentId: selectedParent.id,
                sourceName: `${articleTarget.matchedRuleId || 'web'}.md`,
                markdown: converted.markdown,
                existingTitle: $('mb-title').value.trim(),
                existingTags,
                allowNewTags: $('mb-allow-new-tags').checked,
                templateKey: tplKey,
                userInstruction: $('mb-ai-inst').value.trim(),
            });
            const s = res.suggestions || {};
            const warnings = Array.isArray(res.warnings) ? res.warnings.filter(Boolean) : [];
            const autoFilled = [];
            const pendingConfirm = [];
            const summaryProposed = String(s.summary || '').trim();
            const summaryMissing = !summaryProposed;

            const applyOrQueue = (key, label, inputEl, proposedVal, allowMergeTags = false) => {
                const nextVal = String(proposedVal || '').trim();
                if (!nextVal) return;
                const curVal = String(inputEl.value || '').trim();
                if (!curVal) {
                    inputEl.value = nextVal;
                    autoFilled.push(label);
                } else if (curVal !== nextVal) {
                    pendingConfirm.push({ key, label, inputEl, prevVal: curVal, nextVal, allowMergeTags });
                }
            };

            applyOrQueue('title', '标题', $('mb-title'), s.title, false);
            applyOrQueue('summary', '简介/摘要', $('mb-summary'), summaryProposed, false);
            if (Array.isArray(s.tags) && s.tags.length) {
                applyOrQueue('tags', '标签', $('mb-tags'), s.tags.join(', '), true);
            }
            updateSummaryCounter();

            if (autoFilled.length > 0) resetPrepared();

            // 对非空字段展示逐项确认条，必须由用户主动点「采用覆盖」或「合并」才会改动原值（并支持一键撤销）
            const diffBox = $('mb-ai-diff');
            diffBox.replaceChildren();
            if (summaryMissing) {
                const warnCard = document.createElement('div');
                warnCard.className = 'mb-ai-diff-item';
                const warnHead = document.createElement('div');
                warnHead.className = 'mb-ai-diff-head';
                const warnLbl = document.createElement('span');
                warnLbl.className = 'mb-ai-diff-label';
                warnLbl.textContent = 'AI 未生成简介/摘要';
                warnHead.appendChild(warnLbl);

                const warnBtns = document.createElement('div');
                warnBtns.className = 'mb-ai-diff-btns';
                if (!$('mb-summary').value.trim() && converted.introGuess) {
                    const btnUseGuess = document.createElement('button');
                    btnUseGuess.type = 'button';
                    btnUseGuess.className = 'mb-btn mb-btn-sm';
                    btnUseGuess.textContent = '填入原文首段参考';
                    btnUseGuess.addEventListener('click', () => {
                        $('mb-summary').value = converted.introGuess;
                        updateSummaryCounter();
                        resetPrepared();
                        warnLbl.textContent = '已填入原文首段参考（非 AI 生成，可继续编辑）';
                        btnUseGuess.classList.add('hidden');
                    });
                    warnBtns.appendChild(btnUseGuess);
                }
                const btnCloseWarn = document.createElement('button');
                btnCloseWarn.type = 'button';
                btnCloseWarn.className = 'mb-btn mb-btn-sm';
                btnCloseWarn.textContent = '知道了';
                btnCloseWarn.addEventListener('click', () => {
                    warnCard.remove();
                    if (!diffBox.children.length) diffBox.classList.add('hidden');
                });
                warnBtns.appendChild(btnCloseWarn);
                warnHead.appendChild(warnBtns);

                const warnVal = document.createElement('div');
                warnVal.className = 'mb-ai-diff-val';
                warnVal.textContent = warnings.length
                    ? `原因：${warnings.join('；')}`
                    : '服务端未返回可用简介（博客简介要求外部 AI 完整生成，不会本地截断）。请确认后台 AI 渠道已启用，或稍后重试/手动填写。';
                warnCard.appendChild(warnHead);
                warnCard.appendChild(warnVal);
                diffBox.appendChild(warnCard);
            }
            if (pendingConfirm.length > 0) {
                for (const item of pendingConfirm) {
                    const card = document.createElement('div');
                    card.className = 'mb-ai-diff-item';

                    const head = document.createElement('div');
                    head.className = 'mb-ai-diff-head';
                    const lbl = document.createElement('span');
                    lbl.className = 'mb-ai-diff-label';
                    lbl.textContent = `AI 建议${item.label}（未覆盖原值）`;
                    const btns = document.createElement('div');
                    btns.className = 'mb-ai-diff-btns';

                    const btnAdopt = document.createElement('button');
                    btnAdopt.type = 'button';
                    btnAdopt.className = 'mb-btn mb-btn-sm mb-btn-primary';
                    btnAdopt.textContent = '采用覆盖';

                    const btnUndo = document.createElement('button');
                    btnUndo.type = 'button';
                    btnUndo.className = 'mb-btn mb-btn-sm hidden';
                    btnUndo.textContent = '恢复原值';

                    const btnDismiss = document.createElement('button');
                    btnDismiss.type = 'button';
                    btnDismiss.className = 'mb-btn mb-btn-sm';
                    btnDismiss.textContent = '忽略';

                    btnAdopt.addEventListener('click', () => {
                        item.prevVal = item.inputEl.value;
                        item.inputEl.value = item.nextVal;
                        if (item.key === 'summary') updateSummaryCounter();
                        resetPrepared();
                        lbl.textContent = `已采用 AI ${item.label}`;
                        btnAdopt.classList.add('hidden');
                        btnUndo.classList.remove('hidden');
                    });
                    btnUndo.addEventListener('click', () => {
                        item.inputEl.value = item.prevVal;
                        if (item.key === 'summary') updateSummaryCounter();
                        resetPrepared();
                        lbl.textContent = `已恢复原${item.label}`;
                        btnUndo.classList.add('hidden');
                        btnAdopt.classList.remove('hidden');
                    });
                    btnDismiss.addEventListener('click', () => {
                        card.remove();
                        if (!diffBox.children.length) diffBox.classList.add('hidden');
                    });

                    btns.appendChild(btnAdopt);
                    if (item.allowMergeTags) {
                        const btnMerge = document.createElement('button');
                        btnMerge.type = 'button';
                        btnMerge.className = 'mb-btn mb-btn-sm';
                        btnMerge.textContent = '追加合并';
                        btnMerge.addEventListener('click', () => {
                            item.prevVal = item.inputEl.value;
                            const existingList = item.prevVal.split(/[,，、;；]+/).map((x) => x.trim()).filter(Boolean);
                            const seen = new Set(existingList.map((x) => x.toLowerCase()));
                            const merged = [...existingList];
                            for (const t of item.nextVal.split(/[,，、;；]+/).map((x) => x.trim()).filter(Boolean)) {
                                if (!seen.has(t.toLowerCase())) {
                                    seen.add(t.toLowerCase());
                                    merged.push(t);
                                }
                            }
                            item.inputEl.value = merged.join(', ');
                            resetPrepared();
                            lbl.textContent = '已合并 AI 标签';
                            btnMerge.classList.add('hidden');
                            btnUndo.classList.remove('hidden');
                        });
                        btns.appendChild(btnMerge);
                    }
                    btns.appendChild(btnUndo);
                    btns.appendChild(btnDismiss);
                    head.appendChild(lbl);
                    head.appendChild(btns);

                    const valEl = document.createElement('div');
                    valEl.className = 'mb-ai-diff-val';
                    valEl.textContent = item.nextVal;

                    card.appendChild(head);
                    card.appendChild(valEl);
                    diffBox.appendChild(card);
                }
            }
            if (diffBox.children.length > 0) {
                diffBox.classList.remove('hidden');
            }

            const warnText = warnings.length ? ` | 告警: ${warnings.join('；')}` : '';
            $('mb-ai-note').textContent = `已完成 · 来源: ${res.source} · 模板: ${res.template_key || '默认'} (v${res.template_version || 1})${warnText}`;
            const summaryParts = [];
            if (autoFilled.length) summaryParts.push(`已自动填充空字段：${autoFilled.join('、')}`);
            if (pendingConfirm.length) summaryParts.push(`${pendingConfirm.map((x) => x.label).join('、')}已有内容未覆盖，可在上方确认是否采用`);
            if (summaryMissing) {
                const reason = warnings[0] || '外部 AI 未返回可用简介，请重试或手写';
                summaryParts.push(`简介未生成（${reason}）`);
                setStatus(`${summaryParts.join('；')}。`, 'warn');
            } else {
                setStatus(summaryParts.length ? `${summaryParts.join('；')}。` : 'AI 建议与当前内容一致。', 'ok');
            }
        } catch (err) {
            setStatus(`AI 生成失败：${err.message}`, 'err');
        } finally {
            syncAiButtonState();
        }
    });

    $('mb-btn-preflight').addEventListener('click', async () => {
        if (!client || !selectedParent || !articleTarget) return setStatus('请先连接站点并选择目标父栏目。', 'warn');
        resetPrepared();
        $('mb-btn-preflight').disabled = true;
        try {
            const fetchImgEnabled = $('mb-fetch-img').checked;
            converted = convertTargetToMarkdown(
                articleTarget,
                buildConversionOptions(fetchImgEnabled, {
                    maxImages: Number(catalogLimits.max_assets_per_job || 50),
                })
            );
            let readyAssets = [];
            let failedMap = {};
            let imgWarnings = [];
            if (fetchImgEnabled && converted.images.length > 0) {
                setProgress(5, true);
                const dl = await downloadRemoteImagesForImport(converted.images, {
                    refererUrl: articleTarget.sourceUrl,
                    maxImageBytes: Number(catalogLimits.max_image_bytes || 10 * 1024 * 1024),
                    onProgress: (i, n, fname) => {
                        setProgress(Math.round((i / n) * 80), true);
                        setStatus(`正在抓取防盗链图片 (${i}/${n})：${fname}`);
                    },
                });
                readyAssets = dl.readyAssets;
                failedMap = dl.failedMap;
                imgWarnings = dl.warnings;
            }
            const finalMarkdown = revertFailedImagesInMarkdown(converted.markdown, failedMap);
            const manifest = readyAssets.map(({ asset_key, media_type, filename, size, sha256 }) => ({
                asset_key,
                media_type,
                filename,
                size,
                sha256,
            }));
            const edits = collectEdits();
            const sourceName = `${articleTarget.matchedRuleId || 'web'}-${Date.now()}.md`;

            setProgress(90, true);
            setStatus('正在向服务端提交预检校验…');
            const pre = await client.preflight({
                typeKey: currentTypeKey,
                parentId: selectedParent.id,
                sourceName,
                markdown: finalMarkdown,
                assets: manifest,
                edits,
            });
            setProgress(100, true);

            const errs = pre.errors || [];
            const blockers = pre.publish_blockers || [];
            const warns = [...imgWarnings, ...(pre.warnings || []).map((w) => w.message)];
            if (blockers.length > 0) {
                $('mb-extra-warn').classList.remove('hidden');
                $('mb-extra-details').open = true;
            }
            if (errs.length > 0 || !pre.plan_token) {
                setStatus(`预检未通过：${errs.map((e) => e.message).join('；')}`, 'err');
                return;
            }
            preparedState = {
                planToken: pre.plan_token,
                typeKey: currentTypeKey,
                parentId: selectedParent.id,
                sourceName,
                markdown: finalMarkdown,
                assets: readyAssets,
                manifest,
                edits,
                idempotencyKey: `webimp-${uuidV4()}`,
            };
            $('mb-btn-commit').disabled = false;
            const noteParts = [`图片就绪 ${readyAssets.length} 张`];
            if (Object.keys(failedMap).length) noteParts.push(`${Object.keys(failedMap).length} 张失败已保留外链`);
            if (blockers.length) noteParts.push(`发布前补齐 ${blockers.length} 项（可先存草稿）`);
            if (warns.length) noteParts.push(warns[0]);
            setStatus(`预检通过：${noteParts.join('；')}。点击「2) 创建草稿」提交。`, blockers.length ? 'warn' : 'ok');
        } catch (err) {
            setProgress(0, false);
            setStatus(`预检失败：${err.message}`, 'err');
        } finally {
            $('mb-btn-preflight').disabled = false;
        }
    });

    $('mb-btn-commit').addEventListener('click', async () => {
        if (!client || !preparedState) return setStatus('请先完成预检。', 'warn');
        const active = preparedState;
        $('mb-btn-commit').disabled = true;
        $('mb-btn-preflight').disabled = true;
        try {
            setProgress(10, true);
            setStatus('正在创建导入作业…');
            const job = await client.createJob({
                planToken: active.planToken,
                typeKey: active.typeKey,
                parentId: active.parentId,
                sourceName: active.sourceName,
                markdown: active.markdown,
                assets: active.manifest,
                edits: active.edits,
                idempotencyKey: active.idempotencyKey,
            });
            const uploadedSet = new Set((job.assets || []).filter((a) => a.uploaded).map((a) => a.asset_key));
            const total = active.assets.length;
            for (let i = 0; i < total; i += 1) {
                const asset = active.assets[i];
                if (!uploadedSet.has(asset.asset_key)) {
                    setStatus(`正在分片上传媒体 (${i + 1}/${total})：${asset.filename}`);
                    await client.uploadAsset(job.job_id, asset, (ci, ct) => {
                        if (ct > 1) {
                            setStatus(`正在分片上传媒体 (${i + 1}/${total} · 分片 ${ci}/${ct})：${asset.filename}`);
                        }
                    });
                }
                setProgress(15 + Math.round(((i + 1) / Math.max(total, 1)) * 70), true);
            }
            setStatus('媒体已就绪，正在创建未发布草稿…');
            setProgress(92, true);
            const res = await client.commitJob(job.job_id);
            setProgress(100, true);
            const editHref = client.adminEditUrl(res.edit_url);
            $('mb-btn-commit').classList.add('hidden');
            $('mb-btn-open-admin').href = editHref;
            $('mb-btn-open-admin').classList.remove('hidden');
            setStatus(`未发布草稿已创建（Page #${res.page_id} · Rev #${res.revision_id}），请前往后台校对发布。`, 'ok');
        } catch (err) {
            $('mb-btn-commit').disabled = false;
            setStatus(`创建草稿失败：${err.message}`, 'err');
        } finally {
            $('mb-btn-preflight').disabled = false;
        }
    });
}
