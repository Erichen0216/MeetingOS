"""
STT 品質守門員 — 偵測 Whisper 幻覺與異常輸出
來自 docs/design-blueprint.md §13.4 + experiments/exp4 驗證
"""

import numpy as np


class STTQualityGuard:
    """
    Whisper 輸出品質即時偵測器。
    
    偵測類型：
    - repeat: 文字中出現大量重複 n-gram（Whisper 幻覺特徵）
    - volume: 輸出字數相對輸入音訊長度異常（過多或過少）
    - silent: 輸入音訊能量過低，不該有輸出
    """

    MAX_REPEAT_RATIO = 0.5      # bigram 重複率閾值
    MAX_CHARS_PER_SEC = 25.0    # 中英混合每秒最多 25 字（英文單字佔多字元）
    MIN_CHARS_PER_SEC = 0.1     # 每秒最低 0.1 字（太低 = 異常）
    # 靜音判定的 RMS 閾值。收音端已用人聲偵測（Silero VAD）切段，只送出有人聲的片段；
    # 這裡只擋真正的靜音。曾設 0.005，喇叭音量小、說話小聲的整句被丟棄且不留紀錄
    # （實測 TTS 音量 55% 經系統音訊錄到 rms≈0.0014，人聲偵測有抓到、可正確辨識）。
    MIN_INPUT_ENERGY = 0.001
    # 轉錄耗時超過這個秒數只提出警告（warnings: slow），不丟棄文字：
    # 原本列為品質問題整段丟掉，弱 CPU 跑大模型時已經轉好的文字白白遺失
    MAX_INFERENCE_SEC = 30.0

    def check(self, text: str, audio: np.ndarray, 
              inference_time_sec: float = 0.0) -> dict:
        """
        綜合品質檢查。
        
        Returns:
            {
                "passed": bool,
                "issues": ["repeat_hallucination", ...],
                "warnings": ["slow", ...],   # 不影響 passed
                "text": str (原文或空字串)
            }
        """
        issues = []
        warnings = []

        if self.is_silent(audio):
            if text and len(text.strip()) > 5:
                issues.append("silent_hallucination")

        hallucination = self.detect_hallucination(text, audio)
        if hallucination:
            issues.append(hallucination)

        if inference_time_sec > self.MAX_INFERENCE_SEC:
            warnings.append("slow")

        passed = len(issues) == 0
        return {
            "passed": passed,
            "issues": issues,
            "warnings": warnings,
            "text": text if passed else "",
        }

    def detect_hallucination(self, text: str, audio: np.ndarray) -> str:
        """偵測幻覺類型，回傳類型字串或空"""
        if not text or len(text.strip()) < 2:
            return ""

        # 重複 n-gram 偵測
        chars = list(text.strip())
        if len(chars) >= 4:
            bigrams = [f"{chars[i]}{chars[i+1]}" for i in range(len(chars) - 1)]
            if bigrams:
                most_common_count = max(bigrams.count(bg) for bg in set(bigrams))
                if most_common_count / len(bigrams) > self.MAX_REPEAT_RATIO:
                    return "repeat_hallucination"

        # 輸出量 vs 輸入時長
        audio_sec = len(audio) / 16000
        if audio_sec > 0.1:
            chars_per_sec = len(text) / audio_sec
            if chars_per_sec > self.MAX_CHARS_PER_SEC:
                return "volume_hallucination"

        return ""

    def is_silent(self, audio: np.ndarray) -> bool:
        """判斷音訊是否為靜音"""
        if len(audio) == 0:
            return True
        energy = float(np.sqrt(np.mean(audio.astype(np.float32) ** 2)))
        return energy < self.MIN_INPUT_ENERGY
