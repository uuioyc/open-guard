from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from app.core.models import Asset, Modality, compute_bytes_sha256
from app.unpackers.base import BaseUnpacker, UnpackContext

# 常见零宽与不可见对抗字符（黑灰产常插在敏感词中间绕过匹配）
ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
MULTI_SPACE_RE = re.compile(r"\s+")

# 匹配 Markdown 内嵌图片: ![alt](path_or_url)
MD_IMAGE_RE = re.compile(r"!\[(?P<alt>[^\]]*)\]\((?P<target>[^)]+)\)")
# 匹配正文中的独立 URL
INLINE_URL_RE = re.compile(r"https?://[^\s<>\"')\]）]+")


def normalize_adversarial_text(text: str) -> str:
    """
    基础文本去对抗归一化：
    1. 清除零宽字符/方向控制符（如 "加\u200b微\u200c信" -> "加微信"）
    2. Unicode NFKC 归一化（全角字母数字转半角，如 "ＶＸ：１２３" -> "VX:123"）
    3. 压缩连续空白字符
    """
    cleaned = ZERO_WIDTH_RE.sub("", text)
    cleaned = unicodedata.normalize("NFKC", cleaned)
    cleaned = MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return cleaned


class TextUnpacker(BaseUnpacker):
    """
    文本拆包与归一化：
    - 生成 normalized_text 与文本哈希
    - 顺手捞出纯文本/Markdown 里隐藏的图片路径和外链 URL
    """

    name = "text"

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.TEXT and asset.text is not None

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        raw_text = asset.text or ""
        normalized = normalize_adversarial_text(raw_text)

        asset.normalized_text = normalized
        asset.sha256 = compute_bytes_sha256(normalized.encode("utf-8"))
        asset.metadata["char_count"] = len(raw_text)
        if normalized != raw_text.strip():
            asset.metadata["adversarial_cleaned"] = True

        children: list[Asset] = []
        seen_urls: set[str] = set()

        # 1. 提取 Markdown 图片引用
        for idx, m in enumerate(MD_IMAGE_RE.finditer(raw_text)):
            target = m.group("target").strip()
            alt = m.group("alt").strip()
            child_path = f"{asset.source_path}#md_image[{idx}]"

            if target.startswith(("http://", "https://")):
                seen_urls.add(target)
                children.append(
                    Asset(
                        modality=Modality.URL,
                        source_path=child_path,
                        url=target,
                        metadata={"guessed_modality": "image", "alt": alt},
                    )
                )
            elif Path(target).is_file():
                children.append(
                    Asset(
                        modality=Modality.IMAGE,
                        source_path=child_path,
                        file_path=str(Path(target)),
                        metadata={"alt": alt},
                    )
                )

        # 2. 提取正文里的外链（避免和 Markdown 图片重复）
        for idx, m in enumerate(INLINE_URL_RE.finditer(raw_text)):
            url = m.group(0).rstrip(".,;!?，。；！？")
            if url in seen_urls:
                continue
            seen_urls.add(url)
            children.append(
                Asset(
                    modality=Modality.URL,
                    source_path=f"{asset.source_path}#url[{idx}]",
                    url=url,
                )
            )

        return children
