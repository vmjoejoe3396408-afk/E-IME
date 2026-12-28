"""
E-IME 離線盲測評測器：透過 eime_cli.exe --decode-stdin 批次跑分，
輸出字準確率（Char Acc）、句準確率（Sent Acc）、平均解碼延遲（µs），
並支援與歷史基準快照比對（印出「進步句」與「退化句」）。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "testbench" / "feedback_reporter"))

from clean_decoder import CleanEngineClient, find_eime_cli


def load_tsv(path: Path) -> List[Tuple[str, str, str, str]]:
    rows: List[Tuple[str, str, str, str]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            cols = line.rstrip("\n").split("\t")
            if len(cols) >= 3:
                rows.append((cols[0], cols[1], cols[2], cols[3] if len(cols) > 3 else ""))
    return rows


def char_matches(expected: str, actual: str) -> int:
    # 對齊等長中文字符（注音整句通常等長，不等長以位置對齊保守計分）
    return sum(1 for a, b in zip(expected, actual) if a == b)


def eval_dataset(client: CleanEngineClient, name: str, path: Path) -> dict:
    rows = load_tsv(path)
    sent_ok = 0
    total_chars = 0
    matched_chars = 0
    total_us = 0
    details: Dict[str, dict] = {}
    errors: List[dict] = []

    for cid, keys, expected, cat in rows:
        res = client.decode(keys)
        actual = res.text if res.ok else ""
        total_us += res.elapsed_us
        total_chars += len(expected)
        m = char_matches(expected, actual)
        matched_chars += m
        ok = (actual == expected)
        if ok:
            sent_ok += 1
        else:
            errors.append({"id": cid, "expected": expected, "actual": actual, "keys": keys})
        details[cid] = {"expected": expected, "actual": actual, "ok": ok, "matched": m}

    n = max(1, len(rows))
    return {
        "name": name,
        "sentences": len(rows),
        "sent_ok": sent_ok,
        "sent_acc": sent_ok / n,
        "chars": total_chars,
        "char_ok": matched_chars,
        "char_acc": matched_chars / max(1, total_chars),
        "avg_us": total_us / n,
        "errors": errors,
        "details": details,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, default=None)
    parser.add_argument("--dict", type=Path, default=REPO_ROOT / "data" / "core_dict.txt")
    parser.add_argument("--cache-dir", type=Path, default=REPO_ROOT / "build" / "benchmark_cache")
    parser.add_argument("--splits", nargs="+", default=["regression", "gsd_dev", "gsd_test", "pud_test"])
    parser.add_argument("--save", type=Path, default=None, help="將本次結果存為 JSON 基準快照")
    parser.add_argument("--compare", type=Path, default=None, help="與先前的 JSON 基準快照比對")
    parser.add_argument("--show-errors", type=int, default=10)
    args = parser.parse_args()

    cli_path = args.cli or find_eime_cli(REPO_ROOT)
    if not cli_path:
        print("找不到 eime_cli.exe", file=sys.stderr)
        return 1

    split_paths = {
        "regression": REPO_ROOT / "tests" / "corpus" / "regression_sentences.tsv",
        "gsd_dev": args.cache_dir / "gsd_dev.tsv",
        "gsd_dev_4thge": args.cache_dir / "gsd_dev_4thge.tsv",
        "gsd_test": args.cache_dir / "gsd_test.tsv",
        "pud_test": args.cache_dir / "pud_test.tsv",
    }

    baseline = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare and args.compare.is_file() else None
    client = CleanEngineClient(cli_path=cli_path, dict_path=args.dict, repo_root=REPO_ROOT)
    all_results: Dict[str, dict] = {}
    try:
        print(f"{'Split':<15} {'Sent Acc':>16} {'Char Acc':>18} {'Avg µs':>9}")
        print("-" * 64)
        for sp in args.splits:
            p = split_paths.get(sp, Path(sp))
            if not p.is_file():
                print(f"{sp:<15} (檔案不存在: {p})")
                continue
            r = eval_dataset(client, sp, p)
            all_results[sp] = r
            delta_str = ""
            if baseline and sp in baseline:
                b = baseline[sp]
                d_char = (r["char_acc"] - b["char_acc"]) * 100
                d_sent = (r["sent_acc"] - b["sent_acc"]) * 100
                delta_str = f"  (Δsent {d_sent:+.2f}pp, Δchar {d_char:+.2f}pp)"
            print(
                f"{sp:<15} {r['sent_ok']:>4}/{r['sentences']:<4} ({r['sent_acc']*100:5.1f}%) "
                f"{r['char_ok']:>5}/{r['chars']:<5} ({r['char_acc']*100:5.2f}%) "
                f"{r['avg_us']:>7.0f}µs{delta_str}"
            )

        if baseline:
            for sp, r in all_results.items():
                if sp not in baseline:
                    continue
                bdet = baseline[sp]["details"]
                improved = []
                regressed = []
                for cid, cur in r["details"].items():
                    prev = bdet.get(cid)
                    if not prev:
                        continue
                    if cur["ok"] and not prev["ok"]:
                        improved.append((cid, cur["expected"], prev["actual"]))
                    elif not cur["ok"] and prev["ok"]:
                        regressed.append((cid, cur["expected"], cur["actual"]))
                print(f"\n[{sp} Diff vs Baseline] 進步 +{len(improved)} 句 / 退化 -{len(regressed)} 句")
                for cid, exp, got in regressed[:args.show_errors]:
                    print(f"  [REGRESS] {cid}: exp={exp} | got={got}")
                for cid, exp, old in improved[:min(8, args.show_errors)]:
                    print(f"  [IMPROVE] {cid}: exp={exp} (was {old})")
        elif args.show_errors > 0 and "gsd_dev" in all_results:
            print("\n[gsd_dev 代表性錯誤抽樣]")
            for e in all_results["gsd_dev"]["errors"][:args.show_errors]:
                print(f"  {e['id']}: exp={e['expected']} | got={e['actual']}")
    finally:
        client.close()

    if args.save:
        args.save.parent.mkdir(parents=True, exist_ok=True)
        args.save.write_text(json.dumps(all_results, ensure_ascii=False), encoding="utf-8")
        print(f"\n已儲存基準快照：{args.save}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
