from __future__ import annotations

import asyncio
import json
from typing import Any

from app.core.models import Action, ModerationReport
from app.storage.base import AuditTaskRecord, BaseAuditRepository, TaskStatus, utc_now_iso


class PostgresAuditRepository(BaseAuditRepository):
    """
    生产级 PostgreSQL 仓储驱动（使用 JSONB 存储完整审核报告与资产树）：
    - 仅在配置 OPENGUARD_DATABASE_URL=postgresql://... 时按需加载 psycopg
    - 表结构带 action + created_at 索引，支持人审队列毫秒级分页查询
    """

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _connect(self):
        try:
            import psycopg  # type: ignore[import-not-found]
            from psycopg.rows import dict_row  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "使用 PostgreSQL 仓储需要安装可选依赖: pip install -e '.[prod]'"
            ) from exc
        return psycopg.connect(self.dsn, row_factory=dict_row)

    async def init_db(self) -> None:
        await asyncio.to_thread(self._init_db_sync)

    def _init_db_sync(self) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS audit_tasks (
                        task_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        queue TEXT NOT NULL,
                        scene TEXT NOT NULL,
                        action TEXT,
                        risk_score DOUBLE PRECISION,
                        summary TEXT,
                        rules_version TEXT,
                        error TEXT,
                        report_json JSONB,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_audit_tasks_action_created
                    ON audit_tasks (action, created_at DESC);
                    """
                )
            conn.commit()

    async def create_task(
        self,
        task_id: str,
        queue: str,
        scene: str,
        status: TaskStatus = TaskStatus.PENDING,
    ) -> AuditTaskRecord:
        now = utc_now_iso()
        await asyncio.to_thread(self._create_task_sync, task_id, status.value, queue, scene, now)
        return AuditTaskRecord(
            task_id=task_id,
            status=status,
            queue=queue,
            scene=scene,
            created_at=now,
            updated_at=now,
        )

    def _create_task_sync(
        self, task_id: str, status: str, queue: str, scene: str, now: str
    ) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_tasks (task_id, status, queue, scene, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (task_id, status, queue, scene, now, now),
                )
            conn.commit()

    async def mark_running(self, task_id: str) -> None:
        await asyncio.to_thread(self._mark_running_sync, task_id, utc_now_iso())

    def _mark_running_sync(self, task_id: str, now: str) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE audit_tasks SET status = %s, updated_at = %s WHERE task_id = %s",
                    (TaskStatus.RUNNING.value, now, task_id),
                )
            conn.commit()

    async def complete_task(
        self, task_id: str, report: ModerationReport, rules_version: str
    ) -> None:
        await asyncio.to_thread(
            self._complete_task_sync,
            task_id,
            report.action.value,
            report.risk_score,
            report.summary,
            rules_version,
            report.model_dump_json(),
            utc_now_iso(),
        )

    def _complete_task_sync(
        self,
        task_id: str,
        action: str,
        risk_score: float,
        summary: str,
        rules_version: str,
        report_json: str,
        now: str,
    ) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE audit_tasks
                    SET status = %s, action = %s, risk_score = %s, summary = %s,
                        rules_version = %s, report_json = %s::jsonb, error = NULL, updated_at = %s
                    WHERE task_id = %s
                    """,
                    (
                        TaskStatus.COMPLETED.value,
                        action,
                        risk_score,
                        summary,
                        rules_version,
                        report_json,
                        now,
                        task_id,
                    ),
                )
            conn.commit()

    async def fail_task(self, task_id: str, error: str) -> None:
        await asyncio.to_thread(self._fail_task_sync, task_id, error, utc_now_iso())

    def _fail_task_sync(self, task_id: str, error: str, now: str) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE audit_tasks SET status = %s, error = %s, updated_at = %s WHERE task_id = %s",
                    (TaskStatus.FAILED.value, error, now, task_id),
                )
            conn.commit()

    async def get_task(self, task_id: str) -> AuditTaskRecord | None:
        row = await asyncio.to_thread(self._get_task_sync, task_id)
        return self._row_to_record(row) if row else None

    def _get_task_sync(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM audit_tasks WHERE task_id = %s", (task_id,))
                row = cur.fetchone()
                return dict(row) if row else None

    async def list_tasks(
        self, action: Action | None = None, limit: int = 50
    ) -> list[AuditTaskRecord]:
        rows = await asyncio.to_thread(
            self._list_tasks_sync, action.value if action else None, limit
        )
        return [self._row_to_record(r, include_report=False) for r in rows]

    async def update_review_decision(
        self, task_id: str, action: Action, summary: str
    ) -> AuditTaskRecord | None:
        await asyncio.to_thread(
            self._update_review_sync, task_id, action.value, summary, utc_now_iso()
        )
        return await self.get_task(task_id)

    def _update_review_sync(
        self, task_id: str, action: str, summary: str, now: str
    ) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE audit_tasks
                    SET action = %s, summary = %s, status = %s, updated_at = %s
                    WHERE task_id = %s
                    """,
                    (action, summary, TaskStatus.COMPLETED.value, now, task_id),
                )
            conn.commit()

    def _list_tasks_sync(self, action: str | None, limit: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                if action:
                    cur.execute(
                        "SELECT * FROM audit_tasks WHERE action = %s ORDER BY created_at DESC LIMIT %s",
                        (action, limit),
                    )
                else:
                    cur.execute(
                        "SELECT * FROM audit_tasks ORDER BY created_at DESC LIMIT %s",
                        (limit,),
                    )
                return [dict(r) for r in cur.fetchall()]

    @staticmethod
    def _row_to_record(row: dict[str, Any], include_report: bool = True) -> AuditTaskRecord:
        report = None
        raw_report = row.get("report_json")
        if include_report and raw_report:
            if isinstance(raw_report, str):
                report = ModerationReport.model_validate_json(raw_report)
            else:
                report = ModerationReport.model_validate(json.loads(json.dumps(raw_report)))
        return AuditTaskRecord(
            task_id=row["task_id"],
            status=TaskStatus(row["status"]),
            queue=row["queue"],
            scene=row["scene"],
            action=Action(row["action"]) if row.get("action") else None,
            risk_score=row.get("risk_score"),
            summary=row.get("summary"),
            rules_version=row.get("rules_version"),
            error=row.get("error"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            report=report,
        )
