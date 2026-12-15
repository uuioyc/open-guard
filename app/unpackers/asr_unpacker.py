from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.models import Asset, Modality
from app.unpackers.base import BaseUnpacker, UnpackContext

logger = logging.getLogger("openguard.asr")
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
        if model is not None:
            segments, _info = model.transcribe(audio_path, vad_filter=True)
            return " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()

        # 若未安装本地 faster-whisper，但配置了真实全模态 LLM（如百炼 qwen3.8-omni-flash），自动走云端语音转写！
        cloud_text = self._transcribe_with_omni_llm(audio_path, asset)
        if cloud_text:
            return cloud_text

        asset.metadata["asr_available"] = False
        return ""

    def _transcribe_with_omni_llm(self, audio_path: str, asset: Asset) -> str:
        use_mock = os.getenv("OPENGUARD_USE_MOCK_L2", "true").strip().lower() in {"1", "true", "yes"}
        enable_cloud_asr = os.getenv("OPENGUARD_ENABLE_CLOUD_ASR", "true").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        api_key = os.getenv("OPENGUARD_LLM_API_KEY", "").strip()
        if use_mock or not enable_cloud_asr or not api_key:
            return ""

        p = Path(audio_path)
        raw = p.read_bytes()
        if not raw or len(raw) > 8 * 1024 * 1024:
            return ""

        ext = p.suffix.lower().lstrip(".")
        fmt = ext if ext in {"wav", "mp3", "m4a", "flac", "ogg", "aac"} else "wav"
        mime = "audio/mpeg" if fmt == "mp3" else f"audio/{fmt}"
        data_uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"

        base_url = os.getenv("OPENGUARD_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model_name = os.getenv("OPENGUARD_LLM_MODEL", "qwen3.8-omni-flash")
        body = json.dumps(
            {
                "model": model_name,
                "temperature": 0,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_audio", "input_audio": {"data": data_uri, "format": fmt}},
                            {
                                "type": "text",
                                "text": (
                                    "请将这段音频中的人声原样逐字转写为纯文本（不要添加任何解释或前缀）；"
                                    "如果音频里只有静音或纯音乐/噪音而没有人声说话，请只回复空字符串或 NONE。"
                                ),
                            },
                        ],
                    }
                ],
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            url=f"{base_url}/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = str(data["choices"][0]["message"]["content"] or "").strip()
            if not text or text.upper() in {"NONE", "NULL", "无", "无人声", "静音"}:
                asset.metadata["asr_engine"] = f"omni:{model_name}"
                return ""
            asset.metadata["asr_engine"] = f"omni:{model_name}"
            return text
        except Exception as exc:  # noqa: BLE001
            logger.warning("云端 Omni ASR 语音转写调用失败: %s", exc)
            return ""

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
