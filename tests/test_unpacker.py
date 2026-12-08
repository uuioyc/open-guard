from __future__ import annotations

import base64
import io
import json
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from PIL import Image

from app.core.models import Modality
from app.unpackers import UnpackContext, create_default_engine


class TestUniversalUnpacker(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.engine = create_default_engine()

    async def test_nested_json_with_base64_and_nested_json_string(self) -> None:
        buf = io.BytesIO()
        Image.new("RGB", (32, 24), color=(10, 20, 30)).save(buf, format="PNG")
        b64_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        payload = {
            "text": "加\u200b微\u200c信 ＡＢＣ",
            "inner": json.dumps({"img": b64_uri, "link": "https://example.com/a.mp4"}),
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = await self.engine.ingest(payload, UnpackContext(work_dir=Path(tmp)))
            nodes = root.flatten()

            text_nodes = [n for n in nodes if n.modality == Modality.TEXT]
            img_nodes = [n for n in nodes if n.modality == Modality.IMAGE]
            url_nodes = [n for n in nodes if n.modality == Modality.URL]

            self.assertEqual(len(text_nodes), 1)
            self.assertEqual(text_nodes[0].normalized_text, "加微信 ABC")
            self.assertTrue(text_nodes[0].metadata.get("adversarial_cleaned"))

            self.assertEqual(len(img_nodes), 1)
            self.assertEqual(img_nodes[0].source_path, "$.inner.img")
            self.assertEqual(img_nodes[0].metadata["width"], 32)
            self.assertEqual(img_nodes[0].metadata["height"], 24)

            self.assertEqual(len(url_nodes), 1)
            self.assertEqual(url_nodes[0].metadata["guessed_modality"], "video")

    async def test_animated_gif_and_wav_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gif_path = tmp_path / "anim.gif"
            f1 = Image.new("RGB", (40, 40), color=(255, 0, 0))
            f2 = Image.new("RGB", (40, 40), color=(0, 255, 0))
            f1.save(gif_path, save_all=True, append_images=[f2], duration=100, loop=0)

            wav_path = tmp_path / "clip.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(struct.pack("<" + "h" * 8000, *([0] * 8000)))

            root = await self.engine.ingest(
                {"gif": str(gif_path), "audio": str(wav_path)},
                UnpackContext(work_dir=tmp_path / "work"),
            )
            nodes = root.flatten()

            gif_frames = [n for n in nodes if n.metadata.get("is_extracted_frame")]
            self.assertEqual(len(gif_frames), 2)

            audio_nodes = [n for n in nodes if n.modality == Modality.AUDIO]
            self.assertEqual(len(audio_nodes), 1)
            self.assertEqual(audio_nodes[0].metadata["duration_sec"], 0.5)
            self.assertEqual(audio_nodes[0].metadata["sample_rate"], 16000)

    async def test_plain_text_with_markdown_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img_path = tmp_path / "pic.png"
            Image.new("RGB", (50, 60), color=(0, 0, 255)).save(img_path)

            md = f"你好世界 ![示例]({img_path}) 访问 https://example.org"
            root = await self.engine.ingest(md, UnpackContext(work_dir=tmp_path / "work"))
            nodes = root.flatten()

            self.assertTrue(any(n.modality == Modality.IMAGE and n.metadata["width"] == 50 for n in nodes))
            self.assertTrue(any(n.modality == Modality.URL and n.url == "https://example.org" for n in nodes))


if __name__ == "__main__":
    unittest.main()
