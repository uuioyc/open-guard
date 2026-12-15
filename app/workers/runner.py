from __future__ import annotations

import argparse
import asyncio
import logging
import signal
from pathlib import Path

from app.core.cleanup import cleanup_stale_work_dirs, safe_remove_work_dir
from app.core.config import AppSettings
from app.core.pipeline import ModerationPipeline, create_pipeline_from_file
from app.core.rules import RulesConfig
from app.core.webhook import WebhookNotifier
from app.mq import AuditJob, BaseTaskBroker, QueueName, create_broker
from app.storage import BaseAuditRepository, create_repository
from app.unpackers import create_default_engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("openguard.worker")


class AuditJobProcessor:
    """
    核心审核任务执行器（API 嵌入式 Worker 与独立分布式 Worker 共用同一份执行逻辑）：
    拉取任务 -> 标为 RUNNING -> 执行全模态拆包与漏斗检测 -> 报告落库 -> 广播 Kafka 事件 / Webhook 回调。
    """

    def __init__(
        self,
        pipeline: ModerationPipeline,
        repo: BaseAuditRepository,
        broker: BaseTaskBroker,
        work_dir: Path,
        notifier: WebhookNotifier,
        cleanup_work_dir: bool = True,
    ) -> None:
        self.pipeline = pipeline
        self.repo = repo
        self.broker = broker
        self.work_dir = work_dir
        self.notifier = notifier
        self.cleanup_work_dir = cleanup_work_dir

    async def handle(self, job: AuditJob) -> None:
        logger.info("开始消费任务 task_id=%s queue=%s scene=%s", job.task_id, job.queue, job.scene)
        await self.repo.mark_running(job.task_id)
        task_work_dir = self.work_dir / job.task_id
        try:
            report = await self.pipeline.moderate(
                payload=job.payload,
                work_dir=task_work_dir,
                scene=job.scene,
                force_deep=job.force_deep,
                cleanup_work_dir=False,
            )
            await self.repo.complete_task(
                task_id=job.task_id,
                report=report,
                rules_version=self.pipeline.rules_version,
            )
            event = {
                "event": "audit.completed",
                "task_id": job.task_id,
                "scene": job.scene,
                "action": report.action.value,
                "risk_score": report.risk_score,
                "summary": report.summary,
                "stages_executed": report.stages_executed,
                "rules_version": self.pipeline.rules_version,
            }
            if hasattr(self.broker, "publish_event"):
                await self.broker.publish_event(event)
            if job.callback_url:
                await self.notifier.notify(job.callback_url, event)

            if self.cleanup_work_dir:
                await asyncio.to_thread(safe_remove_work_dir, task_work_dir, self.work_dir)

            logger.info(
                "完成任务 task_id=%s action=%s score=%s stages=%s",
                job.task_id,
                report.action.value,
                report.risk_score,
                report.stages_executed,
            )
        except Exception as exc:
            logger.exception("任务执行失败 task_id=%s: %s", job.task_id, exc)
            await self.repo.fail_task(job.task_id, str(exc))
            # 仅在重试耗尽进入死信队列时清理临时文件，重试期间保留上传文件防丢输入
            if self.cleanup_work_dir and job.attempt >= job.max_retries:
                await asyncio.to_thread(safe_remove_work_dir, task_work_dir, self.work_dir)
            raise


def parse_queues(raw: str) -> tuple[QueueName, ...]:
    valid: set[str] = {"audit.fast", "audit.heavy"}
    queues = tuple(q.strip() for q in raw.split(",") if q.strip())
    if not queues or any(q not in valid for q in queues):
        raise ValueError(f"queues 必须是 audit.fast / audit.heavy 之一，收到: {raw!r}")
    return queues  # type: ignore[return-value]


async def run_standalone_worker(
    queues: tuple[QueueName, ...],
    settings: AppSettings | None = None,
) -> None:
    """独立分布式 Worker 进程主循环（可单独横向扩容 worker-fast / worker-heavy 容器）。"""
    cfg = settings or AppSettings.from_env()
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    if cfg.cleanup_work_dir:
        cleanup_stale_work_dirs(cfg.work_dir)

    repo = create_repository(cfg.database_url)
    broker = create_broker(
        backend=cfg.broker_backend,
        kafka_bootstrap_servers=cfg.kafka_bootstrap_servers,
    )
    unpacker_engine = create_default_engine(
        enable_remote_fetch=cfg.enable_remote_fetch,
        remote_max_bytes=cfg.remote_max_mb * 1024 * 1024,
        remote_allow_private=cfg.remote_allow_private,
    )
    pipeline = create_pipeline_from_file(
        cfg.rules_path,
        use_mock_l2=cfg.use_mock_l2,
        unpacker_engine=unpacker_engine,
    )
    notifier = WebhookNotifier(secret=cfg.webhook_secret)
    processor = AuditJobProcessor(
        pipeline=pipeline,
        repo=repo,
        broker=broker,
        work_dir=cfg.work_dir,
        notifier=notifier,
        cleanup_work_dir=cfg.cleanup_work_dir,
    )

    await repo.init_db()
    # 独立 Worker 启动时优先加载数据库里最新持久化的规则与黑库，确保扩容节点与集群一致
    stored_rules = await repo.get_latest_rules()
    if stored_rules is not None:
        pipeline.reload_rules(stored_rules)

    async def on_rule_update(new_rules: RulesConfig) -> None:
        if new_rules.version != pipeline.rules_version:
            pipeline.reload_rules(new_rules)
            logger.info(
                "收到 Kafka 规则同步广播，Worker 已完成热重载 | version=%s | keywords=%d",
                new_rules.version,
                len(new_rules.keywords),
            )

    await broker.start(processor.handle, queues=queues)
    await broker.start_rule_sync(on_rule_update)
    logger.info(
        "OpenGuard 独立 Worker 已启动 | broker=%s | queues=%s | rules_version=%s",
        cfg.broker_backend,
        ",".join(queues),
        pipeline.rules_version,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows 事件循环不支持 add_signal_handler，依赖 KeyboardInterrupt 退出
            pass

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("正在优雅关闭 Worker...")
        await broker.stop()
        await repo.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="OpenGuard Standalone Kafka Worker")
    parser.add_argument(
        "--queues",
        default="audit.fast,audit.heavy",
        help="逗号分隔要订阅的 Topic，例如 audit.fast 或 audit.heavy",
    )
    args = parser.parse_args()
    asyncio.run(run_standalone_worker(parse_queues(args.queues)))


if __name__ == "__main__":
    main()
