from __future__ import annotations

from abc import ABC, abstractmethod

from app.core.models import Action, Asset, RiskHit


class BasePolicy(ABC):
    """
    策略决策插件统一接口：
    检测器只负责客观报告“发现了什么风险标签 + 分数”，
    策略引擎结合【业务场景 + 跨模态组合规律】决定最终处置动作（放行 / 限流 / 人审 / 拦截）。
    """

    name: str = "base_policy"

    @abstractmethod
    def evaluate(
        self,
        asset_tree: Asset,
        hits: list[RiskHit],
        scene: str = "public_feed",
    ) -> tuple[Action, float, str]:
        """返回 (最终处置动作, 综合风险分, 人类可读的决策理由)。"""
