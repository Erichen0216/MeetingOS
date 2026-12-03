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
同一時段還有沒送出的語音時，會暫緩送出麥克風那句（最多數秒）來保證這個順序。
"""

import difflib
from typing import List, Tuple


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
