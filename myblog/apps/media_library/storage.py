"""
RustFS (S3 API) 保护性对象存储后端。

继承自 storages.backends.s3.S3Storage，贯彻以下核心保护机制：
1. file_overwrite = False：严禁重名覆盖，每次上传新文件生成新 key，保护历史 Revision 引用；
2. 重写 delete()：拦截业务代码与后台表单的同步物理删除调用，保留底层文件以待对账；
3. 全桶私有（default_acl = None）：禁止生成绕过鉴权的公网直链；
4. 仅供对账任务调用的 _controlled_physical_delete() 受控物理删除接口。
"""

import logging
import os
import posixpath
import re
import shutil
import tempfile
from contextlib import closing
from pathlib import Path
from threading import Lock
from time import monotonic

from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage
from storages.backends.s3 import S3Storage

logger = logging.getLogger(__name__)
_ORIGINAL = re.compile(r"p/o/([0-9a-f]{32})/([0-9a-f]{32})\.[a-z0-9]{1,4}", re.ASCII)
_RENDITION = re.compile(r"p/r/([0-9a-f]{32})/[0-9a-f]{24}\.[a-z0-9]{1,4}", re.ASCII)
PRIVATE_MEDIA_SENTINEL_KEY = ".myblog-private-media-sentinel"
_probe_lock = Lock()
_probe_cache = None


def has_private_media_prefix(name):
    return isinstance(name, str) and name.startswith("p/")


def private_original_parts(name):
    match = _ORIGINAL.fullmatch(name or "")
    return match.groups() if match else None


def private_rendition_image_id(name):
    match = _RENDITION.fullmatch(name or "")
    return match[1] if match else None


def is_private_media_key(name):
    return isinstance(name, str) and bool(private_original_parts(name) or private_rendition_image_id(name))


class _PrivateMediaRouting:
    def storage_for_name(self, name):
        if not has_private_media_prefix(name):
            if isinstance(name, str) and has_private_media_prefix(
                posixpath.normpath(name.replace("\\", "/")).lstrip("/")
            ):
                raise SuspiciousFileOperation("Noncanonical alias of a private media key.")
            return self
        if not is_private_media_key(name):
            raise SuspiciousFileOperation("Invalid reserved private media key.")
        return self.private_backend()

    def generate_filename(self, filename):
        # Validate before Django/storages normalize path separators or collapse dot segments.
        self.storage_for_name(filename)
        generated = super().generate_filename(filename)
        if has_private_media_prefix(generated) and generated != filename:
            raise SuspiciousFileOperation("Invalid normalized private media key.")
        return generated

    def get_available_name(self, name, max_length=None):
        if has_private_media_prefix(name):
            self.storage_for_name(name)
            if max_length is not None and len(name) > max_length:
                raise SuspiciousFileOperation("Private media key exceeds field length.")
            return name
        available = super().get_available_name(name, max_length=max_length)
        if has_private_media_prefix(available):
            raise SuspiciousFileOperation("Invalid normalized private media key.")
        return available

    def _save(self, name, content):
        storage = self.storage_for_name(name)
        if storage is self:
            return super()._save(name, content)
        return storage.save_immutable(name, content)

    def _open(self, name, mode="rb"):
        storage = self.storage_for_name(name)
        if storage is not self and mode not in ("r", "rb"):
            raise SuspiciousFileOperation("Private media is immutable.")
        return super()._open(name, mode) if storage is self else storage.open(name, mode)

    def size(self, name):
        storage = self.storage_for_name(name)
        return super().size(name) if storage is self else storage.size(name)

    def exists(self, name):
        storage = self.storage_for_name(name)
        return super().exists(name) if storage is self else storage.exists(name)

    def listdir(self, path):
        storage = self.storage_for_name(path)
        return super().listdir(path) if storage is self else storage.listdir(path)

    def get_modified_time(self, name):
        storage = self.storage_for_name(name)
        return super().get_modified_time(name) if storage is self else storage.get_modified_time(name)

    def get_created_time(self, name):
        storage = self.storage_for_name(name)
        return super().get_created_time(name) if storage is self else storage.get_created_time(name)

    def get_accessed_time(self, name):
        storage = self.storage_for_name(name)
        return super().get_accessed_time(name) if storage is self else storage.get_accessed_time(name)

    def url(self, name, *args, **kwargs):
        if has_private_media_prefix(name):
            raise SuspiciousFileOperation("Private media must be delivered through the media gateway.")
        self.storage_for_name(name)
        return super().url(name, *args, **kwargs)

    def delete(self, name):
        logger.warning("Storage.delete(%s) intercepted to protect media references.", name)

    def _controlled_physical_delete(self, name):
        if has_private_media_prefix(name):
            raise SuspiciousFileOperation("Private media is audit-only.")
        self.storage_for_name(name)
        return super().delete(name)


class _PrivateS3Storage(S3Storage):
    def url(self, name, *args, **kwargs):
        raise SuspiciousFileOperation("Private media must be delivered through the media gateway.")

    def save_immutable(self, name, content):
        content.seek(0)
        try:
            self.connection.meta.client.put_object(
                Bucket=self.bucket_name, Key=name, Body=content,
                IfNoneMatch="*", **self._get_write_parameters(name, content),
            )
        except ClientError as exc:
            # Identical transformation, same key. Never overwrite even if two writers race.
            if not private_rendition_image_id(name) or exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        return name


class ProtectedRustFSStorage(_PrivateMediaRouting, S3Storage):
    default_acl = None
    file_overwrite = False
    querystring_auth = False
    signature_version = "s3v4"
    addressing_style = "path"

    def private_backend(self):
        bucket = getattr(settings, "S3_PRIVATE_BUCKET", "")
        if not bucket or bucket == self.bucket_name or bucket == getattr(settings, "S3_BUCKET", None):
            raise ImproperlyConfigured("S3_PRIVATE_BUCKET must be configured and differ from S3_BUCKET.")
        return self._private_backend(
            bucket,
            getattr(settings, "S3_PRIVATE_ACCESS_KEY_ID", "") or self.access_key,
            getattr(settings, "S3_PRIVATE_SECRET_ACCESS_KEY", "") or self.secret_key,
        )

    def _private_backend(self, bucket, access_key, secret_key):
        # Reuse django-storages' per-thread connections, but recheck configuration on every access.
        identity = (bucket, access_key, secret_key)
        current = getattr(self._connections, "private_media", None)
        if current is None or current[0] != identity:
            current = (identity, _PrivateS3Storage(
                bucket_name=bucket, endpoint_url=self.endpoint_url, region_name=self.region_name,
                access_key=access_key, secret_key=secret_key, verify=self.verify,
                addressing_style="path", signature_version="s3v4", default_acl=None,
                object_parameters={}, querystring_auth=False, location="",
            ))
            self._connections.private_media = current
        return current[1]


class _PrivateFileSystemStorage(FileSystemStorage):
    def url(self, name):
        raise SuspiciousFileOperation("Private media must be delivered through the media gateway.")

    def path(self, name):
        path = Path(super().path(name))
        resolved = path.resolve()
        if resolved != path or not resolved.is_relative_to(self.location):
            raise SuspiciousFileOperation("Symlinks are not allowed in private media paths.")
        return str(path)

    def save_immutable(self, name, content):
        content.seek(0)
        target = Path(self.path(name))
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent) as scratch:
            shutil.copyfileobj(content, scratch)
            scratch.flush()
            try:
                os.link(scratch.name, target)
            except FileExistsError:
                if not private_rendition_image_id(name):
                    raise
        return name


class ControlledFileSystemStorage(_PrivateMediaRouting, FileSystemStorage):
    def private_backend(self):
        configured = getattr(settings, "PRIVATE_MEDIA_ROOT", None)
        if not configured or not Path(configured).is_absolute():
            raise ImproperlyConfigured("PRIVATE_MEDIA_ROOT must be an absolute path.")
        root = Path(configured).resolve()
        for public_root in (Path(settings.MEDIA_ROOT).resolve(), Path(self.location).resolve()):
            if root.is_relative_to(public_root) or public_root.is_relative_to(root):
                raise ImproperlyConfigured("PRIVATE_MEDIA_ROOT must be separate from MEDIA_ROOT.")
        return _PrivateFileSystemStorage(location=root)

    def path(self, name):
        storage = self.storage_for_name(name)
        return super().path(name) if storage is self else storage.path(name)


def require_private_media_storage(storage, *, production=False, force_probe=False):
    """Static checks every time; one read-only S3 sentinel probe per worker per 60 s."""
    if not isinstance(storage, _PrivateMediaRouting):
        raise ImproperlyConfigured("Default storage does not support private media routing.")
    if production and not isinstance(storage, ProtectedRustFSStorage):
        raise ImproperlyConfigured("Protected production imports require a separate private S3 bucket.")
    backend = storage.private_backend()
    if not isinstance(storage, ProtectedRustFSStorage):
        return

    global _probe_cache
    identity = (backend.endpoint_url, backend.bucket_name, backend.region_name,
                backend.access_key, backend.secret_key, backend.verify)
    with _probe_lock:
        if not force_probe and _probe_cache and _probe_cache[0] == identity and monotonic() < _probe_cache[1]:
            return
        _probe_cache = None
        _probe_private_bucket(backend)
        _probe_cache = (identity, monotonic() + 60)


def _probe_private_bucket(backend):
    session = backend._create_session()
    params = {"endpoint_url": backend.endpoint_url, "region_name": backend.region_name, "verify": backend.verify}
    config = {"s3": {"addressing_style": "path"}, "connect_timeout": 2,
              "read_timeout": 3, "retries": {"total_max_attempts": 1}}
    target = {"Bucket": backend.bucket_name, "Key": PRIVATE_MEDIA_SENTINEL_KEY}
    with closing(session.client("s3", config=Config(signature_version="s3v4", **config), **params)) as signed:
        body = signed.get_object(**target)["Body"]
        try:
            body.read(1)
        finally:
            body.close()
    with closing(session.client("s3", config=Config(signature_version=UNSIGNED, **config), **params)) as anonymous:
        for operation in (anonymous.get_object, anonymous.head_object):
            try:
                result = operation(**target)
            except ClientError as exc:
                if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 403:
                    continue
                raise
            if "Body" in result:
                result["Body"].close()
            raise ImproperlyConfigured("Private media sentinel is readable without an S3 signature.")
