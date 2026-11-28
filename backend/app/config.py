"""运行配置：端口、跨域、运行环境、SQLite 路径。

数据库路径可用 VOYAGE_DB_PATH 覆盖；容器/本地默认落在 backend/var/app.sqlite3。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BACKEND_ROOT / "var" / "app.sqlite3"


def _db_path() -> str:
    raw = os.environ.get("VOYAGE_DB_PATH", "").strip()
    return raw or str(DEFAULT_DB_PATH)


@dataclass(frozen=True)
class Settings:
    app_name: str = "航次编排协作台"
    env: str = os.environ.get("APP_ENV", "local")
    port: int = int(os.environ.get("APP_PORT", "8000"))
    db_path: str = field(default_factory=_db_path)
    allowed_origins: list[str] = field(
        default_factory=lambda: [
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    )
    page_size_default: int = 20
    page_size_max: int = 200


settings = Settings()
