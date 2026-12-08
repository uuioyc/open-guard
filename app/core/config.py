from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

ROOT_DIR = Path(__file__).resolve().parents[2]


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
        )
