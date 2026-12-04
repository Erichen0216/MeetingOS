"""
邊說邊出字：暫定文字測試（AudioPipeline.push_partial）

暫定文字只送到畫面、不寫入資料庫；正式語句優先；說完後由正式文字取代。
"""

import asyncio

import numpy as np

REMOTE = "大家好，今天的會議討論第三季預算，請小明下週五前完成報告。"


def _pipeline(texts, fast_texts, events):
    from backend.config import Settings
    from backend.core.audio_pipeline import AudioPipeline

    async def on_transcript(r):
        events.append(("final", r.speaker_id, r.text))

    async def on_partial(p):
        events.append(("partial", p.speaker_id, p.text))

    p = AudioPipeline(Settings(whisper_device="cpu"), on_transcript=on_transcript,
                      on_partial=on_partial)
    p.transcriber.load = lambda: None
    p.transcriber.transcribe = lambda a: (texts[id(a)], -0.1, "zh")
    p.transcriber.transcribe_fast = lambda a: (fast_texts[id(a)], -0.3, "zh")
    p.quality_guard.is_silent = lambda a: False
    return p


def _audio(sec):
    return np.full(int(sec * 16000), 0.1, dtype=np.float32)


def _run(steps, fast_hook=None):
    """steps: [("final" | "partial", speaker_id, 文字, start_ago, 秒數) | ("wait",)]"""
    async def run():
        events, texts, fast_texts = [], {}, {}
        p = _pipeline(texts, fast_texts, events)
        if fast_hook:
            fast_hook(p, fast_texts)
        p.start(asyncio.get_running_loop())
        p._meeting_start_time -= 60
        for step in steps:
            if step[0] == "wait":
                await asyncio.sleep(0.05)
                continue
            kind, speaker_id, text, ago, sec = step
            audio = _audio(sec)
            name = "我" if speaker_id == "local_mic" else "系統音訊"
            if kind == "final":
                texts[id(audio)] = text
                p.push_chunk(audio, speaker_id, name, start_ago=ago)
            else:
                fast_texts[id(audio)] = text
                p.push_partial(audio, speaker_id, name, start_ago=ago)
        await p.stop(drain=True)
        return events

    return asyncio.run(run())


def test_partial_is_sent_and_then_replaced_by_final():
    events = _run([("partial", "local_mic", "我覺得預算", 2.0, 2.0), ("wait",),
                   ("final", "local_mic", "我覺得預算還要再確認", 4.0, 4.0)])
    assert events == [("partial", "local_mic", "我覺得預算"),
                      ("final", "local_mic", "我覺得預算還要再確認")]


def test_partial_is_never_stored_as_transcript():
    events = _run([("partial", "local_system", REMOTE, 3.0, 3.0)])
    assert [e[0] for e in events] == ["partial"]


def test_partial_output_is_traditional_chinese():
    events = _run([("partial", "local_system", "这个模型的参数", 2.0, 2.0)])
    assert events == [("partial", "local_system", "這個模型的參數")]


def test_final_waiting_in_queue_goes_first_and_drops_stale_partial():
    """同一位說話者：這句已說完排入正式轉錄，之前的暫定片段不必再辨識"""
    events = _run([("partial", "local_mic", "我覺得", 2.0, 2.0),
                   ("final", "local_mic", "我覺得可以", 3.0, 3.0)])
    assert events == [("final", "local_mic", "我覺得可以")]


def test_finals_have_priority_over_other_speakers_partial():
    events = _run([("final", "local_system", REMOTE, 8.0, 6.0),
                   ("partial", "local_mic", "等一下我這邊", 2.0, 2.0),
                   ("final", "local_system", "下一句話的內容是這樣", 2.0, 2.0), ("wait",)])
    assert events[:2] == [("final", "local_system", REMOTE),
                          ("final", "local_system", "下一句話的內容是這樣")]
    assert events[2] == ("partial", "local_mic", "等一下我這邊")


def test_latest_partial_wins():
    """處理不及時，同一位說話者只辨識最新的一份"""
    events = _run([("partial", "local_system", "大家好", 1.0, 1.0),
                   ("partial", "local_system", "大家好今天", 2.0, 2.0),
                   ("partial", "local_system", "大家好今天的會議", 3.0, 3.0)])
    assert events == [("partial", "local_system", "大家好今天的會議")]


def test_partial_superseded_during_recognition_is_dropped():
    """暫定片段辨識到一半，這句說完並排入正式轉錄 → 這份暫定文字已過時，不送出"""
    def hook(p, fast_texts):
        def fast(a):
            p._loop.call_soon_threadsafe(p._enqueue_final, (_audio(3.0), "local_mic", "我", 57.0))
            return fast_texts[id(a)], -0.3, "zh"
        p.transcriber.transcribe_fast = fast
        p.transcriber.transcribe = lambda a: ("我覺得可以這樣做", -0.1, "zh")

    events = _run([("partial", "local_mic", "我覺得", 2.0, 2.0), ("wait",)], fast_hook=hook)
    assert events == [("final", "local_mic", "我覺得可以這樣做")]


def test_partial_cleared_when_sentence_produces_no_text():
    """這句最後沒有正式文字（例：雜音）→ 送出空的暫定文字，讓畫面清掉"""
    events = _run([("partial", "local_mic", "嗯嗯那個", 2.0, 2.0), ("wait",),
                   ("final", "local_mic", "", 3.0, 3.0)])
    assert events == [("partial", "local_mic", "嗯嗯那個"), ("partial", "local_mic", "")]


def test_no_clear_when_no_partial_was_shown():
    events = _run([("final", "local_mic", "", 3.0, 3.0)])
    assert events == []


def test_mic_partial_echo_of_system_is_not_shown():
    events = _run([("final", "local_system", REMOTE, 8.0, 6.0), ("wait",),
                   ("partial", "local_mic", REMOTE, 7.9, 5.0)])
    assert events == [("final", "local_system", REMOTE)]


def test_partials_disabled_without_callback():
    from backend.config import Settings
    from backend.core.audio_pipeline import AudioPipeline

    async def run():
        p = AudioPipeline(Settings(whisper_device="cpu"))
        p.transcriber.load = lambda: None
        p.start(asyncio.get_running_loop())
        p.push_partial(_audio(2.0), "local_mic", "我", 2.0)
        await asyncio.sleep(0.05)
        assert p._partials == {}
        await p.stop(drain=True)

    asyncio.run(run())


# ── 只用 CPU 時暫定文字算完要休息（CPU_PARTIAL_REST_RATIO） ──────────

def _rest_run(device, steps, infer_sec=0.1):
    """steps: [(延遲秒數, "partial" | "final", 文字)]；回傳 [(事件, 文字, 相對時間)] 與每次暫定辨識的 (開始, 結束)"""
    import time

    import backend.core.audio_pipeline as apm

    async def run():
        events, calls, texts = [], [], {}
        p = _pipeline(texts, texts, [])

        async def on_transcript(r):
            events.append(("final", r.text, time.monotonic() - t0))

        async def on_partial(x):
            events.append(("partial", x.text, time.monotonic() - t0))

        p.on_transcript, p.on_partial = on_transcript, on_partial

        def fast(a):
            s = time.monotonic() - t0
            time.sleep(infer_sec)
            calls.append((s, time.monotonic() - t0))
            return texts[id(a)], -0.3, "zh"

        p.transcriber.transcribe_fast = fast
        p.transcriber.device = device
        p.start(asyncio.get_running_loop())
        p._meeting_start_time -= 60
        t0 = time.monotonic()
        for delay, kind, text in steps:
            await asyncio.sleep(delay)
            audio = _audio(2.0)
            texts[id(audio)] = text
            (p.push_chunk if kind == "final" else p.push_partial)(audio, "local_system", "系統音訊", start_ago=2.0)
        await asyncio.sleep(0.4)
        await p.stop(drain=True)
        return events, calls

    saved = apm.CPU_PARTIAL_REST_RATIO
    apm.CPU_PARTIAL_REST_RATIO = 1.0          # 測機制本身：算多久就休息多久
    try:
        return asyncio.run(run())
    finally:
        apm.CPU_PARTIAL_REST_RATIO = saved


def test_cpu_rest_ratio_is_moderate():
    """休息倍數：0 = 不休息（CPU 全滿）；太大則暫定文字更新太慢"""
    from backend.core.audio_pipeline import CPU_PARTIAL_REST_RATIO
    assert 0 < CPU_PARTIAL_REST_RATIO <= 1.0


def test_cpu_partial_rests_as_long_as_it_took():
    """CPU（倍數 1）：第一份算了 0.1 秒 → 休息 0.1 秒；休息期間送來的暫定片段在休息結束後才算"""
    events, calls = _rest_run("cpu", [(0, "partial", "大家好"), (0.12, "partial", "大家好今天")])
    assert [e[1] for e in events] == ["大家好", "大家好今天"]
    (_, end1), (start2, _) = calls
    assert start2 - end1 >= 0.09


def test_cpu_rest_keeps_only_the_latest_partial():
    events, calls = _rest_run("cpu", [(0, "partial", "大家好"), (0.11, "partial", "大家好今天"),
                                      (0.03, "partial", "大家好今天的會議")])
    assert [e[1] for e in events] == ["大家好", "大家好今天的會議"]
    assert len(calls) == 2


def test_final_is_not_delayed_by_partial_rest():
    """休息只限暫定文字：休息期間說完的正式語句立即處理"""
    events, calls = _rest_run("cpu", [(0, "partial", "大家好"), (0.12, "final", "大家好，今天開會。")])
    final_t = next(t for kind, _, t in events if kind == "final")
    assert final_t - calls[0][1] < 0.06


def test_gpu_partials_do_not_rest():
    events, calls = _rest_run("cuda", [(0, "partial", "大家好"), (0.12, "partial", "大家好今天")])
    (_, end1), (start2, _) = calls
    assert start2 - end1 < 0.05


def test_openvino_cpu_partials_rest_but_intel_gpu_does_not():
    """OpenVINO 只用 CPU 時同樣休息；Intel 內顯只佔約 1 個 CPU 核心，不休息（實測休息與否差異不大）"""
    _, calls = _rest_run("openvino-cpu", [(0, "partial", "大家好"), (0.12, "partial", "大家好今天")])
    assert calls[1][0] - calls[0][1] >= 0.09
    _, calls = _rest_run("igpu", [(0, "partial", "大家好"), (0.12, "partial", "大家好今天")])
    assert calls[1][0] - calls[0][1] < 0.05
