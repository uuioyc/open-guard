from __future__ import annotations

import hmac
import math
import time
from dataclasses import dataclass

from app.core.config import parse_api_keys

__all__ = ["ApiKeyAuthGuard", "TokenBucketRateLimiter", "parse_api_keys"]


class ApiKeyAuthGuard:
    """
    多租户 API Key 鉴权守卫（采用 hmac.compare_digest 防时序攻击）：
    - 支持运行时动态注册 / 吊销租户密钥（无需重启网关）
    - enforce_auth=True 时未携带 Key 返回 None(401)；
      enforce_auth=False（开放控制台模式）允许匿名访问，但只要携带了 X-API-Key 就严格校验并识别租户身份！
    """

    def __init__(
        self,
        key_to_tenant: dict[str, str] | None = None,
        enforce_auth: bool | None = None,
    ) -> None:
        self._keys: dict[str, str] = dict(key_to_tenant or {})
        self.enforce_auth: bool = bool(self._keys) if enforce_auth is None else enforce_auth

    @property
    def enabled(self) -> bool:
        return self.enforce_auth or bool(self._keys)

    def register_key(self, secret: str, tenant_id: str) -> None:
        if secret and tenant_id:
            self._keys[secret] = tenant_id

    def revoke_tenant(self, tenant_id: str) -> None:
        to_del = [k for k, t in self._keys.items() if t == tenant_id]
        for k in to_del:
            self._keys.pop(k, None)

    def authenticate(self, api_key: str | None) -> str | None:
        """校验成功返回 tenant_id；携带无效或已吊销 Key 一律返回 None(401)。"""
        if not api_key:
            return None if self.enforce_auth else "anonymous"
        for secret, tenant in self._keys.items():
            if hmac.compare_digest(secret, api_key):
                return tenant
        return None


@dataclass
class _Bucket:
    tokens: float
    last_refill: float


class TokenBucketRateLimiter:
    """
    经典令牌桶限流器（按租户 / 客户端 IP 独立分桶，支持单租户独立配额覆盖）：
    - rate_per_sec: 全局默认每秒补充令牌数（<= 0 表示关闭全局限流）
    - burst: 全局默认桶容量
    - set_override(key, rate, burst): 为特定租户配置专属 QPS 与突发容量
    """

    def __init__(self, rate_per_sec: float = 0.0, burst: int = 20) -> None:
        self.rate_per_sec = rate_per_sec
        self.burst = max(1, burst)
        self._buckets: dict[str, _Bucket] = {}
        self._overrides: dict[str, tuple[float, int]] = {}

    @property
    def enabled(self) -> bool:
        return self.rate_per_sec > 0 or bool(self._overrides)

    def set_override(self, key: str, rate_per_sec: float, burst: int = 20) -> None:
        if rate_per_sec > 0:
            self._overrides[key] = (rate_per_sec, max(1, burst))
            self._buckets.pop(key, None)
        else:
            self.remove_override(key)

    def remove_override(self, key: str) -> None:
        self._overrides.pop(key, None)
        self._buckets.pop(key, None)

    def allow(self, key: str, cost: float = 1.0) -> tuple[bool, int, float]:
        """
        尝试消费 cost 个令牌，返回:
        (是否放行, 当前剩余整数令牌数, 若被拒需等待的秒数 retry_after)
        """
        rate, burst = self._overrides.get(key, (self.rate_per_sec, self.burst))
        if rate <= 0:
            return True, burst, 0.0

        now = time.monotonic()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _Bucket(tokens=float(burst), last_refill=now)
            self._buckets[key] = bucket
        else:
            elapsed = max(0.0, now - bucket.last_refill)
            bucket.tokens = min(float(burst), bucket.tokens + elapsed * rate)
            bucket.last_refill = now

        if bucket.tokens >= cost:
            bucket.tokens -= cost
            return True, int(bucket.tokens), 0.0

        deficit = cost - bucket.tokens
        retry_after = math.ceil((deficit / rate) * 100) / 100.0
        return False, 0, max(0.01, retry_after)
