/**
 * Wagtail 全站层级列表与多维检索前端控制器 (ListingController)
 * 落实 D3-A: 首屏 SSR 保证 SEO，筛选与翻页走 AJAX 局部更新并同步 URL (history.pushState)
 * 焦点保护: 保持搜索输入框 (<input name="q">) 外部常驻，绝不重绘输入框，杜绝打断拼音输入法与失焦。
 */
(function () {
  'use strict';

  document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('listing-filter-form');
    const resultsContainer = document.getElementById('listing-results-container');
    const queryInput = document.getElementById('listing-query-input');
    const cursorInput = document.getElementById('listing-cursor-input');
    const resetBtn = document.getElementById('listing-reset-btn');
    const statusRegion = document.querySelector('[data-listing-status]');
    const fetchErrorBox = document.querySelector('[data-listing-error]');

    if (!form || !resultsContainer) {
      return;
    }

    const descendantsDefault = form.getAttribute('data-descendants-default') === '1';
    let debounceTimer = null;
    let activeAbortController = null;
    let activeRequestSeq = 0;
    let isSyncingFromUrl = false;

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

    function extractResultsPayload(rawHtml) {
      const parser = new DOMParser();
      const parsedDoc = parser.parseFromString(typeof rawHtml === 'string' ? rawHtml : '', 'text/html');
      // 后端片段包含根级 #listing-results-container，仅取其子节点替换内部，避免嵌套重复 ID
      const nestedContainer = parsedDoc.body.querySelector('#listing-results-container');
      const sourceRoot = nestedContainer || parsedDoc.body;
      const fragment = document.createDocumentFragment();
      while (sourceRoot.firstChild) {
        fragment.appendChild(document.adoptNode(sourceRoot.firstChild));
      }
      if (nestedContainer) {
        return {
          fragment: fragment,
          listingMode: nestedContainer.getAttribute('data-listing-mode'),
          defaultSort: nestedContainer.getAttribute('data-default-sort'),
        };
      }
      return {
        fragment: fragment,
        listingMode: null,
        defaultSort: null,
      };
    }

    function getDefaultSort(sortSelect) {
      const fallback = sortSelect && sortSelect.options.length > 0
        ? sortSelect.options[0].value
        : 'authored_desc';
      const candidates = [
        form.getAttribute('data-default-sort'),
        sortSelect ? sortSelect.getAttribute('data-default-sort') : null,
        resultsContainer.getAttribute('data-default-sort'),
      ];
      for (let i = 0; i < candidates.length; i += 1) {
        const candidate = (candidates[i] || '').trim();
        if (!candidate) continue;
        if (!sortSelect || Array.from(sortSelect.options).some(function (opt) { return opt.value === candidate; })) {
          return candidate;
        }
      }
      return fallback;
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

    function buildStatusText(data) {
      const emptyTitle = resultsContainer.querySelector('.listing-empty-title');
      if (emptyTitle) {
        return emptyTitle.textContent.replace(/\s+/g, ' ').trim();
      }
      if (data && typeof data.count_label === 'string' && data.count_label) {
        return `已更新列表，${data.count_label}`;
      }
      if (data && typeof data.total_count === 'number') {
        return data.total_count > 0 ? `已更新列表，共 ${data.total_count} 项内容` : '未找到符合条件的内容';
      }
      return '列表已更新';
    }

    function restoreFocusAfterSwap(focusContext) {
      if (!focusContext || !focusContext.shouldRestore) return;
      const target =
        resultsContainer.querySelector('.listing-card-title a, .study-toc-title-link, .ref-item-title, .listing-items a[href]') ||
        resultsContainer.querySelector('.listing-empty-actions a, .listing-empty-state') ||
        resultsContainer;
      focusElementSafely(target);
    }

    function parseBoolParam(rawVal, defaultVal) {
      if (rawVal === null || rawVal === '') {
        return defaultVal;
      }
      const normalized = rawVal.trim().toLowerCase();
      return !(normalized === '0' || normalized === 'false' || normalized === 'no' || normalized === 'off');
    }

    function syncFormFromUrl(targetUrl) {
      const parsedUrl = new URL(targetUrl, window.location.origin);
      const params = parsedUrl.searchParams;
      isSyncingFromUrl = true;
      try {
        if (queryInput) {
          queryInput.value = params.get('q') || '';
        }
        if (cursorInput) {
          cursorInput.value = params.get('cursor') || '';
        }

        const titleOnlyCheck = form.querySelector('#title-only-check') || form.querySelector('input[name="title_only"]');
        if (titleOnlyCheck) {
          titleOnlyCheck.checked = parseBoolParam(params.get('title_only'), false);
        }

        const descendantsCheck = form.querySelector('#include-descendants-check') || form.querySelector('input[name="include_descendants"]');
        if (descendantsCheck) {
          descendantsCheck.checked = parseBoolParam(params.get('include_descendants'), descendantsDefault);
        }

        const sortSelect = form.querySelector('#listing-sort-select') || form.querySelector('select[name="sort"]');
        if (sortSelect) {
          const defaultSortOption = getDefaultSort(sortSelect);
          const rawSort = params.get('sort') || defaultSortOption;
          const hasOption = Array.from(sortSelect.options).some(function (opt) {
            return opt.value === rawSort;
          });
          const nextSort = hasOption ? rawSort : defaultSortOption;
          sortSelect.value = nextSort;
          if (sortSelect.tomselect) {
            sortSelect.tomselect.setValue(nextSort, true);
          }
        }

        ['date_from', 'date_to'].forEach(function (fieldName) {
          const input = form.querySelector(`input[name="${fieldName}"]`);
          if (!input) return;
          const nextDate = params.get(fieldName) || '';
          input.value = nextDate;
          if (input._flatpickr) {
            if (nextDate) {
              input._flatpickr.setDate(nextDate, false);
            } else {
              input._flatpickr.clear(false);
            }
          }
        });

        const handledNames = new Set(['q', 'cursor', 'view', 'title_only', 'include_descendants', 'sort', 'date_from', 'date_to']);
        form.querySelectorAll('input[name], select[name]').forEach(function (el) {
          const name = el.getAttribute('name');
          if (!name || handledNames.has(name) || el.type === 'hidden') return;
          if (el.type === 'checkbox') {
            el.checked = parseBoolParam(params.get(name), false);
          } else if (el.tagName === 'SELECT') {
            const val = params.get(name) || '';
            el.value = val;
            if (el.tomselect) {
              el.tomselect.setValue(val, true);
            }
          } else {
            el.value = params.get(name) || '';
          }
        });
      } finally {
        isSyncingFromUrl = false;
      }
    }

    function setLoadingState(isLoading) {
      resultsContainer.classList.toggle('is-listing-loading', Boolean(isLoading));
      if (isLoading) {
        resultsContainer.setAttribute('aria-busy', 'true');
      } else {
        resultsContainer.removeAttribute('aria-busy');
      }
    }

    function fetchListing(url, pushState = true, options = null) {
      const opts = options || {};
      const activeEl = document.activeElement;
      const focusContext = {
        shouldRestore: Boolean(opts.restoreFocus || (activeEl && resultsContainer.contains(activeEl))),
      };

      if (activeAbortController) {
        activeAbortController.abort();
      }
      activeAbortController = new AbortController();
      const seq = ++activeRequestSeq;

      clearFetchError();
      // 使用语义类切换加载态，避免内联样式残留
      setLoadingState(true);

      fetch(url, {
        headers: {
          'X-Listing-Response': 'fragment-v1',
          'X-Requested-With': 'XMLHttpRequest',
        },
        signal: activeAbortController.signal,
      })
        .then(response => {
          if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
          }
          return response.json();
        })
        .then(data => {
          if (seq !== activeRequestSeq) return;
          if (!data || typeof data.html !== 'string') {
            throw new Error('Invalid listing fragment payload');
          }
          setLoadingState(false);
          clearFetchError();
          const extracted = extractResultsPayload(data.html);
          resultsContainer.replaceChildren(extracted.fragment);
          if (extracted.listingMode) {
            resultsContainer.setAttribute('data-listing-mode', extracted.listingMode);
          }
          if (extracted.defaultSort) {
            resultsContainer.setAttribute('data-default-sort', extracted.defaultSort);
            form.setAttribute('data-default-sort', extracted.defaultSort);
            const sortSelect = form.querySelector('#listing-sort-select') || form.querySelector('select[name="sort"]');
            if (sortSelect) {
              sortSelect.setAttribute('data-default-sort', extracted.defaultSort);
            }
          }

          const totalStatEl = document.querySelector('[data-listing-total-stat]');
          if (totalStatEl) {
            if (typeof data.count_label === 'string' && data.count_label) {
              totalStatEl.textContent = data.count_label;
            } else if (typeof data.total_count === 'number') {
              totalStatEl.textContent = `共 ${data.total_count} 项内容`;
            }
          }

          if (window.MyblogUI && typeof window.MyblogUI.mount === 'function') {
            window.MyblogUI.mount(resultsContainer);
          }
          if (window.MyBlogStudyTocProgress && typeof window.MyBlogStudyTocProgress.mount === 'function') {
            window.MyBlogStudyTocProgress.mount(resultsContainer);
          }

          announceStatus(buildStatusText(data));
          restoreFocusAfterSwap(focusContext);

          if (pushState && data.canonical_url) {
            const targetUrl = new URL(url, window.location.origin);
            window.history.pushState({ path: targetUrl.href }, '', targetUrl.href);
          }
        })
        .catch(err => {
          if (err.name === 'AbortError') return;
          if (seq !== activeRequestSeq) return;
          setLoadingState(false);
          showFetchError('列表加载失败，已保留当前内容，请稍后重试。');
          console.error('Listing fetch failed:', err);
        });
    }

    function buildUrlFromForm(newCursor = null, extraOverrides = null) {
      const formData = new FormData(form);
      // 显式双向编码 include_descendants：与默认值一致时省略参数，不一致时显式传 1 或 0
      const descendantsCheck = form.querySelector('#include-descendants-check') || form.querySelector('input[name="include_descendants"]');
      if (descendantsCheck) {
        const isChecked = descendantsCheck.checked;
        if (isChecked === descendantsDefault) {
          formData.delete('include_descendants');
        } else {
          formData.set('include_descendants', isChecked ? '1' : '0');
        }
      }

      const curPs = new URLSearchParams(window.location.search).get('page_size');
      if (curPs && !formData.has('page_size')) {
        formData.set('page_size', curPs);
      }
      if (newCursor) {
        formData.set('cursor', newCursor);
      } else {
        formData.delete('cursor');
      }
      if (extraOverrides) {
        Object.keys(extraOverrides).forEach(function (k) {
          if (extraOverrides[k] === null || extraOverrides[k] === '') {
            formData.delete(k);
          } else {
            formData.set(k, extraOverrides[k]);
          }
        });
      }

      const params = new URLSearchParams();
      for (const [key, value] of formData.entries()) {
        if (value !== '' && value !== null) {
          params.append(key, value);
        }
      }
      const baseUrl = form.getAttribute('action') || window.location.pathname;
      const qs = params.toString();
      return qs ? `${baseUrl}?${qs}` : baseUrl;
    }

    // 1. 表单提交（拦截回车与点击搜索）
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      if (cursorInput) cursorInput.value = '';
      const url = buildUrlFromForm(null);
      fetchListing(url, true);
    });

    // 2. 搜索输入框 300ms 防抖自动检索（绝不触发 DOM 替换以保护 IME 中文输入法）
    if (queryInput) {
      queryInput.addEventListener('input', function () {
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(function () {
          if (cursorInput) cursorInput.value = '';
          const url = buildUrlFromForm(null);
          fetchListing(url, true);
        }, 300);
      });
    }

    // 3. 复选框与下拉筛选变动立即触发刷新
    form.querySelectorAll('input[type="checkbox"], select, input[type="date"], input[data-ui-date]').forEach(function (el) {
      el.addEventListener('change', function () {
        if (isSyncingFromUrl) return;
        if (cursorInput) cursorInput.value = '';
        const url = buildUrlFromForm(null);
        fetchListing(url, true);
      });
    });

    if (resetBtn) {
      resetBtn.addEventListener('click', function (e) {
        const href = resetBtn.getAttribute('href');
        if (!href) return;
        e.preventDefault();
        clearTimeout(debounceTimer);
        syncFormFromUrl(href);
        fetchListing(href, true, { restoreFocus: true });
      });
    }

    // 4. 事件委托处理分页上一页 / 下一页 / 页码 / 最早一批
    document.addEventListener('click', function (e) {
      const expandBtn = e.target.closest('.listing-expand-descendants-btn');
      if (expandBtn && resultsContainer.contains(expandBtn)) {
        e.preventDefault();
        const descendantsCheck = form.querySelector('#include-descendants-check') || form.querySelector('input[name="include_descendants"]');
        if (descendantsCheck) {
          descendantsCheck.checked = true;
        }
        if (cursorInput) cursorInput.value = '';
        const overrides = { page: null, seek_date: null, seek_direction: null };
        if (!descendantsCheck && !descendantsDefault) {
          overrides.include_descendants = '1';
        }
        const url = buildUrlFromForm(null, overrides);
        fetchListing(url, true, { restoreFocus: true });
        return;
      }

      const nextBtn = e.target.closest('.listing-page-next-btn');
      const prevBtn = e.target.closest('.listing-page-prev-btn');
      const pageNumBtn = e.target.closest('.listing-page-num-btn');
      const oldestBtn = e.target.closest('.listing-oldest-btn');

      if (nextBtn) {
        e.preventDefault();
        const pageVal = nextBtn.getAttribute('data-page');
        const cursorVal = nextBtn.getAttribute('data-cursor');
        if (pageVal) {
          const url = buildUrlFromForm(null, { page: pageVal, seek_date: null, seek_direction: null });
          fetchListing(url, true, { restoreFocus: true });
        } else if (cursorVal) {
          const url = buildUrlFromForm(cursorVal);
          fetchListing(url, true, { restoreFocus: true });
        }
      } else if (prevBtn) {
        e.preventDefault();
        const pageVal = prevBtn.getAttribute('data-page');
        const cursorVal = prevBtn.getAttribute('data-cursor');
        if (pageVal) {
          const url = buildUrlFromForm(null, { page: pageVal, seek_date: null, seek_direction: null });
          fetchListing(url, true, { restoreFocus: true });
        } else if (cursorVal) {
          const url = buildUrlFromForm(cursorVal);
          fetchListing(url, true, { restoreFocus: true });
        }
      } else if (pageNumBtn) {
        e.preventDefault();
        const pageVal = pageNumBtn.getAttribute('data-page');
        if (pageVal) {
          const url = buildUrlFromForm(null, { page: pageVal, seek_date: null, seek_direction: null });
          fetchListing(url, true, { restoreFocus: true });
        }
      } else if (oldestBtn) {
        e.preventDefault();
        const url = buildUrlFromForm(null, { seek_direction: 'oldest', page: null, seek_date: null });
        fetchListing(url, true, { restoreFocus: true });
      }
    });

    // 4.5 分页区跳页与日期定位表单委托提交
    document.addEventListener('submit', function (e) {
      const jumpForm = e.target.closest('.listing-jump-page-form');
      const seekForm = e.target.closest('.listing-seek-date-form');
      if (jumpForm && resultsContainer.contains(jumpForm)) {
        e.preventDefault();
        const pInput = jumpForm.querySelector('input[name="page"]');
        const pVal = pInput ? pInput.value.trim() : '';
        if (pVal) {
          const url = buildUrlFromForm(null, { page: pVal, seek_date: null, seek_direction: null });
          fetchListing(url, true, { restoreFocus: true });
        }
      } else if (seekForm && resultsContainer.contains(seekForm)) {
        e.preventDefault();
        const dInput = seekForm.querySelector('input[name="seek_date"]');
        const dVal = dInput ? dInput.value.trim() : '';
        if (dVal) {
          const url = buildUrlFromForm(null, { seek_date: dVal, page: null, seek_direction: null });
          fetchListing(url, true, { restoreFocus: true });
        }
      }
    });

    // 5. 监听浏览器前进/后退 (popstate)
    window.addEventListener('popstate', function () {
      syncFormFromUrl(window.location.href);
      fetchListing(window.location.href, false);
    });
  });
})();
