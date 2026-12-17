# myblog 项目工程与技术说明书总入口

> **更新日期**：2026-12-17
> **当前规模**：**20 个业务子应用**（仓库内 `myblog/apps/`）、**103 份 Python 自动化测试文件**（`tests/test_*.py`）与 **8 份零依赖 Node 前端单测**（`tests/js/*.test.cjs`）。项目依赖：Django 6.1 + Wagtail 8.1.1 至 8.2 之前的版本 + PostgreSQL 18 + MongoDB 9 + RustFS + Redis 8。实际部署版本见[运维指南](operations/01_原生部署与三库联合备份恢复指南.md)。
> **文档管理原则**：主目录仅保留反映当前最新代码的**活文档（As-Built）**、**实操手册（Runbook）**与**唯一待办清单（`ROADMAP.md`）**；已完成的历史过程 RFC 统一收进 `archive/` 只读留底，每次改动代码后直接同步更新对应活文档。

---

## 按问题找资料

| 我想知道 | 从哪里看 |
|---|---|
| 下一步做什么？ | [唯一待办表](ROADMAP.md)：第四期体验需求（UX-17～UX-21）、运营复核工作与暂缓范围（第三期 16 项已收官） |
| 为什么要改？截图、复现步骤在哪里？ | [体验评审与验收指南](operations/06_产品体验评审与验收指南.md)：前台实测、后台复核路线、本地证据位置 |
| 哪些已交付？当时测到哪一步？ | [历史验收查阅指南](operations/07_交付记录与历史验收查阅指南.md)：按平台、生产、阅读、交互、创作查结果 |
| 要写文章或整理习题？ | [排版规范](operations/05_Markdown文章排版规范.md) · [AI 排版提示词与导入前检查模板](operations/08_AI文档排版规范与导入前检查提示词模板.md) · [AI 与导入](architecture/05_AI创作助手与Markdown导入实现.md) |
| 要启动、升级或恢复站点？ | [部署与备份](operations/01_原生部署与三库联合备份恢复指南.md) · [前端离线资产](operations/03_前端Vendor离线资产管理指南.md) |

**资料维护顺序**：需求编号与状态只写在路线图 → 复现步骤与截图位置写入验收指南 → 实现后更新对应架构或操作手册 → 验收结果按主题登记，回到路线图划掉完成项。历史方案仅供查阅，不代表当前待办。

## 一、 文档导航地图（5 份实现手册、7 份操作与验收手册）

### 1. 系统实现手册（`architecture/` —— 当前真实代码怎么运作）
1. [01 · 核心架构与多库存储实现](architecture/01_核心架构与多库存储实现.md)：WordPress 四层解耦思想、20 个子应用分工、PostgreSQL 18 + MongoDB 9 脱水模式、关闭自动保存（`WAGTAIL_AUTOSAVE_INTERVAL=0`）、30 天原树回收站、RustFS 公私双桶前缀路由与受控网关（含草稿私有媒体隔离）及 SEO/301。
2. [02 · 内容发现、检索与互动治理实现](architecture/02_内容发现_检索与互动治理实现.md)：全站发现注册表与 GIN 检索、统一批量公开文章资格核验（`discovery/public_articles.py`）、层级列表平层默认与纯只读 `?view=children` 文章下钻子列表、详情页同父级系列章节连读（2–60 篇）、跨族嵌套与多类型混排、统一混合分页（方案 A）、标签大厅（方案 B）、作者专栏与最近署名文章查询、时间线月历、RSS/Atom 订阅、只读 JSON API、跨页面评论治理与数据分析。
3. [03 · 前台设计系统与富媒体积木实现](architecture/03_前台设计系统与富媒体积木实现.md)：`tokens.css` 双色板与三态昼夜跟随、统一顶栏与 `Ctrl+K` 快捷搜索、详情页宽屏三栏与轻量学习模式（UX-12，后台全站手动/自动开关）、统一 `/reading/`「我的阅读」（UX-13，账号收藏 + 本地继续阅读与待复习）、Vditor/Draftail 统一媒体上传、代码高亮与公共代码演练场（Python 3.14/JS/HTML 前后台三层沙箱与 UX-16 体验修补）/Mermaid/KaTeX/复杂表格/引用折叠/音视频、博客正文图片原位缩放与全屏灯箱、交互式 HTML 的受保护草稿与公开发布。
4. [04 · 会员体系、权限隔离与安全边界](architecture/04_会员体系_权限隔离与安全边界.md)：前台会员中心与头像网关、读者自助作者申请与两步人工开通（UX-15）、默认关闭的白名单公开会员主页 `/u/<username>/`（UX-14）、`MemberProfile.session_epoch` 会话代次守卫、图形验证码、多角色作者工作区与本人文章嵌套权限隔离、跨子树复制/移动与回收站锁顺序护栏、全站公开访问资格统一收口（P0-1）与防 XSS 护栏。
5. [05 · AI 创作助手与 Markdown 导入实现](architecture/05_AI创作助手与Markdown导入实现.md)：加密渠道池、五项编辑辅助能力、图片注释及 Markdown 导入。博客编辑与导入共用正文选材、章节覆盖、300/500 字完整简介和标签原文核验规则。

### 2. 运维与操作手册（`operations/` —— 按步骤照着做）
1. [01 · 原生部署与三库联合备份恢复指南](operations/01_原生部署与三库联合备份恢复指南.md)：非 Docker 原生生产配置、`192.168.20.5:6060` 生产与测试/开发库名总览、宝塔 Nginx + uWSGI + 静态/RustFS 加速拓扑、日常启停与 `collectstatic`/迁移维护速查，以及双桶 V2 三库联合备份恢复演练。
2. [02 · 旧站数据迁入（ETL）实操手册](operations/02_旧站数据迁入_ETL实操手册.md)：从旧生产站 `wagtailblog3` 导出 v2 快照、三端目标成套锁定、预检、幂等迁入与全量内容哈希对账。
3. [03 · 前端公共 Vendor 离线资产管理指南](operations/03_前端Vendor离线资产管理指南.md)：`myblog/static/vendor/`（不入库）的 14 个锁定包还原、校验与升级规范（含 `ace@1.45.2` 与 `pyodide@314.0.8` 生产 `/embed-runtime/` 同步）。
4. [04 · 浏览器油猴导入脚本维护与适配指南](operations/04_浏览器油猴导入脚本维护与适配指南.md)：AdGuard / Tampermonkey / 脚本猫一键安装配对、网站改版应急热修、诊断 JSON 排错、`sites.json` 规则增改与 `build_userscript.py` 拼装校验。
5. [05 · Markdown 文章排版规范](operations/05_Markdown文章排版规范.md)：章节与习题、答案折叠、金额与公式、代码，以及存量文章的试排、人工复核和批次验收。
6. [06 · 产品体验评审与验收指南](operations/06_产品体验评审与验收指南.md)：按角色复现问题，记录改前与改后的差异。
7. [07 · 交付记录与历史验收查阅指南](operations/07_交付记录与历史验收查阅指南.md)：查阅历史测试范围和上线结果，不作为部署命令。
8. [08 · AI 文档排版规范与导入前检查提示词模板](operations/08_AI文档排版规范与导入前检查提示词模板.md)：可直接复制给 AI 的全站文章/习题/理论/技术/指南/项目排版提示词、标准模板与导入前检查清单。

### 3. 待办追踪与历史归档
- **唯一待办与上线清单**：[ROADMAP.md](ROADMAP.md)（第四期需求、运营复核工作、上线切站动作与暂缓范围统一在此追踪）。
- **基础设施服务说明**：[../infra/README.md](../infra/README.md)（本地 `infra/compose.yaml` 4 套基础服务启动与连接说明）。
- **历史资料（只读，分类索引见文末）**：`archive/` 目录保留项目演进全过程的 36 份历史 RFC、审查报告与阶段记录（仅作决策背景备查，现行实现以上述 `architecture/` 与 `operations/` 为准）。
- **本地私密记录（不入库，`.gitignore` 已忽略）**：`myblog_本地服务凭据_不提交.md`、`myblog_本地测试账号凭据_不提交.md`。

---

## 二、 常用验证命令速查（WSL2）

本项目在 WSL2 中使用独立虚拟环境 `myblog-wagtail811` 进行日常开发、检查、测试及 Wagtail 8.1.1 升级验收。共享的 `wagtailblog-test` 仍为 Wagtail 8.0，仅用于旧版对照，不能代替当前项目验收。

```bash
cd /mnt/f/openclaw/workspace/wagtail/myblog
py=/root/.virtualenvs/myblog-wagtail811/bin/python
"$py" -m pip check
MYBLOG_ENV_FILE=.env.test "$py" -B manage.py check
```

各手册运行全量测试时统一使用本节命令。全量测试包含旧站迁入（ETL）的隔离检查。`.env.test` 的 MongoDB 默认仍是 `myblog_dev`。先准备独立 Redis 实例与专用测试桶，设置下列 `QA_` 变量，再用新库名运行。不要复用生产或日常开发资源。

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

## 三、历史资料分类索引

展开主题查原始方案。旧文件名与路径不变，旧版结论如与现行手册冲突，以当前代码与实测为准。

<details>
<summary>创作与导入（3 份）</summary>

- [2026-12-08_博客AI元数据生成改进方案](archive/2026-12-08_博客AI元数据生成改进方案.md)
- [课件附件下载与通用多页面Markdown导入架构方案_RFC_2026-11-22](archive/myblog_课件附件下载与通用多页面Markdown导入架构方案_RFC_2026-11-22.md)
- [全站AI创作助手与多页面内容生成架构方案_RFC_2026-11-28](archive/myblog_全站AI创作助手与多页面内容生成架构方案_RFC_2026-11-28.md)

</details>

<details>
<summary>会员、评论与数据分析（5 份）</summary>

- [会员体系与多角色创作权限架构方案_RFC_2026-11-11](archive/myblog_会员体系与多角色创作权限架构方案_RFC_2026-11-11.md)
- [全站多页面评论管理与多维治理系统_RFC_2026-11-10](archive/myblog_全站多页面评论管理与多维治理系统_RFC_2026-11-10.md)
- [全站数据分析与文章评价排行可行性方案_RFC_2026-11-23](archive/myblog_全站数据分析与文章评价排行可行性方案_RFC_2026-11-23.md)
- [全站数据分析指标与排行精选需求规格说明书_2026-11-23](archive/myblog_全站数据分析指标与排行精选需求规格说明书_2026-11-23.md)
- [全站作者专栏与按作者搜索方案_RFC_2026-11-23](archive/myblog_全站作者专栏与按作者搜索方案_RFC_2026-11-23.md)

</details>

<details>
<summary>界面、布局与媒体（6 份）</summary>

- [media_library_大视频播放断点续传与四格式字幕方案](archive/media_library_大视频播放断点续传与四格式字幕方案.md)
- [全站响应式前端共享组件与StructBlock协议方案_RFC_2026-11-22](archive/myblog_全站响应式前端共享组件与StructBlock协议方案_RFC_2026-11-22.md)
- [全站主题设计系统与昼夜跟随架构方案_RFC_2026-11-24](archive/myblog_全站主题设计系统与昼夜跟随架构方案_RFC_2026-11-24.md)
- [详情页三栏布局与侧栏互动后端方案_RFC_2026-11-24](archive/myblog_详情页三栏布局与侧栏互动后端方案_RFC_2026-11-24.md)
- [站内音视频播放器与分栏预览技术设计](archive/myblog_站内音视频播放器与分栏预览技术设计.md)
- [站内音视频播放器与分栏预览需求规格_RFC](archive/myblog_站内音视频播放器与分栏预览需求规格_RFC.md)

</details>

<details>
<summary>栏目、搜索与内容发现（7 份）</summary>

- [层级列表平层默认与文章下钻子列表设计方案](archive/层级列表平层默认与文章下钻子列表设计方案.md)
- [全站标签大厅与跨类型检索系统_RFC_2026-11-09](archive/myblog_全站标签大厅与跨类型检索系统_RFC_2026-11-09.md)
- [全站层级列表与多维检索通用框架_RFC_2026-11-09](archive/myblog_全站层级列表与多维检索通用框架_RFC_2026-11-09.md)
- [全站订阅与时间线归档通用接口框架方案_2026-11-07](archive/myblog_全站订阅与时间线归档通用接口框架方案_2026-11-07.md)
- [统一搜索与组合筛选方案_SEARCH-V2-FILTER_2026-11-04](archive/myblog_统一搜索与组合筛选方案_SEARCH-V2-FILTER_2026-11-04.md)
- [portfolio与site_settings架构与实现方案_RFC_2026-11-07](archive/myblog_portfolio与site_settings架构与实现方案_RFC_2026-11-07.md)
- [SEARCH-V2-FILTER_需求附件_2026-11-04](archive/SEARCH-V2-FILTER_需求附件_2026-11-04.md)

</details>

<details>
<summary>项目起步与架构决策（7 份）</summary>

- [第一阶段从零起步开发路线与学习指引](archive/myblog_第一阶段从零起步开发路线与学习指引.md)
- [第一阶段技术方案_v1.0](archive/myblog_第一阶段技术方案_v1.0.md)
- [第一阶段需求规格说明书_v1.0](archive/myblog_第一阶段需求规格说明书_v1.0.md)
- [六项技术审查与推荐方案_2026-11-04](archive/myblog_六项技术审查与推荐方案_2026-11-04.md)
- [十项决策与页面恢复契约完善报告_2026-11-04](archive/myblog_十项决策与页面恢复契约完善报告_2026-11-04.md)
- [子应用目录架构收敛与重构方案_RFC_2026-11-09](archive/myblog_子应用目录架构收敛与重构方案_RFC_2026-11-09.md)
- [Codex方案设计任务书_v1.0](archive/myblog_Codex方案设计任务书_v1.0.md)

</details>

<details>
<summary>依赖、存储与部署（8 份）</summary>

- [第三方依赖清单_2026-11-04](archive/myblog_第三方依赖清单_2026-11-04.md)
- [环境与代理准备记录_2026-11-03](archive/myblog_环境与代理准备记录_2026-11-03.md)
- [上线前待办梳理与分步推进计划_2026-11-27](archive/myblog_上线前待办梳理与分步推进计划_2026-11-27.md)
- [依赖版本核查证据_2026-11-04](archive/myblog_依赖版本核查证据_2026-11-04.json)
- [依赖核查与升级方案_2026-11-04](archive/myblog_依赖核查与升级方案_2026-11-04.md)
- [P0安全加固与ETL迁移保护方案_2026-11-27](archive/myblog_P0安全加固与ETL迁移保护方案_2026-11-27.md)
- [PostgreSQL切换记录_2026-11-04](archive/myblog_PostgreSQL切换记录_2026-11-04.md)
- [RustFS切换方案_2026-11-03](archive/myblog_RustFS切换方案_2026-11-03.md)

</details>
