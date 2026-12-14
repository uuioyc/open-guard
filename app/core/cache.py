from __future__ import annotations

import json
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from app.core.models import Asset, ModerationReport, compute_bytes_sha256, compute_file_sha256


def compute_payload_fingerprint(payload: Any) -> str | None:
    """
    为任意类型的审核输入计算确定性内容指纹（SHA-256）：
    - Path / 本地文件路径：流式计算文件哈希（大视频零内存压力）
    - dict / list：按 key 排序序列化后哈希（字段顺序不同但内容相同也能命中缓存！）
    - str：UTF-8 哈希
    - Asset：复用其 sha256 或文本哈希
    """
    if isinstance(payload, Path):
        return f"file:{compute_file_sha256(str(payload))}" if payload.is_file() else None

    if isinstance(payload, Asset):
        if payload.sha256:
            return f"asset:{payload.sha256}"
        return None

    if isinstance(payload, (dict, list)):
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return f"json:{compute_bytes_sha256(canonical.encode('utf-8'))}"

    if isinstance(payload, str):
        stripped = payload.strip()
        if len(stripped) < 260 and "\n" not in stripped:
            candidate = Path(stripped)
            if candidate.is_file():
                return f"file:{compute_file_sha256(str(candidate))}"
        return f"text:{compute_bytes_sha256(payload.encode('utf-8'))}"

    return f"other:{compute_bytes_sha256(str(payload).encode('utf-8'))}"


class ModerationResultCache:
    """
    有界 TTL + LRU 审核结果去重缓存：
    - Key 强制包含 rules_version：规则热更新或人审一键入黑库后，旧缓存自动失效！
    - 限制 max_entries 防止高并发下内存无限增长（适配 4核8G 服务器）
    - 记录 hits / misses 统计，供后续 Prometheus /metrics 直接暴露
    """

    def __init__(self, max_entries: int = 2048, ttl_seconds: float = 300.0) -> None:
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._store: OrderedDict[str, tuple[float, ModerationReport]] = OrderedDict()
        self.hits: int = 0
        self.misses: int = 0

    @staticmethod
    def make_key(
        rules_version: str,
        scene: str,
        force_deep: bool,
        fingerprint: str,
    ) -> str:
        return f"{rules_version}|{scene}|{int(force_deep)}|{fingerprint}"

    def get(self, key: str) -> ModerationReport | None:
        entry = self._store.get(key)
        if entry is None:
            self.misses += 1
            return None

        expires_at, report = entry
        if time.monotonic() > expires_at:
            self._store.pop(key, None)
            self.misses += 1
            return None

        # LRU: 命中后移到末尾（最近使用）
        self._store.move_to_end(key)
        self.hits += 1
        cloned = report.model_copy(deep=True)
        cloned.cache_hit = True
        cloned.stages_executed = ["CACHE"]
        return cloned

    def put(self, key: str, report: ModerationReport) -> None:
        if self.max_entries <= 0 or self.ttl_seconds <= 0:
            return
        expires_at = time.monotonic() + self.ttl_seconds
        self._store[key] = (expires_at, report.model_copy(deep=True))
        self._store.move_to_end(key)
        while len(self._store) > self.max_entries:
            self._store.popitem(last=False)

    def clear(self) -> None:
        self._store.clear()

    @property
    def size(self) -> int:
        return len(self._store)

    @property
    def hit_rate(self) -> float:
        total = self.hits + self.misses
        return round(self.hits / total, 4) if total else 0.0
