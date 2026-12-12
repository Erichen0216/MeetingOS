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

    segments = relationship("TranscriptSegment", back_populates="meeting", cascade="all, delete-orphan")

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
