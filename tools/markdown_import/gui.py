"""
Windows / 桌面通用多页面 Markdown 导入向导 (Tkinter)。

功能：
1. 支持站点连接与 10 分钟一次性配对码兑换 Token（本地仅记忆非敏感配置，绝不落盘 Token）；
2. 动态拉取服务端注册的全部页面类型 (BlogPage / GuidePage / ProjectPage / 未来 XxPage) 与有权限的父栏目；
3. 按服务端下发的 catalog.fields 动态渲染各详情页专属字段（日期/封面选图/主题/难度/仓库等，零页面硬编码）；
4. 接入 content_ai 提示词模板下拉、自定义补充指令与后端告警/降级原因回显；
5. 支持单篇预检导入与文件夹多篇批量勾选导入，所有网络操作均走后台线程避免界面假死。
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import inspect
import json
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any
import webbrowser

from .batch import BatchItemResult, ImportBatch, ImportState, normalize_source_path
from .client import (
    MarkdownImportClient,
    SafeImportError,
    load_session_checkpoint,
    sanitize_base_url,
    sanitize_text,
)
from .scanner import ScannedMarkdownSource, list_root_markdown_files, scan_markdown_source
from .templates import render_front_matter_template

CONFIG_PATH = Path.home() / ".myblog-markdown-importer.json"
AUTO_TEMPLATE_LABEL = "自动继承（按栏目 / 页面类型默认）"

_STATE_LABELS: dict[ImportState, str] = {
    ImportState.PENDING: "待导入",
    ImportState.RUNNING: "导入中",
    ImportState.SUCCEEDED: "成功",
    ImportState.FAILED: "失败",
    ImportState.UNKNOWN: "待核对",
}

_STAGE_LABELS: dict[str, str] = {
    "scan": "本地扫描",
    "preflight": "服务端预检",
    "create_job": "创建导入作业",
    "upload": "上传附件",
    "commit": "提交创建草稿",
    "reconcile": "核对原作业",
}

_PARENT_SEARCH_IGNORED_KEYSYMS = frozenset({
    "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
    "Up", "Down", "Left", "Right", "Return", "Escape", "Tab",
})


def _matches_parent_keyword(parent: dict[str, Any], keyword: str) -> bool:
    """按 id / title / breadcrumb_path / url_path 做大小写不敏感匹配，与后端搜索口径一致。"""
    kw = keyword.strip().casefold()
    if not kw:
        return True
    bpath = parent.get("breadcrumb_path") or parent.get("breadcrumb") or ""
    haystack = f"{parent.get('id', '')} {parent.get('title', '')} {bpath} {parent.get('url_path', '')}".casefold()
    return kw in haystack


def _fetch_parents_catalog(
    client: Any,
    *,
    type_key: str,
    q: str,
    containers_only: bool,
    limit: int = 200,
) -> dict[str, Any]:
    """
    调用轻量父栏目接口（mode='parents', include_child_types=False）；
    兼容测试或旧客户端仅接收基础参数的 fetch_catalog 签名。
    """
    kwargs: dict[str, Any] = {
        "type_key": type_key,
        "q": q,
        "containers_only": containers_only,
        "limit": limit,
    }
    try:
        params = inspect.signature(client.fetch_catalog).parameters
    except (TypeError, ValueError):
        params = None
    supports_var_kw = bool(
        params and any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    )
    if params is None or supports_var_kw or "mode" in params:
        kwargs["mode"] = "parents"
    if params is None or supports_var_kw or "include_child_types" in params:
        kwargs["include_child_types"] = False
    try:
        return client.fetch_catalog(**kwargs)
    except TypeError:
        if "mode" in kwargs or "include_child_types" in kwargs:
            return client.fetch_catalog(
                type_key=type_key,
                q=q,
                containers_only=containers_only,
                limit=limit,
            )
        raise


def _safe_config_site_url(raw_url: object) -> str:
    """清洗配置文件中的站点地址，剥离可能夹带的凭据与查询串。"""
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    try:
        return sanitize_base_url(raw)
    except ValueError:
        return ""


def load_initial_batch_item(
    source_path: str | Path,
    client: MarkdownImportClient | None = None,
) -> BatchItemResult:
    """按本地断点初始化单篇批次记录；已有未完成断点时还原为待核对状态。"""
    if client is not None:
        return client.load_item(source_path)
    item = BatchItemResult(str(source_path), Path(source_path).name)
    try:
        checkpoint = load_session_checkpoint(Path(item.source_path))
    except SafeImportError as exc:
        item.state = ImportState.UNKNOWN if exc.outcome_unknown else ImportState.FAILED
        item.stage = exc.stage
        item.error_code = exc.error_code
        item.safe_reason = sanitize_text(exc.safe_reason)
        item.safe_hint = sanitize_text(exc.safe_hint)
        item.retryable = exc.retryable
        return item
    if checkpoint:
        item.state = ImportState.UNKNOWN
        stage = checkpoint.get("stage")
        item.stage = stage if isinstance(stage, str) and stage in _STAGE_LABELS else "reconcile"
        item.job_id = str(checkpoint.get("job_id") or "")
        item.idempotency_key = str(checkpoint.get("idempotency_key") or "")
        digest = checkpoint.get("input_digest") or checkpoint.get("html_input_digest") or ""
        if isinstance(digest, str):
            item.input_digest = digest
        item.frozen_options = {
            k: checkpoint[k]
            for k in ("site_url", "type_key", "parent_id", "allow_html_embeds")
            if k in checkpoint
        }
        if checkpoint.get("html_input_digest"):
            item.frozen_options.setdefault("allow_html_embeds", True)
        item.safe_hint = "检测到未完成的本地导入断点，请先点击「核对未知结果」确认原作业状态。"
    return item


def format_batch_summary(batch: ImportBatch) -> str:
    """生成顶部批次汇总文案。"""
    s = batch.summary()
    parts = [
        f"共 {s['total']} 篇",
        f"成功 {s['succeeded']}",
        f"失败 {s['failed']}",
        f"待核对 {s['unknown']}",
    ]
    if s["running"]:
        parts.append(f"导入中 {s['running']}")
    return " · ".join(parts)


def format_item_result_cell(item: BatchItemResult | None) -> str:
    """格式化文件列表右侧「导入结果」列的简短状态。"""
    if item is None:
        return "待导入"
    if item.state == ImportState.PENDING:
        return "待导入"
    if item.state == ImportState.RUNNING:
        stage_txt = _STAGE_LABELS.get(item.stage, item.stage)
        return f"导入中（{stage_txt}）" if stage_txt else "导入中..."
    if item.state == ImportState.SUCCEEDED:
        if item.page_id:
            tag = "预览草稿" if item.preview_only else "草稿"
            suffix = "" if item.draft_url else "（入口待查）"
            return f"成功 · {tag} #{item.page_id}{suffix}"
        return "成功"
    if item.state == ImportState.UNKNOWN:
        reason = sanitize_text(item.safe_reason)
        return f"待核对：{reason[:36]}" if reason else "待核对（请先核对原作业）"
    # FAILED
    reason = sanitize_text(item.safe_reason) or "导入失败"
    retry_tag = "可重试" if item.retryable else "需修正"
    return f"失败（{retry_tag}）：{reason[:36]}"


def format_item_detail(item: BatchItemResult | None) -> str:
    """格式化所选文章的完整导入结果、草稿入口与安全失败详情。"""
    if item is None:
        return "当前未选中文章。选择任意 Markdown 文件后，此处显示其导入结果、草稿入口及失败原因。"
    state_label = _STATE_LABELS.get(item.state, str(item.state))
    stage_label = _STAGE_LABELS.get(item.stage, item.stage)
    lines = [f"文件：{sanitize_text(item.display_name)}  |  状态：{state_label}"]
    if stage_label:
        lines[0] += f"  |  阶段：{stage_label}"
    if item.state == ImportState.SUCCEEDED:
        meta_parts = []
        if item.page_id is not None:
            meta_parts.append(f"Page ID={item.page_id}")
        if item.revision_id is not None:
            meta_parts.append(f"Revision={item.revision_id}")
        if item.preview_only:
            meta_parts.append("仅预览入口")
        if meta_parts:
            lines.append("草稿回执：" + "，".join(meta_parts))
        if item.draft_url:
            lines.append(f"草稿入口：{sanitize_text(item.draft_url)}")
    if item.safe_reason:
        lines.append(f"原因：{sanitize_text(item.safe_reason)}")
    if item.safe_hint:
        lines.append(f"建议：{sanitize_text(item.safe_hint)}")
    elif item.state == ImportState.FAILED:
        lines.append("建议：可点击「仅重试失败项」重试。" if item.retryable else "建议：请根据原因修正文档或配置后再导入。")
    elif item.state == ImportState.UNKNOWN:
        lines.append("建议：请点击「核对未知结果」查询服务端原作业，切勿直接新建重复导入。")
    return "\n".join(lines)


def compute_batch_action_states(
    batch: ImportBatch,
    selected_item: BatchItemResult | None,
    *,
    is_busy: bool,
    last_edit_url: str = "",
    allow_html_embeds: bool = False,
) -> dict[str, Any]:
    """集中计算批次操作按钮的文案与启停状态，便于界面与无头单测共用。"""
    summary = batch.summary()
    retry_count = summary["retryable_failed"]
    unknown_count = summary["unknown"]
    can_open_selected = (
        not is_busy
        and selected_item is not None
        and selected_item.state == ImportState.SUCCEEDED
        and bool(selected_item.draft_url)
    )
    open_selected_label = (
        "预览所选草稿"
        if selected_item is not None and selected_item.preview_only
        else "打开所选草稿"
    )
    return {
        "retry_label": f"仅重试失败项 ({retry_count})",
        "retry_enabled": (not is_busy) and retry_count > 0,
        "reconcile_label": f"核对未知结果 ({unknown_count})",
        "reconcile_enabled": (not is_busy) and unknown_count > 0,
        "open_selected_label": open_selected_label,
        "open_selected_enabled": can_open_selected,
        "open_last_enabled": (not is_busy) and bool(last_edit_url),
        "ai_enabled": (not is_busy) and (not allow_html_embeds),
    }


def validate_gui_html_embed_guardrails(
    *,
    allow_html_embeds: bool,
    no_resume: bool = False,
    use_ai: bool = False,
    has_cover_override: bool = False,
) -> str | None:
    """校验桌面 GUI 启用 html-embed 受控导入时的安全护栏（与 CLI 保持一致）。"""
    if no_resume and not allow_html_embeds:
        return "“重建作业（不续用断点）”仅可与“允许 html-embed 受控导入”同时使用。"
    if not allow_html_embeds:
        return None
    if use_ai:
        return "启用 html-embed 受控导入时不可同时调用 AI 自动补全。"
    if has_cover_override:
        return "html-embed 受控导入不接受手工覆盖封面；请在 Markdown 的 Front Matter 中用 cover 指定相对图片路径。"
    return None


def load_non_sensitive_config(config_path: Path = CONFIG_PATH) -> dict[str, Any]:
    """读取本地非敏感界面记忆配置（绝不读取或存储 Token/配对码）。"""
    if not config_path.exists():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {
            "site_url": _safe_config_site_url(data.get("site_url")),
            "allow_insecure_http": bool(data.get("allow_insecure_http", False)),
            "containers_only": bool(data.get("containers_only", True)),
            "allow_new_tags": bool(data.get("allow_new_tags", True)),
            "last_type_key": str(data.get("last_type_key") or ""),
        }
    except Exception:
        return {}


def save_non_sensitive_config(payload: dict[str, Any], config_path: Path = CONFIG_PATH) -> None:
    """只落盘非敏感界面选项，显式白名单过滤，防止任何凭据意外写入磁盘。"""
    safe = {
        "site_url": _safe_config_site_url(payload.get("site_url")),
        "allow_insecure_http": bool(payload.get("allow_insecure_http", False)),
        "containers_only": bool(payload.get("containers_only", True)),
        "allow_new_tags": bool(payload.get("allow_new_tags", True)),
        "last_type_key": str(payload.get("last_type_key") or "").strip(),
    }
    try:
        config_path.write_text(json.dumps(safe, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


class MarkdownImportWizardApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("myblog 通用多页面 Markdown 导入向导")
        self.geometry("1180x900")
        self.minsize(960, 760)

        self._saved_cfg = load_non_sensitive_config()
        self.client: MarkdownImportClient | None = None
        self.catalog_types: dict[str, dict] = {}
        self.parents_list: list[dict] = []
        self._displayed_parents: list[dict] = []
        self.selected_parent_obj: dict | None = None
        self.parents_has_more: bool = False
        self._parent_cache_by_type: dict[str, dict[str, Any]] = {}
        self.parent_request_seq: int = 0
        self._parent_search_after_id: str | None = None
        self.scanned: ScannedMarkdownSource | None = None
        self.cover_override_path: Path | None = None

        self.ai_templates: list[dict[str, Any]] = []
        self._ai_template_label_to_key: dict[str, str] = {AUTO_TEMPLATE_LABEL: ""}

        self.folder_root: Path | None = None
        self.folder_mds: list[Path] = []
        self.batch_checked: dict[str, bool] = {}
        self.import_batch: ImportBatch = ImportBatch()
        self.scan_statuses: dict[str, str] = {}
        self.selected_source_path: str = ""
        self.last_edit_url: str = ""

        # 动态表单字段控件映射：{field_name: {"def": field_def, ...}}
        self.dynamic_widgets: dict[str, dict[str, Any]] = {}
        self._action_buttons: list[Any] = []
        self._is_busy = False

        self._build_ui()

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)

        # 1. 连接站点
        conn = ttk.LabelFrame(root, text="1. 连接站点（配对码或导入令牌，本地仅记忆站点地址不存令牌）", padding=6)
        conn.pack(fill="x", pady=(0, 6))
        ttk.Label(conn, text="站点地址:").grid(row=0, column=0, sticky="w")
        default_url = self._saved_cfg.get("site_url") or "http://192.168.20.5:8000"
        self.url_var = tk.StringVar(value=default_url)
        ttk.Entry(conn, textvariable=self.url_var, width=34).grid(row=0, column=1, padx=6, sticky="ew")
        self.insecure_http_var = tk.BooleanVar(value=bool(self._saved_cfg.get("allow_insecure_http", False)))
        ttk.Checkbutton(conn, text="允许内网 HTTP", variable=self.insecure_http_var).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(conn, text="配对码 / Token:").grid(row=0, column=2, sticky="w")
        self.auth_var = tk.StringVar()
        ttk.Entry(conn, textvariable=self.auth_var, width=36, show="*").grid(row=0, column=3, padx=6, sticky="ew")
        self.btn_connect = ttk.Button(conn, text="连接并拉取页面类型", command=self.connect_site)
        self.btn_connect.grid(row=0, column=4, padx=6)
        self._action_buttons.append(self.btn_connect)
        self.status_var = tk.StringVar(value="就绪：请填入站点与配对码/令牌后连接")
        ttk.Label(conn, textvariable=self.status_var, foreground="#0369a1").grid(
            row=1, column=2, columnspan=3, sticky="w", padx=6
        )
        conn.columnconfigure(1, weight=1)
        conn.columnconfigure(3, weight=1)

        # 2. 选择页面类型与目标父位置
        target = ttk.LabelFrame(root, text="2. 选择页面类型与目标父位置（支持搜索、完整路径与规则展示）", padding=6)
        target.pack(fill="x", pady=(0, 6))

        top_row = ttk.Frame(target)
        top_row.pack(fill="x")
        ttk.Label(top_row, text="导入页面类型:").pack(side="left")
        self.type_var = tk.StringVar()
        self.type_combo = ttk.Combobox(top_row, textvariable=self.type_var, state="readonly", width=30)
        self.type_combo.pack(side="left", padx=6)
        self.type_combo.bind("<<ComboboxSelected>>", self._on_type_changed)
        ttk.Button(top_row, text="复制该类型 MD 模板", command=self.copy_template).pack(side="left", padx=6)
        self.containers_only_var = tk.BooleanVar(value=bool(self._saved_cfg.get("containers_only", True)))
        ttk.Checkbutton(
            top_row,
            text="仅显示栏目容器页（隐藏文章子页）",
            variable=self.containers_only_var,
            command=lambda: self.refresh_parents(force_remote=True),
        ).pack(side="right")

        search_row = ttk.Frame(target)
        search_row.pack(fill="x", pady=(6, 4))
        ttk.Label(search_row, text="搜索父位置:").pack(side="left")
        self.parent_search_var = tk.StringVar()
        search_entry = ttk.Entry(search_row, textvariable=self.parent_search_var, width=48)
        search_entry.pack(side="left", fill="x", expand=True, padx=6)
        search_entry.bind("<Return>", lambda _e: self.refresh_parents(force_remote=False))
        search_entry.bind("<KeyRelease>", self._on_parent_search_key)
        self.btn_refresh_parents = ttk.Button(
            search_row,
            text="搜索服务端",
            command=lambda: self.refresh_parents(force_remote=True),
        )
        self.btn_refresh_parents.pack(side="left")
        self._action_buttons.append(self.btn_refresh_parents)

        list_frame = ttk.Frame(target)
        list_frame.pack(fill="x")
        self.parent_listbox = tk.Listbox(list_frame, height=3, exportselection=False)
        y_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.parent_listbox.yview)
        x_scroll = ttk.Scrollbar(target, orient="horizontal", command=self.parent_listbox.xview)
        self.parent_listbox.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.parent_listbox.pack(side="left", fill="both", expand=True)
        y_scroll.pack(side="right", fill="y")
        x_scroll.pack(fill="x")
        self.parent_listbox.bind("<<ListboxSelect>>", self._on_parent_selected)

        self.parent_detail_var = tk.StringVar(value="当前未选择父栏目（连接站点后自动拉取）")
        ttk.Label(
            target,
            textvariable=self.parent_detail_var,
            foreground="#0f766e",
            wraplength=1000,
            justify="left",
        ).pack(fill="x", pady=(4, 0))

        # 3. 文档源（单篇 + 文件夹多篇批量勾选）
        src = ttk.LabelFrame(root, text="3. 选择单个 .md 或资料文件夹（支持多篇批量勾选导入）", padding=6)
        src.pack(fill="x", pady=(0, 6))
        self.src_var = tk.StringVar()
        src_row1 = ttk.Frame(src)
        src_row1.pack(fill="x")
        ttk.Entry(src_row1, textvariable=self.src_var, width=68).pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.btn_pick_file = ttk.Button(src_row1, text="选单个 .md", command=self.pick_file)
        self.btn_pick_file.pack(side="left", padx=4)
        self.btn_pick_folder = ttk.Button(src_row1, text="选文件夹", command=self.pick_folder)
        self.btn_pick_folder.pack(side="left", padx=4)
        self._action_buttons.extend([self.btn_pick_file, self.btn_pick_folder])

        src_row2 = ttk.Frame(src)
        src_row2.pack(fill="x", pady=(6, 0))
        self.batch_info_var = tk.StringVar(value="当前未选择文档（点击“批量”列切换勾选，按 Enter 打开已成功草稿）")
        ttk.Label(src_row2, textvariable=self.batch_info_var, foreground="#475569").pack(side="left")
        self.btn_select_all = ttk.Button(src_row2, text="全选", width=6, command=lambda: self._set_all_batch_checked(True))
        self.btn_select_all.pack(side="right", padx=(4, 0))
        self.btn_deselect_all = ttk.Button(src_row2, text="全不选", width=7, command=lambda: self._set_all_batch_checked(False))
        self.btn_deselect_all.pack(side="right", padx=(4, 0))
        self.batch_ai_var = tk.BooleanVar(value=False)
        self.chk_batch_ai = ttk.Checkbutton(
            src_row2,
            text="批量导入时自动调用 AI 补全",
            variable=self.batch_ai_var,
        )
        self.chk_batch_ai.pack(side="right", padx=(0, 8))
        self._action_buttons.extend([self.btn_select_all, self.btn_deselect_all])

        summary_row = ttk.Frame(src)
        summary_row.pack(fill="x", pady=(4, 0))
        self.batch_summary_var = tk.StringVar(value=format_batch_summary(self.import_batch))
        ttk.Label(summary_row, textvariable=self.batch_summary_var, foreground="#0f766e").pack(side="left")
        self.btn_reconcile_unknown = ttk.Button(
            summary_row,
            text="核对未知结果 (0)",
            command=self.run_reconcile_unknown,
            state="disabled",
        )
        self.btn_reconcile_unknown.pack(side="right", padx=(6, 0))
        self.btn_retry_failed = ttk.Button(
            summary_row,
            text="仅重试失败项 (0)",
            command=self.run_retry_failed,
            state="disabled",
        )
        self.btn_retry_failed.pack(side="right", padx=(6, 0))
        self.btn_open_selected = ttk.Button(
            summary_row,
            text="打开所选草稿",
            command=self._open_selected_draft,
            state="disabled",
        )
        self.btn_open_selected.pack(side="right", padx=(6, 0))

        tree_frame = ttk.Frame(src)
        tree_frame.pack(fill="x", pady=(4, 0))
        self.file_tree = ttk.Treeview(
            tree_frame,
            columns=("checked", "filename", "scan_status", "import_result"),
            show="headings",
            height=4,
            selectmode="browse",
        )
        self.file_tree.heading("checked", text="批量")
        self.file_tree.heading("filename", text="Markdown 文件名（单击切换预览，Enter 打开草稿）")
        self.file_tree.heading("scan_status", text="扫描 / 预检")
        self.file_tree.heading("import_result", text="导入结果")
        self.file_tree.column("checked", width=52, anchor="center", stretch=False)
        self.file_tree.column("filename", width=340, anchor="w", stretch=True)
        self.file_tree.column("scan_status", width=220, anchor="w", stretch=True)
        self.file_tree.column("import_result", width=320, anchor="w", stretch=True)
        tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=tree_scroll.set)
        self.file_tree.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")
        self.file_tree.bind("<Button-1>", self._on_file_tree_click)
        self.file_tree.bind("<Double-1>", self._on_file_tree_double_click)
        self.file_tree.bind("<<TreeviewSelect>>", self._on_file_tree_select)
        self.file_tree.bind("<Return>", self._on_file_tree_return)

        # 4. 动态页面字段与 AI 助手
        meta = ttk.LabelFrame(root, text="4. 当前页面类型字段（由服务端动态下发）与 AI 创作助手", padding=6)
        meta.pack(fill="x", expand=False, pady=(0, 6))

        ai_bar = ttk.Frame(meta)
        ai_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(ai_bar, text="AI 提示词模板:").pack(side="left")
        self.ai_template_var = tk.StringVar(value=AUTO_TEMPLATE_LABEL)
        self.ai_template_combo = ttk.Combobox(
            ai_bar,
            textvariable=self.ai_template_var,
            values=[AUTO_TEMPLATE_LABEL],
            state="readonly",
            width=34,
        )
        self.ai_template_combo.pack(side="left", padx=(4, 10))
        ttk.Label(ai_bar, text="补充指令(可选):").pack(side="left")
        self.ai_instruction_var = tk.StringVar()
        ttk.Entry(ai_bar, textvariable=self.ai_instruction_var, width=32).pack(side="left", fill="x", expand=True, padx=(4, 0))

        # 可滚动动态字段容器（兼容任意数量字段的未来 XxPage）
        fields_outer = ttk.Frame(meta)
        fields_outer.pack(fill="both", expand=True)
        self.fields_canvas = tk.Canvas(fields_outer, height=125, highlightthickness=0)
        fields_scroll = ttk.Scrollbar(fields_outer, orient="vertical", command=self.fields_canvas.yview)
        self.fields_inner = ttk.Frame(self.fields_canvas)
        self._fields_window_id = self.fields_canvas.create_window((0, 0), window=self.fields_inner, anchor="nw")
        self.fields_canvas.configure(yscrollcommand=fields_scroll.set)
        self.fields_inner.bind(
            "<Configure>",
            lambda _e: self.fields_canvas.configure(scrollregion=self.fields_canvas.bbox("all")),
        )
        self.fields_canvas.bind(
            "<Configure>",
            lambda e: self.fields_canvas.itemconfigure(self._fields_window_id, width=e.width),
        )
        self.fields_canvas.pack(side="left", fill="both", expand=True)
        fields_scroll.pack(side="right", fill="y")
        self.fields_inner.columnconfigure(1, weight=1)

        ttk.Label(
            self.fields_inner,
            text="连接站点并选择页面类型后，此处将自动渲染该详情页的全部可填字段（标题、成文日期、封面、摘要、专栏主题、仓库地址等）。",
            foreground="#64748b",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=12)

        footer_meta = ttk.Frame(meta)
        footer_meta.pack(fill="x", pady=(4, 0))
        footer_opts = ttk.Frame(footer_meta)
        footer_opts.pack(fill="x")
        self.allow_new_tags_var = tk.BooleanVar(value=bool(self._saved_cfg.get("allow_new_tags", True)))
        ttk.Checkbutton(
            footer_opts,
            text="允许创建站内尚无的新标签",
            variable=self.allow_new_tags_var,
        ).pack(side="left")

        # html-embed 受控导入选项（默认关闭且不持久化，防止误用于普通导入）
        self.allow_html_embeds_var = tk.BooleanVar(value=False)
        self.chk_html_embeds = ttk.Checkbutton(
            footer_opts,
            text="允许 html-embed 受控导入",
            variable=self.allow_html_embeds_var,
            command=self._on_html_embed_mode_toggled,
        )
        self.chk_html_embeds.pack(side="left", padx=(10, 0))
        self.no_resume_var = tk.BooleanVar(value=False)
        self.chk_no_resume = ttk.Checkbutton(
            footer_opts,
            text="重建作业(不续用断点)",
            variable=self.no_resume_var,
            state="disabled",
        )
        self.chk_no_resume.pack(side="left", padx=(8, 0))

        footer_actions = ttk.Frame(footer_meta)
        footer_actions.pack(fill="x", pady=(4, 0))
        self.btn_batch_import = ttk.Button(footer_actions, text="3) 批量导入已勾选篇目", command=self.run_batch_import)
        self.btn_batch_import.pack(side="right", padx=(6, 0))
        self.btn_import = ttk.Button(footer_actions, text="2) 导入当前草稿", command=self.run_import)
        self.btn_import.pack(side="right", padx=(6, 0))
        self.btn_preflight = ttk.Button(footer_actions, text="1) 预检当前文档", command=self.run_preflight)
        self.btn_preflight.pack(side="right", padx=(6, 0))
        self.btn_ai = ttk.Button(footer_actions, text="AI 自动补全元数据", command=self.run_ai_suggest)
        self.btn_ai.pack(side="right", padx=(6, 0))
        self._action_buttons.extend([self.btn_ai, self.btn_preflight, self.btn_import, self.btn_batch_import])

        # 5. 日志区
        log_box = ttk.LabelFrame(root, text="5. 所选文章导入详情、预检报告与日志", padding=6)
        log_box.pack(fill="both", expand=True)
        self.detail_text = tk.Text(log_box, height=3, wrap="word", state="disabled")
        self.detail_text.pack(fill="x", pady=(0, 4))
        self._set_detail_text(format_item_detail(None))
        log_tools = ttk.Frame(log_box)
        log_tools.pack(fill="x", pady=(0, 4))
        self.btn_open_last = ttk.Button(log_tools, text="在浏览器打开最近创建的草稿", command=self._open_last_edit_url, state="disabled")
        self.btn_open_last.pack(side="left")
        ttk.Button(log_tools, text="清空日志", command=lambda: self.log_text.delete("1.0", "end")).pack(side="right")

        log_inner = ttk.Frame(log_box)
        log_inner.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_inner, height=5, wrap="word")
        log_scroll = ttk.Scrollbar(log_inner, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

    def _persist_prefs(self) -> None:
        save_non_sensitive_config(
            {
                "site_url": _safe_config_site_url(self.url_var.get()),
                "allow_insecure_http": bool(self.insecure_http_var.get()),
                "containers_only": bool(self.containers_only_var.get()),
                "allow_new_tags": bool(self.allow_new_tags_var.get()),
                "last_type_key": self._selected_type_key(),
            }
        )

    def _selected_batch_item(self) -> BatchItemResult | None:
        if self.selected_source_path:
            return self.import_batch.get(self.selected_source_path)
        if self.scanned is not None:
            return self.import_batch.get(self.scanned.markdown_path)
        return None

    def _set_detail_text(self, text: str) -> None:
        # sanitize_text 会拦截换行符，因此按行清洗以保留合法的多行详情展示。
        safe_lines = [sanitize_text(line) if line else "" for line in str(text).splitlines()]
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", "\n".join(safe_lines))
        self.detail_text.configure(state="disabled")

    def _refresh_batch_controls(self) -> None:
        """统一刷新顶部汇总条、详情区与各批次操作按钮的文案和启停状态。"""
        self.batch_summary_var.set(format_batch_summary(self.import_batch))
        selected = self._selected_batch_item()
        self._set_detail_text(format_item_detail(selected))
        states = compute_batch_action_states(
            self.import_batch,
            selected,
            is_busy=self._is_busy,
            last_edit_url=self.last_edit_url,
            allow_html_embeds=bool(self.allow_html_embeds_var.get()),
        )
        self.btn_retry_failed.configure(
            text=states["retry_label"],
            state="normal" if states["retry_enabled"] else "disabled",
        )
        self.btn_reconcile_unknown.configure(
            text=states["reconcile_label"],
            state="normal" if states["reconcile_enabled"] else "disabled",
        )
        self.btn_open_selected.configure(
            text=states["open_selected_label"],
            state="normal" if states["open_selected_enabled"] else "disabled",
        )
        self.btn_open_last.configure(state="normal" if states["open_last_enabled"] else "disabled")
        try:
            self.btn_ai.configure(state="normal" if states["ai_enabled"] else "disabled")
        except Exception:
            pass

    def _set_busy(self, busy: bool, status_text: str = "") -> None:
        self._is_busy = busy
        state = "disabled" if busy else "normal"
        for btn in self._action_buttons:
            try:
                btn.configure(state=state)
            except Exception:
                pass
        try:
            self.type_combo.configure(state="disabled" if busy else "readonly")
            self.chk_html_embeds.configure(state=state)
            self.chk_batch_ai.configure(
                state="disabled" if (busy or bool(self.allow_html_embeds_var.get())) else "normal"
            )
            self.chk_no_resume.configure(
                state="normal" if (not busy and bool(self.allow_html_embeds_var.get())) else "disabled"
            )
        except Exception:
            pass
        self._refresh_batch_controls()
        if status_text:
            self.status_var.set(sanitize_text(status_text))

    def _on_html_embed_mode_toggled(self) -> None:
        enabled = bool(self.allow_html_embeds_var.get())
        if enabled:
            self.chk_no_resume.configure(state="normal")
            self.batch_ai_var.set(False)
            self.chk_batch_ai.configure(state="disabled")
            self.btn_ai.configure(state="disabled")
            if self.cover_override_path is not None:
                self.cover_override_path = None
                self._log("[提醒] 已启用 html-embed 受控导入：自动清除手工封面覆盖，请在 Front Matter 中使用 cover 字段。")
        else:
            self.no_resume_var.set(False)
            self.chk_no_resume.configure(state="disabled")
            self.chk_batch_ai.configure(state="normal")
            if not self._is_busy:
                self.btn_ai.configure(state="normal")
        if self.scanned:
            self._scan(self.scanned.markdown_path, self.scanned.root_dir, keep_edits=True)

    def _log(self, msg: str) -> None:
        self.log_text.insert("end", sanitize_text(msg) + "\n")
        self.log_text.see("end")

    def _open_last_edit_url(self) -> None:
        if self.last_edit_url:
            webbrowser.open(self.last_edit_url)

    def _open_selected_draft(self) -> None:
        if self._is_busy:
            return
        item = self._selected_batch_item()
        if item is not None and item.state == ImportState.SUCCEEDED and item.draft_url:
            webbrowser.open(item.draft_url)

    def _selected_type_key(self) -> str:
        label = self.type_var.get()
        for key, item in self.catalog_types.items():
            if f"{item['label']} ({key})" == label:
                return key
        return ""

    def _selected_parent_id(self) -> int:
        if self.selected_parent_obj:
            return int(self.selected_parent_obj["id"])
        return 0

    def _selected_ai_template_key(self) -> str:
        return self._ai_template_label_to_key.get(self.ai_template_var.get(), "")

    # ---------------- 动态字段构建与读写 ----------------
    def _rebuild_dynamic_fields(self, type_key: str) -> None:
        for child in self.fields_inner.winfo_children():
            child.destroy()
        self.dynamic_widgets.clear()
        self.cover_override_path = None

        schema = self.catalog_types.get(type_key) or {}
        fields = schema.get("fields") or []
        if not fields:
            ttk.Label(self.fields_inner, text="该页面类型未声明可编辑元数据字段。").grid(row=0, column=0, sticky="w", pady=8)
            return

        for row_idx, fdef in enumerate(fields):
            fname = str(fdef.get("name") or "")
            flabel = str(fdef.get("label") or fname)
            ftype = str(fdef.get("field_type") or "string")
            required = bool(fdef.get("required", False))
            default_val = fdef.get("default")
            choices = list(fdef.get("choices") or [])
            help_text = str(fdef.get("help_text") or "")

            title_txt = f"{flabel}{'*' if required else ''}:"
            ttk.Label(self.fields_inner, text=title_txt).grid(row=row_idx, column=0, sticky="nw", padx=(0, 8), pady=3)

            cell = ttk.Frame(self.fields_inner)
            cell.grid(row=row_idx, column=1, sticky="ew", pady=3)
            cell.columnconfigure(0, weight=1)

            entry_info: dict[str, Any] = {"def": fdef, "field_type": ftype}

            if ftype == "text":
                txt = tk.Text(cell, height=3, wrap="word")
                txt.grid(row=0, column=0, sticky="ew")
                if default_val:
                    txt.insert("1.0", str(default_val))
                entry_info["widget"] = txt
            elif ftype == "select":
                label_to_val: dict[str, str] = {}
                val_to_label: dict[str, str] = {}
                display_opts: list[str] = []
                if not required:
                    empty_lbl = "（留空 / 默认）"
                    display_opts.append(empty_lbl)
                    label_to_val[empty_lbl] = ""
                    val_to_label[""] = empty_lbl
                for c_item in choices:
                    if isinstance(c_item, (list, tuple)) and len(c_item) >= 2:
                        c_val, c_lbl = str(c_item[0]), str(c_item[1])
                    else:
                        c_val = c_lbl = str(c_item)
                    disp = f"{c_lbl} ({c_val})" if c_lbl != c_val else c_lbl
                    display_opts.append(disp)
                    label_to_val[disp] = c_val
                    val_to_label[c_val] = disp
                var = tk.StringVar()
                combo = ttk.Combobox(cell, textvariable=var, values=display_opts, state="readonly")
                combo.grid(row=0, column=0, sticky="ew")
                init_key = str(default_val) if default_val is not None else ""
                if init_key in val_to_label:
                    var.set(val_to_label[init_key])
                elif display_opts:
                    var.set(display_opts[0])
                entry_info.update({"var": var, "widget": combo, "label_to_val": label_to_val, "val_to_label": val_to_label})
            elif ftype == "image_ref":
                var = tk.StringVar(value=str(default_val or ""))
                ent = ttk.Entry(cell, textvariable=var)
                ent.grid(row=0, column=0, sticky="ew")
                ttk.Button(cell, text="选图...", width=7, command=lambda n=fname: self._pick_cover_image(n)).grid(row=0, column=1, padx=(4, 0))
                ttk.Button(cell, text="清空", width=5, command=lambda n=fname: self._clear_cover_image(n)).grid(row=0, column=2, padx=(4, 0))
                entry_info.update({"var": var, "widget": ent})
            elif ftype == "date":
                var = tk.StringVar(value=str(default_val or ""))
                ent = ttk.Entry(cell, textvariable=var)
                ent.grid(row=0, column=0, sticky="ew")
                ttk.Button(cell, text="今日", width=5, command=lambda v=var: v.set(date.today().isoformat())).grid(row=0, column=1, padx=(4, 0))
                entry_info.update({"var": var, "widget": ent})
            else:
                var = tk.StringVar(value=str(default_val if default_val is not None else ""))
                ent = ttk.Entry(cell, textvariable=var)
                ent.grid(row=0, column=0, sticky="ew")
                entry_info.update({"var": var, "widget": ent})

            if help_text:
                ttk.Label(cell, text=help_text, foreground="#64748b", font=("", 8)).grid(
                    row=1, column=0, columnspan=3, sticky="w"
                )

            self.dynamic_widgets[fname] = entry_info

        if self.scanned:
            self._populate_fields_from_front_matter(self.scanned.front_matter)

    def _get_field_value(self, fname: str) -> str:
        info = self.dynamic_widgets.get(fname)
        if not info:
            return ""
        ftype = info["field_type"]
        if ftype == "text":
            return info["widget"].get("1.0", "end").strip()
        if ftype == "select":
            disp = info["var"].get()
            return info["label_to_val"].get(disp, "")
        return info["var"].get().strip()

    def _set_field_value(self, fname: str, value: Any) -> None:
        info = self.dynamic_widgets.get(fname)
        if not info:
            return
        ftype = info["field_type"]
        text_val = "" if value is None else str(value).strip()
        if ftype == "text":
            w = info["widget"]
            w.delete("1.0", "end")
            if text_val:
                w.insert("1.0", text_val)
        elif ftype == "select":
            v2l = info["val_to_label"]
            if text_val in v2l:
                info["var"].set(v2l[text_val])
            else:
                for disp, key in info["label_to_val"].items():
                    if text_val and (text_val == key or disp.startswith(f"{text_val} (") or disp == text_val):
                        info["var"].set(disp)
                        return
        else:
            info["var"].set(text_val)

    def _populate_fields_from_front_matter(self, fm: dict[str, Any]) -> None:
        """切换文档后将 YAML Front Matter 中的已知字段预填进动态表单，未填写的字段重置为默认值。"""
        fm = fm or {}
        for fname, info in self.dynamic_widgets.items():
            fdef = info["def"]
            default_val = fdef.get("default")
            raw = None
            if fname in fm and fm.get(fname) is not None:
                raw = fm.get(fname)
            elif fname == "authored_on" and fm.get("date") is not None:
                raw = fm.get("date")
            elif fname == "intro" and fm.get("summary") is not None:
                raw = fm.get("summary")
            elif fname == "summary" and fm.get("intro") is not None:
                raw = fm.get("intro")

            if raw is None:
                self._set_field_value(fname, "" if default_val is None else default_val)
            elif fname == "tags" and isinstance(raw, (list, tuple)):
                self._set_field_value(fname, ", ".join(str(x).strip() for x in raw if str(x).strip()))
            else:
                self._set_field_value(fname, raw)

    def _pick_cover_image(self, fname: str) -> None:
        if bool(self.allow_html_embeds_var.get()):
            messagebox.showwarning(
                "提示",
                "html-embed 受控导入不接受手工覆盖封面；请在 Markdown 的 Front Matter 中用 cover 指定相对图片路径。",
            )
            return
        path = filedialog.askopenfilename(
            title="选择封面图片",
            filetypes=[("图片文件", "*.png *.jpg *.jpeg *.webp *.gif *.bmp *.avif"), ("所有文件", "*.*")],
        )
        if not path:
            return
        self.cover_override_path = Path(path)
        if self.scanned:
            self._scan(self.scanned.markdown_path, self.scanned.root_dir, keep_edits=True)
            if self.scanned and self.scanned.cover_asset_key:
                self._set_field_value(fname, self.scanned.cover_asset_key)
        else:
            self._set_field_value(fname, self.cover_override_path.name)

    def _clear_cover_image(self, fname: str) -> None:
        self.cover_override_path = None
        self._set_field_value(fname, "")
        if self.scanned:
            self._scan(self.scanned.markdown_path, self.scanned.root_dir, keep_edits=True)

    def _cancel_parent_search_timer(self) -> None:
        after_id = self.__dict__.get("_parent_search_after_id")
        if after_id and self.__dict__.get("tk") is not None:
            try:
                self.after_cancel(after_id)
            except Exception:
                pass
        self._parent_search_after_id = None

    def _can_filter_parents_locally(self, type_key: str, containers_only: bool) -> dict[str, Any] | None:
        if not containers_only or not type_key:
            return None
        cache_map = self.__dict__.get("_parent_cache_by_type") or {}
        cache = cache_map.get(type_key)
        if cache is not None and not bool(cache.get("parents_has_more", True)):
            return cache
        return None

    def _trigger_debounced_parent_search(self) -> None:
        self._parent_search_after_id = None
        self.refresh_parents(force_remote=False)

    def _on_parent_search_key(self, event=None) -> None:
        keysym = getattr(event, "keysym", "") if event is not None else ""
        if keysym in _PARENT_SEARCH_IGNORED_KEYSYMS:
            return
        raw_kw = self.parent_search_var.get().strip()
        kw = raw_kw.casefold()
        tkey = self._selected_type_key()
        containers_only = bool(self.containers_only_var.get())
        cache = self._can_filter_parents_locally(tkey, containers_only)
        if cache is not None:
            # 本地 0ms 瞬时过滤，并递增序列号丢弃可能仍在途的旧远程搜索
            self._cancel_parent_search_timer()
            self.parent_request_seq = int(self.__dict__.get("parent_request_seq", 0)) + 1
            self.parents_list = list(cache["parents"])
            self.parents_has_more = False
            self._render_parent_list(kw)
            return

        self._render_parent_list(kw)
        if self.client and tkey:
            self._cancel_parent_search_timer()
            self._parent_search_after_id = self.after(280, self._trigger_debounced_parent_search)

    def _render_parent_list(self, local_filter: str = "") -> None:
        prev_selected_id = (
            self.selected_parent_obj.get("id")
            if isinstance(self.selected_parent_obj, dict)
            else None
        )
        self.parent_listbox.delete(0, "end")
        self._displayed_parents = []
        kw = local_filter.strip().casefold()
        for p in self.parents_list:
            kind_badge = "栏目" if p.get("is_container", True) else "文章"
            ctype_lbl = p.get("content_type_label") or p.get("content_type") or ""
            bpath = p.get("breadcrumb_path") or p.get("title") or ""
            url_path = p.get("url_path", "")
            line = f"[{kind_badge}·{ctype_lbl}] {bpath}  (ID={p['id']}, {url_path})"
            if kw and not _matches_parent_keyword(p, kw) and kw not in line.casefold():
                continue
            self._displayed_parents.append(p)
            self.parent_listbox.insert("end", line)
        if self._displayed_parents:
            selected_idx = 0
            if prev_selected_id is not None:
                for idx, item in enumerate(self._displayed_parents):
                    if item.get("id") == prev_selected_id:
                        selected_idx = idx
                        break
            self.parent_listbox.selection_clear(0, "end")
            self.parent_listbox.selection_set(selected_idx)
            self._set_selected_parent(self._displayed_parents[selected_idx])
        else:
            self.selected_parent_obj = None
            self.parent_detail_var.set("当前筛选条件下没有可导入的父位置（若要挂在普通文章下，请取消勾选“仅显示栏目容器页”并点“搜索服务端”）。")

    def _on_parent_selected(self, _event=None) -> None:
        sel = self.parent_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if 0 <= idx < len(getattr(self, "_displayed_parents", [])):
            self._set_selected_parent(self._displayed_parents[idx])

    def _set_selected_parent(self, p: dict) -> None:
        self.selected_parent_obj = p
        allowed = "、".join(item["label"] for item in (p.get("allowed_child_types") or [])) or "当前所选类型"
        self.parent_detail_var.set(
            f"已选目标：{p.get('breadcrumb_path') or p['title']}\n"
            f"节点类型：{p.get('content_type_label', '')} (ID={p['id']}，路径={p.get('url_path', '')})  |  该位置允许导入：{allowed}"
        )

    def _on_type_changed(self, _event=None) -> None:
        tkey = self._selected_type_key()
        if tkey:
            self._rebuild_dynamic_fields(tkey)
            self._persist_prefs()
            self.refresh_parents(force_remote=True)

    def connect_site(self) -> None:
        url = self.url_var.get().strip()
        secret = self.auth_var.get().strip()
        insecure = bool(self.insecure_http_var.get())
        if not url or not secret:
            messagebox.showwarning("提示", "请先填写站点地址与配对码或导入令牌。")
            return

        self._set_busy(True, "正在连接站点并拉取页面类型与 AI 模板...")

        def _worker() -> None:
            try:
                client = MarkdownImportClient(url, allow_insecure_http=insecure)
                pair_res = None
                if secret.upper().startswith("PAIR-"):
                    pair_res = client.exchange_pair_code(secret)
                else:
                    client.token = secret
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_catalog = pool.submit(client.fetch_catalog)
                    fut_templates = pool.submit(client.fetch_ai_templates)
                    catalog = fut_catalog.result()
                    ai_tpl_resp = fut_templates.result()
                self.after(0, self._on_connected, client, pair_res, catalog, ai_tpl_resp)
            except Exception as exc:
                self.after(0, self._on_worker_error, "连接失败", str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_connected(
        self,
        client: MarkdownImportClient,
        pair_res: dict | None,
        catalog: dict,
        ai_tpl_resp: dict,
    ) -> None:
        self._set_busy(False, "已连接站点")
        self.client = client
        self._cancel_parent_search_timer()
        self._parent_cache_by_type = {}
        self.parents_has_more = False
        self.parent_request_seq = int(self.__dict__.get("parent_request_seq", 0)) + 1
        if pair_res:
            self.auth_var.set(pair_res["token"])
            self._log("配对成功，已换取短期导入令牌。")
        # 若连接前已载入文件列表，重新按客户端读取未完成断点，但不覆盖本次会话已有结果。
        for md_path in self.folder_mds:
            existing = self.import_batch.get(md_path)
            if existing is None or existing.state == ImportState.PENDING:
                loaded = client.load_item(md_path)
                if loaded.state != ImportState.PENDING:
                    self._apply_batch_item(loaded)

        self.catalog_types = {t["type_key"]: t for t in catalog.get("types", [])}
        values = [f"{t['label']} ({t['type_key']})" for t in self.catalog_types.values()]
        self.type_combo["values"] = values

        # 同步 AI 提示词模板列表
        self.ai_templates = list(ai_tpl_resp.get("templates") or [])
        self._ai_template_label_to_key = {AUTO_TEMPLATE_LABEL: ""}
        tpl_labels = [AUTO_TEMPLATE_LABEL]
        for tpl in self.ai_templates:
            tid = str(tpl.get("id") or "").strip()
            tlabel = str(tpl.get("label") or tid).strip()
            if tid:
                disp = f"{tlabel} ({tid})"
                self._ai_template_label_to_key[disp] = tid
                tpl_labels.append(disp)
        self.ai_template_combo["values"] = tpl_labels
        self.ai_template_var.set(AUTO_TEMPLATE_LABEL)

        ai_state = "开启" if catalog.get("ai_enabled") else "本地兜底模式"
        self._log(
            f"连接成功！共发现 {len(values)} 种页面类型、{len(self.ai_templates)} 套 AI 提示词模板（AI 服务端状态: {ai_state}）。"
        )

        if values:
            preferred = self._saved_cfg.get("last_type_key") or ""
            chosen_idx = 0
            if preferred:
                for idx, val in enumerate(values):
                    if val.endswith(f"({preferred})"):
                        chosen_idx = idx
                        break
            self.type_combo.current(chosen_idx)
            self._rebuild_dynamic_fields(self._selected_type_key())
            self._persist_prefs()
            self.refresh_parents(force_remote=True)

    def _on_worker_error(self, title: str, message: str) -> None:
        safe_msg = sanitize_text(message)
        self._set_busy(False, f"{title}")
        self._log(f"[{title}] {safe_msg}")
        messagebox.showerror(title, safe_msg)

    def refresh_parents(self, *, force_remote: bool = False) -> None:
        self._cancel_parent_search_timer()
        if not self.client:
            return
        tkey = self._selected_type_key()
        if not tkey:
            return
        client = self.client
        search_var = self.__dict__.get("parent_search_var")
        q = search_var.get().strip() if search_var is not None else ""
        containers_only = bool(self.containers_only_var.get())
        self._persist_prefs()

        if not force_remote:
            cache = self._can_filter_parents_locally(tkey, containers_only)
            if cache is not None:
                self.parent_request_seq = int(self.__dict__.get("parent_request_seq", 0)) + 1
                self.parents_list = list(cache["parents"])
                self.parents_has_more = False
                self._render_parent_list(q.casefold())
                self.status_var.set(sanitize_text(f"已本地筛选 {len(self._displayed_parents)} 个可选目标父位置"))
                return

        seq = int(self.__dict__.get("parent_request_seq", 0)) + 1
        self.parent_request_seq = seq
        self.status_var.set("正在拉取可导入的目标父栏目...")

        def _worker() -> None:
            try:
                cat = _fetch_parents_catalog(
                    client,
                    type_key=tkey,
                    q=q,
                    containers_only=containers_only,
                    limit=200,
                )
                parents = list(cat.get("parents") or [])
                parents_has_more = (
                    bool(cat["parents_has_more"])
                    if isinstance(cat.get("parents_has_more"), bool)
                    else True
                )
                self.after(
                    0,
                    self._on_parents_loaded,
                    parents,
                    seq,
                    tkey,
                    q,
                    containers_only,
                    parents_has_more,
                )
            except Exception as exc:
                self.after(0, self._on_parents_error, str(exc), seq)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_parents_loaded(
        self,
        parents: list[dict],
        seq: int | None = None,
        type_key: str = "",
        q: str = "",
        containers_only: bool = True,
        parents_has_more: bool | None = None,
    ) -> None:
        if seq is not None and seq != int(self.__dict__.get("parent_request_seq", 0)):
            return
        if parents_has_more is not None:
            self.parents_has_more = bool(parents_has_more)
            if containers_only and not q and type_key:
                cache_map = self.__dict__.get("_parent_cache_by_type")
                if cache_map is None:
                    cache_map = {}
                    self._parent_cache_by_type = cache_map
                cache_map[type_key] = {
                    "parents": list(parents),
                    "parents_has_more": bool(parents_has_more),
                }
        self.parents_list = list(parents)
        self.status_var.set(sanitize_text(f"已加载 {len(parents)} 个可选目标父位置"))
        # 仅刷新候选列表，绝不覆盖用户正在输入的搜索词
        search_var = self.__dict__.get("parent_search_var")
        current_kw = search_var.get().strip().casefold() if search_var is not None else ""
        self._render_parent_list(current_kw)

    def _on_parents_error(self, msg: str, seq: int | None = None) -> None:
        if seq is not None and seq != int(self.__dict__.get("parent_request_seq", 0)):
            return
        self.status_var.set("拉取父栏目失败")
        self._log(f"拉取父栏目失败: {sanitize_text(msg)}")

    def copy_template(self) -> None:
        tkey = self._selected_type_key() or "blog_page"
        tpl = self.catalog_types.get(tkey, {}).get("template_markdown") or render_front_matter_template(tkey)
        self.clipboard_clear()
        self.clipboard_append(tpl)
        self._log(f"已复制 [{tkey}] 标准 YAML Front Matter 模板到剪贴板。")

    # ---------------- 文件选择与批量列表 ----------------
    def _tree_iid(self, md_path: str | Path) -> str:
        return normalize_source_path(md_path)

    def _apply_batch_item(self, item: BatchItemResult) -> None:
        """将最新逐篇结果写入 ImportBatch 并同步列表「导入结果」列、汇总条与详情区。"""
        self.import_batch.update_result(item)
        iid = item.source_path
        if self.file_tree.exists(iid):
            vals = list(self.file_tree.item(iid, "values"))
            if len(vals) >= 4:
                vals[3] = format_item_result_cell(item)
                self.file_tree.item(iid, values=vals)
        if item.state == ImportState.SUCCEEDED and item.draft_url:
            self.last_edit_url = item.draft_url
        self._refresh_batch_controls()

    def _populate_file_tree(self, mds: list[Path], default_checked: bool) -> None:
        self.file_tree.delete(*self.file_tree.get_children())
        self.batch_checked.clear()
        self.scan_statuses.clear()
        self.import_batch = ImportBatch()
        self.selected_source_path = ""
        for p in mds:
            item = load_initial_batch_item(p, self.client)
            self.import_batch.update_result(item)
            iid = item.source_path
            self.batch_checked[iid] = default_checked
            self.scan_statuses[iid] = "待扫描"
            mark = "☑" if default_checked else "☐"
            self.file_tree.insert(
                "",
                "end",
                iid=iid,
                values=(mark, p.name, "待扫描", format_item_result_cell(item)),
            )
        if mds:
            first_iid = self._tree_iid(mds[0])
            self.selected_source_path = first_iid
            self.file_tree.selection_set(first_iid)
            self.file_tree.focus(first_iid)
        self._update_batch_info_label()
        self._refresh_batch_controls()

    def _update_batch_info_label(self) -> None:
        total = len(self.folder_mds)
        checked = sum(1 for v in self.batch_checked.values() if v)
        self.batch_info_var.set(f"已载入 {total} 篇，已勾选 {checked} 篇（点击“批量”列勾选，Enter 打开所选草稿）")

    def _set_all_batch_checked(self, state: bool) -> None:
        if self._is_busy:
            return
        for iid in list(self.batch_checked.keys()):
            self.batch_checked[iid] = state
            vals = list(self.file_tree.item(iid, "values"))
            if vals:
                vals[0] = "☑" if state else "☐"
                self.file_tree.item(iid, values=vals)
        self._update_batch_info_label()

    def _toggle_tree_item_check(self, iid: str) -> None:
        if self._is_busy or iid not in self.batch_checked:
            return
        new_state = not self.batch_checked[iid]
        self.batch_checked[iid] = new_state
        vals = list(self.file_tree.item(iid, "values"))
        if vals:
            vals[0] = "☑" if new_state else "☐"
            self.file_tree.item(iid, values=vals)
        self._update_batch_info_label()

    def _on_file_tree_click(self, event) -> None:
        col = self.file_tree.identify_column(event.x)
        iid = self.file_tree.identify_row(event.y)
        if iid and col == "#1":
            self._toggle_tree_item_check(iid)

    def _on_file_tree_double_click(self, event) -> None:
        col = self.file_tree.identify_column(event.x)
        iid = self.file_tree.identify_row(event.y)
        if not iid:
            return
        if col == "#4":
            self.selected_source_path = iid
            self._open_selected_draft()
            return
        self._toggle_tree_item_check(iid)

    def _on_file_tree_return(self, _event=None) -> None:
        self._open_selected_draft()

    def _on_file_tree_select(self, _event=None) -> None:
        sel = self.file_tree.selection()
        if not sel or not self.folder_root:
            return
        iid = sel[0]
        self.selected_source_path = iid
        self._refresh_batch_controls()
        chosen = Path(iid)
        if self.scanned and self._tree_iid(self.scanned.markdown_path) == iid:
            return
        self.cover_override_path = None
        self.src_var.set(str(chosen))
        self._scan(chosen, self.folder_root)

    def _set_scan_status(self, md_path: Path, status_text: str) -> None:
        """仅更新「扫描 / 预检」列，绝不覆盖「导入结果」列或 ImportBatch。"""
        iid = self._tree_iid(md_path)
        safe_status = sanitize_text(status_text)
        self.scan_statuses[iid] = safe_status
        if self.file_tree.exists(iid):
            vals = list(self.file_tree.item(iid, "values"))
            if len(vals) >= 4:
                vals[2] = safe_status
                self.file_tree.item(iid, values=vals)

    def pick_file(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Markdown", "*.md *.markdown")])
        if path:
            md_path = Path(path).resolve()
            self.folder_root = md_path.parent
            self.folder_mds = [md_path]
            self.cover_override_path = None
            self.src_var.set(str(md_path))
            self._populate_file_tree(self.folder_mds, default_checked=True)
            self._scan(md_path, md_path.parent)

    def pick_folder(self) -> None:
        folder = filedialog.askdirectory()
        if not folder:
            return
        root, mds = list_root_markdown_files(folder)
        if not mds:
            messagebox.showwarning("无可用文件", "该文件夹顶层未找到 .md 或 .markdown 文件。")
            return
        self.folder_root = root
        self.folder_mds = mds
        self.cover_override_path = None
        chosen = mds[0]
        self.src_var.set(str(chosen))
        self._populate_file_tree(mds, default_checked=True)
        if len(mds) > 1:
            self._log(f"检测到 {len(mds)} 篇顶层 Markdown：可单篇切换预览，或直接点「批量导入已勾选篇目」。")
        self._scan(chosen, root)

    def _scan(self, md_path: Path, root_dir: Path, *, keep_edits: bool = False) -> None:
        html_var = getattr(self, "allow_html_embeds_var", None)
        allow_html = bool(html_var.get()) if html_var is not None else False
        try:
            self.scanned = scan_markdown_source(
                md_path,
                root_dir=root_dir,
                cover_override_path=None if allow_html else self.cover_override_path,
                offline_html_embeds=allow_html,
            )
            if not keep_edits:
                self._populate_fields_from_front_matter(self.scanned.front_matter)
            summary_status = (
                f"资源 {len(self.scanned.assets)} | 缺失 {len(self.scanned.missing_assets)}"
                f" | 告警 {len(self.scanned.warnings)}"
            )
            if allow_html or self.scanned.has_html_embeds:
                summary_status += f" | HTML块 {len(self.scanned.html_embeds)}"
            self._set_scan_status(md_path, summary_status)
            self._log(
                f"扫描完成: {self.scanned.source_name} | 本地资源 {len(self.scanned.assets)} 个"
                f" | html-embed {len(self.scanned.html_embeds)} 个"
                f" | 缺失 {len(self.scanned.missing_assets)} | 拦截 {len(self.scanned.blocked_paths)}"
                f" | 提醒 {len(self.scanned.warnings)}"
            )
            for he in self.scanned.html_embed_errors:
                self._log(f"  [html-embed 错误] {he}")
            for w in self.scanned.warnings:
                self._log(f"  [提醒] {w}")
            for m in self.scanned.missing_assets:
                self._log(f"  [缺失文件] {m}")
            for b in self.scanned.blocked_paths:
                self._log(f"  [路径拦截] {b}")
        except Exception as exc:
            self.scanned = None
            messagebox.showerror("扫描失败", sanitize_text(exc))

    def _collect_edits(self) -> dict[str, Any]:
        """从动态字段控件按服务端下发 Schema 收集用户编辑值，零硬编码具体 Page 类型。"""
        edits: dict[str, Any] = {"allow_new_tags": bool(self.allow_new_tags_var.get())}
        for fname, info in self.dynamic_widgets.items():
            val = self._get_field_value(fname)
            if not val:
                continue
            if info["field_type"] == "integer":
                try:
                    edits[fname] = int(val)
                except ValueError:
                    edits[fname] = val
            else:
                edits[fname] = val
        if self.scanned and self.scanned.cover_asset_key:
            edits["cover"] = self.scanned.cover_asset_key
        return edits

    # ---------------- AI 补全 / 预检 / 单篇导入 / 批量导入 ----------------
    def run_ai_suggest(self) -> None:
        if not self.client or not self.scanned:
            messagebox.showwarning("提示", "请先连接站点并选择 Markdown 文件。")
            return
        guard_err = validate_gui_html_embed_guardrails(
            allow_html_embeds=bool(self.allow_html_embeds_var.get()),
            no_resume=bool(self.no_resume_var.get()),
            use_ai=True,
            has_cover_override=self.cover_override_path is not None,
        )
        if guard_err:
            messagebox.showwarning("提示", guard_err)
            return
        tkey = self._selected_type_key()
        pid = self._selected_parent_id()
        if pid <= 0:
            messagebox.showwarning("提示", "请先选择有效的目标父栏目。")
            return
        client = self.client
        scanned = self.scanned
        existing_title = self._get_field_value("title")
        allow_new_tags = bool(self.allow_new_tags_var.get())
        template_key = self._selected_ai_template_key()
        user_instruction = self.ai_instruction_var.get().strip()

        self._set_busy(True, "AI 正在阅读全文并生成标题/摘要/标签...")

        def _worker() -> None:
            try:
                res = client.ai_suggest(
                    type_key=tkey,
                    parent_id=pid,
                    source_name=scanned.source_name,
                    markdown_text=scanned.raw_text,
                    existing_title=existing_title,
                    allow_external_processing=True,
                    allow_new_tags=allow_new_tags,
                    template_key=template_key,
                    user_instruction=user_instruction,
                )
                self.after(0, self._on_ai_suggest_done, res)
            except Exception as exc:
                self.after(0, self._on_worker_error, "AI 生成失败", str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_ai_suggest_done(self, res: dict[str, Any]) -> None:
        self._set_busy(False, "AI 元数据建议已生成")
        s = res.get("suggestions") or {}
        if s.get("title") and not self._get_field_value("title"):
            self._set_field_value("title", s["title"])
        if s.get("summary"):
            target_text_field = None
            for candidate in ("intro", "summary"):
                if candidate in self.dynamic_widgets:
                    target_text_field = candidate
                    break
            if target_text_field is None:
                for fname, info in self.dynamic_widgets.items():
                    if info["field_type"] == "text":
                        target_text_field = fname
                        break
            if target_text_field:
                self._set_field_value(target_text_field, s["summary"])
        if s.get("tags") and "tags" in self.dynamic_widgets:
            self._set_field_value("tags", ", ".join(s["tags"]))
        else:
            self._log("提示：未自动匹配到标签，可在标签栏手动补充后导入。")

        tpl_info = res.get("template_key") or "默认"
        tpl_ver = res.get("template_version") or 1
        self._log(f"AI 建议生成完成 | 来源: {res.get('source')} | 模板: {tpl_info} (v{tpl_ver})")
        if res.get("matched_tags"):
            self._log(f"  匹配站内规范标签: {', '.join(res['matched_tags'])}")
        if res.get("suggested_new_tags"):
            self._log(f"  AI 建议新词: {', '.join(res['suggested_new_tags'])}")
        for w in res.get("warnings") or []:
            self._log(f"  [AI 告警] {w}")

    def run_preflight(self) -> None:
        if not self.client or not self.scanned:
            messagebox.showwarning("提示", "请先连接站点并选择 Markdown 文件。")
            return
        allow_html = bool(self.allow_html_embeds_var.get())
        guard_err = validate_gui_html_embed_guardrails(
            allow_html_embeds=allow_html,
            no_resume=bool(self.no_resume_var.get()),
            has_cover_override=self.cover_override_path is not None,
        )
        if guard_err:
            messagebox.showwarning("提示", guard_err)
            return
        tkey = self._selected_type_key()
        pid = self._selected_parent_id()
        if pid <= 0:
            messagebox.showwarning("提示", "请先选择有效的目标父栏目。")
            return
        client = self.client
        scanned = self.scanned
        edits = self._collect_edits()
        self._set_busy(True, f"正在预检 {scanned.source_name}...")

        def _worker() -> None:
            try:
                pre = client.preflight(
                    type_key=tkey,
                    parent_id=pid,
                    scanned=scanned,
                    edits=edits,
                    allow_html_embeds=allow_html,
                )
                self.after(0, self._on_preflight_done, scanned.markdown_path, pre)
            except Exception as exc:
                self.after(0, self._on_worker_error, "预检失败", str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_preflight_done(self, md_path: Path, pre: dict[str, Any]) -> None:
        self._set_busy(False, "预检完成")
        nm = pre["normalized_metadata"]
        if not self._get_field_value("title") and nm.get("title"):
            self._set_field_value("title", nm["title"])
        if not self._get_field_value("authored_on") and nm.get("authored_on"):
            self._set_field_value("authored_on", nm["authored_on"])

        errs = pre.get("errors") or []
        warns = pre.get("warnings") or []
        blockers = pre.get("publish_blockers") or []
        self._log(
            f"预检完成: 标题=《{nm['title']}》(来源: {nm['title_source']}), 日期={nm['authored_on']}, "
            f"错误={len(errs)}, 提醒={len(warns)}, 发布前补齐={len(blockers)}"
        )
        for err in errs:
            self._log(f"  [错误] {err['message']}")
        for w in warns:
            self._log(f"  [提醒] {w['message']}")
        for blk in blockers:
            self._log(f"  [发布前需补齐] {blk['message']}")
        self._set_scan_status(md_path, "预检有错误" if errs else "预检通过")

    def run_import(self) -> None:
        if not self.client or not self.scanned:
            messagebox.showwarning("提示", "请先连接站点并选择 Markdown 文件。")
            return
        allow_html = bool(self.allow_html_embeds_var.get())
        no_resume = bool(self.no_resume_var.get())
        guard_err = validate_gui_html_embed_guardrails(
            allow_html_embeds=allow_html,
            no_resume=no_resume,
            has_cover_override=self.cover_override_path is not None,
        )
        if guard_err:
            messagebox.showwarning("提示", guard_err)
            return
        tkey = self._selected_type_key()
        pid = self._selected_parent_id()
        if pid <= 0:
            messagebox.showwarning("提示", "请先选择有效的目标父栏目。")
            return
        client = self.client
        scanned = self.scanned
        current_item = self.import_batch.get(scanned.markdown_path) or load_initial_batch_item(
            scanned.markdown_path, client
        )
        if current_item.state == ImportState.SUCCEEDED:
            messagebox.showinfo(
                "已导入草稿",
                f"《{current_item.display_name}》已导入为草稿（Page ID={current_item.page_id}），可直接点击「打开所选草稿」。",
            )
            return
        if current_item.state == ImportState.UNKNOWN:
            messagebox.showwarning(
                "请先核对原作业",
                "该文档存在结果未知的导入作业，请先点击「核对未知结果」确认服务端状态，避免重复创建草稿。",
            )
            return
        edits = self._collect_edits()
        cover_override = None if allow_html else self.cover_override_path
        running_item = BatchItemResult(
            source_path=current_item.source_path,
            display_name=current_item.display_name,
            state=ImportState.RUNNING,
            stage="scan",
            idempotency_key=current_item.idempotency_key,
            input_digest=current_item.input_digest,
            job_id=current_item.job_id,
            frozen_edits=current_item.frozen_edits,
            frozen_options=dict(current_item.frozen_options),
        )
        self._apply_batch_item(running_item)
        self._set_busy(True, f"正在导入 {scanned.source_name}...")

        def _worker() -> None:
            result = client.import_item(
                current_item,
                type_key=tkey,
                parent_id=pid,
                scanned=scanned,
                edits=edits,
                root_dir=scanned.root_dir,
                cover_override_path=cover_override,
                progress_cb=lambda st, i, n: self.after(0, self._log, f"上传媒体 ({i}/{n}): {st}"),
                allow_html_embeds=allow_html,
                resume_html_checkpoint=not no_resume,
            )
            self.after(0, self._on_single_import_done, result)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_single_import_done(self, result: BatchItemResult) -> None:
        self._apply_batch_item(result)
        if result.state == ImportState.SUCCEEDED:
            self._set_busy(False, f"草稿导入成功 (Page ID={result.page_id})")
            self._log(f"草稿已创建！Page ID={result.page_id}, Revision={result.revision_id}")
            if result.draft_url:
                self._log(f"后台草稿入口: {result.draft_url}")
                action = "预览" if result.preview_only else "编辑"
                if messagebox.askyesno("导入成功", f"草稿已创建（Page ID={result.page_id}）。是否在浏览器打开{action}？"):
                    webbrowser.open(result.draft_url)
            elif result.safe_hint:
                self._log(f"[提醒] {result.safe_hint}")
        elif result.state == ImportState.UNKNOWN:
            self._set_busy(False, "导入结果待核对，请点击「核对未知结果」")
            self._log(f"[待核对] {result.display_name}: {result.safe_reason} {result.safe_hint}".strip())
            messagebox.showwarning("导入结果待核对", format_item_detail(result))
        else:
            self._set_busy(False, "导入失败")
            self._log(f"[导入失败] {result.display_name}: {result.safe_reason}")
            messagebox.showerror("导入失败", format_item_detail(result))

    def run_batch_import(self) -> None:
        if not self.client or not self.folder_root:
            messagebox.showwarning("提示", "请先连接站点并选择文件夹或文档。")
            return
        tkey = self._selected_type_key()
        pid = self._selected_parent_id()
        if pid <= 0:
            messagebox.showwarning("提示", "请先选择有效的目标父栏目。")
            return
        checked_paths = [p for p in self.folder_mds if self.batch_checked.get(self._tree_iid(p))]
        if not checked_paths:
            messagebox.showwarning("提示", "请至少勾选 1 篇 Markdown 文档后再批量导入。")
            return
        targets: list[tuple[Path, BatchItemResult]] = []
        skipped_succeeded = 0
        skipped_unknown = 0
        for p in checked_paths:
            item = self.import_batch.get(p) or load_initial_batch_item(p, self.client)
            if item.state == ImportState.SUCCEEDED:
                skipped_succeeded += 1
                continue
            if item.state == ImportState.UNKNOWN:
                skipped_unknown += 1
                continue
            if item.state == ImportState.FAILED and not item.retryable:
                continue
            targets.append((p, item))
        if not targets:
            messagebox.showinfo(
                "无可导入项",
                f"已勾选的篇目中无待导入项（已成功 {skipped_succeeded} 篇、待核对 {skipped_unknown} 篇；待核对项请点击「核对未知结果」）。",
            )
            return
        skip_note = ""
        if skipped_succeeded or skipped_unknown:
            skip_note = f"（自动跳过已成功 {skipped_succeeded} 篇、待核对 {skipped_unknown} 篇）"
        if not messagebox.askyesno("确认批量导入", f"即将逐篇导入 {len(targets)} 篇 Markdown 为未发布草稿{skip_note}，是否继续？"):
            return

        client = self.client
        folder_root = self.folder_root
        allow_new_tags = bool(self.allow_new_tags_var.get())
        use_ai = bool(self.batch_ai_var.get())
        allow_html = bool(self.allow_html_embeds_var.get())
        no_resume = bool(self.no_resume_var.get())
        guard_err = validate_gui_html_embed_guardrails(
            allow_html_embeds=allow_html,
            no_resume=no_resume,
            use_ai=use_ai,
            has_cover_override=self.cover_override_path is not None,
        )
        if guard_err:
            messagebox.showwarning("提示", guard_err)
            return
        template_key = self._selected_ai_template_key()
        user_instruction = self.ai_instruction_var.get().strip()
        # 收集除 title/intro/summary/tags/cover/authored_on 外的共享页面级字段（如 GuidePage.topic/difficulty）
        shared_defaults: dict[str, Any] = {"allow_new_tags": allow_new_tags}
        for fname in self.dynamic_widgets:
            if fname in {"title", "intro", "summary", "tags", "cover", "authored_on"}:
                continue
            v = self._get_field_value(fname)
            if v:
                shared_defaults[fname] = v

        summary_field_name = "intro" if "intro" in self.dynamic_widgets else "summary"
        self._set_busy(True, f"正在批量导入 {len(targets)} 篇文档...")

        def _worker() -> None:
            results: list[BatchItemResult] = []
            total = len(targets)
            for idx, (md_path, base_item) in enumerate(targets, start=1):
                running_item = BatchItemResult(
                    source_path=base_item.source_path,
                    display_name=base_item.display_name,
                    state=ImportState.RUNNING,
                    stage="scan",
                    idempotency_key=base_item.idempotency_key,
                    input_digest=base_item.input_digest,
                    job_id=base_item.job_id,
                    frozen_edits=base_item.frozen_edits,
                    frozen_options=dict(base_item.frozen_options),
                )
                self.after(0, self.status_var.set, f"批量导入进度 ({idx}/{total}): {md_path.name}")
                self.after(0, self._apply_batch_item, running_item)
                sc: ScannedMarkdownSource | None = None
                edits: dict[str, Any] | None = None
                if base_item.frozen_edits is None:
                    try:
                        sc = scan_markdown_source(md_path, root_dir=folder_root, offline_html_embeds=allow_html)
                        for w in sc.warnings:
                            self.after(0, self._log, f"[{md_path.name} 提醒] {w}")
                        edits = dict(shared_defaults)
                        if sc.cover_asset_key:
                            edits["cover"] = sc.cover_asset_key
                        if use_ai:
                            sug = client.ai_suggest(
                                type_key=tkey,
                                parent_id=pid,
                                source_name=sc.source_name,
                                markdown_text=sc.raw_text,
                                allow_external_processing=True,
                                allow_new_tags=allow_new_tags,
                                template_key=template_key,
                                user_instruction=user_instruction,
                            )
                            for w in sug.get("warnings") or []:
                                self.after(0, self._log, f"[{md_path.name} AI 告警] {w}")
                            s = sug.get("suggestions") or {}
                            if s.get("title") and not sc.front_matter.get("title"):
                                edits["title"] = s["title"]
                            if s.get("summary") and not (sc.front_matter.get("intro") or sc.front_matter.get("summary")):
                                edits[summary_field_name] = s["summary"]
                            if s.get("tags") and not sc.front_matter.get("tags"):
                                edits["tags"] = s["tags"]
                    except Exception as exc:
                        failed_res = BatchItemResult(
                            source_path=base_item.source_path,
                            display_name=base_item.display_name,
                            state=ImportState.FAILED,
                            stage="scan",
                            error_code="prepare_failed",
                            safe_reason=sanitize_text(exc),
                            retryable=True,
                            frozen_options=dict(base_item.frozen_options),
                        )
                        results.append(failed_res)
                        self.after(0, self._apply_batch_item, failed_res)
                        self.after(0, self._log, f"[失败 {idx}/{total}] {md_path.name}: {failed_res.safe_reason}")
                        continue

                res_item = client.import_item(
                    base_item,
                    type_key=base_item.frozen_options.get("type_key") or tkey,
                    parent_id=int(base_item.frozen_options.get("parent_id") or pid),
                    scanned=sc,
                    edits=edits,
                    root_dir=folder_root,
                    allow_html_embeds=bool(base_item.frozen_options.get("allow_html_embeds", allow_html)),
                    resume_html_checkpoint=not no_resume,
                )
                results.append(res_item)
                self.after(0, self._apply_batch_item, res_item)
                self.after(0, self._log_batch_item_outcome, idx, total, res_item)

            self.after(0, self._on_batch_run_done, "批量导入", results)

        threading.Thread(target=_worker, daemon=True).start()

    def run_retry_failed(self) -> None:
        """仅重试当前批次中可重试的失败项，复用原冻结编辑值与幂等键，不重跑成功项或 AI。"""
        if not self.client:
            messagebox.showwarning("提示", "请先连接站点后再重试失败项。")
            return
        targets = self.import_batch.retry_targets()
        if not targets:
            messagebox.showinfo("提示", "当前没有可重试的失败项。")
            return
        client = self.client
        fallback_tkey = self._selected_type_key()
        fallback_pid = self._selected_parent_id()
        fallback_html = bool(self.allow_html_embeds_var.get())
        folder_root = self.folder_root
        self._set_busy(True, f"正在仅重试 {len(targets)} 篇失败项...")

        def _worker() -> None:
            results: list[BatchItemResult] = []
            total = len(targets)
            for idx, item in enumerate(targets, start=1):
                running_item = BatchItemResult(
                    source_path=item.source_path,
                    display_name=item.display_name,
                    state=ImportState.RUNNING,
                    stage="scan",
                    idempotency_key=item.idempotency_key,
                    input_digest=item.input_digest,
                    job_id=item.job_id,
                    frozen_edits=item.frozen_edits,
                    frozen_options=dict(item.frozen_options),
                )
                self.after(0, self.status_var.set, f"重试失败项 ({idx}/{total}): {item.display_name}")
                self.after(0, self._apply_batch_item, running_item)
                opts = item.frozen_options
                res_item = client.import_item(
                    item,
                    type_key=str(opts.get("type_key") or fallback_tkey),
                    parent_id=int(opts.get("parent_id") or fallback_pid),
                    root_dir=opts.get("root_dir") or folder_root,
                    cover_override_path=opts.get("cover_override_path"),
                    allow_html_embeds=bool(opts.get("allow_html_embeds", fallback_html)),
                    resume_html_checkpoint=True,
                )
                results.append(res_item)
                self.after(0, self._apply_batch_item, res_item)
                self.after(0, self._log_batch_item_outcome, idx, total, res_item)
            self.after(0, self._on_batch_run_done, "失败项重试", results)

        threading.Thread(target=_worker, daemon=True).start()

    def run_reconcile_unknown(self) -> None:
        """仅核对当前批次中结果未知（UNKNOWN）的篇目，查询服务端原作业避免重复创建草稿。"""
        if not self.client:
            messagebox.showwarning("提示", "请先连接站点后再核对未知结果。")
            return
        targets = self.import_batch.unknown_targets()
        if not targets:
            messagebox.showinfo("提示", "当前没有待核对项。")
            return
        client = self.client
        folder_root = self.folder_root
        self._set_busy(True, f"正在核对 {len(targets)} 篇待核对项...")

        def _worker() -> None:
            results: list[BatchItemResult] = []
            total = len(targets)
            for idx, item in enumerate(targets, start=1):
                self.after(0, self.status_var.set, f"核对未知结果 ({idx}/{total}): {item.display_name}")
                res_item = client.reconcile_item(
                    item,
                    root_dir=item.frozen_options.get("root_dir") or folder_root,
                    cover_override_path=item.frozen_options.get("cover_override_path"),
                )
                results.append(res_item)
                self.after(0, self._apply_batch_item, res_item)
                self.after(0, self._log_batch_item_outcome, idx, total, res_item)
            self.after(0, self._on_batch_run_done, "未知结果核对", results)

        threading.Thread(target=_worker, daemon=True).start()

    def _log_batch_item_outcome(self, idx: int, total: int, item: BatchItemResult) -> None:
        if item.state == ImportState.SUCCEEDED:
            self._log(f"[成功 {idx}/{total}] {item.display_name} -> Page #{item.page_id} ({item.draft_url or '入口待查'})")
        elif item.state == ImportState.UNKNOWN:
            self._log(f"[待核对 {idx}/{total}] {item.display_name}: {item.safe_reason} {item.safe_hint}".strip())
        else:
            self._log(f"[失败 {idx}/{total}] {item.display_name}: {item.safe_reason}")

    def _on_batch_run_done(self, action_label: str, results: list[BatchItemResult]) -> None:
        summary = self.import_batch.summary()
        ok_count = sum(1 for r in results if r.state == ImportState.SUCCEEDED)
        fail_count = sum(1 for r in results if r.state == ImportState.FAILED)
        unk_count = sum(1 for r in results if r.state == ImportState.UNKNOWN)
        self._set_busy(
            False,
            f"{action_label}结束：本次成功 {ok_count}、失败 {fail_count}、待核对 {unk_count}（总计 {format_batch_summary(self.import_batch)}）",
        )
        self._log("=" * 60)
        self._log(f"{action_label}汇总：本次成功 {ok_count} 篇，失败 {fail_count} 篇，待核对 {unk_count} 篇。")
        self._log(f"当前批次总计：{format_batch_summary(self.import_batch)}（可重试 {summary['retryable_failed']} 篇）。")
        self._log("=" * 60)
        messagebox.showinfo(
            f"{action_label}完成",
            f"本次成功 {ok_count} 篇，失败 {fail_count} 篇，待核对 {unk_count} 篇。\n当前批次：{format_batch_summary(self.import_batch)}",
        )


def main() -> None:
    app = MarkdownImportWizardApp()
    app.mainloop()


if __name__ == "__main__":
    main()
