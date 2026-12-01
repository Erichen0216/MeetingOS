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
    """建立所有 table"""
    from backend.db import models  # noqa: F401 — 觸發 model 註冊
    Base.metadata.create_all(bind=get_engine())
