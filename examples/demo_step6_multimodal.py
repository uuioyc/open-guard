from __future__ import annotations

import asyncio
import struct
import sys
import tempfile
import wave
from pathlib import Path

from PIL import Image, ImageDraw

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.models import compute_file_sha256
from app.core.perceptual_hash import compute_file_dhash
from app.core.pipeline import create_pipeline_from_rules
from app.core.rules import load_rules_file
from app.unpackers import create_default_engine


def create_textured_image(path: Path) -> None:
    """画一张带几何纹理的示例图（纯色图无梯度，真实图/二维码都有明显亮度纹理）。"""
    img = Image.new("RGB", (300, 200), color=(245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 140, 180], fill=(30, 80, 200))
    draw.ellipse([160, 40, 280, 160], fill=(220, 50, 60))
    draw.line([0, 0, 300, 200], fill=(20, 20, 20), width=8)
    img.save(path, format="PNG")


def create_dummy_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<" + "h" * 8000, *([0] * 8000)))


async def main() -> None:
    rules = load_rules_file(ROOT_DIR / "configs" / "rules.example.json")

    with tempfile.TemporaryDirectory(prefix="openguard_step6_") as tmp:
        tmp_path = Path(tmp)

        # 1. 原违规图 vs 被黑产“缩放 + JPG低质量压缩”后的变体图
        origin_bad = tmp_path / "origin_bad.png"
        evaded_bad = tmp_path / "evaded_bad.jpg"
        create_textured_image(origin_bad)
        with Image.open(origin_bad) as im:
            im.resize((210, 140)).save(evaded_bad, format="JPEG", quality=45)

        print("原图 SHA-256:", compute_file_sha256(str(origin_bad))[:16])
        print("改图 SHA-256:", compute_file_sha256(str(evaded_bad))[:16], "(SHA-256 彻底变了!)")
        origin_dhash = compute_file_dhash(str(origin_bad))
        print("原图 dHash  :", origin_dhash)
        print("改图 dHash  :", compute_file_dhash(str(evaded_bad)), "(感知指纹高度一致!)\n")

        # 把原图 dHash 录入黑库
        rules.blacklisted_image_dhashes[origin_dhash] = "历史违规海报原图"

        # 构造带 OCR / ASR 回调的拆包引擎（装好 pip install -e '.[ai]' 后留空即可自动用 RapidOCR / Whisper）
        ocr_img = tmp_path / "poster_with_text.png"
        Image.new("RGB", (200, 120), color=(255, 255, 255)).save(ocr_img)
        voice_wav = tmp_path / "voice.wav"
        create_dummy_wav(voice_wav)

        engine = create_default_engine(
            ocr_fn=lambda p: "限时领取 测\u200b试高危词" if "poster_with_text" in p else "",
            asr_fn=lambda _p: "大家好，详细资料请私聊加微信 VX:123",
        )
        pipeline = create_pipeline_from_rules(rules, use_mock_l2=True, unpacker_engine=engine)

        # 场景 A：黑产改尺寸+重压缩绕过 SHA-256 -> 被 dHash 感知哈希秒杀！
        r_a = await pipeline.moderate({"title": "正常标题", "img": str(evaded_bad)}, tmp_path / "wa")
        print("=== 场景 A：缩放 + 压缩改图绕过测试 ===")
        print(f"结果: {r_a.action.value.upper()} ({r_a.risk_score}) | 经过层: {r_a.stages_executed}")
        print(f"理由: {r_a.summary}\n")

        # 场景 B：图里印着违禁字 -> OCR 自动拆成 #ocr 文本 -> 自动去零宽字 -> L0 拦截！
        r_b = await pipeline.moderate({"title": "普通配图", "poster": str(ocr_img)}, tmp_path / "wb")
        print("=== 场景 B：图片藏字 OCR 自动接力审核 ===")
        print(f"结果: {r_b.action.value.upper()} ({r_b.risk_score}) | 精准定位: {r_b.hits[0].source_path}")
        print(f"理由: {r_b.summary}\n")

        # 场景 C：语音里藏导流暗语 -> ASR 自动转成 #asr 文本 -> 自动走 L0 -> L2 精判！
        r_c = await pipeline.moderate({"title": "语音分享", "voice": str(voice_wav)}, tmp_path / "wc")
        print("=== 场景 C：语音暗语 ASR 自动接力审核 ===")
        print(f"结果: {r_c.action.value.upper()} ({r_c.risk_score}) | 经过层: {r_c.stages_executed}")
        print(f"精准定位: {r_c.hits[-1].source_path} -> {r_c.summary}")


if __name__ == "__main__":
    asyncio.run(main())
