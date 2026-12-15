from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.core.config import AppSettings
from app.core.webhook import WebhookNotifier

ROOT_DIR = Path(__file__).resolve().parents[1]
RULES_EXAMPLE_PATH = ROOT_DIR / "configs" / "rules.example.json"
SDK_PY_DIR = ROOT_DIR / "sdk" / "python"
if str(SDK_PY_DIR) not in sys.path:
    sys.path.insert(0, str(SDK_PY_DIR))

from openguard_sdk import OpenGuardClient, verify_webhook_signature  # noqa: E402


class TestTenantsAndPythonSDK(unittest.TestCase):
    def test_tenant_crud_per_tenant_rate_limit_default_webhook_and_sdk_3line_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            received_hooks: list[tuple[str, bytes, str]] = []

            async def mock_handler(request: httpx.Request) -> httpx.Response:
                received_hooks.append(
                    (
                        str(request.url),
                        request.content,
                        request.headers.get("X-OpenGuard-Signature", ""),
                    )
                )
                return httpx.Response(200, json={"ok": True})

            webhook_secret = "sdk-test-secret"
            notifier = WebhookNotifier(
                secret=webhook_secret,
                transport=httpx.MockTransport(mock_handler),
            )
            settings = AppSettings(
                broker_backend="memory",
                database_url=f"sqlite:///{tmp_path / 'tenants.db'}",
                rules_path=RULES_EXAMPLE_PATH,
                work_dir=tmp_path / "work",
                use_mock_l2=True,
                enable_embedded_worker=True,
                webhook_secret=webhook_secret,
            )
            app = create_app(settings=settings, webhook_notifier=notifier)

            with TestClient(app) as client:
                # 1. 控制台自助创建租户（独立 API Key + 默认回调 + 专属限流 burst=2）
                cr = client.post(
                    "/api/v1/tenants",
                    json={
                        "name": "短视频评论风控",
                        "default_scene": "public_feed",
                        "webhook_url": "https://biz-tenant.example.com/hook",
                        "rate_limit_rps": 0.5,
                        "rate_limit_burst": 3,
                    },
                )
                self.assertEqual(cr.status_code, 201)
                t_data = cr.json()
                tenant_id = t_data["tenant_id"]
                api_key = t_data["api_key"]
                self.assertTrue(api_key.startswith("og_live_"))

                # 2. 列表接口必须脱敏密钥
                listed = client.get("/api/v1/tenants").json()
                self.assertEqual(len(listed), 1)
                self.assertNotIn("api_key", listed[0])
                self.assertIn("...", listed[0]["api_key_masked"])

                # 3. 携带无效 Key 必须被 401 拒绝
                bad_resp = client.post(
                    "/api/v1/moderate/sync",
                    headers={"X-API-Key": "og_live_invalid_key"},
                    json={"payload": "hello"},
                )
                self.assertEqual(bad_resp.status_code, 401)

                # 4. 使用轻量 Python SDK（绑定真实 FastAPI TestClient 传输层）执行 3 行接入调用！
                def _proxy_to_testclient(request: httpx.Request) -> httpx.Response:
                    r = client.request(
                        method=request.method,
                        url=str(request.url.raw_path, "ascii"),
                        headers=dict(request.headers),
                        content=request.content,
                    )
                    return httpx.Response(
                        status_code=r.status_code, headers=dict(r.headers), content=r.content
                    )

                with OpenGuardClient(
                    "http://testserver",
                    api_key=api_key,
                    transport=httpx.MockTransport(_proxy_to_testclient),
                ) as og:
                    # 第 1 次请求（同步）：正常通过
                    r1 = og.moderate_sync("今天天气真不错")
                    self.assertEqual(r1["report"]["action"], "pass")

                    # 第 2 次请求（异步）：不传 callback_url，自动继承租户默认 webhook_url！
                    job = og.moderate_async("暗藏 测★试高危词")
                    done = og.wait_task(job["task_id"], timeout=3.0, poll_interval=0.05)
                    self.assertEqual(done["status"], "completed")
                    self.assertEqual(done["action"], "block")

                # 验证异步任务自动继承了租户默认 Webhook，且 SDK 验签通过！
                self.assertEqual(len(received_hooks), 1)
                url, body, sig = received_hooks[0]
                self.assertEqual(url, "https://biz-tenant.example.com/hook")
                self.assertTrue(verify_webhook_signature(body, webhook_secret, sig))

                # 5. 验证专属令牌桶限流（burst=3 已被前面 sync/async/get_task 消耗完，紧接着应触发 429）
                limited = None
                for i in range(3):
                    resp = client.post(
                        "/api/v1/moderate/sync",
                        headers={"X-API-Key": api_key},
                        json={"payload": f"突发限流测试_{i}"},
                    )
                    if resp.status_code == 429:
                        limited = resp
                        break
                self.assertIsNotNone(limited)
                assert limited is not None
                self.assertEqual(limited.status_code, 429)
                self.assertEqual(limited.headers.get("X-Tenant-Id"), tenant_id)

                # 6. 吊销租户后，该 Key 立刻失效返回 401
                del_resp = client.delete(f"/api/v1/tenants/{tenant_id}")
                self.assertEqual(del_resp.status_code, 200)
                after_revoke = client.post(
                    "/api/v1/moderate/sync",
                    headers={"X-API-Key": api_key},
                    json={"payload": "吊销后尝试调用"},
                )
                self.assertEqual(after_revoke.status_code, 401)


if __name__ == "__main__":
    unittest.main()
