from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel

from app.core.rules import RulesConfig

QueueName = Literal["audit.fast", "audit.heavy"]


class AuditJob(BaseModel):
    """投递进消息队列的一条审核任务消息。"""

    task_id: str
    queue: QueueName = "audit.fast"
    payload: Any
    scene: str = "public_feed"
    force_deep: bool = False
    callback_url: str | None = None
    max_retries: int = 2
    attempt: int = 0


JobHandler = Callable[[AuditJob], Awaitable[None]]
RuleSyncHandler = Callable[[RulesConfig], Awaitable[None]]


class BaseTaskBroker(ABC):
    """
    MQ 抽象层：
    - 本地开发默认用 InMemoryTaskBroker（零外部中间件即可体验快慢双队列 + 重试 + 死信队列）
    - 上云服务器/生产环境时，只需新增 RedisStreamsBroker 或 KafkaBroker 实现这 3 个方法即可无缝切换！
    """

    @abstractmethod
    async def publish(self, job: AuditJob) -> None:
        """生产者：把审核任务投递到指定队列（audit.fast 或 audit.heavy）。"""

    @abstractmethod
    async def start(
        self,
        handler: JobHandler,
        queues: tuple[QueueName, ...] = ("audit.fast", "audit.heavy"),
    ) -> None:
        """启动后台消费者 Worker（支持只订阅指定队列实现物理隔离）。"""

    @abstractmethod
    async def stop(self) -> None:
        """优雅关闭后台消费者 Worker。"""

    async def publish_rule_update(self, rules: RulesConfig) -> None:
        """广播规则热更新消息到 audit.rules.sync（子类按需实现）。"""

    async def start_rule_sync(self, handler: RuleSyncHandler) -> None:
        """订阅 audit.rules.sync 广播主题，实现多 Worker 节点秒级热同步。"""


class InMemoryTaskBroker(BaseTaskBroker):
    """
    基于 asyncio.Queue 的轻量本地 MQ：
    - 独立维护 audit.fast（文本/小JSON）和 audit.heavy（音视频重任务）两条队列，互不阻塞
    - 消费失败自动指数退避重试，超过 max_retries 自动进入 dead_letter_queue（死信队列）
    """

    def __init__(self) -> None:
        self._queues: dict[QueueName, asyncio.Queue[AuditJob]] = {
            "audit.fast": asyncio.Queue(),
            "audit.heavy": asyncio.Queue(),
        }
        self._workers: list[asyncio.Task[None]] = []
        self._running = False
        self.dead_letter_queue: list[tuple[AuditJob, str]] = []
        self._rule_sync_handlers: list[RuleSyncHandler] = []

    async def publish(self, job: AuditJob) -> None:
        await self._queues[job.queue].put(job)

    async def publish_rule_update(self, rules: RulesConfig) -> None:
        """内存模式扇出广播：把最新规则推送给所有已注册的 Worker 订阅者。"""
        for handler in list(self._rule_sync_handlers):
            await handler(rules.model_copy(deep=True))

    async def start_rule_sync(self, handler: RuleSyncHandler) -> None:
        if handler not in self._rule_sync_handlers:
            self._rule_sync_handlers.append(handler)

    async def start(
        self,
        handler: JobHandler,
        queues: tuple[QueueName, ...] = ("audit.fast", "audit.heavy"),
    ) -> None:
        if self._running:
            return
        self._running = True
        for queue_name in queues:
            worker = asyncio.create_task(
                self._consume_loop(queue_name, handler),
                name=f"worker-{queue_name}",
            )
            self._workers.append(worker)

    async def stop(self) -> None:
        self._running = False
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    async def _consume_loop(self, queue_name: QueueName, handler: JobHandler) -> None:
        queue = self._queues[queue_name]
        while self._running:
            job = await queue.get()
            try:
                await handler(job)
            except Exception as exc:  # noqa: BLE001
                if job.attempt < job.max_retries:
                    job.attempt += 1
                    await asyncio.sleep(0.05 * job.attempt)
                    await queue.put(job)
                else:
                    self.dead_letter_queue.append((job, str(exc)))
            finally:
                queue.task_done()
