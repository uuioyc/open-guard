from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.core.webhook import (
    WebhookNotifier,
    sign_webhook_payload,
    verify_webhook_signature,
)

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestWebhookCallback(unittest.TestCase):
    def test_hmac_signature_and_verification(self) -> None:
        body = b'{"event":"audit.completed","action":"block"}'
        sig = sign_webhook_payload(body, "my-secret")
        self.assertTrue(sig.startswith("sha256="))
        self.assertTrue(verify_webhook_signature(body, "my-secret", sig))
        self.assertFalse(verify_webhook_signature(body, "wrong-secret", sig))
        self.assertFalse(verify_webhook_signature(body + b"tampered", "my-secret", sig))

    def test_async_moderation_triggers_signed_webhook_callback(self) -> None:
        received: list[tuple[bytes, str]] = []

        def mock_handler(request: httpx.Request) -> httpx.Response:
            received.append((request.content, request.headers.get("X-OpenGuard-Signature", "")))
            return httpx.Response(200, json={"ok": True})

        notifier = WebhookNotifier(
            secret="prod-webhook-key",
            transport=httpx.MockTransport(mock_handler),
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app = create_app(
                rules_path=RULES_EXAMPLE_PATH,
                db_path=tmp_path / "wh.db",
                work_dir=tmp_path / "work",
                use_mock_l2=True,
                webhook_notifier=notifier,
            )

            with TestClient(app) as client:
                resp = client.post(
                    "/api/v1/moderate/async",
                    json={
                        "payload": "这里是测\u200b试高危词",
                        "queue": "audit.fast",
                        "callback_url": "https://biz.example.com/hooks/openguard",
                    },
                )
                self.assertEqual(resp.status_code, 202)
                task_id = resp.json()["task_id"]

                for _ in range(40):
                    if received:
                        break
                    time.sleep(0.05)

                self.assertEqual(len(received), 1)
                raw_body, sig = received[0]
                self.assertTrue(verify_webhook_signature(raw_body, "prod-webhook-key", sig))
                data = json.loads(raw_body.decode("utf-8"))
                self.assertEqual(data["task_id"], task_id)
                self.assertEqual(data["action"], "block")


if __name__ == "__main__":
    unittest.main()
