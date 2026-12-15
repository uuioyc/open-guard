from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from app.core.cache import ModerationResultCache, compute_payload_fingerprint
from app.core.cleanup import safe_remove_work_dir
from app.core.metrics import ModerationMetrics
from app.core.models import Asset, ModerationReport, RiskHit
from app.core.rules import RulesConfig, load_rules_file
from app.detectors import (
    BaseDetector,
    HashBlacklistL0Detector,
    ImageQrL1Detector,
    KeywordL0Detector,
    MockL2Detector,
    OpenAICompatL2Detector,
    TextRiskL1Detector,
    UrlDomainL0Detector,
)
from app.policies import BasePolicy, DefaultRulePolicy
from app.unpackers import UnpackContext, UnpackerEngine, create_default_engine


class ModerationPipeline:
    """
    核心审核总流水线（串联 拆包 -> 漏斗分级检测 -> 融合策略决策）：
    支持 reload_rules(new_rules) 运行时热更新词库、黑库与场景阈值，无需重启服务。
    """

    def __init__(
        self,
        unpacker_engine: UnpackerEngine,
        detectors: list[BaseDetector],
        policy: BasePolicy,
        short_circuit_score: float = 0.90,
        gray_low_score: float = 0.40,
        result_cache: ModerationResultCache | None = None,
        metrics: ModerationMetrics | None = None,
    ) -> None:
        self.unpacker_engine = unpacker_engine
        self.detectors = detectors
        self.policy = policy
        self.short_circuit_score = short_circuit_score
        self.gray_low_score = gray_low_score
        self.rules_version: str = "init"
        self.current_rules: RulesConfig = RulesConfig()
        self.result_cache: ModerationResultCache | None = (
            result_cache if result_cache is not None else ModerationResultCache()
        )
        self.metrics: ModerationMetrics = metrics or ModerationMetrics()

    def reload_rules(self, rules: RulesConfig) -> None:
        """全链路热重载规则配置（以后接上配置中心/Kafka 广播时直接调用此方法）。"""
        for detector in self.detectors:
            if isinstance(detector, KeywordL0Detector):
                detector.reload(rules.keywords, rules.whitelist_phrases)
            elif isinstance(detector, HashBlacklistL0Detector):
                detector.reload(
                    rules.blacklisted_hashes,
                    rules.blacklisted_image_dhashes,
                    rules.dhash_max_distance,
                )
            elif isinstance(detector, UrlDomainL0Detector):
                detector.reload(rules.blocked_domains)
            elif isinstance(detector, TextRiskL1Detector):
                detector.reload(rules.whitelist_phrases)
            elif isinstance(detector, ImageQrL1Detector):
                detector.reload(rules.blocked_domains)

        if isinstance(self.policy, DefaultRulePolicy):
            self.policy.reload(rules.scene_thresholds)

        self.current_rules = rules.model_copy(deep=True)
        self.rules_version = rules.version
        # 规则一变立刻清理旧缓存，释放内存并杜绝过期结论
        if self.result_cache is not None:
            self.result_cache.clear()

    async def moderate(
        self,
        payload: Any,
        work_dir: Path,
        scene: str = "public_feed",
        force_deep: bool = False,
        cleanup_work_dir: bool = False,
        cleanup_base_dir: Path | None = None,
    ) -> ModerationReport:
        t0 = time.perf_counter()

        try:
            # 0. 先查 SHA-256 幂等结果缓存（热点重复投稿 1ms 直出，省掉全部拆包与模型算力！）
            cache_key: str | None = None
            if self.result_cache is not None:
                fp = await asyncio.to_thread(compute_payload_fingerprint, payload)
                if fp is not None:
                    cache_key = self.result_cache.make_key(
                        self.rules_version, scene, force_deep, fp
                    )
                    cached = self.result_cache.get(cache_key)
                    if cached is not None:
                        self.metrics.record_moderation(cached, (time.perf_counter() - t0) * 1000)
                        return cached

            # 1. 全模态递归拆包成资产树
            ctx = UnpackContext(work_dir=work_dir)
            asset_tree = await self.unpacker_engine.ingest(payload, ctx)

            # 2. 拍平整棵树供各层检测器并发扫描
            all_assets = asset_tree.flatten()

            hits: list[RiskHit] = []
            stages_executed: list[str] = []

            # 3. 漏斗第一关：L0 极速拦截层
            l0_detectors = [d for d in self.detectors if d.tier == "L0"]
            if l0_detectors:
                stages_executed.append("L0")
                hits.extend(await self._run_tier_concurrently(all_assets, l0_detectors))

            max_score = max((h.score for h in hits), default=0.0)

            # 4. L0 没触发短路时，继续走 L1（如果有注册）
            if max_score < self.short_circuit_score:
                l1_detectors = [d for d in self.detectors if d.tier == "L1"]
                if l1_detectors:
                    stages_executed.append("L1")
                    hits.extend(await self._run_tier_concurrently(all_assets, l1_detectors))
                    max_score = max((h.score for h in hits), default=0.0)

            # 5. 只有落在灰区，或者业务强制深审（如流量阶梯回捞）时，才触发 L2 大模型
            in_gray_zone = self.gray_low_score <= max_score < self.short_circuit_score
            l2_detectors = [d for d in self.detectors if d.tier == "L2"]
            if l2_detectors and (in_gray_zone or force_deep) and max_score < self.short_circuit_score:
                stages_executed.append("L2")
                hits.extend(await self._run_tier_concurrently(all_assets, l2_detectors))

            # 6. 跨模态融合策略决策
            action, final_score, summary = self.policy.evaluate(asset_tree, hits, scene=scene)

            report = ModerationReport(
                action=action,
                risk_score=final_score,
                scene=scene,
                summary=summary,
                stages_executed=stages_executed,
                hits=hits,
                asset_tree=asset_tree,
            )
            if self.result_cache is not None and cache_key is not None:
                self.result_cache.put(cache_key, report)
            self.metrics.record_moderation(report, (time.perf_counter() - t0) * 1000)
            return report
        finally:
            if cleanup_work_dir:
                await asyncio.to_thread(safe_remove_work_dir, work_dir, cleanup_base_dir)

    @staticmethod
    async def _run_tier_concurrently(
        assets: list[Asset], detectors: list[BaseDetector]
    ) -> list[RiskHit]:
        """用 asyncio.gather 把同一层的所有 (资产 × 检测器) 组合并发跑完。"""
        tasks = [
            detector.detect(asset)
            for asset in assets
            for detector in detectors
            if detector.can_handle(asset)
        ]
        if not tasks:
            return []
        nested_results = await asyncio.gather(*tasks)
        return [hit for group in nested_results for hit in group]


def create_pipeline_from_rules(
    rules: RulesConfig,
    use_mock_l2: bool = True,
    unpacker_engine: UnpackerEngine | None = None,
    enable_l1: bool = True,
) -> ModerationPipeline:
    """从外部 RulesConfig 组装审核流水线（代码本身零敏感词硬编码）。"""
    detectors: list[BaseDetector] = [
        KeywordL0Detector(rules.keywords, rules.whitelist_phrases),
        HashBlacklistL0Detector(
            blacklisted_hashes=rules.blacklisted_hashes,
            blacklisted_image_dhashes=rules.blacklisted_image_dhashes,
            dhash_max_distance=rules.dhash_max_distance,
        ),
        UrlDomainL0Detector(rules.blocked_domains),
    ]
    if enable_l1:
        detectors.extend(
            [
                TextRiskL1Detector(whitelist_phrases=rules.whitelist_phrases),
                ImageQrL1Detector(blocked_domains=rules.blocked_domains),
            ]
        )
    if use_mock_l2:
        detectors.append(MockL2Detector())
    else:
        detectors.append(OpenAICompatL2Detector())

    pipeline = ModerationPipeline(
        unpacker_engine=unpacker_engine or create_default_engine(),
        detectors=detectors,
        policy=DefaultRulePolicy(rules.scene_thresholds),
    )
    pipeline.current_rules = rules.model_copy(deep=True)
    pipeline.rules_version = rules.version
    return pipeline


def create_pipeline_from_file(
    rules_path: Path | str,
    use_mock_l2: bool = True,
    enable_l1: bool = True,
    unpacker_engine: UnpackerEngine | None = None,
) -> ModerationPipeline:
    """快捷入口：直接读取外部 JSON/YAML 规则文件并组装流水线。"""
    return create_pipeline_from_rules(
        load_rules_file(rules_path),
        use_mock_l2=use_mock_l2,
        enable_l1=enable_l1,
        unpacker_engine=unpacker_engine,
    )
