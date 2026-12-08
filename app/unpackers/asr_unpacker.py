from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.models import Asset, Modality
from app.unpackers.base import BaseUnpacker, UnpackContext

AsrFn = Callable[[str], str]


class AudioAsrUnpacker(BaseUnpacker):
    """
    跨模态拆包插件：音频 -> 文字（ASR 语音转写）
    - 视频被 VideoUnpacker 剥离出 #audio_track (16kHz 单声道 WAV) 后，自动接力到这里转成文字 (#asr)
    - 转出来的文字又会自动接力给 TextUnpacker（去对抗清洗）和 L0/L2 审核！
    - 默认支持懒加载 faster-whisper（int8 CPU 量化，省内存），也支持注入自定义 asr_fn（如 FunASR / 云端 ASR）。
    """

    name = "audio_asr"

    def __init__(
        self,
        asr_fn: AsrFn | None = None,
        model_size: str = "small",
        compute_type: str = "int8",
    ) -> None:
        self._custom_asr_fn = asr_fn
        self._model_size = model_size
        self._compute_type = compute_type
        self._whisper: Any = None
        self._whisper_checked = False

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.AUDIO and bool(asset.file_path)

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        path = Path(asset.file_path or "")
        if not path.is_file():
            return []

        transcript = await asyncio.to_thread(self._transcribe_sync, str(path), asset)
        if not transcript:
            return []

        asset.metadata["asr_detected"] = True
        return [
            Asset(
                modality=Modality.TEXT,
                source_path=f"{asset.source_path}#asr",
                text=transcript,
                metadata={"derived_from": "asr"},
            )
        ]

    def _transcribe_sync(self, audio_path: str, asset: Asset) -> str:
        if self._custom_asr_fn is not None:
            return self._custom_asr_fn(audio_path).strip()

        model = self._get_whisper()
        if model is None:
            asset.metadata["asr_available"] = False
            return ""

        segments, _info = model.transcribe(audio_path, vad_filter=True)
        return " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()

    def _get_whisper(self) -> Any:
        if self._whisper_checked:
            return self._whisper
        self._whisper_checked = True
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]

            self._whisper = WhisperModel(
                self._model_size, device="cpu", compute_type=self._compute_type
            )
        except ImportError:
            self._whisper = None
        return self._whisper
