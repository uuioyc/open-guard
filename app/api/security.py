from __future__ import annotations

import hmac
import math
import time
from dataclasses import dataclass


def parse_api_keys(raw: str | None) -> dict[str, str]:
    """
    解析环境变量 OPENGUARD_API_KEYS，返回 {secret_key: tenant_id} 映射。
    支持两种写法：
    - 多租户写法：'douyin_feed:sk-aaa,live_chat:sk-bbb'
    - 单密钥简写：'sk-secret123'（租户名默认为 'default'）
    """
    if not raw or not raw.strip():
        return {}
    result: dict[str, str] = {}
    for idx, item in enumerate(raw.split(",")):
        entry = item.strip()
        if not entry:
            continue
        if ":" in entry:
            tenant, secret = entry.split(":", 1)
            tenant = tenant.strip() or f"tenant_{idx}"
            secret = secret.strip()
        else:
            tenant = "default" if idx == 0 else f"tenant_{idx}"
            secret = entry
        if secret:
            result[secret] = tenant
    return result


class ApiKeyAuthGuard:
    """多租户 API Key 鉴权守卫（采用 hmac.compare_digest 防时序攻击）。"""

    def __init__(self, key_to_tenant: dict[str, str] | None = None) -> None:
        self._keys: dict[str, str] = dict(key_to_tenant or {})

    @property
    def enabled(self) -> bool:
        return bool(self._keys)

    def authenticate(self, api_key: str | None) -> str | None:
        """校验成功返回 tenant_id；失败返回 None。"""
        if not self._keys:
            return "anonymous"
        if not api_key:
            return None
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
    经典令牌桶限流器（按租户 / 客户端 IP 独立分桶，互不影响）：
    - rate_per_sec: 每秒向桶中补充的令牌数（<= 0 表示关闭限流）
    - burst: 桶最大容量（允许短时突发并发请求）
    """

    def __init__(self, rate_per_sec: float = 0.0, burst: int = 20) -> None:
        self.rate_per_sec = rate_per_sec
        self.burst = max(1, burst)
        self._buckets: dict[str, _Bucket] = {}

    @property
    def enabled(self) -> bool:
        return self.rate_per_sec > 0

    def allow(self, key: str, cost: float = 1.0) -> tuple[bool, int, float]:
        """
        尝试消费 cost 个令牌，返回:
        (是否放行, 当前剩余整数令牌数, 若被拒需等待的秒数 retry_after)
        """
        if not self.enabled:
            return True, self.burst, 0.0

        now = time.monotonic()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _Bucket(tokens=float(self.burst), last_refill=now)
            self._buckets[key] = bucket
        else:
            elapsed = max(0.0, now - bucket.last_refill)
            bucket.tokens = min(float(self.burst), bucket.tokens + elapsed * self.rate_per_sec)
            bucket.last_refill = now

        if bucket.tokens >= cost:
            bucket.tokens -= cost
            return True, int(bucket.tokens), 0.0

        deficit = cost - bucket.tokens
        retry_after = math.ceil((deficit / self.rate_per_sec) * 100) / 100.0
        return False, 0, max(0.01, retry_after)
