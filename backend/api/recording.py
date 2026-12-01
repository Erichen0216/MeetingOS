"""
本機錄音 API — 音訊裝置列表 + 開始/停止錄音
業務邏輯與狀態在 backend/services/recording.py
"""

from fastapi import APIRouter

from backend.core.local_audio import LocalAudioCapture
from backend.services import recording as recording_service

router = APIRouter()


@router.get("/api/audio-devices")
async def get_audio_devices():
    """列出本機音訊裝置（麥克風 + WASAPI Loopback）"""
    capture = LocalAudioCapture()
    devices = capture.list_devices()
    defaults = capture.get_default_devices()

    return {
        "devices": [
            {
                "index": d.index,
                "name": d.name,
                "channels": d.channels,
                "sample_rate": d.sample_rate,
                "is_input": d.is_input,
                "is_loopback": d.is_loopback,
                "host_api": d.host_api,
            }
            for d in devices
        ],
        "defaults": {
            "mic": defaults["mic"].index if defaults["mic"] else None,
            "loopback": defaults["loopback"].index if defaults["loopback"] else None,
        },
    }


@router.post("/api/local-recording/start")
async def start_local_recording(body: dict = None):
    """開始本機雙軌錄音"""
    return await recording_service.start_local_recording(body)


@router.post("/api/local-recording/pause")
async def pause_local_recording():
    """暫停本機錄音（暫停期間不收錄、不計入會議時間）"""
    return await recording_service.pause_local_recording()


@router.post("/api/local-recording/resume")
async def resume_local_recording():
    """繼續本機錄音"""
    return await recording_service.resume_local_recording()


@router.post("/api/local-recording/stop")
async def stop_local_recording():
    """停止本機錄音"""
    return await recording_service.stop_local_recording()
