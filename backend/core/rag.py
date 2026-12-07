"""
MeetingOS RAG 引擎 — 基於 ChromaDB 的向量檢索
每個 transcript segment 自動索引至 ChromaDB，
查詢時按語意相似度撈取最相關段落作為 LLM 上下文。
"""

import logging
import threading
from pathlib import Path
from typing import List, Optional

import chromadb
from chromadb.config import Settings as ChromaSettings
from chromadb.utils import embedding_functions

from backend.config import DATA_DIR
from backend.db.database import get_session
from backend.db.models import Meeting, TranscriptSegment

logger = logging.getLogger("meetingos.rag")

# Embedding 模型：multilingual-e5-base（支援 100+ 語言，中文優秀）
EMBEDDING_MODEL = "intfloat/multilingual-e5-base"
# 固定版本：模型庫日後更新時，新舊向量不會混在同一個索引裡（換版本需要重建索引）
EMBEDDING_REVISION = "d128750597153bb5987e10b1c3493a34e5a4502a"  # pragma: allowlist secret（公開 commit 版本，不是金鑰）

CHROMA_DIR = DATA_DIR / "chroma"
CHROMA_DIR.mkdir(parents=True, exist_ok=True)

# 全域 ChromaDB client (persistent)
_client: Optional[chromadb.ClientAPI] = None
_collection = None


def _get_client():
    global _client
    if _client is None:
        _client = chromadb.PersistentClient(
            path=str(CHROMA_DIR),
            settings=ChromaSettings(anonymized_telemetry=False),
        )
    return _client


_init_lock = threading.Lock()


COLLECTION_NAME = "transcript_segments_e5"


def _get_collection():
    """取得或建立 transcript segments collection

    問答（執行緒池）與錄音索引（rag-index 執行緒）可能同時第一次呼叫；
    以鎖確保 embedding 模型只載入一次（載入約需數秒到 20 秒）。
    """
    global _collection
    if _collection is None:
        with _init_lock:
            if _collection is None:
                client = _get_client()
                ef = embedding_functions.SentenceTransformerEmbeddingFunction(
                    model_name=EMBEDDING_MODEL,
                    revision=EMBEDDING_REVISION,
                )
                _collection = client.get_or_create_collection(
                    name=COLLECTION_NAME,
                    embedding_function=ef,
                    metadata={"hnsw:space": "cosine"},
                )
    return _collection


def _segment_id(seg_id: int) -> str:
    return f"seg_{seg_id}"


def _fmt_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


# ── 索引操作 ──────────────────────────

def index_segment(segment: TranscriptSegment):
    """將單個 transcript segment 索引到 ChromaDB"""
    if not segment.text or len(segment.text.strip()) < 2:
        return

    col = _get_collection()
    doc_id = _segment_id(segment.id)

    col.upsert(
        ids=[doc_id],
        documents=[segment.text],
        metadatas=[{
            "meeting_id": segment.meeting_id,
            "speaker_id": segment.speaker_id,
            "speaker_name": segment.speaker_name,
            "timestamp": segment.timestamp,
            "confidence": segment.confidence or 0.0,
            "language": segment.language or "zh",
        }],
    )


def _collection_for_delete():
    """刪除不需要 embedding：尚未載入模型時直接取 collection（實測 0.1 秒），
    不必為了刪除載入約 20 秒的模型。尚未建立任何索引時回傳 None"""
    if _collection is not None:
        return _collection
    try:
        return _get_client().get_collection(COLLECTION_NAME)
    except Exception:
        return None


def delete_meeting_index(meeting_id: str) -> None:
    """刪除一場會議的檢索索引"""
    col = _collection_for_delete()
    if col is not None:
        col.delete(where={"meeting_id": meeting_id})


def delete_segment_index(segment_id: int) -> None:
    """刪除一個段落的檢索索引"""
    col = _collection_for_delete()
    if col is not None:
        col.delete(ids=[_segment_id(segment_id)])


def reindex_segments(segments) -> None:
    """使用者編輯過的段落：以新內容覆寫索引；改到太短（不會被索引）的，刪除舊的索引，
    否則問答仍會搜到改之前的文字"""
    for seg in segments:
        if not seg.text or len(seg.text.strip()) < 2:
            delete_segment_index(seg.id)
        else:
            index_segment(seg)


def index_meeting(meeting_id: str) -> int:
    """將整個 meeting 的所有 segments 索引到 ChromaDB"""
    session = get_session()
    try:
        segments = (
            session.query(TranscriptSegment)
            .filter(TranscriptSegment.meeting_id == meeting_id)
            .order_by(TranscriptSegment.timestamp)
            .all()
        )
        if not segments:
            return 0

        col = _get_collection()
        batch_size = 100
        count = 0

        for i in range(0, len(segments), batch_size):
            batch = segments[i:i + batch_size]
            ids = []
            docs = []
            metas = []

            for seg in batch:
                if not seg.text or len(seg.text.strip()) < 2:
                    continue
                ids.append(_segment_id(seg.id))
                docs.append(seg.text)
                metas.append({
                    "meeting_id": seg.meeting_id,
                    "speaker_id": seg.speaker_id,
                    "speaker_name": seg.speaker_name,
                    "timestamp": seg.timestamp,
                    "confidence": seg.confidence or 0.0,
                    "language": seg.language or "zh",
                })

            if ids:
                col.upsert(ids=ids, documents=docs, metadatas=metas)
                count += len(ids)

        logger.info(f"Indexed {count} segments for meeting {meeting_id}")
        return count
    finally:
        session.close()


def reindex_all() -> int:
    """重新索引所有 meetings"""
    session = get_session()
    try:
        meetings = session.query(Meeting).all()
        total = 0
        for m in meetings:
            total += index_meeting(m.id)
        logger.info(f"Reindexed all: {total} segments across {len(meetings)} meetings")
        return total
    finally:
        session.close()


# ── BM25 搜尋 ──────────────────────────

def _bm25_search(query_text, meeting_ids=None, n_results=30):
    """BM25 關鍵字搜尋"""
    import re
    from rank_bm25 import BM25Okapi

    session = get_session()
    try:
        q = session.query(TranscriptSegment).order_by(TranscriptSegment.timestamp)
        if meeting_ids and "ALL" not in meeting_ids:
            q = q.filter(TranscriptSegment.meeting_id.in_(meeting_ids))
        segments = q.all()
        if not segments:
            return []

        def tokenize(text):
            return re.findall(r'[a-zA-Z0-9]+|[\u4e00-\u9fff]', text.lower())

        corpus = [tokenize(seg.text) for seg in segments]
        if not corpus or all(len(c) == 0 for c in corpus):
            return []

        bm25 = BM25Okapi(corpus)
        scores = bm25.get_scores(tokenize(query_text))
        indexed = sorted(enumerate(scores), key=lambda x: -x[1])[:n_results]

        results = []
        for idx, score in indexed:
            if score <= 0:
                continue
            seg = segments[idx]
            results.append({
                "text": seg.text,
                "speaker_name": seg.speaker_name,
                "timestamp": seg.timestamp,
                "time_display": _fmt_time(seg.timestamp),
                "meeting_id": seg.meeting_id,
                "score": round(float(score), 3),
                "method": "bm25",
            })
        return results
    finally:
        session.close()


# ── 向量搜尋 ──────────────────────────

def _vector_search(query_text, meeting_ids=None, n_results=30):
    """ChromaDB 向量語意搜尋"""
    col = _get_collection()
    if col.count() == 0:
        return []

    where_filter = None
    if meeting_ids and "ALL" not in meeting_ids:
        if len(meeting_ids) == 1:
            where_filter = {"meeting_id": meeting_ids[0]}
        else:
            where_filter = {"meeting_id": {"$in": meeting_ids}}

    try:
        results = col.query(
            query_texts=[query_text],
            n_results=min(n_results, col.count()),
            where=where_filter,
        )
    except Exception as e:
        logger.error(f"ChromaDB query error: {e}")
        return []

    if not results or not results["documents"] or not results["documents"][0]:
        return []

    output = []
    for doc, meta, dist in zip(
        results["documents"][0],
        results["metadatas"][0],
        results["distances"][0] if results.get("distances") else [0] * len(results["documents"][0]),
    ):
        output.append({
            "text": doc,
            "speaker_name": meta.get("speaker_name", "Unknown"),
            "timestamp": meta.get("timestamp", 0),
            "time_display": _fmt_time(meta.get("timestamp", 0)),
            "meeting_id": meta.get("meeting_id", ""),
            "score": round(1 - dist, 3),
            "method": "vector",
        })
    return output


# ── RRF 融合 ──────────────────────────

def _segment_key(item):
    """同一個逐字稿段落的識別：會議 + 時間 + 說話者 + 文字。
    原本只用文字當鍵，不同人 / 不同場說的同一句話（例：「好」「對」「沒問題」）只留一筆"""
    return (item.get("meeting_id", ""), round(float(item.get("timestamp") or 0), 2),
            item.get("speaker_name", ""), item["text"])


def _rrf(vec_results, bm25_results, k=60, n=15):
    """Reciprocal Rank Fusion"""
    scores = {}
    items = {}
    methods = {}

    for rank, item in enumerate(vec_results):
        key = _segment_key(item)
        scores[key] = scores.get(key, 0) + 1.0 / (k + rank)
        items.setdefault(key, item)
        methods.setdefault(key, set()).add("vector")

    for rank, item in enumerate(bm25_results):
        key = _segment_key(item)
        scores[key] = scores.get(key, 0) + 1.0 / (k + rank)
        items.setdefault(key, item)
        methods.setdefault(key, set()).add("bm25")

    ranked = sorted(scores.keys(), key=lambda x: -scores[x])
    # 原始 RRF 分數最高只有 2/k（約 0.033），畫面顯示成百分比時每個來源都是「3%」。
    # 換算成 0～1：兩種檢索都排第一 = 1，只有一種檢索排第一 = 0.5
    best = 2.0 / k
    return [{
        **items[key],
        "score": round(scores[key] / best, 3),
        "method": "+".join(sorted(methods[key])),
    } for key in ranked[:n]]


# ── Hybrid Search ─────────────────────

def query_segments(query_text, meeting_ids=None, n_results=15, hybrid=True):
    """Hybrid Search：向量 + BM25 + RRF 融合"""
    if not hybrid:
        return _vector_search(query_text, meeting_ids, n_results)

    vec = _vector_search(query_text, meeting_ids, 30)
    bm25 = _bm25_search(query_text, meeting_ids, 30)
    return _rrf(vec, bm25, n=n_results)


def build_rag_context(
    query_text: str,
    meeting_ids: Optional[List[str]] = None,
    n_results: int = 15,
) -> str:
    """
    查詢後組裝成 LLM 可用的上下文字串。
    """
    return format_rag_context(query_segments(query_text, meeting_ids, n_results))


def format_rag_context(results: List[dict]) -> str:
    """把檢索結果組裝成 LLM 上下文（附會議名稱）"""
    if not results:
        return "（目前沒有相關的會議記錄內容）"

    # 取得 meeting titles
    meeting_titles = {}
    if results:
        unique_ids = set(r["meeting_id"] for r in results)
        session = get_session()
        try:
            meetings = session.query(Meeting).filter(Meeting.id.in_(unique_ids)).all()
            for m in meetings:
                meeting_titles[m.id] = m.title or m.channel_name or "未命名"
        finally:
            session.close()

    lines = []
    for r in results:
        title = meeting_titles.get(r["meeting_id"], "未知會議")
        lines.append(f"[{r['time_display']}] [{title}] {r['speaker_name']}: {r['text']} (相關度: {r['score']})")

    return "\n".join(lines)


# ── 管理操作 ──────────────────────────

def get_stats() -> dict:
    """取得 ChromaDB 統計"""
    col = _get_collection()
    return {
        "total_segments": col.count(),
        "chroma_dir": str(CHROMA_DIR),
    }
