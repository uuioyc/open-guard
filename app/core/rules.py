from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field


class KeywordRule(BaseModel):
    """单条词库规则（完全外置配置，不写死在代码里）。"""

    word: str
    category: str = "custom_keyword"
    score: float = Field(ge=0.0, le=1.0)
    reason: str = ""


class RulesConfig(BaseModel):
    """
    外部风控规则总配置：
    - 开源仓库里只放无害示例文件 configs/rules.example.json
    - 生产环境从本地私密配置 / PostgreSQL / Redis 动态加载，绝不提交进 Git
    """

    version: str = "1.0.0"
    keywords: list[KeywordRule] = Field(default_factory=list)
    whitelist_phrases: list[str] = Field(
        default_factory=list,
        description="白名单豁免短语（例如反诈科普、官方声明），避免误杀正常内容",
    )
    blocked_domains: list[str] = Field(default_factory=list)
    blacklisted_hashes: dict[str, str] = Field(default_factory=dict)
    blacklisted_image_dhashes: dict[str, str] = Field(
        default_factory=dict,
        description="图片感知哈希 dHash 黑库（防压缩/缩放/调色绕过 SHA-256）",
    )
    dhash_max_distance: int = Field(
        default=6,
        ge=0,
        le=64,
        description="感知哈希判定相似的最大汉明距离阈值（64位哈希推荐 5~8）",
    )
    scene_thresholds: dict[str, dict[str, float]] = Field(
        default_factory=lambda: {
            "public_feed": {"block": 0.85, "review": 0.65, "throttle": 0.45},
            "private_chat": {"block": 0.95, "review": 0.80, "throttle": 0.65},
        }
    )


def load_rules_file(path: Path | str) -> RulesConfig:
    """从外部 JSON（或已安装 PyYAML 时的 YAML）文件加载规则配置。"""
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")

    if file_path.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RuntimeError("加载 YAML 规则需要安装 pyyaml，或改用 .json 格式") from exc
        raw = yaml.safe_load(text) or {}
    else:
        raw = json.loads(text)

    return RulesConfig.model_validate(raw)
