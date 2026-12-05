"""
測試共用設定：一律使用暫存資料庫

多個測試以 TestClient(app) 啟動整個後端，啟動流程會建立資料表、並把「錄音中」的會議收尾
（recover_unfinished_meetings）。若用預設的 backend/data/meetings.db，在本機跑測試時
會讀寫使用者真正的會議資料（錄音中跑測試，正在錄的會議會被標記為完成）。
"""

import os
import shutil
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="meetingos-test-"))
os.environ["DB_URL"] = f"sqlite:///{(_TMP / 'meetings.db').as_posix()}"


def pytest_sessionfinish(session, exitstatus):
    from backend.db import database
    if database._engine is not None:
        database._engine.dispose()
    shutil.rmtree(_TMP, ignore_errors=True)
