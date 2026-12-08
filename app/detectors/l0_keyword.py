from __future__ import annotations

from app.core.aho_corasick import AhoCorasickMatcher
from app.core.models import Asset, Modality, RiskHit
from app.core.rules import KeywordRule
from app.detectors.base import BaseDetector


class KeywordL0Detector(BaseDetector):
    """
    L0 级工业级词库检测器（AC 自动机 + 双缓冲热重载 + 白名单防误杀）：
    - 扫描复杂度从 O(词数 × 文本长度) 降到 O(文本长度)，万级词库单条耗时 < 1ms
    - reload() 在后台先编译好新的 AC 自动机，再原子替换指针，热更新全程零停顿
    """

    name = "l0_keyword"
    tier = "L0"

    def __init__(
        self,
        rules: list[KeywordRule] | None = None,
        whitelist_phrases: list[str] | None = None,
    ) -> None:
        self._matcher: AhoCorasickMatcher[KeywordRule] = AhoCorasickMatcher()
        self._whitelist_matcher: AhoCorasickMatcher[str] = AhoCorasickMatcher()
        self.reload(rules or [], whitelist_phrases or [])

    @property
    def engine_backend(self) -> str:
        return self._matcher.backend

    def reload(
        self,
        rules: list[KeywordRule],
        whitelist_phrases: list[str] | None = None,
    ) -> None:
        """双缓冲热重载：先完整编译新自动机，再一次性原子替换引用。"""
        new_matcher: AhoCorasickMatcher[KeywordRule] = AhoCorasickMatcher()
        for rule in rules:
            word = rule.word.strip().lower()
            if word:
                new_matcher.add(word, rule)
        new_matcher.build()

        new_whitelist: AhoCorasickMatcher[str] = AhoCorasickMatcher()
        for phrase in whitelist_phrases or []:
            cleaned = phrase.strip().lower()
            if cleaned:
                new_whitelist.add(cleaned, cleaned)
        new_whitelist.build()

        # 原子替换引用，热更新期间线上请求无锁零阻塞
        self._matcher = new_matcher
        self._whitelist_matcher = new_whitelist

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.TEXT and bool(asset.normalized_text or asset.text)

    async def detect(self, asset: Asset) -> list[RiskHit]:
        content = (asset.normalized_text or asset.text or "").lower()

        # 1. 白名单 AC 自动机 O(L) 快速豁免
        if self._whitelist_matcher.search(content):
            return []

        # 2. 敏感词 AC 自动机 O(L) 单趟全量命中
        matched_rules = self._matcher.search(content)
        return [
            RiskHit(
                detector=self.name,
                tier=self.tier,
                asset_id=asset.asset_id,
                source_path=asset.source_path,
                category=rule.category,
                score=rule.score,
                reason=rule.reason or f"命中规则词条: '{rule.word}'",
            )
            for rule in matched_rules
        ]
