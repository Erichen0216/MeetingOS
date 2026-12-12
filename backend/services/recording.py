"""
本機錄音服務 — 錄音狀態 + 轉錄回調編排

持有全域錄音狀態（Audio Pipeline、本機收音、目前會議 ID），
串接 LocalAudioCapture → AudioPipeline → DB / RAG / WebSocket / 即時糾錯。

注意：狀態以模組層級變數保存，外部請以 `recording.current_meeting_id`
（模組屬性）讀取，不要 `from ... import current_meeting_id`，否則會拿到過期值。
"""

import asyncio
import copy
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from backend.config import load_settings
from backend.db.database import get_session
from backend.db.models import Meeting, TranscriptSegment
from backend.core.audio_pipeline import AudioPipeline, PartialTranscript, TranscriptResult
from backend.core.local_audio import LocalAudioCapture
from backend.api import transcript as transcript_api
from backend.services import diarization as diarization_service
from backend.services import post_transcription
from backend.services import media
from backend.services import presence
from backend.services import sharing

logger = logging.getLogger("meetingos")

# ── 全域狀態 ──────────────────────────

settings = load_settings()
audio_pipeline: AudioPipeline = None
local_audio: LocalAudioCapture = None
current_meeting_id: str = None
SYSTEM_SPEAKER_ID = "local_system"   # on_local_audio_chunk：f"local_{track}"
MIC_SPEAKER_ID = "local_mic"


# ── 回調函數 ──────────────────────────

async def on_transcript(result: TranscriptResult):
    """Audio Pipeline 輸出回調（錄音中即時轉錄）"""
    if not current_meeting_id:
        return
    await save_transcript(current_meeting_id, result)


async def save_transcript(meeting_id: str, result: TranscriptResult, after_meeting: bool = False):
    """
    一句轉好的逐字稿：
    1. 存入 DB
    2. 廣播到 WebSocket
    3. 建立檢索索引、AI 校正（背景）

    after_meeting：停止錄音後才轉的（services/post_transcription.py）；畫面不放進即時字幕
    會議 ID 由呼叫端傳入：停止錄音後 current_meeting_id 會被清除（或換成下一場）
    """
    # DB 寫入
    session = get_session()
    try:
        segment = TranscriptSegment(
            meeting_id=meeting_id,
            speaker_id=str(result.speaker_id),
            speaker_name=result.speaker_name,
            text=result.text,
            timestamp=result.timestamp,
            confidence=result.confidence,
            language=result.language,
        )
        session.add(segment)
        session.commit()
        seg_id = segment.id          # 讀取會觸發 refresh，載入全部欄位
        session.expunge(segment)     # 脫離 session，交給背景執行緒唯讀使用
    except Exception as e:
        session.rollback()
        logger.error(f"DB write error: {e}")
        return
    finally:
        session.close()

    # 對方那一軌的語句暫存起來，停止錄音後分辨說話者。麥克風那一軌平常就是「我」；
    # 會議室模式（多人共用麥克風）才也暫存（services/diarization.py 依設定決定是否寫入）
    if result.audio is not None:
        if result.speaker_id == SYSTEM_SPEAKER_ID:
            diarization_service.add(meeting_id, seg_id, result.audio)
        elif result.speaker_id == MIC_SPEAKER_ID:
            diarization_service.add(meeting_id, seg_id, result.audio, track=diarization_service.MIC,
                                    name=result.speaker_name)

    # WebSocket 廣播
    await transcript_api.broadcast_transcript({
        "type": "transcript",
        "meeting_id": meeting_id,
        "after_meeting": after_meeting,
        "segment": {
            "id": seg_id,
            "speaker_id": str(result.speaker_id),
            "speaker_name": result.speaker_name,
            "text": result.text,
            "timestamp": result.timestamp,
            "inference_ms": result.inference_ms,
        }
    })

    # 即時 RAG 索引（背景，不阻塞廣播與事件迴圈）
    asyncio.create_task(_index_segment_async(segment))

    # 每次讀取最新設定：在設定視窗開啟 / 關閉 AI 校正後立即生效，不必重啟
    if load_settings().enable_correction:
        task = asyncio.create_task(_async_correct_transcript(seg_id, meeting_id, result.text))
        _pending_corrections.add(task)
        task.add_done_callback(_pending_corrections.discard)


async def on_partial(partial: PartialTranscript):
    """還在說的這一句的暫定文字：只廣播到畫面，不寫入資料庫（說完後由正式文字取代）"""
    if not current_meeting_id:
        return
    await transcript_api.broadcast_transcript({
        "type": "transcript_partial",
        "meeting_id": current_meeting_id,
        "speaker_id": str(partial.speaker_id),
        "speaker_name": partial.speaker_name,
        "text": partial.text,          # 空字串 = 清除這位說話者的暫定文字
        "timestamp": partial.timestamp,
    })


# 進行中的 AI 校正：停止錄音時等它們完成，匯出的才是校正後的文字
# （同時保留 task 參考，避免 asyncio 只持有弱參考時被回收）
_pending_corrections: set = set()
CORRECTION_WAIT_ON_STOP_SEC = 15.0   # 每段校正本身最多 10 秒（llm.CORRECTION_TIMEOUT_SEC）


async def _async_correct_transcript(seg_id: int, meeting_id: str, original_text: str):
    from backend.core.llm import correct_transcript_async

    corrected_text = await correct_transcript_async(original_text)
    if corrected_text and corrected_text != original_text:
        # Update DB
        session = get_session()
        segment = None
        try:
            # 校正期間使用者已經手動改過（或刪除）這段：以使用者的版本為準，不覆寫。
            # 判斷與寫入在同一句 UPDATE 完成：先讀再寫時，使用者的修改可能剛好在兩者之間存入而被蓋掉
            updated = (session.query(TranscriptSegment)
                       .filter(TranscriptSegment.id == seg_id, TranscriptSegment.text == original_text)
                       .update({TranscriptSegment.text: corrected_text}, synchronize_session=False))
            session.commit()
            if updated:
                segment = session.get(TranscriptSegment, seg_id)
                session.expunge(segment)
        except Exception as e:
            logger.error(f"Failed to save corrected text: {e}")
            session.rollback()
            segment = None
        finally:
            session.close()

        if segment is None:
            return

        # 以修正後文字覆寫 RAG 索引（同一個 seg id upsert），讓檢索與 DB 一致
        asyncio.create_task(_index_segment_async(segment))

        # Broadcast correction
        await transcript_api.broadcast_transcript({
            "type": "transcript_correction",
            "meeting_id": meeting_id,
            "segment_id": seg_id,
            "text": corrected_text
        })


# RAG 索引專用的單一 worker thread：
# - 首次索引會載入 embedding 模型（數秒），不能在事件迴圈裡同步執行
# - 單執行緒確保同一段落「原文索引 → 糾錯後覆寫」的順序，也避免模型被並行載入兩次
_rag_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rag-index")


async def _index_segment_async(segment: TranscriptSegment):
    from backend.core.rag import index_segment
    try:
        await asyncio.get_running_loop().run_in_executor(_rag_executor, index_segment, segment)
    except Exception as e:
        logger.warning(f"RAG index error (non-fatal): {e}")


async def reindex_edited_segments(segments: list):
    """使用者編輯過的段落重新索引（與錄音中的索引共用同一個執行緒，維持先後順序）"""
    from backend.core import rag
    try:
        await asyncio.get_running_loop().run_in_executor(_rag_executor, rag.reindex_segments, segments)
    except Exception as e:
        logger.warning(f"RAG reindex of edited segments failed (non-fatal): {e}")


async def delete_meeting_index_async(meeting_id: str):
    from backend.core import rag
    try:
        await asyncio.get_running_loop().run_in_executor(_rag_executor, rag.delete_meeting_index, meeting_id)
    except Exception as e:
        logger.warning(f"RAG index delete of meeting failed (non-fatal): {e}")


def index_recovered_meetings(meeting_ids: list) -> None:
    """當機後收尾的會議重建檢索索引（背景執行緒）：錄音中排隊、檔案轉錄途中的段落都還沒有索引"""
    from backend.core import rag

    def run():
        for mid in meeting_ids:
            try:
                rag.index_meeting(mid)
            except Exception as e:
                logger.warning(f"RAG index of recovered meeting failed (non-fatal): {e}")
    if meeting_ids:
        _rag_executor.submit(run)


async def delete_segment_index_async(segment_id: int):
    from backend.core import rag
    try:
        await asyncio.get_running_loop().run_in_executor(_rag_executor, rag.delete_segment_index, segment_id)
    except Exception as e:
        logger.warning(f"RAG index delete failed (non-fatal): {e}")


def on_local_audio_chunk(track: str, audio, speaker_name: str, start_ago: float = 0.0, forced: bool = False):
    """Local Audio Capture → Audio Pipeline 的橋接"""
    # track: "mic" 或 "system"
    speaker_id = f"local_{track}"
    audio_pipeline.push_chunk(audio, speaker_id, speaker_name, start_ago, continues=forced)


def on_local_audio_keep(track: str, audio) -> None:
    """（收音執行緒）存會議的錄音檔（services/media.py）"""
    media.on_audio(current_meeting_id, track, audio)


def on_local_audio_partial(track: str, audio, speaker_name: str, start_ago: float = 0.0):
    """還沒說完的這一句 → 產生暫定文字（邊說邊出字）"""
    audio_pipeline.push_partial(audio, f"local_{track}", speaker_name, start_ago)


# ── Pipeline 生命週期 ─────────────────

recovered_meeting_ids: list = []   # 上次收尾、需要重建檢索索引的會議


def recover_unfinished_meetings() -> int:
    """啟動時收尾上次沒有正常停止的會議（程式當機、被強制結束、關機）。

    這些會議在資料庫裡永遠停在「錄音中 / 暫停」；改為完成，時長以最後一段逐字稿估計。
    還有語音沒轉完（會後轉錄的暫存檔還在）的會議改為 processing，啟動後由
    post_transcription.resume_leftovers() 接著轉，轉完才標記完成。
    只在啟動時呼叫（此時本程式不可能正在錄音）。回傳收尾的會議數。
    """
    from sqlalchemy import func
    session = get_session()
    try:
        # processing：檔案轉錄、會後轉錄途中程式被關閉（見 file_transcription.py、post_transcription.py）
        stale = session.query(Meeting).filter(Meeting.status.in_(["recording", "paused", "processing"])).all()
        global recovered_meeting_ids
        recovered_meeting_ids = []
        for meeting in stale:
            last_ts = (session.query(func.max(TranscriptSegment.timestamp))
                       .filter(TranscriptSegment.meeting_id == meeting.id).scalar())
            pending = post_transcription.has_spool(meeting.id)
            if last_ts is None and not pending:
                # 一段逐字稿都沒有（剛開始就當機、檔案轉錄還沒轉出任何一段）：不留下空會議
                session.delete(meeting)
                continue
            if last_ts is not None:
                recovered_meeting_ids.append(meeting.id)
            if pending:
                meeting.status = "processing"
                if meeting.stopped_at:          # 已正常停止，只是還沒轉完：時長已是實際錄音時間
                    continue
                end = max(float(last_ts or 0.0), post_transcription.spool_end(meeting.id))
            else:
                meeting.status = "completed"
                end = float(last_ts)
            meeting.duration_sec = round(end, 1)
            if meeting.started_at and not meeting.stopped_at:
                meeting.stopped_at = meeting.started_at + timedelta(seconds=meeting.duration_sec or 0)
        session.commit()
        if stale:
            logger.warning(f"Recovered {len(stale)} meeting(s) left in recording state by an unclean exit.")
        return len(stale)
    except Exception:
        session.rollback()
        logger.exception("Failed to recover unfinished meetings")
        return 0
    finally:
        session.close()


def init_pipeline():
    """App 啟動時建立 Audio Pipeline（尚未載入模型）"""
    global audio_pipeline
    audio_pipeline = AudioPipeline(settings, on_transcript=on_transcript, on_partial=on_partial)


async def shutdown_pipeline():
    """App 關閉時停止 Audio Pipeline"""
    if audio_pipeline:
        await audio_pipeline.stop(drain=False)  # 關閉程式：不等待剩餘轉錄


# ── 錄音控制 ──────────────────────────

def prepare_transcriber(fresh) -> None:
    """（背景執行緒）套用最新的語音辨識設定並載入模型；即時錄音與檔案轉錄共用。

    apply_settings 要等轉錄鎖（上一場可能還在轉錄最後一段），不能在事件迴圈裡呼叫。
    人聲偵測模型（切段用）首次載入約 3 秒；先載好，第一句才不會延遲。
    """
    from backend.core.segmenter import warmup_vad
    audio_pipeline.settings.whisper_initial_prompt = fresh.whisper_initial_prompt
    audio_pipeline.settings.whisper_language = fresh.whisper_language
    transcriber = audio_pipeline.transcriber
    transcriber.apply_settings(fresh.whisper_model, fresh.whisper_device, fresh.whisper_compute_type)
    transcriber.load()
    warmup_vad()


def prepare_capture_only(fresh) -> None:
    """（背景執行緒）不即時轉錄（只錄音）：只需要人聲偵測模型（切段用），不載入語音模型"""
    from backend.core.segmenter import warmup_vad
    warmup_vad()


# 停止錄音時最多等多久讓剩下的語音轉完；超過就改在背景接著轉（post_transcription.py），不丟棄。
# 一般電腦停止時只剩最後一兩句，幾秒內就轉完；只有跟不上講話速度的電腦會超過
STOP_DRAIN_SEC = 20.0


# 開始 / 停止互斥：
# - 防止「載入模型中」時重複按開始，建立兩場會議
# - 停止時要等最後一段語音轉錄完（數秒），期間若又按開始，新的一場必須等上一場收尾完成
_session_lock = asyncio.Lock()


async def start_local_recording(body: dict = None) -> dict:
    """開始本機雙軌錄音"""
    async with _session_lock:
        return await _start_local_recording(body)


async def _start_local_recording(body: dict = None) -> dict:
    global local_audio, current_meeting_id

    if body is None:
        body = {}

    if local_audio and local_audio.is_running:
        return {"error": "已經在錄音中", "ok": False}

    # 首次錄音需 import + 載入 Whisper（約 10 秒以上）；放到 worker thread，
    # 避免期間整個後端（含 /api/status、WebSocket）停止回應
    # 專有名詞提示在設定面板修改後，下次開始錄音即生效（不必重啟）
    # 語言、語音辨識模式（模型 / 裝置 / 精度）同樣下次開始錄音即生效：設定變了就重新載入模型
    # 關閉「即時字幕」：開會期間只錄音，停止後才在背景轉（不佔 CPU，適合較慢的電腦）
    fresh = load_settings()
    live = fresh.live_transcription
    loop = asyncio.get_event_loop()
    try:
        await loop.run_in_executor(None, prepare_transcriber if live else prepare_capture_only, fresh)
    except Exception as e:
        logger.error(f"Failed to load Whisper model: {e}")
        return {"error": "語音模型載入失敗，請確認設定中的 Whisper 模型與運算裝置（詳細原因見後端 log）", "ok": False}

    # 建立會議記錄
    session = get_session()
    try:
        meeting = Meeting(
            title=f"本機錄音 — {datetime.now().strftime('%H:%M')}",
            platform="local",
            channel_name="local",
            status="recording",
            started_at=datetime.utcnow(),
            shared=sharing.share_new_meetings(),     # 區網共用：新錄音預設分享給檢視者（可在設定關閉）
        )
        session.add(meeting)
        session.commit()
        current_meeting_id = meeting.id
        diarization_service.begin(current_meeting_id)
        media.begin(current_meeting_id)          # 會議資料夾與錄音檔（services/meeting_files.py、media.py）
    except Exception as e:
        session.rollback()
        logger.error(f"Failed to create meeting: {e}")
        return {"error": "建立會議記錄失敗，請確認資料庫檔案可寫入（詳細原因見後端 log）", "ok": False}
    finally:
        session.close()

    # 啟動 Audio Pipeline（模型已在上方載入，這裡不會阻塞）
    audio_pipeline.start(loop, spool=None if live else post_transcription.writer(current_meeting_id))

    # 啟動本機錄音
    fresh_settings = load_settings()
    def on_device_error(track: str):
        # 讀取執行緒呼叫：排回事件迴圈廣播，讓畫面提示（原本只寫 log，畫面仍顯示錄音中）
        label = "麥克風" if track == "mic" else "系統音訊"
        asyncio.run_coroutine_threadsafe(transcript_api.broadcast_transcript({
            "type": "device_error",
            "track": track,
            "message": f"{label}收音中斷（裝置可能被拔除或停用）",
        }), loop)

    local_audio = LocalAudioCapture(on_chunk=on_local_audio_chunk, on_partial=on_local_audio_partial,
                                    on_audio=on_local_audio_keep,
                                    on_device_error=on_device_error)

    # 處理前端傳來的參數（如果是 -1 或 None 就使用設定檔的預設值）
    mic_idx = body.get("mic_index")
    lb_idx = body.get("loopback_index")

    if mic_idx is None or mic_idx == -1:
        mic_idx = fresh_settings.mic_device_index
    if lb_idx is None or lb_idx == -1:
        lb_idx = fresh_settings.loopback_device_index

    # 錄音檔的第 0 秒＝現在的會議時間（會議時鐘比收音早一點開始）：同步播放與合併錄影用
    media.set_audio_offset(current_meeting_id, audio_pipeline.elapsed())
    try:
        opened = local_audio.start(
            mic_index=mic_idx if mic_idx != -1 else None,
            loopback_index=lb_idx if lb_idx != -1 else None,
            my_name=body.get("my_name") or fresh_settings.my_speaker_name,
        )
    except Exception:
        # 開始到一半出錯（音訊驅動、設定值異常）：原本回 500，但收音模組已標記為執行中，
        # 狀態顯示「錄音中」卻沒有在收音，也無法再開始。改走下方的回滾
        logger.exception("Local audio capture failed to start")
        opened = {"mic": None, "loopback": None}

    # 兩軌都沒開成功 → 不要假裝在錄音：回滾並回報錯誤
    if not opened["mic"] and not opened["loopback"]:
        try:
            local_audio.stop()
        except Exception:
            logger.exception("Failed to clean up audio capture")
        local_audio = None
        await audio_pipeline.stop(drain=False)  # 開始失敗：沒有要處理的片段
        diarization_service.discard(current_meeting_id)
        media.discard(current_meeting_id)
        post_transcription.discard(current_meeting_id)
        session = get_session()
        try:
            meeting = session.get(Meeting, current_meeting_id)
            if meeting:
                session.delete(meeting)
                session.commit()
        except Exception:
            session.rollback()
        finally:
            session.close()
        current_meeting_id = None
        logger.error("Local recording aborted: no audio device could be opened.")
        return {"error": "無法開啟任何錄音裝置（麥克風與系統音訊皆失敗），請到設定檢查裝置", "ok": False}

    # 人員進出紀錄：主持人與目前在線上的檢視者從現在算起（services/presence.py）
    presence.meeting_started(current_meeting_id)
    # 推送 meeting_start 事件
    await transcript_api.broadcast_meeting_event("meeting_start", {
        "meeting_id": current_meeting_id,
        "channel_name": "本機錄音",
        "members": {},
        "live": live,
    })

    logger.info(f"Local recording started ({'live' if live else 'transcribe after the meeting'}). "
                f"Meeting: {current_meeting_id}")
    return {"ok": True, "meeting_id": current_meeting_id, "devices": opened, "live": live}


def is_live() -> bool:
    """這場錄音是否即時轉錄（關閉即時字幕時為 False）"""
    return bool(audio_pipeline) and getattr(audio_pipeline, "spool", None) is None


def _set_meeting_status(meeting_id: str, status: str):
    session = get_session()
    try:
        meeting = session.get(Meeting, meeting_id)
        if meeting:
            meeting.status = status
            session.commit()
    except Exception as e:
        session.rollback()
        logger.error(f"Failed to update meeting status: {e}")
    finally:
        session.close()


def recording_state() -> str:
    """idle | recording | paused"""
    if not local_audio or not local_audio.is_running:
        return "idle"
    return "paused" if local_audio.is_paused else "recording"


async def pause_local_recording() -> dict:
    """暫停錄音：暫停期間的聲音不收錄、不轉錄，也不計入會議時間"""
    state = recording_state()
    if state == "idle":
        return {"error": "目前沒有在錄音", "ok": False}
    if state == "paused":
        return {"error": "已經是暫停狀態", "ok": False}

    local_audio.pause()
    audio_pipeline.pause()
    _set_meeting_status(current_meeting_id, "paused")
    await transcript_api.broadcast_meeting_event("meeting_pause", {"meeting_id": current_meeting_id})
    logger.info(f"Local recording paused. Meeting: {current_meeting_id}")
    return {"ok": True, "meeting_id": current_meeting_id}


async def resume_local_recording() -> dict:
    """繼續錄音"""
    state = recording_state()
    if state == "idle":
        return {"error": "目前沒有在錄音", "ok": False}
    if state == "recording":
        return {"error": "目前不是暫停狀態", "ok": False}

    audio_pipeline.resume()
    local_audio.resume()
    _set_meeting_status(current_meeting_id, "recording")
    await transcript_api.broadcast_meeting_event("meeting_resume", {"meeting_id": current_meeting_id})
    logger.info(f"Local recording resumed. Meeting: {current_meeting_id}")
    return {"ok": True, "meeting_id": current_meeting_id}


async def stop_local_recording() -> dict:
    """停止本機錄音（會等最後一段語音轉錄完才回應）"""
    async with _session_lock:
        meeting_id = current_meeting_id
        shared = sharing.is_shared(meeting_id)       # 停止前記下：沒有內容的會議停止後就被刪除
        result = await _stop_local_recording()
    if result.get("ok") and meeting_id:
        # 通知其他畫面（主持人的其他分頁、區網共用的檢視者）：錄音已停止，只更新畫面、不再送出停止
        await transcript_api.broadcast_meeting_event("meeting_stop", {
            "meeting_id": meeting_id, "shared": shared,
            "empty": bool(result.get("empty")), "pending": result.get("pending", 0),
        })
    return result


async def _stop_local_recording() -> dict:
    global local_audio, current_meeting_id

    if not local_audio or not local_audio.is_running:
        return {"error": "目前沒有在錄音", "ok": False}

    # 停止收音會等讀取執行緒結束（最多數秒）並對剩餘音訊做人聲偵測；放到 worker thread，
    # 不阻塞事件迴圈。收音模組送出的最後片段（call_soon_threadsafe）會排在下面 pipeline
    # 停止記號之前，最後一句不會遺失。
    capture = local_audio
    await asyncio.get_running_loop().run_in_executor(None, capture.stop)
    local_audio = None

    # 會議時長 = 實際錄音時間（不含暫停，與前端計時器一致）
    active_sec = audio_pipeline.elapsed() if audio_pipeline else None

    # 先轉錄完最後一段語音再停止；電腦跟不上、等太久時，剩下的改在背景接著轉（不丟棄）
    leftovers = []
    echo_seed = None
    if audio_pipeline:
        leftovers = await audio_pipeline.stop(drain=True, drain_timeout=STOP_DRAIN_SEC)
    if leftovers and current_meeting_id:
        echo_seed = copy.deepcopy(audio_pipeline.echo_filter)   # 接著轉時延續回音過濾
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, post_transcription.add_items, current_meeting_id, leftovers)
        except Exception:
            logger.exception(f"Failed to keep {len(leftovers)} untranscribed segment(s)")
    # 還沒轉的句數：關閉即時字幕時是整場，開著時是上面交棒的部分
    pending = (await asyncio.get_running_loop().run_in_executor(
        None, post_transcription.remaining, current_meeting_id)) if current_meeting_id else 0

    # AI 校正開啟時：等進行中的校正完成，停止後立刻匯出的才是校正後的文字
    if _pending_corrections:
        # 不能用 pending 當變數名：會蓋掉上面「還沒轉的句數」（原本校正進行中時停止，回傳無法轉成 JSON）
        _, unfinished = await asyncio.wait(set(_pending_corrections), timeout=CORRECTION_WAIT_ON_STOP_SEC)
        if unfinished:
            logger.warning(f"{len(unfinished)} correction(s) still running after {CORRECTION_WAIT_ON_STOP_SEC:.0f}s; "
                           f"export may contain uncorrected text.")

    # 人員進出紀錄：還在的人以現在結束（匯出檔在停止之後產生，才會有完整的紀錄）
    presence.meeting_stopped(current_meeting_id)

    # 更新會議狀態
    empty = False
    if current_meeting_id:
        session = get_session()
        try:
            meeting = session.get(Meeting, current_meeting_id)
            segments = (session.query(TranscriptSegment)
                        .filter(TranscriptSegment.meeting_id == current_meeting_id).count())
            if meeting and segments == 0 and not pending:
                # 沒有任何逐字稿（開始後立刻停止、全程沒人說話）：不留下空會議
                session.delete(meeting)
                session.commit()
                empty = True
                meeting = None
            if meeting:
                # 還有語音沒轉完：轉完才標記完成（post_transcription._finalize）
                meeting.status = "processing" if pending else "completed"
                meeting.stopped_at = datetime.utcnow()
                if active_sec is not None:
                    meeting.duration_sec = round(active_sec, 1)
                elif meeting.started_at:
                    meeting.duration_sec = round(
                        (meeting.stopped_at - meeting.started_at).total_seconds(), 1
                    )
                session.commit()
        except Exception:
            session.rollback()
        finally:
            session.close()

    meeting_id = current_meeting_id
    current_meeting_id = None

    if empty:
        diarization_service.discard(meeting_id)
        media.discard(meeting_id)
        post_transcription.discard(meeting_id)
        logger.info(f"Local recording stopped with no segments; empty meeting {meeting_id} removed.")
        return {"ok": True, "meeting_id": None, "empty": True}
    if meeting_id:
        # 錄音檔、合併錄影：在背景處理（一小時的錄音約數十秒），完成時通知畫面
        media.schedule_finalize(meeting_id)
    if meeting_id and pending:
        # 轉完後才分辨說話者（post_transcription 會呼叫 diarization_service.finish）
        post_transcription.schedule(meeting_id, echo_seed)
        logger.info(f"Local recording stopped; {pending} segment(s) will be transcribed in the background. "
                    f"Meeting: {meeting_id}")
        return {"ok": True, "meeting_id": meeting_id, "pending": pending}
    if meeting_id:
        diarization_service.finish(meeting_id, diarization_service.LIVE_DEFAULT_NAME)
    logger.info(f"Local recording stopped. Meeting: {meeting_id}")
    return {"ok": True, "meeting_id": meeting_id}
