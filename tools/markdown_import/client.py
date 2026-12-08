"""
myblog 本地 Markdown 导入 HTTP 客户端（CLI 与桌面 GUI 共用）。

特点：
1. 支持一次性配对码换取短期导入 Bearer Token（或直接配置 Bearer Token）；
2. 支持拉取服务器动态注册的所有页面类型 (BlogPage / GuidePage / ProjectPage / 未来 XxPage)；
3. 支持扫描单个 .md 或资料文件夹、预览与 AI 自动补全、断线续传（脱敏保存，不落明文 Token）；
4. 提交成功后返回后台草稿编辑网址，绝不自动发布或覆盖现有页面。
"""

import hashlib
import json
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid

import requests

from .scanner import ScannedMarkdownSource


def _session_checkpoint_path(md_path: Path) -> Path:
    return md_path.with_name(f".{md_path.name}.markdown-import-session.json")


def load_session_checkpoint(md_path: Path) -> dict[str, Any] | None:
    cp = _session_checkpoint_path(md_path)
    if not cp.exists():
        return None
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_session_checkpoint(md_path: Path, data: dict[str, Any]) -> None:
    """只保存脱敏后的作业 ID、幂等键与输入摘要，绝不将 Token 或源码写入断点文件。"""
    cp = _session_checkpoint_path(md_path)
    safe_payload = {
        "job_id": data.get("job_id"),
        "idempotency_key": data.get("idempotency_key"),
        "type_key": data.get("type_key"),
        "parent_id": data.get("parent_id"),
        "status": data.get("status"),
        "page_id": data.get("page_id"),
    }
    if data.get("html_input_digest"):
        safe_payload["html_input_digest"] = data["html_input_digest"]
    cp.write_text(json.dumps(safe_payload, ensure_ascii=False, indent=2), encoding="utf-8")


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
        normalized = site_url.strip().rstrip("/")
        parsed = urlsplit(normalized)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        is_loopback = host in {"127.0.0.1", "localhost", "::1"}
        if scheme == "http" and not is_loopback and not allow_insecure_http:
            raise ValueError(
                "非本机回环站点默认强制使用 HTTPS，防止配对码、导入令牌和草稿正文以明文传输；"
                "若确认在可信内网测试环境使用，请显式传入 allow_insecure_http=True。"
            )
        if scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"站点地址格式无效: {site_url}")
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
    def _raise_for_api_error(resp: requests.Response) -> dict[str, Any]:
        try:
            payload = resp.json()
        except Exception:
            payload = {"code": f"http_{resp.status_code}", "message": resp.text[:300]}
        if resp.status_code >= 400:
            code = payload.get("code", f"http_{resp.status_code}")
            msg = payload.get("message", resp.reason or "请求失败")
            raise RuntimeError(f"[{resp.status_code} {code}] {msg}")
        return payload

    def exchange_pair_code(self, pair_code: str, client_name: str = "桌面导入向导") -> dict[str, Any]:
        resp = requests.post(
            self._api("pair/exchange/"),
            json={"pair_code": pair_code, "client_name": client_name},
            timeout=self.timeout,
        )
        data = self._raise_for_api_error(resp)
        self.token = data["token"]
        return data

    def fetch_catalog(
        self,
        type_key: str = "",
        *,
        q: str = "",
        containers_only: bool = True,
        limit: int = 100,
        offset: int = 0,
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
        resp = requests.get(
            self._api("catalog/"),
            headers=self._headers(),
            params=params,
            timeout=self.timeout,
        )
        return self._raise_for_api_error(resp)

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
        resp = requests.post(
            self._api("ai/suggest/"),
            headers=self._headers(),
            json=payload,
            timeout=max(self.timeout, 45.0),
        )
        return self._raise_for_api_error(resp)

    def fetch_ai_templates(self) -> dict[str, Any]:
        """拉取后台启用的 AI 元数据提示词模板列表；若旧服务端未提供则返回空列表优雅降级。"""
        resp = requests.get(
            self._api("ai/templates/"),
            headers=self._headers(),
            timeout=self.timeout,
        )
        if resp.status_code == 404:
            return {"provider_enabled": False, "templates": [], "limits": {}}
        return self._raise_for_api_error(resp)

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
            raise RuntimeError("html-embed 离线扫描未通过，请在本地检查围栏和文件。")
        # Ignore only the scanner's default offline-only marker, never an asset blocker.
        first_line = scanned.html_embeds[0].line
        offline_only = f"第 {first_line} 行 html-embed：现行导入暂不支持，只能离线检查。"
        if scanned.blocked_paths and scanned.blocked_paths != (offline_only,):
            raise RuntimeError("html-embed 导入存在被拦截的资源路径，请在本地检查。")

        sources: dict[str, str] = {}
        for embed in scanned.html_embeds:
            if sources.setdefault(embed.source_path, embed.source) != embed.source:
                raise RuntimeError("同名 html-embed 源码在扫描时已变化，请重新扫描。")
        try:
            for name in sources:
                source_path = scanned.markdown_path.parent / name
                if any(asset.local_path.samefile(source_path) for asset in scanned.assets):
                    raise RuntimeError("html-embed 源码不可同时作为普通资源上传。")
        except OSError:
            pass
        else:
            return sources
        raise RuntimeError("无法确认 html-embed 与普通资源文件是否分离，请重新扫描。")

    def _post_import_step(self, endpoint: str, *, html_import: bool, **kwargs: Any) -> dict[str, Any]:
        if not html_import:
            return self._raise_for_api_error(requests.post(self._api(endpoint), **kwargs))

        # Do not forward source through redirects or environment-configured proxies.
        try:
            resp = requests.post(
                self._api(endpoint), allow_redirects=False, proxies={"no_proxy": "*"}, **kwargs,
            )
        except requests.RequestException:
            pass
        else:
            if not 200 <= resp.status_code < 300:
                raise RuntimeError(f"html-embed 导入请求失败（HTTP {resp.status_code}）。")
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                raise RuntimeError("html-embed 导入收到无效的 JSON 响应。")
            return payload
        raise RuntimeError("html-embed 导入请求未完成，请检查网络连接。")

    def preflight(
        self,
        *,
        type_key: str,
        parent_id: int,
        scanned: ScannedMarkdownSource,
        edits: dict[str, Any] | None = None,
        allow_html_embeds: bool = False,
    ) -> dict[str, Any]:
        if allow_html_embeds is True:
            if scanned.missing_assets:
                raise RuntimeError("html-embed 导入存在缺失的本地资源，请重新扫描。")
            if any(asset.media_type != "image" for asset in scanned.assets):
                raise RuntimeError("html-embed 试导的本地资源仅支持图片，请先移除其他附件。")
            payload = self._build_import_payload(type_key, parent_id, scanned, edits)
            payload["html_sources"] = self._html_sources_for_import(scanned)
            return self._post_import_step(
                "preflight/",
                html_import=True,
                headers=self._headers(),
                json=payload,
                timeout=self.timeout,
            )
        if scanned.has_html_embeds:
            raise RuntimeError("含有 html-embed 的 Markdown 只能离线检查，现行预检暂不支持。")
        resp = requests.post(
            self._api("preflight/"),
            headers=self._headers(),
            json=self._build_import_payload(type_key, parent_id, scanned, edits),
            timeout=self.timeout,
        )
        return self._raise_for_api_error(resp)

    def import_source(
        self,
        *,
        type_key: str,
        parent_id: int,
        scanned: ScannedMarkdownSource,
        edits: dict[str, Any] | None = None,
        idempotency_key: str = "",
        progress_cb: Callable[[str, int, int], None] | None = None,
        allow_html_embeds: bool = False,
        resume_html_checkpoint: bool = True,
    ) -> dict[str, Any]:
        """单条开发试导可显式启用已离线扫描的 html-embed；普通调用仍阻断。"""
        html_import = allow_html_embeds is True
        if scanned.missing_assets:
            if html_import:
                raise RuntimeError("html-embed 导入存在缺失的本地资源，请重新扫描。")
            raise RuntimeError(f"存在缺失本地文件，无法导入: {', '.join(scanned.missing_assets)}")
        if scanned.blocked_paths and not html_import:
            raise RuntimeError(f"存在不安全的资源路径，已拦截: {'; '.join(scanned.blocked_paths)}")

        idem = idempotency_key.strip()
        checkpoint_fields: dict[str, str] = {}
        if html_import:
            if any(asset.media_type != "image" for asset in scanned.assets):
                raise RuntimeError("html-embed 试导的本地资源仅支持图片，请先移除其他附件。")
            payload = self._build_import_payload(type_key, parent_id, scanned, edits)
            payload["html_sources"] = self._html_sources_for_import(scanned)
            pre = self._post_import_step(
                "preflight/", html_import=True, headers=self._headers(), json=payload, timeout=self.timeout,
            )
            if pre.get("errors"):
                raise RuntimeError("html-embed 预检未通过，未创建导入任务。")
            count = pre.get("html_embed_count")
            if type(count) is not int or count <= 0 or count != len(scanned.html_embeds):
                raise RuntimeError("html-embed 预检未确认匹配的 html_embed_count，未创建导入任务。")
            plan_token = pre.get("plan_token")
            if not isinstance(plan_token, str) or not plan_token.strip():
                raise RuntimeError("html-embed 预检缺少有效 plan_token，未创建导入任务。")
            if scanned.assets and pre.get("html_embed_media_supported") is not True:
                raise RuntimeError("html-embed 预检未明确确认图片支持（html_embed_media_supported），未创建导入任务。")

            # Reuse a job only for the same destination and inputs, after a fresh preflight.
            frozen_input = json.dumps([self.site_url, payload], sort_keys=True, ensure_ascii=False)
            digest = hashlib.sha256(frozen_input.encode("utf-8")).hexdigest()
            checkpoint_fields["html_input_digest"] = digest
            if resume_html_checkpoint and not idem:
                checkpoint = load_session_checkpoint(scanned.markdown_path) or {}
                saved_key = checkpoint.get("idempotency_key")
                if checkpoint.get("html_input_digest") == digest and isinstance(saved_key, str):
                    idem = saved_key.strip()
        else:
            pre = self.preflight(type_key=type_key, parent_id=parent_id, scanned=scanned, edits=edits)
            if pre.get("errors"):
                msgs = [e.get("message", "") for e in pre["errors"]]
                raise RuntimeError("预检未通过: " + "；".join(msgs))
            plan_token = pre["plan_token"]
            payload = self._build_import_payload(type_key, parent_id, scanned, edits)

        idem = idem or f"mdimp-{uuid.uuid4().hex}"
        job_data = self._post_import_step(
            "jobs/",
            html_import=html_import,
            headers=self._headers({"Idempotency-Key": idem}),
            json={"plan_token": plan_token, **payload},
            timeout=self.timeout,
        )
        job_id = job_data["job_id"]
        save_session_checkpoint(
            scanned.markdown_path,
            {
                "job_id": job_id,
                "idempotency_key": idem,
                "type_key": type_key,
                "parent_id": parent_id,
                "status": job_data.get("status"),
                **checkpoint_fields,
            },
        )

        uploaded_keys = {a["asset_key"] for a in job_data.get("assets", []) if a.get("uploaded")}
        total = len(scanned.assets)
        for idx, asset in enumerate(scanned.assets, start=1):
            if asset.asset_key in uploaded_keys:
                if progress_cb:
                    progress_cb("skipped", idx, total)
                continue
            with asset.local_path.open("rb") as fh:
                self._post_import_step(
                    f"jobs/{job_id}/assets/",
                    html_import=html_import,
                    headers=self._headers(),
                    data={"asset_key": asset.asset_key},
                    files={"file": (asset.local_path.name, fh)},
                    timeout=max(self.timeout, 120.0),
                )
            if progress_cb:
                progress_cb("uploaded", idx, total)

        res = self._post_import_step(
            f"jobs/{job_id}/commit/",
            html_import=html_import,
            headers=self._headers(),
            timeout=max(self.timeout, 60.0),
        )
        save_session_checkpoint(
            scanned.markdown_path,
            {
                "job_id": job_id,
                "idempotency_key": idem,
                "type_key": type_key,
                "parent_id": parent_id,
                "status": res.get("status"),
                "page_id": res.get("page_id"),
                **checkpoint_fields,
            },
        )
        res["publish_blockers"] = pre.get("publish_blockers", [])
        res["edit_full_url"] = f"{self.site_url}{res['edit_url']}"
        return res
