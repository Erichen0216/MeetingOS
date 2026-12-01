"""
一次性資料轉換：把既有逐字稿段落轉為繁體中文 + 全形標點，並同步更新 RAG 索引。

新錄製的段落已在 audio_pipeline 輸出端自動轉換；此腳本處理轉換機制上線前的舊資料。
判定與轉換規則與 backend/core/zh_text.py 相同（只轉簡體段落，已是繁體的不動）。

用法（於 repo 根目錄）：
    python scripts/convert_db_to_traditional.py            # 預覽（不寫入）
    python scripts/convert_db_to_traditional.py --apply    # 先備份 DB，再寫入並重建受影響段落的索引
"""

import argparse
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 與 backend/main.py 相同：HTTPS 用系統憑證庫（重建索引會連 HuggingFace 檢查 embedding 模型）
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

from backend.config import DATA_DIR  # noqa: E402
from backend.core.zh_text import to_traditional_transcript  # noqa: E402
from backend.db.database import get_session  # noqa: E402
from backend.db.models import TranscriptSegment  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="實際寫入（預設只預覽）")
    args = parser.parse_args()

    session = get_session()
    try:
        segments = session.query(TranscriptSegment).order_by(TranscriptSegment.id).all()
        changes = [(seg, to_traditional_transcript(seg.text)) for seg in segments]
        changes = [(seg, new) for seg, new in changes if new != seg.text]

        print(f"共 {len(segments)} 段，需轉換 {len(changes)} 段")
        for seg, new in changes:
            print(f"  #{seg.id}: {seg.text[:50]}")
            print(f"     → {new[:50]}")

        if not args.apply:
            print("\n（預覽模式，未寫入。確認無誤後加上 --apply）")
            return
        if not changes:
            return

        db_path = DATA_DIR / "meetings.db"
        backup = db_path.with_name(f"meetings.backup-{datetime.now():%Y%m%d-%H%M%S}.db")
        shutil.copy2(db_path, backup)
        print(f"\n已備份資料庫：{backup}")

        for seg, new in changes:
            seg.text = new
        session.commit()
        print(f"已更新 {len(changes)} 段")

        from backend.core.rag import index_segment
        for seg, _ in changes:
            index_segment(seg)
        print(f"已重建 {len(changes)} 段的 RAG 索引")
    finally:
        session.close()


if __name__ == "__main__":
    main()
