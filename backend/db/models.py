"""
MeetingOS ORM Models — Meeting + TranscriptSegment
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Column, String, Text, Float, DateTime, ForeignKey, Integer
from sqlalchemy.orm import relationship

from backend.db.database import Base
from backend.core.timeutil import iso_utc


def _uuid():
    return str(uuid.uuid4())


class Meeting(Base):
    __tablename__ = "meetings"

    id = Column(String(36), primary_key=True, default=_uuid)
    title = Column(String(200), default="未命名會議")
    platform = Column(String(20), default="discord")  # discord | local | meet
    guild_id = Column(String(30), nullable=True)
    channel_id = Column(String(30), nullable=True)
    channel_name = Column(String(100), nullable=True)
    status = Column(String(20), default="idle")  # idle | recording | paused | stopped
    started_at = Column(DateTime, nullable=True)
    stopped_at = Column(DateTime, nullable=True)
    duration_sec = Column(Float, default=0.0)
    created_at = Column(DateTime, default=datetime.utcnow)
    # 區網共用：檢視者看得到這場（services/sharing.py）。舊資料升級時一律為不分享
    shared = Column(Boolean, nullable=False, default=False, server_default="0")
    # 會議資料夾的完整路徑（services/meeting_files.py）：逐字稿、錄音、錄影放在這裡；第一次需要時才建立
    folder = Column(String(500), nullable=True)

    segments = relationship("TranscriptSegment", back_populates="meeting", cascade="all, delete-orphan")
    # 人員進出紀錄（services/presence.py）：刪除會議時一併刪除
    attendance = relationship("MeetingAttendance", cascade="all, delete-orphan")

    def to_dict(self):
        return {
            "id": self.id,
            "title": self.title,
            "platform": self.platform,
            "guild_id": self.guild_id,
            "channel_id": self.channel_id,
            "channel_name": self.channel_name,
            "status": self.status,
            "started_at": iso_utc(self.started_at),
            "stopped_at": iso_utc(self.stopped_at),
            "duration_sec": self.duration_sec,
            "created_at": iso_utc(self.created_at),
            "segment_count": len(self.segments) if self.segments else 0,
            "shared": bool(self.shared),
        }


class TranscriptSegment(Base):
    __tablename__ = "transcript_segments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    meeting_id = Column(String(36), ForeignKey("meetings.id"), nullable=False)
    speaker_id = Column(String(50), nullable=False)      # Discord user ID or local name
    speaker_name = Column(String(100), default="Unknown")
    text = Column(Text, nullable=False)
    timestamp = Column(Float, nullable=False)             # 相對會議開始的秒數
    created_at = Column(DateTime, default=datetime.utcnow)
    confidence = Column(Float, default=0.0)
    language = Column(String(10), default="zh")

    meeting = relationship("Meeting", back_populates="segments")

    def to_dict(self):
        ts = self.timestamp or 0
        h, m, s = int(ts // 3600), int((ts % 3600) // 60), int(ts % 60)
        return {
            "id": self.id,
            "meeting_id": self.meeting_id,
            "speaker_id": self.speaker_id,
            "speaker_name": self.speaker_name,
            "text": self.text,
            "timestamp": self.timestamp,
            "time_display": f"{h:02d}:{m:02d}:{s:02d}",
            "confidence": self.confidence,
            "language": self.language,
            "created_at": iso_utc(self.created_at),
        }


class MeetingAttendance(Base):
    """人員進出紀錄：錄音中每次進入 / 離開一筆（services/presence.py、.claude/SPEC-2026-12-13-participants.md）。
    不存 IP、瀏覽器、系統：匯出檔會放這些紀錄，而檢視者也能下載匯出檔"""
    __tablename__ = "meeting_attendance"

    id = Column(Integer, primary_key=True, autoincrement=True)
    meeting_id = Column(String(36), ForeignKey("meetings.id"), nullable=False, index=True)
    participant = Column(String(16), nullable=False)    # 每次登入隨機產生的代號（主持人為 host）
    role = Column(String(10), nullable=False)           # host / viewer
    name = Column(String(60), nullable=False)
    device = Column(String(10), nullable=False)         # 手機 / 平板 / 電腦 / 其他
    joined_at = Column(DateTime, nullable=False)        # UTC
    left_at = Column(DateTime, nullable=True)           # 程式當機等沒有記到時為空
