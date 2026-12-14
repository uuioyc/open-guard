from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestRulesPersistenceAcrossRestart(unittest.TestCase):
    def test_rules_and_history_survive_service_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_file = tmp_path / "persist.db"
            work_dir = tmp_path / "work"

            # 1. 第一次启动服务：通过 API 热更新一条新词条
            app_v1 = create_app(
                rules_path=RULES_EXAMPLE_PATH,
                db_path=db_file,
                work_dir=work_dir,
                use_mock_l2=False,
            )
            with TestClient(app_v1) as client1:
                reload_resp = client1.post(
                    "/api/v1/rules/reload",
                    json={
                        "version": "persisted-2.0",
                        "keywords": [
                            {"word": "重启不丢暗语", "category": "persisted", "score": 0.96}
                        ],
                    },
                )
                self.assertEqual(reload_resp.status_code, 200)

                hist = client1.get("/api/v1/rules/history").json()
                self.assertEqual(len(hist), 2)  # bootstrap + api_reload
                self.assertEqual(hist[0]["version"], "persisted-2.0")
                self.assertEqual(hist[0]["updated_by"], "api_reload")
                self.assertEqual(hist[1]["updated_by"], "bootstrap")

            # 2. 模拟服务完全重启（创建全新 app_v2 实例，指向同一个数据库文件）
            app_v2 = create_app(
                rules_path=RULES_EXAMPLE_PATH,
                db_path=db_file,
                work_dir=work_dir,
                use_mock_l2=False,
            )
            with TestClient(app_v2) as client2:
                # 验证启动时自动从数据库恢复了 persisted-2.0，而不是退回示例文件！
                health = client2.get("/health").json()
                self.assertEqual(health["rules_version"], "persisted-2.0")

                check = client2.post(
                    "/api/v1/moderate/sync",
                    json={"payload": "验证重启不丢暗语是否依然被拦截"},
                )
                self.assertEqual(check.status_code, 200)
                self.assertEqual(check.json()["report"]["action"], "block")


if __name__ == "__main__":
    unittest.main()
