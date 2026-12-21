"""
myblog 本地 Markdown 导入 HTTP 客户端（CLI 与桌面 GUI 共用）。

特点：
1. 支持一次性配对码换取短期导入 Bearer Token（或直接配置 Bearer Token）；
2. 支持拉取服务器动态注册的所有页面类型 (BlogPage / GuidePage / ProjectPage / 未来 XxPage)；
3. 支持扫描单个 .md 或资料文件夹、预览与 AI 自动补全、断线续传（脱敏保存，不落明文 Token）；
4. 提交成功后返回后台草稿编辑网址，绝不自动发布或覆盖现有页面。
"""

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Callable
from urllib.parse import unquote, urlsplit, urlunsplit
import uuid

import requests

from .batch import BatchItemResult, ImportState, normalize_source_path
from .scanner import ScannedMarkdownSource, scan_markdown_source


_STAGES = {"scan", "preflight", "create_job", "upload", "commit", "reconcile"}
_JOB_STATES = {"uploading", "ready", "preparing", "draft_created", "retryable_failed", "expired", "aborted"}
_RESUMABLE = {"ready", "uploading", "retryable_failed"}
_TERMINAL = {"expired", "aborted"}
_UNKNOWN_HINT = "请先核对原作业，不要新建导入。"
_ERRORS = {
    "permission_denied": "当前凭据无权访问该操作。",
    "pair_exchange_denied": "配对未通过，请在后台核查配对码。",
    "job_not_found": "当前账号和站点无法查到原作业。",
    "job_expired": "原作业已过期。",
    "job_aborted": "原作业已中止。",
    "job_already_committed": "原作业已提交。",
    "idempotency_conflict": "幂等键已绑定其他输入。",
    "plan_input_changed": "预检后导入输入已变化。",
    "invalid_plan_token": "预检凭据无效或已过期。",
    "assets_incomplete": "原作业的附件尚未传齐。",
    "asset_hash_mismatch": "附件内容与预检不一致。",
    "asset_size_mismatch": "附件大小与预检不一致。",
    "import_failed": "服务端未能确认操作结果。",
}
_SENSITIVE = re.compile(
    r"(?i)\bbearer\b|mdimp_|PAIR-[\w-]+|\bauthorization\b|\b(?:set-)?cookie\b|"
    r"(?:password|passwd|plan[_ -]?token|pair[_ -]?code|token|secret|prefix)\s*[\"']?\s*[:=]|"
    r"(?:请求头|响应正文|HTML 源码|配对码|密码|令牌前缀)\s*[:：]|"
    r"<[^>]*>|https?://[^\s]*[?@#]|[\x00-\x08\x0a-\x1f\x7f]"
)


def sanitize_text(text: object) -> str:
    """只用于本地展示文本；任意请求/响应/异常正文应直接丢弃，而非尝试清洗。"""
    if not isinstance(text, str) or _SENSITIVE.search(unquote(text)):
        return "（敏感内容已隐藏）"
    return text[:500]


def sanitize_base_url(url: str) -> str:
    """用于展示与站点匹配：移除认证信息、查询串和片段，规范主机名和默认端口。"""
    try:
        parsed = urlsplit(url.strip())
        raw_path = unquote(parsed.path)
        host, port = parsed.hostname, parsed.port
        if (
            parsed.scheme not in {"http", "https"} or not host
            or re.search(r"[\s\\%]", host)
            or re.search(r"[\s\\?#@<>]", raw_path)
            or any(part in {".", ".."} for part in raw_path.split("/"))
            or _SENSITIVE.search(host + raw_path)
        ):
            return ""
    except (AttributeError, ValueError):
        return ""
    host = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    netloc = host if port is None or port == default_port else f"{host}:{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))


class SafeImportError(RuntimeError):
    def __init__(
        self, stage: str, error_code: str, safe_reason: str, *, http_status: int | None = None,
        safe_hint: str = "", outcome_unknown: bool = False, retryable: bool = False,
        job_id: str = "", idempotency_key: str = "", input_digest: str = "",
    ) -> None:
        self.stage = stage
        self.error_code = error_code
        self.http_status = http_status
        self.safe_reason = sanitize_text(safe_reason)
        self.safe_hint = sanitize_text(safe_hint or (_UNKNOWN_HINT if outcome_unknown else ""))
        self.outcome_unknown = outcome_unknown
        self.retryable = retryable and not outcome_unknown
        self.job_id = job_id
        self.idempotency_key = idempotency_key
        self.input_digest = input_digest
        super().__init__(" ".join(filter(None, (self.safe_reason, self.safe_hint))))


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _valid_job_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _valid_key(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value)) and (
        sanitize_text(value) == value
    )


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _draft_path(page_id: int, preview: bool) -> str:
    return f"/admin/pages/{page_id}/{'view_draft' if preview else 'edit'}/"


def _session_checkpoint_path(md_path: Path) -> Path:
    return md_path.with_name(f".{md_path.name}.markdown-import-session.json")


def load_session_checkpoint(md_path: Path) -> dict[str, Any] | None:
    cp = _session_checkpoint_path(md_path)
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        data = None
    if isinstance(data, dict) and _valid_key(data.get("idempotency_key")) and (
        not data.get("job_id") or _valid_job_id(data["job_id"])
    ):
        return data
    # A corrupt marker may be the only evidence a create/commit was sent.
    raise SafeImportError(
        "scan", "checkpoint_invalid", "导入断点无法读取或已损坏。", outcome_unknown=True,
    )


def save_session_checkpoint(md_path: Path, data: dict[str, Any]) -> None:
    """只保存脱敏后的作业 ID、幂等键与输入摘要，绝不将 Token 或源码写入断点文件。"""
    cp = _session_checkpoint_path(md_path)
    safe_payload = {}
    for name in ("input_digest", "html_input_digest", "credential_digest"):
        value = data.get(name)
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
            safe_payload[name] = value
    for name in ("parent_id", "page_id", "revision_id"):
        if _positive_int(data.get(name)):
            safe_payload[name] = data[name]
    for name in ("idempotency_key", "type_key"):
        if _valid_key(data.get(name)):
            safe_payload[name] = data[name]
    if _valid_job_id(data.get("job_id")):
        safe_payload["job_id"] = data["job_id"]
    if data.get("status") in _JOB_STATES:
        safe_payload["status"] = data["status"]
    if data.get("stage") in _STAGES:
        safe_payload["stage"] = data["stage"]
    if type(data.get("allow_html_embeds")) is bool:
        safe_payload["allow_html_embeds"] = data["allow_html_embeds"]
    site = sanitize_base_url(data.get("site_url", ""))
    if site:
        safe_payload["site_url"] = site
    page_id = safe_payload.get("page_id")
    if site and page_id and type(data.get("preview_only")) is bool:
        preview = data["preview_only"]
        safe_payload["preview_only"] = preview
        if data.get("draft_url") == site + _draft_path(page_id, preview):
            safe_payload["draft_url"] = data["draft_url"]

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cp.parent, delete=False) as fh:
            temporary = Path(fh.name)
            json.dump(safe_payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, cp)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class MarkdownImportClient:
    """与 myblog /api/markdown-import/ 对接的统一客户端。"""

    def __init__(
        self,
        site_url: str,
        token: str = "",
        timeout: float = 30.0,
        *,
        allow_insecure_http: bool = False,
    ) -> None:
        normalized = sanitize_base_url(site_url)
        parsed = urlsplit(normalized)
        if not normalized or any(char in site_url for char in ("@", "?", "#", "\n", "\r", "\t")):
            raise ValueError("站点地址无效；请填写不含账号、密码、查询参数或片段的 HTTP(S) 地址。")
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        is_loopback = host in {"127.0.0.1", "localhost", "::1"}
        if scheme == "http" and not is_loopback and not allow_insecure_http:
            raise ValueError(
                "非本机回环站点默认强制使用 HTTPS，防止配对码、导入令牌和草稿正文以明文传输；"
                "若确认在可信内网测试环境使用，请显式传入 allow_insecure_http=True。"
            )
        self.site_url = normalized
        self.token = token.strip()
        self.timeout = timeout

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    def _api(self, suffix: str) -> str:
        return f"{self.site_url}/api/markdown-import/{suffix.lstrip('/')}"

    @staticmethod
    def _raise_for_api_error(resp: requests.Response, stage: str) -> dict[str, Any]:
        try:
            payload = resp.json()
        except (ValueError, RecursionError):
            payload = None
        status = resp.status_code
        if not 200 <= status < 300:
            code = payload.get("code") if isinstance(payload, dict) else None
            if not isinstance(code, str) or code not in _ERRORS:
                code = f"http_{status}"
            transient = status >= 500 or status in {408, 425, 429}
            uncertain = (
                (stage in {"create_job", "commit"} and (transient or status < 400))
                or (stage in {"commit", "reconcile"} and status in {401, 403, 404})
                or (stage == "upload" and code == "job_already_committed")
            )
            raise SafeImportError(
                stage, code, _ERRORS.get(code, f"导入请求未成功（HTTP {status}）。"),
                http_status=status, outcome_unknown=uncertain,
                retryable=transient or code in {"invalid_plan_token", "assets_incomplete"},
            )
        if not isinstance(payload, dict):
            raise SafeImportError(
                stage, "invalid_response", "服务端未返回有效回执。",
                outcome_unknown=stage in {"create_job", "commit", "reconcile"}, retryable=True,
            )
        return payload

    def _request(
        self, method: str, endpoint: str, stage: str, *, html_import: bool = False, **kwargs: Any,
    ) -> dict[str, Any]:
        send = requests.get if method == "GET" else requests.post
        if html_import:
            # Do not forward trial content through environment-configured proxies.
            kwargs["proxies"] = {"no_proxy": "*"}
        try:
            resp = send(self._api(endpoint), allow_redirects=False, **kwargs)
        except (requests.RequestException, OSError):
            pass
        else:
            return self._raise_for_api_error(resp, stage)
        raise SafeImportError(
            stage, "network_error", "未能取得服务端响应。",
            outcome_unknown=stage in {"create_job", "commit", "reconcile"}, retryable=True,
        )

    def exchange_pair_code(self, pair_code: str, client_name: str = "桌面导入向导") -> dict[str, Any]:
        data = self._request(
            "POST", "pair/exchange/", "preflight",
            json={"pair_code": pair_code, "client_name": client_name},
            timeout=self.timeout,
        )
        token = data.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"mdimp_[A-Za-z0-9_-]{43}", token):
            raise SafeImportError("preflight", "invalid_response", "未收到有效的配对令牌。")
        self.token = token
        return {"token": token, "prefix": "已隐藏"}

    def fetch_catalog(
        self,
        type_key: str = "",
        *,
        q: str = "",
        containers_only: bool = True,
        limit: int = 100,
        offset: int = 0,
        mode: str = "",
        include_child_types: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "limit": limit,
            "offset": offset,
            "containers_only": "1" if containers_only else "0",
        }
        if q.strip():
            params["q"] = q.strip()
        if type_key:
            params["type_key"] = type_key
        if mode.strip():
            params["mode"] = mode.strip()
        if not include_child_types:
            params["include_child_types"] = "0"
        return self._request(
            "GET", "catalog/", "preflight",
            headers=self._headers(),
            params=params,
            timeout=self.timeout,
        )

    def ai_suggest(
        self,
        *,
        type_key: str,
        parent_id: int,
        source_name: str,
        markdown_text: str,
        existing_title: str = "",
        existing_tags: list[str] | None = None,
        allow_external_processing: bool = True,
        allow_new_tags: bool = False,
        template_key: str = "",
        user_instruction: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type_key": type_key,
            "parent_id": parent_id,
            "source_name": source_name,
            "markdown": markdown_text,
            "existing_title": existing_title,
            "existing_tags": existing_tags or [],
            "allow_external_processing": allow_external_processing,
            "allow_new_tags": allow_new_tags,
        }
        if template_key.strip():
            payload["template_key"] = template_key.strip()
        if user_instruction.strip():
            payload["user_instruction"] = user_instruction.strip()[:300]
        result = self._request(
            "POST", "ai/suggest/", "preflight",
            headers=self._headers(),
            json=payload,
            timeout=max(self.timeout, 45.0),
        )
        result["warnings"] = ["AI 有补全提醒，请核查建议字段。"] if result.get("warnings") else []
        return result

    def fetch_ai_templates(self) -> dict[str, Any]:
        """拉取后台启用的 AI 元数据提示词模板列表；若旧服务端未提供则返回空列表优雅降级。"""
        try:
            return self._request(
                "GET", "ai/templates/", "preflight", headers=self._headers(), timeout=self.timeout,
            )
        except SafeImportError as exc:
            if exc.http_status == 404:
                return {"provider_enabled": False, "templates": [], "limits": {}}
            raise

    @staticmethod
    def build_assets_manifest(scanned: ScannedMarkdownSource) -> list[dict[str, Any]]:
        return [
            {
                "asset_key": asset.asset_key,
                "media_type": asset.media_type,
                "filename": asset.local_path.name,
                "size": asset.size_bytes,
                "sha256": asset.sha256,
            }
            for asset in scanned.assets
        ]

    def _build_import_payload(
        self, type_key: str, parent_id: int, scanned: ScannedMarkdownSource, edits: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "type_key": type_key,
            "parent_id": parent_id,
            "source_name": scanned.source_name,
            "markdown": scanned.raw_text,
            "assets": self.build_assets_manifest(scanned),
            "edits": edits or {},
        }

    @staticmethod
    def _html_sources_for_import(scanned: ScannedMarkdownSource) -> dict[str, str]:
        if scanned.html_embed_errors or not scanned.html_embeds:
            raise SafeImportError("scan", "invalid_html_embed", "html-embed 离线扫描未通过，请检查围栏和文件。")
        # 只忽略扫描器的“仅供离线检查”标记，不能放过其他资源阻断。
        offline_only = f"第 {scanned.html_embeds[0].line} 行 html-embed：现行导入暂不支持，只能离线检查。"
        if scanned.blocked_paths and scanned.blocked_paths != (offline_only,):
            raise SafeImportError("scan", "blocked_asset", "html-embed 导入存在被拦截的资源路径。")
        sources: dict[str, str] = {}
        for embed in scanned.html_embeds:
            if sources.setdefault(embed.source_path, embed.source) != embed.source:
                raise SafeImportError("scan", "input_changed", "同名 html-embed 源码在扫描时已变化。")
        try:
            for name in sources:
                source_path = scanned.markdown_path.parent / name
                if any(asset.local_path.samefile(source_path) for asset in scanned.assets):
                    raise SafeImportError("scan", "blocked_asset", "html-embed 源码不可作为普通资源上传。")
        except OSError:
            pass
        else:
            return sources
        raise SafeImportError("scan", "blocked_asset", "无法确认 html-embed 与普通资源文件是否分离。")

    def _validated_payload(self, type_key, parent_id, scanned, edits, html_import):
        if not _valid_key(type_key) or not _positive_int(parent_id):
            raise SafeImportError("preflight", "invalid_target", "请选择有效的页面类型和父栏目。")
        if scanned.missing_assets:
            raise SafeImportError("scan", "missing_assets", "导入存在缺失的本地资源，请重新扫描。", retryable=True)
        if not html_import and scanned.has_html_embeds:
            raise SafeImportError("scan", "html_embed_disabled", "含 html-embed 的 Markdown 只能离线检查。")
        if not html_import and scanned.blocked_paths:
            raise SafeImportError("scan", "blocked_asset", "存在不安全的资源路径，请在本地检查。")
        payload = self._build_import_payload(type_key, parent_id, scanned, edits)
        if html_import:
            if any(asset.media_type != "image" for asset in scanned.assets):
                raise SafeImportError("scan", "invalid_media_type", "html-embed 试导的本地资源仅支持图片。")
            payload["html_sources"] = self._html_sources_for_import(scanned)
        return payload

    def _preflight(self, payload, html_import):
        result = self._request(
            "POST", "preflight/", "preflight", html_import=html_import,
            headers=self._headers(), json=payload, timeout=self.timeout,
        )
        # 诊断只用本地文案，不回显服务端消息、字段值或正文。
        for key, message in (
            ("errors", "预检发现错误，请核查本地 Markdown 和导入设置。"),
            ("warnings", "预检有提醒，请核查草稿字段。"),
            ("publish_blockers", "草稿还有待补齐的发布条件，请在后台查看。"),
        ):
            entries = result.get(key)
            result[key] = [{"message": message} for _ in entries] if isinstance(entries, list) else (
                [{"message": message}] if entries else []
            )
        return result

    def preflight(
        self, *, type_key: str, parent_id: int, scanned: ScannedMarkdownSource,
        edits: dict[str, Any] | None = None, allow_html_embeds: bool = False,
    ) -> dict[str, Any]:
        html_import = allow_html_embeds is True
        return self._preflight(self._validated_payload(type_key, parent_id, scanned, edits, html_import), html_import)

    def _preflight_for_job(self, payload, scanned, html_import):
        pre = self._preflight(payload, html_import)
        if pre["errors"]:
            raise SafeImportError("preflight", "preflight_rejected", "预检未通过，未创建导入任务。")
        if html_import:
            count = pre.get("html_embed_count")
            if not _positive_int(count) or count != len(scanned.html_embeds):
                raise SafeImportError("preflight", "html_embed_count", "html-embed 预检未确认匹配的 html_embed_count。")
            if scanned.assets and pre.get("html_embed_media_supported") is not True:
                raise SafeImportError("preflight", "media_unsupported", "html-embed 预检未确认图片支持（html_embed_media_supported）。")
        if not isinstance(pre.get("plan_token"), str) or not pre["plan_token"].strip():
            raise SafeImportError("preflight", "invalid_response", "预检未返回有效凭据，未创建导入任务。")
        return pre

    @staticmethod
    def _job_fields(data, stage, expected_job_id=""):
        job_id, status = data.get("job_id"), data.get("status")
        if (
            not _valid_job_id(job_id) or (expected_job_id and job_id != expected_job_id)
            or not isinstance(status, str) or status not in _JOB_STATES
            or not isinstance(data.get("assets"), list)
        ):
            raise SafeImportError(stage, "invalid_response", "服务端未返回有效作业回执。", outcome_unknown=True)
        assets = []
        for entry in data["assets"]:
            if (
                not isinstance(entry, dict) or not isinstance(entry.get("asset_key"), str)
                or not 0 < len(entry["asset_key"]) <= 255 or type(entry.get("uploaded")) is not bool
            ):
                raise SafeImportError(stage, "invalid_response", "服务端返回的作业附件回执不完整。", outcome_unknown=True)
            assets.append({"asset_key": entry["asset_key"], "uploaded": entry["uploaded"]})
        return {
            "job_id": job_id, "status": status, "assets": assets,
            **{key: data[key] if _positive_int(data.get(key)) else None for key in ("page_id", "revision_id")},
        }

    def get_job(self, job_id: str, *, allow_html_embeds: bool = False) -> dict[str, Any]:
        """只取当前站点和账号下的作业状态、附件上传标记及草稿 ID；不返回任意响应字段。"""
        if not _valid_job_id(job_id):
            raise SafeImportError("reconcile", "invalid_job_id", "原作业标识无效。", outcome_unknown=True)
        data = self._request(
            "GET", f"jobs/{job_id}/", "reconcile", html_import=allow_html_embeds is True,
            headers=self._headers(), timeout=self.timeout,
        )
        return self._job_fields(data, "reconcile", job_id)

    def _commit(self, job_id, html_import, *, expected_receipt=None):
        res = self._request(
            "POST", f"jobs/{job_id}/commit/", "commit", html_import=html_import,
            headers=self._headers(), timeout=max(self.timeout, 60.0),
        )
        page_id, revision_id = res.get("page_id"), res.get("revision_id")
        preview_only = "preview_url" in res or res.get("preview_only") is True
        draft_path = _draft_path(page_id, preview_only)
        if (
            res.get("status") != "draft_created" or res.get("job_id") != job_id
            or not _positive_int(page_id) or not _positive_int(revision_id)
            or (expected_receipt and (page_id, revision_id) != expected_receipt)
            or res.get("edit_url") != draft_path
            or ("preview_url" in res and res["preview_url"] != draft_path)
        ):
            raise SafeImportError("commit", "invalid_receipt", "未收到可确认的草稿回执。", outcome_unknown=True)
        return {
            "job_id": job_id, "status": "draft_created", "page_id": page_id, "revision_id": revision_id,
            "edit_url": draft_path, "edit_full_url": self.site_url + draft_path, "preview_only": preview_only,
            **({"preview_url": draft_path} if preview_only else {}),
        }

    def _options(self, type_key, parent_id, html_import):
        return {"site_url": self.site_url, "type_key": type_key, "parent_id": parent_id, "allow_html_embeds": html_import}

    def _credential_digest(self):
        return _digest(self.token)

    @staticmethod
    def _persist(item, credential_digest, *, status="", outcome_unknown=False):
        if not item.idempotency_key:
            return
        try:
            options = item.frozen_options
            save_session_checkpoint(Path(item.source_path), {
                **options, "status": status, "stage": item.stage,
                "job_id": item.job_id, "idempotency_key": item.idempotency_key,
                "input_digest": item.input_digest, "credential_digest": credential_digest,
                "html_input_digest": item.input_digest if options.get("allow_html_embeds") else "",
                "page_id": item.page_id, "revision_id": item.revision_id,
                "draft_url": item.draft_url, "preview_only": item.preview_only,
            })
        except OSError:
            pass
        else:
            return
        raise SafeImportError(
            item.stage, "checkpoint_write_failed", "不能保存导入断点，请检查目录权限及磁盘空间。",
            outcome_unknown=outcome_unknown, retryable=True,
        )

    def load_item(self, source_path: str | Path) -> BatchItemResult:
        """从断点还原待核对行。编辑字段不落盘，跨进程重放需要重新提供原字段。"""
        item = BatchItemResult(str(source_path), Path(source_path).name)
        try:
            checkpoint = load_session_checkpoint(Path(item.source_path))
        except SafeImportError as exc:
            return self._record_error(item, exc)
        if checkpoint:
            item.state = ImportState.UNKNOWN
            stage = checkpoint.get("stage")
            item.stage = stage if isinstance(stage, str) and stage in _STAGES else "reconcile"
            item.job_id = checkpoint.get("job_id") or ""
            item.idempotency_key = checkpoint["idempotency_key"]
            digest = checkpoint.get("input_digest") or checkpoint.get("html_input_digest")
            if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
                item.input_digest = digest
            item.frozen_options = {k: checkpoint[k] for k in ("site_url", "type_key", "parent_id", "allow_html_embeds") if k in checkpoint}
            if checkpoint.get("html_input_digest"):
                item.frozen_options.setdefault("allow_html_embeds", True)
        return item

    @staticmethod
    def _record_error(item, exc):
        item.state = ImportState.UNKNOWN if exc.outcome_unknown else ImportState.FAILED
        item.stage, item.error_code = exc.stage, exc.error_code
        item.safe_reason, item.safe_hint, item.retryable = exc.safe_reason, exc.safe_hint, exc.retryable
        exc.job_id, exc.idempotency_key, exc.input_digest = item.job_id, item.idempotency_key, item.input_digest
        return item

    @staticmethod
    def _changed(stage="scan"):
        return SafeImportError(stage, "input_changed", "源文件、提交字段或目标设置与原导入不一致。", safe_hint=_UNKNOWN_HINT)

    def _prepare(self, item, scanned, edits, options):
        if normalize_source_path(scanned.markdown_path) != item.source_path:
            raise self._changed()
        if any(options.get(k) != v for k, v in item.frozen_options.items() if k in options):
            raise self._changed()
        final_edits = deepcopy(edits or {})
        if scanned.cover_asset_key:
            final_edits.setdefault("cover", scanned.cover_asset_key)
        if item.frozen_edits is not None:
            if edits is not None and final_edits != item.frozen_edits:
                raise self._changed()
            final_edits = deepcopy(item.frozen_edits)
        item.frozen_edits = final_edits
        item.frozen_options.update(options)
        payload = self._validated_payload(options["type_key"], options["parent_id"], scanned, final_edits, options["allow_html_embeds"])
        try:
            digest = _digest([self.site_url, payload])
        except (TypeError, ValueError):
            pass
        else:
            if item.input_digest and item.input_digest != digest:
                raise self._changed()
            return payload, digest
        raise SafeImportError("scan", "invalid_edits", "编辑字段无法转换为导入格式。")

    def _create(self, item, payload, pre, html_import):
        data = self._request(
            "POST", "jobs/", "create_job", html_import=html_import,
            headers=self._headers({"Idempotency-Key": item.idempotency_key}),
            json={**payload, "plan_token": pre["plan_token"]}, timeout=self.timeout,
        )
        return self._job_fields(data, "create_job", item.job_id)

    def _run_import(self, item, scanned, edits, options, *, progress_cb, resume, requested_key=""):
        html_import = options["allow_html_embeds"]
        payload, digest = self._prepare(item, scanned, edits, options)
        cp = load_session_checkpoint(Path(item.source_path)) if resume or not html_import else None
        if cp and (cp.get("input_digest") or cp.get("html_input_digest")) != digest:
            # 保留历史 HTML 行为：只有无显式重试行、且原导入已成功时，才视变化为新导入。
            if not html_import or not cp.get("html_input_digest") or cp.get("status") != "draft_created" or item.idempotency_key:
                item.job_id = item.job_id or cp.get("job_id") or ""
                item.idempotency_key = item.idempotency_key or cp["idempotency_key"]
                item.input_digest = cp.get("input_digest") or cp.get("html_input_digest") or ""
                raise self._changed()
            cp = None
        prior_key = item.idempotency_key or (cp or {}).get("idempotency_key", "")
        if (requested_key and prior_key and requested_key != prior_key) or (
            item.idempotency_key and cp and item.idempotency_key != cp["idempotency_key"]
        ):
            raise self._changed()
        if requested_key and not _valid_key(requested_key):
            raise SafeImportError("create_job", "invalid_key", "幂等键格式无效。")
        saved_job_id = (cp or {}).get("job_id") or ""
        if item.job_id and saved_job_id and item.job_id != saved_job_id:
            raise self._changed()
        item.idempotency_key = prior_key
        item.job_id = item.job_id or saved_job_id
        item.input_digest = digest
        credential = self._credential_digest()
        if item.job_id:
            # 按作业 ID 继续，不重放建单；即使原作业被清理也不会创建替代作业。
            job = self.get_job(item.job_id, allow_html_embeds=html_import)
            blockers = []
        else:
            # 不知道原作业 ID 时，更换账号可能用同一键创建另一个作业；不要猜。
            if prior_key and (cp is None or cp.get("credential_digest") != credential):
                raise SafeImportError("reconcile", "checkpoint_scope_unverified", "无法确认原建单使用的凭据或断点。", outcome_unknown=True)
            try:
                pre = self._preflight_for_job(payload, scanned, html_import)
            except SafeImportError as exc:
                if cp and cp.get("stage") in {"create_job", "commit", "reconcile"}:
                    raise SafeImportError(
                        exc.stage, exc.error_code, exc.safe_reason, http_status=exc.http_status, outcome_unknown=True,
                    ) from None
                raise
            blockers = pre["publish_blockers"]
            item.idempotency_key = prior_key or requested_key or f"mdimp-{uuid.uuid4().hex}"
            item.stage = "create_job"
            # 初次建单前先落盘。重放时保留原断点的提交阶段与回执，直到有更新证据。
            if not cp:
                try:
                    self._persist(item, credential)
                except SafeImportError:
                    item.idempotency_key = ""
                    raise
            job = self._create(item, payload, pre, html_import)
        item.job_id = job["job_id"]
        status = job["status"]
        if status == "preparing":
            item.stage = "reconcile"
            self._persist(item, credential, status=status, outcome_unknown=True)
            raise SafeImportError("reconcile", "job_preparing", "原作业正在准备草稿。", outcome_unknown=True)
        if status in _TERMINAL:
            item.stage = "reconcile"
            self._persist(item, credential, status=status, outcome_unknown=True)
            code = f"job_{status}"
            raise SafeImportError("reconcile", code, _ERRORS[code])
        if status != "draft_created":
            item.stage = "upload"
            self._persist(item, credential, status=status, outcome_unknown=True)
            uploaded = {entry["asset_key"] for entry in job["assets"] if entry["uploaded"]}
            for idx, asset in enumerate(scanned.assets, start=1):
                already_uploaded = asset.asset_key in uploaded
                if not already_uploaded:
                    try:
                        with asset.local_path.open("rb") as fh:
                            self._request(
                                "POST", f"jobs/{item.job_id}/assets/", "upload", html_import=html_import,
                                headers=self._headers(), data={"asset_key": asset.asset_key},
                                files={"file": (asset.local_path.name, fh)}, timeout=max(self.timeout, 120.0),
                            )
                    except OSError:
                        pass
                    else:
                        if progress_cb:
                            progress_cb("uploaded", idx, len(scanned.assets))
                        continue
                    raise SafeImportError("upload", "asset_read_failed", "无法读取本地附件。", retryable=True)
                if progress_cb:
                    progress_cb("skipped", idx, len(scanned.assets))
        item.stage = "commit"
        self._persist(item, credential, status=status, outcome_unknown=status == "draft_created")
        receipt = self._commit(item.job_id, html_import)
        self._accept_receipt(item, receipt, credential)
        return {**receipt, "publish_blockers": blockers}

    def _accept_receipt(self, item, receipt, credential):
        item.state = ImportState.SUCCEEDED
        item.page_id, item.revision_id = receipt["page_id"], receipt["revision_id"]
        item.draft_url, item.preview_only = receipt["edit_full_url"], receipt["preview_only"]
        try:
            self._persist(item, credential, status="draft_created")
        except SafeImportError:
            item.safe_hint = "草稿已确认，但无法更新本地断点；请勿新建导入。"

    def import_source(
        self, *, type_key: str, parent_id: int, scanned: ScannedMarkdownSource,
        edits: dict[str, Any] | None = None, idempotency_key: str = "",
        progress_cb: Callable[[str, int, int], None] | None = None,
        allow_html_embeds: bool = False, resume_html_checkpoint: bool = True,
    ) -> dict[str, Any]:
        """旧 GUI/CLI 的字典回执接口；失败抛出带阶段和原作业信息的 SafeImportError。"""
        item = BatchItemResult(str(scanned.markdown_path), scanned.source_name)
        try:
            return self._run_import(
                item, scanned, edits, self._options(type_key, parent_id, allow_html_embeds is True),
                progress_cb=progress_cb, resume=resume_html_checkpoint, requested_key=idempotency_key,
            )
        except SafeImportError as exc:
            self._record_error(item, exc)
            raise

    @staticmethod
    def _scan(item, root_dir, cover_override_path, html_import):
        try:
            return scan_markdown_source(
                item.source_path, root_dir=root_dir, cover_override_path=cover_override_path,
                offline_html_embeds=html_import,
            )
        except (OSError, ValueError):
            pass
        raise SafeImportError("scan", "scan_failed", "文件扫描未通过，请在本地检查 Markdown 和资源。", retryable=True)

    def import_item(
        self, item: BatchItemResult, *, type_key: str, parent_id: int, edits: dict[str, Any] | None = None,
        scanned: ScannedMarkdownSource | None = None, root_dir: str | Path | None = None,
        cover_override_path: str | Path | None = None, allow_html_embeds: bool = False,
        resume_html_checkpoint: bool = True, progress_cb: Callable[[str, int, int], None] | None = None,
    ) -> BatchItemResult:
        """新导入或显式继续可重试失败行。UNKNOWN 先调用 reconcile_item；不会重新运行 AI。"""
        if item.state in {ImportState.UNKNOWN, ImportState.SUCCEEDED} or (item.state == ImportState.FAILED and not item.retryable):
            return item
        result = replace(item, state=ImportState.RUNNING, stage="scan", error_code="", safe_reason="", safe_hint="",
                         retryable=False, frozen_options=dict(item.frozen_options))
        html_import = allow_html_embeds is True
        root_dir = root_dir or result.frozen_options.get("root_dir")
        cover_override_path = cover_override_path or result.frozen_options.get("cover_override_path")
        try:
            if not scanned:
                scanned = self._scan(result, root_dir, cover_override_path, html_import)
            result.frozen_options["root_dir"] = str(scanned.root_dir)
            if cover_override_path:
                result.frozen_options["cover_override_path"] = str(cover_override_path)
            self._run_import(
                result, scanned, edits, self._options(type_key, parent_id, html_import), progress_cb=progress_cb,
                resume=resume_html_checkpoint or bool(item.idempotency_key),
            )
        except SafeImportError as exc:
            self._record_error(result, exc)
        return result

    def reconcile_item(
        self, item: BatchItemResult, *, scanned: ScannedMarkdownSource | None = None,
        edits: dict[str, Any] | None = None, root_dir: str | Path | None = None,
        cover_override_path: str | Path | None = None,
    ) -> BatchItemResult:
        """查询原作业；丢失建单回执时同键重放。仅对已确认的草稿重放提交以取得入口。"""
        if (item.state == ImportState.SUCCEEDED and item.draft_url) or (
            item.state == ImportState.FAILED and not item.retryable
        ):
            return item
        result = replace(item, stage="reconcile", error_code="", safe_reason="", safe_hint="", retryable=False,
                         frozen_options=dict(item.frozen_options))
        opts = result.frozen_options
        root_dir = root_dir or opts.get("root_dir")
        cover_override_path = cover_override_path or opts.get("cover_override_path")
        html_import = opts.get("allow_html_embeds") is True
        credential = self._credential_digest()
        try:
            if (opts.get("site_url") or (self.site_url if result.job_id else "")) != self.site_url:
                raise self._changed("reconcile")
            if not result.job_id:
                cp = load_session_checkpoint(Path(result.source_path))
                if not (
                    cp and result.input_digest and cp.get("input_digest") == result.input_digest
                    and cp["idempotency_key"] == result.idempotency_key
                ):
                    raise SafeImportError("reconcile", "checkpoint_scope_unverified", "无法确认原建单使用的凭据或断点。", outcome_unknown=True)
                result.job_id = cp.get("job_id") or ""
                if not result.job_id:
                    if cp.get("credential_digest") != credential:
                        raise SafeImportError("reconcile", "checkpoint_scope_unverified", "无法确认原建单使用的凭据。", outcome_unknown=True)
                    if not scanned:
                        scanned = self._scan(result, root_dir, cover_override_path, html_import)
                    payload, _ = self._prepare(result, scanned, edits, opts)
                    pre = self._preflight_for_job(payload, scanned, html_import)
                    created = self._create(result, payload, pre, html_import)
                    result.job_id = created["job_id"]
                    self._persist(result, credential, status=created["status"], outcome_unknown=True)
            job = self.get_job(result.job_id, allow_html_embeds=html_import)
            status = job["status"]
            if status == "draft_created":
                ids = (job["page_id"], job["revision_id"])
                if not all(_positive_int(value) for value in ids):
                    raise SafeImportError("reconcile", "invalid_receipt", "原作业尚无完整的草稿回执。", outcome_unknown=True)
                result.state = ImportState.SUCCEEDED
                result.page_id, result.revision_id = ids
                result.draft_url = ""
                try:
                    receipt = self._commit(result.job_id, html_import, expected_receipt=ids)
                except SafeImportError:
                    result.safe_hint = "草稿已确认，入口暂不可用；请在后台核查。"
                    try:
                        self._persist(result, credential, status=status)
                    except SafeImportError:
                        result.safe_hint += " 本地断点未能更新。"
                else:
                    self._accept_receipt(result, receipt, credential)
            elif status in _RESUMABLE:
                if {"type_key", "parent_id", "allow_html_embeds"} <= opts.keys() and (
                    scanned is not None or result.frozen_edits is not None or edits is not None
                ):
                    scanned = scanned or self._scan(result, root_dir, cover_override_path, html_import)
                    self._prepare(result, scanned, edits, opts)
                result.state, result.retryable = ImportState.FAILED, True
                result.error_code = "job_incomplete"
                result.safe_reason = "原作业尚未创建草稿，可以继续该作业。"
                result.safe_hint = "继续时使用首次确认的导入字段，不要新建作业。"
            elif status in _TERMINAL:
                code = f"job_{status}"
                raise SafeImportError("reconcile", code, _ERRORS[code])
            else:
                raise SafeImportError("reconcile", "job_preparing", "原作业正在准备草稿。", outcome_unknown=True)
        except SafeImportError as exc:
            if item.state == ImportState.SUCCEEDED and _positive_int(item.page_id) and _positive_int(item.revision_id):
                result.safe_hint = "草稿已确认，入口暂不可用；请在后台核查。"
                return result
            non_retryable = {"input_changed", "idempotency_conflict", "plan_input_changed", "job_expired", "job_aborted"}
            if exc.error_code in non_retryable:
                exc = SafeImportError("reconcile", exc.error_code, exc.safe_reason, safe_hint=_UNKNOWN_HINT, http_status=exc.http_status)
            else:
                exc = SafeImportError("reconcile", exc.error_code, exc.safe_reason, outcome_unknown=True, http_status=exc.http_status)
            self._record_error(result, exc)
        return result
