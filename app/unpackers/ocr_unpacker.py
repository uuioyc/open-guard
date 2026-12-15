from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.models import Asset, Modality
from app.unpackers.base import BaseUnpacker, UnpackContext

OcrFn = Callable[[str], str]


class ImageOcrUnpacker(BaseUnpacker):
    """
    跨模态拆包插件：图片 -> 文字（OCR）
    核心架构价值：
    1. 不管图片来自单图上传、JSON 里的 Base64、GIF 抽帧还是视频抽帧，
       只要产出 TEXT 子节点 (#ocr)，UnpackerEngine 就会【自动接力】给 TextUnpacker 做去对抗清洗，
       再自动进 L0 敏感词 + L2 大模型审核！
    2. 内置 RapidOCR（ONNX 推理，CPU 友好）且采用【懒加载单例】，不测图片时不占一丁点内存。
    3. 支持注入自定义 ocr_fn（方便单元测试或切换云端 OCR）。
    """

    name = "image_ocr"

    def __init__(self, ocr_fn: OcrFn | None = None) -> None:
        self._custom_ocr_fn = ocr_fn
        self._rapid_ocr: Any = None
        self._rapid_ocr_checked = False
        self._ocr_lock = threading.Lock()

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.IMAGE and bool(asset.file_path)

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        path = Path(asset.file_path or "")
        if not path.is_file():
            return []

        text = await asyncio.to_thread(self._extract_text_sync, str(path), asset)
        if not text:
            return []

        asset.metadata["ocr_detected"] = True
        return [
            Asset(
                modality=Modality.TEXT,
                source_path=f"{asset.source_path}#ocr",
                text=text,
                metadata={"derived_from": "ocr"},
            )
        ]

    def _extract_text_sync(self, image_path: str, asset: Asset) -> str:
        if self._custom_ocr_fn is not None:
            return self._custom_ocr_fn(image_path).strip()

        engine = self._get_rapid_ocr()
        if engine is None:
            asset.metadata["ocr_available"] = False
            return ""

        result, _elapse = engine(image_path)
        if not result:
            return ""
        # RapidOCR 返回 [(box, text, score), ...]
        lines = [str(item[1]).strip() for item in result if len(item) >= 2 and item[1]]
        return "\n".join(lines).strip()

    def _get_rapid_ocr(self) -> Any:
        if self._rapid_ocr_checked:
            return self._rapid_ocr
        with self._ocr_lock:
            if self._rapid_ocr_checked:
                return self._rapid_ocr
            try:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]

                self._rapid_ocr = RapidOCR()
            except ImportError:
                self._rapid_ocr = None
            self._rapid_ocr_checked = True
            return self._rapid_ocr
