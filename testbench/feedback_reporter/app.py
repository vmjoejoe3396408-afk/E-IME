"""
E-IME 懸浮選字回報條（參考 human_logger 精簡置頂設計）

架構安全保證（防止卡頓與 Tcl/Tk 崩潰）：
- Win32 WH_KEYBOARD_LL 勾子與全域熱鍵執行於獨立的純 Win32 訊息執行緒，
  回呼內絕對不呼叫任何 Tkinter / Tcl API（僅讀取快取的整數 HWND 與布林旗標），
  透過執行緒安全 queue 傳回主執行緒處理，零重入、零鍵盤延遲。
- 背景僅維持單一常駐乾淨引擎工作執行緒（60ms 去抖動），不逐鍵開執行緒；
  所有背景執行緒（勾子、熱鍵、系統匣、解碼）皆透過 queue 通知主執行緒，
  絕不跨執行緒呼叫 window.after()。
- 自動啟用 faulthandler 與錯誤日誌至 %LOCALAPPDATA%\\E-IME\\feedback\\reporter_error.log。
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import datetime
import faulthandler
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox
import traceback
from typing import Optional

from PIL import Image, ImageDraw, ImageFont
import pystray

from clean_decoder import CleanDecodeResult, CleanEngineClient
from daqian import (
    KeyCaptureSession,
    VK_CONTROL,
    VK_LCONTROL,
    VK_LMENU,
    VK_LSHIFT,
    VK_LWIN,
    VK_MENU,
    VK_RCONTROL,
    VK_RMENU,
    VK_RSHIFT,
    VK_RWIN,
    VK_SHIFT,
    format_zhuyin_display,
)
from storage import FeedbackCase, FeedbackStore


# ---------------------------------------------------------------------------
# Win32 API 宣告（完整 64-bit 型別簽章）
# ---------------------------------------------------------------------------
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
HOTKEY_ID_TOGGLE = 1

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


LowLevelKeyboardProc = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
imm32 = ctypes.windll.imm32

user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
user32.SetWindowLongW.restype = wintypes.LONG
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int, LowLevelKeyboardProc, wintypes.HINSTANCE, wintypes.DWORD,
]
user32.SetWindowsHookExW.restype = wintypes.HANDLE
user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

imm32.ImmGetContext.argtypes = [wintypes.HWND]
imm32.ImmGetContext.restype = wintypes.HANDLE
imm32.ImmReleaseContext.argtypes = [wintypes.HWND, wintypes.HANDLE]
imm32.ImmReleaseContext.restype = wintypes.BOOL
imm32.ImmGetCompositionStringW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
]
imm32.ImmGetCompositionStringW.restype = wintypes.LONG
imm32.ImmGetCandidateListW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
]
imm32.ImmGetCandidateListW.restype = wintypes.DWORD


def _key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


# ---------------------------------------------------------------------------
# 外觀常數（對齊 human_logger 精簡風格）
# ---------------------------------------------------------------------------
WINDOW_WIDTH = 470
FACE = "#F0F0F0"
PANEL_BG = "#FAFAFA"
BTN_BG = "#E2E2E2"
BTN_ACTIVE = "#D4D4D4"
BORDER_COLOR = "#A0A0A0"
FONT_UI = ("Microsoft JhengHei UI", 9)
FONT_UI_BOLD = ("Microsoft JhengHei UI", 9, "bold")
FONT_SMALL = ("Microsoft JhengHei UI", 8)
FONT_MONO = ("Consolas", 9)


class FeedbackReporterApp:
    def __init__(self, store: Optional[FeedbackStore] = None, enable_system_hooks: bool = True) -> None:
        self.store = store or FeedbackStore()
        self.decoder = CleanEngineClient()
        self.capture = KeyCaptureSession()
        self._enable_system_hooks = enable_system_hooks
        self._fault_file = None
        self._setup_crash_logging()

        self.cfg = self.store.load_config()
        self.pin_on_top: bool = bool(self.cfg.get("pin_on_top", True))
        self.mode: str = "repro"  # "repro" | "manual"
        self.is_drawer_open: bool = False
        self.is_history_open: bool = False
        self._is_menu_open: bool = False
        self._drag_x = 0
        self._drag_y = 0
        self._suppress_key_trace = False
        self._decode_seq = 0
        self._decode_after_id: Optional[str] = None
        self._latest_clean_result: CleanDecodeResult = CleanDecodeResult(ok=True)
        self._placeholder_active = False
        self._is_closing = False

        # 供獨立 Win32 勾子執行緒安全讀取的純原生欄位（絕不在勾子內呼叫 Tkinter）
        self._cached_root_hwnd: int = 0
        self._capture_armed: bool = False
        self._window_visible: bool = True

        # 執行緒安全佇列（所有背景執行緒只寫 queue，由主執行緒統一消費）
        self._hook_queue: "queue.Queue[tuple[str, int, bool, bool, bool, bool]]" = queue.Queue()
        self._ui_cmd_queue: "queue.Queue[str]" = queue.Queue()
        self._decode_req_queue: "queue.Queue[Optional[tuple[int, str]]]" = queue.Queue()
        self._decode_res_queue: "queue.Queue[tuple[int, CleanDecodeResult]]" = queue.Queue()

        self._win32_thread: Optional[threading.Thread] = None
        self._win32_tid: Optional[int] = None
        self._win32_ready = threading.Event()
        self._decode_thread: Optional[threading.Thread] = None
        self._tray_icon: Optional[pystray.Icon] = None

        self.window = tk.Tk()
        self.window.title("E-IME 選字回報條")
        self.window.overrideredirect(True)
        self.window.resizable(False, False)

        self._build_ui()
        self._position_window()
        self._refresh_cached_hwnd()
        self._apply_topmost_style()

        # 快捷鍵與焦點事件
        self.window.bind("<Escape>", self._on_escape)
        self.window.bind("<Control-Return>", lambda e: self._save_report())
        self.window.bind("<FocusIn>", self._on_window_focus_in)
        self.window.bind("<FocusOut>", self._on_window_focus_out)

        # 啟動單一常駐乾淨引擎工作執行緒
        self._start_decode_worker()

        # 啟動獨立 Win32 勾子＋全域熱鍵執行緒與系統匣
        if self._enable_system_hooks:
            self._start_win32_input_thread()
            self._setup_tray()

        atexit.register(self._cleanup_resources)

        # 主執行緒統一輪詢佇列與維持置頂
        self._poll_queues()
        self._ensure_topmost_loop()
        self._refresh_count_badge()
        self._set_placeholder(True)

    # -----------------------------------------------------------------------
    # 崩潰與例外日誌（寫入私有目錄）
    # -----------------------------------------------------------------------
    def _setup_crash_logging(self) -> None:
        try:
            self.store.ensure_dir()
            log_path = self.store.base_dir / "reporter_error.log"
            self._fault_file = open(log_path, "a", encoding="utf-8")
            faulthandler.enable(file=self._fault_file, all_threads=True)
        except Exception:
            self._fault_file = None

    def _log_exception(self, context: str, exc: BaseException) -> None:
        try:
            self.store.ensure_dir()
            log_path = self.store.base_dir / "reporter_error.log"
            ts = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {context}: {exc}\n")
                traceback.print_exception(type(exc), exc, exc.__traceback__, file=fh)
        except Exception:
            pass

    # -----------------------------------------------------------------------
    # UI 建置
    # -----------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.window.configure(bg=BORDER_COLOR)

        self.border_frame = tk.Frame(self.window, bg=BORDER_COLOR, bd=1)
        self.border_frame.pack(fill=tk.BOTH, expand=True)

        # 1) 頂部精簡單行條
        self.top_bar = tk.Frame(self.border_frame, bg=FACE, padx=5, pady=5)
        self.top_bar.pack(fill=tk.X)

        self.drag_lbl = tk.Label(
            self.top_bar, text="⋮⋮", font=("Tahoma", 10, "bold"),
            bg=FACE, fg="#888888", cursor="fleur",
        )
        self.drag_lbl.pack(side=tk.LEFT, padx=(0, 4))

        self.mode_btn = tk.Button(
            self.top_bar, text="復現", font=FONT_UI_BOLD,
            bg="#DCEEFF", fg="#1D4ED8", activebackground="#C7E2FF",
            relief="flat", bd=0, padx=6, pady=1, cursor="hand2",
            command=self._toggle_mode,
        )
        self.mode_btn.pack(side=tk.LEFT, padx=(0, 5))

        self.top_var = tk.StringVar()
        self.top_var.trace_add("write", self._on_top_entry_changed)
        self.top_entry = tk.Entry(
            self.top_bar, textvariable=self.top_var, font=FONT_UI,
            bg="#FFFFFF", fg="#111111", relief="solid", bd=1,
            highlightthickness=0, insertbackground="#111111",
        )
        self.top_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=2, padx=(0, 5))
        self.top_entry.bind("<FocusIn>", self._on_top_focus_in)
        self.top_entry.bind("<FocusOut>", self._on_top_focus_out)
        self.top_entry.bind("<Return>", self._on_top_return)

        self.expand_btn = self._make_icon_btn(self.top_bar, "▾", self._toggle_drawer)
        self.clear_btn = self._make_icon_btn(self.top_bar, "↺", self._reset_session)
        self.history_btn = self._make_icon_btn(self.top_bar, "≡", self._toggle_history)
        self.close_btn = self._make_icon_btn(self.top_bar, "×", self.hide_window)

        # 2) 精簡即時讀音列（只在有內容且抽屜收合時顯示）
        self.mini_status_frame = tk.Frame(self.border_frame, bg="#F4F6F9", padx=8, pady=2)
        self.mini_status_var = tk.StringVar(value="")
        self.mini_status_lbl = tk.Label(
            self.mini_status_frame, textvariable=self.mini_status_var,
            font=FONT_SMALL, bg="#F4F6F9", fg="#334155", anchor="w",
        )
        self.mini_status_lbl.pack(fill=tk.X)

        # 3) 展開細節抽屜（預設收合，按 Enter 或 ▾ 自動展開）
        self.drawer_sep = tk.Frame(self.border_frame, bg="#D0D0D0", height=1)
        self.drawer_frame = tk.Frame(self.border_frame, bg=PANEL_BG, padx=8, pady=7)

        # 3a) 注音讀音即時解讀
        row_zhuyin = tk.Frame(self.drawer_frame, bg=PANEL_BG)
        row_zhuyin.pack(fill=tk.X, pady=(0, 4))
        tk.Label(row_zhuyin, text="讀音", width=6, anchor="w", font=FONT_SMALL, bg=PANEL_BG, fg="#555555").pack(side=tk.LEFT)
        self.zhuyin_var = tk.StringVar(value="（尚未捕獲按鍵）")
        self.zhuyin_lbl = tk.Label(
            row_zhuyin, textvariable=self.zhuyin_var, font=FONT_UI_BOLD,
            bg="#EEF2F7", fg="#0F172A", anchor="w", padx=6, pady=2,
        )
        self.zhuyin_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # 3b) 大千鍵序（可手動微調或切英文補打）
        row_keys = tk.Frame(self.drawer_frame, bg=PANEL_BG)
        row_keys.pack(fill=tk.X, pady=(0, 4))
        tk.Label(row_keys, text="大千鍵", width=6, anchor="w", font=FONT_SMALL, bg=PANEL_BG, fg="#555555").pack(side=tk.LEFT)
        self.keys_var = tk.StringVar()
        self.keys_var.trace_add("write", self._on_keys_entry_changed)
        self.keys_entry = tk.Entry(
            row_keys, textvariable=self.keys_var, font=FONT_MONO,
            bg="#FFFFFF", fg="#111111", relief="solid", bd=1,
        )
        self.keys_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=1)

        # 3c) 乾淨引擎即時比對結果
        row_clean = tk.Frame(self.drawer_frame, bg=PANEL_BG)
        row_clean.pack(fill=tk.X, pady=(0, 5))
        tk.Label(row_clean, text="乾淨版", width=6, anchor="w", font=FONT_SMALL, bg=PANEL_BG, fg="#555555").pack(side=tk.LEFT)
        self.clean_var = tk.StringVar(value="—")
        self.clean_lbl = tk.Label(
            row_clean, textvariable=self.clean_var, font=FONT_SMALL,
            bg="#F1F5F9", fg="#334155", anchor="w", padx=6, pady=2,
        )
        self.clean_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # 3d) 實際誤組結果（復現模式自動帶入；補錄模式可選填）
        row_actual = tk.Frame(self.drawer_frame, bg=PANEL_BG)
        row_actual.pack(fill=tk.X, pady=(0, 4))
        tk.Label(row_actual, text="實際出", width=6, anchor="w", font=FONT_SMALL, bg=PANEL_BG, fg="#555555").pack(side=tk.LEFT)
        self.actual_var = tk.StringVar()
        self.actual_entry = tk.Entry(
            row_actual, textvariable=self.actual_var, font=FONT_UI,
            bg="#FFFFFF", fg="#991B1B", relief="solid", bd=1,
        )
        self.actual_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=1)

        # 3e) 預期正確文字
        row_expected = tk.Frame(self.drawer_frame, bg=PANEL_BG)
        row_expected.pack(fill=tk.X, pady=(0, 4))
        tk.Label(row_expected, text="應為", width=6, anchor="w", font=FONT_SMALL, bg=PANEL_BG, fg="#166534").pack(side=tk.LEFT)
        self.expected_var = tk.StringVar()
        self.expected_entry = tk.Entry(
            row_expected, textvariable=self.expected_var, font=FONT_UI,
            bg="#FFFFFF", fg="#14532D", relief="solid", bd=1,
        )
        self.expected_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=1)
        self.expected_entry.bind("<Return>", self._on_expected_return)

        # 3f) 備註與快捷勾選
        row_note = tk.Frame(self.drawer_frame, bg=PANEL_BG)
        row_note.pack(fill=tk.X, pady=(0, 4))
        tk.Label(row_note, text="備註", width=6, anchor="w", font=FONT_SMALL, bg=PANEL_BG, fg="#555555").pack(side=tk.LEFT)
        self.note_var = tk.StringVar()
        self.note_entry = tk.Entry(
            row_note, textvariable=self.note_var, font=FONT_SMALL,
            bg="#FFFFFF", fg="#333333", relief="solid", bd=1,
        )
        self.note_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=1)

        row_flags = tk.Frame(self.drawer_frame, bg=PANEL_BG)
        row_flags.pack(fill=tk.X, pady=(0, 6))
        self.learned_var = tk.BooleanVar(value=False)
        self.tone_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            row_flags, text="已被個人學習覆蓋（現場復現不了）", variable=self.learned_var,
            font=FONT_SMALL, bg=PANEL_BG, activebackground=PANEL_BG, fg="#444444",
        ).pack(side=tk.LEFT, padx=(42, 8))
        tk.Checkbutton(
            row_flags, text="四聲/讀音習慣", variable=self.tone_var,
            font=FONT_SMALL, bg=PANEL_BG, activebackground=PANEL_BG, fg="#444444",
        ).pack(side=tk.LEFT)

        # 3g) 底部操作列
        row_actions = tk.Frame(self.drawer_frame, bg=PANEL_BG)
        row_actions.pack(fill=tk.X)

        self.save_btn = tk.Button(
            row_actions, text="儲存回報 (Ctrl+Enter)", font=FONT_UI_BOLD,
            bg="#2563EB", fg="#FFFFFF", activebackground="#1D4ED8", activeforeground="#FFFFFF",
            relief="flat", bd=0, padx=10, pady=3, cursor="hand2",
            command=self._save_report,
        )
        self.save_btn.pack(side=tk.LEFT)

        self.copy_btn = tk.Button(
            row_actions, text="複製摘要", font=FONT_SMALL,
            bg=BTN_BG, fg="#222222", activebackground=BTN_ACTIVE,
            relief="flat", bd=0, padx=7, pady=3, cursor="hand2",
            command=self._copy_summary,
        )
        self.copy_btn.pack(side=tk.LEFT, padx=(6, 0))

        self.open_dir_btn = tk.Button(
            row_actions, text="開資料夾", font=FONT_SMALL,
            bg=BTN_BG, fg="#222222", activebackground=BTN_ACTIVE,
            relief="flat", bd=0, padx=7, pady=3, cursor="hand2",
            command=self._open_feedback_dir,
        )
        self.open_dir_btn.pack(side=tk.LEFT, padx=(6, 0))

        self.count_var = tk.StringVar(value="")
        self.count_lbl = tk.Label(
            row_actions, textvariable=self.count_var, font=FONT_SMALL,
            bg=PANEL_BG, fg="#64748B", anchor="e",
        )
        self.count_lbl.pack(side=tk.RIGHT)

        # 4) 近期已儲存歷史面板（預設收合）
        self.history_sep = tk.Frame(self.border_frame, bg="#D0D0D0", height=1)
        self.history_frame = tk.Frame(self.border_frame, bg="#FFFFFF", padx=8, pady=5)

        # 拖曳與右鍵選單綁定
        for widget in (self.border_frame, self.top_bar, self.drag_lbl, self.mini_status_frame, self.mini_status_lbl):
            widget.bind("<ButtonPress-1>", self._on_drag_start)
            widget.bind("<B1-Motion>", self._on_drag_motion)
            widget.bind("<ButtonPress-3>", self._show_context_menu)

    def _make_icon_btn(self, parent: tk.Widget, text: str, command) -> tk.Button:
        btn = tk.Button(
            parent, text=text, font=("Microsoft JhengHei UI", 9),
            bg=BTN_BG, fg="#333333", activebackground=BTN_ACTIVE,
            relief="flat", bd=0, width=2, pady=1, cursor="hand2",
            command=command,
        )
        btn.pack(side=tk.LEFT, padx=(2, 0))
        return btn

    # -----------------------------------------------------------------------
    # 視窗幾何、置頂與拖曳
    # -----------------------------------------------------------------------
    def _refresh_cached_hwnd(self) -> int:
        try:
            wid = self.window.winfo_id()
            root = user32.GetAncestor(wid, 2)
            self._cached_root_hwnd = int(root if root else wid)
        except Exception:
            self._cached_root_hwnd = 0
        return self._cached_root_hwnd

    def _update_capture_armed(self) -> None:
        """在主執行緒更新純布林狀態，供 Win32 勾子執行緒無鎖安全讀取。"""
        if self.mode != "repro" or not self._window_visible or self._is_closing:
            self._capture_armed = False
            return
        try:
            self._capture_armed = (self.window.focus_get() is self.top_entry)
        except Exception:
            self._capture_armed = False

    def _position_window(self) -> None:
        self.window.update_idletasks()
        sw = self.window.winfo_screenwidth()
        sh = self.window.winfo_screenheight()
        x = self.cfg.get("x")
        y = self.cfg.get("y")
        if not isinstance(x, int) or not isinstance(y, int) or x < -200 or x > sw - 60 or y < 0 or y > sh - 40:
            x = (sw - WINDOW_WIDTH) // 2
            y = max(60, int(sh * 0.14))
        self.window.geometry(f"{WINDOW_WIDTH}x38+{x}+{y}")
        self._resize_to_fit()

    def _resize_to_fit(self) -> None:
        if self._is_closing:
            return
        self.window.update_idletasks()
        req_h = self.border_frame.winfo_reqheight()
        x = self.window.winfo_x()
        y = self.window.winfo_y()
        self.window.geometry(f"{WINDOW_WIDTH}x{max(38, req_h)}+{x}+{y}")

    def _apply_topmost_style(self) -> None:
        self.window.attributes("-topmost", self.pin_on_top)
        hwnd = self._refresh_cached_hwnd()
        if not hwnd:
            return
        try:
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if self.pin_on_top:
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_TOPMOST | WS_EX_TOOLWINDOW)
                user32.SetWindowPos(
                    hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                )
            else:
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, (ex & ~WS_EX_TOPMOST) | WS_EX_TOOLWINDOW)
                user32.SetWindowPos(
                    hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                )
        except Exception:
            pass

    def _force_topmost(self) -> None:
        # 選單開啟或 IME 正在組字／開候選窗時不重排 Z-order，避免蓋住 E-IME 候選窗
        if (
            self._is_closing
            or not self.pin_on_top
            or not self._window_visible
            or self._is_menu_open
            or self._is_ime_composing()
        ):
            return
        hwnd = self._cached_root_hwnd or self._refresh_cached_hwnd()
        if hwnd:
            try:
                user32.SetWindowPos(
                    hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                )
            except Exception:
                pass

    def _ensure_topmost_loop(self) -> None:
        if self._is_closing:
            return
        if self.pin_on_top and self._window_visible:
            self._force_topmost()
        self.window.after(500, self._ensure_topmost_loop)

    def _on_drag_start(self, event) -> None:
        self._drag_x = event.x
        self._drag_y = event.y

    def _on_drag_motion(self, event) -> None:
        x = self.window.winfo_x() - self._drag_x + event.x
        y = self.window.winfo_y() - self._drag_y + event.y
        self.window.geometry(f"+{x}+{y}")
        self.cfg["x"] = x
        self.cfg["y"] = y

    def _on_window_focus_in(self, event=None) -> None:
        self._refresh_cached_hwnd()
        self._update_capture_armed()
        self._force_topmost()

    def _on_window_focus_out(self, event=None) -> None:
        self._capture_armed = False

    def show_window(self) -> None:
        self._window_visible = True
        self.window.deiconify()
        self.window.lift()
        self._apply_topmost_style()
        self.window.focus_force()
        self.top_entry.focus_set()
        self._update_capture_armed()
        self._resize_to_fit()

    def hide_window(self) -> None:
        self._capture_armed = False
        self._window_visible = False
        self._save_window_pos()
        self.window.withdraw()

    def toggle_window(self) -> None:
        if self._window_visible:
            self.hide_window()
        else:
            self.show_window()

    def _save_window_pos(self) -> None:
        try:
            self.cfg["x"] = int(self.window.winfo_x())
            self.cfg["y"] = int(self.window.winfo_y())
            self.cfg["pin_on_top"] = self.pin_on_top
            self.store.save_config(self.cfg)
        except Exception:
            pass

    # -----------------------------------------------------------------------
    # 獨立 Win32 執行緒（WH_KEYBOARD_LL + RegisterHotKey）— 絕不觸碰 Tkinter
    # -----------------------------------------------------------------------
    def _start_win32_input_thread(self) -> None:
        if os.name != "nt":
            return

        def _runner() -> None:
            self._win32_tid = int(kernel32.GetCurrentThreadId())
            hook_handle = None

            def _proc(nCode: int, wParam: int, lParam: int) -> int:
                # 關鍵：純原生數值判斷與純 Win32 呼叫，絕對不碰 Tkinter/Tcl
                if (
                    nCode >= 0
                    and self._capture_armed
                    and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, WM_SYSKEYUP)
                ):
                    hwnd = self._cached_root_hwnd
                    if hwnd and int(user32.GetForegroundWindow()) == hwnd:
                        kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                        vk = int(kb.vkCode)
                        if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                            ctrl = _key_down(VK_CONTROL) or _key_down(VK_LCONTROL) or _key_down(VK_RCONTROL)
                            alt = _key_down(VK_MENU) or _key_down(VK_LMENU) or _key_down(VK_RMENU)
                            shift = _key_down(VK_SHIFT) or _key_down(VK_LSHIFT) or _key_down(VK_RSHIFT)
                            win = _key_down(VK_LWIN) or _key_down(VK_RWIN)
                            self._hook_queue.put_nowait(("down", vk, ctrl, alt, shift, win))
                        else:
                            self._hook_queue.put_nowait(("up", vk, False, False, False, False))
                return user32.CallNextHookEx(hook_handle, nCode, wParam, lParam)

            # 在本執行緒內保持強參考直到 Unhook 完成
            hook_proc = LowLevelKeyboardProc(_proc)
            hook_handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, hook_proc, None, 0)
            hotkey_ok = bool(
                user32.RegisterHotKey(None, HOTKEY_ID_TOGGLE, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("E"))
            )
            self._win32_ready.set()

            msg = wintypes.MSG()
            try:
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID_TOGGLE:
                        self._ui_cmd_queue.put_nowait("toggle_window")
            except Exception as exc:
                self._log_exception("win32_input_thread", exc)
            finally:
                if hotkey_ok:
                    user32.UnregisterHotKey(None, HOTKEY_ID_TOGGLE)
                if hook_handle:
                    user32.UnhookWindowsHookEx(hook_handle)

        self._win32_thread = threading.Thread(target=_runner, name="eime-win32-input", daemon=True)
        self._win32_thread.start()
        self._win32_ready.wait(timeout=1.5)

    # -----------------------------------------------------------------------
    # 單一常駐乾淨引擎工作執行緒（絕不逐鍵開執行緒、絕不跨執行緒叫 Tk）
    # -----------------------------------------------------------------------
    def _start_decode_worker(self) -> None:
        def _worker() -> None:
            while True:
                item = self._decode_req_queue.get()
                if item is None:
                    return
                seq, keys = item
                # 批次丟棄過期請求，只解碼最新一筆
                while True:
                    try:
                        newer = self._decode_req_queue.get_nowait()
                        if newer is None:
                            return
                        seq, keys = newer
                    except queue.Empty:
                        break
                try:
                    res = self.decoder.decode(keys)
                except Exception as exc:
                    res = CleanDecodeResult(ok=False, error=str(exc))
                self._decode_res_queue.put_nowait((seq, res))

        self._decode_thread = threading.Thread(target=_worker, name="eime-clean-decoder", daemon=True)
        self._decode_thread.start()

    # -----------------------------------------------------------------------
    # 主執行緒統一事件輪詢（所有跨執行緒結果在此安全落地）
    # -----------------------------------------------------------------------
    def _poll_queues(self) -> None:
        if self._is_closing:
            return
        try:
            # 1) 消費熱鍵／系統匣指令
            while True:
                try:
                    cmd = self._ui_cmd_queue.get_nowait()
                except queue.Empty:
                    break
                if cmd == "toggle_window":
                    self.toggle_window()
                elif cmd == "toggle_pin":
                    self._toggle_pin()
                elif cmd == "open_dir":
                    self._open_feedback_dir()
                elif cmd == "quit":
                    self.quit_app()
                    return

            # 2) 消費焦點鍵盤捕獲事件
            changed = False
            while True:
                try:
                    kind, vk, ctrl, alt, shift, win = self._hook_queue.get_nowait()
                except queue.Empty:
                    break
                if kind == "down":
                    if self.capture.handle_key_down(vk, ctrl=ctrl, alt=alt, shift=shift, win=win):
                        changed = True
                else:
                    self.capture.handle_key_up(vk)

            if changed:
                self._sync_keys_from_capture()

            # 3) 消費乾淨引擎解碼結果
            while True:
                try:
                    seq, res = self._decode_res_queue.get_nowait()
                except queue.Empty:
                    break
                self._apply_clean_result(seq, res)
        except Exception as exc:
            self._log_exception("poll_queues", exc)

        if not self._is_closing:
            self.window.after(30, self._poll_queues)

    # -----------------------------------------------------------------------
    # IME 組字偵測（避免組字中按 Enter/Esc 誤觸送出）
    # -----------------------------------------------------------------------
    def _is_ime_composing(self, widget: Optional[tk.Widget] = None) -> bool:
        try:
            target = widget or self.window.focus_get()
        except Exception:
            target = None
        if not target:
            return False
        try:
            hwnd = target.winfo_id()
            if not hwnd:
                return False
            himc = imm32.ImmGetContext(hwnd)
            if not himc:
                return False
            try:
                if imm32.ImmGetCompositionStringW(himc, 0x0008, None, 0) > 0:
                    return True
                if imm32.ImmGetCandidateListW(himc, 0, None, 0) > 0:
                    return True
            finally:
                imm32.ImmReleaseContext(hwnd, himc)
        except Exception:
            pass
        return False

    # -----------------------------------------------------------------------
    # 模式切換、Placeholder 與即時預覽
    # -----------------------------------------------------------------------
    def _placeholder_text(self) -> str:
        if self.mode == "repro":
            return "直接用 E-IME 重打一次復現錯字，按 Enter 展開核對…"
        return "切英文照注音順序打大千鍵序（如 53g4ek4），按 Enter 填正確字…"

    def _set_placeholder(self, active: bool) -> None:
        if active:
            self._placeholder_active = True
            self.top_var.set(self._placeholder_text())
            self.top_entry.configure(fg="#888888")
        else:
            if self._placeholder_active:
                self._placeholder_active = False
                self.top_var.set("")
            self.top_entry.configure(fg="#111111")

    def _get_top_text(self) -> str:
        if self._placeholder_active:
            return ""
        return self.top_var.get()

    def _on_top_focus_in(self, event=None) -> None:
        if self._placeholder_active:
            self._set_placeholder(False)
        self._refresh_cached_hwnd()
        self._update_capture_armed()

    def _on_top_focus_out(self, event=None) -> None:
        self._capture_armed = False
        if not self._get_top_text():
            self._set_placeholder(True)

    def _toggle_mode(self) -> None:
        if self.mode == "repro":
            self.mode = "manual"
            self.mode_btn.configure(text="補錄", bg="#FEF3C7", fg="#B45309", activebackground="#FDE68A")
            self.learned_var.set(True)
        else:
            self.mode = "repro"
            self.mode_btn.configure(text="復現", bg="#DCEEFF", fg="#1D4ED8", activebackground="#C7E2FF")
            self.learned_var.set(False)
        self._reset_session(keep_mode=True)

    def _on_top_entry_changed(self, *_args) -> None:
        if self._placeholder_active:
            return
        text = self.top_var.get()
        if self.mode == "repro":
            self.actual_var.set(text)
            self._update_clean_comparison_style()
        else:
            self.capture.set_keys_manually(text)
            self._sync_keys_from_capture()

    def _on_keys_entry_changed(self, *_args) -> None:
        if self._suppress_key_trace:
            return
        raw = self.keys_var.get()
        self.capture.set_keys_manually(raw)
        self._refresh_zhuyin_and_clean_preview()

    def _sync_keys_from_capture(self) -> None:
        self._suppress_key_trace = True
        try:
            self.keys_var.set(self.capture.daqian_keys)
        finally:
            self._suppress_key_trace = False
        self._refresh_zhuyin_and_clean_preview()

    def _refresh_zhuyin_and_clean_preview(self) -> None:
        keys = self.capture.daqian_keys
        zhuyin = format_zhuyin_display(keys)
        if zhuyin:
            self.zhuyin_var.set(zhuyin)
            if not self.is_drawer_open:
                self.mini_status_var.set(f"讀音：{zhuyin}   |   鍵序：{keys}")
                if not self.mini_status_frame.winfo_ismapped():
                    self.mini_status_frame.pack(fill=tk.X, after=self.top_bar)
                    self._resize_to_fit()
        else:
            self.zhuyin_var.set("（尚未捕獲按鍵）")
            self.mini_status_var.set("")
            if self.mini_status_frame.winfo_ismapped():
                self.mini_status_frame.pack_forget()
                self._resize_to_fit()

        self._schedule_clean_decode(keys)

    def _schedule_clean_decode(self, keys: str) -> None:
        if self._decode_after_id is not None:
            try:
                self.window.after_cancel(self._decode_after_id)
            except Exception:
                pass
            self._decode_after_id = None

        self._decode_seq += 1
        seq = self._decode_seq
        if not keys.strip():
            self._latest_clean_result = CleanDecodeResult(ok=True)
            self.clean_var.set("—")
            self.clean_lbl.configure(bg="#F1F5F9", fg="#334155")
            return

        # 60ms 去抖動，連續快打不堆積解碼請求
        self._decode_after_id = self.window.after(
            60, lambda s=seq, k=keys: self._enqueue_clean_decode(s, k)
        )

    def _enqueue_clean_decode(self, seq: int, keys: str) -> None:
        self._decode_after_id = None
        if seq != self._decode_seq or self._is_closing:
            return
        self._decode_req_queue.put_nowait((seq, keys))

    def _apply_clean_result(self, seq: int, res: CleanDecodeResult) -> None:
        if seq != self._decode_seq or self._is_closing:
            return
        self._latest_clean_result = res
        if not res.ok:
            self.clean_var.set(f"（無法啟動乾淨引擎：{res.error}）")
            self.clean_lbl.configure(bg="#FEF2F2", fg="#991B1B")
            return
        out_text = res.text or res.preview or "—"
        if res.syllables:
            self.zhuyin_var.set(res.syllables)
            if not self.is_drawer_open and self.mini_status_frame.winfo_ismapped():
                self.mini_status_var.set(f"讀音：{res.syllables}  |  乾淨版：{out_text}")
        self.clean_var.set(f"{out_text}  ({res.elapsed_us} µs)")
        self._update_clean_comparison_style()

    def _update_clean_comparison_style(self) -> None:
        res = self._latest_clean_result
        if not res.ok or not res.text:
            return
        actual = self.actual_var.get().strip()
        if actual and actual != res.text:
            self.clean_var.set(f"{res.text}  ⚠ 與實際不同（疑似個人學習影響）")
            self.clean_lbl.configure(bg="#FEF3C7", fg="#92400E")
        else:
            self.clean_var.set(f"{res.text}  ({res.elapsed_us} µs)")
            self.clean_lbl.configure(bg="#ECFDF5", fg="#166534")

    # -----------------------------------------------------------------------
    # 展開抽屜、送出與歷史紀錄
    # -----------------------------------------------------------------------
    def _on_top_return(self, event=None):
        if self._is_ime_composing(self.top_entry):
            return None
        if not self.is_drawer_open:
            self._open_drawer()
        actual = self.actual_var.get().strip()
        if self.mode == "repro" and actual and not self.expected_var.get().strip():
            self.expected_var.set(actual)
        self.expected_entry.focus_set()
        self.expected_entry.icursor(tk.END)
        self._update_capture_armed()
        return "break"

    def _on_expected_return(self, event=None):
        if self._is_ime_composing(self.expected_entry):
            return None
        self._save_report()
        return "break"

    def _open_drawer(self) -> None:
        if self.is_drawer_open:
            return
        self.is_drawer_open = True
        self.expand_btn.configure(text="▴")
        if self.mini_status_frame.winfo_ismapped():
            self.mini_status_frame.pack_forget()
        self.drawer_sep.pack(fill=tk.X, after=self.top_bar)
        self.drawer_frame.pack(fill=tk.X, after=self.drawer_sep)
        self._resize_to_fit()

    def _close_drawer(self) -> None:
        if not self.is_drawer_open:
            return
        self.is_drawer_open = False
        self.expand_btn.configure(text="▾")
        self.drawer_frame.pack_forget()
        self.drawer_sep.pack_forget()
        if self.capture.daqian_keys:
            self.mini_status_frame.pack(fill=tk.X, after=self.top_bar)
        self._resize_to_fit()

    def _toggle_drawer(self) -> None:
        if self.is_drawer_open:
            self._close_drawer()
        else:
            actual = self.actual_var.get().strip()
            if self.mode == "repro" and actual and not self.expected_var.get().strip():
                self.expected_var.set(actual)
            self._open_drawer()

    def _toggle_history(self) -> None:
        if self.is_history_open:
            self.is_history_open = False
            self.history_frame.pack_forget()
            self.history_sep.pack_forget()
            self._resize_to_fit()
            return
        self.is_history_open = True
        self._render_history_list()
        self.history_sep.pack(fill=tk.X)
        self.history_frame.pack(fill=tk.X)
        self._resize_to_fit()

    def _render_history_list(self) -> None:
        for child in self.history_frame.winfo_children():
            child.destroy()
        cases = self.store.load_all()
        if not cases:
            tk.Label(
                self.history_frame, text="目前尚無回報紀錄",
                font=FONT_SMALL, bg="#FFFFFF", fg="#888888", anchor="w",
            ).pack(fill=tk.X)
            return
        recent = list(reversed(cases[-6:]))
        for item in recent:
            row = tk.Frame(self.history_frame, bg="#FFFFFF")
            row.pack(fill=tk.X, pady=1)
            tag = "補" if item.mode == "manual" else "復"
            summary = f"[{item.id}/{tag}] {item.actual_text or item.clean_engine_text or '?'} → {item.expected_text}  ({item.zhuyin})"
            if len(summary) > 58:
                summary = summary[:57] + "…"
            tk.Label(
                row, text=summary, font=FONT_SMALL, bg="#FFFFFF", fg="#1E293B", anchor="w",
            ).pack(side=tk.LEFT, fill=tk.X, expand=True)

    def _reset_session(self, keep_mode: bool = True) -> None:
        self.capture.clear()
        self._latest_clean_result = CleanDecodeResult(ok=True)
        self._suppress_key_trace = True
        try:
            self.keys_var.set("")
        finally:
            self._suppress_key_trace = False
        self.actual_var.set("")
        self.expected_var.set("")
        self.note_var.set("")
        self.zhuyin_var.set("（尚未捕獲按鍵）")
        self.clean_var.set("—")
        self.clean_lbl.configure(bg="#F1F5F9", fg="#334155")
        if not keep_mode:
            self.mode = "repro"
        self.learned_var.set(self.mode == "manual")
        self.tone_var.set(False)
        self.mini_status_var.set("")
        if self.mini_status_frame.winfo_ismapped():
            self.mini_status_frame.pack_forget()
        self._set_placeholder(False)
        self.top_var.set("")
        self.top_entry.focus_set()
        self._update_capture_armed()
        self._resize_to_fit()

    def _save_report(self) -> None:
        keys = self.keys_var.get().strip() or self.capture.daqian_keys
        actual = self.actual_var.get().strip()
        expected = self.expected_var.get().strip()
        if not expected:
            self._open_drawer()
            self.expected_entry.focus_set()
            self.count_var.set("請填寫「應為」正確文字")
            return
        if not keys and not actual:
            self.count_var.set("請先輸入鍵序或復現文字")
            return

        zhuyin = self._latest_clean_result.syllables or format_zhuyin_display(keys)
        case = self.store.append(
            mode=self.mode,
            daqian_keys=keys,
            zhuyin=zhuyin,
            actual_text=actual,
            expected_text=expected,
            clean_engine_text=self._latest_clean_result.text,
            learned_unreproducible=bool(self.learned_var.get()),
            tone_habit_4th_ge=bool(self.tone_var.get()),
            had_manual_selection=self.capture.had_manual_selection,
            note=self.note_var.get(),
            raw_key_events=self.capture.raw_events,
        )
        self._flash_saved(case)
        self._reset_session(keep_mode=True)
        if self.is_history_open:
            self._render_history_list()
            self._resize_to_fit()

    def _flash_saved(self, case: FeedbackCase) -> None:
        total = len(self.store.load_all())
        self.count_var.set(f"✓ 已存 {case.id}（累計 {total} 筆）")
        self.mini_status_var.set(f"✓ 已儲存 {case.id}：{case.expected_text}（{case.zhuyin}）")
        if not self.is_drawer_open:
            self.mini_status_frame.pack(fill=tk.X, after=self.top_bar)
            self._resize_to_fit()

    def _copy_summary(self) -> None:
        keys = self.keys_var.get().strip() or self.capture.daqian_keys
        zhuyin = self._latest_clean_result.syllables or format_zhuyin_display(keys)
        actual = self.actual_var.get().strip()
        expected = self.expected_var.get().strip()
        clean_txt = self._latest_clean_result.text
        lines = [
            "E-IME 回報",
            f"- 實際輸出：{actual or '（未填）'}",
            f"- 預期正確：{expected or '（未填）'}",
            f"- 讀音／大千鍵序：{zhuyin or '（無）'} (`{keys}`)",
        ]
        if clean_txt:
            lines.append(f"- 乾淨引擎結果：{clean_txt}")
        if self.learned_var.get():
            lines.append("- 狀態：已被個人學習覆蓋（現場無法復現）")
        note = self.note_var.get().strip()
        if note:
            lines.append(f"- 備註：{note}")
        text = "\n".join(lines)
        self.window.clipboard_clear()
        self.window.clipboard_append(text)
        self.count_var.set("✓ 已複製回報摘要")

    def _refresh_count_badge(self) -> None:
        total = len(self.store.load_all())
        self.count_var.set(f"已累計 {total} 筆")

    def _open_feedback_dir(self) -> None:
        self.store.ensure_dir()
        try:
            if os.name == "nt":
                os.startfile(str(self.store.base_dir))
            else:
                subprocess.Popen(["xdg-open", str(self.store.base_dir)])
        except Exception as exc:
            messagebox.showerror("開啟資料夾失敗", str(exc), parent=self.window)

    def _on_escape(self, event=None):
        if self._is_ime_composing():
            return None
        if self.is_history_open:
            self._toggle_history()
            return "break"
        if self.is_drawer_open:
            self._close_drawer()
            return "break"
        self.hide_window()
        return "break"

    # -----------------------------------------------------------------------
    # 右鍵選單與系統匣（所有動作經由 _ui_cmd_queue 回到主執行緒）
    # -----------------------------------------------------------------------
    def _show_context_menu(self, event) -> None:
        self._is_menu_open = True
        menu = tk.Menu(self.window, tearoff=0, font=FONT_UI)
        menu.add_command(
            label=("✓ 置頂顯示" if self.pin_on_top else "  置頂顯示"),
            command=self._toggle_pin,
        )
        menu.add_command(label="切換復現／補錄模式", command=self._toggle_mode)
        menu.add_command(label="開啟私有回報資料夾", command=self._open_feedback_dir)
        menu.add_separator()
        menu.add_command(label="隱藏至系統匣 (Esc)", command=self.hide_window)
        menu.add_command(label="結束回報條", command=self.quit_app)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._is_menu_open = False
            menu.grab_release()

    def _toggle_pin(self) -> None:
        self.pin_on_top = not self.pin_on_top
        self._apply_topmost_style()
        self._save_window_pos()

    def _create_tray_image(self) -> Image.Image:
        img = Image.new("RGBA", (64, 64), (37, 99, 235, 255))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle(
            [2, 2, 61, 61], radius=12,
            fill=(37, 99, 235, 255), outline=(255, 255, 255, 220), width=2,
        )
        try:
            font = ImageFont.truetype("segoeui.ttf", 36)
        except Exception:
            font = ImageFont.load_default()
        draw.text((20, 10), "E", fill=(255, 255, 255, 255), font=font)
        return img

    def _setup_tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem(
                "顯示／隱藏 (Ctrl+Alt+E)",
                lambda icon, item: self._ui_cmd_queue.put_nowait("toggle_window"),
                default=True,
            ),
            pystray.MenuItem(
                "置頂顯示",
                lambda icon, item: self._ui_cmd_queue.put_nowait("toggle_pin"),
                checked=lambda item: self.pin_on_top,
            ),
            pystray.MenuItem(
                "開啟回報資料夾",
                lambda icon, item: self._ui_cmd_queue.put_nowait("open_dir"),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "結束",
                lambda icon, item: self._ui_cmd_queue.put_nowait("quit"),
            ),
        )
        self._tray_icon = pystray.Icon(
            "eime_feedback_reporter",
            self._create_tray_image(),
            "E-IME 選字回報條 (Ctrl+Alt+E)",
            menu,
        )
        threading.Thread(target=self._tray_icon.run, name="eime-tray", daemon=True).start()

    def _cleanup_resources(self) -> None:
        self._capture_armed = False
        self._is_closing = True
        if self._win32_tid:
            try:
                user32.PostThreadMessageW(self._win32_tid, WM_QUIT, 0, 0)
            except Exception:
                pass
            if self._win32_thread and self._win32_thread.is_alive():
                self._win32_thread.join(timeout=1.0)
            self._win32_tid = None
        try:
            self._decode_req_queue.put_nowait(None)
        except Exception:
            pass
        self.decoder.close()
        if self._fault_file is not None:
            try:
                faulthandler.disable()
                self._fault_file.close()
            except Exception:
                pass
            self._fault_file = None

    def quit_app(self) -> None:
        if self._is_closing:
            return
        self._save_window_pos()
        self._cleanup_resources()
        if self._tray_icon:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        try:
            self.window.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.window.mainloop()


def main() -> int:
    app = FeedbackReporterApp()
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
