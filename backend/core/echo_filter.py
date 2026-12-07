"""
MeetingOS 喇叭回音過濾

用喇叭開會時，對方的聲音（系統音訊）從喇叭播出後又被麥克風收到，
麥克風那一軌會轉錄出幾乎相同的文字，並被記成「我」說的。

判斷方式：麥克風轉錄出的一句，同時符合
  1. 時間上大部分（≥ 50%）與系統音訊的語句重疊
  2. 文字依序幾乎都出現在重疊的系統音訊文字中
才視為回音、不記錄。只比對文字，不受喇叭、房間、音量影響；
兩個條件都要成立，你在對方說完後覆述對方的話（時間不重疊）、
或與對方同時說不同的話（文字不同）都不會被誤刪。

前提：系統音訊那句必須比麥克風那句先完成轉錄。收音端（local_audio）在系統音訊
同一時段還有沒送出的語音時，會暫緩送出麥克風那句（最多「強行截斷秒數 + 2 秒」）來保證這個順序。

另一種判斷（acoustic_echo_score，收音端在轉錄前使用）：比對兩軌的音量起伏。
小聲的回音常被辨識成不同的字、甚至英文（2026-12-07 網路影片模擬：25 段被記成「我」的
語句中 12 段是這種回音，文字相似度只有 0.2～0.5，與自己說話的 0.1～0.45 重疊，文字無法區分），
但回音的音量起伏一定跟著系統音訊；自己說話則不會。
"""

import difflib
from typing import List, Optional, Tuple

import numpy as np


def normalize_text(text: str) -> str:
    """只保留文字與數字（去除標點、空白）"""
    return "".join(ch for ch in text if ch.isalnum())


def ordered_match_ratio(text: str, reference: str) -> float:
    """text 的字元中，依序出現在 reference 裡的比例（0～1；皆已正規化）"""
    if not text or not reference:
        return 0.0
    matcher = difflib.SequenceMatcher(None, text, reference, autojunk=False)
    return sum(b.size for b in matcher.get_matching_blocks()) / len(text)


class EchoFilter:
    """記住最近的系統音訊語句，判斷麥克風語句是否為其回音"""

    # 門檻依據（2026-12-03，課程錄影前 / 中 / 後各 2 分鐘，Whisper small 實測）：
    #   自己說話（含同時有回音）85 段，與重疊系統音訊文字的相似度最高 0.36；
    #   實機錄到的真人對話最高 0.33（8 字以上）；
    #   回音（比底噪高約 10 dB）扣除 Whisper 幻覺後 0.52～0.92。
    MIN_CHARS = 4            # 少於 4 字的短句不判斷（太短，巧合相同的機率高）
    SHORT_CHARS = 8          # 少於 8 字視為短句，需要幾乎完全相同
    SHORT_RATIO = 0.9
    LONG_RATIO = 0.5         # Whisper 對較小聲的回音常有錯字 / 漏字
    MIN_OVERLAP = 0.5        # 麥克風語句至少一半的時間與系統音訊語句重疊
    KEEP_SEC = 120.0         # 只保留最近 2 分鐘的系統音訊語句

    def __init__(self):
        self._refs: List[Tuple[float, float, str]] = []   # (開始秒, 結束秒, 正規化文字)

    def reset(self):
        self._refs = []

    def add_reference(self, start: float, end: float, text: str):
        """記錄一句系統音訊（會議時間，秒）"""
        norm = normalize_text(text)
        if not norm or end <= start:
            return
        self._refs.append((start, end, norm))
        latest = max(e for _, e, _ in self._refs)
        self._refs = [r for r in self._refs if r[1] >= latest - self.KEEP_SEC]

    def is_echo(self, start: float, end: float, text: str) -> bool:
        """麥克風語句 [start, end] 是否為系統音訊的回音"""
        norm = normalize_text(text)
        if len(norm) < self.MIN_CHARS or end <= start:
            return False
        overlapping = sorted(r for r in self._refs if min(r[1], end) > max(r[0], start))
        if not overlapping:
            return False
        if self._covered(overlapping, start, end) / (end - start) < self.MIN_OVERLAP:
            return False
        reference = "".join(t for _, _, t in overlapping)
        need = self.SHORT_RATIO if len(norm) < self.SHORT_CHARS else self.LONG_RATIO
        return ordered_match_ratio(norm, reference) >= need

    @staticmethod
    def _covered(refs: List[Tuple[float, float, str]], start: float, end: float) -> float:
        """[start, end] 被系統音訊語句覆蓋的總秒數（重疊區間合併計算）"""
        total, cur_s, cur_e = 0.0, None, None
        for s, e, _ in refs:          # refs 已依開始時間排序
            s, e = max(s, start), min(e, end)
            if cur_e is None or s > cur_e:
                if cur_e is not None:
                    total += cur_e - cur_s
                cur_s, cur_e = s, e
            else:
                cur_e = max(cur_e, e)
        if cur_e is not None:
            total += cur_e - cur_s
        return total


# ── 聲音比對：音量起伏（不需要文字，轉錄前就能判斷）──────────────
#
# 依據（2026-12-07，座談會 62 分鐘當系統音訊、另一位講者當自己，回音模擬筆電喇叭：
# 延遲 10～250 ms、去低頻、殘響 0.2～0.7 秒、底噪，各 400 句 2～15 秒）：
#   回音（系統音訊的 3%～50% 音量）                 0.77～0.98
#   自己說話（對方安靜 / 對方說話但戴耳機）          最高 0.29 / 0.62
#   自己說話時同時有回音                             回音比自己小 14 dB 以上時最高 0.79；
#                                                     回音只小 6 dB（喇叭很大聲）時 11% ≥ 0.8
ENV_FRAME = 320                 # 20 ms
ENV_FLOOR_DB = -60.0            # 更小聲的都當作同樣安靜（補上的靜音是 0，不要讓 -100 dB 主導相關係數）
SYSTEM_ACTIVE_DB = -45.0        # 系統音訊在這段時間至少要有 30% 的時間有聲音，才可能有回音
SYSTEM_ACTIVE_RATIO = 0.3
MIN_MIC_SEC = 1.0               # 太短的語句音量起伏太少，不判斷
LAG_MIN_SEC = -0.2              # 麥克風相對系統音訊的時間差：兩個裝置的時間有誤差，容許稍早
LAG_MAX_SEC = 0.5               # 喇叭到麥克風的延遲 + 裝置緩衝
ACOUSTIC_ECHO_SCORE = 0.8


def _env_db(x: np.ndarray) -> np.ndarray:
    n = len(x) // ENV_FRAME
    e = (x[: n * ENV_FRAME].astype(np.float64).reshape(n, ENV_FRAME) ** 2).mean(1)
    return np.maximum(10 * np.log10(e + 1e-12), ENV_FLOOR_DB)


def acoustic_echo_score(mic: np.ndarray, system: np.ndarray, lead: int) -> Optional[float]:
    """麥克風語句與同時段系統音訊「音量起伏」的最大相關係數（-1～1）；無法判斷時回傳 None

    mic：麥克風這一句（16 kHz）
    system：同時段的系統音訊，前面多 lead 個樣本（system[lead] 對齊 mic[0]），後面可以多一些
    """
    rate = 16000
    if len(mic) < MIN_MIC_SEC * rate:
        return None
    em, es = _env_db(mic), _env_db(system)
    lead_f = lead // ENV_FRAME
    aligned = es[lead_f: lead_f + len(em)]
    if len(aligned) < len(em) * 0.8:
        return None                       # 沒有這段時間的系統音訊（剛開始錄音、系統音訊軌沒開）
    if np.mean(aligned > SYSTEM_ACTIVE_DB) < SYSTEM_ACTIVE_RATIO:
        return None                       # 系統音訊這段時間幾乎安靜：不可能是回音
    if em.std() < 1e-3:
        return None
    best = None
    min_frames = int(len(em) * 0.8)
    for lag in range(int(LAG_MIN_SEC * rate) // ENV_FRAME, int(LAG_MAX_SEC * rate) // ENV_FRAME + 1):
        # 麥克風比系統慢 lag 個 frame：mic 第 k 個 frame 對應 system 第 lead_f + k - lag 個。
        # 系統音訊不夠早（剛開始錄音）或不夠晚時，只比對兩邊都有的部分（至少 80%）
        k0 = max(0, lag - lead_f)
        k1 = min(len(em), len(es) - lead_f + lag)
        if k1 - k0 < min_frames:
            continue
        a, ref = em[k0:k1], es[lead_f + k0 - lag: lead_f + k1 - lag]
        if a.std() < 1e-3 or ref.std() < 1e-3:
            continue
        c = float(np.corrcoef(a, ref)[0, 1])
        best = c if best is None else max(best, c)
    return best
