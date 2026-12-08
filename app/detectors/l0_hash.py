from __future__ import annotations

from app.core.models import Asset, Modality, RiskHit
from app.core.perceptual_hash import hamming_distance
from app.detectors.base import BaseDetector


class HashBlacklistL0Detector(BaseDetector):
    """
    L0 级双层多媒体指纹黑库（零硬编码，支持热重载）：
    1. 精确指纹（SHA-256）：完全相同文件 0.1ms 秒杀
    2. 感知指纹（dHash + 汉明距离）：专治黑产对违规图做缩放、JPG 重压缩、轻微调色绕过！
    """

    name = "l0_hash_blacklist"
    tier = "L0"

    def __init__(
        self,
        blacklisted_hashes: dict[str, str] | None = None,
        blacklisted_image_dhashes: dict[str, str] | None = None,
        dhash_max_distance: int = 6,
    ) -> None:
        self._blacklisted_hashes: dict[str, str] = {}
        self._blacklisted_dhashes: dict[str, str] = {}
        self._dhash_max_distance = dhash_max_distance
        self.reload(
            blacklisted_hashes or {},
            blacklisted_image_dhashes or {},
            dhash_max_distance,
        )

    def reload(
        self,
        blacklisted_hashes: dict[str, str],
        blacklisted_image_dhashes: dict[str, str] | None = None,
        dhash_max_distance: int | None = None,
    ) -> None:
        self._blacklisted_hashes = dict(blacklisted_hashes)
        if blacklisted_image_dhashes is not None:
            self._blacklisted_dhashes = dict(blacklisted_image_dhashes)
        if dhash_max_distance is not None:
            self._dhash_max_distance = dhash_max_distance

    def add_hash(self, sha256: str, note: str) -> None:
        self._blacklisted_hashes[sha256] = note

    def add_image_dhash(self, dhash: str, note: str) -> None:
        self._blacklisted_dhashes[dhash] = note

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality in {Modality.IMAGE, Modality.AUDIO, Modality.VIDEO} and (
            bool(asset.sha256) or bool(asset.metadata.get("dhash"))
        )

    async def detect(self, asset: Asset) -> list[RiskHit]:
        # 1. 先查精确 SHA-256
        if asset.sha256 and asset.sha256 in self._blacklisted_hashes:
            note = self._blacklisted_hashes[asset.sha256]
            return [
                RiskHit(
                    detector=self.name,
                    tier=self.tier,
                    asset_id=asset.asset_id,
                    source_path=asset.source_path,
                    category="blacklisted_media",
                    score=0.99,
                    reason=f"命中多媒体精确指纹黑库 ({note})",
                )
            ]

        # 2. 对图片再查感知哈希 dHash 模糊相似匹配
        img_dhash = asset.metadata.get("dhash")
        if asset.modality == Modality.IMAGE and isinstance(img_dhash, str) and self._blacklisted_dhashes:
            for bad_dhash, note in self._blacklisted_dhashes.items():
                dist = hamming_distance(img_dhash, bad_dhash)
                if dist <= self._dhash_max_distance:
                    # 距离越近分越高（dist=0 -> 0.98, dist=6 -> 0.92）
                    score = round(max(0.90, 0.98 - dist * 0.01), 2)
                    return [
                        RiskHit(
                            detector=self.name,
                            tier=self.tier,
                            asset_id=asset.asset_id,
                            source_path=asset.source_path,
                            category="similar_blacklisted_image",
                            score=score,
                            reason=f"命中图片感知哈希相似黑库 ({note}, 汉明距离={dist})",
                        )
                    ]

        return []
