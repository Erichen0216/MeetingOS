"""
設定 API 測試：預設值與程式實際使用一致、首次設定旗標、寫入過濾

全程使用暫存的 .env 與隔離的環境變數，不會讀寫使用者真正的 backend/.env。
"""

import os

import pytest
from fastapi.testclient import TestClient

import backend.config as config
import backend.api.settings as settings_api

MANAGED_KEYS = [
    "LLM_PROVIDER", "LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL",
    "WHISPER_MODEL", "WHISPER_DEVICE", "WHISPER_COMPUTE_TYPE", "WHISPER_LANGUAGE", "WHISPER_INITIAL_PROMPT",
    "ENABLE_CORRECTION", "CORRECTION_PROVIDER", "CORRECTION_MODEL", "AUTO_DIARIZATION",
    "LIVE_TRANSCRIPTION",
    "SILENCE_THRESHOLD_SEC", "MAX_CHUNK_DURATION_SEC",
    "MIC_DEVICE_INDEX", "LOOPBACK_DEVICE_INDEX", "MY_SPEAKER_NAME", "SETUP_COMPLETED", "ASR_SETUP_COMPLETED",
]


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """暫存 .env + 不含上述設定的環境變數"""
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "BACKEND_ROOT", tmp_path)
    monkeypatch.setattr(settings_api, "ENV_PATH", env_file)
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items() if k not in MANAGED_KEYS})
    from backend.main import app
    with TestClient(app) as client:
        yield client, env_file


def test_fresh_install_defaults(isolated):
    """全新安裝：AI 問答金鑰為空、AI 校正關閉、尚未完成首次設定"""
    client, _ = isolated
    d = client.get("/api/settings").json()
    assert d["llm_provider"] == "extractive"
    assert d["llm_api_key"] == "" and d["llm_api_key_set"] is False
    assert d["enable_correction"] is False
    assert d["auto_diarization"] is True
    assert d["room_diarization"] is False           # 會議室模式預設關（麥克風＝我）
    assert d["live_transcription"] is True          # 即時字幕預設開啟
    assert d["setup_completed"] is False


def test_auto_diarization_can_be_turned_off(isolated):
    client, env_file = isolated
    client.put("/api/settings", json={"auto_diarization": False})
    assert client.get("/api/settings").json()["auto_diarization"] is False
    assert "AUTO_DIARIZATION=False" in env_file.read_text(encoding="utf-8").splitlines()
    assert config.load_settings().auto_diarization is False


def test_room_diarization_can_be_turned_on(isolated):
    client, env_file = isolated
    client.put("/api/settings", json={"room_diarization": True})
    assert client.get("/api/settings").json()["room_diarization"] is True
    assert "ROOM_DIARIZATION=True" in env_file.read_text(encoding="utf-8").splitlines()
    assert config.load_settings().room_diarization is True


def test_live_transcription_can_be_turned_off(isolated):
    client, env_file = isolated
    client.put("/api/settings", json={"live_transcription": False})
    assert client.get("/api/settings").json()["live_transcription"] is False
    assert "LIVE_TRANSCRIPTION=False" in env_file.read_text(encoding="utf-8").splitlines()
    assert config.load_settings().live_transcription is False


def test_get_matches_runtime_settings(isolated):
    """設定面板顯示的值 = 程式實際使用的值（原本面板另有一份不一致的預設值）"""
    client, _ = isolated
    d = client.get("/api/settings").json()
    s = config.load_settings()
    for field in ["whisper_model", "whisper_device", "whisper_compute_type", "whisper_language",
                  "llm_model", "correction_model", "silence_threshold_sec", "max_chunk_duration_sec",
                  "mic_device_index", "loopback_device_index", "my_speaker_name"]:
        assert d[field] == getattr(s, field), field
    assert (d["whisper_model"], d["whisper_device"]) == ("breeze-asr-25", "cuda")


def test_first_run_save_marks_setup_completed(isolated):
    client, env_file = isolated
    r = client.put("/api/settings", json={
        "llm_provider": "openrouter", "llm_api_key": "  test-key-1234567890\n", "llm_model": "openai/gpt-4o-mini",
        "enable_correction": False, "setup_completed": True,
    }).json()
    assert r["status"] == "ok"
    d = client.get("/api/settings").json()
    assert d["setup_completed"] is True
    assert d["llm_api_key_set"] is True
    assert d["llm_api_key"] == "test****7890"            # 前端只看到遮蔽值  # pragma: allowlist secret
    text = env_file.read_text(encoding="utf-8")
    assert "LLM_API_KEY=test-key-1234567890\n" in text    # 換行與空白已去除，不會插入額外的設定行  # pragma: allowlist secret


def test_skip_only_marks_setup_completed(isolated):
    client, env_file = isolated
    client.put("/api/settings", json={"setup_completed": True})
    d = client.get("/api/settings").json()
    assert d["setup_completed"] is True
    assert d["llm_provider"] == "extractive" and d["llm_api_key_set"] is False


def test_newline_cannot_inject_env_line(isolated):
    client, env_file = isolated
    client.put("/api/settings", json={"my_speaker_name": "王小明\nENABLE_CORRECTION=True"})
    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert "ENABLE_CORRECTION=True" not in lines
    assert client.get("/api/settings").json()["enable_correction"] is False


@pytest.mark.parametrize("sep", [" ", " ", "", "", ""])
def test_unicode_line_separator_cannot_inject_env_line(isolated, sep):
    """讀取 .env 用 splitlines，這些字元也會斷行"""
    client, env_file = isolated
    client.put("/api/settings", json={"my_speaker_name": f"王小明{sep}ENABLE_CORRECTION=True"})
    assert client.get("/api/settings").json()["enable_correction"] is False
    assert not any(l.startswith("ENABLE_CORRECTION") for l in env_file.read_text(encoding="utf-8").splitlines())


def test_masked_key_is_not_written_back(isolated):
    client, env_file = isolated
    client.put("/api/settings", json={"llm_api_key": "real-key-abcdefgh1234"})  # pragma: allowlist secret
    client.put("/api/settings", json={"llm_api_key": "real****1234"})   # 前端原樣送回遮蔽值  # pragma: allowlist secret
    assert "LLM_API_KEY=real-key-abcdefgh1234" in env_file.read_text(encoding="utf-8")  # pragma: allowlist secret


def test_term_prompt_is_saved_and_shown(isolated):
    """專有名詞提示可在設定面板修改（下次開始錄音生效，不需重啟）"""
    client, env_file = isolated
    assert client.get("/api/settings").json()["whisper_initial_prompt"] == ""
    r = client.put("/api/settings", json={"whisper_initial_prompt": "ChatGPT、自然語言處理"}).json()
    assert r["restart_required"] is False
    assert client.get("/api/settings").json()["whisper_initial_prompt"] == "ChatGPT、自然語言處理"
    assert "WHISPER_INITIAL_PROMPT=ChatGPT、自然語言處理" in env_file.read_text(encoding="utf-8")


# ── 語音辨識模式 ──────────────────────────

@pytest.fixture
def fake_hw(monkeypatch):
    from backend.core import asr_presets
    hw = {"nvidia": False, "intel_gpu": True, "intel_gpu_name": "Intel Iris Xe", "cpu_name": "Test CPU",
          "cpu_threads": 20, "cpu_vendor": "intel"}
    monkeypatch.setattr(asr_presets, "detect_hardware", lambda: hw)
    return hw


def test_asr_presets_endpoint_reports_current_and_recommendation(isolated, fake_hw):
    client, _ = isolated
    d = client.get("/api/settings/asr-presets").json()
    assert d["current"] == "gpu-accurate"                     # 預設 breeze-asr-25 + cuda
    assert d["recommended"] == "gpu-accurate"
    assert d["recommended_by_hardware"] == {"gpu": "gpu-accurate", "cpu": "cpu-balanced"}
    assert d["hardware"]["cpu_name"] == "Test CPU"
    ps = {p["id"]: p for p in d["presets"]}
    assert len(ps) == 6 and ps["gpu-fast"]["available"] is False   # 只有 Intel 內顯


def test_choosing_cpu_preset_is_saved_and_applies_without_restart(isolated, fake_hw):
    client, env_file = isolated
    r = client.put("/api/settings", json={"whisper_model": "small", "whisper_device": "cpu",
                                          "whisper_compute_type": "int8", "asr_setup_completed": True}).json()
    assert r["asr_changed"] is True and r["restart_required"] is False
    assert client.get("/api/settings/asr-presets").json()["current"] == "cpu-balanced"
    d = client.get("/api/settings").json()
    assert d["asr_setup_completed"] is True
    assert "ASR_SETUP_COMPLETED=True" in env_file.read_text(encoding="utf-8")


def test_hand_edited_model_shows_as_custom(isolated, fake_hw):
    client, _ = isolated
    client.put("/api/settings", json={"whisper_model": "medium"})
    assert client.get("/api/settings/asr-presets").json()["current"] is None


def test_asr_question_is_pending_for_existing_users(isolated):
    """舊使用者已完成首次設定，更新後仍會被問一次語音辨識模式"""
    client, _ = isolated
    client.put("/api/settings", json={"setup_completed": True})
    d = client.get("/api/settings").json()
    assert d["setup_completed"] is True and d["asr_setup_completed"] is False


@pytest.mark.parametrize("field,value", [
    ("max_chunk_duration_sec", 0), ("max_chunk_duration_sec", -5), ("max_chunk_duration_sec", 1),
    ("max_chunk_duration_sec", 1e9), ("silence_threshold_sec", 0), ("silence_threshold_sec", -1),
    ("silence_threshold_sec", 100),
])
def test_out_of_range_segment_settings_rejected(isolated, field, value):
    """強行截斷設 0 / 負數會讓切段無窮迴圈；超出範圍一律 422、不寫入 .env"""
    client, env_file = isolated
    before = env_file.read_text(encoding="utf-8")
    r = client.put("/api/settings", json={field: value})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"][-1] == field
    assert env_file.read_text(encoding="utf-8") == before


def test_in_range_segment_settings_saved(isolated):
    client, _ = isolated
    r = client.put("/api/settings", json={"silence_threshold_sec": 0.3, "max_chunk_duration_sec": 120})
    assert r.status_code == 200
    d = client.get("/api/settings").json()
    assert (d["silence_threshold_sec"], d["max_chunk_duration_sec"]) == (0.3, 120.0)


@pytest.mark.parametrize("raw,expected,expected_silence", [
    ("0", 5.0, 0.3), ("-3", 5.0, 0.3), ("nan", 15.0, 1.5), ("inf", 15.0, 1.5), ("abc", 15.0, 1.5),
    ("", 15.0, 1.5), ("999", 120.0, 10.0), ("20", 20.0, 10.0), ("2", 5.0, 2.0),
])
def test_hand_edited_env_is_clamped(isolated, raw, expected, expected_silence):
    """.env 被手動改壞（0、負數、nan）：讀取時改用預設值或夾到範圍內，不讓錄音卡死或開始失敗"""
    os.environ["MAX_CHUNK_DURATION_SEC"] = raw
    os.environ["SILENCE_THRESHOLD_SEC"] = raw
    s = config.load_settings()
    assert s.max_chunk_duration_sec == expected
    assert s.silence_threshold_sec == expected_silence


def test_nan_literal_returns_422_not_500(isolated):
    """JSON 裡的 NaN：原本 422 錯誤訊息會帶回輸入值 NaN，編碼失敗變成 500"""
    client, env_file = isolated
    before = env_file.read_text(encoding="utf-8")
    r = client.put("/api/settings", content=b'{"silence_threshold_sec": NaN}',
                   headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    assert "input" not in r.json()["detail"][0]          # 不回傳輸入值
    assert env_file.read_text(encoding="utf-8") == before


def test_blank_speaker_name_falls_back(isolated):
    """你的名稱清空：逐字稿發言者欄位不能是空的，改用「我」"""
    client, _ = isolated
    client.put("/api/settings", json={"my_speaker_name": "   "})
    assert client.get("/api/settings").json()["my_speaker_name"] == "我"
    client.put("/api/settings", json={"my_speaker_name": "Eric"})
    assert client.get("/api/settings").json()["my_speaker_name"] == "Eric"


def test_settings_modal_has_term_prompt_and_speaker_name():
    """「專有名詞提示」「你的名稱」原本只在被同名函式覆蓋的舊面板裡，實際的設定頁沒有"""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(encoding="utf-8")
    assert src.count("function toggleSettings(") == 1          # 舊面板已移除，不再有同名函式互相覆蓋
    for el_id, key in [("sInitialPrompt", "whisper_initial_prompt"), ("sMySpeakerName", "my_speaker_name")]:
        assert f'id="{el_id}"' in src
        assert f"{key}: document.getElementById('{el_id}')" in src          # 儲存
        assert f"document.getElementById('{el_id}').value = d.{key}" in src  # 載入


@pytest.mark.parametrize("key, masked", [
    ("short-key", "****"),                                   # 原本少於 12 字直接回傳原文  # pragma: allowlist secret
    ("abcdefghijkl", "abcd****ijkl"),                        # pragma: allowlist secret
])
def test_api_key_is_always_masked(isolated, key, masked):
    client, _ = isolated
    client.put("/api/settings", json={"llm_api_key": key})
    d = client.get("/api/settings").json()
    assert d["llm_api_key"] == masked and d["llm_api_key_set"] is True


def test_api_key_can_be_cleared(isolated):
    """清空金鑰欄位後儲存 → 移除金鑰（前端在已有金鑰且欄位清空時送出空字串）"""
    client, env_file = isolated
    client.put("/api/settings", json={"llm_api_key": "test-key-1234567890"})  # pragma: allowlist secret
    assert client.get("/api/settings").json()["llm_api_key_set"] is True
    client.put("/api/settings", json={"llm_api_key": ""})
    d = client.get("/api/settings").json()
    assert d["llm_api_key_set"] is False and d["llm_api_key"] == ""
    assert "test-key-1234567890" not in env_file.read_text(encoding="utf-8")  # pragma: allowlist secret


def test_env_write_is_atomic(isolated, monkeypatch):
    """.env 先寫暫存檔再取代：寫入失敗時原本的設定完整保留，也不留下暫存檔以外的半成品"""
    client, env_file = isolated
    client.put("/api/settings", json={"llm_model": "model-a"})
    before = env_file.read_text(encoding="utf-8")
    assert "LLM_MODEL=model-a" in before
    assert not env_file.with_name(".env.tmp").exists()

    def boom(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(settings_api.os, "replace", boom)
    with pytest.raises(OSError):
        settings_api._write_env({**settings_api._read_env(), "LLM_MODEL": "model-b"})
    assert env_file.read_text(encoding="utf-8") == before


def test_failed_env_write_keeps_runtime_settings_and_removes_temp(isolated, monkeypatch):
    """寫入 .env 失敗：回錯誤、目前程式的設定不變（原本先改環境變數），也不留下含金鑰的暫存檔"""
    client, env_file = isolated
    client.put("/api/settings", json={"llm_model": "model-a"})

    def locked(src, dst):
        raise PermissionError("in use")
    monkeypatch.setattr(settings_api.os, "replace", locked)
    monkeypatch.setattr(settings_api.time, "sleep", lambda s: None)
    r = client.put("/api/settings", json={"llm_model": "model-b", "llm_api_key": "sk-should-not-linger"})
    assert r.status_code == 500 and "再試一次" in r.json()["detail"]
    assert settings_api.os.environ.get("LLM_MODEL") == "model-a"
    assert "LLM_API_KEY" not in settings_api.os.environ
    assert not env_file.with_name(".env.tmp").exists()
    assert "model-a" in env_file.read_text(encoding="utf-8")


def test_env_replace_retries_while_file_is_busy(isolated, monkeypatch):
    """Windows：.env 正被讀取時取代會暫時失敗，重試後成功"""
    client, env_file = isolated
    real_replace, calls = settings_api.os.replace, []

    def busy_then_ok(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        real_replace(src, dst)
    monkeypatch.setattr(settings_api.os, "replace", busy_then_ok)
    monkeypatch.setattr(settings_api.time, "sleep", lambda s: None)
    assert client.put("/api/settings", json={"llm_model": "model-c"}).status_code == 200
    assert "LLM_MODEL=model-c" in env_file.read_text(encoding="utf-8") and len(calls) == 3
