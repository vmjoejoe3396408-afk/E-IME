"""
大千鍵盤對映、注音讀音即時解析與焦點按鍵捕獲狀態機。
與 engine/include/zhuyin.h 保持 100% 鍵位對齊。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple


# 完全對齊 engine/include/zhuyin.h 的大千注音鍵位表
CONSONANTS = {
    "1": "ㄅ", "q": "ㄆ", "a": "ㄇ", "z": "ㄈ",
    "2": "ㄉ", "w": "ㄊ", "s": "ㄋ", "x": "ㄌ",
    "e": "ㄍ", "d": "ㄎ", "c": "ㄏ",
    "r": "ㄐ", "f": "ㄑ", "v": "ㄒ",
    "5": "ㄓ", "t": "ㄔ", "g": "ㄕ", "b": "ㄖ",
    "y": "ㄗ", "h": "ㄘ", "n": "ㄙ",
}

MEDIALS = {
    "u": "ㄧ", "j": "ㄨ", "m": "ㄩ",
}

RHYMES = {
    "8": "ㄚ", "i": "ㄛ", "k": "ㄜ", ",": "ㄝ",
    "9": "ㄞ", "o": "ㄟ", "l": "ㄠ", ".": "ㄡ",
    "0": "ㄢ", "p": "ㄣ", ";": "ㄤ", "/": "ㄥ",
    "-": "ㄦ",
}

TONES = {
    " ": "",   # 一聲（陰平）
    "6": "ˊ",  # 二聲（陽平）
    "3": "ˇ",  # 三聲（上聲）
    "4": "ˋ",  # 四聲（去聲）
    "7": "˙",  # 輕聲
}

DAQIAN_VALID_CHARS = frozenset(
    set(CONSONANTS) | set(MEDIALS) | set(RHYMES) | set(TONES)
)

# Win32 Virtual-Key code -> 大千 ASCII 字元（未按 Shift/Ctrl/Alt 時）
VK_TO_DAQIAN = {
    **{ord(ch): ch for ch in "0123456789"},
    **{ord(ch.upper()): ch for ch in "abcdefghijklmnopqrstuvwxyz"},
    0x20: " ",  # VK_SPACE
    0xBD: "-",  # VK_OEM_MINUS
    0xBA: ";",  # VK_OEM_1
    0xBC: ",",  # VK_OEM_COMMA
    0xBE: ".",  # VK_OEM_PERIOD
    0xBF: "/",  # VK_OEM_2
}

VK_BACK = 0x08
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_DELETE = 0x2E
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_LWIN = 0x5B
VK_RWIN = 0x5C


def vk_to_daqian_char(vk_code: int) -> Optional[str]:
    """將 Win32 Virtual-Key 碼轉為標準大千小寫字元；非大千鍵回傳 None。"""
    return VK_TO_DAQIAN.get(vk_code)


def daqian_to_zhuyin(keys: str) -> Tuple[List[str], str]:
    """
    將大千鍵序轉為「已結音注音音節清單」與「未結音殘留注音」。

    範例：
      "53g4ek4" -> (["ㄓˇ", "ㄕˋ", "ㄍㄜˋ"], "")
      "5k4ek4vu;4aj" -> (["ㄓㄜˋ", "ㄍㄜˋ", "ㄒㄧㄤˋ"], "ㄇㄨ")
    """
    syllables: List[str] = []
    c = ""
    m = ""
    r = ""

    for raw_ch in keys:
        ch = raw_ch.lower()
        if ch in CONSONANTS:
            c = CONSONANTS[ch]
        elif ch in MEDIALS:
            m = MEDIALS[ch]
        elif ch in RHYMES:
            r = RHYMES[ch]
        elif ch in TONES:
            body = c + m + r
            if body:
                syllables.append(body + TONES[ch])
                c = m = r = ""
        # 忽略非大千字元（例如換行或其他符號）

    pending = c + m + r
    return syllables, pending


def format_zhuyin_display(keys: str) -> str:
    """格式化大千鍵序為易讀的注音預覽字串（未結音以方括號標示）。"""
    syllables, pending = daqian_to_zhuyin(keys)
    parts = list(syllables)
    if pending:
        parts.append(f"[{pending}]")
    return " ".join(parts)


@dataclass
class KeyCaptureSession:
    """
    焦點範圍內的實體按鍵捕獲器。
    - 僅記錄使用者正在「復現輸入框」打字時的原始按鍵。
    - 自動過濾 Ctrl/Alt/Win 快捷鍵與候選選字期間的 1–9 數字鍵。
    - 同時維護可直接餵給 E-IME 的大千鍵序（支援 Backspace）與完整原始按鍵軌跡。
    """

    keys: List[str] = field(default_factory=list)
    raw_events: List[str] = field(default_factory=list)
    in_candidate_nav: bool = False
    had_manual_selection: bool = False
    _shift_down: bool = False
    _shift_used_with_other: bool = False

    def clear(self) -> None:
        self.keys.clear()
        self.raw_events.clear()
        self.in_candidate_nav = False
        self.had_manual_selection = False
        self._shift_down = False
        self._shift_used_with_other = False

    def set_keys_manually(self, text: str) -> None:
        """從手動編輯的鍵序字串同步（例如補錄模式或人工微調）。"""
        self.keys = [ch.lower() for ch in text if ch.lower() in DAQIAN_VALID_CHARS]
        self.in_candidate_nav = False

    @property
    def daqian_keys(self) -> str:
        return "".join(self.keys)

    @property
    def zhuyin_display(self) -> str:
        return format_zhuyin_display(self.daqian_keys)

    def handle_key_down(
        self,
        vk_code: int,
        *,
        ctrl: bool = False,
        alt: bool = False,
        shift: bool = False,
        win: bool = False,
    ) -> bool:
        """
        處理一次 WM_KEYDOWN。回傳 True 代表 daqian_keys 有變動。
        """
        if vk_code in (VK_SHIFT, VK_LSHIFT, VK_RSHIFT):
            if not self._shift_down:
                self._shift_down = True
                self._shift_used_with_other = False
            return False

        if self._shift_down:
            self._shift_used_with_other = True

        # 忽略系統或編輯快捷鍵（Ctrl+C / Ctrl+V / Alt+Tab / Win+*）
        if ctrl or alt or win:
            return False

        if vk_code == VK_BACK:
            self.raw_events.append("BKSP")
            self.in_candidate_nav = False
            if self.keys:
                self.keys.pop()
                return True
            return False

        if vk_code == VK_RETURN:
            self.raw_events.append("ENTER")
            self.in_candidate_nav = False
            return False

        if vk_code == VK_ESCAPE:
            self.raw_events.append("ESC")
            self.in_candidate_nav = False
            return False

        if vk_code == VK_DOWN:
            self.raw_events.append("DOWN")
            self.in_candidate_nav = True
            return False

        if vk_code in (VK_LEFT, VK_RIGHT, VK_UP, VK_DELETE):
            names = {
                VK_LEFT: "LEFT",
                VK_RIGHT: "RIGHT",
                VK_UP: "UP",
                VK_DELETE: "DEL",
            }
            self.raw_events.append(names[vk_code])
            return False

        # 若按住 Shift + 字元鍵（例如大寫英文或標點），記錄軌跡但不混入大千注音
        if shift:
            ch = vk_to_daqian_char(vk_code)
            if ch:
                self.raw_events.append(f"SHIFT+{ch}")
            return False

        # 若正處於按 ↓ 展開候選字的選字狀態，1-9 為選字鍵而非注音鍵
        if self.in_candidate_nav and 0x31 <= vk_code <= 0x39:
            self.raw_events.append(f"CAND_{chr(vk_code)}")
            self.in_candidate_nav = False
            self.had_manual_selection = True
            return False

        ch = vk_to_daqian_char(vk_code)
        if ch is not None:
            self.in_candidate_nav = False
            self.keys.append(ch)
            self.raw_events.append("SPACE" if ch == " " else ch)
            return True

        return False

    def handle_key_up(self, vk_code: int) -> None:
        """追蹤純按一下 Shift（E-IME 中英切換）。"""
        if vk_code in (VK_SHIFT, VK_LSHIFT, VK_RSHIFT):
            if self._shift_down and not self._shift_used_with_other:
                self.raw_events.append("SHIFT_TOGGLE")
            self._shift_down = False
            self._shift_used_with_other = False
