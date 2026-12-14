from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.api.security import TokenBucketRateLimiter, parse_api_keys
from app.core.config import AppSettings

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestGatewayAuthAndRateLimit(unittest.TestCase):
    def test_parse_api_keys_formats(self) -> None:
        self.assertEqual(parse_api_keys(""), {})
        self.assertEqual(parse_api_keys("sk-only"), {"sk-only": "default"})
        self.assertEqual(
            parse_api_keys("feed:sk-111, chat:sk-222"),
            {"sk-111": "feed", "sk-222": "chat"},
        )

    def test_token_bucket_burst_and_refill(self) -> None:
        limiter = TokenBucketRateLimiter(rate_per_sec=10.0, burst=2)
        ok1, rem1, _ = limiter.allow("u1")
        ok2, rem2, _ = limiter.allow("u1")
        ok3, rem3, retry = limiter.allow("u1")
        self.assertTrue(ok1 and ok2)
        self.assertEqual((rem1, rem2), (1, 0))
        self.assertFalse(ok3)
        self.assertEqual(rem3, 0)
        self.assertGreater(retry, 0.0)

        # 等待 0.12s 后应自动补充 >= 1 个令牌恢复放行
        time.sleep(0.12)
        ok4, _, _ = limiter.allow("u1")
        self.assertTrue(ok4)

    def test_multi_tenant_auth_and_isolated_rate_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = AppSettings(
                broker_backend="memory",
                database_url=f"sqlite:///{tmp_path / 'sec.db'}",
                rules_path=RULES_EXAMPLE_PATH,
                work_dir=tmp_path / "work",
                use_mock_l2=False,
                api_keys={"sk-alpha": "tenant_alpha", "sk-beta": "tenant_beta"},
                rate_limit_rps=1.0,
                rate_limit_burst=2,
            )
            app = create_app(settings=settings)
            with TestClient(app) as client:
                # 1. /health 探活接口免鉴权放行
                self.assertEqual(client.get("/health").status_code, 200)

                # 2. 无 Key 或错误 Key 访问业务接口 -> 401
                self.assertEqual(
                    client.post("/api/v1/moderate/sync", json={"payload": "hi"}).status_code,
                    401,
                )
                self.assertEqual(
                    client.post(
                        "/api/v1/moderate/sync",
                        json={"payload": "hi"},
                        headers={"X-API-Key": "wrong-key"},
                    ).status_code,
                    401,
                )

                # 3. 租户 alpha 使用 X-API-Key 消耗完 2 个突发令牌，第 3 次触发 429
                r1 = client.post(
                    "/api/v1/moderate/sync",
                    json={"payload": "msg1"},
                    headers={"X-API-Key": "sk-alpha"},
                )
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.headers["X-Tenant-Id"], "tenant_alpha")
                self.assertEqual(r1.headers["X-RateLimit-Remaining"], "1")

                r2 = client.post(
                    "/api/v1/moderate/sync",
                    json={"payload": "msg2"},
                    headers={"X-API-Key": "sk-alpha"},
                )
                self.assertEqual(r2.status_code, 200)

                r3 = client.post(
                    "/api/v1/moderate/sync",
                    json={"payload": "msg3"},
                    headers={"X-API-Key": "sk-alpha"},
                )
                self.assertEqual(r3.status_code, 429)
                self.assertIn("Retry-After", r3.headers)

                # 4. 租户隔离验证：租户 alpha 触发限流时，租户 beta 用 Bearer Token 依然 200 放行！
                r_beta = client.post(
                    "/api/v1/moderate/sync",
                    json={"payload": "msg_beta"},
                    headers={"Authorization": "Bearer sk-beta"},
                )
                self.assertEqual(r_beta.status_code, 200)
                self.assertEqual(r_beta.headers["X-Tenant-Id"], "tenant_beta")


if __name__ == "__main__":
    unittest.main()
