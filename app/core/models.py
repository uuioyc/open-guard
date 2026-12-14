from __future__ import annotations

import hashlib
import uuid
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class Modality(str, Enum):
    """审核平台统一支持的模态类型。"""

    RAW = "raw"        # 尚未识别的原始输入（如原始 JSON / 文件）
    JSON = "json"      # 结构化字典/列表
    TEXT = "text"      # 纯文本（含标题、评论、OCR/ASR 衍生文本）
    IMAGE = "image"    # 静态图 / 动图 / 视频抽帧
    AUDIO = "audio"      # 音频文件 / 视频剥离出的音轨
    VIDEO = "video"      # 视频文件
    DOCUMENT = "document"  # 表格 / 文档（CSV / TSV / PDF）
    URL = "url"          # 外部链接（待下载或域名安全检查）


class Asset(BaseModel):
    """
    统一审核资产节点（Audit Asset Tree 的基本单位）。

    任何格式（嵌套 JSON、纯文本、图片、音视频）都会被递归拆解成由 Asset 组成的树，
    通过 parent_id 和 source_path 保留完整的血缘关系，方便最终精准定位违规来源。
    """

    asset_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    modality: Modality
    source_path: str = Field(
        default="$",
        description="血缘路径，如 $.post.images[0] 或 $.video#frame@00:05",
    )
    parent_id: str | None = None

    # 载荷：按模态按需填充
    text: str | None = None              # 原文内容（TEXT）
    normalized_text: str | None = None   # 去对抗归一化后的文本（用于 L0/L1）
    file_path: str | None = None         # 本地文件路径（IMAGE/AUDIO/VIDEO）
    url: str | None = None               # 外部链接（URL）
    raw_data: Any = None                 # 结构化原始对象（JSON）

    # 资产元信息（分辨率、时长、MIME、哈希等）
    mime_type: str | None = None
    sha256: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    # 递归拆包产生的子节点
    children: list[Asset] = Field(default_factory=list)

    def flatten(self) -> list[Asset]:
        """深度优先展平整棵资产树，方便下游检测器并发扫描。"""
        result: list[Asset] = [self]
        for child in self.children:
            result.extend(child.flatten())
        return result

    def format_tree(self, indent: str = "", is_last: bool = True) -> str:
        """把资产树格式化成终端可读的树状图。"""
        connector = "└── " if is_last else "├── "
        summary = self._short_summary()
        line = f"{indent}{connector}[{self.modality.value.upper()}] {self.source_path}{summary}"
        lines = [line]
        child_indent = indent + ("    " if is_last else "│   ")
        for idx, child in enumerate(self.children):
            lines.append(child.format_tree(child_indent, idx == len(self.children) - 1))
        return "\n".join(lines)

    def _short_summary(self) -> str:
        parts: list[str] = []
        if self.normalized_text:
            preview = self.normalized_text.replace("\n", " ")[:40]
            parts.append(f'norm="{preview}"')
        elif self.text:
            preview = self.text.replace("\n", " ")[:40]
            parts.append(f'text="{preview}"')
        if self.file_path:
            parts.append(f"file={self.file_path}")
        if self.url:
            parts.append(f"url={self.url}")
        if self.metadata:
            compact = ", ".join(f"{k}={v}" for k, v in list(self.metadata.items())[:4])
            parts.append(f"meta({compact})")
        if self.sha256:
            parts.append(f"sha256={self.sha256[:8]}")
        return " | " + " | ".join(parts) if parts else ""


def compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: str, chunk_size: int = 1024 * 1024) -> str:
    """流式计算文件哈希，避免把大视频一次性读入内存。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


class Action(str, Enum):
    """审核最终处置动作（不只是简单的通过/拒绝）。"""

    PASS = "pass"          # 正常放行
    THROTTLE = "throttle"  # 降权限流 / 仅自己可见（抖音常用灰度手段）
    REVIEW = "review"      # 进入人工复审队列
    BLOCK = "block"        # 直接拦截


class RiskHit(BaseModel):
    """单条违规证据（记录是谁、在哪一层、在哪个门牌号、发现了什么风险）。"""

    detector: str
    tier: str = Field(description="所属漏斗层级：L0 / L1 / L2")
    asset_id: str
    source_path: str = Field(description="精准定位违规来源的门牌号，如 $.title 或 $.video#frame@4s")
    category: str = Field(description="风险类别，如 banned_word / ads_contact / blacklisted_media")
    score: float = Field(ge=0.0, le=1.0, description="风险分 0.0 ~ 1.0")
    reason: str


class ModerationReport(BaseModel):
    """整条内容的最终审核报告。"""

    action: Action
    risk_score: float = Field(ge=0.0, le=1.0)
    scene: str = "public_feed"
    summary: str
    stages_executed: list[str] = Field(
        default_factory=list,
        description="实际执行了哪几层漏斗（用来直观看到 L0 短路或 CACHE 命中省钱效果）",
    )
    cache_hit: bool = Field(default=False, description="是否直接命中了 SHA-256 幂等结果缓存")
    hits: list[RiskHit] = Field(default_factory=list)
    asset_tree: Asset

