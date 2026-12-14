from __future__ import annotations

from app.unpackers.asr_unpacker import AsrFn, AudioAsrUnpacker
from app.unpackers.audio_unpacker import AudioUnpacker
from app.unpackers.base import BaseUnpacker, UnpackContext, UnpackerEngine
from app.unpackers.csv_unpacker import CsvUnpacker
from app.unpackers.image_unpacker import ImageUnpacker
from app.unpackers.json_unpacker import JsonUnpacker
from app.unpackers.ocr_unpacker import ImageOcrUnpacker, OcrFn
from app.unpackers.pdf_unpacker import PdfExtractFn, PdfUnpacker
from app.unpackers.text_unpacker import TextUnpacker
from app.unpackers.video_unpacker import VideoUnpacker


def create_default_engine(
    enable_ocr: bool = True,
    enable_asr: bool = True,
    ocr_fn: OcrFn | None = None,
    asr_fn: AsrFn | None = None,
    pdf_extract_fn: PdfExtractFn | None = None,
) -> UnpackerEngine:
    """
    组装默认的全模态递归拆包引擎：
    基础拆包（JSON / 文本 / 图片 / 音频 / 视频 / CSV / PDF）+ 跨模态拆包（图片 OCR / 音频 ASR）。
    """
    unpackers: list[BaseUnpacker] = [
        JsonUnpacker(),
        TextUnpacker(),
        ImageUnpacker(),
        AudioUnpacker(),
        VideoUnpacker(),
        CsvUnpacker(),
        PdfUnpacker(extract_fn=pdf_extract_fn),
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
    "CsvUnpacker",
    "ImageOcrUnpacker",
    "ImageUnpacker",
    "JsonUnpacker",
    "OcrFn",
    "PdfExtractFn",
    "PdfUnpacker",
    "TextUnpacker",
    "UnpackContext",
    "UnpackerEngine",
    "VideoUnpacker",
    "create_default_engine",
]
