from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import dataclass

from app.mq import AuditJob, InMemoryTaskBroker, KafkaTaskBroker, create_broker
from app.storage import PostgresAuditRepository, SQLiteAuditRepository, create_repository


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


if __name__ == "__main__":
    unittest.main()
