"""
E-IME 懸浮回報條自動化測試套件。
覆蓋：
1. 大千鍵位轉注音讀音（含四聲 ㄍㄜˋ、輕聲 ㄍㄜ˙、一聲空白、未結音殘留）。
2. KeyCaptureSession（正常打字、Backspace、Ctrl/Alt 快捷鍵過濾、↓+數字候選選字過濾、純 Shift 切換追蹤）。
3. CleanEngineClient 與真實編譯的 eime_cli.exe --decode-stdin 端對端驗證（純淨 core_dict.txt）。
4. FeedbackStore 私有目錄隔離寫入 JSONL 與 5 欄 TSV（使用暫存目錄，絕不碰真實 %LOCALAPPDATA%）。
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clean_decoder import CleanEngineClient, find_eime_cli
from daqian import (
    KeyCaptureSession,
    VK_BACK,
    VK_DOWN,
    VK_LSHIFT,
    VK_RETURN,
    daqian_to_zhuyin,
    format_zhuyin_display,
)
from storage import FeedbackStore


class TestDaqianAndCapture(unittest.TestCase):
    def test_daqian_to_zhuyin_fourth_and_neutral_tones(self) -> None:
        syls, pending = daqian_to_zhuyin("53g4ek4")
        self.assertEqual(syls, ["ㄓˇ", "ㄕˋ", "ㄍㄜˋ"])
        self.assertEqual(pending, "")

        syls_neutral, pending_neutral = daqian_to_zhuyin("53g4ek7")
        self.assertEqual(syls_neutral, ["ㄓˇ", "ㄕˋ", "ㄍㄜ˙"])
        self.assertEqual(pending_neutral, "")

        # 一聲（空白結音）＋ 殘留未結音
        self.assertEqual(format_zhuyin_display("rup wu0 5"), "ㄐㄧㄣ ㄊㄧㄢ [ㄓ]")

    def test_capture_session_filters_shortcuts_and_candidate_digits(self) -> None:
        cap = KeyCaptureSession()
        # 輸入「只是個」5 3 g 4 e k 4
        for ch in "53g4ek4":
            self.assertTrue(cap.handle_key_down(ord(ch.upper())))
        self.assertEqual(cap.daqian_keys, "53g4ek4")
        self.assertEqual(cap.zhuyin_display, "ㄓˇ ㄕˋ ㄍㄜˋ")

        # Ctrl+C 不得混入
        self.assertFalse(cap.handle_key_down(ord("C"), ctrl=True))
        self.assertEqual(cap.daqian_keys, "53g4ek4")

        # 按 ↓ 開候選再按 2 選字，不得把 '2'（ㄉ）混入大千鍵序
        self.assertFalse(cap.handle_key_down(VK_DOWN))
        self.assertFalse(cap.handle_key_down(ord("2")))
        self.assertTrue(cap.had_manual_selection)
        self.assertEqual(cap.daqian_keys, "53g4ek4")

        # Backspace 正確刪去最後一鍵
        self.assertTrue(cap.handle_key_down(VK_BACK))
        self.assertEqual(cap.daqian_keys, "53g4ek")
        self.assertEqual(cap.zhuyin_display, "ㄓˇ ㄕˋ [ㄍㄜ]")

        # 純按 Shift 記錄中英切換但不汙染鍵序
        self.assertFalse(cap.handle_key_down(VK_LSHIFT))
        cap.handle_key_up(VK_LSHIFT)
        self.assertIn("SHIFT_TOGGLE", cap.raw_events)
        self.assertFalse(cap.handle_key_down(VK_RETURN))


class TestCleanEngineClient(unittest.TestCase):
    def test_real_eime_cli_clean_decode(self) -> None:
        cli = find_eime_cli()
        self.assertIsNotNone(cli, "應找得到已編譯的 eime_cli.exe")
        client = CleanEngineClient(cli_path=cli)
        try:
            # 驗證乾淨詞庫解碼 ISSUE-008 句子與 ISSUE-006（乾淨詞庫目前會出「以讀」）
            r1 = client.decode("53g4ek4")
            self.assertTrue(r1.ok, r1.error)
            self.assertEqual(r1.text, "只是個")
            self.assertEqual(r1.syllables, "ㄓˇ ㄕˋ ㄍㄜˋ")

            r2 = client.decode("u32j6")
            self.assertTrue(r2.ok, r2.error)
            self.assertEqual(r2.syllables, "ㄧˇ ㄉㄨˊ")
            self.assertTrue(len(r2.text) > 0)

            r3 = client.decode("5k4ek4vu;4aj4")
            self.assertTrue(r3.ok, r3.error)
            self.assertEqual(r3.text, "這個項目")
            self.assertEqual(r3.syllables, "ㄓㄜˋ ㄍㄜˋ ㄒㄧㄤˋ ㄇㄨˋ")
        finally:
            client.close()


class TestFeedbackStorage(unittest.TestCase):
    def test_append_writes_jsonl_and_compatible_tsv(self) -> None:
        with tempfile.TemporaryDirectory(prefix="eime_fb_test_") as tmp:
            store = FeedbackStore(Path(tmp))
            c1 = store.append(
                mode="manual",
                daqian_keys="53g4ek4",
                zhuyin="ㄓˇ ㄕˋ ㄍㄜˋ",
                actual_text="指示個",
                expected_text="只是個",
                clean_engine_text="只是個",
                learned_unreproducible=True,
                tone_habit_4th_ge=True,
                note="個打四聲",
                raw_key_events=["5", "3", "g", "4", "e", "k", "4"],
            )
            self.assertEqual(c1.id, "FB-001")

            c2 = store.append(
                mode="repro",
                daqian_keys="u32j6",
                zhuyin="ㄧˇ ㄉㄨˊ",
                actual_text="以讀",
                expected_text="已讀",
                clean_engine_text="以讀",
            )
            self.assertEqual(c2.id, "FB-002")

            loaded = store.load_all()
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0].daqian_keys, "53g4ek4")
            self.assertTrue(loaded[0].learned_unreproducible)

            # 驗證 JSONL 合法性
            lines = store.jsonl_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])["id"], "FB-001")

            # 驗證 TSV 5 欄格式與 regression_sentences.tsv 相容
            tsv_lines = [
                ln for ln in store.tsv_path.read_text(encoding="utf-8").splitlines()
                if ln and not ln.startswith("#")
            ]
            self.assertEqual(len(tsv_lines), 2)
            cols = tsv_lines[0].split("\t")
            self.assertEqual(len(cols), 5)
            self.assertEqual(cols[0], "FB-001")
            self.assertEqual(cols[1], "53g4ek4")
            self.assertEqual(cols[2], "只是個")
            self.assertEqual(cols[3], "feedback-learned")


class TestReporterAppStability(unittest.TestCase):
    def test_rapid_key_queue_and_clean_decode_no_crash(self) -> None:
        import time
        import app as reporter_app

        with tempfile.TemporaryDirectory(prefix="eime_gui_stress_") as tmp:
            store = FeedbackStore(Path(tmp))
            ui = reporter_app.FeedbackReporterApp(store=store, enable_system_hooks=True)
            try:
                self.assertIsNotNone(ui._win32_thread)
                self.assertTrue(ui._win32_thread.is_alive())
                self.assertTrue(ui._cached_root_hwnd > 0)

                # 模擬連續快速湧入長句按鍵事件（這可是個巨大的改動）與多次解碼請求，驗證零卡死
                from daqian import VK_TO_DAQIAN
                char_to_vk = {v: k for k, v in VK_TO_DAQIAN.items()}
                ui._set_placeholder(False)
                sample = "5k4dk3g4ek4rm42842k7e932j/4"
                for ch in sample:
                    vk = char_to_vk[ch]
                    ui._hook_queue.put_nowait(("down", vk, False, False, False, False))
                    ui._hook_queue.put_nowait(("up", vk, False, False, False, False))

                # 讓主迴圈跑完去抖動與背景解碼
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    ui.window.update()
                    if ui._latest_clean_result.text and len(ui.capture.daqian_keys) == len(sample):
                        break
                    time.sleep(0.02)

                self.assertEqual(ui.capture.daqian_keys, sample)
                self.assertTrue(ui._latest_clean_result.ok)
                self.assertEqual(ui._latest_clean_result.text, "這可是個巨大的改動")

                # 驗證展開抽屜、填入預期文字並儲存
                ui._open_drawer()
                ui.expected_var.set("只是個")
                ui._save_report()
                self.assertEqual(len(store.load_all()), 1)

                # 驗證跨執行緒 UI 指令佇列（模擬熱鍵與系統匣操作）
                ui._ui_cmd_queue.put_nowait("toggle_pin")
                ui._ui_cmd_queue.put_nowait("toggle_pin")
                for _ in range(5):
                    ui.window.update()
                    time.sleep(0.02)
            finally:
                ui.quit_app()

            err_log = Path(tmp) / "reporter_error.log"
            if err_log.is_file():
                self.assertEqual(err_log.read_text(encoding="utf-8").strip(), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
