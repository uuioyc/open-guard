from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from app.core.models import Asset, RiskHit

DetectorTier = Literal["L0", "L1", "L2"]


class BaseDetector(ABC):
    """
    检测器统一接口（与 BaseUnpacker 同样的插件思想）。
    - tier 声明自己属于漏斗哪一层：L0（极速词库/指纹）、L1（小模型）、L2（多模态大模型）
    - can_handle() 判断自己审不审这个资产节点
    - detect() 返回命中的风险证据列表（没风险返回 []）
    """

    name: str = "base_detector"
    tier: DetectorTier = "L0"

    @abstractmethod
    def can_handle(self, asset: Asset) -> bool:
        """判断当前检测器是否处理该资产。"""

    @abstractmethod
    async def detect(self, asset: Asset) -> list[RiskHit]:
        """对单个资产执行检测，返回命中的 RiskHit 列表。"""
