"""
時間格式工具測試：DB 存 UTC，輸出時標註 UTC / 換算本機時間
"""

from datetime import datetime, timedelta, timezone

from backend.core.timeutil import iso_utc, to_local


def test_iso_utc_marks_naive_as_utc():
    assert iso_utc(datetime(2026, 12, 1, 8, 40, 40)) == "2026-12-01T08:40:40+00:00"


def test_iso_utc_keeps_aware_datetime():
    taipei = timezone(timedelta(hours=8))
    assert iso_utc(datetime(2026, 12, 1, 16, 40, 40, tzinfo=taipei)) == "2026-12-01T16:40:40+08:00"


def test_none():
    assert iso_utc(None) is None
    assert to_local(None) is None


def test_to_local_is_same_instant():
    utc_naive = datetime(2026, 12, 1, 8, 40, 40)
    local = to_local(utc_naive)
    assert local.tzinfo is not None
    assert local == utc_naive.replace(tzinfo=timezone.utc)   # 同一個時間點
    offset = local.utcoffset()
    assert (local.replace(tzinfo=None) - utc_naive) == offset  # 牆上時間差 = 本機時區偏移
