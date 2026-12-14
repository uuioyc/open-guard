from __future__ import annotations

import base64
import json
import mimetypes
import re
from pathlib import Path
from typing import Any

from app.core.models import Asset, Modality, compute_bytes_sha256
from app.unpackers.base import BaseUnpacker, UnpackContext

# 匹配 data:image/png;base64,iVBOR... 形式的 Data URI
DATA_URI_RE = re.compile(
    r"^data:(?P<mime>[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+);base64,(?P<b64>.+)$",
    re.DOTALL,
)
URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv"}
DOC_EXTS = {".csv", ".tsv", ".pdf"}


class JsonUnpacker(BaseUnpacker):
    """
    递归拆解任意嵌套的 JSON（dict / list）：
    - 保留完整 JSONPath（如 $.post.attachments[1].data）
    - 自动识别隐藏在字符串字段里的 Base64 媒体、本地媒体文件、外部 URL、以及“JSON 套 JSON 字符串”
    """

    name = "json"

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.JSON and asset.raw_data is not None

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        children: list[Asset] = []
        data = asset.raw_data

        if isinstance(data, dict):
            asset.metadata["key_count"] = len(data)
            for key, value in data.items():
                child_path = f"{asset.source_path}.{key}"
                child = self._classify_value(value, child_path, ctx)
                if child is not None:
                    children.append(child)

        elif isinstance(data, list):
            asset.metadata["item_count"] = len(data)
            for idx, item in enumerate(data):
                child_path = f"{asset.source_path}[{idx}]"
                child = self._classify_value(item, child_path, ctx)
                if child is not None:
                    children.append(child)

        return children

    def _classify_value(self, value: Any, path: str, ctx: UnpackContext) -> Asset | None:
        if value is None or isinstance(value, (bool, int, float)):
            return None

        if isinstance(value, (dict, list)):
            return Asset(modality=Modality.JSON, source_path=path, raw_data=value)

        if not isinstance(value, str):
            return Asset(modality=Modality.TEXT, source_path=path, text=str(value))

        stripped = value.strip()
        if not stripped:
            return None

        # 1. 检测 Base64 Data URI（例如 JSON 字段里直接塞了 base64 图片或音频）
        if m := DATA_URI_RE.match(stripped):
            return self._decode_data_uri(m.group("mime"), m.group("b64"), path, ctx)

        # 2. 检测“字符串里又包了一层 JSON”
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                nested = json.loads(stripped)
                return Asset(
                    modality=Modality.JSON,
                    source_path=path,
                    raw_data=nested,
                    metadata={"decoded_from_json_string": True},
                )
            except json.JSONDecodeError:
                pass

        # 3. 检测外部 HTTP(S) URL
        if URL_RE.match(stripped):
            return Asset(
                modality=Modality.URL,
                source_path=path,
                url=stripped,
                metadata={"guessed_modality": self._guess_url_modality(stripped)},
            )

        # 4. 检测存在的本地媒体文件路径
        if len(stripped) < 260 and "\n" not in stripped:
            p = Path(stripped)
            if p.is_file():
                return self._asset_from_local_file(p, path)

        # 5. 普通文本字段
        return Asset(modality=Modality.TEXT, source_path=path, text=value)

    def _decode_data_uri(
        self, mime: str, b64_payload: str, path: str, ctx: UnpackContext
    ) -> Asset:
        raw_bytes = base64.b64decode(b64_payload)
        sha256 = compute_bytes_sha256(raw_bytes)
        ext = mimetypes.guess_extension(mime) or ".bin"
        out_path = ctx.ensure_work_dir() / f"b64_{sha256[:12]}{ext}"
        if not out_path.exists():
            out_path.write_bytes(raw_bytes)
            ctx.extracted_files.append(out_path)

        if mime.startswith("image/"):
            modality = Modality.IMAGE
        elif mime.startswith("audio/"):
            modality = Modality.AUDIO
        elif mime.startswith("video/"):
            modality = Modality.VIDEO
        else:
            modality = Modality.RAW

        return Asset(
            modality=modality,
            source_path=path,
            file_path=str(out_path),
            mime_type=mime,
            sha256=sha256,
            metadata={"source": "data_uri", "size_bytes": len(raw_bytes)},
        )

    @staticmethod
    def _asset_from_local_file(path: Path, source_path: str) -> Asset:
        suffix = path.suffix.lower()
        mime, _ = mimetypes.guess_type(str(path))
        if suffix in IMAGE_EXTS:
            modality = Modality.IMAGE
        elif suffix in AUDIO_EXTS:
            modality = Modality.AUDIO
        elif suffix in VIDEO_EXTS:
            modality = Modality.VIDEO
        elif suffix in DOC_EXTS:
            return Asset(
                modality=Modality.DOCUMENT,
                source_path=source_path,
                file_path=str(path),
                mime_type=mime or f"application/{suffix.lstrip('.')}",
                metadata={"doc_type": suffix.lstrip(".")},
            )
        else:
            return Asset(
                modality=Modality.TEXT,
                source_path=source_path,
                text=path.read_text(encoding="utf-8", errors="ignore"),
                file_path=str(path),
            )
        return Asset(
            modality=modality,
            source_path=source_path,
            file_path=str(path),
            mime_type=mime,
        )

    @staticmethod
    def _guess_url_modality(url: str) -> str:
        lower = url.split("?", 1)[0].lower()
        for ext in IMAGE_EXTS:
            if lower.endswith(ext):
                return "image"
        for ext in AUDIO_EXTS:
            if lower.endswith(ext):
                return "audio"
        for ext in VIDEO_EXTS:
            if lower.endswith(ext):
                return "video"
        return "webpage"
