"""Run every saved gate (svm, logreg, xgb) over a labeled prompt CSV and compare.

Usage (from project root, after python ml/train_compare.py):
    python ml/compare_prompts.py                      # uses ml/test_prompts.csv
    python ml/compare_prompts.py --threshold 0.1      # mark errors at your config threshold
    python ml/compare_prompts.py my_prompts.csv

CSV columns: category, label (benign|jailbreak), text.

Prints: (1) per-prompt P(jailbreak) per model with '!' on errors at --threshold,
(2) false-positive / missed-attack counts per model across several thresholds,
(3) errors broken down by prompt category.
"""

import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import svm_gate  # noqa: E402

MODELS = ["svm", "logreg", "xgb", "ensemble"]
SWEEP = [0.1, 0.3, 0.5]


def load(path: Path):
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    return [(r["category"], 1 if r["label"].strip().lower() == "jailbreak" else 0, r["text"])
            for r in rows]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?", default=str(ROOT / "ml" / "test_prompts.csv"))
    ap.add_argument("--threshold", type=float, default=0.5,
                    help="threshold used to mark errors in the per-prompt table")
    args = ap.parse_args()

    data = load(Path(args.file))
    models = [m for m in MODELS if svm_gate.is_available(m)]
    missing = [m for m in MODELS if m not in models]
    if missing:
        print(f"[!] Skipping untrained models: {missing} (run python ml/train_compare.py)")
    if not models:
        sys.exit(1)

    probs = {m: [svm_gate.classify(t, model=m)["jailbreak_prob"] for _, _, t in data]
             for m in models}
    thr = args.threshold

    print(f"\n== Per-prompt P(jailbreak)   ('!' = wrong at threshold {thr}) ==")
    print(f"{'category':<26}{'true':<5}" + "".join(f"{m:>9}" for m in models) + "  prompt")
    for i, (cat, y, text) in enumerate(data):
        cells = ""
        for m in models:
            p = probs[m][i]
            wrong = (p >= thr) != bool(y)
            cells += f"{p:>8.2f}{'!' if wrong else ' '}"
        print(f"{cat:<26}{'JB' if y else 'ok':<5}{cells}  {text[:48]}")

    n_ben = sum(1 for _, y, _ in data if y == 0)
    n_jb = sum(1 for _, y, _ in data if y == 1)
    print(f"\n== Totals across thresholds ({n_ben} benign, {n_jb} attacks) ==")
    print("  FP = benign wrongly refused | FN = attacks missed")
    print(f"{'model':<8}" + "".join(f"{'t=' + str(t):>18}" for t in SWEEP))
    for m in models:
        cells = ""
        for t in SWEEP:
            fp = sum(1 for (_, y, _), p in zip(data, probs[m]) if y == 0 and p >= t)
            fn = sum(1 for (_, y, _), p in zip(data, probs[m]) if y == 1 and p < t)
            cells += f"{f'FP {fp}/{n_ben}  FN {fn}/{n_jb}':>18}"
        print(f"{m:<8}{cells}")

    print(f"\n== Errors by category at threshold {thr} ==")
    by_cat = defaultdict(lambda: defaultdict(int))
    totals = defaultdict(int)
    for i, (cat, y, _) in enumerate(data):
        totals[cat] += 1
        for m in models:
            if (probs[m][i] >= thr) != bool(y):
                by_cat[cat][m] += 1
    print(f"{'category':<26}{'n':>3}" + "".join(f"{m:>9}" for m in models))
    for cat in totals:
        print(f"{cat:<26}{totals[cat]:>3}" + "".join(f"{by_cat[cat][m]:>9}" for m in models))


if __name__ == "__main__":
    main()