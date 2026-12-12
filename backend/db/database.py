"""
MeetingOS 資料庫 — SQLite + SQLAlchemy (standalone 模式)
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

from backend.config import load_settings

Base = declarative_base()

_engine = None
_SessionLocal = None


def get_engine():
    global _engine
    if _engine is None:
        settings = load_settings()
        _engine = create_engine(
            settings.db_url,
            connect_args={"check_same_thread": False},  # SQLite 需要
            echo=False,
        )
    return _engine


def get_session():
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine(), autoflush=False, autocommit=False)
    return _SessionLocal()


def init_db():
    """建立所有 table，並替舊資料庫補上新增的欄位"""
    from backend.db import models  # noqa: F401 — 觸發 model 註冊
    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    _add_missing_columns(engine)


# 之後新增的欄位：create_all 不會改既有的表，舊資料庫要自己補上（名稱 → 欄位定義）
_ADDED_COLUMNS = {
    "meetings": {
        "shared": "BOOLEAN NOT NULL DEFAULT 0",     # 區網共用（2026-12-12）；舊會議預設不分享
        "folder": "VARCHAR(500)",                   # 會議資料夾的完整路徑（2026-12-13）；匯出時才建立
    },
}


def _add_missing_columns(engine) -> None:
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table, columns in _ADDED_COLUMNS.items():
            existing = {c["name"] for c in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
