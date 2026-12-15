/**
 * 全站统一搜索与多维组合筛选前端控制器 (SearchController)
 *
 * 职责：
 * 1. 首屏 SSR 完整直出，保留原生链接与表单降级能力；
 * 2. 拦截搜索提交、关键词防抖、筛选变化、分面切换、页码/游标/日期定位并走 AJAX 局部更新；
 * 3. 同步顶部表单、快捷时间范围、筛选计数徽章、右侧分面折叠态与浏览器历史/滚动位置；
 * 4. 局部刷新后调用 window.MyblogUI.mount() 重新挂载 Flatpickr 等公共组件；
 * 5. 焦点保护：搜索输入框常驻容器外部，输入期间绝不重建或覆盖焦点。
 */
(function () {
  'use strict';

  var STORAGE_PREFIX = 'myblog_search_state:';

  document.addEventListener('DOMContentLoaded', function () {
    var form = document.getElementById('search-filter-form');
    var dynamicContainer = document.getElementById('search-dynamic-container');
    var queryInput = document.getElementById('search-query-input');
    var titleOnlyCheck = document.getElementById('search-title-only-check');
    var sortSelect = document.getElementById('search-sort-select');
    var authorSelect = document.getElementById('search-author-select');
    var authorRoleSelect = document.getElementById('search-author-role-select');
    var tagSelect = document.getElementById('search-tag-select');
    var dateFromInput = document.getElementById('search-date-from');
    var dateToInput = document.getElementById('search-date-to');
    var resetBtn = document.getElementById('search-reset-btn');
    var preservedContainer = document.getElementById('search-preserved-params');
    var advancedFilters = document.getElementById('search-advanced-filters');
    var advancedSummary = advancedFilters ? advancedFilters.querySelector('summary') : null;
    var filterCountBadge = document.getElementById('search-filter-count');
    var quickDaysContainer = document.getElementById('search-quick-days');
    var statusRegion = document.querySelector('[data-search-status]');
    var fetchErrorBox = document.querySelector('[data-search-error]');

    if (!form || !dynamicContainer) {
      return;
    }

    var debounceTimer = null;
    var activeAbortController = null;
    var activeRequestSeq = 0;
    var isSyncingForm = false;
    var userExplicitSort = Boolean(new URLSearchParams(window.location.search).get('sort'));
    var mobileFacetsMq = window.matchMedia ? window.matchMedia('(max-width: 860px)') : null;
    var currentEntryId = '';
    var pendingBackScrollY = null;

    function createSearchEntryId() {
      return 'se_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
    }

    function getCurrentScrollY() {
      var y = window.scrollY !== undefined ? window.scrollY : (window.pageYOffset || 0);
      return Math.max(0, Math.round(y));
    }

    function getFiltersOpen() {
      return Boolean(advancedFilters && advancedFilters.open);
    }

    function readStoredState(entryId) {
      if (!entryId) return null;
      try {
        var raw = window.sessionStorage.getItem(STORAGE_PREFIX + entryId);
        if (!raw) return null;
        var parsed = JSON.parse(raw);
        return parsed && typeof parsed === 'object' ? parsed : null;
      } catch (e) {
        return null;
      }
    }

    function writeStoredState(state) {
      if (!state || !state.searchEntryId) return;
      try {
        window.sessionStorage.setItem(
          STORAGE_PREFIX + state.searchEntryId,
          JSON.stringify({
            path: state.path,
            searchEntryId: state.searchEntryId,
            scrollY: state.scrollY,
            filtersOpen: Boolean(state.filtersOpen),
          })
        );
      } catch (e) {
        // 忽略隐私模式或存储配额异常
      }
    }

    function buildHistoryState(pathHref, overrides) {
      var opts = overrides || {};
      return {
        path: pathHref || window.location.href,
        searchEntryId: opts.searchEntryId || currentEntryId || createSearchEntryId(),
        scrollY: typeof opts.scrollY === 'number' ? Math.max(0, Math.round(opts.scrollY)) : getCurrentScrollY(),
        filtersOpen: typeof opts.filtersOpen === 'boolean' ? opts.filtersOpen : getFiltersOpen(),
      };
    }

    function replaceHistorySnapshot(pathHref, overrides) {
      var snap = buildHistoryState(pathHref || window.location.href, overrides);
      currentEntryId = snap.searchEntryId;
      try {
        window.history.replaceState(snap, '', snap.path);
      } catch (e) {
        // 忽略受限环境下的历史写入异常
      }
      writeStoredState(snap);
      return snap;
    }

    function saveCurrentHistorySnapshot() {
      return replaceHistorySnapshot(window.location.href, {
        searchEntryId: currentEntryId || createSearchEntryId(),
        scrollY: getCurrentScrollY(),
        filtersOpen: getFiltersOpen(),
      });
    }

    function scheduleScrollRestore(targetY) {
      if (typeof targetY !== 'number' || targetY < 0) return;
      window.requestAnimationFrame(function () {
        window.requestAnimationFrame(function () {
          window.scrollTo(0, targetY);
        });
      });
    }

    function hasCursorResetBanner() {
      return Boolean(dynamicContainer.querySelector('[data-cursor-reset="1"]'));
    }

    function getNavigationType() {
      try {
        if (window.performance && typeof window.performance.getEntriesByType === 'function') {
          var entries = window.performance.getEntriesByType('navigation');
          if (entries && entries.length && entries[0].type) {
            return entries[0].type;
          }
        }
      } catch (e) {
        // 忽略不支持 Navigation Timing 的环境
      }
      return '';
    }

    function syncFacetsDisclosure() {
      var details = dynamicContainer.querySelector('[data-search-facets-details]');
      if (!details) return;
      var isMobile = Boolean(mobileFacetsMq && mobileFacetsMq.matches);
      details.open = !isMobile;
    }

    function setLoading(loading) {
      dynamicContainer.classList.toggle('is-loading', Boolean(loading));
      if (loading) {
        dynamicContainer.setAttribute('aria-busy', 'true');
      } else {
        dynamicContainer.removeAttribute('aria-busy');
      }
    }

    function announceStatus(message) {
      if (!statusRegion) return;
      if (statusRegion._announceTimer) {
        window.clearTimeout(statusRegion._announceTimer);
        statusRegion._announceTimer = null;
      }
      statusRegion.textContent = '';
      if (!message) return;
      statusRegion._announceTimer = window.setTimeout(function () {
        statusRegion.textContent = message;
        statusRegion._announceTimer = null;
      }, 20);
    }

    function clearFetchError() {
      if (!fetchErrorBox) return;
      fetchErrorBox.hidden = true;
      fetchErrorBox.textContent = '';
    }

    function showFetchError(message) {
      if (fetchErrorBox) {
        fetchErrorBox.textContent = message;
        fetchErrorBox.hidden = false;
      }
      announceStatus(message);
    }

    function focusElementSafely(el) {
      if (!el || !el.isConnected) return false;
      if (!el.hasAttribute('tabindex') && !/^(A|BUTTON|INPUT|SELECT|TEXTAREA|SUMMARY)$/.test(el.tagName)) {
        el.setAttribute('tabindex', '-1');
      }
      try {
        el.focus({ preventScroll: true });
      } catch (_e) {
        el.focus();
      }
      return true;
    }

    function buildResultAnnouncement(data) {
      var summaryEl = dynamicContainer.querySelector('.search-summary-text');
      var summaryText = summaryEl ? summaryEl.textContent.replace(/\s+/g, ' ').trim() : '';
      var emptyEl = dynamicContainer.querySelector('.search-empty-title');
      var emptyText = emptyEl ? emptyEl.textContent.replace(/\s+/g, ' ').trim() : '';
      var parts = [];
      if (data && data.cursor_reset) {
        parts.push('内容刚刚有更新，已自动刷新回最新结果第 1 页。');
      }
      if (summaryText) {
        parts.push(summaryText);
      } else if (emptyText) {
        parts.push(emptyText);
      } else if (data && typeof data.total_count === 'number') {
        parts.push(data.total_count > 0 ? ('共找到 ' + data.total_count + ' 条结果') : '未找到匹配内容');
      }
      return parts.join(' ');
    }

    function restoreFocusAfterSwap(focusContext) {
      if (!focusContext || !focusContext.wasInsideDynamic) return;
      var target = null;
      if (focusContext.typeKey) {
        target = dynamicContainer.querySelector('.search-type-tab[data-search-type="' + focusContext.typeKey + '"]');
      }
      if (!target && focusContext.kind === 'filter-remove') {
        target = dynamicContainer.querySelector('.search-pill-remove')
          || dynamicContainer.querySelector('[data-search-summary]')
          || queryInput;
      }
      if (!target && focusContext.kind === 'pagination') {
        target = dynamicContainer.querySelector('.search-result-title a')
          || dynamicContainer.querySelector('[data-search-summary]');
      }
      if (!target) {
        target = dynamicContainer.querySelector('[data-search-summary]')
          || dynamicContainer.querySelector('.search-result-title a')
          || dynamicContainer.querySelector('.search-empty-actions a')
          || dynamicContainer;
      }
      focusElementSafely(target);
    }

    function appendHiddenInput(name, value) {
      if (!preservedContainer || value === null || value === undefined || value === '') return;
      var inp = document.createElement('input');
      inp.type = 'hidden';
      inp.name = name;
      inp.value = String(value);
      preservedContainer.appendChild(inp);
    }

    function syncMultiSelectFallback(selectEl, values, optionsList, valueKey) {
      var existing = {};
      Array.from(selectEl.options).forEach(function (optEl) {
        existing[optEl.value] = optEl;
      });
      if (Array.isArray(optionsList)) {
        optionsList.forEach(function (opt) {
          var val = opt && opt[valueKey];
          if (val && !existing[val]) {
            var newOpt = document.createElement('option');
            newOpt.value = val;
            newOpt.textContent = opt.label || val;
            selectEl.appendChild(newOpt);
            existing[val] = newOpt;
          }
        });
      }
      Array.from(selectEl.options).forEach(function (optEl) {
        optEl.selected = values.indexOf(optEl.value) !== -1;
      });
    }

    function syncFormWithState(activeFilters, options) {
      if (!activeFilters) return;
      var forceQuery = Boolean(options && options.forceQuery);
      isSyncingForm = true;
      try {
        if (queryInput && (forceQuery || document.activeElement !== queryInput)) {
          queryInput.value = activeFilters.query || '';
        }
        if (titleOnlyCheck) {
          titleOnlyCheck.checked = Boolean(activeFilters.title_only);
        }
        userExplicitSort = Boolean(activeFilters.explicit_sort);
        if (sortSelect && activeFilters.sort) {
          if (sortSelect.tomselect) {
            sortSelect.tomselect.setValue(activeFilters.sort, true);
          } else {
            sortSelect.value = activeFilters.sort;
          }
        }
        if (authorSelect) {
          var nextAuthors = Array.isArray(activeFilters.authors) ? activeFilters.authors : [];
          var authorOpts = Array.isArray(activeFilters.author_options) ? activeFilters.author_options : [];
          if (authorSelect.tomselect) {
            authorOpts.forEach(function (opt) {
              if (opt && opt.slug && !authorSelect.tomselect.options[opt.slug]) {
                authorSelect.tomselect.addOption({ value: opt.slug, label: opt.label || opt.slug });
              }
            });
            authorSelect.tomselect.setValue(nextAuthors, true);
          } else {
            syncMultiSelectFallback(authorSelect, nextAuthors, authorOpts, 'slug');
          }
        }
        if (authorRoleSelect) {
          var nextRole = activeFilters.author_role || '';
          if (authorRoleSelect.tomselect) {
            authorRoleSelect.tomselect.setValue(nextRole, true);
          } else {
            authorRoleSelect.value = nextRole;
          }
        }
        if (tagSelect) {
          var nextTags = Array.isArray(activeFilters.tags) ? activeFilters.tags : [];
          var tagOpts = Array.isArray(activeFilters.tag_options) ? activeFilters.tag_options : [];
          if (tagSelect.tomselect) {
            tagOpts.forEach(function (opt) {
              if (opt && opt.value && !tagSelect.tomselect.options[opt.value]) {
                tagSelect.tomselect.addOption({ value: opt.value, label: opt.label || opt.value });
              }
            });
            tagSelect.tomselect.setValue(nextTags, true);
          } else {
            syncMultiSelectFallback(tagSelect, nextTags, tagOpts, 'value');
          }
        }
        if (dateFromInput) {
          var dfVal = activeFilters.date_from || '';
          if (dateFromInput._flatpickr) {
            dateFromInput._flatpickr.setDate(dfVal || null, false);
          } else {
            dateFromInput.value = dfVal;
          }
        }
        if (dateToInput) {
          var dtVal = activeFilters.date_to || '';
          if (dateToInput._flatpickr) {
            dateToInput._flatpickr.setDate(dtVal || null, false);
          } else {
            dateToInput.value = dtVal;
          }
        }
        // 同步筛选触发按钮数量徽章与高亮态
        var filterCount = Number(activeFilters.active_filter_count || 0);
        if (filterCountBadge) {
          if (filterCount > 0) {
            filterCountBadge.textContent = String(filterCount);
            filterCountBadge.hidden = false;
          } else {
            filterCountBadge.textContent = '';
            filterCountBadge.hidden = true;
          }
        }
        if (advancedSummary) {
          advancedSummary.classList.toggle('has-active-filters', filterCount > 0);
        }
        // 同步表单内快捷时间范围链接的 href 与激活态
        if (quickDaysContainer && Array.isArray(activeFilters.days_options)) {
          var daysMap = {};
          activeFilters.days_options.forEach(function (opt) {
            if (opt && opt.key !== undefined && opt.key !== null) {
              daysMap[String(opt.key)] = opt;
            }
          });
          quickDaysContainer.querySelectorAll('a[data-search-days]').forEach(function (link) {
            var dKey = link.getAttribute('data-search-days');
            var opt = daysMap[dKey !== null ? String(dKey) : ''];
            if (!opt) return;
            if (opt.url) {
              link.setAttribute('href', opt.url);
            }
            link.classList.toggle('is-active', Boolean(opt.is_active));
          });
        }
        if (preservedContainer) {
          preservedContainer.innerHTML = '';
          appendHiddenInput('type', activeFilters.type);
          appendHiddenInput('year', activeFilters.year);
          appendHiddenInput('month', activeFilters.month);
          appendHiddenInput('days', activeFilters.days);
          if (activeFilters.secondary && activeFilters.secondary !== 'none') {
            appendHiddenInput('secondary', activeFilters.secondary);
          }
          if (activeFilters.expand && activeFilters.expand !== 'auto') {
            appendHiddenInput('expand', activeFilters.expand);
          }
          if (activeFilters.page_size && String(activeFilters.page_size) !== '20') {
            appendHiddenInput('page_size', activeFilters.page_size);
          }
          if (!tagSelect && Array.isArray(activeFilters.tags)) {
            activeFilters.tags.forEach(function (t) {
              appendHiddenInput('tag', t);
            });
          }
        }
      } finally {
        isSyncingForm = false;
      }
    }

    function fetchSearch(url, options) {
      var opts = options || {};
      var historyMode = opts.historyMode || 'none';
      var forceSyncQuery = Boolean(opts.forceSyncQuery);
      var restoreScrollY = typeof opts.restoreScrollY === 'number' ? opts.restoreScrollY : null;
      var activeEl = document.activeElement;
      var focusContext = {
        wasInsideDynamic: Boolean(activeEl && dynamicContainer.contains(activeEl)),
        kind: opts.focusKind || '',
        typeKey: opts.focusTypeKey || '',
      };

      if (historyMode === 'push') {
        saveCurrentHistorySnapshot();
      }

      if (activeAbortController) {
        activeAbortController.abort();
      }
      activeAbortController = new AbortController();
      var seq = ++activeRequestSeq;

      clearFetchError();
      setLoading(true);

      fetch(url, {
        headers: {
          'X-Listing-Response': 'fragment-v1',
          'X-Requested-With': 'XMLHttpRequest',
        },
        signal: activeAbortController.signal,
      })
        .then(function (resp) {
          var contentType = resp.headers.get('Content-Type') || '';
          if (contentType.indexOf('application/json') === -1) {
            throw new Error('Unexpected response type: ' + resp.status);
          }
          return resp.json().then(function (data) {
            return { status: resp.status, data: data };
          });
        })
        .then(function (res) {
          if (seq !== activeRequestSeq) return;
          setLoading(false);
          clearFetchError();

          var data = res.data || {};
          if (typeof data.html === 'string') {
            dynamicContainer.innerHTML = data.html;
            if (window.MyblogUI && typeof window.MyblogUI.mount === 'function') {
              window.MyblogUI.mount(dynamicContainer);
            }
            syncFacetsDisclosure();
          }
          if (data.active_filters) {
            syncFormWithState(data.active_filters, { forceQuery: forceSyncQuery });
          }
          announceStatus(buildResultAnnouncement(data));
          restoreFocusAfterSwap(focusContext);

          var targetHref = data.full_url
            ? new URL(data.full_url, window.location.origin).href
            : new URL(url, window.location.origin).href;

          if (historyMode === 'push') {
            var nextId = createSearchEntryId();
            var pushedState = buildHistoryState(targetHref, {
              searchEntryId: nextId,
              scrollY: 0,
              filtersOpen: getFiltersOpen(),
            });
            currentEntryId = nextId;
            try {
              window.history.pushState(pushedState, '', targetHref);
            } catch (e) {
              // 忽略受限环境下的历史写入异常
            }
            writeStoredState(pushedState);
          } else if (historyMode === 'replace') {
            replaceHistorySnapshot(targetHref, {
              searchEntryId: currentEntryId || createSearchEntryId(),
              scrollY: getCurrentScrollY(),
              filtersOpen: getFiltersOpen(),
            });
          } else if (restoreScrollY !== null) {
            if (!data.cursor_reset) {
              scheduleScrollRestore(restoreScrollY);
            } else {
              scheduleScrollRestore(0);
            }
          }
        })
        .catch(function (err) {
          if (err && err.name === 'AbortError') return;
          if (seq === activeRequestSeq) {
            setLoading(false);
            showFetchError('搜索请求失败，已保留当前展示的结果，请检查网络或稍后重试。');
          }
          console.error('Search fetch failed:', err);
        });
    }

    function buildUrlFromForm(overrides) {
      var formData = new FormData(form);
      var curParams = new URLSearchParams(window.location.search);

      ['month', 'secondary', 'expand', 'page_size'].forEach(function (paramKey) {
        var curVal = curParams.get(paramKey);
        if (curVal && !formData.has(paramKey)) {
          formData.set(paramKey, curVal);
        }
      });

      if (formData.get('secondary') === 'none') {
        formData.delete('secondary');
      }
      if (formData.get('expand') === 'auto') {
        formData.delete('expand');
      }

      if (!userExplicitSort) {
        formData.delete('sort');
      }

      formData.delete('cursor');
      formData.delete('page');
      formData.delete('seek_date');
      formData.delete('seek_direction');

      if (overrides) {
        Object.keys(overrides).forEach(function (k) {
          if (overrides[k] === null || overrides[k] === '') {
            formData.delete(k);
          } else {
            formData.set(k, overrides[k]);
          }
        });
      }

      var params = new URLSearchParams();
      formData.forEach(function (value, key) {
        if (value !== '' && value !== null) {
          params.append(key, value);
        }
      });

      var baseUrl = form.getAttribute('action') || window.location.pathname;
      var qs = params.toString();
      return qs ? baseUrl + '?' + qs : baseUrl;
    }

    function buildUrlWithOverrides(overrides) {
      var url = new URL(window.location.href);
      Object.keys(overrides).forEach(function (k) {
        if (overrides[k] === null || overrides[k] === '') {
          url.searchParams.delete(k);
        } else {
          url.searchParams.set(k, overrides[k]);
        }
      });
      return url.pathname + url.search;
    }

    function hasOpenSubPopupInFilters() {
      if (!advancedFilters) return false;
      var selects = [authorSelect, authorRoleSelect, tagSelect];
      for (var i = 0; i < selects.length; i++) {
        if (selects[i] && selects[i].tomselect && selects[i].tomselect.isOpen) {
          return true;
        }
      }
      var dates = [dateFromInput, dateToInput];
      for (var j = 0; j < dates.length; j++) {
        if (dates[j] && dates[j]._flatpickr && dates[j]._flatpickr.isOpen) {
          return true;
        }
      }
      return false;
    }

    // 0. 初始化历史状态与分面折叠态（区分首次进入与非 bfcache 后退恢复）
    syncFacetsDisclosure();
    if (mobileFacetsMq) {
      if (typeof mobileFacetsMq.addEventListener === 'function') {
        mobileFacetsMq.addEventListener('change', syncFacetsDisclosure);
      } else if (typeof mobileFacetsMq.addListener === 'function') {
        mobileFacetsMq.addListener(syncFacetsDisclosure);
      }
    }

    (function initHistoryAndScrollState() {
      var existingState = window.history.state;
      var navType = getNavigationType();
      if (existingState && typeof existingState === 'object' && existingState.searchEntryId) {
        currentEntryId = existingState.searchEntryId;
        var stored = readStoredState(currentEntryId);
        var restored = stored || existingState;
        if (advancedFilters && typeof restored.filtersOpen === 'boolean') {
          advancedFilters.open = restored.filtersOpen;
        }
        var isBackRestore = navType === 'back_forward' || Boolean(stored && stored.path === window.location.href);
        if (isBackRestore && typeof restored.scrollY === 'number' && restored.scrollY > 0 && !hasCursorResetBanner()) {
          pendingBackScrollY = restored.scrollY;
          scheduleScrollRestore(restored.scrollY);
        }
        replaceHistorySnapshot(window.location.href, {
          searchEntryId: currentEntryId,
          scrollY: typeof restored.scrollY === 'number' ? restored.scrollY : getCurrentScrollY(),
          filtersOpen: getFiltersOpen(),
        });
      } else {
        currentEntryId = createSearchEntryId();
        replaceHistorySnapshot(window.location.href, {
          searchEntryId: currentEntryId,
          scrollY: getCurrentScrollY(),
          filtersOpen: getFiltersOpen(),
        });
      }
    })();

    // 1. 顶部搜索表单提交
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      clearTimeout(debounceTimer);
      fetchSearch(buildUrlFromForm(), { historyMode: 'push' });
    });

    // 2. 搜索框 300ms 防抖自动检索（replaceState 避免逐字堆历史，保护中文输入法与焦点）
    if (queryInput) {
      queryInput.addEventListener('input', function () {
        if (isSyncingForm) return;
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(function () {
          fetchSearch(buildUrlFromForm(), { historyMode: 'replace' });
        }, 300);
      });
    }

    // 3. 仅搜标题、排序、日期范围变动即时刷新
    if (titleOnlyCheck) {
      titleOnlyCheck.addEventListener('change', function () {
        if (isSyncingForm) return;
        clearTimeout(debounceTimer);
        fetchSearch(buildUrlFromForm(), { historyMode: 'push' });
      });
    }
    if (sortSelect) {
      sortSelect.addEventListener('change', function () {
        if (isSyncingForm) return;
        clearTimeout(debounceTimer);
        userExplicitSort = true;
        fetchSearch(buildUrlFromForm(), { historyMode: 'push' });
      });
    }
    if (authorSelect) {
      authorSelect.addEventListener('change', function () {
        if (isSyncingForm) return;
        clearTimeout(debounceTimer);
        fetchSearch(buildUrlFromForm(), { historyMode: 'push' });
      });
    }
    if (authorRoleSelect) {
      authorRoleSelect.addEventListener('change', function () {
        if (isSyncingForm) return;
        clearTimeout(debounceTimer);
        fetchSearch(buildUrlFromForm(), { historyMode: 'push' });
      });
    }
    if (tagSelect) {
      tagSelect.addEventListener('change', function () {
        if (isSyncingForm) return;
        clearTimeout(debounceTimer);
        fetchSearch(buildUrlFromForm(), { historyMode: 'push' });
      });
    }
    [dateFromInput, dateToInput].forEach(function (dateEl) {
      if (!dateEl) return;
      dateEl.addEventListener('change', function () {
        if (isSyncingForm) return;
        clearTimeout(debounceTimer);
        fetchSearch(buildUrlFromForm({ days: null }), { historyMode: 'push' });
      });
    });

    // 4. 高级筛选面板内快捷时间委托、全部重置按钮与面板展开状态同步
    if (quickDaysContainer) {
      quickDaysContainer.addEventListener('click', function (e) {
        var ajaxLink = e.target.closest('.search-ajax-link');
        if (!ajaxLink) return;
        e.preventDefault();
        clearTimeout(debounceTimer);
        var href = ajaxLink.getAttribute('href');
        if (href) {
          fetchSearch(href, { historyMode: 'push' });
        }
      });
    }

    if (resetBtn) {
      resetBtn.addEventListener('click', function (e) {
        e.preventDefault();
        clearTimeout(debounceTimer);
        userExplicitSort = false;
        fetchSearch(resetBtn.getAttribute('href') || window.location.pathname, { historyMode: 'push' });
      });
    }

    if (advancedFilters) {
      advancedFilters.addEventListener('toggle', function () {
        saveCurrentHistorySnapshot();
      });
    }

    // 键盘 Esc：先让 Tom Select / Flatpickr 自行关闭下拉，无展开子浮层时再收起高级筛选并返回焦点
    document.addEventListener(
      'keydown',
      function (evt) {
        if (evt.key !== 'Escape' || !advancedFilters || !advancedFilters.open) return;
        if (document.querySelector('dialog[open]')) return;
        var themeMenu = document.querySelector('[data-theme-menu]');
        if (themeMenu && !themeMenu.hidden) return;
        if (hasOpenSubPopupInFilters()) return;
        evt.preventDefault();
        advancedFilters.open = false;
        if (advancedSummary && typeof advancedSummary.focus === 'function') {
          advancedSummary.focus();
        }
      },
      true
    );

    // 5. 动态区域内点击委托（分面、标签、年份、移除胶囊、扩大搜索、空态按钮、分页与结果链接快照）
    dynamicContainer.addEventListener('click', function (e) {
      var ajaxLink = e.target.closest('.search-ajax-link');
      var nextBtn = e.target.closest('.listing-page-next-btn');
      var prevBtn = e.target.closest('.listing-page-prev-btn');
      var pageNumBtn = e.target.closest('.listing-page-num-btn');
      var oldestBtn = e.target.closest('.listing-oldest-btn');

      if (ajaxLink) {
        e.preventDefault();
        clearTimeout(debounceTimer);
        if (ajaxLink.getAttribute('data-search-reset') === '1') {
          userExplicitSort = false;
        }
        var focusKind = '';
        var focusTypeKey = '';
        if (ajaxLink.classList.contains('search-pill-remove') || ajaxLink.classList.contains('search-clear-all')) {
          focusKind = 'filter-remove';
        } else if (ajaxLink.classList.contains('search-type-tab')) {
          focusKind = 'type-tab';
          focusTypeKey = ajaxLink.getAttribute('data-search-type') || '';
        }
        var href = ajaxLink.getAttribute('href');
        if (href) {
          fetchSearch(href, { historyMode: 'push', focusKind: focusKind, focusTypeKey: focusTypeKey });
        }
      } else if (nextBtn) {
        e.preventDefault();
        clearTimeout(debounceTimer);
        var nextPage = nextBtn.getAttribute('data-page');
        var nextCursor = nextBtn.getAttribute('data-cursor');
        if (nextPage) {
          fetchSearch(
            buildUrlWithOverrides({ page: nextPage, cursor: null, seek_date: null, seek_direction: null }),
            { historyMode: 'push', focusKind: 'pagination' }
          );
        } else if (nextCursor) {
          fetchSearch(
            buildUrlWithOverrides({ cursor: nextCursor, page: null, seek_date: null, seek_direction: null }),
            { historyMode: 'push', focusKind: 'pagination' }
          );
        }
      } else if (prevBtn) {
        e.preventDefault();
        clearTimeout(debounceTimer);
        var prevPage = prevBtn.getAttribute('data-page');
        var prevCursor = prevBtn.getAttribute('data-cursor');
        if (prevPage) {
          fetchSearch(
            buildUrlWithOverrides({ page: prevPage, cursor: null, seek_date: null, seek_direction: null }),
            { historyMode: 'push', focusKind: 'pagination' }
          );
        } else if (prevCursor) {
          fetchSearch(
            buildUrlWithOverrides({ cursor: prevCursor, page: null, seek_date: null, seek_direction: null }),
            { historyMode: 'push', focusKind: 'pagination' }
          );
        }
      } else if (pageNumBtn) {
        e.preventDefault();
        clearTimeout(debounceTimer);
        var pageVal = pageNumBtn.getAttribute('data-page');
        if (pageVal) {
          fetchSearch(
            buildUrlWithOverrides({ page: pageVal, cursor: null, seek_date: null, seek_direction: null }),
            { historyMode: 'push', focusKind: 'pagination' }
          );
        }
      } else if (oldestBtn) {
        e.preventDefault();
        clearTimeout(debounceTimer);
        fetchSearch(
          buildUrlWithOverrides({ seek_direction: 'oldest', cursor: null, page: null, seek_date: null }),
          { historyMode: 'push', focusKind: 'pagination' }
        );
      } else {
        var navLink = e.target.closest('a[href]');
        if (navLink) {
          saveCurrentHistorySnapshot();
        }
      }
    });

    // 6. 分页区跳页与日期定位表单委托提交
    dynamicContainer.addEventListener('submit', function (e) {
      var jumpForm = e.target.closest('.listing-jump-page-form');
      var seekForm = e.target.closest('.listing-seek-date-form');
      if (jumpForm) {
        e.preventDefault();
        clearTimeout(debounceTimer);
        var pInput = jumpForm.querySelector('input[name="page"]');
        var pVal = pInput ? pInput.value.trim() : '';
        if (pVal) {
          fetchSearch(
            buildUrlWithOverrides({ page: pVal, cursor: null, seek_date: null, seek_direction: null }),
            { historyMode: 'push', focusKind: 'pagination' }
          );
        }
      } else if (seekForm) {
        e.preventDefault();
        clearTimeout(debounceTimer);
        var dInput = seekForm.querySelector('input[name="seek_date"]');
        var dVal = dInput ? dInput.value.trim() : '';
        if (dVal) {
          fetchSearch(
            buildUrlWithOverrides({ seek_date: dVal, cursor: null, page: null, seek_direction: null }),
            { historyMode: 'push', focusKind: 'pagination' }
          );
        }
      }
    });

    // 7. 离页快照、bfcache 保持与浏览器前进 / 后退恢复
    window.addEventListener('pagehide', function () {
      saveCurrentHistorySnapshot();
    });

    window.addEventListener('pageshow', function (event) {
      if (event && event.persisted) {
        // bfcache 命中：保留原 DOM 与滚动位置，不重复发 AJAX
        clearTimeout(debounceTimer);
        setLoading(false);
        return;
      }
      if (pendingBackScrollY !== null && !hasCursorResetBanner()) {
        var y = pendingBackScrollY;
        pendingBackScrollY = null;
        scheduleScrollRestore(y);
      }
    });

    window.addEventListener('popstate', function (event) {
      clearTimeout(debounceTimer);
      if (activeAbortController) {
        activeAbortController.abort();
      }
      userExplicitSort = Boolean(new URLSearchParams(window.location.search).get('sort'));
      var rawState = event && event.state && typeof event.state === 'object' ? event.state : null;
      var stored = rawState && rawState.searchEntryId ? readStoredState(rawState.searchEntryId) : null;
      var targetState = stored || rawState;
      currentEntryId = (targetState && targetState.searchEntryId) || createSearchEntryId();
      if (advancedFilters) {
        advancedFilters.open = Boolean(targetState && targetState.filtersOpen);
      }
      var targetScrollY =
        targetState && typeof targetState.scrollY === 'number' ? targetState.scrollY : 0;
      fetchSearch(window.location.href, {
        historyMode: 'none',
        forceSyncQuery: true,
        restoreScrollY: targetScrollY,
      });
    });
  });
})();
