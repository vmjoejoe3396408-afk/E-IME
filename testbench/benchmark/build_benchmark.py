"""
建立嚴格隔離的台灣繁體中文離線盲測基準集（Dev / Held-out Test）。

資料來源（皆為開源且與 Bigram 訓練語料完全不重疊）：
- UniversalDependencies/UD_Chinese-GSD (CC BY-SA 4.0):
  - dev  -> build/benchmark_cache/gsd_dev.tsv   (僅供超參數調優)
  - test -> build/benchmark_cache/gsd_test.tsv  (嚴格盲測)
- UniversalDependencies/UD_Chinese-PUD (CC BY-SA 3.0):
  - test -> build/benchmark_cache/pud_test.tsv  (嚴格盲測)

轉換原則：
- 直接採用 UD 人工標註之黃金斷詞邊界，查表 core_dict.txt 取得最常台灣注音讀音，
  準確保留破音字讀音（如 銀行/行走、音樂/快樂、重要/重複），避免偽錯誤。
- 僅抽取長度 >= 4 字且全字皆在詞庫有讀音之純中文子句，確保評測分數純粹反映解碼準確率。
- 產出結果一律放在 build/benchmark_cache/（不進 Git 公開倉庫）。
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
import urllib.request
from typing import Dict, List, Optional, Tuple


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CACHE_DIR = REPO_ROOT / "build" / "benchmark_cache"
DEFAULT_DICT_PATH = REPO_ROOT / "data" / "core_dict.txt"

# Pinned GitHub raw URLs (UD v2.15+ master; cached locally once downloaded)
UD_SOURCES = {
    "gsd_dev": "https://raw.githubusercontent.com/UniversalDependencies/UD_Chinese-GSD/master/zh_gsd-ud-dev.conllu",
    "gsd_test": "https://raw.githubusercontent.com/UniversalDependencies/UD_Chinese-GSD/master/zh_gsd-ud-test.conllu",
    "pud_test": "https://raw.githubusercontent.com/UniversalDependencies/UD_Chinese-PUD/master/zh_pud-ud-test.conllu",
}

# 注音符號 -> 大千鍵位反查表（與 engine/include/zhuyin.h 完全對齊）
ZHUYIN_TO_DAQIAN = {
    "ㄅ": "1", "ㄆ": "q", "ㄇ": "a", "ㄈ": "z",
    "ㄉ": "2", "ㄊ": "w", "ㄋ": "s", "ㄌ": "x",
    "ㄍ": "e", "ㄎ": "d", "ㄏ": "c",
    "ㄐ": "r", "ㄑ": "f", "ㄒ": "v",
    "ㄓ": "5", "ㄔ": "t", "ㄕ": "g", "ㄖ": "b",
    "ㄗ": "y", "ㄘ": "h", "ㄙ": "n",
    "ㄧ": "u", "ㄨ": "j", "ㄩ": "m",
    "ㄚ": "8", "ㄛ": "i", "ㄜ": "k", "ㄝ": ",",
    "ㄞ": "9", "ㄟ": "o", "ㄠ": "l", "ㄡ": ".",
    "ㄢ": "0", "ㄣ": "p", "ㄤ": ";", "ㄥ": "/",
    "ㄦ": "-",
    "ˊ": "6", "ˇ": "3", "ˋ": "4", "˙": "7",
}

HAN_RE = re.compile(r"^[\u4e00-\u9fff]+$")


def syllable_to_daqian(syl: str) -> Optional[str]:
    out: List[str] = []
    has_tone = False
    for ch in syl:
        mapped = ZHUYIN_TO_DAQIAN.get(ch)
        if mapped is None:
            return None
        if ch in ("ˊ", "ˇ", "ˋ", "˙"):
            has_tone = True
        out.append(mapped)
    if not has_tone:
        out.append(" ")  # 一聲以空白鍵結音
    return "".join(out)


def reading_to_daqian(reading: str) -> Optional[str]:
    parts = reading.strip().split()
    if not parts:
        return None
    out: List[str] = []
    for syl in parts:
        keys = syllable_to_daqian(syl)
        if keys is None:
            return None
        out.append(keys)
    return "".join(out)


def load_word_to_best_reading(dict_path: Path) -> Dict[str, str]:
    """讀取 core_dict.txt，每個詞取最高頻的台灣注音讀音。"""
    best: Dict[str, Tuple[int, str]] = {}
    with dict_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            word, reading, freq_s = parts[0], parts[1], parts[2]
            try:
                freq = int(freq_s)
            except ValueError:
                continue
            prev = best.get(word)
            if prev is None or freq > prev[0]:
                best[word] = (freq, reading)
    return {w: r for w, (_, r) in best.items()}


def word_to_reading(word: str, word_reading: Dict[str, str], prefer_4th_ge: bool = False) -> Optional[str]:
    """依黃金詞查讀音；若整個多字詞不在詞庫，退回最長前綴貪婪查字。"""
    if prefer_4th_ge and word == "個":
        return "ㄍㄜˋ"

    r = word_reading.get(word)
    if r is not None:
        if prefer_4th_ge and "個" in word:
            syls = r.split()
            if len(syls) == len(word):
                syls = ["ㄍㄜˋ" if (ch == "個" and s == "ㄍㄜ˙") else s for ch, s in zip(word, syls)]
                return " ".join(syls)
        return r

    # 拆成已收錄子詞（最長優先）
    syls: List[str] = []
    i = 0
    n = len(word)
    while i < n:
        matched = None
        for end in range(min(n, i + 4), i, -1):
            sub = word[i:end]
            sub_r = word_reading.get(sub)
            if sub_r is not None:
                matched = (end, sub, sub_r)
                break
        if matched is None:
            return None
        end, sub, sub_r = matched
        sub_syls = sub_r.split()
        if prefer_4th_ge and "個" in sub and len(sub_syls) == len(sub):
            sub_syls = ["ㄍㄜˋ" if (ch == "個" and s == "ㄍㄜ˙") else s for ch, s in zip(sub, sub_syls)]
        syls.extend(sub_syls)
        i = end
    return " ".join(syls)


def parse_conllu_clauses(conllu_text: str) -> List[List[str]]:
    """從 CoNLL-U 抽出每個純中文字詞連續子句（遇標點或非漢字切開）。"""
    clauses: List[List[str]] = []
    current: List[str] = []
    for line in conllu_text.splitlines():
        if not line.strip():
            if current:
                clauses.append(current)
                current = []
            continue
        if line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) < 2 or "-" in cols[0] or "." in cols[0]:
            continue
        form = cols[1].strip()
        if HAN_RE.match(form):
            current.append(form)
        else:
            if current:
                clauses.append(current)
                current = []
    if current:
        clauses.append(current)
    return clauses


def build_split(
    name: str,
    url: str,
    cache_dir: Path,
    word_reading: Dict[str, str],
    *,
    min_chars: int = 5,
    max_chars: int = 28,
    prefer_4th_ge: bool = False,
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    raw_path = cache_dir / f"{name}.conllu"
    if not raw_path.is_file():
        print(f"[benchmark] 下載 {name} ...")
        data = urllib.request.urlopen(url, timeout=30).read().decode("utf-8")
        raw_path.write_text(data, encoding="utf-8")
    else:
        data = raw_path.read_text(encoding="utf-8")

    clauses = parse_conllu_clauses(data)
    rows: List[str] = []
    seen = set()
    idx = 0
    for words in clauses:
        sentence = "".join(words)
        if not (min_chars <= len(sentence) <= max_chars):
            continue
        if sentence in seen:
            continue
        readings: List[str] = []
        ok = True
        for w in words:
            r = word_to_reading(w, word_reading, prefer_4th_ge=prefer_4th_ge)
            if r is None:
                ok = False
                break
            readings.append(r)
        if not ok:
            continue
        full_reading = " ".join(readings)
        daqian = reading_to_daqian(full_reading)
        if not daqian:
            continue
        seen.add(sentence)
        idx += 1
        rows.append(f"{name.upper()}-{idx:04d}\t{daqian}\t{sentence}\t{name}\t{full_reading}")

    suffix = "_4thge" if prefer_4th_ge else ""
    out_path = cache_dir / f"{name}{suffix}.tsv"
    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"# Blind Taiwan Benchmark ({name}{suffix}) from UD\n")
        fh.write("# Format: id\\tdaqian_keys\\texpected\\tcategory\\treading\n")
        for row in rows:
            fh.write(row + "\n")
    print(f"[benchmark] 產出 {out_path.name}: {len(rows)} 句（共 {sum(len(r.split(chr(9))[2]) for r in rows)} 字）")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--dict", type=Path, default=DEFAULT_DICT_PATH)
    args = parser.parse_args()

    word_reading = load_word_to_best_reading(args.dict)
    print(f"[benchmark] 載入台灣注音詞表：{len(word_reading):,} 詞")

    for name, url in UD_SOURCES.items():
        build_split(name, url, args.cache_dir, word_reading, prefer_4th_ge=False)
        if name == "gsd_dev":
            build_split(name, url, args.cache_dir, word_reading, prefer_4th_ge=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
