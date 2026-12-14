from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from app.core.models import Action, Asset, Modality
from app.core.pipeline import create_pipeline_from_file, create_pipeline_from_rules
from app.core.rules import RulesConfig, load_rules_file
from app.detectors import ImageQrL1Detector, TextRiskL1Detector

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


def _draw_synthetic_qr_image(path: Path) -> None:
    """绘制标准 1:1:3:1:1 二维码定位角图样（用于无 OpenCV 环境的纯 Pillow 检测验证）。"""
    im = Image.new("RGB", (240, 240), color=(255, 255, 255))
    d = ImageDraw.Draw(im)

    def _finder(x0: int, y0: int, cell: int = 8) -> None:
        # 7x7 外框黑 -> 5x5 白 -> 3x3 黑（横纵均为 1:1:3:1:1 比例）
        d.rectangle([x0, y0, x0 + 7 * cell - 1, y0 + 7 * cell - 1], fill=(0, 0, 0))
        d.rectangle([x0 + cell, y0 + cell, x0 + 6 * cell - 1, y0 + 6 * cell - 1], fill=(255, 255, 255))
        d.rectangle([x0 + 2 * cell, y0 + 2 * cell, x0 + 5 * cell - 1, y0 + 5 * cell - 1], fill=(0, 0, 0))

    _finder(20, 20)
    _finder(164, 20)
    _finder(20, 164)
    im.save(path)


class TestL1Detectors(unittest.IsolatedAsyncioTestCase):
    async def test_l1_text_classifier_catches_unseen_scam_and_short_circuits_l2(self) -> None:
        """L0 词库里没有的新型刷单/微信号引流话术，由 L1 直接实锤短路拦截，不花钱调 L2。"""
        pipeline = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=True)
        with tempfile.TemporaryDirectory() as tmp:
            rep = await pipeline.moderate(
                "点赞兼职日结高额返利，加微信号 vip889966 领取内部名额",
                work_dir=Path(tmp),
            )
            self.assertEqual(rep.action, Action.BLOCK)
            self.assertEqual(rep.stages_executed, ["L0", "L1"])
            self.assertTrue(any(h.tier == "L1" and h.detector == "l1_text_classifier" for h in rep.hits))

    async def test_l1_text_classifier_escalates_gray_lure_and_suppresses_antifraud(self) -> None:
        pipeline = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=True)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. 单独一条模糊导流诱导（L0 没命中）-> L1 推入灰区触发 L2
            rep_gray = await pipeline.moderate("完整版资源私聊领取，看主页简介", work_dir=tmp_path / "g")
            self.assertEqual(rep_gray.stages_executed, ["L0", "L1", "L2"])
            self.assertTrue(any(h.tier == "L1" for h in rep_gray.hits))

            # 2. 反诈科普哪怕提到了高收益/兼职/手机号案例，也被负权抑制防误杀
            rep_safe = await pipeline.moderate(
                "警方提示反诈提醒：切勿轻信点赞兼职日结与陌生人微信 abc12345 骗局，不要泄露验证码",
                work_dir=tmp_path / "s",
            )
            self.assertEqual(rep_safe.action, Action.PASS)
            self.assertEqual(rep_safe.hits, [])

    async def test_l1_qr_detector_external_vs_gray_and_pillow_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            qr_img = tmp_path / "qr.png"
            plain_img = tmp_path / "plain.png"
            _draw_synthetic_qr_image(qr_img)
            Image.new("RGB", (200, 200), color=(135, 206, 235)).save(plain_img)

            # 1. 注入外部解码：站外微信协议二维码 -> 0.92 直接拦截
            det_ext = ImageQrL1Detector(
                blocked_domains=["bad.example.test"],
                qr_fn=lambda _p: "weixin://dl/business/?t=abc123",
            )
            hits_ext = await det_ext.detect(
                Asset(modality=Modality.IMAGE, source_path="$.poster", file_path=str(qr_img))
            )
            self.assertEqual(len(hits_ext), 1)
            self.assertGreaterEqual(hits_ext[0].score, 0.90)
            self.assertEqual(hits_ext[0].category, "l1_qr_external_lure")

            # 2. 普通网址二维码 -> 推入灰区（0.68），交由 L2 看图复判防误杀
            det_gray = ImageQrL1Detector(
                blocked_domains=["bad.example.test"],
                qr_fn=lambda _p: "https://museum.example.org/ticket",
            )
            hits_gray = await det_gray.detect(
                Asset(modality=Modality.IMAGE, source_path="$.ticket", file_path=str(qr_img))
            )
            self.assertEqual(len(hits_gray), 1)
            self.assertTrue(0.40 <= hits_gray[0].score < 0.90)

            # 3. 纯 Pillow 1:1:3:1:1 定位符检测回退：能抓出合成 QR 图，且不误报纯风景图
            det_pillow = ImageQrL1Detector()
            det_pillow._cv2_checked = True
            det_pillow._cv2_detector = (None, None)
            hits_qr = await det_pillow.detect(
                Asset(modality=Modality.IMAGE, source_path="$.raw_qr", file_path=str(qr_img))
            )
            hits_plain = await det_pillow.detect(
                Asset(modality=Modality.IMAGE, source_path="$.plain", file_path=str(plain_img))
            )
            self.assertEqual(len(hits_qr), 1)
            self.assertEqual(hits_qr[0].category, "l1_qr_code_gray")
            self.assertEqual(hits_plain, [])

    async def test_pipeline_ablation_flag_enable_l1_false(self) -> None:
        rules = load_rules_file(RULES_EXAMPLE_PATH)
        p_no_l1 = create_pipeline_from_rules(rules, use_mock_l2=True, enable_l1=False)
        with tempfile.TemporaryDirectory() as tmp:
            rep = await p_no_l1.moderate("保本高收益稳赚不赔，内部消息带单请加 QQ: 987654321", work_dir=Path(tmp))
            self.assertEqual(rep.stages_executed, ["L0"])
            self.assertEqual(rep.action, Action.PASS)


if __name__ == "__main__":
    unittest.main()
