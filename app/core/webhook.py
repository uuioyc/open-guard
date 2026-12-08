from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any

import httpx

logger = logging.getLogger("openguard.webhook")


def sign_webhook_payload(payload_bytes: bytes, secret: str) -> str:
    """
    计算 HMAC-SHA256 签名（与 GitHub / 抖音开放平台 Webhook 验签标准一致），
    防止伪造审核回调请求。
    """
    digest = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(payload_bytes: bytes, secret: str, signature: str) -> bool:
    """业务方验签辅助函数（使用 compare_digest 防时序攻击）。"""
    expected = sign_webhook_payload(payload_bytes, secret)
    return hmac.compare_digest(expected, signature)


class WebhookNotifier:
    """
    异步审核结果 Webhook 回调通知器：
    - 审核 Worker 完成后向业务方 callback_url 推送 JSON 报告摘要
    - 若配置了 secret，自动附加 X-OpenGuard-Signature 请求头
    - 回调异常仅记录警告，不影响审核任务本身的 completed 状态
    """

    def __init__(
        self,
        secret: str | None = None,
        timeout_sec: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.secret = secret
        self.timeout_sec = timeout_sec
        self._transport = transport

    async def notify(self, callback_url: str, event_payload: dict[str, Any]) -> bool:
        body = json.dumps(event_payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "OpenGuard-Webhook/0.1.0",
        }
        if self.secret:
            headers["X-OpenGuard-Signature"] = sign_webhook_payload(body, self.secret)

        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_sec, transport=self._transport
            ) as client:
                resp = await client.post(callback_url, content=body, headers=headers)
                resp.raise_for_status()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Webhook 回调失败 (%s): %s", callback_url, exc)
            return False
