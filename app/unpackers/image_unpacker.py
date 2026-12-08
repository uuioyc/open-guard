from __future__ import annotations

import asyncio
from pathlib import Path

from PIL import Image

from app.core.models import Asset, Modality, compute_file_sha256
from app.core.perceptual_hash import compute_dhash
from app.unpackers.base import BaseUnpacker, UnpackContext


class ImageUnpacker(BaseUnpacker):
    """
    图片拆包器（基于 Pillow）：
    - 使用 asyncio.to_thread 把阻塞的磁盘 IO / 图像解码移出事件循环
    - 提取分辨率、格式、色彩模式、SHA-256 指纹
    - 若为 GIF/WebP 动图，自动抽帧生成子 IMAGE 资产（防止违规画面藏在动图中间帧）
    """

    name = "image"

    def __init__(self, max_animated_frames: int = 5) -> None:
        self.max_animated_frames = max_animated_frames

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.IMAGE and bool(asset.file_path)

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        assert asset.file_path is not None
        return await asyncio.to_thread(self._inspect_sync, asset, ctx)

    def _inspect_sync(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        path = Path(asset.file_path or "")
        if not path.is_file():
            asset.metadata["error"] = "file_not_found"
            return []

        if not asset.sha256:
            asset.sha256 = compute_file_sha256(str(path))

        children: list[Asset] = []
        with Image.open(path) as img:
            width, height = img.size
            n_frames = getattr(img, "n_frames", 1)
            dhash = compute_dhash(img)
            asset.metadata.update(
                {
                    "format": img.format,
                    "width": width,
                    "height": height,
                    "mode": img.mode,
                    "is_animated": n_frames > 1,
                    "dhash": dhash,
                }
            )

            # 动图拆帧（均匀采样最多 max_animated_frames 帧）
            if n_frames > 1 and not asset.metadata.get("is_extracted_frame"):
                step = max(1, n_frames // self.max_animated_frames)
                frame_indices = list(range(0, n_frames, step))[: self.max_animated_frames]
                out_dir = ctx.ensure_work_dir()
                for frame_idx in frame_indices:
                    img.seek(frame_idx)
                    frame_path = out_dir / f"{asset.asset_id}_gif_f{frame_idx}.png"
                    img.convert("RGB").save(frame_path, format="PNG")
                    ctx.extracted_files.append(frame_path)
                    children.append(
                        Asset(
                            modality=Modality.IMAGE,
                            source_path=f"{asset.source_path}#gif_frame[{frame_idx}]",
                            file_path=str(frame_path),
                            mime_type="image/png",
                            metadata={"frame_index": frame_idx, "is_extracted_frame": True},
                        )
                    )

        return children
