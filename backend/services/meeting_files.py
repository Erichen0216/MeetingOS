"""
會議資料夾：每場會議的輸出（逐字稿、錄音、錄影、人員進出紀錄）放在同一個資料夾

規格：.claude/SPEC-2026-12-13-recording-and-folders.md

<會議輸出資料夾>（設定 MEETING_OUTPUT_DIR；預設 backend/data/meetings）
└─ 2026-12-13 1430 產品週會/
   ├─ 逐字稿.txt、逐字稿.json、人員進出紀錄.csv
   ├─ 錄音.m4a
   └─ 錄影.mp4（錄影-2.mp4…）＋同名字幕檔 錄影.srt、media.json

- 資料夾的完整路徑存在 meetings.folder：改了輸出資料夾的設定，只影響之後的會議
- 刪除時只刪程式產生的檔案；使用者自己放進去的檔案保留，資料夾空了才刪
"""

import logging
import re
import threading
from pathlib import Path
from typing import Optional

import backend.config as config
from backend.core.timeutil import to_local

logger = logging.getLogger("meetingos.files")

TXT = "逐字稿.txt"
JSON = "逐字稿.json"
ATTENDANCE_CSV = "人員進出紀錄.csv"
AUDIO = "錄音.m4a"
MEDIA_JSON = "media.json"
# 程式產生的檔案（刪除會議時只刪這些）
_GENERATED_RE = re.compile(
    r"^(逐字稿\.(txt|json)|人員進出紀錄\.csv|錄音\.m4a|media\.json|"
    r"錄影(-\d+)?(（未合併）)?\.(mp4|webm|srt)|\.[^/\\]+\.(pcm|part\.(mp4|webm)|tmp\.(mp4|webm|m4a)|srt\.tmp))$")
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_DEFAULT_TITLE = re.compile(r"^本機錄音 — \d{1,2}:\d{2}$")
MAX_TITLE = 60

_lock = threading.Lock()


def output_root() -> Path:
    """會議輸出資料夾（每次讀設定：設定頁改了立即生效；測試換成暫存資料夾）"""
    custom = (config.load_settings().meeting_output_dir or "").strip()
    return Path(custom) if custom else config.BACKEND_ROOT / "data" / "meetings"


def folder_name(meeting) -> str:
    """本機時間「YYYY-MM-DD HHMM」＋會議名稱（預設名稱只用時間）"""
    when = to_local(meeting.started_at or meeting.created_at)
    stamp = when.strftime("%Y-%m-%d %H%M") if when else "未知時間"
    title = " ".join(_BAD_CHARS.sub(" ", meeting.title or "").split()).strip(" .")[:MAX_TITLE]
    if not title or _DEFAULT_TITLE.match(meeting.title or ""):
        return stamp
    return f"{stamp} {title}"


def _unique(parent: Path, name: str, own: Optional[Path] = None) -> Path:
    path = parent / name
    n = 2
    while path.exists() and path != own:
        path = parent / f"{name} ({n})"
        n += 1
    return path


def get_folder(meeting) -> Optional[Path]:
    """這場會議的資料夾（還沒建立過 → None）"""
    if not getattr(meeting, "folder", None):
        return None
    return Path(meeting.folder)


def ensure_folder(meeting_id: str) -> Optional[Path]:
    """取得（沒有就建立）這場會議的資料夾。會議不存在 → None"""
    from backend.db.database import get_session
    from backend.db.models import Meeting
    with _lock:
        session = get_session()
        try:
            meeting = session.get(Meeting, meeting_id)
            if meeting is None:
                return None
            if meeting.folder:
                path = Path(meeting.folder)
            else:
                root = output_root()
                path = _unique(root, folder_name(meeting))
                meeting.folder = str(path)
                session.commit()
            path.mkdir(parents=True, exist_ok=True)
            return path
        finally:
            session.close()


def rename_folder(meeting_id: str) -> Optional[Path]:
    """會議改名後，資料夾一起改名。錄音／背景轉逐字稿／檔案轉錄進行中不改（檔案正在寫入）。
    改不了（檔案被其他程式開著等）就維持原名，回傳目前的資料夾"""
    from backend.db.database import get_session
    from backend.db.models import Meeting
    with _lock:
        session = get_session()
        try:
            meeting = session.get(Meeting, meeting_id)
            if meeting is None or not meeting.folder:
                return None
            old = Path(meeting.folder)
            if meeting.status in ("recording", "paused", "processing") or not old.is_dir():
                return old
            new = _unique(old.parent, folder_name(meeting), own=old)
            if new == old:
                return old
            try:
                old.rename(new)
            except OSError as e:
                logger.warning(f"Could not rename meeting folder: {type(e).__name__}")
                return old
            meeting.folder = str(new)
            session.commit()
            return new
        finally:
            session.close()


def is_generated(name: str) -> bool:
    return bool(_GENERATED_RE.match(name))


def delete_generated(folder: Optional[Path]) -> int:
    """刪除程式產生的檔案；資料夾空了才刪掉資料夾。回傳刪除的檔案數"""
    if folder is None or not folder.is_dir():
        return 0
    count = 0
    for p in folder.iterdir():
        if p.is_file() and is_generated(p.name):
            try:
                p.unlink()
                count += 1
            except OSError as e:
                logger.warning(f"Could not delete {p.suffix} file: {type(e).__name__}")
    try:
        folder.rmdir()                  # 只在空的時候成功
    except OSError:
        pass
    return count


def list_files(folder: Optional[Path]) -> list:
    """資料夾內使用者看得到的檔案（不含暫存與 media.json）"""
    if folder is None or not folder.is_dir():
        return []
    out = []
    for p in sorted(folder.iterdir(), key=lambda x: x.name):
        if not p.is_file() or p.name.startswith(".") or p.name == MEDIA_JSON:
            continue
        suffix = p.suffix.lower()
        kind = ("video" if suffix in (".mp4", ".webm") else "audio" if suffix in (".m4a", ".wav", ".mp3")
                else "transcript" if suffix in (".txt", ".json") else "table" if suffix == ".csv"
                else "subtitle" if suffix == ".srt" else "other")
        out.append({"name": p.name, "size": p.stat().st_size, "type": kind})
    return out


def file_in(folder: Optional[Path], name: str) -> Optional[Path]:
    """資料夾內的單一檔名（擋下 ..、路徑、暫存檔）"""
    from backend.core.safe_path import safe_child
    if folder is None or not name or name.startswith("."):
        return None
    path = safe_child(folder, name)
    return path if path is not None and path.is_file() else None


def open_in_explorer(path: Path) -> bool:
    """在檔案總管開啟（只限主持人電腦本機）"""
    import os
    try:
        path.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(str(path))      # nosec B606：開啟程式自己的輸出資料夾
            return True
    except OSError as e:
        logger.warning(f"Could not open folder: {type(e).__name__}")
    return False

