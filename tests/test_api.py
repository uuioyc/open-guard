from __future__ import annotations

import io
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from app.api.main import create_app

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestModerationAPI(unittest.TestCase):
    def test_sync_async_upload_and_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app = create_app(
                rules_path=RULES_EXAMPLE_PATH,
                db_path=tmp_path / "test.db",
                work_dir=tmp_path / "work",
                use_mock_l2=True,
            )

            # TestClient 的 with 语句会自动触发 lifespan（建表 + 启动后台队列 Worker）
            with TestClient(app) as client:
                # 1. 健康检查
                health = client.get("/health")
                self.assertEqual(health.status_code, 200)
                self.assertEqual(health.json()["rules_version"], "example-1.0.0")

                # 2. 同步快审：私信场景灰区引流 -> 应落入 REVIEW 人工复审队列
                sync_resp = client.post(
                    "/api/v1/moderate/sync",
                    json={"payload": {"title": "私聊加微信 VX:123"}, "scene": "private_chat"},
                )
                self.assertEqual(sync_resp.status_code, 200)
                sync_data = sync_resp.json()
                self.assertEqual(sync_data["report"]["action"], "review")
                self.assertEqual(sync_data["report"]["stages_executed"], ["L0", "L1", "L2"])

                # 3. 查询人工复审队列 (?action=review)
                review_list = client.get("/api/v1/tasks", params={"action": "review"})
                self.assertEqual(review_list.status_code, 200)
                self.assertEqual(len(review_list.json()), 1)
                self.assertEqual(review_list.json()[0]["task_id"], sync_data["task_id"])

                # 4. 异步提交审核任务 -> 秒回 202 + pending -> 后台 Worker 消费完变成 completed
                async_resp = client.post(
                    "/api/v1/moderate/async",
                    json={"payload": "这里是测\u200b试高危词", "queue": "audit.fast"},
                )
                self.assertEqual(async_resp.status_code, 202)
                task_id = async_resp.json()["task_id"]

                # 等待后台异步 Worker 完成（通常几毫秒）
                record = None
                for _ in range(30):
                    r = client.get(f"/api/v1/tasks/{task_id}")
                    self.assertEqual(r.status_code, 200)
                    record = r.json()
                    if record["status"] == "completed":
                        break
                    time.sleep(0.05)

                self.assertIsNotNone(record)
                self.assertEqual(record["status"], "completed")
                self.assertEqual(record["action"], "block")
                self.assertEqual(record["report"]["stages_executed"], ["L0"])

                # 5. 流式上传图片文件（同步模式验证）
                buf = io.BytesIO()
                Image.new("RGB", (80, 60), color=(30, 150, 220)).save(buf, format="PNG")
                buf.seek(0)
                upload_resp = client.post(
                    "/api/v1/moderate/upload",
                    files={"file": ("demo.png", buf, "image/png")},
                    data={"scene": "public_feed", "async_mode": "false"},
                )
                self.assertEqual(upload_resp.status_code, 200)
                up_report = upload_resp.json()["report"]
                self.assertEqual(up_report["action"], "pass")
                self.assertEqual(up_report["asset_tree"]["metadata"]["width"], 80)

                # 6. 接口级【热重载规则】：不重启服务，立刻拦截新暗语
                reload_resp = client.post(
                    "/api/v1/rules/reload",
                    json={
                        "version": "api-hotfix-2",
                        "keywords": [
                            {"word": "新接口暗号", "category": "emergency", "score": 0.99}
                        ],
                    },
                )
                self.assertEqual(reload_resp.status_code, 200)
                self.assertEqual(reload_resp.json()["rules_version"], "api-hotfix-2")

                check_new = client.post(
                    "/api/v1/moderate/sync",
                    json={"payload": "测试新接口暗号是否拦截"},
                )
                self.assertEqual(check_new.status_code, 200)
                self.assertEqual(check_new.json()["report"]["action"], "block")


if __name__ == "__main__":
    unittest.main()
