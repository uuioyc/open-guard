from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel

from app.core.models import Action, ModerationReport
from app.core.rules import RulesConfig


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
    callback_url: str | None = None
    error: str | None = None
    created_at: str
    updated_at: str
    report: ModerationReport | None = None


class RuleHistoryEntry(BaseModel):
    """规则变更审计记录（记录每一次热更新/人审入黑的版本、操作人和时间）。"""

    id: int
    version: str
    updated_by: str
    keyword_count: int
    blacklist_count: int
    created_at: str


class TenantRecord(BaseModel):
    """多租户自助接入配置（每个业务系统独立 API Key、默认场景、默认回调 URL 与独立限流配额）。"""

    tenant_id: str
    name: str
    api_key: str
    default_scene: str = "public_feed"
    webhook_url: str | None = None
    rate_limit_rps: float = 0.0
    rate_limit_burst: int = 20
    enabled: bool = True
    created_at: str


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
        callback_url: str | None = None,
    ) -> AuditTaskRecord: ...

    @abstractmethod
    async def mark_running(self, task_id: str) -> None: ...

    @abstractmethod
    async def complete_task(
        self, task_id: str, report: ModerationReport, rules_version: str
    ) -> None: ...

    async def save_completed_task(
        self,
        task_id: str,
        queue: str,
        scene: str,
        report: ModerationReport,
        rules_version: str,
    ) -> None:
        """同步链路单次落库优化接口（子类可覆写为单条 INSERT，减少一半 DB 往返与事务刷盘）。"""
        await self.create_task(
            task_id=task_id, queue=queue, scene=scene, status=TaskStatus.RUNNING
        )
        await self.complete_task(task_id=task_id, report=report, rules_version=rules_version)

    async def save_failed_task(
        self,
        task_id: str,
        queue: str,
        scene: str,
        error: str,
    ) -> None:
        """同步链路异常单次落库接口。"""
        await self.create_task(
            task_id=task_id, queue=queue, scene=scene, status=TaskStatus.RUNNING
        )
        await self.fail_task(task_id=task_id, error=error)

    async def close(self) -> None:
        """释放底层连接池等持久化资源（优雅停机时调用）。"""
        return None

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

    @abstractmethod
    async def save_rules(
        self, rules: RulesConfig, updated_by: str = "system"
    ) -> RuleHistoryEntry: ...

    @abstractmethod
    async def get_latest_rules(self) -> RulesConfig | None: ...

    @abstractmethod
    async def list_rule_history(self, limit: int = 20) -> list[RuleHistoryEntry]: ...

    async def create_tenant(self, tenant: TenantRecord) -> TenantRecord:
        raise NotImplementedError

    async def list_tenants(self) -> list[TenantRecord]:
        return []

    async def delete_tenant(self, tenant_id: str) -> bool:
        return False
