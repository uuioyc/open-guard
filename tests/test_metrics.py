from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.core.config import AppSettings

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestPrometheusMetrics(unittest.TestCase):
    def test_metrics_endpoint_tracks_funnel_cache_latency_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = AppSettings(
                broker_backend="memory",
                database_url=f"sqlite:///{tmp_path / 'm.db'}",
                rules_path=RULES_EXAMPLE_PATH,
                work_dir=tmp_path / "work",
                use_mock_l2=True,
                api_keys={"sk-metrics": "ops"},
                rate_limit_rps=100.0,
                rate_limit_burst=20,
            )
            app = create_app(settings=settings)
            headers = {"X-API-Key": "sk-metrics"}

            with TestClient(app) as client:
                # 1. 触发一次 401 鉴权失败（应记入 auth_rejected）
                self.assertEqual(
                    client.post("/api/v1/moderate/sync", json={"payload": "x"}).status_code,
                    401,
                )

                # 2. 第 1 次正常文本 -> 走 L0（省掉 L2）
                client.post("/api/v1/moderate/sync", json={"payload": "今天很开心"}, headers=headers)
                # 3. 第 2 次相同文本 -> 命中 CACHE（省掉 L0+L2）
                client.post("/api/v1/moderate/sync", json={"payload": "今天很开心"}, headers=headers)
                # 4. 第 3 次灰区导流 -> 触发 L0 -> L2
                client.post(
                    "/api/v1/moderate/sync",
                    json={"payload": "私聊加微信 VX:123"},
                    headers=headers,
                )

                # 校验 JSON 指标摘要
                summary = client.get("/api/v1/metrics/summary", headers=headers).json()
                self.assertEqual(summary["total_moderations"], 3)
                self.assertEqual(summary["cache_hits"], 1)
                self.assertEqual(summary["cache_misses"], 2)
                self.assertAlmostEqual(summary["l2_saved_ratio"], 2 / 3, places=3)
                self.assertEqual(summary["security"]["auth_rejected"], 1)
                self.assertGreaterEqual(summary["latency_ms"]["p99"], 0.0)

                # 校验标准 Prometheus /metrics 文本输出（免鉴权供 Prometheus 抓取）
                prom = client.get("/metrics")
                self.assertEqual(prom.status_code, 200)
                self.assertIn("openguard_moderations_total 3", prom.text)
                self.assertIn('openguard_stage_total{stage="CACHE"} 1', prom.text)
                self.assertIn('openguard_stage_total{stage="L2"} 1', prom.text)
                self.assertIn("openguard_l2_saved_ratio", prom.text)
                self.assertIn('openguard_latency_ms{quantile="0.99"}', prom.text)
                self.assertIn('openguard_gateway_security_total{reason="auth_rejected"} 1', prom.text)


if __name__ == "__main__":
    unittest.main()
