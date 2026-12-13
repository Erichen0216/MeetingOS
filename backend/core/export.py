"""
會議轉錄匯出 + 自動摘要
結束錄製時自動產生：
  1. 逐字稿 .txt（含時間、講者、內容）
  2. 結構化 .json（方便程式比對音訊）
  3. 自動摘要（關鍵議題 + 待辦事項）
"""

import json
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from backend.config import DATA_DIR
from backend.db.database import get_session
from backend.db.models import Meeting, TranscriptSegment
from backend.core.timeutil import iso_utc, to_local

logger = logging.getLogger("meetingos.export")

TRANSCRIPTS_DIR = DATA_DIR / "transcripts"
TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)


# 待辦事項判斷：原本「含 要 / 需要 / 處理… 且含 我 / 你 / 今天…」就算，「重要」「主要」
# 「今天要介紹自然語言處理」等一般句子都被列為待辦（實測課程錄音大量誤判）。
# 改為：有動作，且有人負責（請、麻煩、我來、由…負責）或有明確期限（明天、週五、月底…）；問句不算。
# 單獨的「之前 / 以前」不算期限（「ChatGPT 出來之前」）；「語言處理」的「處理」不算動作。
_ACTION_VERB = re.compile(
    r"跟進|確認|聯絡|聯繫|準備|(?<!語言)處理|完成|送出|提交|整理|寄給|寄出|回覆|回報|安排|追蹤|更新|修改|"
    r"提供|檢查|測試|約時間|約好|交出|交給|補上|寫好|做好|發給|通知")
# 「交給」只算動作，不算負責人（原本兩邊都有，一個詞就同時滿足）；
# 「申請、邀請、聲請」與「請問、請求、請假、請教」不是請人做事；「由於、自由、理由」不是「由某人」
_ASSIGNED = re.compile(r"(?<![申邀聲懇])請(?![問求假教])|麻煩|負責|我來|我會|我再|我先|記得|待辦|幫我|幫忙|(?<![自理緣經藉原來])由(?!於)")
# 「上週五、上禮拜三」是過去；「第 1 點」是編號，不是時間
_DEADLINE = re.compile(
    r"今天內|今天之內|今天下午|今天晚上|下班前|會後|明天|後天|下週|下周|下禮拜|下星期|"
    r"(?<!上)[週周][一二三四五六日末]|(?<!上)禮拜[一二三四五六天日]|(?<!上)星期[一二三四五六日天]|"
    r"月底|月初|截止|(?<!第)(?<!第\s)\d+\s*[號日](?!本)|(?<!第)(?<!第\s)\d+\s*點(?![是有])")
# 問句、課程開場白、已經做完的事不算待辦
_NOT_ACTION = re.compile(r"今天要(講|介紹|談|跟大家|分享|上)|[?？]\s*$|嗎[。？?]?\s*$|已經[^，。！？]*了")


def _is_action_item(text: str) -> bool:
    """這句話是不是待辦事項（有動作，且有人負責或有期限；問句、課程開場白不算）"""
    text = (text or "").strip()
    if len(text) < 6 or _NOT_ACTION.search(text):
        return False
    return bool(_ACTION_VERB.search(text)) and bool(_ASSIGNED.search(text) or _DEADLINE.search(text))


def _fmt_time(seconds: float) -> str:
    """秒數 → HH:MM:SS"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def export_base_name(meeting) -> str:
    """匯出檔的主檔名（不含副檔名）：頻道名稱＋開始時間（本機時間）"""
    channel = meeting.channel_name or "meeting"
    ts = (to_local(meeting.started_at) or datetime.now()).strftime("%Y%m%d_%H%M%S")  # 檔名用本機時間
    return f"{channel}_{ts}"


def find_export(meeting) -> Optional[dict]:
    """這場會議最近一次匯出的檔案，並核對 JSON 內記錄的會議 ID（同名檔案不會被當成這場的）。
    先找會議資料夾（2026-12-13 起），再找舊的 transcripts 資料夾（檔名由會議推得）。
    沒有匯出過 → None。回傳 {txt_name, json_name, summary, dir}"""
    from backend.services import meeting_files
    folder = meeting_files.get_folder(meeting)
    if folder is not None and (folder / meeting_files.JSON).is_file():
        found = _check_export(meeting, folder / meeting_files.JSON, folder / meeting_files.TXT)
        if found:
            return found
    from backend.core.safe_path import safe_child
    if not meeting.started_at:
        return None
    base = export_base_name(meeting)
    json_path = safe_child(TRANSCRIPTS_DIR, f"{base}.json")
    txt_path = safe_child(TRANSCRIPTS_DIR, f"{base}.txt")
    if json_path is None or not json_path.is_file():
        return None
    return _check_export(meeting, json_path, txt_path)


def _check_export(meeting, json_path, txt_path) -> Optional[dict]:
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or (data.get("meeting") or {}).get("id") != meeting.id:
        return None
    return {
        "json_name": json_path.name,
        "txt_name": txt_path.name if txt_path is not None and txt_path.is_file() else None,
        "summary": data.get("summary") or "",
        "dir": json_path.parent,
    }


# 一次只匯出一份：停止錄音時畫面觸發的匯出，與分辨說話者完成後的重新匯出（services/diarization.py）
# 可能同時進行；依序執行時，最後寫入的一定讀到最新的說話者名稱，不會被讀到舊名稱的那一份蓋掉
_export_lock = threading.Lock()


def export_transcript(meeting_id: str) -> Optional[dict]:
    """
    匯出會議轉錄為 .txt 和 .json。
    回傳 { txt_path, json_path, summary, segment_count }
    """
    with _export_lock:
        return _export_transcript(meeting_id)


def _export_transcript(meeting_id: str) -> Optional[dict]:
    session = get_session()
    try:
        meeting = session.query(Meeting).filter(Meeting.id == meeting_id).first()
        if not meeting:
            logger.warning(f"Meeting not found: {meeting_id}")
            return None

        segments = (
            session.query(TranscriptSegment)
            .filter(TranscriptSegment.meeting_id == meeting_id)
            .order_by(TranscriptSegment.timestamp)
            .all()
        )

        if not segments:
            logger.warning(f"No segments for meeting: {meeting_id}")
            return None

        # 會議資料夾（每場會議一個：逐字稿、錄音、錄影、人員進出紀錄；services/meeting_files.py）
        from backend.services import meeting_files
        folder = meeting_files.ensure_folder(meeting_id)
        if folder is None:
            return None

        # ── 產生 TXT ─────────────────────
        lines = []
        lines.append(f"═══════════════════════════════════════")
        lines.append(f"  MeetingOS 會議逐字稿")
        lines.append(f"═══════════════════════════════════════")
        lines.append(f"會議名稱：{meeting.title}")
        channel_display = {"local": "本機錄音"}.get(meeting.channel_name, meeting.channel_name) or "無"
        lines.append(f"頻道：{channel_display}")
        lines.append(f"開始時間：{to_local(meeting.started_at).strftime('%Y/%m/%d %H:%M:%S') if meeting.started_at else '無'}")
        lines.append(f"結束時間：{to_local(meeting.stopped_at).strftime('%Y/%m/%d %H:%M:%S') if meeting.stopped_at else '無'}")
        lines.append(f"時長：{_fmt_time(meeting.duration_sec or 0)}")
        lines.append(f"總段數：{len(segments)}")
        lines.append(f"───────────────────────────────────────")
        lines.append("")

        for seg in segments:
            time_str = _fmt_time(seg.timestamp)
            lines.append(f"[{time_str}] {seg.speaker_name}: {seg.text}")

        # 摘要
        summary = generate_summary(segments, meeting)
        lines.append("")
        lines.append(f"───────────────────────────────────────")
        lines.append(f"  📋 自動摘要")
        lines.append(f"───────────────────────────────────────")
        lines.append(summary)

        # 人員進出紀錄（區網共用 / 外出連線的檢視者；只有主持人一人時不加這一段）
        from backend.services.presence import attendance
        records = attendance(meeting_id)
        if any(r["role"] != "主持人" for r in records):
            lines.extend(_attendance_lines(records))

        txt_path = folder / meeting_files.TXT
        txt_path.write_text("\n".join(lines), encoding="utf-8")
        if any(r["role"] != "主持人" for r in records):
            _write_attendance_csv(folder / meeting_files.ATTENDANCE_CSV, records)

        # ── 產生 JSON ────────────────────
        json_data = {
            "meeting": {
                "id": meeting.id,
                "title": meeting.title,
                "channel_name": meeting.channel_name,
                "platform": meeting.platform,
                "started_at": iso_utc(meeting.started_at),
                "stopped_at": iso_utc(meeting.stopped_at),
                "duration_sec": meeting.duration_sec,
            },
            "summary": summary,
            "attendance": [
                {"name": r["name"], "role": r["role"], "device": r["device"],
                 "joined_at": iso_utc(r["joined_at"]), "left_at": iso_utc(r["left_at"]),
                 "duration_sec": r["duration_sec"]}
                for r in records
            ],
            "segments": [
                {
                    "id": seg.id,
                    "timestamp": seg.timestamp,
                    "time_display": _fmt_time(seg.timestamp),
                    "speaker_id": seg.speaker_id,
                    "speaker_name": seg.speaker_name,
                    "text": seg.text,
                    "confidence": seg.confidence,
                    "language": seg.language,
                }
                for seg in segments
            ],
        }

        json_path = folder / meeting_files.JSON
        json_path.write_text(
            json.dumps(json_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 每段錄影的字幕檔（錄影還在合併時這裡沒有；合併完成後 services/media.py 會再寫一次）
        _write_subtitles(folder, segments)

        logger.info(f"Transcript exported ({len(segments)} segments)")

        return {
            "txt_path": str(txt_path),
            "json_path": str(json_path),
            "txt_name": txt_path.name,
            "json_name": json_path.name,
            "summary": summary,
            "segment_count": len(segments),
            "folder": str(folder),
        }

    except Exception as e:
        logger.error(f"Export error: {e}", exc_info=True)
        return None
    finally:
        session.close()


# ── 錄影字幕檔（.srt）──────────────────
# 錄影.mp4 旁邊放 錄影.srt（多段時 錄影-2.mp4 → 錄影-2.srt）：VLC、Windows「電影與電視」等播放程式會自動帶出字幕。
# 逐字稿只記每句開始的時間，字幕顯示多久依字數估計，且不超過下一句開始；與回放畫面的字幕相同（frontend captionEnd）
CAPTION_MIN_SEC = 2.0
CAPTION_MAX_SEC = 10.0
CAPTION_CHARS_PER_SEC = 4.0
CAPTION_MIN_VISIBLE = 0.3          # 錄影開始或結束時被切到只剩這麼短的字幕不放（只會閃一下）


def caption_end(start: float, text: str, next_start: Optional[float]) -> float:
    end = start + min(CAPTION_MAX_SEC, max(CAPTION_MIN_SEC, len(text or "") / CAPTION_CHARS_PER_SEC + 1))
    if next_start is not None and next_start > start:
        end = min(end, next_start)
    return end


def _srt_time(sec: float) -> str:
    ms = int(round(max(0.0, sec) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt(segments, offset: float, duration: Optional[float]) -> str:
    """segments：依時間排序的 (會議秒數, 說話者, 文字)。offset：錄影開始時的會議時間；duration：錄影秒數（不知道時 None）。
    只放錄影期間的句子，時間換成錄影的時間。沒有任何一句 → 空字串"""
    out = []
    for i, (start, speaker, text) in enumerate(segments):
        text = " ".join(str(text or "").split())
        if not text:
            continue
        nxt = segments[i + 1][0] if i + 1 < len(segments) else None
        a = start - offset
        b = caption_end(start, text, nxt) - offset
        if duration is not None:
            b = min(b, duration)          # 錄影結束後才開始的句子 → b <= a，下面略過
        if b <= 0:
            continue
        a = max(0.0, a)
        if b - a < CAPTION_MIN_VISIBLE:
            continue
        speaker = " ".join(str(speaker or "").split())     # 名稱可由使用者修改：含換行會弄壞字幕檔的格式
        line = f"{speaker}：{text}" if speaker else text
        out.append(f"{len(out) + 1}\n{_srt_time(a)} --> {_srt_time(b)}\n{line}\n")
    return "\n".join(out)


def _write_subtitles(folder: Path, segments) -> list:
    """依 media.json 的錄影清單，替每段已存好的錄影寫字幕檔。回傳寫出的檔名"""
    from backend.services import meeting_files
    try:
        meta = json.loads((folder / meeting_files.MEDIA_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = [(float(s.timestamp or 0.0), s.speaker_name or "", s.text or "") for s in segments]
    rows.sort(key=lambda r: r[0])
    written = []
    for v in meta.get("videos") or []:
        name = v.get("file")
        if not name or not (folder / name).is_file():
            continue
        dest = folder / (Path(name).stem + ".srt")
        srt = build_srt(rows, float(v.get("offset") or 0.0), v.get("duration"))
        try:
            if not srt:
                dest.unlink(missing_ok=True)
                continue
            tmp = folder / f".{dest.name}.tmp"
            tmp.write_text(srt, encoding="utf-8-sig")       # 加 BOM：Windows 的播放程式才不會把中文當成亂碼
            tmp.replace(dest)
            written.append(dest.name)
        except OSError as e:
            logger.warning(f"Could not write subtitle file: {type(e).__name__}")
    return written


def write_subtitles(meeting_id: str) -> list:
    """錄影合併完成後（services/media.py）：替這場的每段錄影寫字幕檔。回傳寫出的檔名"""
    from backend.services import meeting_files
    with _export_lock:
        session = get_session()
        try:
            meeting = session.get(Meeting, meeting_id)
            folder = meeting_files.get_folder(meeting) if meeting else None
            if folder is None or not folder.is_dir():
                return []
            segments = (session.query(TranscriptSegment)
                        .filter(TranscriptSegment.meeting_id == meeting_id)
                        .order_by(TranscriptSegment.timestamp).all())
            return _write_subtitles(folder, segments)
        except Exception:
            logger.exception("Failed to write subtitle files")
            return []
        finally:
            session.close()


def _write_attendance_csv(path: Path, records: list) -> None:
    """人員進出紀錄（Excel 可直接開：UTF-8 加 BOM）。與 txt 相同，不含 IP、瀏覽器、系統"""
    import csv
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["名稱", "角色", "裝置", "進入", "離開", "停留（秒）"])
        for r in records:
            w.writerow([r["name"], r["role"], r["device"],
                        to_local(r["joined_at"]).strftime("%Y-%m-%d %H:%M:%S"),
                        to_local(r["left_at"]).strftime("%Y-%m-%d %H:%M:%S") if r["left_at"] else "",
                        r["duration_sec"] if r["duration_sec"] is not None else ""])


def _fmt_duration(sec) -> str:
    if sec is None:
        return "未記錄"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return (f"{h} 小時 " if h else "") + (f"{m} 分 " if h or m else "") + f"{s} 秒"


def _attendance_lines(records: list) -> list:
    """txt 的「人員進出紀錄」：每筆一行（本機時間）"""
    people = len({(r["name"], r["role"], r["device"]) for r in records})
    out = ["", "───────────────────────────────────────",
           f"  👥 人員進出紀錄（{people} 人、{len(records)} 筆）",
           "───────────────────────────────────────",
           "名稱｜角色｜裝置｜進入｜離開｜停留"]
    for r in records:
        joined = to_local(r["joined_at"]).strftime("%Y/%m/%d %H:%M:%S")
        left = to_local(r["left_at"]).strftime("%H:%M:%S") if r["left_at"] else "未記錄"
        out.append(f"{r['name']}｜{r['role']}｜{r['device']}｜{joined}｜{left}｜{_fmt_duration(r['duration_sec'])}")
    return out


def generate_summary(segments: List[TranscriptSegment], meeting: Meeting) -> str:
    """
    從轉錄段落自動產生會議摘要。
    使用 extractive 方法：提取講者統計、關鍵議題、待辦事項。
    """
    if not segments:
        return "（無內容）"

    # ── 講者統計 ─────────────────────
    speaker_stats = {}
    all_text = []
    for seg in segments:
        name = seg.speaker_name
        if name not in speaker_stats:
            speaker_stats[name] = {"count": 0, "chars": 0, "first": seg.timestamp}
        speaker_stats[name]["count"] += 1
        speaker_stats[name]["chars"] += len(seg.text)
        all_text.append(seg.text)

    full_text = " ".join(all_text)

    # 嘗試呼叫 LLM
    try:
        from backend.core.llm import generate_llm_summary
        llm_res = generate_llm_summary(full_text)
        if llm_res:
            return llm_res
    except Exception as e:
        import traceback
        traceback.print_exc()
        pass  # 失敗則退回 extractive

    lines = []

    # 參與者
    lines.append("【參與者】")
    for name, stats in sorted(speaker_stats.items(), key=lambda x: -x[1]["count"]):
        lines.append(f"  • {name}：{stats['count']} 次發言，約 {stats['chars']} 字")

    # ── 關鍵議題（提取含關鍵詞的句子）─────
    topic_keywords = [
        "討論", "決定", "同意", "反對", "提案", "建議", "問題",
        "結論", "方案", "投票", "確認", "報告", "分析",
        "預算", "進度", "風險", "計劃", "目標", "成果",
    ]
    topics = []
    seen = set()
    for seg in segments:
        text = seg.text.strip()
        if len(text) < 8:
            continue
        for kw in topic_keywords:
            if kw in text and text not in seen:
                topics.append(f"  • [{_fmt_time(seg.timestamp)}] {seg.speaker_name}: {text}")
                seen.add(text)
                break
        if len(topics) >= 8:
            break

    if topics:
        lines.append("")
        lines.append("【關鍵議題】")
        lines.extend(topics)

    # ── 待辦事項（有人負責或有期限的動作）────
    actions = []
    for seg in segments:
        text = seg.text.strip()
        if text not in seen and _is_action_item(text):
            actions.append(f"  • {seg.speaker_name}: {text}")
            seen.add(text)
        if len(actions) >= 5:
            break

    if actions:
        lines.append("")
        lines.append("【待辦事項】")
        lines.extend(actions)

    # ── 會議統計 ─────────────────────
    lines.append("")
    lines.append("【統計】")
    lines.append(f"  • 時長：{_fmt_time(meeting.duration_sec or 0)}")
    lines.append(f"  • 發言段數：{len(segments)}")
    lines.append(f"  • 參與者：{len(speaker_stats)} 人")
    lines.append(f"  • 總字數：{len(full_text)}")

    return "\n".join(lines)
