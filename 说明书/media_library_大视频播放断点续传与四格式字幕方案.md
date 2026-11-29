# myblog 大视频播放、四格式字幕与分片续传

> C 级架构提案 · 2026-11-29 · 已完成 `reviewer` 与 `carbon` 两轮独立红队复核并修订定稿，已获用户批准进入第 1 期代码实施。

## 目标

- 第 1 期让约 4 GB 的已入库 MP4 能开始播放和拖动进度。视频沿用 Video.js 10.5.0 的字幕菜单，音频可以展开同步歌词或会议转写。
- 第 2 期让有权限的作者在 Wagtail 后台上传大文件，断线重开时继续传缺失分片。管理员可以调整单文件上限，实际受服务器、站点配额和可用空间共同约束。
- PostgreSQL 保存媒体归属、上传状态和配额。RustFS 存放私有文件，本地开发可使用文件系统。页面发布继续使用现有 Wagtail Revision（页面历史版本）与媒体引用规则。

### 现状核对

以下路径均相对于仓库根目录，行号对应本轮审阅的 `9bc426c8851e`。

| 位置 | 当前行为 |
| --- | --- |
| `myblog/apps/media_library/delivery.py:105`、`:154` | Range 分支使用 `seek()` 和 `read(length)`，再构造 `HttpResponse`。`bytes=0-` 可一次读取整个文件。现有匹配不支持后缀，越界 end 返回 416，异常还可能落入全量交付分支。 |
| `myblog/apps/media_library/models.py:132`、`:184`、`:244`，`access.py:45`，`permissions.py:108` | `Audio` / `Video` 已有 `public_id`、`uploaded_by_user`、`visibility`、`file`、`storage_key`。网关逐次鉴权，受限音视频由所属作者及具备相应权限的管理人员访问。`MediaReferenceRecord` 保护页面历史版本引用。 |
| `myblog/apps/media_library/forms.py:83`、`snippets.py:43`、`wagtail_hooks.py:20`、`admin_views.py:23`，`myblog/settings/base.py:265`、`:352` | 侧栏、选择器为整文件上传，现限音频 50 MiB、视频 300 MiB。后台已有受控预览入口。RustFS 后端为 `ProtectedRustFSStorage`，未配置桶时实际回落到 `FileSystemStorage`。 |
| `myblog/apps/content_blocks/sanitizer.py:105`、`blocks/media.py:555`、`:624`，`templates/content_blocks/includes/_block_assets_js.html:17`，`static/content_blocks/js/media-player.js:202` | `<track>` 缺少 `default` 和专用 URL 检查。前台媒体 HTML 由两个公共积木生成并经清洗。后台 `widgets/media_split.html` 与前台复用播放器。锁定的 Video.js 10.5.0 将原生元素放进 `video-skin` / `audio-skin`。 |
| `myblog/apps/site_settings/models.py:52`、`:329` | 项目有全局单例设置，也有使用 Wagtail 原生 `BaseSiteSetting` 的逐站点设置。配额拟沿用后者。 |

当前工作树与可见 Git 历史未找到 `说明书/architecture/02_内容模块与媒体资产.md`。媒体现行契约见 `说明书/architecture/01_核心架构与多库存储实现.md:60`，播放器与样式见 `说明书/architecture/03_前台设计系统与富媒体积木实现.md:29`。

两个用户提供的样本均为 UTF-8、LF 换行、无 BOM。SRT 有 418 段，开头有空行，含序号、逗号毫秒、`李卡: …` 说话人前缀，末段到 `01:18:12,010`。TXT 有 61 个时间段，首行以 `|1小时 18分钟 12秒` 结尾，其后是 `关键词:`、一行词表与 `文字记录:`。正文的 `发言人 59:38` 之后出现 `发言人 01:00:50`，末段起点为 `01:17:43`，时间行可带尾随空格。

## 做法

### 第 1 期 · 流式播放与字幕

#### 1. 网关按字节交付

延用 `/media-gateway/<asset_type>/<public_id>/`。同时在 `Audio` 与 `Video` 模型新增 `file_size = models.PositiveBigIntegerField(default=0)` 字段（上传与分片合并时统一写入，迁移时对既有记录回填），既作为第 2 期全站容量 SQL 汇总的单一真相源，也让第 1 期分段交付不必在每次 Range 前都重复向 RustFS 发一次 `HeadObject`。`delivery.py` 先查资产和访问权限，再接受 GET / HEAD；若存在 `If-Range` 或 `file_size == 0` 才按需查存储元数据（RustFS 用 `head_object`，本地用 `fstat`），常规 Range 请求直接向 RustFS 发起 `get_object(Range=...)` 并从响应 `ContentRange` 核验真实总长。RFC 9110 单段 GET 支持 `bytes=start-end`、`bytes=start-`、`bytes=-N`。`end >= size` 截至 `size-1`，后缀长度大于文件时返回整段 206，合法但不可满足的请求（含空对象、`start >= size`、`-0`）返回 416 和 `Content-Range: bytes */<size>`。忽略未知单位、畸形范围和多段请求，仍按 200 流式响应。HEAD 忽略 Range，走 200、完整长度和响应头，无正文。`If-Range` 只接受匹配的强 ETag 或符合 RFC 的强日期校验标识，其余回复完整 200。

RustFS 从 `asset.file.storage` 取得其配置的 boto3 客户端、桶和规范化对象键，调用 `get_object(Range="bytes=start-end")`。普通 200 调用无 Range 的 `get_object`。若元数据与实际取回的对象可能跨版本，使用同一对象版本或强校验条件并核对后端范围和长度。两条分支都以 `StreamingHttpResponse` 每次最多读取 256 KiB，不走 `S3File.open()` 或整文件缓存。用 `finally` 和响应关闭回调关闭 `StreamingBody`，覆盖自始未迭代、客户端断开和读异常。本地分支只在生成器内持有句柄，`try/finally` 关闭，读取 `min(256 KiB, 剩余字节)` 并限制总输出。沿用当前 WSGI 同步迭代器。切换到 ASGI 时须用真正的异步迭代，防止框架将同步流收集到内存。

206 输出正确的 `Content-Range`、`Content-Length`、`Accept-Ranges: bytes`。流开启前的后端故障返回可重试错误，传输中故障终止流并记录，不把失败的 206 改回 200。共享网关保留文档强制附件下载、防嗅探和下载归因行为。显式映射 `.vtt` → `text/vtt; charset=utf-8`、`.mp4` / `.m4v` → `video/mp4`、`.m4a` → `audio/mp4`、`.mp3` → `audio/mpeg`、`.mov` → `video/quicktime`、`.webm` → `video/webm`；其余类型走白名单或原有回退。受限资源和字幕走 `Cache-Control: private, no-store`。本地回退的媒体文件及临时目录放在非公开路径，核对 `myblog/urls.py:63` 的 DEBUG `/media/` 与 Nginx 映射，避免绕过网关。

`production.py:79` 的 `USE_X_ACCEL_REDIRECT` 默认关闭。开启后仍由 Django 鉴权，音视频返回 `X-Accel-Redirect` 并交给 Nginx 的 `internal` 路由，字幕小文件仍由 Django 交付。部署前检查签名上游是否支持私有桶的 SigV4、GET / HEAD、Range / If-Range，确保 200 / 206 / 416、权限相关响应头和流式行为透传。`infra/deploy/nginx-myblog.conf.example:33` 指向待配置的上游，现有样例直连私有桶不能作为开关启用依据。同步流会占用 WSGI 工作线程，生产还要测慢客户端、并发与 worker 超时。

MP4 FastStart 是把索引 `moov` 移到文件前部。演示文件选 H.264 / AAC，上传前可离线运行 `ffmpeg -i input.mp4 -c copy -movflags +faststart output.mp4`。保留输入文件和现有对象，处理结果上传为新资产。Range 修复解决交付内存与拖动问题，首帧速度仍取决于编码、索引位置、码率和网络。

#### 2. 字幕轨与权限

在 `media_library` 增加 `MediaSubtitleTrack`。字段为唯一 UUID `public_id`、可空 FK `video` / `audio`、`storage_key`、`byte_size`、`source_format`（`vtt/srt/txt/lrc`）、`language`（规范化 BCP 47）、`label`、`kind`（`subtitles/captions/metadata`）、`is_default` 与 `created_at`。数据库 `CheckConstraint` 强制只填一个父 FK。每侧用条件唯一约束限制 `(父项, language, kind, label)` 和最多一条 `is_default=True` 的轨。换默认轨时先锁父行，同一事务内清旧设新。对子表使用 `CASCADE`，父资源删除仍经过 `MEDIA-REF-01`，存储对象按受控对账清理。

字幕没有独立的 `visibility` 或作者字段。`/media-gateway/subtitle/<public_id>/` 显式注册在 `media_library/urls.py` 通配路由之前，读取轨和父资源后调用 `check_media_access(parent, request)`。管理入口统一复用现有 `AuthorIsolatedSnippetPermissionPolicy` 对父资源的实例 `change` 权限（即**上传者本人、主编与超级管理员**均可维护该资产的字幕轨，避免作者发布文章、资产自动转公开后反而无法修正自己字幕中的错别字；仅具备公开 `choose`/`view` 权限的其他作者无写权限）。若父资源已公开，后台界面明确提示“修改字幕将在已发布文章中立即生效”。网关返回 UTF-8 `text/vtt; charset=utf-8`、`nosniff`、`private, no-store`。前后台均只展示通过父资源鉴权的轨信息，后台分栏预览接口 `/admin/media-library/preview-metadata/` 同步返回经鉴权的 `tracks` 数组供编辑器右侧实时试听/试看挂载。

字幕是媒体资产的当前配置。页面 Revision 继续只存 Audio / Video 引用，历史页面预览也看到同一资产的当前轨。轨的父项不可改绑，替换正文使用新对象键，旧键留待对账。Phase 1 使用 `subtitles/<uuid>.vtt` 专用私有前缀。上传前生成新键，写入成功后登记 SQL。数据库事务失败保留对象，离线按前缀、保留期与轨表引用检查后处理，跳过在途写入。不得在旧版通用媒体清理路径扩大删除范围。

`sanitizer.py` 必须明确区分**作者 HTML**与**服务端媒体 HTML**：`sanitize_html(..., allow_media_tracks=False)` 默认全局剔除 `<track>`，避免富文本、Markdown 或评论等作者输入自行塞入 `<track>`；仅当公共音视频渲染器传 `allow_media_tracks=True` 时放行 `<track>` 及布尔 `default`，并用全匹配检查相对路径 `/media-gateway/subtitle/<规范 UUID>/`（拒绝外链、协议相对地址、查询串、百分号变体、路径跳转和其他网关类型）。`CustomAudioBlock` / `CustomVideoBlock` 在读取 `context["request"]` 并通过 `check_media_access(parent, request)` 校验后，才枚举并渲染父资源的字幕轨（无 `request` 或鉴权不通过时仅在公开资产 `PUBLIC` 条件下枚举，防止受限资产的字幕标签与 UUID 随页面 HTML 泄露）。`kind`、语言和标签均从已校验的轨读取，避免 `default="false"` 被误当成关闭。

#### 3. 四种输入统一生成 WebVTT

WebVTT 是浏览器识别的带时间文本轨格式。解析器先生成有界的 `(start_ms, end_ms, text)`，最后写出 `WEBVTT` 文件。编码按 **`utf-8-sig` 优先、失败回退 `gb18030`** 的顺序解码（兼容国内 Windows 记事本 `.txt` / `.srt` / `.lrc` 常见中文编码），统一换行，拒绝 NUL 字节和无法识别的格式，输出一律为标准无 BOM UTF-8 `.vtt`。第 1 期字幕入口先用 10 MiB 默认上限和 20 MiB 服务端硬上限，第 2 期接后台设置。另限制单资源最多轨数（如 20 条）、每轨段数上限（5,000 段，足够覆盖 4 小时会议且前端渲染流畅）、单段长度和生成后的总字节数。错误回报原文件行号并拒绝整个上传。仅保存规范 VTT 与原格式标记，保留的文本不进站内搜索。

| 输入 | 解析规则 |
| --- | --- |
| `.vtt` | 验证 `WEBVTT` 与时间行，提取 cue 正文。舍弃上传者的 `STYLE`、`REGION`、`NOTE`、cue ID 和定位参数，以纯文本重新生成。 |
| `.srt` | 允许开头空行和数字序号，解析 `HH:MM:SS,mmm --> …`，保留多行及样本中的 `李卡:` 前缀。 |
| `.txt` | 依据 `文字记录:`/`正文:` 进入转写正文，头部时长与关键词独立识别，关键词不生成字幕段。对时间标题整行从行尾向左锚定时间戳（`^(?P<speaker>\S(?:.*\S)?)\s+(?P<ts>(?:\d{1,2}:)?[0-5]\d:[0-5]\d)\s*$`），兼容说话人含空格（如 `发言人 1 00:15`）与行尾空格，三段式不限一小时，秒及三段式分钟须小于 60。将下一个时间点作为本段终点。末段优先采用文件头部总时长（样本末段为 `01:18:12.000`），头部缺失时参考大于末段起点的 `duration`，否则按最后起点加 5 秒。 |
| `.lrc` | 识别 `[mm:ss]`、`[mm:ss.xx]`、`[mm:ss.xxx]`，同一行多个时间戳各生成一段。识别标准 `[offset:毫秒]` 并统一应用，忽略歌名等元数据。按起点排序，同刻文本合并，末段用可靠媒体时长或起点加 5 秒。 |

TXT 明确拒绝倒序时间标题，同秒的发言合并，保留说话人。SRT / VTT 保留合法重叠段。注意现有 `Audio.duration` / `Video.duration` 可空且允许人工编辑，**不作为强制截断字幕的依据**，避免手填误差误砍有效字幕；TXT 末段终点优先采用文件头部解析出的总时长（如样本 `1小时 18分钟 12秒` → `01:18:12.000`），头部无总时长时才在 `duration > last_start` 时参考 `duration`，否则默认按最后起点加 5 秒；LRC 末段同理。对 cue 正文按纯文本规则重建，去除会控制显示的标记及控制字符，转义 `&`、`<`、`>`，规范化空行和 `-->`，杜绝插入新的时间行及 VTT 区块。Web 页面用 `textContent` 和 DOM 文本节点，包括关键词标记。原文件内容、原始 HTML、对象密钥均不进入前台。

#### 4. 后台维护与阅读界面

在 `AudioSnippetViewSet` / `VideoSnippetViewSet` 编辑页加“字幕轨”入口，打开父资源限定的管理视图。支持上传、试听或试看、修改标签及设默认轨。保持 StreamField 原字段格式，复用 `CustomAudioBlock`、`CustomVideoBlock` 和 `media-player.js` 的前后台初始化与销毁入口。播放器内容按需查询轨元数据，可批量预取，页面渲染不读对象内容。

- Video 在原生 `<video>` 放同源 `track[kind=subtitles|captions]`，带 `srclang`、`label` 与可选 `default`，由 Video.js 10.5.0 的 CC / 设置菜单提供切换与关闭。初始化前即挂载轨，保持 `playsinline` 与原生控件降级，验证 iOS 全屏。默认轨是初始建议，遵从浏览器无障碍偏好。
- Audio 服务端仅输出 `<audio>` 与已校验的 `<track kind="metadata">` 标签，**不把 `<input>`、`<mark>` 或交互按钮拼进作者/服务端 HTML 清洗链路**（严禁为此放宽 `sanitizer.py` 白名单）。可折叠的同步字幕/歌词/会议纪要面板、轨切换、关键词搜索框、高亮与点击跳转按钮，全部在页面加载后由公共 `media-player.js` 用原生 DOM API 动态挂载，且所有字幕内容只通过 `textContent` 写入。**避开 iOS Safari 未播放前 `<audio>` 不拉取 `TextTrack` 的缺陷**：用户展开面板时由 JS 直接同源 `fetch(trackSrc, { credentials: "same-origin" })` 获取服务端已规范化的 `.vtt`，解析成内存数组并用 `DocumentFragment` 渲染进固定高度滚动容器，不点播放也能秒开全文与关键词搜索；播放时监听 `timeupdate` 用二分查找高亮当前句并在容器内平滑滚动，切轨、关面板及销毁时清理状态；轨加载失败仅在面板内提示错误，原音频继续可播。
- 组件 CSS 留在 `media-blocks.css` 并消费 `tokens.css` 语义变量。使用三档字号、等宽数字、现有线条 SVG、清晰的键盘焦点和浅深主题动效。模板不加内联 `style=`，业务 CSS 不写裸 `#hex`，控件用文字及项目图标。

### 第 2 期 · 后台配额、分片上传与清理

#### 1. 后台可以调到多少（全站统一配置 + 双层护栏）

新增 `site_settings.MediaUploadSettings`，通过 `@register_setting` 沿用 Wagtail 原生**全局单例** `BaseGenericSetting`（与现有 `Audio` / `Video` 全站共享模型和 `AIServiceSettings` 一致，不按客户端 `Host` 或 `site_id` 分站，彻底杜绝多站场景下借用他站额度或跨站越权）。普通作者只读剩余额度，仅超级管理员可修改配额。管理表单统一按 GiB / MiB 展示，数据库存整数字节。服务端硬天花板复用 `.env.local` / `MYBLOG_ENV_FILE` 与 `settings/base.py` 加载规则。

| 限制 | 服务器硬限制建议 | 后台默认 |
| --- | --- | --- |
| 单文件视频 | `MEDIA_VIDEO_HARD_MAX_BYTES` 10 GiB | `video_max_bytes` 5 GiB |
| 单文件音频 | `MEDIA_AUDIO_HARD_MAX_BYTES` 1 GiB | `audio_max_bytes` 500 MiB |
| 单轨字幕 | `MEDIA_SUBTITLE_HARD_MAX_BYTES` 20 MiB | `subtitle_max_bytes` 10 MiB |
| 全站累计音视频容量 | `MEDIA_SITE_HARD_MAX_BYTES` 按实际存储容量配置（默认 100 GiB） | `av_warn_bytes` 40 GiB，`av_quota_bytes` 50 GiB |
| RustFS / 存储保护说明 | 远端存储无 S3 可用磁盘 API，由总配额 + 运维磁盘监控/告警共同兜底 | 后台显著展示当前已用、在途预留与超额风险提示 |

管理表单校验正整数、警戒值小于总上限、各软上限不超过服务器硬上限。视频上限调到 10 GiB（未超服务器硬上限）时允许保存，同时在表单上方与帮助说明中明确展示风险提示（提醒核对 RustFS 数据卷剩余磁盘与备份空间、建议 4K/超长视频先做 FastStart）以及当前全站已用容量、未完成在途预留容量。达到警戒值只作后台告警提示，达到总配额上限时拒绝新建上传会话并给出清晰中文说明。已有资产保持可播，调低后台上限只影响新会话，管理界面显示超额状态。服务器硬限制在收片、完成时继续兜底检查。

10 GiB 以 8 MiB 分片正好 1,280 片，远低于 S3 的 10,000 片上限，8 MiB 也满足 S3 非末片最小 5 MiB 规则。每次请求仅携带 8 MiB 二进制，采用 WSGI 有界流式读取（不使用 `request.body`、base64 或整文件读入内存），单请求峰值内存与临时开销很小，**不会把 Django 内存撑爆**。Nginx 分片路由配置 `client_max_body_size 16m`、合理的上传超时及 `proxy_request_buffering off`（实测透传效果）。

容量放行在新建会话事务内一次性预留**整个文件的申报字节数**，基于 `Audio.file_size` + `Video.file_size` 的 SQL `SUM` 加上活跃上传会话预留之和比对全站总配额 `av_quota_bytes`（单一真相源，不再维护易漂移的双重永久记账台账；小文件直传与分片上传自动共用同一口径，无引用资产删除时自动扣减）。启用前对存量 `Audio`/`Video` 执行一次 `file_size` 回填。

**YAGNI 瘦身边界（仅 RustFS 启用大文件分片续传）**：第 2 期大文件分片断点续传**仅在配置了 RustFS（`S3_BUCKET` 非空）时开放**；无 RustFS 的本地开发回退模式（`FileSystemStorage`）保持现有小文件直传，不再额外实现第二套本地分片暂存、二次合并拷贝和崩溃恢复逻辑，避免本地小盘因分片组装占用双份磁盘而写满系统盘。对 RustFS 宿主机，由于 S3 API 不暴露宿主机剩余磁盘，须在生产部署时配套宿主机磁盘监控/告警（结合本方案的全站总配额 `av_quota_bytes` 形成软硬双重防线）。

#### 2. 会话与受控接口

`MediaUploadSession` 保存 `public_id`、`uploaded_by_user_id`、`media_type`、`original_name`、`title`、`expected_size`、`part_size`、`fingerprint`、`idempotency_key`、`storage_namespace`、唯一 `object_key`、`multipart_upload_id`、`parts`（有界 JSON 记录编号、字节数、SHA-256 和 S3 ETag）、`state`、`last_activity_at`、`charged_bytes` 及结果媒体 `public_id`。声明大小、存储命名空间和目标对象键建立后不可改，按占用状态、清理状态与最近活动时间建索引。存储命名空间记录 RustFS 桶标识，配置切换后由维护流程对账旧会话。

沿用 `register_admin_urls`，在 `/admin/media-library/uploads/` 下提供以下同源接口。登录、在职有效账号、Wagtail 后台访问、目标类型的上传权限与会话作者隔离逐次校验。`init/part/complete/abort` 都受 CSRF 保护，`status` 纯读、私有且禁止缓存。浏览器只持会话 UUID 与状态，S3 凭据、对象路径及 multipart `UploadId` 留在服务端。

| 接口 | 行为 |
| --- | --- |
| `POST init/` | 校验类型、扩展名、标题、大小、指纹和全站配额。用 `(user, idempotency_key)` 去重，同键不同参数返回冲突。先提交预留与唯一键，再在 RustFS 创建 Multipart Upload（由存储端合并分片）。 |
| `PUT <id>/part/<n>/` | 仅接收原始二进制，先校验状态、编号及预期长度，再有界读取并核对实际长度与 SHA-256。服务器保存分片意图后调用 `upload_part`，只接受该编号同一摘要的重试，保存服务端响应的 ETag。 |
| `GET <id>/status/` | 返回已确认的分片号、过期状态及结果 UUID。不延长会话。刷新或关页后重新选文件，比对**文件大小 + 首/中/尾各最多 64 KiB 快速采样 SHA-256 指纹**（毫秒级完成，避免低配电脑在浏览器端对 4 GiB 整文件逐片哈希卡顿）；每片传输完整性由 S3 `upload_part` 响应的 ETag 与合并前 `list_parts` 核验。 |
| `POST <id>/complete/` | 所有分片已确认才进入完成流程，幂等返回同一个媒体 UUID。若状态仍待核实，显示“正在核对”。 |
| `POST <id>/abort/` | 进入取消或清理状态，结果已生成时不删除资产。清理确认后才释放预留。 |

首版每会话串行传片，作者设置少量并发会话上限，部署限制总分片请求数。瞬时错误指数退避，重复发送同一编号。长度不符、权限撤回或配额不足立即提示。第二期启用后，在后台「视频库 / 音频库 -> 新增」页面提供完整 8 MiB 分片断点续传进度条；文章内选择器弹窗保持小文件快传（不魔改 Wagtail 弹窗内部同步表单协议），超限文件给出明确一键跳转至大文件续传页的入口，传完回到选择器点选即可。所有仍能写 AV 文件的入口共用配额与 `file_size` 校验。

#### 3. 完成、失败恢复和 24 小时清理

1. **简洁行级锁（无复杂 Advisory Lock）。** 新建会话预留配额与修改配额设置统一在 `transaction.atomic()` 中通过 `MediaUploadSettings.objects.select_for_update()` 串行化（锁内仅做 SQL `SUM` 校验与建行，不持有锁调 S3）；单会话的状态推进（收片、合并、取消、清理）通过 `MediaUploadSession.objects.select_for_update()` 行级锁保护，避免绑定物理连接的 `pg_try_advisory_lock` 维护复杂度。
2. **验证合并。** 台账确认所有编号连续、每片长度准确、总长度一致。RustFS 分页 `list_parts` 核对持久记录与远端分片，按编号提交已确认的 ETag 完成。`HeadObject` 校验带有会话标记的唯一对象、实际大小，再用 `get_object(Range="bytes=0-65535")` 读前 64 KiB 并关闭流。验证扩展名与容器签名一致，例如 ISO BMFF 顶层 Box（`ftyp`/`moov`/`mdat`/`free`/`wide`/`skip`，**严禁要求前 64 KiB 内必须出现 `moov`**，避免误杀未做 FastStart 的合法 4 GiB 录屏；若前 64 KiB 未见 `moov` 仅在保存成功后给出温和 FastStart 提示）、WebM EBML、WAV `RIFF/WAVE`、FLAC `fLaC`、Ogg `OggS`。**对带大图封面的 MP3 专项处理**：若头部为 `ID3`（ID3v2 标签）且声明长度超出前 64 KiB（例如内嵌高清专辑封面），先解析有界 ID3v2 头与标签长度并核验不超过文件总长，再发起一次小窗口 `get_object(Range="bytes=<id3_end>-<id3_end+4095>")` 校验真实 MP3 音频帧头，避免误杀合法 MP3 也不做整文件扫描。容器检查只用于准入，不承诺文件可完整解码。验证通过后在一个 SQL 事务中创建 `Video` / `Audio`（写入真实 `file_size`）、记录会话结果；创建模型时直接将 `file.name` 与 `storage_key` 赋值为已验证的对象键后 `save()`（经源码核实 `Audio`/`Video` 无自定义 `save()`，`FileField.pre_save()` 不会重传或覆盖已有对象，禁止再调用 `file.save()`）。`uploaded_by_user` 取会话作者，`visibility=RESTRICTED`，正式公开仍走现有规则。
3. **完成结果未知。** S3 已合并但响应丢失，或创建媒体时 SQL 回滚，保留对象与预留。用唯一键、对象会话元数据、大小与前缀校验确认结果后补事务。`NoSuchUpload` 后先检查最终对象，不能当作已取消。分片请求失败但 RustFS 可能已收片时，依据已提交的意图重发同一编号和正文，并核对实际 ETag。首版对于“创建 Multipart 已发出但网络断连未拿到 `UploadId`”这类极罕见状态，标记为待人工核对并保留配额预留，不写复杂的自动列表反查状态机（留作运维清理命令手工对账）。合并后校验失败转待核销，文件从未成为可播放的媒体。
4. **清理。** 用现有系统定时器定期运行 `cleanup_abandoned_media_uploads`，处理 24 小时无有效写入的会话。获得会话锁后再核对状态与活动时间，跳过进行中的会话，检查最终对象及结果记录。已完成的对象不经过取消分片命令删除。仅对明确未完成的 RustFS 会话按精确键与 ID 执行 `abort_multipart_upload`，核对不存在的上传或分片，再释放预留。本地仅删除该会话私有暂存目录，核实释放后才减记。未知状态保留空间并告警。对已合并但未登记且不可恢复的对象，交受控离线对账，在保留期后获得同一会话锁并检查最终归属、全站引用和对象元数据，再决定回收。先持久化清理决定，物理删除后确认真实结果并幂等核销。禁止在 SQL 回滚分支立即删除对象。

## 怎么验证

1. **Range 与内存。** 以有确定字节内容的小文件核对 200、206、416、HEAD、`If-Range`、末尾截短、后缀、畸形及多段策略。实际 RustFS 与本地 WSGI 各用约 4 GB FastStart MP4 验证 `bytes=0-`、远端拖动和中途断开。记录首帧与拖动恢复时间、worker 内存峰值、临时盘及连接回收，确认占用随并发及缓冲大小增长，单请求不随文件体积增长。验证 Nginx 内部代理的同等响应与从外部直连内部位置失败。
2. **字幕。** 真实 SRT 和 TXT 通过解析单测核对时段数、跨小时及最后一段。补 `.vtt`、多时间戳 `.lrc`、无时长、异常编码、XSS、伪造路径等用例。核对两种 FK 组合、重复默认轨、并发切默认、匿名/其他作者/本人/主编、父项公开及转受限后的 HEAD 与 GET、后台轨列表与缓存隔离。验证现有 `tests.test_s7_media_delivery` 的断言能读取流式响应，并保留原有文档下载回归。
3. **`:8000` 演示。** 经授权后在隔离测试站准备一个真实详情页，普通公共媒体积木挂约 4 GB 视频、两条可切换字幕、会议音频和一条音乐音频，四种输入均用脱敏或获授权内容。另准备仅登录作者可访问的案例。用局域网可达且在 `ALLOWED_HOSTS` 中的测试地址访问 `:8000`，用正常账号与测试配置，不暴露生产或 RustFS 地址。iPhone 与 iPad 真机 Safari、桌面 Firefox 检查起播、首中末拖动、CC 默认/关闭/切换、Safari 内联与全屏、音频高亮搜句跳转、同页播放互斥及原生降级。另实测桌面与 `390×844` 手机浅深主题，含滚动后区域、无溢出、无遮挡和键盘焦点。记录浏览器版本、测试素材与网络条件。
4. **分片联调。** 隔离 PostgreSQL 多连接 + 真实 RustFS 测试并发抢配额、刷新续传、重试、权限撤回、换文件、伪造长度/魔数、跨站越权、临界磁盘保护和 10 GiB / 1,280 片分页。故障注入覆盖 `create/upload_part/complete/abort` 返回丢失、S3 成功后 SQL 回滚、`complete` 对 `abort`、清理对上传并发、新老入口同一配额与本地组装峰值。证明每个会话最多一条媒体记录，未确认清理前不释放额度，已发布对象不会被清理命令误删。
5. **实施后的仓库检查。** 在确认 `/mnt/f/openclaw/workspace/wagtail/myblog` 后用 WSL2 的 `wagtailblog-test` 跑 Python 语法检查、`manage.py check`、获授权后的 `makemigrations --check --dry-run`、定向测试和 `git diff --check`。目前只读核对源码、规范和样本，以上均为后续验收项。

## 还没解决什么

- 高码率在弱网环境下的播放质量、自适应流、服务端转码和旧视频的自动 FastStart 不在两期范围内。单文件上限的生产值由存储容量验证和部署测试决定。
- 字幕随父资产当前状态公开。若要让每次字幕修订走页面审批或在历史版本精确恢复，需以后另定版本规则。实时转写、原文件留档、全文索引本期不做。
- 生产 X-Accel 签名、RustFS 容量与失败行为、真机端到端体验及 PostgreSQL 并发均待实测。两期实施及新表迁移需要单独批准，实施后按现行文档治理同步手册和路线图。

### 规范出处

- HTTP Range 与 If-Range 见 [RFC 9110 §14](https://www.rfc-editor.org/rfc/rfc9110.html#section-14) 和 [§13.1.5](https://www.rfc-editor.org/rfc/rfc9110.html#section-13.1.5)。
- S3 流式读取和分片规则见 [boto3 GetObject](https://boto3.amazonaws.com/v1/documentation/api/latest/reference/services/s3/client/get_object.html)、[分片限制](https://docs.aws.amazon.com/AmazonS3/latest/userguide/qfacts.html) 和 [AbortMultipartUpload](https://docs.aws.amazon.com/AmazonS3/latest/API/API_AbortMultipartUpload.html)。
- 字幕与播放器见 [WebVTT 规范](https://www.w3.org/TR/webvtt1/) 和 [Video.js HTML 视频预设](https://videojs.org/docs/framework/html/reference/api/preset-video/)。
- 部署与 MP4 见 [Nginx core module](https://nginx.org/en/docs/http/ngx_http_core_module.html#client_max_body_size)、[Nginx proxy module](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_request_buffering) 和 [FFmpeg formats](https://ffmpeg.org/ffmpeg-formats.html)。
