"""
背景乾淨引擎解碼客戶端：透過持久子行程呼叫 eime_cli.exe --decode-stdin，
僅載入 core_dict.txt（完全不碰個人學習日誌與私人詞庫），單次查詢 < 2ms。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class CleanDecodeResult:
    ok: bool
    text: str = ""
    preview: str = ""
    syllables: str = ""
    elapsed_us: int = 0
    error: str = ""


def default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def find_eime_cli(repo_root: Optional[Path] = None) -> Optional[Path]:
    root = repo_root or default_repo_root()
    candidates = [
        root / "build" / "mingw-dev" / "eime_cli.exe",
        root / "build" / "msvc-dev" / "Release" / "eime_cli.exe",
        root / "build" / "msvc-dev" / "Debug" / "eime_cli.exe",
        root / "build" / "mingw-release" / "eime_cli.exe",
        root / "build" / "msvc-release" / "Release" / "eime_cli.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


class CleanEngineClient:
    """線程安全的常駐乾淨引擎解碼器。"""

    def __init__(
        self,
        cli_path: Optional[Path] = None,
        dict_path: Optional[Path] = None,
        repo_root: Optional[Path] = None,
    ) -> None:
        self._repo_root = repo_root or default_repo_root()
        self._cli_path = cli_path or find_eime_cli(self._repo_root)
        self._dict_path = dict_path or (self._repo_root / "data" / "core_dict.txt")
        self._proc: Optional[subprocess.Popen[str]] = None
        self._lock = threading.Lock()
        self._last_error: str = ""

    @property
    def available(self) -> bool:
        return bool(self._cli_path and self._cli_path.is_file() and self._dict_path.is_file())

    def _ensure_started(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._close_unlocked()
        if not self._cli_path or not self._cli_path.is_file():
            self._last_error = "找不到 eime_cli.exe（請先建置 mingw-dev）"
            return False
        if not self._dict_path.is_file():
            self._last_error = f"找不到詞庫：{self._dict_path}"
            return False

        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        try:
            # MinGW argv 使用系統 ANSI 編碼；若詞庫位於倉庫內，改傳純 ASCII 相對路徑避免中文路徑亂碼
            try:
                dict_arg = str(self._dict_path.resolve().relative_to(self._repo_root.resolve())).replace("\\", "/")
            except ValueError:
                dict_arg = str(self._dict_path)

            proc = subprocess.Popen(
                [str(self._cli_path), "--decode-stdin", dict_arg],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(self._repo_root),
                creationflags=creationflags,
            )
            assert proc.stdout is not None
            ready_ok = False
            last_line = ""
            for _ in range(32):
                line = proc.stdout.readline()
                if not line:
                    break
                last_line = line.strip()
                if last_line == "READY":
                    ready_ok = True
                    break
            if not ready_ok:
                proc.kill()
                err = ""
                if proc.stderr is not None:
                    try:
                        err = proc.stderr.read().strip()
                    except Exception:
                        pass
                self._last_error = err or f"引擎初始化異常（收到: {last_line!r}）"
                return False
            self._proc = proc
            self._last_error = ""
            return True
        except Exception as exc:
            self._last_error = str(exc)
            return False

    def decode(self, daqian_keys: str) -> CleanDecodeResult:
        cleaned = daqian_keys.replace("\r", "").replace("\n", "")
        if not cleaned.strip():
            return CleanDecodeResult(ok=True, text="", preview="", syllables="")

        with self._lock:
            if not self._ensure_started():
                return CleanDecodeResult(ok=False, error=self._last_error)
            assert self._proc is not None
            assert self._proc.stdin is not None
            assert self._proc.stdout is not None
            try:
                self._proc.stdin.write(cleaned + "\n")
                self._proc.stdin.flush()
                line = self._proc.stdout.readline()
                if not line:
                    self._close_unlocked()
                    return CleanDecodeResult(ok=False, error="乾淨引擎子行程意外中止")
                payload = json.loads(line)
                return CleanDecodeResult(
                    ok=bool(payload.get("ok", False)),
                    text=str(payload.get("text", "")),
                    preview=str(payload.get("preview", "")),
                    syllables=str(payload.get("syllables", "")),
                    elapsed_us=int(payload.get("elapsed_us", 0)),
                )
            except Exception as exc:
                self._close_unlocked()
                return CleanDecodeResult(ok=False, error=str(exc))

    def _close_unlocked(self) -> None:
        if self._proc is not None:
            for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()
