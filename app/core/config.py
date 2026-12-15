from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).resolve().parents[2]


def parse_api_keys(raw: str | None) -> dict[str, str]:
    """
    解析环境变量 OPENGUARD_API_KEYS，返回 {secret_key: tenant_id} 映射。
    支持两种写法：
    - 多租户写法：'douyin_feed:sk-aaa,live_chat:sk-bbb'
    - 单密钥简写：'sk-secret123'（租户名默认为 'default'）
    """
    if not raw or not raw.strip():
        return {}
    result: dict[str, str] = {}
    for idx, item in enumerate(raw.split(",")):
        entry = item.strip()
        if not entry:
            continue
        if ":" in entry:
            tenant, secret = entry.split(":", 1)
            tenant = tenant.strip() or f"tenant_{idx}"
            secret = secret.strip()
        else:
            tenant = "default" if idx == 0 else f"tenant_{idx}"
            secret = entry
        if secret:
            result[secret] = tenant
    return result


class AppSettings(BaseModel):
    """
    统一环境变量配置：
    - 本地 Windows 开发（零外部依赖）：BROKER=memory + DATABASE_URL=sqlite:///...
    - 云服务器 Docker 生产模式：BROKER=kafka + DATABASE_URL=postgresql://...
    """

    broker_backend: Literal["memory", "kafka"] = "memory"
    kafka_bootstrap_servers: str = "localhost:9092"
    database_url: str = f"sqlite:///{ROOT_DIR / 'tmp' / 'openguard.db'}"
    rules_path: Path = ROOT_DIR / "configs" / "rules.example.json"
    work_dir: Path = ROOT_DIR / "tmp" / "work"
    use_mock_l2: bool = True
    enable_embedded_worker: bool = True
    webhook_secret: str | None = None
    api_keys: dict[str, str] = Field(default_factory=dict)
    rate_limit_rps: float = 0.0
    rate_limit_burst: int = 20
    enable_remote_fetch: bool = True
    remote_max_mb: int = 50
    remote_allow_private: bool = False
    cleanup_work_dir: bool = True

    @classmethod
    def from_env(cls) -> AppSettings:
        raw_broker = os.getenv("OPENGUARD_BROKER", "memory").strip().lower()
        broker: Literal["memory", "kafka"] = "kafka" if raw_broker == "kafka" else "memory"
        use_mock = os.getenv("OPENGUARD_USE_MOCK_L2", "true").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        embedded_worker = os.getenv(
            "OPENGUARD_ENABLE_EMBEDDED_WORKER", "true"
        ).strip().lower() in {"1", "true", "yes"}
        return cls(
            broker_backend=broker,
            kafka_bootstrap_servers=os.getenv(
                "OPENGUARD_KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"
            ),
            database_url=os.getenv(
                "OPENGUARD_DATABASE_URL",
                f"sqlite:///{ROOT_DIR / 'tmp' / 'openguard.db'}",
            ),
            rules_path=Path(
                os.getenv("OPENGUARD_RULES_PATH", str(ROOT_DIR / "configs" / "rules.example.json"))
            ),
            work_dir=Path(os.getenv("OPENGUARD_WORK_DIR", str(ROOT_DIR / "tmp" / "work"))),
            use_mock_l2=use_mock,
            enable_embedded_worker=embedded_worker,
            webhook_secret=os.getenv("OPENGUARD_WEBHOOK_SECRET") or None,
            api_keys=parse_api_keys(os.getenv("OPENGUARD_API_KEYS")),
            rate_limit_rps=float(os.getenv("OPENGUARD_RATE_LIMIT_RPS", "0") or 0),
            rate_limit_burst=int(os.getenv("OPENGUARD_RATE_LIMIT_BURST", "20") or 20),
            enable_remote_fetch=os.getenv("OPENGUARD_ENABLE_REMOTE_FETCH", "true")
            .strip()
            .lower()
            in {"1", "true", "yes"},
            remote_max_mb=max(1, int(os.getenv("OPENGUARD_REMOTE_MAX_MB", "50") or 50)),
            remote_allow_private=os.getenv("OPENGUARD_REMOTE_ALLOW_PRIVATE", "false")
            .strip()
            .lower()
            in {"1", "true", "yes"},
            cleanup_work_dir=os.getenv("OPENGUARD_CLEANUP_WORK_DIR", "true")
            .strip()
            .lower()
            in {"1", "true", "yes"},
        )
