from __future__ import annotations

from urllib.parse import urlparse

from app.core.models import Asset, Modality, RiskHit
from app.detectors.base import BaseDetector


class UrlDomainL0Detector(BaseDetector):
    """L0 级外链域名黑名单检测（零硬编码，支持热重载）。"""

    name = "l0_url_domain"
    tier = "L0"

    def __init__(self, blocked_domains: list[str] | set[str] | None = None) -> None:
        self._blocked_domains: set[str] = set()
        self.reload(blocked_domains or [])

    def reload(self, blocked_domains: list[str] | set[str]) -> None:
        self._blocked_domains = {d.lower().strip() for d in blocked_domains if d.strip()}

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.URL and bool(asset.url)

    async def detect(self, asset: Asset) -> list[RiskHit]:
        assert asset.url is not None
        host = (urlparse(asset.url).hostname or "").lower()
        for bad in self._blocked_domains:
            if host == bad or host.endswith(f".{bad}"):
                return [
                    RiskHit(
                        detector=self.name,
                        tier=self.tier,
                        asset_id=asset.asset_id,
                        source_path=asset.source_path,
                        category="malicious_url",
                        score=0.96,
                        reason=f"命中高危外链域名: {host}",
                    )
                ]
        return []
