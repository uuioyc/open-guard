from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

from app.core.models import Asset, Modality, compute_file_sha256
from app.unpackers.base import BaseUnpacker, UnpackContext


class VideoUnpacker(BaseUnpacker):
    """
    视频拆包器（基于 FFmpeg）：
    1. ffprobe 读取时长、分辨率、是否含音轨
    2. ffmpeg 按间隔抽帧 -> 产出子 IMAGE 资产（会自动被 ImageUnpacker 递归处理）
    3. ffmpeg 剥离音轨为 16kHz 单声道 WAV -> 产出子 AUDIO 资产（供后续 ASR 识别）

    注：若本地未安装 ffmpeg，会优雅降级记录提示而不崩溃。
    """

    name = "video"

    def __init__(self, frame_interval_sec: int = 2, max_frames: int = 8) -> None:
        self.frame_interval_sec = frame_interval_sec
        self.max_frames = max_frames

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.VIDEO and bool(asset.file_path)

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        path = Path(asset.file_path or "")
        if not path.is_file():
            asset.metadata["error"] = "file_not_found"
            return []

        if not asset.sha256:
            asset.sha256 = await asyncio.to_thread(compute_file_sha256, str(path))

        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            asset.metadata["ffmpeg_available"] = False
            asset.metadata["hint"] = "请安装 ffmpeg 以启用视频抽帧与音轨剥离"
            return []

        # 1. 读取视频元信息
        probe = await self._probe_video(ffprobe, path)
        asset.metadata.update(probe)

        out_dir = ctx.ensure_work_dir()
        children: list[Asset] = []

        # 2. 按间隔抽帧（输出 JPG 节省磁盘空间）
        frame_pattern = out_dir / f"{asset.asset_id}_frame_%03d.jpg"
        proc_frames = await asyncio.create_subprocess_exec(
            ffmpeg,
            "-y",
            "-i",
            str(path),
            "-vf",
            f"fps=1/{self.frame_interval_sec}",
            "-frames:v",
            str(self.max_frames),
            "-q:v",
            "3",
            str(frame_pattern),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc_frames.communicate()

        extracted_frames = sorted(out_dir.glob(f"{asset.asset_id}_frame_*.jpg"))
        for idx, frame_file in enumerate(extracted_frames):
            ctx.extracted_files.append(frame_file)
            ts_sec = idx * self.frame_interval_sec
            children.append(
                Asset(
                    modality=Modality.IMAGE,
                    source_path=f"{asset.source_path}#frame@{ts_sec}s",
                    file_path=str(frame_file),
                    mime_type="image/jpeg",
                    metadata={"timestamp_sec": ts_sec, "is_extracted_frame": True},
                )
            )

        # 3. 若视频含音轨，剥离成 16kHz 单声道 WAV（ASR 标准格式）
        if probe.get("has_audio"):
            audio_out = out_dir / f"{asset.asset_id}_audio.wav"
            proc_audio = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-y",
                "-i",
                str(path),
                "-vn",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(audio_out),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc_audio.communicate()
            if audio_out.is_file() and audio_out.stat().st_size > 0:
                ctx.extracted_files.append(audio_out)
                children.append(
                    Asset(
                        modality=Modality.AUDIO,
                        source_path=f"{asset.source_path}#audio_track",
                        file_path=str(audio_out),
                        mime_type="audio/wav",
                        metadata={"extracted_from_video": True},
                    )
                )

        return children

    @staticmethod
    async def _probe_video(ffprobe: str, path: Path) -> dict[str, object]:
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
        streams = data.get("streams", [])
        v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        fmt = data.get("format", {})
        return {
            "duration_sec": round(float(fmt.get("duration", 0.0)), 2),
            "width": v_stream.get("width"),
            "height": v_stream.get("height"),
            "has_audio": has_audio,
        }
