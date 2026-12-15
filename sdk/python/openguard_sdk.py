"""OpenGuard 轻量 Python SDK（3 行接入全模态内容安全审核服务）。"""

from __future__ import annotations

import hashlib
import hmac
import time
from pathlib import Path
from typing import Any

import httpx


def verify_webhook_signature(payload_bytes: bytes, secret: str, signature: str) -> bool:
    """业务回调验签辅助方法（校验 X-OpenGuard-Signature 请求头，防伪造回调）。"""
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), payload_bytes, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature or "")


class OpenGuardClient:
    """
    OpenGuard 同步/异步审核客户端：
    示例（3 行接入）：
        og = OpenGuardClient("http://127.0.0.1:8000", api_key="og_live_xxx")
        res = og.moderate_sync("测试评论内容")
        print(res["report"]["action"])
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        headers = {"X-API-Key": api_key} if api_key else {}
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OpenGuardClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def moderate_sync(
        self,
        payload: Any,
        *,
        scene: str = "public_feed",
        force_deep: bool = False,
    ) -> dict[str, Any]:
        """同步快审（适合评论/弹幕/私信，先审后发，毫秒级返回）。"""
        resp = self._client.post(
            "/api/v1/moderate/sync",
            json={"payload": payload, "scene": scene, "force_deep": force_deep},
        )
        resp.raise_for_status()
        return resp.json()

    def moderate_async(
        self,
        payload: Any,
        *,
        scene: str = "public_feed",
        queue: str = "audit.fast",
        force_deep: bool = False,
        callback_url: str | None = None,
    ) -> dict[str, Any]:
        """异步投递审核（适合远程 OSS 视频 URL / 长图文，审完自动推送 Webhook）。"""
        body: dict[str, Any] = {
            "payload": payload,
            "scene": scene,
            "queue": queue,
            "force_deep": force_deep,
        }
        if callback_url:
            body["callback_url"] = callback_url
        resp = self._client.post("/api/v1/moderate/async", json=body)
        resp.raise_for_status()
        return resp.json()

    def moderate_file(
        self,
        file_path: str | Path,
        *,
        scene: str = "public_feed",
        async_mode: bool = True,
        force_deep: bool = False,
        callback_url: str | None = None,
    ) -> dict[str, Any]:
        """流式上传本地图片 / 音频 / 视频 / CSV / PDF 文件审核。"""
        p = Path(file_path)
        data: dict[str, str] = {
            "scene": scene,
            "async_mode": str(async_mode).lower(),
            "force_deep": str(force_deep).lower(),
        }
        if callback_url:
            data["callback_url"] = callback_url
        with open(p, "rb") as f:
            resp = self._client.post(
                "/api/v1/moderate/upload",
                files={"file": (p.name, f)},
                data=data,
            )
        resp.raise_for_status()
        return resp.json()

    def get_task(self, task_id: str) -> dict[str, Any]:
        resp = self._client.get(f"/api/v1/tasks/{task_id}")
        resp.raise_for_status()
        return resp.json()

    def wait_task(
        self, task_id: str, *, timeout: float = 30.0, poll_interval: float = 0.2
    ) -> dict[str, Any]:
        """轮询等待异步任务完成并返回最终报告。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            data = self.get_task(task_id)
            if data.get("status") in {"completed", "failed"}:
                return data
            time.sleep(poll_interval)
        raise TimeoutError(f"OpenGuard task {task_id} timed out after {timeout}s")
