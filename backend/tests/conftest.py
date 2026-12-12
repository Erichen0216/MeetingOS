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
# TestClient 預設以 Host: testserver 送出請求；後端只接受本機名稱（見 origin_guard.py）
os.environ["MEETINGOS_ALLOWED_HOSTS"] = "testserver"
# 會後分辨說話者預設關閉：會下載模型、佔用 CPU；需要的測試自行開啟（test_diarization.py）
os.environ["AUTO_DIARIZATION"] = "False"
# 區網共用的共用入口只綁本機：綁 0.0.0.0 時 Windows 防火牆會跳出詢問視窗（services/sharing.py）
os.environ["MEETINGOS_SHARING_BIND"] = "127.0.0.1"

# load_settings() 會把 backend/.env 的每一項寫進環境變數：不讀使用者真正的 .env，
# 否則 .env 裡的 DB_URL 會蓋掉上面的暫存資料庫，金鑰等設定也會被帶進測試
import backend.config as _config  # noqa: E402

_config.BACKEND_ROOT = _TMP


def pytest_sessionfinish(session, exitstatus):
    # 只在測試真的用到資料庫時才關閉連線：CI 的「Log output validation」只裝 pytest，
    # 在這裡 import 資料庫模組會因為沒有 sqlalchemy 而失敗
    import sys
    database = sys.modules.get("backend.db.database")
    if database is not None and database._engine is not None:
        database._engine.dispose()
    shutil.rmtree(_TMP, ignore_errors=True)
