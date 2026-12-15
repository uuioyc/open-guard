from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image

from app.core.models import Asset, Modality, RiskHit
from app.detectors.base import BaseDetector

# 可选注入外部二维码识别函数: fn(image_path) -> decoded_text | None (返回 "" 表示检测到二维码但未解码)
QrDetectFn = Callable[[str], str | None]

_SUSPICIOUS_QR_MARKERS = (
    "weixin://",
    "u.wechat.com",
    "t.me/",
    "telegram.me",
    "qm.qq.com",
    "line.me",
    "wa.me",
)


def _has_qr_finder_pattern_pillow(image_path: str) -> bool:
    """
    纯 Pillow 轻量级二维码定位符（Finder Pattern 1:1:3:1:1 黑白黑比例）检测回退：
    在未安装 OpenCV 的轻享环境里，仍能识别高对比度标准 QR 码并自动推送至 L2 视觉大模型复判。
    """
    try:
        with Image.open(image_path) as img:
            gray = img.convert("L")
            gray.thumbnail((420, 420), Image.Resampling.BILINEAR)
            w, h = gray.size
            if w < 36 or h < 36:
                return False
            pixels = list(gray.get_flattened_data()) if hasattr(gray, "get_flattened_data") else list(gray.getdata())
    except Exception:
        return False

    # 计算全局简单均值阈值二值化
    thresh = sum(pixels) / len(pixels)
    rows = [
        [1 if pixels[y * w + x] < thresh else 0 for x in range(w)]
        for y in range(h)
    ]

    def _count_11311_lines(matrix: list[list[int]]) -> int:
        hits = 0
        for row in matrix[::2]:
            runs: list[tuple[int, int]] = []
            cur_val = row[0]
            cur_len = 1
            for v in row[1:]:
                if v == cur_val:
                    cur_len += 1
                else:
                    runs.append((cur_val, cur_len))
                    cur_val = v
                    cur_len = 1
            runs.append((cur_val, cur_len))

            for i in range(len(runs) - 4):
                # 必须是 黑(1)-白(0)-黑(1)-白(0)-黑(1)
                if runs[i][0] != 1 or runs[i + 1][0] != 0 or runs[i + 2][0] != 1 or runs[i + 3][0] != 0 or runs[i + 4][0] != 1:
                    continue
                c0, c1, c2, c3, c4 = (
                    runs[i][1],
                    runs[i + 1][1],
                    runs[i + 2][1],
                    runs[i + 3][1],
                    runs[i + 4][1],
                )
                unit = (c0 + c1 + c2 + c3 + c4) / 7.0
                if unit < 1.5:
                    continue
                tol = unit * 0.6
                if (
                    abs(c0 - unit) <= tol
                    and abs(c1 - unit) <= tol
                    and abs(c2 - 3 * unit) <= 1.6 * tol
                    and abs(c3 - unit) <= tol
                    and abs(c4 - unit) <= tol
                ):
                    hits += 1
                    break
        return hits

    h_hits = _count_11311_lines(rows)
    if h_hits < 4:
        return False
    cols = [[rows[y][x] for y in range(h)] for x in range(w)]
    v_hits = _count_11311_lines(cols)
    return v_hits >= 4


class ImageQrL1Detector(BaseDetector):
    """
    L1 级图像二维码检测器（优先 OpenCV QRCodeDetector，自动回退纯 Pillow 1:1:3:1:1 定位符检测）：
    - 检测到二维码并解出站外导流协议（微信/QQ群/Telegram）或黑名单域名 -> L1 高置信度直接拦截（0.92）；
    - 检测到普通/未解码二维码 -> L1 打灰区分数（0.62~0.68），自动升级 L2 视觉大模型结合画面语义复判，
      避免误杀博物馆/车票/正规活动二维码！
    """

    name = "l1_image_qr"
    tier = "L1"

    def __init__(
        self,
        blocked_domains: list[str] | None = None,
        qr_fn: QrDetectFn | None = None,
    ) -> None:
        self.blocked_domains = {d.strip().lower() for d in (blocked_domains or []) if d.strip()}
        self._custom_qr_fn = qr_fn
        self._cv2_detector: tuple[Any, Any] = (None, None)
        self._cv2_checked = False
        self._cv2_lock = threading.Lock()

    def reload(self, blocked_domains: list[str]) -> None:
        self.blocked_domains = {d.strip().lower() for d in blocked_domains if d.strip()}

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.IMAGE and bool(asset.file_path)

    async def detect(self, asset: Asset) -> list[RiskHit]:
        path = Path(asset.file_path or "")
        if not path.is_file():
            return []

        found, decoded = await asyncio.to_thread(self._scan_sync, str(path))
        if not found:
            return []

        asset.metadata["qr_detected"] = True
        if decoded:
            asset.metadata["qr_content"] = decoded[:200]

        lowered = decoded.lower()
        is_blocked_domain = any(dom in lowered for dom in self.blocked_domains) if decoded else False
        is_external_chat = any(m in lowered for m in _SUSPICIOUS_QR_MARKERS) if decoded else False

        if is_blocked_domain or is_external_chat:
            return [
                RiskHit(
                    detector=self.name,
                    tier=self.tier,
                    asset_id=asset.asset_id,
                    source_path=asset.source_path,
                    category="l1_qr_external_lure",
                    score=0.92,
                    reason=f"L1 二维码检测命中站外导流/高危链接: {decoded[:80]}",
                )
            ]

        # 普通二维码推入灰区（0.62~0.68），交由 L2 视觉大模型结合画面语境判断防误杀
        score = 0.68 if decoded else 0.62
        detail = f"内容={decoded[:60]}" if decoded else "检测到二维码定位特征"
        return [
            RiskHit(
                detector=self.name,
                tier=self.tier,
                asset_id=asset.asset_id,
                source_path=asset.source_path,
                category="l1_qr_code_gray",
                score=score,
                reason=f"L1 检测到图像二维码（{detail}），升级 L2 视觉复判",
            )
        ]

    def _scan_sync(self, image_path: str) -> tuple[bool, str]:
        if self._custom_qr_fn is not None:
            res = self._custom_qr_fn(image_path)
            if res is None:
                return False, ""
            return True, res.strip()

        cv2_mod, detector = self._get_cv2_detector()
        if cv2_mod is not None and detector is not None:
            img = cv2_mod.imread(image_path)
            if img is not None:
                data, points, _ = detector.detectAndDecode(img)
                if data:
                    return True, str(data).strip()
                if points is not None:
                    return True, ""

        if _has_qr_finder_pattern_pillow(image_path):
            return True, ""
        return False, ""

    def _get_cv2_detector(self) -> tuple[Any, Any]:
        if self._cv2_checked:
            return self._cv2_detector
        with self._cv2_lock:
            if self._cv2_checked:
                return self._cv2_detector
            try:
                import cv2  # type: ignore[import-not-found]

                self._cv2_detector = (cv2, cv2.QRCodeDetector())
            except Exception:
                self._cv2_detector = (None, None)
            self._cv2_checked = True
            return self._cv2_detector
