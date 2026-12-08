from __future__ import annotations

from app.unpackers.asr_unpacker import AsrFn, AudioAsrUnpacker
from app.unpackers.audio_unpacker import AudioUnpacker
from app.unpackers.base import BaseUnpacker, UnpackContext, UnpackerEngine
from app.unpackers.image_unpacker import ImageUnpacker
from app.unpackers.json_unpacker import JsonUnpacker
from app.unpackers.ocr_unpacker import ImageOcrUnpacker, OcrFn
from app.unpackers.text_unpacker import TextUnpacker
from app.unpackers.video_unpacker import VideoUnpacker


def create_default_engine(
    enable_ocr: bool = True,
    enable_asr: bool = True,
    ocr_fn: OcrFn | None = None,
    asr_fn: AsrFn | None = None,
) -> UnpackerEngine:
    """
    组装默认的全模态递归拆包引擎：
    基础拆包（JSON / 文本 / 图片 / 音频 / 视频）+ 跨模态拆包（图片 OCR / 音频 ASR）。
    未安装可选 AI 库时 OCR/ASR 会静默跳过，零报错。
    """
    unpackers: list[BaseUnpacker] = [
        JsonUnpacker(),
        TextUnpacker(),
        ImageUnpacker(),
        AudioUnpacker(),
        VideoUnpacker(),
    ]
    if enable_ocr:
        unpackers.append(ImageOcrUnpacker(ocr_fn=ocr_fn))
    if enable_asr:
        unpackers.append(AudioAsrUnpacker(asr_fn=asr_fn))
    return UnpackerEngine(unpackers=unpackers)


__all__ = [
    "AsrFn",
    "AudioAsrUnpacker",
    "AudioUnpacker",
    "BaseUnpacker",
    "ImageOcrUnpacker",
    "ImageUnpacker",
    "JsonUnpacker",
    "OcrFn",
    "TextUnpacker",
    "UnpackContext",
    "UnpackerEngine",
    "VideoUnpacker",
    "create_default_engine",
]
