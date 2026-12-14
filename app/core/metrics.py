from __future__ import annotations

from collections import Counter, deque
from typing import Any

from app.core.models import Action, ModerationReport


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, max(0, int(round((len(sorted_values) - 1) * pct))))
    return round(sorted_values[idx], 3)


class ModerationMetrics:
    """
    轻量零依赖 Prometheus 指标采集器（标准 text/plain; version=0.0.4 输出格式）：
    追踪内容安全平台最核心的 5 组生产指标：
    1. 按处置动作（pass / throttle / review / block）分布的审核总量
    2. 漏斗各层（CACHE / L0 / L1 / L2）执行次数与【L2 大模型成本节省率】
    3. 缓存命中数与命中率
    4. 滑窗 P50 / P95 / P99 审核延迟（毫秒）
    5. 网关安全拦截（401 鉴权拒绝 / 429 令牌桶限流）
    """

    def __init__(self, latency_window: int = 1000) -> None:
        self.total_moderations: int = 0
        self.action_counts: Counter[str] = Counter()
        self.stage_counts: Counter[str] = Counter()
        self.l2_skipped_count: int = 0
        self.cache_hits: int = 0
        self.cache_misses: int = 0
        self.auth_rejected: int = 0
        self.rate_limited: int = 0
        self._latencies_ms: deque[float] = deque(maxlen=latency_window)

    def record_moderation(self, report: ModerationReport, latency_ms: float) -> None:
        self.total_moderations += 1
        self.action_counts[report.action.value] += 1
        for stage in report.stages_executed:
            self.stage_counts[stage] += 1

        if report.cache_hit:
            self.cache_hits += 1
        else:
            self.cache_misses += 1

        # 未触发昂贵的 L2 大模型（通过 CACHE 命中或 L0 短路结案）均计为成本节省
        if "L2" not in report.stages_executed:
            self.l2_skipped_count += 1

        self._latencies_ms.append(max(0.0, latency_ms))

    def record_auth_rejected(self) -> None:
        self.auth_rejected += 1

    def record_rate_limited(self) -> None:
        self.rate_limited += 1

    @property
    def l2_saved_ratio(self) -> float:
        return round(self.l2_skipped_count / self.total_moderations, 4) if self.total_moderations else 0.0

    @property
    def cache_hit_ratio(self) -> float:
        total = self.cache_hits + self.cache_misses
        return round(self.cache_hits / total, 4) if total else 0.0

    def snapshot(self) -> dict[str, Any]:
        ordered = sorted(self._latencies_ms)
        return {
            "total_moderations": self.total_moderations,
            "actions": {a.value: self.action_counts.get(a.value, 0) for a in Action},
            "stages": dict(self.stage_counts),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "cache_hit_ratio": self.cache_hit_ratio,
            "l2_saved_ratio": self.l2_saved_ratio,
            "latency_ms": {
                "p50": _percentile(ordered, 0.50),
                "p95": _percentile(ordered, 0.95),
                "p99": _percentile(ordered, 0.99),
            },
            "security": {
                "auth_rejected": self.auth_rejected,
                "rate_limited": self.rate_limited,
            },
        }

    def render_prometheus(self) -> str:
        snap = self.snapshot()
        lines: list[str] = [
            "# HELP openguard_moderations_total Total number of moderation requests processed.",
            "# TYPE openguard_moderations_total counter",
            f"openguard_moderations_total {snap['total_moderations']}",
            "",
            "# HELP openguard_action_total Moderation results grouped by final action.",
            "# TYPE openguard_action_total counter",
        ]
        for action_name, count in snap["actions"].items():
            lines.append(f'openguard_action_total{{action="{action_name}"}} {count}')

        lines.extend(
            [
                "",
                "# HELP openguard_stage_total Funnel stage executions.",
                "# TYPE openguard_stage_total counter",
            ]
        )
        for stage in ("CACHE", "L0", "L1", "L2"):
            lines.append(f'openguard_stage_total{{stage="{stage}"}} {self.stage_counts.get(stage, 0)}')

        lines.extend(
            [
                "",
                "# HELP openguard_l2_saved_ratio Fraction of requests resolved without calling expensive L2 LLM.",
                "# TYPE openguard_l2_saved_ratio gauge",
                f"openguard_l2_saved_ratio {snap['l2_saved_ratio']}",
                "",
                "# HELP openguard_cache_hit_ratio Fraction of requests served directly from SHA-256 cache.",
                "# TYPE openguard_cache_hit_ratio gauge",
                f"openguard_cache_hit_ratio {snap['cache_hit_ratio']}",
                "",
                "# HELP openguard_latency_ms Moderation latency percentiles in milliseconds.",
                "# TYPE openguard_latency_ms gauge",
                f'openguard_latency_ms{{quantile="0.50"}} {snap["latency_ms"]["p50"]}',
                f'openguard_latency_ms{{quantile="0.95"}} {snap["latency_ms"]["p95"]}',
                f'openguard_latency_ms{{quantile="0.99"}} {snap["latency_ms"]["p99"]}',
                "",
                "# HELP openguard_gateway_security_total Gateway security rejections (401/429).",
                "# TYPE openguard_gateway_security_total counter",
                f'openguard_gateway_security_total{{reason="auth_rejected"}} {self.auth_rejected}',
                f'openguard_gateway_security_total{{reason="rate_limited"}} {self.rate_limited}',
                "",
            ]
        )
        return "\n".join(lines)
