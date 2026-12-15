"""UX-09 桌面 Markdown 批量导入 GUI 逻辑与状态机回归测试（无头可运行）。"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tools.markdown_import.batch import BatchItemResult, ImportBatch, ImportState, normalize_source_path
from tools.markdown_import.client import save_session_checkpoint
from tools.markdown_import.gui import (
    MarkdownImportWizardApp,
    compute_batch_action_states,
    format_batch_summary,
    format_item_detail,
    format_item_result_cell,
    load_initial_batch_item,
    load_non_sensitive_config,
    save_non_sensitive_config,
)


class _DummyVar:
    def __init__(self, value="") -> None:
        self._value = value

    def get(self):
        return self._value

    def set(self, value) -> None:
        self._value = value


class _DummyButton:
    def __init__(self, text="", state="normal") -> None:
        self.config: dict[str, object] = {"text": text, "state": state}

    def configure(self, **kwargs) -> None:
        self.config.update(kwargs)


class _DummyText:
    def __init__(self) -> None:
        self.content = ""
        self.state = "normal"

    def configure(self, **kwargs) -> None:
        if "state" in kwargs:
            self.state = kwargs["state"]

    def delete(self, _start, _end) -> None:
        self.content = ""

    def insert(self, _index, text: str) -> None:
        self.content += text

    def see(self, _index) -> None:
        pass


class _DummyTree:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, ...]] = {}
        self.selected: tuple[str, ...] = ()

    def delete(self, *iids) -> None:
        for iid in iids:
            self.rows.pop(iid, None)

    def get_children(self) -> tuple[str, ...]:
        return tuple(self.rows.keys())

    def insert(self, _parent, _index, *, iid: str, values: tuple[str, ...]) -> None:
        self.rows[iid] = tuple(values)

    def exists(self, iid: str) -> bool:
        return iid in self.rows

    def item(self, iid: str, option: str | None = None, **kwargs):
        if "values" in kwargs:
            self.rows[iid] = tuple(kwargs["values"])
            return None
        if option == "values":
            return self.rows[iid]
        return {"values": self.rows[iid]}

    def selection_set(self, iid: str) -> None:
        self.selected = (iid,)

    def selection(self) -> tuple[str, ...]:
        return self.selected

    def focus(self, _iid: str) -> None:
        pass


def _make_headless_app(root_dir: Path) -> MarkdownImportWizardApp:
    """构造无需真实 X11 显示器的轻量 App 实例，直接测试真实方法。"""
    app = MarkdownImportWizardApp.__new__(MarkdownImportWizardApp)
    app._saved_cfg = {}
    app.client = None
    app.catalog_types = {}
    app.parents_list = []
    app._displayed_parents = []
    app.selected_parent_obj = {"id": 42, "title": "测试栏目", "url_path": "/blog/"}
    app.scanned = None
    app.cover_override_path = None
    app.ai_templates = []
    app._ai_template_label_to_key = {}
    app.folder_root = root_dir
    app.folder_mds = []
    app.batch_checked = {}
    app.import_batch = ImportBatch()
    app.scan_statuses = {}
    app.selected_source_path = ""
    app.last_edit_url = ""
    app.dynamic_widgets = {}
    app._is_busy = False

    app.url_var = _DummyVar("http://192.168.20.5:8000")
    app.auth_var = _DummyVar("")
    app.status_var = _DummyVar("")
    app.type_var = _DummyVar("博客文章 (blog_page)")
    app.batch_info_var = _DummyVar("")
    app.batch_summary_var = _DummyVar("")
    app.allow_html_embeds_var = _DummyVar(False)
    app.no_resume_var = _DummyVar(False)
    app.batch_ai_var = _DummyVar(False)
    app.allow_new_tags_var = _DummyVar(True)
    app.containers_only_var = _DummyVar(True)
    app.insecure_http_var = _DummyVar(True)
    app.ai_template_var = _DummyVar("")
    app.ai_instruction_var = _DummyVar("")

    app.file_tree = _DummyTree()
    app.detail_text = _DummyText()
    app.log_text = _DummyText()
    app.btn_open_selected = _DummyButton("打开所选草稿", "disabled")
    app.btn_retry_failed = _DummyButton("仅重试失败项 (0)", "disabled")
    app.btn_reconcile_unknown = _DummyButton("核对未知结果 (0)", "disabled")
    app.btn_open_last = _DummyButton("打开最近草稿", "disabled")
    app.btn_ai = _DummyButton("AI", "normal")
    app.btn_connect = _DummyButton("连接", "normal")
    app.btn_refresh_parents = _DummyButton("刷新", "normal")
    app.btn_pick_file = _DummyButton("选文件", "normal")
    app.btn_pick_folder = _DummyButton("选文件夹", "normal")
    app.btn_select_all = _DummyButton("全选", "normal")
    app.btn_deselect_all = _DummyButton("全不选", "normal")
    app.btn_preflight = _DummyButton("预检", "normal")
    app.btn_import = _DummyButton("导入", "normal")
    app.btn_batch_import = _DummyButton("批量", "normal")
    app.type_combo = _DummyButton()
    app.chk_html_embeds = _DummyButton()
    app.chk_batch_ai = _DummyButton()
    app.chk_no_resume = _DummyButton()
    app._action_buttons = [
        app.btn_connect,
        app.btn_refresh_parents,
        app.btn_pick_file,
        app.btn_pick_folder,
        app.btn_select_all,
        app.btn_deselect_all,
        app.btn_ai,
        app.btn_preflight,
        app.btn_import,
        app.btn_batch_import,
    ]
    app.after = lambda _delay, func, *args: func(*args)
    return app


class MarkdownImportGuiHelpersTest(unittest.TestCase):
    def test_summary_and_action_states_mixed_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok = BatchItemResult(
                str(root / "a.md"),
                "a.md",
                state=ImportState.SUCCEEDED,
                page_id=101,
                revision_id=5,
                draft_url="http://192.168.20.5:8000/admin/pages/101/edit/",
            )
            ok_preview = BatchItemResult(
                str(root / "b.md"),
                "b.md",
                state=ImportState.SUCCEEDED,
                page_id=102,
                revision_id=6,
                draft_url="http://192.168.20.5:8000/admin/pages/102/view_draft/",
                preview_only=True,
            )
            fail_retry = BatchItemResult(
                str(root / "c.md"),
                "c.md",
                state=ImportState.FAILED,
                stage="upload",
                safe_reason="附件上传超时",
                retryable=True,
            )
            fail_hard = BatchItemResult(
                str(root / "d.md"),
                "d.md",
                state=ImportState.FAILED,
                stage="preflight",
                safe_reason="正文为空",
                retryable=False,
            )
            unk = BatchItemResult(
                str(root / "e.md"),
                "e.md",
                state=ImportState.UNKNOWN,
                stage="commit",
                safe_reason="提交响应超时",
            )
            batch = ImportBatch([ok, ok_preview, fail_retry, fail_hard, unk])
            self.assertEqual(format_batch_summary(batch), "共 5 篇 · 成功 2 · 失败 2 · 待核对 1")

            st_ok = compute_batch_action_states(batch, ok, is_busy=False)
            self.assertEqual(st_ok["retry_label"], "仅重试失败项 (1)")
            self.assertTrue(st_ok["retry_enabled"])
            self.assertEqual(st_ok["reconcile_label"], "核对未知结果 (1)")
            self.assertTrue(st_ok["reconcile_enabled"])
            self.assertEqual(st_ok["open_selected_label"], "打开所选草稿")
            self.assertTrue(st_ok["open_selected_enabled"])

            st_preview = compute_batch_action_states(batch, ok_preview, is_busy=False)
            self.assertEqual(st_preview["open_selected_label"], "预览所选草稿")
            self.assertTrue(st_preview["open_selected_enabled"])

            # 忙碌时所有按钮一律禁用
            st_busy = compute_batch_action_states(batch, ok, is_busy=True, last_edit_url=ok.draft_url)
            self.assertFalse(st_busy["retry_enabled"])
            self.assertFalse(st_busy["reconcile_enabled"])
            self.assertFalse(st_busy["open_selected_enabled"])
            self.assertFalse(st_busy["open_last_enabled"])
            self.assertFalse(st_busy["ai_enabled"])

            # 成功但无 draft_url 时禁用打开按钮并展示提示
            ok_no_url = BatchItemResult(
                str(root / "f.md"),
                "f.md",
                state=ImportState.SUCCEEDED,
                page_id=103,
                draft_url="",
                safe_hint="草稿已确认，入口暂不可用；请在后台核查。",
            )
            st_no_url = compute_batch_action_states(batch, ok_no_url, is_busy=False)
            self.assertFalse(st_no_url["open_selected_enabled"])
            self.assertIn("入口待查", format_item_result_cell(ok_no_url))
            self.assertIn("草稿已确认", format_item_detail(ok_no_url))

    def test_config_sanitizes_site_url_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "prefs.json"
            save_non_sensitive_config(
                {
                    "site_url": "http://admin:supersecret@192.168.20.5:8000/path/?token=abc#frag",
                    "allow_insecure_http": True,
                    "token": "Bearer SHOULD_NOT_SAVE",
                },
                config_path=cfg,
            )
            raw_text = cfg.read_text(encoding="utf-8")
            self.assertNotIn("supersecret", raw_text)
            self.assertNotIn("SHOULD_NOT_SAVE", raw_text)
            self.assertNotIn("token=abc", raw_text)
            loaded = load_non_sensitive_config(config_path=cfg)
            self.assertEqual(loaded["site_url"], "http://192.168.20.5:8000/path")

    def test_load_initial_batch_item_restores_checkpoint_as_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            md_path = Path(tmp) / "article.md"
            md_path.write_text("# 标题\n\n正文", encoding="utf-8")
            save_session_checkpoint(
                md_path,
                {
                    "idempotency_key": "mdimp-1234567890abcdef",
                    "job_id": "11111111-1111-1111-1111-111111111111",
                    "stage": "commit",
                    "input_digest": "a" * 64,
                    "site_url": "http://192.168.20.5:8000",
                    "type_key": "blog_page",
                    "parent_id": 10,
                },
            )
            item = load_initial_batch_item(md_path, client=None)
            self.assertEqual(item.state, ImportState.UNKNOWN)
            self.assertEqual(item.stage, "commit")
            self.assertEqual(item.job_id, "11111111-1111-1111-1111-111111111111")
            self.assertIn("待核对", format_item_result_cell(item))


class MarkdownImportGuiControllerTest(unittest.TestCase):
    def test_scan_status_never_overwrites_confirmed_import_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            md1 = root / "first.md"
            md2 = root / "second.md"
            md1.write_text("# First\n\nHello", encoding="utf-8")
            md2.write_text("# Second\n\nWorld", encoding="utf-8")

            app = _make_headless_app(root)
            app.folder_mds = [md1, md2]
            app._populate_file_tree(app.folder_mds, default_checked=True)

            succeeded = BatchItemResult(
                str(md1),
                md1.name,
                state=ImportState.SUCCEEDED,
                page_id=201,
                revision_id=9,
                draft_url="http://192.168.20.5:8000/admin/pages/201/edit/",
            )
            app._apply_batch_item(succeeded)
            self.assertIn("Page ID=201", app.detail_text.content)
            self.assertIn("http://192.168.20.5:8000/admin/pages/201/edit/", app.detail_text.content)
            self.assertNotIn("敏感内容已隐藏", app.detail_text.content)

            # 重新更新扫描状态不应覆盖「导入结果」列或 ImportBatch
            app._set_scan_status(md1, "资源 2 | 缺失 0 | 告警 0")
            iid1 = normalize_source_path(md1)
            row_vals = app.file_tree.item(iid1, "values")
            self.assertEqual(row_vals[2], "资源 2 | 缺失 0 | 告警 0")
            self.assertIn("草稿 #201", row_vals[3])
            self.assertEqual(app.import_batch.get(md1).state, ImportState.SUCCEEDED)

    def test_retry_failed_and_reconcile_unknown_only_target_matching_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_ok = root / "ok.md"
            p_fail_retry = root / "retry.md"
            p_fail_hard = root / "hard.md"
            p_unk = root / "unk.md"
            for p in (p_ok, p_fail_retry, p_fail_hard, p_unk):
                p.write_text("# T\n\nBody", encoding="utf-8")

            app = _make_headless_app(root)
            app.folder_mds = [p_ok, p_fail_retry, p_fail_hard, p_unk]
            app._populate_file_tree(app.folder_mds, default_checked=True)

            app._apply_batch_item(
                BatchItemResult(str(p_ok), p_ok.name, state=ImportState.SUCCEEDED, page_id=1, draft_url="http://x/1")
            )
            app._apply_batch_item(
                BatchItemResult(
                    str(p_fail_retry),
                    p_fail_retry.name,
                    state=ImportState.FAILED,
                    safe_reason="网络超时",
                    retryable=True,
                    frozen_options={"type_key": "blog_page", "parent_id": 42},
                )
            )
            app._apply_batch_item(
                BatchItemResult(
                    str(p_fail_hard),
                    p_fail_hard.name,
                    state=ImportState.FAILED,
                    safe_reason="格式错误",
                    retryable=False,
                )
            )
            app._apply_batch_item(
                BatchItemResult(
                    str(p_unk),
                    p_unk.name,
                    state=ImportState.UNKNOWN,
                    job_id="22222222-2222-2222-2222-222222222222",
                    safe_reason="提交响应丢失",
                )
            )

            retried_paths: list[str] = []
            reconciled_paths: list[str] = []

            class _FakeClient:
                def import_item(self, item, **_kwargs):
                    retried_paths.append(item.source_path)
                    return BatchItemResult(
                        item.source_path,
                        item.display_name,
                        state=ImportState.SUCCEEDED,
                        page_id=301,
                        revision_id=1,
                        draft_url="http://192.168.20.5:8000/admin/pages/301/edit/",
                    )

                def reconcile_item(self, item, **_kwargs):
                    reconciled_paths.append(item.source_path)
                    return BatchItemResult(
                        item.source_path,
                        item.display_name,
                        state=ImportState.SUCCEEDED,
                        page_id=302,
                        revision_id=2,
                        draft_url="http://192.168.20.5:8000/admin/pages/302/edit/",
                    )

            app.client = _FakeClient()

            class _SyncThread:
                def __init__(self, target, daemon=True) -> None:
                    self._target = target

                def start(self) -> None:
                    self._target()

            with mock.patch("tools.markdown_import.gui.threading.Thread", _SyncThread), mock.patch(
                "tools.markdown_import.gui.messagebox.showinfo"
            ):
                app.run_retry_failed()
                self.assertEqual(retried_paths, [normalize_source_path(p_fail_retry)])
                self.assertEqual(app.import_batch.get(p_fail_retry).state, ImportState.SUCCEEDED)
                self.assertEqual(app.import_batch.get(p_fail_hard).state, ImportState.FAILED)
                self.assertEqual(app.import_batch.get(p_unk).state, ImportState.UNKNOWN)

                app.run_reconcile_unknown()
                self.assertEqual(reconciled_paths, [normalize_source_path(p_unk)])
                self.assertEqual(app.import_batch.get(p_unk).state, ImportState.SUCCEEDED)
                self.assertEqual(app.batch_summary_var.get(), "共 4 篇 · 成功 3 · 失败 1 · 待核对 0")

    def test_logs_and_errors_redact_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_headless_app(Path(tmp))
            with mock.patch("tools.markdown_import.gui.messagebox.showerror") as err_box:
                app._on_worker_error(
                    "连接失败",
                    "Authorization: Bearer tok_secret_123456 PAIR-ABCD-1234 http://u:p@192.168.20.5:8000/?token=xyz",
                )
                shown = err_box.call_args[0][1]
            for text in (shown, app.log_text.content):
                self.assertNotIn("tok_secret_123456", text)
                self.assertNotIn("PAIR-ABCD-1234", text)
                self.assertNotIn("u:p@", text)

    def test_open_selected_draft_respects_busy_and_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            md = root / "ok.md"
            md.write_text("# OK", encoding="utf-8")
            app = _make_headless_app(root)
            app.folder_mds = [md]
            app._populate_file_tree(app.folder_mds, default_checked=True)
            url = "http://192.168.20.5:8000/admin/pages/99/edit/"
            app._apply_batch_item(
                BatchItemResult(str(md), md.name, state=ImportState.SUCCEEDED, page_id=99, draft_url=url)
            )
            with mock.patch("tools.markdown_import.gui.webbrowser.open") as open_mock:
                app._is_busy = True
                app._open_selected_draft()
                open_mock.assert_not_called()

                app._is_busy = False
                app._open_selected_draft()
                open_mock.assert_called_once_with(url)
