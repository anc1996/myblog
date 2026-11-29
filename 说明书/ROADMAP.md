# myblog 当前未完成事项与上线推进路线图（唯一待办总表）

> **更新日期**：2026-11-29
> **规则**：全项目所有“还没做、待验证、准备上线再做”的事项**只维护在这 1 份文件**。每完成一项立即划掉并同步到对应 `architecture/` 或 `operations/` 活文档。

---

## 一、 正式上线切站前必做（P0，当前仅剩上线期实操）

*(说明：早期规划的 P0-1 公开权限收口、P0-2 ETL 安全护栏、P0-3 三库联合备份恢复演练、P0-4 原生生产配置均已完成并推送至 `origin/main`。)*

- [ ] **1. 正式服务器 Nginx + HTTPS + 受控媒体代理实测（原第 5 步）**
  - 按 `infra/deploy/nginx-myblog.conf.example` 配置线上 HTTPS 与内部 `location /internal-rustfs/`（带私有 S3 SigV4 代理）；
  - 开启 `USE_X_ACCEL_REDIRECT=True` 后实测：受限图片/文档/音视频未登录 403、已授权大视频拖动进度条返回 HTTP `206`（越界返回 `416`）；
  - 切流前在目标生产 PostgreSQL 上重跑一次并发回归测试。
- [ ] **2. 正式生产环境密钥与初始化配置**
  - 生成生产专用 `DJANGO_SECRET_KEY` 与 **`CONTENT_AI_ENCRYPTION_KEYS`**（`python manage.py generate_ai_encryption_key`），并与数据库备份分开保存；
  - 执行 `migrate`、`setup_author_roles`、`init_ai_prompt_presets --with-bindings` 与 `collectstatic`；
  - 若需正式切入旧站 `wagtailblog3` 最新生产数据，先授权从 `192.168.20.2` 重新导出 v2 快照，再按 `operations/02_旧站数据迁入_ETL实操手册.md` 执行 `--dry-run` → `--apply` → `--reconcile`。
- [x] **3. 旧站 1 处未上传本地截图已处置完成**
  - 已从暂存库（`:8001`）《二十大报告》（`page_id=328` / 旧 `page_id=448`）正文中删除无效本地截图行并重新发布（`live_revision_id=1273`）。

---

## 二、 运营与体验收尾（P1，上线前后陆续补齐）

*(说明：原 P1-1 测试隔离 447/447、P1-3 前端样式清理与 404/500 中文化、AI 创作助手第 1–3 期、音视频 4GB 零 OOM 流式 Range 206 + 连接池防泄漏、四格式字幕/歌词/会议转写、4GB 大文件 8 MiB 分片断点续传与后台「音视频中心」三栏统一工作台均已完成并推送。)*

- [ ] **1. 数据分析定时结算与真实流量验收（原第 9 步）**
  - 在生产服务器配置 `cron` / `systemd timer` 每日定时运行 `python -B manage.py settle_analytics --settings=myblog.settings.production`；
  - 在真实多日访问流量与批量告警/排行快照数据下观察后台 `/admin/analytics/alerts/`、`/admin/analytics/rankings/` 及 `discovery/query.py` 检索排序耗时。
- [ ] **2. 跨设备真机与手工交互补测（原第 7 步）**
  - 真实 iPhone / iPad Safari 与桌面 Firefox 实测站内 MP3/MP4 音视频播放、进度条拖动、视频 CC 字幕切换与音频同步字幕/歌词面板；
  - 后台手工测试 StreamField 积木复制/拖动排序、栏目 `header_layout` 与首页 `masthead_layout` 切换；
  - 临时在测试文章开启受控访客评论，走一遍“游客昵称 + 图形验证码 + 禁外链 + 日配额”；
  - 在 Windows 实操打包后的 Markdown 导入 GUI + 真实 AI 通道导一篇长文。
- [x] **3. 4GB 大文件后台分片断点续传与配额护栏（音视频第 2 期已完成）**
  - 已落地 `site_settings.MediaUploadSettings`（全局单例 GiB/MiB 后台软配额 + `.env` 10 GiB 硬上限双层护栏）、`media_library.MediaUploadSession` 与 RustFS 8 MiB S3 Multipart 断点续传（含 MP3 大封面 ID3v2 与非 FastStart MP4 容器校验）及 `cleanup_abandoned_media_uploads` 清理命令（原提案已归档至 `说明书/archive/`）。

---

## 三、 远期按需扩展与本地临时产物清理（P2，不急着做）

- [ ] **远期可选功能（按实际需求决定是否立项）**：
  - SMTP 邮箱验证与找回密码；
  - `/u/<username>/` 公开会员个人主页、读者自助申请成为作者；
  - 第三方登录（GitHub / 微信等）；
  - 访客自定义多套色板；
  - 站内音视频按需轻转码（如装好 `ffmpeg` 后开启 `.wma/.ape` 转码与 `.flv/.mkv` 无损换壳）与 HLS 切片播放（四格式外挂字幕/歌词/会议记录、4GB 分片续传与后台音视频中心已完成）。
- [ ] **本地临时产物清理（确认不再需要时由你授权清理）**：
  - `output/` 下的历史演示 HTML 与快照产物、`process_artifacts/` 过程目录；
  - 暂存测试全部结束后，按需决定是否销毁 `myblog_staging` 暂存库与暂存桶。
