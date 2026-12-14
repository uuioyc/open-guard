from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from app.core.cache import ModerationResultCache
from app.core.models import Action, Asset, Modality, ModerationReport
from app.core.pipeline import create_pipeline_from_rules
from app.core.rules import KeywordRule, RulesConfig


class TestModerationResultCache(unittest.IsolatedAsyncioTestCase):
    async def test_identical_payload_hits_cache_and_reloads_invalidate(self) -> None:
        rules = RulesConfig(version="cache-v1")
        pipeline = create_pipeline_from_rules(rules, use_mock_l2=False)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. 第一次审 JSON（字段顺序 a, b）-> 缓存未命中
            r1 = await pipeline.moderate({"a": "热点新词XYZ", "b": 1}, work_dir=tmp_path / "w1")
            self.assertFalse(r1.cache_hit)
            self.assertEqual(r1.action, Action.PASS)
            self.assertEqual(r1.stages_executed, ["L0", "L1"])

            # 2. 第二次审内容相同但字段顺序不同（b, a）-> 命中 SHA-256 缓存，零算力直出！
            r2 = await pipeline.moderate({"b": 1, "a": "热点新词XYZ"}, work_dir=tmp_path / "w2")
            self.assertTrue(r2.cache_hit)
            self.assertEqual(r2.stages_executed, ["CACHE"])
            self.assertEqual(r2.action, Action.PASS)
            self.assertEqual(pipeline.result_cache.hits, 1)

            # 3. 切换场景（private_chat）不应误命中 public_feed 的缓存
            r3 = await pipeline.moderate(
                {"a": "热点新词XYZ", "b": 1}, work_dir=tmp_path / "w3", scene="private_chat"
            )
            self.assertFalse(r3.cache_hit)

            # 4. 规则热更新加入“热点新词XYZ” -> 自动清缓存，绝不返回过期的 PASS！
            new_rules = RulesConfig(
                version="cache-v2",
                keywords=[KeywordRule(word="热点新词XYZ", category="hotfix", score=0.98)],
            )
            pipeline.reload_rules(new_rules)
            r4 = await pipeline.moderate({"a": "热点新词XYZ", "b": 1}, work_dir=tmp_path / "w4")
            self.assertFalse(r4.cache_hit)
            self.assertEqual(r4.action, Action.BLOCK)

    def test_lru_eviction_and_ttl_expiration(self) -> None:
        cache = ModerationResultCache(max_entries=2, ttl_seconds=0.08)
        dummy_report = ModerationReport(
            action=Action.PASS,
            risk_score=0.0,
            summary="ok",
            stages_executed=["L0"],
            asset_tree=Asset(modality=Modality.TEXT, text="x"),
        )
        cache.put("k1", dummy_report)
        cache.put("k2", dummy_report)
        # 访问 k1 使其成为最近使用，再插入 k3 应淘汰最久未用的 k2
        self.assertIsNotNone(cache.get("k1"))
        cache.put("k3", dummy_report)
        self.assertIsNone(cache.get("k2"))
        self.assertIsNotNone(cache.get("k1"))
        self.assertIsNotNone(cache.get("k3"))

        # 等待 TTL 过期后应全部失效
        time.sleep(0.1)
        self.assertIsNone(cache.get("k1"))
        self.assertIsNone(cache.get("k3"))


if __name__ == "__main__":
    unittest.main()
