from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import threading
from typing import Any

from app.core.models import Action, ModerationReport
from app.core.rules import RulesConfig
from app.storage.base import (
    AuditTaskRecord,
    BaseAuditRepository,
    RuleHistoryEntry,
    TaskStatus,
    TenantRecord,
    utc_now_iso,
)


class PostgresAuditRepository(BaseAuditRepository):
    """
    生产级 PostgreSQL 仓储驱动（使用 JSONB 存储完整审核报告与资产树）：
    - 仅在配置 OPENGUARD_DATABASE_URL=postgresql://... 时按需加载 psycopg
    - 内置 psycopg_pool 常驻连接池（消除每次请求 TCP 握手 + SCRAM 鉴权开销）
    - 同步链路支持单条 INSERT 原子落库（save_completed_task），减少 50% DB 往返
    - 表结构带 action + created_at 索引，支持人审队列毫秒级分页查询
    """

    def __init__(
        self,
        dsn: str,
        pool_min_size: int = 4,
        pool_max_size: int = 16,
        pool: Any = None,
    ) -> None:
        self.dsn = dsn
        self.pool_min_size = max(1, pool_min_size)
        self.pool_max_size = max(self.pool_min_size, pool_max_size)
        self._pool: Any = pool
        self._pool_lock = threading.Lock()
        self._pool_checked = pool is not None

    def _get_or_create_pool(self) -> Any:
        if self._pool_checked:
            return self._pool
        with self._pool_lock:
            if self._pool_checked:
                return self._pool
            try:
                from psycopg.rows import dict_row  # type: ignore[import-not-found]
                from psycopg_pool import ConnectionPool  # type: ignore[import-not-found]
            except ImportError:
                self._pool = None
                self._pool_checked = True
                return None

            self._pool = ConnectionPool(
                conninfo=self.dsn,
                min_size=self.pool_min_size,
                max_size=self.pool_max_size,
                kwargs={"row_factory": dict_row},
                open=True,
            )
            self._pool_checked = True
            return self._pool

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        pool = self._get_or_create_pool()
        if pool is not None:
            with pool.connection() as conn:
                yield conn
            return

        try:
            import psycopg  # type: ignore[import-not-found]
            from psycopg.rows import dict_row  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "使用 PostgreSQL 仓储需要安装可选依赖: pip install -e '.[prod]'"
            ) from exc
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            yield conn

    async def close(self) -> None:
        if self._pool is not None and hasattr(self._pool, "close"):
            await asyncio.to_thread(self._pool.close)
            self._pool = None
            self._pool_checked = False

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
                        callback_url TEXT,
                        error TEXT,
                        report_json JSONB,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    ALTER TABLE audit_tasks ADD COLUMN IF NOT EXISTS callback_url TEXT;
                    CREATE INDEX IF NOT EXISTS idx_audit_tasks_action_created
                    ON audit_tasks (action, created_at DESC);

                    CREATE TABLE IF NOT EXISTS audit_rules (
                        id BIGSERIAL PRIMARY KEY,
                        version TEXT NOT NULL,
                        updated_by TEXT NOT NULL,
                        rules_json JSONB NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS audit_tenants (
                        tenant_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        api_key TEXT NOT NULL UNIQUE,
                        default_scene TEXT NOT NULL,
                        webhook_url TEXT,
                        rate_limit_rps DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                        rate_limit_burst INTEGER NOT NULL DEFAULT 20,
                        enabled BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at TEXT NOT NULL
                    );
                    """
                )
            conn.commit()

    async def create_task(
        self,
        task_id: str,
        queue: str,
        scene: str,
        status: TaskStatus = TaskStatus.PENDING,
        callback_url: str | None = None,
    ) -> AuditTaskRecord:
        now = utc_now_iso()
        await asyncio.to_thread(
            self._create_task_sync, task_id, status.value, queue, scene, callback_url, now
        )
        return AuditTaskRecord(
            task_id=task_id,
            status=status,
            queue=queue,
            scene=scene,
            callback_url=callback_url,
            created_at=now,
            updated_at=now,
        )

    def _create_task_sync(
        self,
        task_id: str,
        status: str,
        queue: str,
        scene: str,
        callback_url: str | None,
        now: str,
    ) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_tasks (task_id, status, queue, scene, callback_url, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (task_id, status, queue, scene, callback_url, now, now),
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

    async def save_completed_task(
        self,
        task_id: str,
        queue: str,
        scene: str,
        report: ModerationReport,
        rules_version: str,
    ) -> None:
        await asyncio.to_thread(
            self._save_completed_task_sync,
            task_id,
            queue,
            scene,
            report.action.value,
            report.risk_score,
            report.summary,
            rules_version,
            report.model_dump_json(),
            utc_now_iso(),
        )

    def _save_completed_task_sync(
        self,
        task_id: str,
        queue: str,
        scene: str,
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
                    INSERT INTO audit_tasks (
                        task_id, status, queue, scene, action, risk_score,
                        summary, rules_version, error, report_json, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL, %s::jsonb, %s, %s)
                    """,
                    (
                        task_id,
                        TaskStatus.COMPLETED.value,
                        queue,
                        scene,
                        action,
                        risk_score,
                        summary,
                        rules_version,
                        report_json,
                        now,
                        now,
                    ),
                )
            conn.commit()

    async def save_failed_task(
        self, task_id: str, queue: str, scene: str, error: str
    ) -> None:
        await asyncio.to_thread(
            self._save_failed_task_sync, task_id, queue, scene, error, utc_now_iso()
        )

    def _save_failed_task_sync(
        self, task_id: str, queue: str, scene: str, error: str, now: str
    ) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_tasks (
                        task_id, status, queue, scene, error, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (task_id, TaskStatus.FAILED.value, queue, scene, error, now, now),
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
                report = ModerationReport.model_validate(raw_report)
        return AuditTaskRecord(
            task_id=row["task_id"],
            status=TaskStatus(row["status"]),
            queue=row["queue"],
            scene=row["scene"],
            action=Action(row["action"]) if row.get("action") else None,
            risk_score=row.get("risk_score"),
            summary=row.get("summary"),
            rules_version=row.get("rules_version"),
            callback_url=row.get("callback_url"),
            error=row.get("error"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            report=report,
        )

    async def save_rules(
        self, rules: RulesConfig, updated_by: str = "system"
    ) -> RuleHistoryEntry:
        now = utc_now_iso()
        row_id = await asyncio.to_thread(
            self._save_rules_sync, rules.version, updated_by, rules.model_dump_json(), now
        )
        return RuleHistoryEntry(
            id=row_id,
            version=rules.version,
            updated_by=updated_by,
            keyword_count=len(rules.keywords),
            blacklist_count=len(rules.blacklisted_hashes) + len(rules.blacklisted_image_dhashes),
            created_at=now,
        )

    def _save_rules_sync(
        self, version: str, updated_by: str, rules_json: str, now: str
    ) -> int:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_rules (version, updated_by, rules_json, created_at)
                    VALUES (%s, %s, %s::jsonb, %s)
                    RETURNING id
                    """,
                    (version, updated_by, rules_json, now),
                )
                row = cur.fetchone()
            conn.commit()
            return int(row["id"]) if row else 0

    async def get_latest_rules(self) -> RulesConfig | None:
        raw = await asyncio.to_thread(self._get_latest_rules_sync)
        if raw is None:
            return None
        if isinstance(raw, str):
            return RulesConfig.model_validate_json(raw)
        return RulesConfig.model_validate(raw)

    def _get_latest_rules_sync(self) -> Any:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT rules_json FROM audit_rules ORDER BY id DESC LIMIT 1")
                row = cur.fetchone()
                return row["rules_json"] if row else None

    async def list_rule_history(self, limit: int = 20) -> list[RuleHistoryEntry]:
        rows = await asyncio.to_thread(self._list_rule_history_sync, limit)
        entries: list[RuleHistoryEntry] = []
        for r in rows:
            raw = r["rules_json"]
            cfg = (
                RulesConfig.model_validate_json(raw)
                if isinstance(raw, str)
                else RulesConfig.model_validate(raw)
            )
            entries.append(
                RuleHistoryEntry(
                    id=int(r["id"]),
                    version=r["version"],
                    updated_by=r["updated_by"],
                    keyword_count=len(cfg.keywords),
                    blacklist_count=len(cfg.blacklisted_hashes) + len(cfg.blacklisted_image_dhashes),
                    created_at=r["created_at"],
                )
            )
        return entries

    def _list_rule_history_sync(self, limit: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM audit_rules ORDER BY id DESC LIMIT %s", (limit,))
                return [dict(r) for r in cur.fetchall()]

    async def create_tenant(self, tenant: TenantRecord) -> TenantRecord:
        await asyncio.to_thread(self._create_tenant_sync, tenant)
        return tenant

    def _create_tenant_sync(self, tenant: TenantRecord) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_tenants (
                        tenant_id, name, api_key, default_scene, webhook_url,
                        rate_limit_rps, rate_limit_burst, enabled, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        tenant.tenant_id,
                        tenant.name,
                        tenant.api_key,
                        tenant.default_scene,
                        tenant.webhook_url,
                        tenant.rate_limit_rps,
                        tenant.rate_limit_burst,
                        tenant.enabled,
                        tenant.created_at,
                    ),
                )
            conn.commit()

    async def list_tenants(self) -> list[TenantRecord]:
        rows = await asyncio.to_thread(self._list_tenants_sync)
        return [
            TenantRecord(
                tenant_id=r["tenant_id"],
                name=r["name"],
                api_key=r["api_key"],
                default_scene=r["default_scene"],
                webhook_url=r.get("webhook_url"),
                rate_limit_rps=float(r.get("rate_limit_rps") or 0.0),
                rate_limit_burst=int(r.get("rate_limit_burst") or 20),
                enabled=bool(r.get("enabled", True)),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def _list_tenants_sync(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM audit_tenants ORDER BY created_at DESC")
                return [dict(r) for r in cur.fetchall()]

    async def delete_tenant(self, tenant_id: str) -> bool:
        return await asyncio.to_thread(self._delete_tenant_sync, tenant_id)

    def _delete_tenant_sync(self, tenant_id: str) -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM audit_tenants WHERE tenant_id = %s", (tenant_id,))
                deleted = cur.rowcount > 0
            conn.commit()
            return deleted
