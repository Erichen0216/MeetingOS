"""
時間格式工具

資料庫一律以「不含時區資訊的 UTC」儲存（`datetime.utcnow()`）。輸出時：
- API / JSON：加上明確的 UTC 標記（+00:00）。沒有時區標記的 ISO 字串會被瀏覽器當成
  本地時間解讀，導致台灣時間 16:40 的會議顯示成 08:40。
- 給人看的文字與檔名：換算成本機時區。
"""

from datetime import datetime, timezone
from typing import Optional


def iso_utc(dt: Optional[datetime]) -> Optional[str]:
    """DB 的 UTC 時間 → 含時區標記的 ISO 字串，例：2026-12-01T08:40:40.593783+00:00"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def to_local(dt: Optional[datetime]) -> Optional[datetime]:
    """DB 的 UTC 時間 → 本機時區時間"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()
