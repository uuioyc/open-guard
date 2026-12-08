from __future__ import annotations

import asyncio
import base64
import io
import json
import struct
import sys
import tempfile
import wave
from pathlib import Path

from PIL import Image

# 让脚本直接运行 `python examples/demo_step1.py` 时能找到 app 包
ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.unpackers import UnpackContext, create_default_engine


def make_sample_assets(sample_dir: Path) -> dict[str, str]:
    """动态生成一组轻量本地样本文件（静态图、动图 GIF、WAV 音频、Base64 图）。"""
    sample_dir.mkdir(parents=True, exist_ok=True)

    # 1. 静态 PNG 图片
    png_path = sample_dir / "cover.png"
    Image.new("RGB", (320, 180), color=(40, 120, 220)).save(png_path, format="PNG")

    # 2. 两帧动图 GIF（验证自动拆帧）
    gif_path = sample_dir / "meme.gif"
    frame1 = Image.new("RGB", (120, 120), color=(255, 80, 80))
    frame2 = Image.new("RGB", (120, 120), color=(80, 200, 120))
    frame1.save(gif_path, save_all=True, append_images=[frame2], duration=200, loop=0)

    # 3. 1 秒 16kHz 单声道 WAV 音频
    wav_path = sample_dir / "voice.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<" + "h" * 16000, *([0] * 16000)))

    # 4. 内嵌在 JSON 里的 Base64 Data URI 图片
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(250, 200, 50)).save(buf, format="PNG")
    b64_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    return {
        "png": str(png_path),
        "gif": str(gif_path),
        "wav": str(wav_path),
        "b64_uri": b64_uri,
    }


async def main() -> None:
    engine = create_default_engine()

    with tempfile.TemporaryDirectory(prefix="openguard_demo_") as tmp:
        tmp_path = Path(tmp)
        samples = make_sample_assets(tmp_path / "samples")
        work_dir = tmp_path / "work"

        # 场景 A：复杂嵌套 JSON（包含对抗文本、JSON 套 JSON 字符串、Base64 图片、动图、音频、外链）
        nested_payload = {
            "post_id": "p_10086",
            "title": "新品上架，私聊加\u200b微\u200c信 ＶＸ：１２３４５",
            "extra_json_str": json.dumps(
                {
                    "caption": "看图详情 https://example.com/promo",
                    "inline_qr": samples["b64_uri"],
                },
                ensure_ascii=False,
            ),
            "attachments": [
                {"type": "cover", "path": samples["png"]},
                {"type": "gif", "path": samples["gif"]},
                {"type": "voice", "path": samples["wav"]},
                {"type": "remote_video", "url": "https://cdn.example.com/clip.mp4"},
            ],
        }

        print("=== 场景 A：复杂嵌套 JSON 自动递归拆包 ===")
        tree_a = await engine.ingest(nested_payload, UnpackContext(work_dir=work_dir / "case_a"))
        print(tree_a.format_tree())
        print(f"-> 共拆出 {len(tree_a.flatten())} 个标准资产节点\n")

        # 场景 B：一段混杂对抗字符和 Markdown 图片的纯文本
        raw_markdown = (
            "这是一段普通纯文本，里面偷偷夹了零宽字：领\u200b取\u200d福\u200b利！\n"
            f"配图在这里：![活动图]({samples['png']})\n"
            "官网地址：https://example.org/help"
        )

        print("=== 场景 B：纯文本 / Markdown 自动归一化与资产提取 ===")
        tree_b = await engine.ingest(raw_markdown, UnpackContext(work_dir=work_dir / "case_b"))
        print(tree_b.format_tree())
        print(f"-> 共拆出 {len(tree_b.flatten())} 个标准资产节点")


if __name__ == "__main__":
    asyncio.run(main())
