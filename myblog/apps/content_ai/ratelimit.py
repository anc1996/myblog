"""
基于现有 Redis 缓存的轻量化 AI 限流与防连点在途锁 (content_ai.ratelimit)。

设计原则（守住 YAGNI 底线，不建账务表）：
1. 单用户每分钟频次上限：纯文本默认 5 次/分，视觉识图默认 2 次/分；
2. 同用户同能力单在途防连点锁（默认 45 秒自动过期，执行完毕在 finally 中安全释放）；
3. 站点每日总调用次数上限（默认 500 次/日）；
4. Redis 不可用时禁止发起付费外部请求，返回 redis_unavailable=True 交由上层自动走本地兜底。
"""

from dataclasses import dataclass
import uuid

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

DEFAULT_TEXT_PER_MINUTE = 5
DEFAULT_VISION_PER_MINUTE = 2
DEFAULT_SITE_DAILY_LIMIT = 500
DEFAULT_INFLIGHT_LOCK_TTL = 45
_CAS_DELETE_LUA = (
    'if redis.call("get", KEYS[1]) == ARGV[1] '
    'then return redis.call("del", KEYS[1]) '
    'else return 0 end'
)


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    reason: str = ""
    message: str = ""
    retry_after: int | None = None
    lock_key: str = ""
    lock_token: str = ""
    redis_unavailable: bool = False


def _get_per_minute_limit(ability_key: str) -> int:
    if ability_key == "image_annotation":
        return max(1, int(getattr(settings, "CONTENT_AI_RATE_LIMIT_VISION_PER_MINUTE", DEFAULT_VISION_PER_MINUTE)))
    return max(1, int(getattr(settings, "CONTENT_AI_RATE_LIMIT_TEXT_PER_MINUTE", DEFAULT_TEXT_PER_MINUTE)))


def _get_site_daily_limit() -> int:
    return max(1, int(getattr(settings, "CONTENT_AI_SITE_DAILY_LIMIT", DEFAULT_SITE_DAILY_LIMIT)))


def _increment_counter(key: str, *, ttl_seconds: int) -> int:
    """
    使用 cache.add + cache.incr 在 Redis / LocMemCache 上原子累加计数。
    """
    if cache.add(key, 1, timeout=ttl_seconds):
        return 1
    try:
        return int(cache.incr(key))
    except ValueError:
        cache.set(key, 1, timeout=ttl_seconds)
        return 1


def _decrement_counter_safely(key: str) -> None:
    try:
        current = cache.get(key)
        if isinstance(current, int) and current > 0:
            cache.decr(key)
    except Exception:
        pass


def acquire_rate_limit(
    *,
    site_id: int,
    user_id: int,
    ability_key: str = "metadata",
    lock_ttl_seconds: int | None = None,
) -> RateLimitDecision:
    """
    在发起外部付费 AI 调用前执行三道轻量化限流校验：
    1. 同用户同能力防连点在途锁；
    2. 单用户每分钟请求次数上限；
    3. 站点每日总请求次数上限。
    """
    now = timezone.localtime(timezone.now())
    minute_bucket = now.strftime("%Y%m%d%H%M")
    day_bucket = now.strftime("%Y%m%d")

    if lock_ttl_seconds is not None:
        lock_ttl = max(10, int(lock_ttl_seconds))
    else:
        lock_ttl = max(10, int(getattr(settings, "CONTENT_AI_INFLIGHT_LOCK_TTL", DEFAULT_INFLIGHT_LOCK_TTL)))
    lock_key = f"content_ai:inflight:{site_id}:{user_id}:{ability_key}"
    lock_token = uuid.uuid4().hex

    minute_key = f"content_ai:rpm:{site_id}:{user_id}:{ability_key}:{minute_bucket}"
    daily_key = f"content_ai:daily:{site_id}:{day_bucket}"

    per_minute_limit = _get_per_minute_limit(ability_key)
    daily_limit = _get_site_daily_limit()

    try:
        acquired_lock = cache.add(lock_key, lock_token, timeout=lock_ttl)
    except Exception:
        return RateLimitDecision(
            allowed=False,
            reason="redis_unavailable",
            message="限流缓存服务暂不可用，已暂停付费 AI 外发并切换本地确定性提取。",
            redis_unavailable=True,
        )

    if not acquired_lock:
        return RateLimitDecision(
            allowed=False,
            reason="inflight_locked",
            message="您已有同类 AI 生成请求正在处理中，请稍候完成后再试。",
            retry_after=5,
        )

    try:
        minute_count = _increment_counter(minute_key, ttl_seconds=90)
        if minute_count > per_minute_limit:
            _decrement_counter_safely(minute_key)
            release_inflight_lock(RateLimitDecision(allowed=True, lock_key=lock_key, lock_token=lock_token))
            return RateLimitDecision(
                allowed=False,
                reason="user_minute_limit",
                message=f"操作过于频繁（每分钟上限 {per_minute_limit} 次），请稍后再试。",
                retry_after=60 - now.second,
            )

        daily_count = _increment_counter(daily_key, ttl_seconds=25 * 3600)
        if daily_count > daily_limit:
            _decrement_counter_safely(minute_key)
            _decrement_counter_safely(daily_key)
            release_inflight_lock(RateLimitDecision(allowed=True, lock_key=lock_key, lock_token=lock_token))
            return RateLimitDecision(
                allowed=False,
                reason="site_daily_limit",
                message=f"站点今日 AI 外部调用额度已达上限（{daily_limit} 次/日），已切换本地提取。",
                retry_after=3600,
            )
    except Exception:
        release_inflight_lock(RateLimitDecision(allowed=True, lock_key=lock_key, lock_token=lock_token))
        return RateLimitDecision(
            allowed=False,
            reason="redis_unavailable",
            message="限流计数读写异常，已暂停付费 AI 外发并切换本地确定性提取。",
            redis_unavailable=True,
        )

    return RateLimitDecision(
        allowed=True,
        lock_key=lock_key,
        lock_token=lock_token,
    )


def release_inflight_lock(decision: RateLimitDecision | None) -> None:
    """
    原子释放当前请求持有的在途锁：
    - Redis 后端优先执行 Lua CAS 删除脚本（兼顾 Django RedisCache 的 make_key 前缀与序列化格式），
      杜绝 get 与 delete 之间过期后误删新请求锁的竞态窗口；
    - LocMemCache 或不支持 eval 的后端安全回退 get + delete。
    """
    if decision is None or not decision.lock_key or not decision.lock_token:
        return
    try:
        # 1. Django 内建 django.core.cache.backends.redis.RedisCache
        backend_cache = getattr(cache, "_cache", None)
        if (
            backend_cache is not None
            and hasattr(backend_cache, "get_client")
            and hasattr(backend_cache, "_serializer")
        ):
            make_key_fn = getattr(cache, "make_and_validate_key", None) or getattr(cache, "make_key", None)
            full_key = make_key_fn(decision.lock_key) if callable(make_key_fn) else decision.lock_key
            serialized_token = backend_cache._serializer.dumps(decision.lock_token)
            raw_client = backend_cache.get_client(full_key, write=True)
            if hasattr(raw_client, "eval"):
                raw_client.eval(_CAS_DELETE_LUA, 1, full_key, serialized_token)
                return

        # 2. 兼容第三方 django-redis 后端
        dr_client = getattr(cache, "client", None)
        if (
            dr_client is not None
            and hasattr(dr_client, "get_client")
            and hasattr(dr_client, "encode")
        ):
            make_key_fn = getattr(cache, "make_key", None)
            full_key = make_key_fn(decision.lock_key) if callable(make_key_fn) else decision.lock_key
            serialized_token = dr_client.encode(decision.lock_token)
            raw_client = dr_client.get_client(write=True)
            if hasattr(raw_client, "eval"):
                raw_client.eval(_CAS_DELETE_LUA, 1, full_key, serialized_token)
                return
    except Exception:
        # Redis Lua 执行失败时尝试安全回退，绝不影响主流程返回
        pass

    try:
        if cache.get(decision.lock_key) == decision.lock_token:
            cache.delete(decision.lock_key)
    except Exception:
        pass
