from __future__ import annotations

from app.storage.base import (
    AuditTaskRecord,
    BaseAuditRepository,
    RuleHistoryEntry,
    TaskStatus,
    TenantRecord,
)
from app.storage.postgres_repository import PostgresAuditRepository
from app.storage.repository import SQLiteAuditRepository


def create_repository(database_url: str) -> BaseAuditRepository:
    """根据数据库连接串自动选择 SQLite（本地）或 PostgreSQL（生产）。"""
    if database_url.startswith(("postgresql://", "postgres://")):
        return PostgresAuditRepository(dsn=database_url)
    if database_url.startswith("sqlite:///"):
        return SQLiteAuditRepository(db_path=database_url.removeprefix("sqlite:///"))
    return SQLiteAuditRepository(db_path=database_url)


__all__ = [
    "AuditTaskRecord",
    "BaseAuditRepository",
    "PostgresAuditRepository",
    "RuleHistoryEntry",
    "SQLiteAuditRepository",
    "TaskStatus",
    "TenantRecord",
    "create_repository",
]
