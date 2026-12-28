"""
私有回饋儲存模組：將使用者的選字回報安全存放在本機 %LOCALAPPDATA%\\E-IME\\feedback\\，
絕不寫入公開 Git 倉庫。
同步輸出：
  1. feedback_cases.jsonl  — 完整結構化紀錄（含原始鍵序、實際輸出、乾淨引擎比對、備註）
  2. feedback_corpus.tsv   — 直接相容 tests/corpus/regression_sentences.tsv 的 5 欄格式
"""

from __future__ import annotations

import datetime
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional


TSV_HEADER = (
    "# E-IME Local User Feedback Corpus (Private - do not commit to public repo)\n"
    "# Format: id\\tdaqian_keys\\texpected\\tcategory\\tnote\n"
)


def default_feedback_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "E-IME" / "feedback"
    return Path.home() / ".eime_feedback"


def _sanitize_tsv_field(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


@dataclass
class FeedbackCase:
    id: str
    created_at: str
    mode: str  # "repro" | "manual"
    daqian_keys: str
    zhuyin: str
    actual_text: str
    expected_text: str
    clean_engine_text: str = ""
    learned_unreproducible: bool = False
    tone_habit_4th_ge: bool = False
    had_manual_selection: bool = False
    note: str = ""
    raw_key_events: List[str] = field(default_factory=list)

    def to_tsv_row(self) -> str:
        category = "feedback-learned" if self.learned_unreproducible else "feedback"
        note_parts = []
        if self.actual_text and self.actual_text != self.expected_text:
            note_parts.append(f"實際:{self.actual_text}")
        if self.clean_engine_text and self.clean_engine_text != self.expected_text:
            note_parts.append(f"乾淨引擎:{self.clean_engine_text}")
        if self.learned_unreproducible:
            note_parts.append("已被學習無法現場復現")
        if self.tone_habit_4th_ge:
            note_parts.append("四聲/讀音習慣")
        if self.note:
            note_parts.append(self.note)
        merged_note = "；".join(note_parts) if note_parts else "使用者回報"
        return "\t".join([
            _sanitize_tsv_field(self.id),
            self.daqian_keys.replace("\t", "").replace("\r", "").replace("\n", ""),
            _sanitize_tsv_field(self.expected_text),
            category,
            _sanitize_tsv_field(merged_note),
        ])


class FeedbackStore:
    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else default_feedback_dir()
        self.jsonl_path = self.base_dir / "feedback_cases.jsonl"
        self.tsv_path = self.base_dir / "feedback_corpus.tsv"
        self.config_path = self.base_dir / "reporter_config.json"

    def ensure_dir(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def load_all(self) -> List[FeedbackCase]:
        if not self.jsonl_path.is_file():
            return []
        cases: List[FeedbackCase] = []
        with self.jsonl_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                    cases.append(FeedbackCase(
                        id=str(raw.get("id", "")),
                        created_at=str(raw.get("created_at", "")),
                        mode=str(raw.get("mode", "repro")),
                        daqian_keys=str(raw.get("daqian_keys", "")),
                        zhuyin=str(raw.get("zhuyin", "")),
                        actual_text=str(raw.get("actual_text", "")),
                        expected_text=str(raw.get("expected_text", "")),
                        clean_engine_text=str(raw.get("clean_engine_text", "")),
                        learned_unreproducible=bool(raw.get("learned_unreproducible", False)),
                        tone_habit_4th_ge=bool(raw.get("tone_habit_4th_ge", False)),
                        had_manual_selection=bool(raw.get("had_manual_selection", False)),
                        note=str(raw.get("note", "")),
                        raw_key_events=list(raw.get("raw_key_events", [])),
                    ))
                except Exception:
                    continue
        return cases

    def next_id(self) -> str:
        existing = self.load_all()
        max_num = 0
        for item in existing:
            if item.id.startswith("FB-"):
                try:
                    max_num = max(max_num, int(item.id[3:]))
                except ValueError:
                    pass
        return f"FB-{max_num + 1:03d}"

    def append(
        self,
        *,
        mode: str,
        daqian_keys: str,
        zhuyin: str,
        actual_text: str,
        expected_text: str,
        clean_engine_text: str = "",
        learned_unreproducible: bool = False,
        tone_habit_4th_ge: bool = False,
        had_manual_selection: bool = False,
        note: str = "",
        raw_key_events: Optional[List[str]] = None,
    ) -> FeedbackCase:
        self.ensure_dir()
        case = FeedbackCase(
            id=self.next_id(),
            created_at=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            mode=mode,
            daqian_keys=daqian_keys,
            zhuyin=zhuyin,
            actual_text=actual_text.strip(),
            expected_text=expected_text.strip(),
            clean_engine_text=clean_engine_text.strip(),
            learned_unreproducible=learned_unreproducible,
            tone_habit_4th_ge=tone_habit_4th_ge,
            had_manual_selection=had_manual_selection,
            note=note.strip(),
            raw_key_events=list(raw_key_events or []),
        )
        with self.jsonl_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(asdict(case), ensure_ascii=False) + "\n")

        write_header = not self.tsv_path.is_file() or self.tsv_path.stat().st_size == 0
        with self.tsv_path.open("a", encoding="utf-8", newline="\n") as fh:
            if write_header:
                fh.write(TSV_HEADER)
            fh.write(case.to_tsv_row() + "\n")

        return case

    def load_config(self) -> dict:
        defaults = {
            "pin_on_top": True,
            "x": None,
            "y": None,
        }
        if self.config_path.is_file():
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                defaults.update(data)
            except Exception:
                pass
        return defaults

    def save_config(self, cfg: dict) -> None:
        self.ensure_dir()
        self.config_path.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
