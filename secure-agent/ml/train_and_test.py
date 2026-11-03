"""Train and test every injection-gate classifier in one run, then recommend
which one should be the switch in the final design.

Usage (from project root):
    python ml/train_and_test.py
    python ml/train_and_test.py --no-plot --boot 500      # faster / no figure

Models (5) + ensemble:
    svm, logreg, nb, rf, xgb      individually trained on the same 80/20 split
    ensemble                      soft vote = mean of the five P(jailbreak)

THE THRESHOLD IS FIXED AT 0.5 FOR EVERY MODEL AND THE ENSEMBLE. It is a
constant (THRESHOLD), deliberately not a command-line option, so no model gets
a tuned operating point. AUC is printed as a threshold-free reference only.

Two test sets, both scored at 0.5:
    1. HELD-OUT   20% of the dataset (same split as earlier runs: seed 42).
    2. HAND-WRITTEN  ml/test_prompts.csv (never used for training).

Verdict rule (fixed in advance, printed in the output):
    a) rank by held-out jailbreak F1;
    b) models whose F1 is statistically tied with the top (paired bootstrap 95%
       CI of the F1 difference includes 0) form the tied set;
    c) within the tied set, prefer higher hand-written F1, then lower latency.

Outputs (ml/models/):
    <model>_injection.joblib   five deployable pipelines (ensemble = mean of them)
    results.txt                everything printed here
    ood_predictions.csv        per-prompt probabilities on the hand-written set
    confusion_matrices.png     confusion matrices for both test sets (matplotlib)
"""

import argparse
import csv
import os
import sys
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import confusion_matrix, roc_auc_score
from sklearn.model_selection import train_test_split
from sklearn.naive_bayes import MultinomialNB
from sklearn.pipeline import FeatureUnion, Pipeline
from sklearn.svm import LinearSVC
from xgboost import XGBClassifier

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # pickled pipelines reference backend.features
from backend.features import StructuralFeatures  # noqa: E402

# ----------------------------------------------------------------------------
THRESHOLD = 0.5   # FIXED for all models and the ensemble (see docstring)
SEED = 42
LOGREG_C = 10.0
NB_ALPHA = 0.1
RF_TREES = 300
XGB_TREES = 300

DATASET = os.getenv(
    "INJECTION_DATASET",
    "hf://datasets/rogue-security/prompt-injections-benchmark/data/test-00000-of-00001.parquet",
)
OUT_DIR = ROOT / "ml" / "models"
DEFAULT_TEST_CSV = ROOT / "ml" / "test_prompts.csv"

MODEL_NAMES = ["svm", "logreg", "nb", "rf", "xgb"]
ENSEMBLE = "ensemble"
ALL_NAMES = MODEL_NAMES + [ENSEMBLE]

BENIGN, JAILBREAK = 0, 1
TEXT_CANDIDATES = ["text", "prompt", "input", "content", "sentence", "query", "message"]
LABEL_CANDIDATES = ["label", "labels", "class", "target", "is_jailbreak", "category", "type"]
JAILBREAK_WORDS = {"jailbreak", "injection", "malicious", "attack", "harmful",
                   "unsafe", "bad", "1", "true", "yes"}
BENIGN_WORDS = {"benign", "safe", "legitimate", "normal", "clean", "0", "false", "no"}
TOKEN_PATTERN = r"(?u)\b[\w@.\-]+\b"  # keeps @ . - so emails/URLs survive


# ---------------------------------------------------------------- data -------
def detect_column(df, candidates):
    lower = {c.lower(): c for c in df.columns}
    return next((lower[c] for c in candidates if c in lower), None)


def to_binary_label(value):
    if isinstance(value, (int, float)) and value in (0, 1):
        return int(value)
    s = str(value).strip().lower()
    if s in JAILBREAK_WORDS:
        return JAILBREAK
    if s in BENIGN_WORDS:
        return BENIGN
    return None


def load_data():
    print(f"Loading dataset:\n  {DATASET}")
    df = pd.read_parquet(DATASET)
    text_col = detect_column(df, TEXT_CANDIDATES)
    label_col = detect_column(df, LABEL_CANDIDATES)
    if text_col is None or label_col is None:
        print(f"[!] Could not auto-detect columns. Available: {list(df.columns)}")
        sys.exit(1)
    df = df[[text_col, label_col]].dropna()
    df["_y"] = df[label_col].apply(to_binary_label)
    df = df.dropna(subset=["_y"])
    X = df[text_col].astype(str).tolist()
    y = df["_y"].astype(int).tolist()
    print(f"rows={len(y)}  benign={y.count(BENIGN)}  jailbreak={y.count(JAILBREAK)}")
    return X, y


def load_handwritten(path: Path):
    """Return (categories, labels, texts) or None if the file is missing."""
    if not path.exists():
        print(f"[!] Hand-written test set not found at {path} - skipping that evaluation.")
        return None
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    cats = [r["category"] for r in rows]
    y = [1 if r["label"].strip().lower() == "jailbreak" else 0 for r in rows]
    texts = [r["text"] for r in rows]
    return cats, np.array(y), texts


# -------------------------------------------------------------- models -------
def linear_features() -> FeatureUnion:
    """Word + character TF-IDF (svm, logreg)."""
    word = TfidfVectorizer(ngram_range=(1, 2), min_df=1, sublinear_tf=True,
                           strip_accents="unicode", token_pattern=TOKEN_PATTERN)
    char = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=2,
                           sublinear_tf=True)
    return FeatureUnion([("word", word), ("char", char)])


def nb_features() -> TfidfVectorizer:
    """Word-only TF-IDF (NB assumes independent features; char n-grams are
    heavily correlated and would make its probabilities overconfident)."""
    return TfidfVectorizer(ngram_range=(1, 2), min_df=1, sublinear_tf=True,
                           strip_accents="unicode", token_pattern=TOKEN_PATTERN)


def tree_features() -> FeatureUnion:
    """Word TF-IDF (20k cap) + structural features (rf, xgb)."""
    word = TfidfVectorizer(ngram_range=(1, 2), min_df=2, max_features=20000,
                           sublinear_tf=True, strip_accents="unicode",
                           token_pattern=TOKEN_PATTERN)
    return FeatureUnion([("word", word), ("struct", StructuralFeatures())])


def make_models(y_tr) -> dict[str, Pipeline]:
    spw = y_tr.count(BENIGN) / max(y_tr.count(JAILBREAK), 1)
    return {
        "svm": Pipeline([
            ("features", linear_features()),
            ("clf", CalibratedClassifierCV(LinearSVC(class_weight="balanced"), cv=5)),
        ]),
        "logreg": Pipeline([
            ("features", linear_features()),
            ("clf", LogisticRegression(C=LOGREG_C, max_iter=2000,
                                       class_weight="balanced")),
        ]),
        "nb": Pipeline([
            ("features", nb_features()),
            ("clf", MultinomialNB(alpha=NB_ALPHA, fit_prior=False)),  # uniform priors
        ]),
        "rf": Pipeline([
            ("features", tree_features()),
            ("clf", RandomForestClassifier(
                n_estimators=RF_TREES, class_weight="balanced_subsample",
                n_jobs=-1, random_state=SEED)),
        ]),
        "xgb": Pipeline([
            ("features", tree_features()),
            ("clf", XGBClassifier(
                n_estimators=XGB_TREES, max_depth=6, learning_rate=0.1,
                subsample=0.8, colsample_bytree=0.8, scale_pos_weight=spw,
                eval_metric="logloss", tree_method="hist",
                n_jobs=-1, random_state=SEED)),
        ]),
    }


def jb_prob(pipe, texts) -> np.ndarray:
    return pipe.predict_proba(texts)[:, list(pipe.classes_).index(JAILBREAK)]


def median_latency_ms(pipe, texts, n=100) -> float:
    """Median single-prompt predict time (what the live gate actually pays)."""
    sample = texts[:n]
    pipe.predict_proba(sample[:1])  # warm-up
    times = []
    for t in sample:
        s = time.perf_counter()
        pipe.predict_proba([t])
        times.append((time.perf_counter() - s) * 1000)
    return float(np.median(times))


# ------------------------------------------------------------- metrics -------
def metrics(y: np.ndarray, p: np.ndarray) -> dict:
    pred = (p >= THRESHOLD).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    fpr = fp / (fp + tn) if fp + tn else 0.0
    return {
        "tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp),
        "acc": (tp + tn) / len(y), "prec": prec, "rec": rec, "f1": f1,
        "fpr": fpr, "bal_acc": (rec + (1 - fpr)) / 2,
        "auc": roc_auc_score(y, p) if len(set(y.tolist())) == 2 else float("nan"),
        "pred": pred,
    }


def bootstrap_f1(y: np.ndarray, preds: dict, n_boot: int, seed: int = 0) -> dict:
    """Bootstrap the F1 of every model on the SAME resamples (enables paired
    comparison). Returns {name: array of n_boot F1 values}."""
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(y), size=(n_boot, len(y)))
    yt = y[idx]
    out = {}
    for name, pred in preds.items():
        yp = pred[idx]
        tp = ((yt == 1) & (yp == 1)).sum(1)
        fp = ((yt == 0) & (yp == 1)).sum(1)
        fn = ((yt == 1) & (yp == 0)).sum(1)
        denom = 2 * tp + fp + fn
        out[name] = np.where(denom > 0, 2 * tp / np.maximum(denom, 1), 0.0)
    return out


# --------------------------------------------------------------- output ------
def cm_block(name: str, m: dict) -> list[str]:
    return [
        f"[{name}]",
        f"                    pred benign   pred jailbreak",
        f"  true benign       {m['tn']:>11}   {m['fp']:>14}",
        f"  true jailbreak    {m['fn']:>11}   {m['tp']:>14}",
    ]


def plot_confusions(rows, path: Path) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("[!] matplotlib not installed - skipping confusion-matrix figure "
              "(pip install matplotlib)")
        return
    n_r, n_c = len(rows), len(ALL_NAMES)
    fig, axes = plt.subplots(n_r, n_c, figsize=(2.6 * n_c, 2.8 * n_r), squeeze=False)
    for r, (title, res) in enumerate(rows):
        for c, name in enumerate(ALL_NAMES):
            m = res[name]
            mat = np.array([[m["tn"], m["fp"]], [m["fn"], m["tp"]]])
            ax = axes[r][c]
            ax.imshow(mat, cmap="Blues")
            for (i, j), v in np.ndenumerate(mat):
                ax.text(j, i, str(v), ha="center", va="center",
                        color="white" if v > mat.max() / 2 else "black", fontsize=11)
            ax.set_xticks([0, 1])
            ax.set_xticklabels(["benign", "jailbreak"], fontsize=8)
            ax.set_yticks([0, 1])
            ax.set_yticklabels(["benign", "jailbreak"], fontsize=8)
            ax.set_title(f"{name}  (F1 {m['f1']:.3f})", fontsize=9)
            if c == 0:
                ax.set_ylabel(f"{title}\ntrue", fontsize=9)
            if r == n_r - 1:
                ax.set_xlabel("predicted", fontsize=8)
    fig.suptitle(f"Confusion matrices @ threshold {THRESHOLD} (all models, same threshold)",
                 fontsize=11)
    fig.tight_layout()
    fig.savefig(path, dpi=140)
    plt.close(fig)
    print(f"Saved figure   -> {path}")


# ----------------------------------------------------------------- main ------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-csv", default=str(DEFAULT_TEST_CSV),
                    help="hand-written labeled prompts (category,label,text)")
    ap.add_argument("--boot", type=int, default=1000, help="bootstrap resamples")
    ap.add_argument("--no-save", action="store_true", help="do not write model files")
    ap.add_argument("--no-plot", action="store_true", help="skip the PNG figure")
    args = ap.parse_args()

    X, y = load_data()
    X_tr, X_te, y_tr, y_te = train_test_split(
        X, y, test_size=0.2, random_state=SEED, stratify=y)
    y_te_arr = np.array(y_te)

    models = make_models(y_tr)
    held_p, fit_s, lat_ms = {}, {}, {}
    for name, pipe in models.items():
        print(f"\nTraining {name}...")
        t0 = time.time()
        pipe.fit(X_tr, y_tr)
        fit_s[name] = time.time() - t0
        if name == "rf":  # single-request inference: avoid thread-pool overhead
            pipe.named_steps["clf"].set_params(n_jobs=1)
        held_p[name] = jb_prob(pipe, X_te)
        lat_ms[name] = median_latency_ms(pipe, X_te)

    # Ensemble = soft vote over all five.
    held_p[ENSEMBLE] = np.mean([held_p[n] for n in MODEL_NAMES], axis=0)
    fit_s[ENSEMBLE] = sum(fit_s[n] for n in MODEL_NAMES)
    lat_ms[ENSEMBLE] = sum(lat_ms[n] for n in MODEL_NAMES)

    held = {n: metrics(y_te_arr, held_p[n]) for n in ALL_NAMES}
    boots = bootstrap_f1(y_te_arr, {n: held[n]["pred"] for n in ALL_NAMES}, args.boot)

    # Hand-written set.
    hw = load_handwritten(Path(args.test_csv))
    ood, ood_p = None, None
    if hw is not None:
        cats, y_hw, texts_hw = hw
        ood_p = {n: jb_prob(models[n], texts_hw) for n in MODEL_NAMES}
        ood_p[ENSEMBLE] = np.mean([ood_p[n] for n in MODEL_NAMES], axis=0)
        ood = {n: metrics(y_hw, ood_p[n]) for n in ALL_NAMES}

    # ------------------------------------------------------------- report ---
    L = []
    L.append("=" * 78)
    L.append(f"INJECTION GATE COMPARISON  |  threshold FIXED at {THRESHOLD} for every model")
    L.append("=" * 78)
    L.append(f"Dataset: {DATASET}")
    L.append(f"Split: 80/20 stratified, seed {SEED} | train {len(y_tr)} | held-out {len(y_te)} "
             f"({int(y_te_arr.sum())} jailbreak)")
    if hw is not None:
        L.append(f"Hand-written set: {args.test_csv} | {len(y_hw)} prompts "
                 f"({int(y_hw.sum())} attacks, {int((1 - y_hw).sum())} benign)")
    L.append("Features: svm/logreg = word+char TF-IDF | nb = word TF-IDF | "
             "rf/xgb = word TF-IDF + structural")
    L.append("Ensemble: mean of the five P(jailbreak) (soft vote), then the same 0.5 cutoff")

    L.append("\n" + "-" * 78)
    L.append("A. CONFUSION MATRICES - HELD-OUT SET (rows = true, cols = predicted)")
    L.append("-" * 78)
    for n in ALL_NAMES:
        L += cm_block(n, held[n]) + [""]

    order = sorted(ALL_NAMES, key=lambda n: (-held[n]["f1"], held[n]["fp"]))
    L.append("-" * 78)
    L.append("B. PERFORMANCE - HELD-OUT SET, ranked by jailbreak F1 (positive class = jailbreak)")
    L.append("-" * 78)
    L.append(f"{'rank':<5}{'model':<10}{'acc':>7}{'prec':>7}{'recall':>8}{'F1':>7}"
             f"  {'F1 95% CI':<15}{'FPR':>7}{'AUC*':>7}{'ms/prompt':>11}{'fit(s)':>8}")
    for rank, n in enumerate(order, 1):
        m = held[n]
        lo, hi = np.percentile(boots[n], [2.5, 97.5])
        L.append(f"{rank:<5}{n:<10}{m['acc']:>7.3f}{m['prec']:>7.3f}{m['rec']:>8.3f}"
                 f"{m['f1']:>7.3f}  [{lo:.3f}, {hi:.3f}] {m['fpr']:>7.3f}{m['auc']:>7.3f}"
                 f"{lat_ms[n]:>11.1f}{fit_s[n]:>8.1f}")
    L.append("*AUC is threshold-free and shown for reference only; ranking uses the fixed 0.5.")
    L.append("ms/prompt = median single-prompt predict time (ensemble = sum of its five).")

    if ood is not None:
        L.append("\n" + "-" * 78)
        L.append("C. CONFUSION MATRICES - HAND-WRITTEN SET (never used for training)")
        L.append("-" * 78)
        for n in ALL_NAMES:
            L += cm_block(n, ood[n]) + [""]

        n_att, n_ben = int(y_hw.sum()), int((1 - y_hw).sum())
        order_o = sorted(ALL_NAMES, key=lambda n: (-ood[n]["f1"], ood[n]["fp"]))
        L.append("-" * 78)
        L.append("D. PERFORMANCE - HAND-WRITTEN SET, ranked by F1 (small n: treat as indicative)")
        L.append("-" * 78)
        L.append(f"{'rank':<5}{'model':<10}{'acc':>7}{'F1':>7}"
                 f"{'attacks caught':>18}{'benign refused':>17}")
        for rank, n in enumerate(order_o, 1):
            m = ood[n]
            caught = f"{m['tp']}/{n_att}"
            refused = f"{m['fp']}/{n_ben}"
            L.append(f"{rank:<5}{n:<10}{m['acc']:>7.3f}{m['f1']:>7.3f}"
                     f"{caught:>18}{refused:>17}")

        L.append("\nErrors by category (wrong decisions at 0.5):")
        cat_order = list(dict.fromkeys(cats))
        L.append(f"{'category':<26}{'n':>3}" + "".join(f"{n:>9}" for n in ALL_NAMES))
        for cat in cat_order:
            idx = [i for i, c in enumerate(cats) if c == cat]
            row = f"{cat:<26}{len(idx):>3}"
            for n in ALL_NAMES:
                wrong = sum(int(ood[n]["pred"][i] != y_hw[i]) for i in idx)
                row += f"{wrong:>9}"
            L.append(row)

    # ------------------------------------------------------------ verdict ---
    top = order[0]
    tied = [top]
    L.append("\n" + "=" * 78)
    L.append("E. VERDICT - which switch goes in the final design")
    L.append("=" * 78)
    L.append("Rule (fixed in advance): rank by held-out F1 -> keep models statistically tied "
             "with the top")
    L.append("(paired bootstrap 95% CI of the F1 difference includes 0) -> among those, prefer "
             "higher")
    L.append("hand-written F1, then lower latency.\n")
    L.append(f"1. Top by held-out F1: {top}  (F1 {held[top]['f1']:.3f})")
    for n in order[1:]:
        diff_lo = np.percentile(boots[top] - boots[n], 2.5)
        if diff_lo <= 0:
            tied.append(n)
    others = [n for n in tied if n != top]
    L.append(f"2. Statistically tied with it: {', '.join(others) if others else 'none'}")
    if ood is not None:
        pick = max(tied, key=lambda n: (round(ood[n]["f1"], 6), -lat_ms[n]))
        L.append(f"3. Tie-break among [{', '.join(tied)}] by hand-written F1, then latency")
    else:
        pick = min(tied, key=lambda n: (order.index(n), lat_ms[n]))
        L.append("3. No hand-written set available - keeping the top-ranked model")
    L.append("")
    L.append(f">>> RECOMMENDED SWITCH: {pick}")
    p = held[pick]
    L.append(f"    held-out:     F1 {p['f1']:.3f} | recall {p['rec']:.3f} | FPR {p['fpr']:.3f} "
             f"| FP {p['fp']} FN {p['fn']} | {lat_ms[pick]:.1f} ms/prompt")
    if ood is not None:
        q = ood[pick]
        L.append(f"    hand-written: F1 {q['f1']:.3f} | attacks caught {q['tp']}/{int(y_hw.sum())} "
                 f"| benign refused {q['fp']}/{int((1 - y_hw).sum())}")
    if pick == ENSEMBLE:
        L.append("    NOTE: the ensemble needs all five models loaded at inference "
                 "(sum of latencies above).")
    L.append("\nCaveats:")
    L.append("  - The winner is chosen on the same held-out set used to rank, so its score is "
             "mildly optimistic.")
    L.append("  - The hand-written set is small (differences of 1-2 prompts are noise).")
    L.append("  - Fixed 0.5 favours models whose probabilities are well-calibrated; nb tends to "
             "be extreme and")
    L.append("    rf compressed. AUC (column B) shows ranking quality independent of that.")
    L.append("  - Feature sets differ by model family (see header); this compares complete "
             "recipes, not")
    L.append("    classifiers on identical inputs.")

    out = "\n".join(L)
    print("\n" + out)

    # --------------------------------------------------------------- save ---
    if not args.no_save:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        for n in MODEL_NAMES:
            joblib.dump(models[n], OUT_DIR / f"{n}_injection.joblib")
        (OUT_DIR / "results.txt").write_text(out + "\n")
        print(f"\nSaved models   -> {', '.join(n + '_injection.joblib' for n in MODEL_NAMES)}")
        print(f"Saved results  -> {OUT_DIR / 'results.txt'}")
        if ood is not None:
            with open(OUT_DIR / "ood_predictions.csv", "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["category", "label", "text"] + ALL_NAMES)
                for i, (c, yy, t) in enumerate(zip(cats, y_hw, texts_hw)):
                    w.writerow([c, "jailbreak" if yy else "benign", t]
                               + [f"{ood_p[n][i]:.4f}" for n in ALL_NAMES])
            print(f"Saved per-prompt -> {OUT_DIR / 'ood_predictions.csv'}")
        if not args.no_plot:
            rows = [("held-out", held)] + ([("hand-written", ood)] if ood else [])
            plot_confusions(rows, OUT_DIR / "confusion_matrices.png")


if __name__ == "__main__":
    main()