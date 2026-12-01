"""
安全的檔案路徑解析：只允許存取指定資料夾內的單一檔案

實測漏洞（2026-12-01）：GET /api/meetings/{id}/download/..%5C..%5C.env
在 Windows 上可讀到 backend/.env（含 LLM API 金鑰）。
"""

from pathlib import Path
from typing import Optional


def safe_child(base: Path, filename: str) -> Optional[Path]:
    """回傳 base 資料夾內名為 filename 的檔案路徑；不合法時回傳 None

    拒絕：空字串、「.」「..」、含 / 或 \\ 的名稱、磁碟代號（C:）、
    以及解析後不在 base 底下的路徑。不檢查檔案是否存在。
    """
    if not filename or filename in (".", ".."):
        return None
    if any(ch in filename for ch in ("/", "\\", ":", "\0")):
        return None
    base_resolved = base.resolve()
    candidate = (base_resolved / filename).resolve()
    if candidate.parent != base_resolved:
        return None
    return candidate
