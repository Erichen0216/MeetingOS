"""
MeetingOS ORM Models — Meeting + TranscriptSegment
"""

import uuid
from datetime import datetime

from sqlalchemy import Column, String, Text, Float, DateTime, ForeignKey, Integer
from sqlalchemy.orm import relationship

from backend.db.database import Base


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
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "stopped_at": self.stopped_at.isoformat() if self.stopped_at else None,
            "duration_sec": self.duration_sec,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "segment_count": len(self.segments) if self.segments else 0,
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
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
