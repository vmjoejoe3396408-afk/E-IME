"""
E-IME 台灣繁體統計 Bigram 語言模型產生器（100% MIT 授權開源語料）。

訓練資料來源（全部為 MIT License，且與 UD_Chinese-GSD / UD_Chinese-PUD 盲測集完全不重疊）：
- AWeirdDev/zh-tw-articles-6k       (MIT, 台灣新聞與生活長文 ~4.8M 字)
- AWeirdDev/zh-tw-pts-articles-sm   (MIT, 台灣公視新聞 ~0.8M 字)
- AWeirdDev/zh-tw-essays            (MIT, 台灣繁體文章)
- AWeirdDev/zh-tw-recipes-sm        (MIT, 台灣日常食譜與口語)

演算法：
1. 以 E-IME 自身詞表（data/core_dict.txt）做動態規劃最大機率斷詞（DP Unigram Segmentation），
   確保 Bigram 詞彙邊界與 E-IME 解碼器詞彙 100% 對齊。
2. 統計詞首轉移 (<s> -> w) 與相鄰雙詞轉移 (w1 -> w2)，採絕對折扣（Absolute Discounting, D=0.75）：
      P_disc(w2 | w1) = max(c(w1, w2) - D, 0) / c(w1)
   保留 count >= min_count 且機率顯著之雙詞條目，並依 c(w1, w2) 篩選至精簡規模（預設 ~200,000 筆），
   產出可編輯 UTF-8 TSV：data/bigram.txt（格式：prev_word\tcurr_word\tprob）。
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import io
import math
from pathlib import Path
import re
import sys
from typing import Dict, Iterable, List, Tuple

import pandas as pd
import requests


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DICT = REPO_ROOT / "data" / "core_dict.txt"
DEFAULT_OUTPUT = REPO_ROOT / "data" / "bigram.txt"
DEFAULT_CACHE = REPO_ROOT / "build" / "bigram_corpus_cache"

# Pinned MIT-licensed Taiwan Traditional Chinese datasets on HuggingFace
MIT_CORPORA = [
    ("zh-tw-articles-6k", "https://huggingface.co/datasets/AWeirdDev/zh-tw-articles-6k/resolve/main/data/train-00000-of-00001.parquet"),
    ("zh-tw-pts-articles-sm", "https://huggingface.co/datasets/AWeirdDev/zh-tw-pts-articles-sm/resolve/main/data/train-00000-of-00001.parquet"),
    ("zh-tw-essays", "https://huggingface.co/datasets/AWeirdDev/zh-tw-essays/resolve/main/data/train-00000-of-00001.parquet"),
    ("zh-tw-recipes-sm", "https://huggingface.co/datasets/AWeirdDev/zh-tw-recipes-sm/resolve/main/data/train-00000-of-00001.parquet"),
]

HAN_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def load_vocab_log_probs(dict_path: Path) -> Tuple[Dict[str, float], int]:
    """載入 E-IME 詞庫做為斷詞詞表（每個詞取各讀音最高頻率）。"""
    word_freq: Dict[str, int] = {}
    max_len = 1
    with dict_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            w = parts[0]
            try:
                fr = int(parts[2])
            except ValueError:
                continue
            if len(w) <= 6 and (w not in word_freq or fr > word_freq[w]):
                word_freq[w] = fr
                if len(w) > max_len:
                    max_len = len(w)

    total = float(sum(word_freq.values())) or 1.0
    # 輕微多字詞優勢讓斷詞符合中文詞界（不壓死單字）
    vocab_score: Dict[str, float] = {}
    for w, fr in word_freq.items():
        lp = math.log(max(fr, 1) / total)
        if len(w) > 1:
            lp += 1.6 * (len(w) - 1)
        vocab_score[w] = lp
    return vocab_score, min(max_len, 6)


def dp_segment(text: str, vocab_score: Dict[str, float], max_len: int) -> List[str]:
    """動態規劃最大對數機率斷詞（與 E-IME 詞表完全對齊）。"""
    n = len(text)
    dp = [-1e18] * (n + 1)
    prev = [0] * (n + 1)
    dp[0] = 0.0
    oov_char_score = -22.0

    for i in range(n):
        base = dp[i]
        if base <= -1e17:
            continue
        limit = min(n, i + max_len)
        matched_single = False
        for j in range(i + 1, limit + 1):
            sub = text[i:j]
            sc = vocab_score.get(sub)
            if sc is not None:
                if j == i + 1:
                    matched_single = True
                cand = base + sc
                if cand > dp[j]:
                    dp[j] = cand
                    prev[j] = i
        if not matched_single:
            cand = base + oov_char_score
            if cand > dp[i + 1]:
                dp[i + 1] = cand
                prev[i + 1] = i

    words: List[str] = []
    idx = n
    while idx > 0:
        p = prev[idx]
        words.append(text[p:idx])
        idx = p
    words.reverse()
    return words


def iter_mit_texts(cache_dir: Path) -> Iterable[str]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    seen_hashes = set()
    for name, url in MIT_CORPORA:
        local_pq = cache_dir / f"{name}.parquet"
        if not local_pq.is_file():
            print(f"[bigram] 下載 MIT 語料 {name} ...")
            r = requests.get(url, timeout=60)
            r.raise_for_status()
            local_pq.write_bytes(r.content)
        df = pd.read_parquet(local_pq)
        text_cols = [c for c in ("title", "content", "conclusion", "text", "essay", "instructions") if c in df.columns]
        if not text_cols:
            text_cols = [c for c in df.columns if df[c].dtype == object]
        doc_count = 0
        char_count = 0
        for col in text_cols:
            for val in df[col].dropna():
                s = str(val).strip()
                if len(s) < 8:
                    continue
                h = hashlib.md5(s[:256].encode("utf-8", errors="ignore")).digest()
                if h in seen_hashes:
                    continue
                seen_hashes.add(h)
                doc_count += 1
                char_count += len(s)
                yield s
        print(f"[bigram] 載入 {name}: {doc_count:,} 段 / {char_count:,} 字")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dict", type=Path, default=DEFAULT_DICT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--min-count", type=int, default=3)
    parser.add_argument("--max-entries", type=int, default=200_000)
    parser.add_argument("--discount", type=float, default=0.75)
    args = parser.parse_args()

    vocab_score, max_len = load_vocab_log_probs(args.dict)
    print(f"[bigram] 載入詞表 {len(vocab_score):,} 詞 (max_len={max_len})")

    unigram_counts: Counter[str] = Counter()
    bigram_counts: Counter[Tuple[str, str]] = Counter()
    bos_total = 0
    total_tokens = 0
    total_runs = 0

    for doc in iter_mit_texts(args.cache_dir):
        for match in HAN_RUN_RE.finditer(doc):
            run = match.group(0)
            words = dp_segment(run, vocab_score, max_len)
            if not words:
                continue
            total_runs += 1
            total_tokens += len(words)
            bos_total += 1
            bigram_counts[("<s>", words[0])] += 1
            unigram_counts[words[0]] += 1
            for i in range(1, len(words)):
                w1 = words[i - 1]
                w2 = words[i]
                unigram_counts[w2] += 1
                bigram_counts[(w1, w2)] += 1

    print(f"[bigram] 斷詞完成：{total_runs:,} 子句 / {total_tokens:,} 詞次 / {len(bigram_counts):,} 相異雙詞")

    # 計算每個 prev_word 的總出度（做為條件機率分母）
    prev_totals: Dict[str, int] = defaultdict(int)
    prev_totals["<s>"] = bos_total
    for (w1, _w2), cnt in bigram_counts.items():
        if w1 != "<s>":
            prev_totals[w1] += cnt

    # 計算絕對折扣條件機率與保留優先度
    # 依 c(w1, w2) * max(0.5, PMI) 排序，保留最具語境區分力的雙詞
    total_tok_f = float(max(1, total_tokens))
    scored: List[Tuple[float, str, str, float, int]] = []
    D = args.discount
    for (w1, w2), cnt in bigram_counts.items():
        if cnt < args.min_count:
            continue
        denom = float(prev_totals.get(w1, 0))
        if denom <= 0:
            continue
        p_disc = max(cnt - D, 0.0) / denom
        if p_disc < 1e-4:
            continue
        p_uni = max(unigram_counts[w2], 1) / total_tok_f
        # 只保留真正具有正向語境增益（P_disc > 1.2 * P_uni）或高頻轉移
        lift = p_disc / p_uni
        if lift < 1.25 and cnt < 15:
            continue
        importance = cnt * math.log1p(lift)
        scored.append((importance, w1, w2, p_disc, cnt))

    scored.sort(key=lambda x: x[0], reverse=True)
    kept = scored[:args.max_entries]
    # 依 (prev, -prob) 排序輸出，便於閱讀與壓縮
    kept.sort(key=lambda x: (x[1], -x[3], x[2]))

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("# E-IME Statistical Bigram Language Model (Taiwan Traditional Chinese)\n")
        fh.write("# SPDX-License-Identifier: MIT\n")
        fh.write("# Sources: AWeirdDev/zh-tw-articles-6k, zh-tw-pts-articles-sm, zh-tw-essays, zh-tw-recipes-sm (MIT)\n")
        fh.write(f"# Tokens: {total_tokens}, Discount: {D}, MinCount: {args.min_count}, Entries: {len(kept)}\n")
        fh.write("# Format: prev_word\\tcurr_word\\tcond_prob\n")
        for _, w1, w2, prob, _cnt in kept:
            fh.write(f"{w1}\t{w2}\t{prob:.6g}\n")

    size_mb = args.output.stat().st_size / (1024 * 1024)
    print(f"[bigram] 已寫出 {args.output}：{len(kept):,} 條（{size_mb:.2f} MB）")

    # 順手抽查關鍵 Bigram
    lookup = {(w1, w2): (prob, cnt) for _, w1, w2, prob, cnt in kept}
    print("[bigram] 關鍵語境抽查：")
    for pair in [
        ("比例", "是"), ("只是", "個"), ("指示", "個"), ("一棵", "樹"), ("超", "酷"),
        ("很", "酷"), ("買", "現成"), ("打開", "瀏覽器"), ("逼近", "的"), ("的", "數"),
        ("巨大", "的"), ("這個", "項目"), ("如果", "歸"), ("損失", "達"), ("遊戲", "的"),
    ]:
        val = lookup.get(pair)
        print(f"  {pair[0]} -> {pair[1]}: {val}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
