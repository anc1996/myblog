// 入口引导与启动错误边界
(function bootstrapMyblogImporter() {
    'use strict';
    try {
        mountUserscriptUI();
    } catch (err) {
        console.error('[myblog-userscript] bootstrap failed:', err);
        const notice = document.createElement('div');
        notice.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;max-width:380px;padding:10px 14px;border:1px solid #b91c1c;border-radius:8px;background:#fff1f2;color:#881337;font:13px/1.5 system-ui,sans-serif;';
        notice.textContent = `myblog 导入脚本启动异常：${String(err && err.message ? err.message : err).slice(0, 180)}`;
        (document.body || document.documentElement).appendChild(notice);
    }
})();
