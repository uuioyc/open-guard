from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.core.config import AppSettings
from app.core.webhook import WebhookNotifier

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestAutomationCommunityDemo(unittest.TestCase):
    def _wait_post_status(
        self, client: TestClient, post_id: str, expected: str, timeout: float = 4.0
    ) -> dict:
        deadline = time.time() + timeout
        last_post: dict = {}
        while time.time() < deadline:
            state = client.get("/demo/api/state").json()
            for p in state["posts"]:
                if p["post_id"] == post_id:
                    last_post = p
                    if p["status"] == expected:
                        return p
            time.sleep(0.05)
        self.fail(f"帖子 {post_id} 未在规定时间内变为 {expected}，当前状态: {last_post}")

    def test_full_automated_community_loop_with_hmac_webhook_and_review_recallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            secret = "demo-hmac-secret-2026"
            notifier = WebhookNotifier(secret=secret)
            settings = AppSettings(
                broker_backend="memory",
                database_url=f"sqlite:///{tmp_path / 'demo.db'}",
                rules_path=RULES_EXAMPLE_PATH,
                work_dir=tmp_path / "work",
                use_mock_l2=True,
                enable_embedded_worker=True,
                webhook_secret=secret,
            )
            app = create_app(settings=settings, webhook_notifier=notifier)
            # 让异步 Worker 的真实 HTTP Webhook 回调直达进程内 FastAPI /demo/api/webhook
            notifier._transport = httpx.ASGITransport(app=app)

            with TestClient(app) as client:
                # 1. 访问自动化演示页
                page = client.get("/demo")
                self.assertEqual(page.status_code, 200)
                self.assertIn("OpenFeed", page.text)

                # 2. 伪造无签名的 Webhook 回调必须被 401 拒绝
                forged = client.post(
                    "/demo/api/webhook",
                    json={"event": "audit.completed", "task_id": "fake", "action": "pass"},
                )
                self.assertEqual(forged.status_code, 401)

                # 3. 发布正常帖 -> 异步审核 -> HMAC 签名 Webhook 自动上架
                r_safe = client.post(
                    "/demo/api/posts",
                    data={"author": "小王", "title": "公园风景", "content": "周末秋游非常开心"},
                )
                self.assertEqual(r_safe.status_code, 202)
                safe_post_id = r_safe.json()["post"]["post_id"]
                safe_post = self._wait_post_status(client, safe_post_id, "published")
                self.assertEqual(safe_post["action"], "pass")

                # 4. 在正常帖下发表评论：正常评论同步放行，对抗评论当场强拦截
                c_ok = client.post(
                    f"/demo/api/posts/{safe_post_id}/comments",
                    json={"author": "路人A", "content": "拍得真好看！"},
                ).json()
                self.assertTrue(c_ok["accepted"])
                self.assertEqual(c_ok["comment"]["status"], "published")

                c_bad = client.post(
                    f"/demo/api/posts/{safe_post_id}/comments",
                    json={"author": "黑产B", "content": "福利：测 ★ 试 - 高 _ 危 ♥ 词"},
                ).json()
                self.assertFalse(c_bad["accepted"])
                self.assertEqual(c_bad["action"], "block")

                # 5. 发布 L1 新型刷单引流帖 -> 异步 L1 短路 -> Webhook 自动下架
                r_scam = client.post(
                    "/demo/api/posts",
                    data={
                        "author": "灰产C",
                        "title": "日结兼职",
                        "content": "点赞兼职日结高额返利，加微信号 vip889966 领取内部名额",
                    },
                )
                self.assertEqual(r_scam.status_code, 202)
                scam_post = self._wait_post_status(client, r_scam.json()["post"]["post_id"], "taken_down")
                self.assertEqual(scam_post["action"], "block")
                self.assertEqual(scam_post["stages"], ["L0", "L1"])

                # 6. 发布私信灰区帖 -> 落入 pending_review -> 人审改判 PASS -> 二次回调自动上架！
                r_rev = client.post(
                    "/demo/api/posts",
                    data={
                        "author": "客服D",
                        "title": "资料咨询",
                        "content": "完整资料私聊加微信 VX:123",
                        "scene": "private_chat",
                    },
                )
                self.assertEqual(r_rev.status_code, 202)
                rev_post_id = r_rev.json()["post"]["post_id"]
                rev_task_id = r_rev.json()["task_id"]
                self._wait_post_status(client, rev_post_id, "pending_review")

                # 人工复审台点击放行 -> 触发 audit.reviewed 二次 Webhook 回调
                review_resp = client.post(
                    f"/api/v1/tasks/{rev_task_id}/review",
                    json={"decision": "pass", "reviewer_note": "核实为正规客服账号，准予恢复上架"},
                )
                self.assertEqual(review_resp.status_code, 200)
                recovered = self._wait_post_status(client, rev_post_id, "published")
                self.assertIn("人工复审: PASS", recovered["summary"])

                # 7. 模拟流量破 10 万触发 L2 深度回捞
                r_viral = client.post(f"/demo/api/posts/{safe_post_id}/viral-reaudit")
                self.assertEqual(r_viral.status_code, 202)
                self.assertGreaterEqual(r_viral.json()["views"], 100000)
                viral_done = self._wait_post_status(client, safe_post_id, "published")
                self.assertIn("L2", viral_done["stages"])

                # 验证 Webhook 事件流全部验签通过且包含 audit.reviewed
                events = client.get("/demo/api/state").json()["webhook_events"]
                self.assertTrue(all(e["signature_verified"] is True for e in events))
                self.assertTrue(any(e["event"] == "audit.reviewed" for e in events))


if __name__ == "__main__":
    unittest.main()
