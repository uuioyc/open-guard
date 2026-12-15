from __future__ import annotations

import struct
import tempfile
import unittest
import wave
from pathlib import Path

from PIL import Image, ImageDraw

from app.core.models import Action, Asset, Modality, compute_file_sha256
from app.core.perceptual_hash import compute_file_dhash, hamming_distance
from app.core.pipeline import create_pipeline_from_rules
from app.core.rules import load_rules_file
from app.detectors.l2_llm import OpenAICompatL2Detector, parse_llm_json
from app.unpackers import create_default_engine

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


def _make_textured_png(path: Path) -> None:
    img = Image.new("RGB", (240, 160), color=(240, 240, 240))
    draw = ImageDraw.Draw(img)
    draw.rectangle([15, 15, 110, 145], fill=(20, 90, 210))
    draw.ellipse([130, 30, 225, 130], fill=(210, 40, 50))
    img.save(path, format="PNG")


class TestMultimodalAI(unittest.IsolatedAsyncioTestCase):
    async def test_dhash_catches_resized_and_recompressed_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            orig = tmp_path / "orig.png"
            reencoded = tmp_path / "reencoded.jpg"
            _make_textured_png(orig)
            with Image.open(orig) as im:
                im.resize((160, 106)).save(reencoded, format="JPEG", quality=40)

            # 确认 SHA-256 确实被绕过了，但感知哈希汉明距离极小
            self.assertNotEqual(compute_file_sha256(str(orig)), compute_file_sha256(str(reencoded)))
            d1 = compute_file_dhash(str(orig))
            d2 = compute_file_dhash(str(reencoded))
            self.assertLessEqual(hamming_distance(d1, d2), 4)

            rules = load_rules_file(RULES_EXAMPLE_PATH)
            rules.blacklisted_image_dhashes[d1] = "测试黑图"
            pipeline = create_pipeline_from_rules(rules, use_mock_l2=False)

            report = await pipeline.moderate({"pic": str(reencoded)}, work_dir=tmp_path / "w")
            self.assertEqual(report.action, Action.BLOCK)
            self.assertEqual(report.hits[0].category, "similar_blacklisted_image")
            self.assertEqual(report.hits[0].source_path, "$.pic")

    async def test_ocr_and_asr_unpackers_chain_into_text_moderation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            poster = tmp_path / "poster.png"
            Image.new("RGB", (100, 100), color=(255, 255, 255)).save(poster)

            voice = tmp_path / "clip.wav"
            with wave.open(str(voice), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(struct.pack("<" + "h" * 4000, *([0] * 4000)))

            engine = create_default_engine(
                ocr_fn=lambda _p: "隐藏文字 测\u200b试高危词",
                asr_fn=lambda _p: "详细教程请私聊加微信 VX:123",
            )
            rules = load_rules_file(RULES_EXAMPLE_PATH)
            pipeline = create_pipeline_from_rules(rules, use_mock_l2=True, unpacker_engine=engine)

            # 1. OCR 接力触发 L0 拦截，并保留精准门牌号 $.poster#ocr
            rep_ocr = await pipeline.moderate({"poster": str(poster)}, work_dir=tmp_path / "w1")
            self.assertEqual(rep_ocr.action, Action.BLOCK)
            self.assertEqual(rep_ocr.hits[0].source_path, "$.poster#ocr")

            # 2. ASR 接力触发 L0 -> L2 语义拦截，保留门牌号 $.voice#asr
            rep_asr = await pipeline.moderate({"voice": str(voice)}, work_dir=tmp_path / "w2")
            self.assertEqual(rep_asr.action, Action.BLOCK)
            self.assertEqual(rep_asr.stages_executed, ["L0", "L1", "L2"])
            self.assertTrue(any(h.source_path == "$.voice#asr" for h in rep_asr.hits))

    def test_vlm_message_builder_and_json_fence_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "large.png"
            Image.new("RGB", (2400, 1200), color=(10, 120, 200)).save(img_path)

            detector = OpenAICompatL2Detector(api_key="test-key", max_image_side=512)
            asset = Asset(modality=Modality.IMAGE, source_path="$.img", file_path=str(img_path))
            self.assertTrue(detector.can_handle(asset))

            msgs = detector.build_messages(asset)
            self.assertEqual(msgs[1]["role"], "user")
            self.assertEqual(msgs[1]["content"][1]["type"], "image_url")
            self.assertTrue(
                msgs[1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
            )

            parsed = parse_llm_json('```json\n{"is_violation": true, "score": 0.91}\n```')
            self.assertTrue(parsed["is_violation"])
            self.assertEqual(parsed["score"], 0.91)

            # 验证全模态 L2 也支持 AUDIO input_audio 编码（如百炼 qwen3.8-omni-flash）
            wav_path = Path(tmp) / "voice.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(struct.pack("<" + "h" * 1600, *([0] * 1600)))
            audio_asset = Asset(modality=Modality.AUDIO, source_path="$.voice", file_path=str(wav_path))
            self.assertTrue(detector.can_handle(audio_asset))
            a_msgs = detector.build_messages(audio_asset)
            self.assertEqual(a_msgs[1]["content"][0]["type"], "input_audio")
            self.assertEqual(a_msgs[1]["content"][0]["input_audio"]["format"], "wav")
            self.assertTrue(
                a_msgs[1]["content"][0]["input_audio"]["data"].startswith("data:audio/wav;base64,")
            )


if __name__ == "__main__":
    unittest.main()
