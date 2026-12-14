from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from app.core.models import Action, Asset, Modality, ModerationReport
from app.mq import AuditJob, InMemoryTaskBroker, KafkaTaskBroker, create_broker
from app.storage import PostgresAuditRepository, SQLiteAuditRepository, TaskStatus, create_repository


@dataclass
class FakeKafkaRecord:
    key: bytes
    value: bytes


class FakeKafkaCluster:
    """极简内存模拟 Kafka Topic，用于在不启 JVM Kafka 的 Windows 环境验证全部 Kafka 逻辑。"""

    def __init__(self) -> None:
        self.topics: dict[str, list[FakeKafkaRecord]] = {}

    async def send_and_wait(self, topic: str, key: bytes, value: bytes) -> None:
        self.topics.setdefault(topic, []).append(FakeKafkaRecord(key=key, value=value))

    async def stop(self) -> None:
        pass


class FakeKafkaConsumer:
    def __init__(self, cluster: FakeKafkaCluster, topic: str) -> None:
        self.cluster = cluster
        self.topic = topic
        self.offset = 0
        self.commit_count = 0

    async def getmany(self, timeout_ms: int = 500, max_records: int = 10):
        records = self.cluster.topics.get(self.topic, [])
        if self.offset < len(records):
            batch = records[self.offset : self.offset + max_records]
            self.offset += len(batch)
            return {(self.topic, 0): batch}
        await asyncio.sleep(0.02)
        return {}

    async def commit(self) -> None:
        self.commit_count += 1

    async def stop(self) -> None:
        pass


class TestDriversAndFactory(unittest.IsolatedAsyncioTestCase):
    def test_factory_switches_drivers_by_config(self) -> None:
        self.assertIsInstance(create_broker("memory"), InMemoryTaskBroker)
        self.assertIsInstance(create_broker("kafka"), KafkaTaskBroker)
        self.assertIsInstance(create_repository("sqlite:///tmp/a.db"), SQLiteAuditRepository)
        self.assertIsInstance(
            create_repository("postgresql://u:p@localhost:5432/db"), PostgresAuditRepository
        )

    async def test_kafka_broker_manual_commit_retry_dlq_and_events(self) -> None:
        cluster = FakeKafkaCluster()
        fast_consumer = FakeKafkaConsumer(cluster, "audit.fast")
        heavy_consumer = FakeKafkaConsumer(cluster, "audit.heavy")

        broker = KafkaTaskBroker(
            producer=cluster,
            consumers={"audit.fast": fast_consumer, "audit.heavy": heavy_consumer},
        )
        processed: list[str] = []

        async def flaky_handler(job: AuditJob) -> None:
            if job.task_id == "bad_video":
                raise RuntimeError("模拟视频解码超时")
            processed.append(job.task_id)
            await broker.publish_event({"event": "audit.completed", "task_id": job.task_id})

        await broker.start(flaky_handler)
        try:
            await broker.publish(AuditJob(task_id="ok_text", queue="audit.fast", payload="hello"))
            await broker.publish(
                AuditJob(task_id="bad_video", queue="audit.heavy", payload="x.mp4", max_retries=1)
            )

            for _ in range(40):
                if "ok_text" in processed and len(cluster.topics.get("audit.dlq", [])) == 1:
                    break
                await asyncio.sleep(0.02)
        finally:
            await broker.stop()

        # 1. 正常快任务完成，且手动 commit 了 Offset，并向 audit.events 广播了事件
        self.assertEqual(processed, ["ok_text"])
        self.assertEqual(fast_consumer.commit_count, 1)
        self.assertEqual(len(cluster.topics.get("audit.events", [])), 1)
        ev = json.loads(cluster.topics["audit.events"][0].value.decode("utf-8"))
        self.assertEqual(ev["task_id"], "ok_text")

        # 2. 失败重任务经过初次 + 1次重试（共 2 次手动 commit），最终投递到死信 Topic audit.dlq
        self.assertEqual(heavy_consumer.commit_count, 2)
        self.assertEqual(len(broker.dead_letter_queue), 1)
        self.assertEqual(broker.dead_letter_queue[0][0].task_id, "bad_video")
        self.assertEqual(cluster.topics["audit.dlq"][0].key, b"bad_video")

    async def test_postgres_repository_uses_connection_pool_and_single_write(self) -> None:
        executed_sql: list[str] = []

        class FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql: str, params=None):
                executed_sql.append(sql.strip())

        class FakeConn:
            def __init__(self) -> None:
                self.commits = 0

            def cursor(self):
                return FakeCursor()

            def commit(self) -> None:
                self.commits += 1

        class FakePool:
            def __init__(self) -> None:
                self.borrows = 0
                self.closed = False
                self.conn = FakeConn()

            @contextmanager
            def connection(self):
                self.borrows += 1
                yield self.conn

            def close(self) -> None:
                self.closed = True

        pool = FakePool()
        repo = PostgresAuditRepository("postgresql://u:p@localhost:5432/db", pool=pool)
        report = ModerationReport(
            action=Action.PASS,
            risk_score=0.0,
            scene="public_feed",
            summary="正常",
            stages_executed=["L0"],
            asset_tree=Asset(modality=Modality.TEXT, source_path="$", content="ok"),
        )
        await repo.save_completed_task("t_pg_1", "sync", "public_feed", report, "v1")
        self.assertEqual(pool.borrows, 1)
        self.assertEqual(pool.conn.commits, 1)
        self.assertEqual(len(executed_sql), 1)
        self.assertTrue(executed_sql[0].startswith("INSERT INTO audit_tasks"))

        await repo.close()
        self.assertTrue(pool.closed)

    async def test_sqlite_repository_single_write_completed_and_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = SQLiteAuditRepository(Path(tmp) / "single_write.db")
            await repo.init_db()
            report = ModerationReport(
                action=Action.BLOCK,
                risk_score=0.95,
                scene="public_feed",
                summary="拦截",
                stages_executed=["L0"],
                asset_tree=Asset(modality=Modality.TEXT, source_path="$", content="bad"),
            )
            await repo.save_completed_task("t_ok", "sync", "public_feed", report, "v1")
            await repo.save_failed_task("t_err", "sync", "public_feed", "boom")

            ok_rec = await repo.get_task("t_ok")
            err_rec = await repo.get_task("t_err")
            self.assertIsNotNone(ok_rec)
            assert ok_rec is not None
            self.assertEqual(ok_rec.status, TaskStatus.COMPLETED)
            self.assertEqual(ok_rec.action, Action.BLOCK)
            self.assertIsNotNone(ok_rec.report)

            self.assertIsNotNone(err_rec)
            assert err_rec is not None
            self.assertEqual(err_rec.status, TaskStatus.FAILED)
            self.assertEqual(err_rec.error, "boom")


if __name__ == "__main__":
    unittest.main()
