from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import create_app
from app.core.config import AppSettings
from app.mq import AuditJob, InMemoryTaskBroker
from app.workers import parse_queues

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestStandaloneWorkerDecoupling(unittest.IsolatedAsyncioTestCase):
    def test_standalone_worker_clean_subprocess_import(self) -> None:
        """
        回归测试：在全新干净进程里直接导入 app.workers.runner（不预先导入 app.api），
        防止 app.core -> app.api 逆向依赖导致独立 Worker 容器启动时触发循环导入崩溃。
        """
        proc = subprocess.run(
            [sys.executable, "-c", "import app.workers.runner; print('ok')"],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"独立 Worker 导入失败:\n{proc.stderr}")
        self.assertIn("ok", proc.stdout)

    def test_parse_queues_validation(self) -> None:
        self.assertEqual(parse_queues("audit.fast"), ("audit.fast",))
        self.assertEqual(parse_queues("audit.fast, audit.heavy"), ("audit.fast", "audit.heavy"))
        with self.assertRaises(ValueError):
            parse_queues("audit.unknown")

    async def test_worker_topic_isolation_only_consumes_subscribed_queue(self) -> None:
        broker = InMemoryTaskBroker()
        consumed: list[str] = []

        async def handler(job: AuditJob) -> None:
            consumed.append(job.task_id)

        # 只订阅 audit.fast，验证 audit.heavy 里的重任务不会被抢占
        await broker.start(handler, queues=("audit.fast",))
        try:
            await broker.publish(AuditJob(task_id="fast_1", queue="audit.fast", payload="hi"))
            await broker.publish(AuditJob(task_id="heavy_1", queue="audit.heavy", payload="v.mp4"))
            for _ in range(30):
                if "fast_1" in consumed:
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.05)
        finally:
            await broker.stop()

        self.assertEqual(consumed, ["fast_1"])

    def test_api_pure_gateway_mode_leaves_job_pending_for_external_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = AppSettings(
                broker_backend="memory",
                database_url=f"sqlite:///{tmp_path / 'gw.db'}",
                rules_path=RULES_EXAMPLE_PATH,
                work_dir=tmp_path / "work",
                enable_embedded_worker=False,
            )
            app = create_app(settings=settings)
            with TestClient(app) as client:
                resp = client.post(
                    "/api/v1/moderate/async",
                    json={"payload": "纯网关模式测试", "queue": "audit.fast"},
                )
                self.assertEqual(resp.status_code, 202)
                task_id = resp.json()["task_id"]

                # 因为关闭了嵌入式 Worker，任务应安静留在 pending 状态等待外部独立 Worker 消费
                status = client.get(f"/api/v1/tasks/{task_id}").json()
                self.assertEqual(status["status"], "pending")


if __name__ == "__main__":
    unittest.main()
