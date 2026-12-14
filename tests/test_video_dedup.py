from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from app.unpackers.video_unpacker import deduplicate_frames_by_dhash


def _draw_scene_a(path: Path, quality: int = 90) -> None:
    img = Image.new("RGB", (240, 160), color=(245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([15, 20, 110, 140], fill=(25, 85, 210))
    draw.line([0, 0, 240, 160], fill=(20, 20, 20), width=6)
    img.save(path, format="JPEG", quality=quality)


def _draw_scene_b(path: Path, quality: int = 90) -> None:
    img = Image.new("RGB", (240, 160), color=(20, 20, 25))
    draw = ImageDraw.Draw(img)
    draw.ellipse([80, 20, 220, 145], fill=(235, 190, 40))
    draw.rectangle([10, 100, 90, 150], fill=(220, 40, 60))
    img.save(path, format="JPEG", quality=quality)


class TestVideoFrameDeduplication(unittest.TestCase):
    def test_deduplicate_static_frames_preserves_scene_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 模拟一段 5 帧的视频：前 3 帧都是静止场景 A（含不同压缩质量），第 4 帧切到场景 B，第 5 帧重复场景 B
            f0 = tmp_path / "f0.jpg"
            f1 = tmp_path / "f1.jpg"
            f2 = tmp_path / "f2.jpg"
            f3 = tmp_path / "f3.jpg"
            f4 = tmp_path / "f4.jpg"

            _draw_scene_a(f0, quality=92)
            _draw_scene_a(f1, quality=55)
            _draw_scene_a(f2, quality=80)
            _draw_scene_b(f3, quality=90)
            _draw_scene_b(f4, quality=60)

            kept, skipped = deduplicate_frames_by_dhash([f0, f1, f2, f3, f4], min_hamming_distance=4)

            # 5 帧智能压缩为 2 个关键切换帧（f0 与 f3），省掉 60% 重复视觉/OCR 算力！
            self.assertEqual([idx for idx, _, _ in kept], [0, 3])
            self.assertEqual([p.name for p in skipped], ["f1.jpg", "f2.jpg", "f4.jpg"])


if __name__ == "__main__":
    unittest.main()
