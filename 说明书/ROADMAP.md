# myblog 当前未完成事项与上线推进路线图（唯一待办总表）

> **更新日期**：2026-12-03（已落地 `192.168.20.5:6060` 宝塔 Nginx + uWSGI + RustFS 加速生产环境，并完成冗余暂存/旧测试库清理）
> **规则**：全项目所有“还没做、待验证、准备上线再做”的事项**只维护在这 1 份文件**。每完成一项立即划掉并同步到对应 `architecture/` 或 `operations/` 活文档。

---

## 一、 正式上线切站前必做（P0，当前仅剩上线期实操）

*(说明：早期规划的 P0-1 公开权限收口、P0-2 ETL 安全护栏、P0-3 三库联合备份恢复演练、P0-4 原生生产配置，以及旧站《二十大报告》1 处无效本地截图清理均已完成并推送至 `origin/main`。)*
*(2026-12-02 更新：`192.168.20.5:6060` 纯局域网生产环境已完成以 `myblog_staging` 为源的三库全量克隆、最小权限四角色建库、`CONTENT_AI_ENCRYPTION_KEYS` 密钥轮换、`setup_author_roles`、`init_ai_prompt_presets`、`collectstatic`、Nginx + uWSGI + `myblog.service` 上线及 Range 206/416 流式实测；以下 P0 仅在未来切公网 HTTPS 时适用。)*

- [x] **1. 局域网原生生产环境部署、密钥初始化与三库全量克隆（`192.168.20.5:6060`，2026-12-02 已完成）**
  - 独立 Conda 环境 `/root/anaconda3/envs/myblog-production`、`myblog_prod` 最小权限四角色 + MongoDB `myblog_prod` + RustFS `myblog-prod`（公有只读）+ Redis DB 5；
  - 已完成 `CONTENT_AI_ENCRYPTION_KEYS` 生产密钥轮换、`setup_author_roles`、`init_ai_prompt_presets --with-bindings`、`collectstatic`、`reconcile_cross_storage --audit`（1,269 页 0 异常）与 `myblog.service` + Nginx `:6060` 流式 Range `206/416` 实测；
  - 已清空旧 Markdown 导入 Token/配对码（按需在生产后台重新生成）并删除 `staging_admin`。
- [ ] **2. 公网 HTTPS 化（如未来对外网开放时执行）**
  - 配置域名与 TLS 证书，将 `/etc/myblog/.env.production` 中 `DJANGO_SECURE_SSL_REDIRECT` / `SESSION_COOKIE_SECURE` / `CSRF_COOKIE_SECURE` / `SECURE_HSTS_SECONDS` 切回 HTTPS 强校验；
  - 按需评估是否收紧 RustFS 私有桶并配置内网 S3 SigV4 代理 + `USE_X_ACCEL_REDIRECT=True`。

---

## 二、 运营与体验收尾（P1，上线前后陆续补齐）

页面列表「更多」菜单的评论与分析入口、两页之间的单篇跳转与返回链接已实现，无数据库改动。当前实现见 [内容发现、检索与互动治理实现](architecture/02_内容发现_检索与互动治理实现.md)。

- [x] **博客正文图片原位缩放：开发站验收完成（2026-12-05）**
  - 《第七章 图形推理之常考规律》草稿已核对桌面拖动、手机尺寸操作和还原；点击图片仍打开原全屏灯箱。上线只更新静态资源与模板，不涉及数据库迁移或草稿发布。

- [ ] **交互式 HTML：整章开发试导与正式使用**
  - 生产导入仍待验证私有媒体交付。当前 `myblog-prod` 桶允许匿名读取对象；即使草稿在 Django 内不可公开预览，也不得把新草稿图片传到可直读的桶。不得为了这批草稿修改既有文章的媒体访问策略。
  - 圆锥开发草稿已验证源码入库和可操作预览；2026-12-07 开发草稿 `4584` 已验证整章正文、129 张图片和 2 个已审核演示通过客户端导入；其余 17 处为当时的待审核占位。2026-12-07 新建完整开发草稿 `4585`（修订 `5513`），核对 19 份源码摘要、129 张图片加载与 19 个隔离框，实测桌面例题 22 和手机例题 11 的放大交互；保留旧草稿。正式发布与生产启用另行审批。

- [ ] **存量文章 Markdown 排版整理**
  - 按 [Markdown 文章排版规范](operations/05_Markdown文章排版规范.md) 先试排、核对原文与预览，再按获批的批次处理；「公文材料」父页与非「行测」子树不改正文。
  - 分开验收共享渲染器和生产文章修订；未确认的公式、已有草稿或发布冲突单列复核，不覆盖原版。
  - 渲染器上线前，先核对《年龄问题》中多写的行内公式结束符（以 `$$` 结束）；新版不再把这种不配对的写法当成公式。

- [ ] **博客 AI 元数据：真实模型与生产模板复核**
  - 开发验证：后台编辑与博客导入共用选材和输出规则。正文核验、章节标签补选和讲话文体保护落地后，120 项定向与集成回归通过。前端未改动，上一阶段真实浏览器已用合成编辑器夹具验证桌面和 `390x844` 浅、深主题。见 [AI 实现手册](architecture/05_AI创作助手与Markdown导入实现.md) 和[归档方案](archive/2026-12-08_博客AI元数据生成改进方案.md)。
  - 样本验收：首次实测发现无关标签，收紧证据后曾把《第九章》的合理候选全筛掉；再由后端从已发送正文寻找可核验的小节依据。最终开发渠道配置的 `gemini-3.5-flash-lite` 对朱德纪念讲话生成 198 字简介和 5 个相关标签，对《第九章》生成 202 字简介和 3 个相关标签，各一次调用（约 3.8、4.4 秒）。问题样本中的无关标签未再出现；《第九章》选材覆盖 8/8 个已识别章节，简介未透露具体题目答案。
  - 生产模板已按授权更新：「理论学习文库」「政治要件与重要部署」「公文材料与行测学习」的简介、标签提示由 v1 更新到 v2，标题、SEO、模型和绑定不变。当前三套都未配置自动绑定；手动选择才使用新版提示。线上博客接口已返回新策略描述，但静态清单仍指向不含新采集逻辑的编辑器 JS，须另行授权同步静态资源并实测；本次未部署或修改文章。
  - 待按需扩大样本，检查桌面、CLI 和浏览器扩展客户端，并确认是否对指定栏目配置模板自动绑定。博客数值上限继续由应用决定，不为共用模板写死。

*(说明：以下功能均已开发验收：测试隔离与全量回归、前端视觉收尾与 404/500 中文化、AI 创作助手第 1–3 期与全站 AI 标签词库去噪、音视频 4GB 零 OOM 流式 Range 206 + 四格式字幕/歌词 + 8 MiB 分片断点续传 + 配额护栏 + 后台「音视频中心」三栏工作台、社交媒体 14 平台自动图标识别与数据分析漏斗抽屉修复、Windows 桌面 Markdown 导入 `.exe` 动态字段/AI 模板/批量导入升级、AdGuard/油猴浏览器扩展脚本 `v1.0.5` 与专门维护手册、以及层级列表平层默认 / `?view=children` 文章下钻子列表 / 跨族嵌套与 C 级受限作者权限收口。)*

- [x] **0. 层级列表平层默认、文章下钻子列表（`?view=children`）与跨族嵌套扩展（2026-12-03 已实施并验收）**
  - 零新表、零迁移；全站 `*IndexPage` 默认平层、平层搜索一键含下级切换与 `popstate` 恢复、卡片 `direct_child_count` `>` 下钻与纯只读 `?view=children` 统一视图、正文双入口、`GuidePage`/`PortfolioIndexPage`/`ProjectPage` 与 `BlogPage` 跨族嵌套及多类型标签、以及 C 级受限作者全链路权限与回收站锁顺序加固均已落地；
  - 已通过 WSL2（Django 5.2.8 + Wagtail 8.0）82 项定向及关联回归测试、Playwright 桌面与 `390x844` 手机浅/深双主题渲染验收；现行实现已并入 [architecture/02_内容发现_检索与互动治理实现.md](architecture/02_内容发现_检索与互动治理实现.md) 与 [architecture/04_会员体系_权限隔离与安全边界.md](architecture/04_会员体系_权限隔离与安全边界.md)，原设计方案已归档至 [archive/层级列表平层默认与文章下钻子列表设计方案.md](archive/层级列表平层默认与文章下钻子列表设计方案.md)。

- [ ] **1. 数据分析定时结算与真实流量验收（原第 9 步）**
  - [x] 已配置并启用 `myblog-analytics-settle.timer` / `myblog-analytics-settle.service`（每日 `02:15` 自动运行 `settle_analytics`，已手工触发实测通过）；
  - [ ] 待在真实多日访问流量与批量告警/排行快照数据下观察后台 `/admin/analytics/alerts/`、`/admin/analytics/rankings/` 及 `discovery/query.py` 检索排序耗时。
- [ ] **2. 跨设备真机与手工交互补测（原第 7 步）**
  - 真实 iPhone / iPad Safari 与桌面 Firefox 实测站内 MP3/MP4 音视频播放、进度条拖动、视频 CC 字幕切换与音频同步字幕/歌词面板；
  - 后台手工测试 StreamField 积木复制/拖动排序、栏目 `header_layout` 与首页 `masthead_layout` 切换；已预览首页 `visual_banner` 的桌面和 390px 手机明暗样式，后台切换仍待补测。
  - 临时在测试文章开启受控访客评论，走一遍“游客昵称 + 图形验证码 + 禁外链 + 日配额”。
- [x] **3. 原生备份脚本适配与生产每周定时备份（2026-12-02 已完成）**
  - `scripts/backup_restore_drill.py` 已支持 `--backend auto|native|docker`、`--backup-root` + `--keep-last` 轮转与恢复演练管理员覆写；已完成首次 `myblog_prod` 原生备份 + 隔离恢复演练（`passed=true`）并启用 `myblog-backup.timer`（每周日 `03:15`，新备份成功后自动清理旧备份，仅保留最近 1 份）。

---

## 三、 远期按需扩展与本地临时产物清理（P2，不急着做）

- [ ] **远期可选功能（按实际需求决定是否立项）**：
  - 交互式 HTML 共享引擎抽离（如 `/var/lib/myblog/embed-runtime/spatial-3d/v1/` 公共 3D 渲染库，不进 Git 仓库；`/embed-runtime/` 底座与 CSP 白名单已就绪）；
  - SMTP 邮箱验证与找回密码；
  - `/u/<username>/` 公开会员个人主页、读者自助申请成为作者；
  - 第三方登录（GitHub / 微信等）；
  - 访客自定义多套色板；
  - 站内音视频按需轻转码（如装好 `ffmpeg` 后开启 `.wma/.ape` 转码与 `.flv/.mkv` 无损换壳）与 HLS 切片播放（四格式外挂字幕/歌词/会议记录、4GB 分片续传与后台音视频中心已完成）。
- [x] **本地临时产物与冗余数据库清理（2026-12-02 ～ 2026-12-03 已完成）**：
  - 已在完成生产首份三库冷备及恢复演练后，彻底清理 `process_artifacts/`、`output/`、`.env.staging`、`myblog_staging`（PG / Mongo / RustFS / Redis DB 2）、过时的 `myblog_test`（PG / Mongo / RustFS `myblog-test` / Redis DB 11）以及 MySQL 中所有 `myblog_*` 库；
  - 当前全机仅保留生产 `myblog_prod`（`myblog-prod` / Redis DB 5）与唯一非生产库 `myblog_dev`（`myblog-dev` / Redis DB 9，外加 `manage.py test` 自动单测空库 `test_myblog`）。
