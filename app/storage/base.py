from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel

from app.core.models import Action, ModerationReport


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AuditTaskRecord(BaseModel):
    """落库保存的一条审核任务记录（SQLite 与 PostgreSQL 共用同一结构）。"""

    task_id: str
    status: TaskStatus
    queue: str = "audit.fast"
    scene: str = "public_feed"
    action: Action | None = None
    risk_score: float | None = None
    summary: str | None = None
    rules_version: str | None = None
    error: str | None = None
    created_at: str
    updated_at: str
    report: ModerationReport | None = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class BaseAuditRepository(ABC):
    """审核记录仓储统一接口（屏蔽底层是 SQLite 还是 PostgreSQL）。"""

    @abstractmethod
    async def init_db(self) -> None: ...

    @abstractmethod
    async def create_task(
        self,
        task_id: str,
        queue: str,
        scene: str,
        status: TaskStatus = TaskStatus.PENDING,
    ) -> AuditTaskRecord: ...

    @abstractmethod
    async def mark_running(self, task_id: str) -> None: ...

    @abstractmethod
    async def complete_task(
        self, task_id: str, report: ModerationReport, rules_version: str
    ) -> None: ...

    @abstractmethod
    async def fail_task(self, task_id: str, error: str) -> None: ...

    @abstractmethod
    async def get_task(self, task_id: str) -> AuditTaskRecord | None: ...

    @abstractmethod
    async def list_tasks(
        self, action: Action | None = None, limit: int = 50
    ) -> list[AuditTaskRecord]: ...

    @abstractmethod
    async def update_review_decision(
        self, task_id: str, action: Action, summary: str
    ) -> AuditTaskRecord | None: ...
