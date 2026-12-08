from __future__ import annotations

from app.mq.broker import AuditJob, BaseTaskBroker, InMemoryTaskBroker, QueueName
from app.mq.kafka_broker import KafkaTaskBroker


def create_broker(
    backend: str = "memory",
    kafka_bootstrap_servers: str = "localhost:9092",
) -> BaseTaskBroker:
    """根据配置自动选择内存队列（本地开发）或 Kafka（生产环境）。"""
    if backend == "kafka":
        return KafkaTaskBroker(bootstrap_servers=kafka_bootstrap_servers)
    return InMemoryTaskBroker()


__all__ = [
    "AuditJob",
    "BaseTaskBroker",
    "InMemoryTaskBroker",
    "KafkaTaskBroker",
    "QueueName",
    "create_broker",
]
