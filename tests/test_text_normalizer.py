from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.core.models import Action
from app.core.pipeline import create_pipeline_from_file
from app.core.text_normalizer import normalize_adversarial_text

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestAdversarialTextNormalizer(unittest.IsolatedAsyncioTestCase):
    def test_symbols_spaces_fullwidth_and_url_preservation(self) -> None:
        raw = "私聊 加 ★ 微 - 信 _ 号，官网 https://example.com/my-page_1.html 谢谢"
        norm = normalize_adversarial_text(raw)
        self.assertIn("私聊加微信号", norm)
        # 确认 URL 中的 - _ . / 完全未被破坏
        self.assertIn("https://example.com/my-page_1.html", norm)

    def test_emoji_homophone_and_circled_digits(self) -> None:
        self.assertEqual(normalize_adversarial_text("私聊 ➕🛰️ ①②③"), "私聊加微信 123")
        self.assertEqual(normalize_adversarial_text("联系 薇★信 ＶＸ：８８８"), "联系微信 VX:888")
        # 英文单词之间的正常空格不受影响
        self.assertEqual(normalize_adversarial_text("hello world test"), "hello world test")

    async def test_pipeline_catches_heavily_obfuscated_phrase_and_emoji_evasion(self) -> None:
        pipeline = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=True)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. 重度插符 + 空格对抗的高危词 -> L0 直接秒杀！
            rep1 = await pipeline.moderate("注意：测 ★ 试 - 高 _ 危 ♥ 词！", work_dir=tmp_path / "w1")
            self.assertEqual(rep1.action, Action.BLOCK)
            self.assertEqual(rep1.stages_executed, ["L0"])

            # 2. Emoji 暗语 "私聊 ➕🛰️ 123" -> 还原为 "私聊加微信 123" -> L0 灰区触发 L2 精判拦截！
            rep2 = await pipeline.moderate("资料免费领，私聊 ➕🛰️ 123", work_dir=tmp_path / "w2")
            self.assertEqual(rep2.action, Action.BLOCK)
            self.assertEqual(rep2.stages_executed, ["L0", "L1", "L2"])


if __name__ == "__main__":
    unittest.main()
