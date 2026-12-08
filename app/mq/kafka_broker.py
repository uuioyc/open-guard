from __future__ import annotations

import asyncio
import json
from typing import Any

from app.mq.broker import AuditJob, BaseTaskBroker, JobHandler, QueueName


class KafkaTaskBroker(BaseTaskBroker):
    """
    生产级 Kafka 异步 MQ 驱动（基于 aiokafka）：
    完整体现大厂 Kafka 5 个核心工程规范：
    1. Topic 隔离：audit.fast / audit.heavy 两条业务 Topic，互不阻塞
    2. 分区键（Partition Key）：按 task_id 哈希路由，确保同一任务有序
    3. 关闭自动提交（enable_auto_commit=False）+ 手动 commit()：
       只有业务处理完毕（或转入重试/死信）后才推进 Offset，防止 Worker 崩溃丢消息！
    4. 消费者组（group_id）：以后多台服务器同组启动即可自动分摊分区横向扩容
    5. 失败重试 + 死信主题（audit.dlq）：避免一条毒丸消息卡死整条分区
    """

    def __init__(
        self,
        bootstrap_servers: str = "localhost:9092",
        group_id: str = "openguard-workers",
        dlq_topic: str = "audit.dlq",
        events_topic: str = "audit.events",
        producer: Any = None,
        consumers: dict[QueueName, Any] | None = None,
    ) -> None:
        self.bootstrap_servers = bootstrap_servers
        self.group_id = group_id
        self.dlq_topic = dlq_topic
        self.events_topic = events_topic

        # 允许测试时注入假 Producer/Consumer，生产环境自动创建真实 aiokafka 实例
        self._producer = producer
        self._consumers: dict[QueueName, Any] = dict(consumers) if consumers else {}
        self._workers: list[asyncio.Task[None]] = []
        self._running = False
        self.dead_letter_queue: list[tuple[AuditJob, str]] = []

    def _import_aiokafka(self):
        try:
            from aiokafka import AIOKafkaConsumer, AIOKafkaProducer  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "使用 Kafka MQ 需要安装可选依赖: pip install -e '.[prod]'"
            ) from exc
        return AIOKafkaProducer, AIOKafkaConsumer

    async def _ensure_producer(self) -> Any:
        if self._producer is None:
            AIOKafkaProducer, _ = self._import_aiokafka()
            self._producer = AIOKafkaProducer(
                bootstrap_servers=self.bootstrap_servers,
                acks="all",  # 等待副本确认，保证高可靠不丢消息
            )
            await self._producer.start()
        return self._producer

    async def publish(self, job: AuditJob) -> None:
        producer = await self._ensure_producer()
        await producer.send_and_wait(
            topic=job.queue,
            key=job.task_id.encode("utf-8"),
            value=job.model_dump_json().encode("utf-8"),
        )

    async def publish_event(self, event: dict[str, Any]) -> None:
        """
        广播审核完成事件到 audit.events：
        体现 Kafka 的“异组广播”优势——业务回调、风控大盘、AI 数据飞轮各自建不同 Consumer Group 订阅！
        """
        producer = await self._ensure_producer()
        key = str(event.get("task_id", "event")).encode("utf-8")
        await producer.send_and_wait(
            topic=self.events_topic,
            key=key,
            value=json.dumps(event, ensure_ascii=False).encode("utf-8"),
        )

    async def start(
        self,
        handler: JobHandler,
        queues: tuple[QueueName, ...] = ("audit.fast", "audit.heavy"),
    ) -> None:
        if self._running:
            return
        await self._ensure_producer()

        if not self._consumers:
            _, AIOKafkaConsumer = self._import_aiokafka()
            for topic in queues:
                consumer = AIOKafkaConsumer(
                    topic,
                    bootstrap_servers=self.bootstrap_servers,
                    group_id=f"{self.group_id}-{topic}",
                    enable_auto_commit=False,   # 关键：关闭自动提交，防止消息丢失
                    auto_offset_reset="earliest",
                )
                await consumer.start()
                self._consumers[topic] = consumer

        self._running = True
        for topic, consumer in self._consumers.items():
            if topic not in queues:
                continue
            worker = asyncio.create_task(
                self._consume_loop(topic, consumer, handler),
                name=f"kafka-worker-{topic}",
            )
            self._workers.append(worker)

    async def stop(self) -> None:
        self._running = False
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

        for consumer in self._consumers.values():
            if hasattr(consumer, "stop"):
                await consumer.stop()
        self._consumers.clear()

        if self._producer is not None and hasattr(self._producer, "stop"):
            await self._producer.stop()
            self._producer = None

    async def _consume_loop(
        self, topic: QueueName, consumer: Any, handler: JobHandler
    ) -> None:
        while self._running:
            # 批量拉取（timeout_ms 避免无消息时死等无法优雅退出）
            batches = await consumer.getmany(timeout_ms=500, max_records=10)
            if not batches:
                continue

            for _tp, records in batches.items():
                for record in records:
                    raw = (
                        record.value.decode("utf-8")
                        if isinstance(record.value, (bytes, bytearray))
                        else str(record.value)
                    )
                    job = AuditJob.model_validate_json(raw)
                    await self._handle_record(topic, consumer, job, handler)

    async def _handle_record(
        self, topic: QueueName, consumer: Any, job: AuditJob, handler: JobHandler
    ) -> None:
        producer = await self._ensure_producer()
        try:
            await handler(job)
        except Exception as exc:  # noqa: BLE001
            if job.attempt < job.max_retries:
                job.attempt += 1
                await producer.send_and_wait(
                    topic=topic,
                    key=job.task_id.encode("utf-8"),
                    value=job.model_dump_json().encode("utf-8"),
                )
            else:
                self.dead_letter_queue.append((job, str(exc)))
                dlq_payload = json.dumps(
                    {"job": job.model_dump(), "error": str(exc)}, ensure_ascii=False
                ).encode("utf-8")
                await producer.send_and_wait(
                    topic=self.dlq_topic,
                    key=job.task_id.encode("utf-8"),
                    value=dlq_payload,
                )
        finally:
            # 确认处理完成（或已安全转入重试/死信）后再手动推进 Offset
            await consumer.commit()
