from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from app.core.models import Action
from app.core.pipeline import create_pipeline_from_rules
from app.core.rules import KeywordRule, RulesConfig
from app.mq import InMemoryTaskBroker, KafkaTaskBroker


@dataclass
class _FakeRecord:
    key: bytes
    value: bytes


class _FakeKafkaCluster:
    """模拟多消费者组同时订阅同一个 audit.rules.sync Topic（异组扇出广播）。"""

    def __init__(self) -> None:
        self.topics: dict[str, list[_FakeRecord]] = {}

    async def send_and_wait(self, topic: str, key: bytes, value: bytes) -> None:
        self.topics.setdefault(topic, []).append(_FakeRecord(key=key, value=value))

    async def stop(self) -> None:
        pass


class _IndependentGroupConsumer:
    """每个 Worker 实例持有自己独立的 offset，互不干扰，都能收到全量广播消息。"""

    def __init__(self, cluster: _FakeKafkaCluster, topic: str) -> None:
        self.cluster = cluster
        self.topic = topic
        self.offset = 0

    async def getmany(self, timeout_ms: int = 500, max_records: int = 10):
        records = self.cluster.topics.get(self.topic, [])
        if self.offset < len(records):
            batch = records[self.offset : self.offset + max_records]
            self.offset += len(batch)
            return {(self.topic, 0): batch}
        await asyncio.sleep(0.02)
        return {}

    async def stop(self) -> None:
        pass


class TestMultiWorkerRuleSyncBroadcast(unittest.IsolatedAsyncioTestCase):
    async def test_kafka_rule_sync_fanout_reloads_all_independent_workers(self) -> None:
        cluster = _FakeKafkaCluster()

        # 模拟 1 个 API 网关生产者 + 2 个独立 Worker 容器（worker-fast & worker-heavy）
        api_broker = KafkaTaskBroker(producer=cluster)
        worker_fast_broker = KafkaTaskBroker(
            producer=cluster,
            rule_sync_consumer=_IndependentGroupConsumer(cluster, "audit.rules.sync"),
        )
        worker_heavy_broker = KafkaTaskBroker(
            producer=cluster,
            rule_sync_consumer=_IndependentGroupConsumer(cluster, "audit.rules.sync"),
        )

        init_rules = RulesConfig(version="v1.0")
        pipeline_fast = create_pipeline_from_rules(init_rules, use_mock_l2=False)
        pipeline_heavy = create_pipeline_from_rules(init_rules, use_mock_l2=False)

        async def reload_fast(r: RulesConfig) -> None:
            pipeline_fast.reload_rules(r)

        async def reload_heavy(r: RulesConfig) -> None:
            pipeline_heavy.reload_rules(r)

        await worker_fast_broker.start_rule_sync(reload_fast)
        await worker_heavy_broker.start_rule_sync(reload_heavy)
        try:
            # 1. API 广播一次紧急新规则到 audit.rules.sync
            hotfix = RulesConfig(
                version="v1.1-cluster-hotfix",
                keywords=[KeywordRule(word="全集群紧急暗语", category="emergency", score=0.98)],
            )
            await api_broker.publish_rule_update(hotfix)

            # 等待两个独立 Worker 同时完成热重载
            for _ in range(40):
                if (
                    pipeline_fast.rules_version == "v1.1-cluster-hotfix"
                    and pipeline_heavy.rules_version == "v1.1-cluster-hotfix"
                ):
                    break
                await asyncio.sleep(0.02)
        finally:
            await worker_fast_broker.stop()
            await worker_heavy_broker.stop()

        # 2. 验证两个独立 Worker 都收到了同一份广播并立刻开始拦截新暗语！
        self.assertEqual(pipeline_fast.rules_version, "v1.1-cluster-hotfix")
        self.assertEqual(pipeline_heavy.rules_version, "v1.1-cluster-hotfix")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rep_fast = await pipeline_fast.moderate("测试全集群紧急暗语", work_dir=tmp_path / "f")
            rep_heavy = await pipeline_heavy.moderate("测试全集群紧急暗语", work_dir=tmp_path / "h")
            self.assertEqual(rep_fast.action, Action.BLOCK)
            self.assertEqual(rep_heavy.action, Action.BLOCK)

    async def test_inmemory_broker_rule_sync_fanout(self) -> None:
        broker = InMemoryTaskBroker()
        received: list[str] = []

        async def h1(r: RulesConfig) -> None:
            received.append(f"w1:{r.version}")

        async def h2(r: RulesConfig) -> None:
            received.append(f"w2:{r.version}")

        await broker.start_rule_sync(h1)
        await broker.start_rule_sync(h2)
        await broker.publish_rule_update(RulesConfig(version="mem-v2"))
        self.assertEqual(received, ["w1:mem-v2", "w2:mem-v2"])


if __name__ == "__main__":
    unittest.main()
