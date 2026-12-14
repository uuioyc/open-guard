from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.core.models import Action, compute_file_sha256
from app.core.pipeline import create_pipeline_from_file, create_pipeline_from_rules
from app.core.rules import KeywordRule, RulesConfig, load_rules_file

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestModerationPipeline(unittest.IsolatedAsyncioTestCase):
    async def test_safe_content_skips_l2(self) -> None:
        pipeline = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=True)
        with tempfile.TemporaryDirectory() as tmp:
            report = await pipeline.moderate({"title": "正常分享日常"}, work_dir=Path(tmp))
            self.assertEqual(report.action, Action.PASS)
            self.assertEqual(report.stages_executed, ["L0", "L1"])

    async def test_high_risk_short_circuits_at_l0(self) -> None:
        pipeline = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=True)
        with tempfile.TemporaryDirectory() as tmp:
            report = await pipeline.moderate("测\u200b试高危词", work_dir=Path(tmp))
            self.assertEqual(report.action, Action.BLOCK)
            self.assertEqual(report.stages_executed, ["L0"])
            self.assertEqual(report.hits[0].source_path, "$")

    async def test_whitelist_prevents_false_positive(self) -> None:
        pipeline = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=True)
        with tempfile.TemporaryDirectory() as tmp:
            report = await pipeline.moderate(
                "官方反诈提醒：谨防测试高危词骗局", work_dir=Path(tmp)
            )
            self.assertEqual(report.action, Action.PASS)
            self.assertEqual(report.hits, [])

    async def test_gray_zone_escalates_to_l2_and_respects_scene(self) -> None:
        pipeline = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=True)
        payload = {"title": "私聊加微信 VX:123"}
        with tempfile.TemporaryDirectory() as tmp:
            pub = await pipeline.moderate(payload, work_dir=Path(tmp), scene="public_feed")
            prv = await pipeline.moderate(payload, work_dir=Path(tmp), scene="private_chat")

            self.assertEqual(pub.stages_executed, ["L0", "L1", "L2"])
            self.assertEqual(pub.action, Action.BLOCK)
            self.assertEqual(prv.action, Action.REVIEW)

    async def test_hot_reload_rules_without_restart(self) -> None:
        rules = load_rules_file(RULES_EXAMPLE_PATH)
        pipeline = create_pipeline_from_rules(rules, use_mock_l2=False)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            before = await pipeline.moderate("新变体暗号999", work_dir=tmp_path / "before")
            self.assertEqual(before.action, Action.PASS)

            new_rules = rules.model_copy(deep=True)
            new_rules.version = "hotfix-2"
            new_rules.keywords.append(
                KeywordRule(word="新变体暗号999", category="emergency", score=0.95)
            )
            pipeline.reload_rules(new_rules)

            after = await pipeline.moderate("新变体暗号999", work_dir=tmp_path / "after")
            self.assertEqual(after.action, Action.BLOCK)
            self.assertEqual(pipeline.rules_version, "hotfix-2")

    async def test_cross_modal_boost_and_image_hash_blacklist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            normal_img = tmp_path / "normal.png"
            bad_img = tmp_path / "bad.png"
            Image.new("RGB", (60, 60), color=(0, 128, 255)).save(normal_img)
            Image.new("RGB", (60, 60), color=(255, 0, 0)).save(bad_img)

            # 1. 跨模态组合加权
            p_no_l2 = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=False)
            only_text = await p_no_l2.moderate({"title": "看主页"}, work_dir=tmp_path / "w1")
            text_plus_img = await p_no_l2.moderate(
                {"title": "看主页", "img": str(normal_img)}, work_dir=tmp_path / "w2"
            )
            self.assertEqual(only_text.action, Action.THROTTLE)
            self.assertEqual(text_plus_img.action, Action.REVIEW)

            # 2. 图片指纹黑库在 L0 直接拦截
            bad_hash = compute_file_sha256(str(bad_img))
            rules = RulesConfig(blacklisted_hashes={bad_hash: "违规图"})
            p_hash = create_pipeline_from_rules(rules, use_mock_l2=True)
            rep = await p_hash.moderate(
                {"title": "普通文案", "pics": [str(bad_img)]}, work_dir=tmp_path / "w3"
            )
            self.assertEqual(rep.action, Action.BLOCK)
            self.assertEqual(rep.stages_executed, ["L0"])
            self.assertEqual(rep.hits[0].source_path, "$.pics[0]")


if __name__ == "__main__":
    unittest.main()
