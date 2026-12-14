from __future__ import annotations

import json
import mimetypes
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.models import Asset, Modality


@dataclass
class UnpackContext:
    """
    单次拆包任务的上下文，在递归过程中透传。
    - work_dir: 存放中间产物（Base64 解码图、视频抽帧、剥离音轨）
    - max_depth: 最大递归深度，防止恶意超深嵌套 JSON 导致栈溢出
    """

    work_dir: Path
    max_depth: int = 12
    extracted_files: list[Path] = field(default_factory=list)

    def ensure_work_dir(self) -> Path:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        return self.work_dir


class BaseUnpacker(ABC):
    """
    拆包插件统一接口（类似 Java 的 interface）。
    以后要扩展 PDF、Word、压缩包、微信聊天记录，只需继承此类并注册即可。
    """

    name: str = "base"

    @abstractmethod
    def can_handle(self, asset: Asset) -> bool:
        """判断当前拆包器是否支持处理这个资产节点。"""

    @abstractmethod
    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        """
        对单个资产执行拆包或元数据丰富：
        - 可原地补充 asset.metadata / asset.sha256 / asset.normalized_text
        - 返回衍生出来的子资产列表（没有子资产则返回空列表 []）
        """


class UnpackerEngine:
    """递归拆包编排器：把任意输入（JSON/纯文本/文件路径）递归拆成 AssetTree。"""

    def __init__(self, unpackers: list[BaseUnpacker]) -> None:
        self.unpackers = unpackers

    async def ingest(self, payload: Any, ctx: UnpackContext) -> Asset:
        """统一入口：自动嗅探输入类型并启动递归拆包。"""
        root = self._wrap_initial_payload(payload)
        await self._recursive_unpack(root, ctx, depth=0)
        return root

    def _wrap_initial_payload(self, payload: Any) -> Asset:
        # 1. 已经是 Asset 直接复用
        if isinstance(payload, Asset):
            return payload

        # 2. 字典或列表 -> JSON 节点
        if isinstance(payload, (dict, list)):
            return Asset(modality=Modality.JSON, source_path="$", raw_data=payload)

        # 3. Path 对象 -> 本地文件嗅探
        if isinstance(payload, Path):
            return self._asset_from_file(payload, source_path="$")

        # 4. 字符串：可能是 JSON 字符串、本地文件路径、URL 或纯文本
        if isinstance(payload, str):
            stripped = payload.strip()
            # 尝试解析 JSON 字符串
            if (stripped.startswith("{") and stripped.endswith("}")) or (
                stripped.startswith("[") and stripped.endswith("]")
            ):
                try:
                    parsed = json.loads(stripped)
                    return Asset(modality=Modality.JSON, source_path="$", raw_data=parsed)
                except json.JSONDecodeError:
                    pass

            # 检查是否是存在的本地文件
            if len(stripped) < 260 and "\n" not in stripped:
                candidate = Path(stripped)
                if candidate.is_file():
                    return self._asset_from_file(candidate, source_path="$")

            # 默认按纯文本处理
            return Asset(modality=Modality.TEXT, source_path="$", text=payload)

        # 5. 其他类型兜底转文本
        return Asset(modality=Modality.TEXT, source_path="$", text=str(payload))

    @staticmethod
    def _asset_from_file(path: Path, source_path: str, parent_id: str | None = None) -> Asset:
        mime, _ = mimetypes.guess_type(str(path))
        suffix = path.suffix.lower()

        if (mime and mime.startswith("image/")) or suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
            modality = Modality.IMAGE
        elif (mime and mime.startswith("audio/")) or suffix in {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"}:
            modality = Modality.AUDIO
        elif (mime and mime.startswith("video/")) or suffix in {".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv"}:
            modality = Modality.VIDEO
        elif suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            return Asset(modality=Modality.JSON, source_path=source_path, parent_id=parent_id, raw_data=data)
        elif suffix in {".csv", ".tsv", ".pdf"}:
            return Asset(
                modality=Modality.DOCUMENT,
                source_path=source_path,
                parent_id=parent_id,
                file_path=str(path),
                mime_type=mime or f"application/{suffix.lstrip('.')}",
                metadata={"doc_type": suffix.lstrip(".")},
            )
        else:
            modality = Modality.TEXT
            return Asset(
                modality=modality,
                source_path=source_path,
                parent_id=parent_id,
                text=path.read_text(encoding="utf-8", errors="ignore"),
                file_path=str(path),
                mime_type=mime or "text/plain",
            )

        return Asset(
            modality=modality,
            source_path=source_path,
            parent_id=parent_id,
            file_path=str(path),
            mime_type=mime,
        )

    async def _recursive_unpack(self, asset: Asset, ctx: UnpackContext, depth: int) -> None:
        if depth >= ctx.max_depth:
            asset.metadata["truncated_reason"] = f"max_depth({ctx.max_depth}) reached"
            return

        for unpacker in self.unpackers:
            if not unpacker.can_handle(asset):
                continue

            new_children = await unpacker.unpack(asset, ctx)
            for child in new_children:
                child.parent_id = asset.asset_id
                asset.children.append(child)
                await self._recursive_unpack(child, ctx, depth=depth + 1)
