"""
喇叭回音過濾測試（backend/core/echo_filter.py 與 AudioPipeline 的整合）
"""

import asyncio

import numpy as np
import pytest

from backend.core.echo_filter import EchoFilter, ordered_match_ratio

REMOTE = "大家好，今天的會議討論第三季預算，請小明下週五前完成報告。"


def _filter(*refs):
    f = EchoFilter()
    for start, end, text in refs:
        f.add_reference(start, end, text)
    return f


# ── 判斷為回音 ──────────────────────────

def test_same_text_same_time_is_echo():
    f = _filter((10.0, 16.0, REMOTE))
    assert f.is_echo(10.2, 15.8, REMOTE)


def test_echo_with_recognition_errors_is_echo():
    """回音較小聲，Whisper 常有錯字、漏字、標點不同"""
    f = _filter((10.0, 16.0, REMOTE))
    assert f.is_echo(10.3, 15.6, "大家好今天會議討論第三季預算請小明下周五完成報")


def test_badly_recognized_echo_is_echo():
    """實測：回音被轉成「它只是一個算體統…圓圓的」等，與原句相似度約 0.6"""
    f = _filter((15.0, 20.0, "它其實是一個算普通，也有點冷門的學問。"))
    assert f.is_echo(15.2, 19.8, "它只是一個算體統，有點冷的學位圓圓的")      # 0.59


def test_own_speech_sharing_common_words_is_kept():
    """自己說話與對方的話有幾個常用字相同（實測相似度最高約 0.36）"""
    f = _filter((10.0, 16.0, "我們這邊的語言，其實當然，以前我們在做這件事情的時候"))
    assert not f.is_echo(10.5, 15.0, "我覺得這件事情我們下次再討論")


def test_echo_spanning_two_system_sentences():
    """兩軌切點不同：麥克風一句橫跨系統音訊兩句"""
    f = _filter((10.0, 13.0, "大家好，今天的會議討論第三季預算。"),
                (13.2, 16.0, "請小明下週五前完成報告。"))
    assert f.is_echo(10.1, 16.0, REMOTE)


def test_short_echo_must_be_almost_identical():
    f = _filter((5.0, 6.5, "好的，謝謝大家。"))
    assert f.is_echo(5.1, 6.4, "好的謝謝大家")


# ── 不可誤刪 ──────────────────────────

def test_different_speech_at_same_time_is_kept():
    """與對方同時說不同的話"""
    f = _filter((10.0, 16.0, REMOTE))
    assert not f.is_echo(11.0, 14.0, "等一下，我這邊聲音有點斷斷續續的")


def test_repeating_after_remote_finished_is_kept():
    """對方說完後覆述對方的話：時間不重疊"""
    f = _filter((10.0, 16.0, REMOTE))
    assert not f.is_echo(17.5, 21.0, "請小明下週五前完成報告")


def test_mostly_outside_system_speech_is_kept():
    """只有開頭一小段與系統音訊重疊（< 50%）"""
    f = _filter((10.0, 16.0, REMOTE))
    assert not f.is_echo(15.0, 19.0, "請小明下週五前完成報告")


def test_short_text_partial_match_is_kept():
    f = _filter((5.0, 9.0, REMOTE))
    assert not f.is_echo(5.5, 7.0, "第三季要討論")       # 短句只有部分字相同


def test_too_short_is_never_judged():
    f = _filter((5.0, 6.0, "好的"))
    assert not f.is_echo(5.0, 6.0, "好的")


def test_no_system_speech_is_kept():
    assert not EchoFilter().is_echo(0.0, 3.0, REMOTE)


def test_old_references_are_pruned():
    f = _filter((0.0, 5.0, REMOTE), (500.0, 503.0, "後來的另一句話內容"))
    assert len(f._refs) == 1


def test_ordered_match_ratio():
    assert ordered_match_ratio("abc", "xaybzc") == 1.0
    assert ordered_match_ratio("cba", "abc") == pytest.approx(1 / 3)
    assert ordered_match_ratio("", "abc") == 0.0


# ── 與 AudioPipeline 整合 ──────────────────────

def _run_pipeline(chunks):
    """chunks: [(speaker_id, 轉錄文字, start_ago, 秒數)]；回傳記錄下來的 (speaker_id, 文字)"""
    from backend.config import Settings
    from backend.core.audio_pipeline import AudioPipeline

    async def run():
        out = []

        async def on_transcript(r):
            out.append((r.speaker_id, r.text))

        p = AudioPipeline(Settings(whisper_device="cpu"), on_transcript=on_transcript)
        p.transcriber.load = lambda: None
        texts = {}
        p.transcriber.transcribe = lambda a: (texts[id(a)], -0.1, "zh")
        p.quality_guard.is_silent = lambda a: False
        p.start(asyncio.get_running_loop())
        p._meeting_start_time -= 60                      # 會議已進行 60 秒
        for speaker_id, text, ago, sec in chunks:
            audio = np.full(int(sec * 16000), 0.1, dtype=np.float32)
            texts[id(audio)] = text
            name = "我" if speaker_id == "local_mic" else "系統音訊"
            p.push_chunk(audio, speaker_id, name, start_ago=ago)
        await p.stop(drain=True)
        return out

    return asyncio.run(run())


def test_pipeline_drops_mic_echo_of_system_sentence():
    out = _run_pipeline([("local_system", REMOTE, 8.0, 6.0),
                         ("local_mic", REMOTE, 7.9, 5.8)])
    assert out == [("local_system", REMOTE)]


def test_pipeline_keeps_my_own_speech():
    mine = "我覺得預算的部分還需要再確認一次"
    out = _run_pipeline([("local_system", REMOTE, 8.0, 6.0),
                         ("local_mic", mine, 7.0, 4.0)])
    assert [s for s, _ in out] == ["local_system", "local_mic"]


def test_pipeline_never_filters_system_audio():
    out = _run_pipeline([("local_mic", REMOTE, 8.0, 6.0),
                         ("local_system", REMOTE, 8.0, 6.0)])
    assert [s for s, _ in out] == ["local_mic", "local_system"]


# ── 聲音比對：音量起伏 ──────────────────

from backend.core.echo_filter import acoustic_echo_score  # noqa: E402

RATE = 16000


def _syllables(sec, seed, amp=0.3):
    rng = np.random.default_rng(seed)
    n = int(sec * RATE)
    env = np.zeros(n, dtype=np.float32)
    i = 0
    while i < n:
        on = int(rng.uniform(0.08, 0.3) * RATE)
        env[i:i + on] = rng.uniform(0.5, 1.0)
        i += on + int(rng.uniform(0.05, 0.25) * RATE)
    return (rng.normal(0, amp, n) * env).astype(np.float32)


def _room(x, gain, delay_sec, seed=0):
    """喇叭 → 房間 → 麥克風：延遲、殘響、衰減、底噪"""
    rng = np.random.default_rng(seed)
    d = int(delay_sec * RATE)
    y = np.concatenate([np.zeros(d, np.float32), x])[: len(x)]
    t = np.arange(int(0.3 * RATE)) / RATE
    ir = rng.normal(0, 1, len(t)) * np.exp(-6.9 * t / 0.3) * 0.15
    ir[0] = 1.0
    wet = np.convolve(y, ir)[: len(y)] * gain
    return (wet + rng.normal(0, 0.002, len(wet))).astype(np.float32)


LEAD = RATE // 2


@pytest.mark.parametrize("gain, delay", [(0.05, 0.03), (0.2, 0.15), (0.6, 0.4)])
def test_echo_follows_system_volume(gain, delay):
    other = _syllables(8.0, seed=1)
    mic = _room(other, gain, delay)[LEAD:LEAD + 6 * RATE]
    assert acoustic_echo_score(mic, other, LEAD) >= 0.8


def test_own_speech_does_not_follow_system_volume():
    other = _syllables(8.0, seed=2)
    mine = _syllables(6.0, seed=3)
    assert acoustic_echo_score(mine, other, LEAD) < 0.5


def test_no_judgement_when_system_is_silent_or_mic_is_short():
    silent = np.zeros(8 * RATE, dtype=np.float32)
    assert acoustic_echo_score(_syllables(6.0, seed=4), silent, LEAD) is None
    assert acoustic_echo_score(_syllables(0.5, seed=4), _syllables(2.0, seed=5), LEAD) is None
    assert acoustic_echo_score(_syllables(6.0, seed=4), _syllables(1.0, seed=5), LEAD) is None   # 沒有這段時間的系統音訊


def test_echo_at_the_start_of_recording():
    """剛開始錄音：系統音訊沒有更早的部分可比（lead = 0），仍要認得出回音"""
    other = _syllables(6.0, seed=6)
    mic = _room(other, 0.3, 0.1)
    assert acoustic_echo_score(mic, other, 0) >= 0.8
