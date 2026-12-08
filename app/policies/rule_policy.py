from __future__ import annotations

from app.core.models import Action, Asset, Modality, RiskHit
from app.policies.base import BasePolicy

DEFAULT_SCENE_THRESHOLDS: dict[str, dict[str, float]] = {
    "public_feed": {
        "block": 0.85,
        "review": 0.65,
        "throttle": 0.45,
    },
    "private_chat": {
        "block": 0.95,
        "review": 0.80,
        "throttle": 0.65,
    },
}


class DefaultRulePolicy(BasePolicy):
    """
    融合策略引擎（支持从外部配置加载与热重载场景阈值）：
    1. 取所有子节点里的最高风险分作为基线
    2. 跨模态组合风控：文本命中引流 + 同条内容带图片/外链 -> 自动加权升级
    3. 根据业务场景（public_feed / private_chat）映射最终 Action
    """

    name = "default_rule_policy"

    def __init__(
        self, scene_thresholds: dict[str, dict[str, float]] | None = None
    ) -> None:
        self._scene_thresholds: dict[str, dict[str, float]] = {}
        self.reload(scene_thresholds or DEFAULT_SCENE_THRESHOLDS)

    def reload(self, scene_thresholds: dict[str, dict[str, float]]) -> None:
        self._scene_thresholds = {k: dict(v) for k, v in scene_thresholds.items()}

    def evaluate(
        self,
        asset_tree: Asset,
        hits: list[RiskHit],
        scene: str = "public_feed",
    ) -> tuple[Action, float, str]:
        if not hits:
            return Action.PASS, 0.0, "未命中任何风险规则，安全放行"

        max_score = max(h.score for h in hits)
        reasons: list[str] = []

        # 跨模态组合加权检查
        all_nodes = asset_tree.flatten()
        has_ads_text = any(h.category == "ads_contact" for h in hits)
        has_image_or_url = any(
            n.modality in {Modality.IMAGE, Modality.URL} for n in all_nodes
        )
        if has_ads_text and has_image_or_url and max_score < 0.85:
            max_score = min(1.0, round(max_score + 0.15, 2))
            reasons.append("触发跨模态组合加权(引流文案+配图/外链 +0.15)")

        fallback = self._scene_thresholds.get("public_feed", DEFAULT_SCENE_THRESHOLDS["public_feed"])
        thresholds = self._scene_thresholds.get(scene, fallback)
        top_hit = max(hits, key=lambda h: h.score)
        reasons.insert(0, f"最高风险来自 [{top_hit.source_path}] {top_hit.reason}")

        if max_score >= thresholds["block"]:
            action = Action.BLOCK
        elif max_score >= thresholds["review"]:
            action = Action.REVIEW
        elif max_score >= thresholds["throttle"]:
            action = Action.THROTTLE
        else:
            action = Action.PASS

        return action, round(max_score, 2), "；".join(reasons)
