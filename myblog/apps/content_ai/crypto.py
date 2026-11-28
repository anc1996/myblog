"""
AI 渠道 API 密钥对称加密、零停机轮换与脱敏提示模块。

安全原则：
1. 使用 cryptography.fernet.MultiFernet 加密落库，支持在环境变量
   CONTENT_AI_ENCRYPTION_KEYS 中配置逗号分隔的多把密钥：首把用于新加密，
   其余历史密钥仍可解密旧密文，配合 rotate_ai_channel_keys 命令零停机轮换；
2. 生产环境 (DEBUG=False) 未配置 CONTENT_AI_ENCRYPTION_KEYS 时严格 Fail-Closed，
   直接抛出 AIEncryptionConfigError，绝不退回 Django SECRET_KEY（避免轮换
   SECRET_KEY 导致已存 AI 密钥集体不可解密）；
3. 仅在本地开发/测试 (DEBUG=True) 且未显式配置密钥时，使用独立的本地开发专用
   Fernet 密钥兜底（依然与 SECRET_KEY 解耦）。
"""

import base64
import hashlib
import os
import re
from typing import Sequence

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.views.decorators.debug import sensitive_variables


class AIEncryptionConfigError(RuntimeError):
    """加密主密钥未配置、格式非法或密文无法解密时抛出的受控异常（严禁包含密钥明文）。"""


# 仅限 DEBUG=True 且未设置 CONTENT_AI_ENCRYPTION_KEYS 时的本地开发独立密钥（与 SECRET_KEY 彻底解耦）
_DEV_ONLY_FALLBACK_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b"myblog-content-ai-dev-only-fernet-key-v1").digest()
).decode("ascii")


def generate_fernet_key() -> str:
    """生成一把符合 Fernet 规范的新随机对称加密主密钥。"""
    return Fernet.generate_key().decode("ascii")


def _parse_key_list(raw_keys: Sequence[str] | str | None) -> list[str]:
    if raw_keys is None:
        return []
    if isinstance(raw_keys, str):
        return [item.strip() for item in re.split(r"[\s,;]+", raw_keys) if item.strip()]
    result: list[str] = []
    for item in raw_keys:
        cleaned = str(item or "").strip()
        if cleaned:
            result.append(cleaned)
    return result


@sensitive_variables("keys", "from_settings", "parsed")
def resolve_encryption_keys(keys: Sequence[str] | str | None = None) -> list[str]:
    """
    解析当前生效的 Fernet 主密钥列表：
    优先级：显式参数 > settings.CONTENT_AI_ENCRYPTION_KEYS > os.environ["CONTENT_AI_ENCRYPTION_KEYS"]。
    """
    if keys is not None:
        parsed = _parse_key_list(keys)
    else:
        from_settings = getattr(settings, "CONTENT_AI_ENCRYPTION_KEYS", None) if settings.configured else None
        parsed = _parse_key_list(from_settings)
        if not parsed:
            parsed = _parse_key_list(os.environ.get("CONTENT_AI_ENCRYPTION_KEYS", ""))

    if parsed:
        return parsed

    if settings.configured and bool(getattr(settings, "DEBUG", False)):
        return [_DEV_ONLY_FALLBACK_KEY]

    raise AIEncryptionConfigError(
        "生产环境未配置 CONTENT_AI_ENCRYPTION_KEYS，已拒绝加密/解密渠道 API 密钥。"
        "请运行 `python manage.py generate_ai_encryption_key` 生成主密钥并注入服务端环境变量。"
    )


@sensitive_variables("keys", "key_list", "raw_key", "fernets")
def get_multi_fernet(keys: Sequence[str] | str | None = None) -> MultiFernet:
    """构建 MultiFernet 实例；任意一把密钥格式非法均立即报错。"""
    key_list = resolve_encryption_keys(keys)
    fernets: list[Fernet] = []
    for idx, raw_key in enumerate(key_list):
        try:
            fernets.append(Fernet(raw_key.encode("ascii")))
        except Exception as exc:
            raise AIEncryptionConfigError(
                f"CONTENT_AI_ENCRYPTION_KEYS 中第 {idx + 1} 把密钥格式非法，必须为合法的 Fernet Base64 密钥。"
            ) from exc
    return MultiFernet(fernets)


@sensitive_variables("plaintext", "cleaned", "keys", "mf")
def encrypt_api_key(plaintext: str, *, keys: Sequence[str] | str | None = None) -> str:
    """将明文 API Key 加密为 UTF-8 Fernet 密文；拒绝空字符串。"""
    cleaned = str(plaintext or "").strip()
    if not cleaned:
        raise ValueError("API 密钥不能为空。")
    mf = get_multi_fernet(keys)
    return mf.encrypt(cleaned.encode("utf-8")).decode("ascii")


@sensitive_variables("ciphertext", "token", "keys", "mf")
def decrypt_api_key(ciphertext: str, *, keys: Sequence[str] | str | None = None) -> str:
    """解密数据库中的 API 密钥密文；若主密钥不匹配或密文损坏则抛出 AIEncryptionConfigError。"""
    token = str(ciphertext or "").strip()
    if not token:
        return ""
    mf = get_multi_fernet(keys)
    try:
        return mf.decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise AIEncryptionConfigError(
            "无法解密渠道 API 密钥：当前 CONTENT_AI_ENCRYPTION_KEYS 与历史加密主密钥不匹配，或密文已损坏。"
        ) from exc
    except Exception as exc:
        raise AIEncryptionConfigError("渠道 API 密钥解密失败。") from exc


@sensitive_variables("ciphertext", "token", "keys", "mf")
def rotate_encrypted_api_key(ciphertext: str, *, keys: Sequence[str] | str | None = None) -> str:
    """使用 MultiFernet 首把最新主密钥重新加密历史密文，实现零停机密钥轮换。"""
    token = str(ciphertext or "").strip()
    if not token:
        return ""
    mf = get_multi_fernet(keys)
    try:
        return mf.rotate(token.encode("ascii")).decode("ascii")
    except InvalidToken as exc:
        raise AIEncryptionConfigError(
            "密钥轮换失败：现有密文无法被当前 CONTENT_AI_ENCRYPTION_KEYS 列表中的任意一把密钥解密。"
        ) from exc
    except Exception as exc:
        raise AIEncryptionConfigError("渠道 API 密钥轮换失败。") from exc


@sensitive_variables("plaintext", "cleaned")
def mask_api_key_hint(plaintext: str) -> str:
    """
    生成仅用于后台表单只读展示的脱敏尾号提示（例如 `sk-••••9f2a`）。
    绝不暴露密钥主体，短密钥仅保留末 2 位或全掩码。
    """
    cleaned = str(plaintext or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 4:
        return "••••"
    if len(cleaned) < 10:
        return f"••••{cleaned[-2:]}"
    prefix = ""
    for known in ("sk-", "rk-", "pk-", "ak-", "key-"):
        if cleaned.lower().startswith(known):
            prefix = cleaned[: len(known)]
            break
    return f"{prefix}••••{cleaned[-4:]}"
