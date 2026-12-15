from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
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


class SQLiteAuditRepository(BaseAuditRepository):
    """
    轻量本地 SQLite 异步仓储：
    - 本地 8G Windows 零安装直接跑
    - 接口与 PostgresAuditRepository 100% 一致
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    async def init_db(self) -> None:
        await asyncio.to_thread(self._init_db_sync)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_db_sync(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_tasks (
                    task_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    queue TEXT NOT NULL,
                    scene TEXT NOT NULL,
                    action TEXT,
                    risk_score REAL,
                    summary TEXT,
                    rules_version TEXT,
                    callback_url TEXT,
                    error TEXT,
                    report_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(audit_tasks)").fetchall()
            }
            if "callback_url" not in cols:
                conn.execute("ALTER TABLE audit_tasks ADD COLUMN callback_url TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_tenants (
                    tenant_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    api_key TEXT NOT NULL UNIQUE,
                    default_scene TEXT NOT NULL,
                    webhook_url TEXT,
                    rate_limit_rps REAL NOT NULL DEFAULT 0.0,
                    rate_limit_burst INTEGER NOT NULL DEFAULT 20,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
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
            conn.execute(
                """
                INSERT INTO audit_tasks (task_id, status, queue, scene, callback_url, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, status, queue, scene, callback_url, now, now),
            )
            conn.commit()

    async def mark_running(self, task_id: str) -> None:
        await asyncio.to_thread(self._mark_running_sync, task_id, utc_now_iso())

    def _mark_running_sync(self, task_id: str, now: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE audit_tasks SET status = ?, updated_at = ? WHERE task_id = ?",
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
            conn.execute(
                """
                UPDATE audit_tasks
                SET status = ?, action = ?, risk_score = ?, summary = ?,
                    rules_version = ?, report_json = ?, error = NULL, updated_at = ?
                WHERE task_id = ?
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
            conn.execute(
                """
                INSERT INTO audit_tasks (
                    task_id, status, queue, scene, action, risk_score,
                    summary, rules_version, error, report_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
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
            conn.execute(
                """
                INSERT INTO audit_tasks (
                    task_id, status, queue, scene, error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, TaskStatus.FAILED.value, queue, scene, error, now, now),
            )
            conn.commit()

    async def fail_task(self, task_id: str, error: str) -> None:
        await asyncio.to_thread(self._fail_task_sync, task_id, error, utc_now_iso())

    def _fail_task_sync(self, task_id: str, error: str, now: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE audit_tasks SET status = ?, error = ?, updated_at = ? WHERE task_id = ?",
                (TaskStatus.FAILED.value, error, now, task_id),
            )
            conn.commit()

    async def get_task(self, task_id: str) -> AuditTaskRecord | None:
        row = await asyncio.to_thread(self._get_task_sync, task_id)
        return self._row_to_record(row) if row else None

    def _get_task_sync(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM audit_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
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
            conn.execute(
                """
                UPDATE audit_tasks
                SET action = ?, summary = ?, status = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (action, summary, TaskStatus.COMPLETED.value, now, task_id),
            )
            conn.commit()

    def _list_tasks_sync(self, action: str | None, limit: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if action:
                rows = conn.execute(
                    "SELECT * FROM audit_tasks WHERE action = ? ORDER BY created_at DESC LIMIT ?",
                    (action, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_tasks ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _row_to_record(row: dict[str, Any], include_report: bool = True) -> AuditTaskRecord:
        report = None
        if include_report and row.get("report_json"):
            report = ModerationReport.model_validate_json(row["report_json"])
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
            cur = conn.execute(
                """
                INSERT INTO audit_rules (version, updated_by, rules_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (version, updated_by, rules_json, now),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    async def get_latest_rules(self) -> RulesConfig | None:
        raw = await asyncio.to_thread(self._get_latest_rules_sync)
        return RulesConfig.model_validate_json(raw) if raw else None

    def _get_latest_rules_sync(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT rules_json FROM audit_rules ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return str(row["rules_json"]) if row else None

    async def list_rule_history(self, limit: int = 20) -> list[RuleHistoryEntry]:
        rows = await asyncio.to_thread(self._list_rule_history_sync, limit)
        entries: list[RuleHistoryEntry] = []
        for r in rows:
            cfg = RulesConfig.model_validate_json(r["rules_json"])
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
            rows = conn.execute(
                "SELECT * FROM audit_rules ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    async def create_tenant(self, tenant: TenantRecord) -> TenantRecord:
        await asyncio.to_thread(self._create_tenant_sync, tenant)
        return tenant

    def _create_tenant_sync(self, tenant: TenantRecord) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_tenants (
                    tenant_id, name, api_key, default_scene, webhook_url,
                    rate_limit_rps, rate_limit_burst, enabled, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant.tenant_id,
                    tenant.name,
                    tenant.api_key,
                    tenant.default_scene,
                    tenant.webhook_url,
                    tenant.rate_limit_rps,
                    tenant.rate_limit_burst,
                    1 if tenant.enabled else 0,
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
                enabled=bool(r.get("enabled", 1)),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def _list_tenants_sync(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_tenants ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    async def delete_tenant(self, tenant_id: str) -> bool:
        return await asyncio.to_thread(self._delete_tenant_sync, tenant_id)

    def _delete_tenant_sync(self, tenant_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM audit_tenants WHERE tenant_id = ?", (tenant_id,))
            conn.commit()
            return cur.rowcount > 0
