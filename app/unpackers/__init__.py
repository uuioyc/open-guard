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
from app.unpackers.url_media_unpacker import RemoteFetchFn, UrlMediaUnpacker
from app.unpackers.video_unpacker import VideoUnpacker


def create_default_engine(
    enable_ocr: bool = True,
    enable_asr: bool = True,
    enable_remote_fetch: bool = True,
    ocr_fn: OcrFn | None = None,
    asr_fn: AsrFn | None = None,
    pdf_extract_fn: PdfExtractFn | None = None,
    remote_fetch_fn: RemoteFetchFn | None = None,
    remote_max_bytes: int = 50 * 1024 * 1024,
    remote_allow_private: bool = False,
) -> UnpackerEngine:
    """
    组装默认的全模态递归拆包引擎：
    基础拆包（JSON / 文本 / 远程 OSS 媒体 URL / 图片 / 音频 / 视频 / CSV / PDF）+ 跨模态拆包（图片 OCR / 音频 ASR）。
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
    if enable_remote_fetch:
        unpackers.append(
            UrlMediaUnpacker(
                max_bytes=remote_max_bytes,
                allow_private_urls=remote_allow_private,
                fetch_fn=remote_fetch_fn,
            )
        )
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
    "RemoteFetchFn",
    "TextUnpacker",
    "UnpackContext",
    "UnpackerEngine",
    "UrlMediaUnpacker",
    "VideoUnpacker",
    "create_default_engine",
]
