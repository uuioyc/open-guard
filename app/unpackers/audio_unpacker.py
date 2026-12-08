from __future__ import annotations

import asyncio
import json
import shutil
import wave
from pathlib import Path

from app.core.models import Asset, Modality, compute_file_sha256
from app.unpackers.base import BaseUnpacker, UnpackContext


class AudioUnpacker(BaseUnpacker):
    """
    音频元数据探测：
    - WAV 直接用 Python 标准库 wave 解析（零外部依赖）
    - MP3/M4A 等格式若环境安装了 ffprobe，则异步调用 ffprobe 获取时长与采样率
    - 后续「练手 2」接入 FunASR / faster-whisper 后，可在这里直接衍生出 ASR 文本子节点
    """

    name = "audio"

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.AUDIO and bool(asset.file_path)

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        path = Path(asset.file_path or "")
        if not path.is_file():
            asset.metadata["error"] = "file_not_found"
            return []

        if not asset.sha256:
            asset.sha256 = await asyncio.to_thread(compute_file_sha256, str(path))

        # 优先用标准库解析 WAV
        if path.suffix.lower() == ".wav":
            info = await asyncio.to_thread(self._probe_wav_sync, path)
            asset.metadata.update(info)
            return []

        # 其他音频格式尝试调用 ffprobe
        ffprobe = shutil.which("ffprobe")
        if ffprobe:
            info = await self._probe_with_ffprobe(ffprobe, path)
            asset.metadata.update(info)
        else:
            asset.metadata["ffprobe_available"] = False
            asset.metadata["size_bytes"] = path.stat().st_size

        return []

    @staticmethod
    def _probe_wav_sync(path: Path) -> dict[str, object]:
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            duration = round(frames / float(rate), 2) if rate else 0.0
            return {
                "channels": wf.getnchannels(),
                "sample_rate": rate,
                "duration_sec": duration,
            }

    @staticmethod
    async def _probe_with_ffprobe(ffprobe: str, path: Path) -> dict[str, object]:
        proc = await asyncio.create_subprocess_exec(
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0 or not stdout:
            return {"probe_error": True}

        data = json.loads(stdout.decode("utf-8", errors="ignore"))
        fmt = data.get("format", {})
        audio_stream = next(
            (s for s in data.get("streams", []) if s.get("codec_type") == "audio"),
            {},
        )
        return {
            "duration_sec": round(float(fmt.get("duration", 0.0)), 2),
            "sample_rate": int(audio_stream.get("sample_rate", 0)) if audio_stream.get("sample_rate") else None,
            "channels": audio_stream.get("channels"),
        }
