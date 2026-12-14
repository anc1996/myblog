# myblog 项目工程与技术说明书总入口

> **更新日期**：2026-12-14
> **当前规模**：**20 个业务子应用**（仓库内 `myblog/apps/`）、**87 份自动化测试文件**（`tests/test_*.py`）。项目依赖：Django 6.1 + Wagtail 8.1.1 至 8.2 之前的版本 + PostgreSQL 18 + MongoDB 9 + RustFS + Redis 8。实际部署版本见[运维指南](operations/01_原生部署与三库联合备份恢复指南.md)。
> **文档管理原则**：主目录仅保留反映当前最新代码的**活文档（As-Built）**、**实操手册（Runbook）**与**唯一待办清单（`ROADMAP.md`）**；已完成的历史过程 RFC 统一收进 `archive/` 只读留底，每次改动代码后直接同步更新对应活文档。

---

## 一、 文档导航地图（按需直达）

### 1. 系统实现手册（`architecture/` —— 当前真实代码怎么运作）
1. [01 · 核心架构与多库存储实现](architecture/01_核心架构与多库存储实现.md)：WordPress 四层解耦思想、20 个子应用分工、PostgreSQL 18 + MongoDB 9 脱水模式、关闭自动保存（`WAGTAIL_AUTOSAVE_INTERVAL=0`）、30 天原树回收站、RustFS 公私双桶前缀路由与受控网关（含草稿私有媒体隔离）及 SEO/301。
2. [02 · 内容发现、检索与互动治理实现](architecture/02_内容发现_检索与互动治理实现.md)：全站发现注册表与 GIN 检索、层级列表平层默认与纯只读 `?view=children` 文章下钻子列表、详情页同父级系列章节连读（2–60 篇，零迁移）、跨族嵌套与多类型混排、统一混合分页（方案 A）、标签大厅（方案 B）、作者专栏与佚名兜底、时间线月历、RSS/Atom 订阅、只读 JSON API、跨页面评论治理与数据分析。
3. [03 · 前台设计系统与富媒体积木实现](architecture/03_前台设计系统与富媒体积木实现.md)：`tokens.css` 双色板与三态昼夜跟随、统一顶栏与 `Ctrl+K` 快捷搜索、详情页宽屏三栏与左栏双 Tab（目录大纲/系列连读与本地已读进度）/右栏折叠、Vditor/Draftail 统一媒体上传、代码高亮与公共代码演练场（Python 3.14/JS/HTML 前后台三层沙箱）/Mermaid/KaTeX/复杂表格/引用折叠/音视频、博客正文图片原位缩放与全屏灯箱、交互式 HTML 的受保护草稿与公开发布（生产草稿/公开开关已开启并在 `Page 1295` 实测私有图片 + 交互 HTML 完整生命周期，开发整章已验收 19 个离线演示及 129 张图）。
4. [04 · 会员体系、权限隔离与安全边界](architecture/04_会员体系_权限隔离与安全边界.md)：前台会员中心与头像网关、会话代次守卫、图形验证码、多角色作者工作区与本人文章嵌套权限隔离、跨子树复制/移动与回收站锁顺序护栏、全站公开访问资格统一收口（P0-1）与防 XSS 护栏。
5. [05 · AI 创作助手与 Markdown 导入实现](architecture/05_AI创作助手与Markdown导入实现.md)：加密渠道池、五项编辑辅助能力、图片注释及 Markdown 导入。博客编辑与导入共用正文选材、章节覆盖、300/500 字完整简介和标签原文核验规则。

### 2. 运维与操作手册（`operations/` —— 按步骤照着做）
1. [01 · 原生部署与三库联合备份恢复指南](operations/01_原生部署与三库联合备份恢复指南.md)：非 Docker 原生生产配置、`192.168.20.5:6060` 生产与测试/开发库名总览、宝塔 Nginx + uWSGI + 静态/RustFS 加速拓扑、日常启停与 `collectstatic`/迁移维护速查，以及双桶 V2 三库联合备份恢复演练。
2. [02 · 旧站数据迁入（ETL）实操手册](operations/02_旧站数据迁入_ETL实操手册.md)：从旧生产站 `wagtailblog3` 导出 v2 快照、三端目标成套锁定、预检、幂等迁入与全量内容哈希对账。
3. [03 · 前端公共 Vendor 离线资产管理指南](operations/03_前端Vendor离线资产管理指南.md)：`myblog/static/vendor/`（不入库）的 14 个锁定包还原、校验与升级规范（含 `ace@1.45.2` 与 `pyodide@314.0.8` 生产 `/embed-runtime/` 同步）。
4. [04 · 浏览器油猴导入脚本维护与适配指南](operations/04_浏览器油猴导入脚本维护与适配指南.md)：AdGuard / Tampermonkey / 脚本猫一键安装配对、网站改版应急热修、诊断 JSON 排错、`sites.json` 规则增改与 `build_userscript.py` 拼装校验。
5. [05 · Markdown 文章排版规范](operations/05_Markdown文章排版规范.md)：章节与习题、答案折叠、金额与公式、代码，以及存量文章的试排、人工复核和批次验收。

### 3. 待办追踪与历史归档
- **唯一待办与上线清单**：[ROADMAP.md](ROADMAP.md)（所有未完成事项、上线切站动作与 P2 远期功能统一在此追踪）。
- **基础设施服务说明**：[../infra/README.md](../infra/README.md)（本地 `infra/compose.yaml` 4 套基础服务启动与连接说明）。
- **历史方案博物馆（只读）**：`archive/` 目录保留项目演进全过程的 36 份历史 RFC、审查报告与阶段记录（仅作决策背景备查，现行实现以上述 `architecture/` 与 `operations/` 为准）。
- **本地私密记录（不入库，`.gitignore` 已忽略）**：`myblog_本地服务凭据_不提交.md`、`myblog_本地测试账号凭据_不提交.md`。

---

## 二、 常用验证命令速查（WSL2）

本机升级验证使用独立环境 `myblog-wagtail811`。共享的 `wagtailblog-test` 仍为 Wagtail 8.0，仅用于旧版对照，不能代替 8.1.1 验收。

```bash
cd /mnt/f/openclaw/workspace/wagtail/myblog
py=/root/.virtualenvs/myblog-wagtail811/bin/python
"$py" -m pip check
MYBLOG_ENV_FILE=.env.test "$py" -B manage.py check
```

全量测试包含旧站迁入（ETL）的隔离检查。`.env.test` 的 MongoDB 默认仍是 `myblog_dev`。先准备独立 Redis 实例与专用测试桶，设置下列 `QA_` 变量，再用新库名运行。不要复用生产或日常开发资源。

```bash
cd /mnt/f/openclaw/workspace/wagtail/myblog
test_db="test_myblog_full_$(date +%Y%m%d%H%M%S)_$$"
MYBLOG_ENV_FILE=.env.test DJANGO_SETTINGS_MODULE=myblog.settings.dev \
  POSTGRES_TEST_DB="$test_db" MONGO_NAME="$test_db" \
  REDIS_HOST=127.0.0.1 REDIS_PORT="${QA_REDIS_PORT:?请指定独立测试端口}" REDIS_PASSWORD="${QA_REDIS_PASSWORD-}" \
  S3_BUCKET="${QA_BUCKET:?请指定测试桶}" S3_PRIVATE_BUCKET="" \
  /root/.virtualenvs/myblog-wagtail811/bin/python -B manage.py test tests --noinput
```

该命令结束后 Django 会销毁本轮 PostgreSQL 测试库，不会清理 MongoDB 和测试桶。记录本次库名与桶名，清理前另行确认。避免复用已被事务测试清空的 `--keepdb` 库，否则可能缺少初始页面树。
