"""列出所有音訊裝置"""
import sys, os
os.environ["PYTHONIOENCODING"] = "utf-8"
sys.stdout.reconfigure(encoding='utf-8')
import pyaudiowpatch as pyaudio

p = pyaudio.PyAudio()
print("=== Audio Devices ===")
for i in range(p.get_device_count()):
    info = p.get_device_info_by_index(i)
    ch = int(info.get("maxInputChannels", 0))
    is_lb = info.get("isLoopbackDevice", False)
    if ch > 0 or is_lb:
        host = p.get_host_api_info_by_index(info.get("hostApi", 0)).get("name", "")
        print(f"  [{i}] {info['name']}")
        print(f"       channels={ch}, rate={int(info['defaultSampleRate'])}, "
              f"loopback={is_lb}, host={host}")
p.terminate()
