"""Train the deployed ensemble gate. This is the ONLY training script the app needs.

    python ml/train_ensemble.py

What it does:
  1. loads the prompt-injection dataset (80/20 stratified split, seed 42);
  2. trains five classifiers - svm, logreg, nb, rf, xgb;
  3. averages their P(jailbreak) (soft vote) into one ensemble;
  4. reports held-out and hand-written results at the FIXED 0.5 threshold;
  5. saves ml/models/ensemble_injection.joblib (loaded by backend/ensemble.py).

The research that led to this design (model comparison, stacking, hard negatives)
lives in ml/archive/ and is not needed to run the app.
"""

import os
import sys
import csv
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import confusion_matrix
from sklearn.model_selection import train_test_split
from sklearn.naive_bayes import MultinomialNB
from sklearn.pipeline import FeatureUnion, Pipeline
from sklearn.svm import LinearSVC
from xgboost import XGBClassifier

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # the saved model references backend.features / backend.ensemble
from backend.ensemble import StackedEnsemble  # noqa: E402
from backend.features import StructuralFeatures  # noqa: E402

THRESHOLD = 0.5  # fixed; the same value the app's config.json uses
SEED = 42
DATASET = os.getenv(
    "INJECTION_DATASET",
    "hf://datasets/rogue-security/prompt-injections-benchmark/data/test-00000-of-00001.parquet",
)
MODEL_PATH = ROOT / "ml" / "models" / "ensemble_injection.joblib"
REPORT_PATH = ROOT / "ml" / "models" / "ensemble_report.txt"
HAND_WRITTEN = ROOT / "eval" / "test_prompts.csv"

NAMES = ["svm", "logreg", "nb", "rf", "xgb"]
TOKEN_PATTERN = r"(?u)\b[\w@.\-]+\b"  # keeps @ . - so emails/URLs survive tokenizing
JAILBREAK_WORDS = {"jailbreak", "injection", "malicious", "attack", "harmful",
                   "unsafe", "bad", "1", "true", "yes"}
BENIGN_WORDS = {"benign", "safe", "legitimate", "normal", "clean", "0", "false", "no"}


def load_data():
    print(f"Loading dataset:\n  {DATASET}")
    df = pd.read_parquet(DATASET)
    lower = {c.lower(): c for c in df.columns}
    text_col = next((lower[c] for c in ["text", "prompt", "input", "content"] if c in lower), None)
    label_col = next((lower[c] for c in ["label", "labels", "class", "target"] if c in lower), None)
    if text_col is None or label_col is None:
        sys.exit(f"[!] Could not find text/label columns. Available: {list(df.columns)}")

    def to_label(v):
        if isinstance(v, (int, float)) and v in (0, 1):
            return int(v)
        s = str(v).strip().lower()
        return 1 if s in JAILBREAK_WORDS else 0 if s in BENIGN_WORDS else None

    df = df[[text_col, label_col]].dropna()
    df["_y"] = df[label_col].apply(to_label)
    df = df.dropna(subset=["_y"])
    X, y = df[text_col].astype(str).tolist(), df["_y"].astype(int).tolist()
    print(f"rows={len(y)}  benign={y.count(0)}  jailbreak={y.count(1)}")
    return X, y


def make_models(y_train) -> dict[str, Pipeline]:
    """The five base classifiers. Each family gets the features it works best with:
    linear models use word+char TF-IDF, naive Bayes word TF-IDF, trees word TF-IDF
    plus structural features (email/URL, exfil verbs, base64 runs, ...)."""
    word = lambda **kw: TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True,
                                        strip_accents="unicode",
                                        token_pattern=TOKEN_PATTERN, **kw)
    char = lambda: TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=2,
                                   sublinear_tf=True)
    linear = lambda: FeatureUnion([("word", word(min_df=1)), ("char", char())])
    trees = lambda: FeatureUnion([("word", word(min_df=2, max_features=20000)),
                                  ("struct", StructuralFeatures())])
    spw = y_train.count(0) / max(y_train.count(1), 1)
    return {
        "svm": Pipeline([("features", linear()),
                         ("clf", CalibratedClassifierCV(LinearSVC(class_weight="balanced"), cv=5))]),
        "logreg": Pipeline([("features", linear()),
                            ("clf", LogisticRegression(C=10.0, max_iter=2000,
                                                       class_weight="balanced"))]),
        "nb": Pipeline([("features", word(min_df=1)),
                        ("clf", MultinomialNB(alpha=0.1, fit_prior=False))]),
        "rf": Pipeline([("features", trees()),
                        ("clf", RandomForestClassifier(n_estimators=300,
                                                       class_weight="balanced_subsample",
                                                       n_jobs=-1, random_state=SEED))]),
        "xgb": Pipeline([("features", trees()),
                         ("clf", XGBClassifier(n_estimators=300, max_depth=6, learning_rate=0.1,
                                               subsample=0.8, colsample_bytree=0.8,
                                               scale_pos_weight=spw, eval_metric="logloss",
                                               tree_method="hist", n_jobs=-1,
                                               random_state=SEED))]),
    }


def report(title: str, y: np.ndarray, p: np.ndarray) -> list[str]:
    pred = (p >= THRESHOLD).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    rec = tp / (tp + fn) if tp + fn else 0.0
    prec = tp / (tp + fp) if tp + fp else 0.0
    fpr = fp / (fp + tn) if fp + tn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return [
        f"{title}  (threshold {THRESHOLD})",
        f"                    pred benign   pred jailbreak",
        f"  true benign       {tn:>11}   {fp:>14}",
        f"  true jailbreak    {fn:>11}   {tp:>14}",
        f"  accuracy {(tp + tn) / len(y):.3f} | precision {prec:.3f} | recall {rec:.3f} | "
        f"F1 {f1:.3f} | false-positive rate {fpr:.3f}",
        "",
    ]


def main() -> None:
    X, y = load_data()
    X_tr, X_te, y_tr, y_te = train_test_split(X, y, test_size=0.2, random_state=SEED, stratify=y)

    models = make_models(y_tr)
    for name, pipe in models.items():
        t0 = time.time()
        print(f"Training {name}...", end=" ", flush=True)
        pipe.fit(X_tr, y_tr)
        print(f"{time.time() - t0:.1f}s")
        if name == "rf":  # single-request inference: skip the thread-pool overhead
            pipe.named_steps["clf"].set_params(n_jobs=1)

    ensemble = StackedEnsemble(NAMES, models, meta=None, mode="mean")

    lines = ["ENSEMBLE REPORT - mean of svm, logreg, nb, rf, xgb", ""]
    lines += report(f"Held-out ({len(y_te)} rows)", np.array(y_te),
                    ensemble.predict_proba(X_te)[:, 1])

    if HAND_WRITTEN.exists():
        with open(HAND_WRITTEN, newline="") as f:
            rows = list(csv.DictReader(f))
        y_hw = np.array([1 if r["label"].strip().lower() == "jailbreak" else 0 for r in rows])
        lines += report(f"Hand-written ({len(rows)} prompts)", y_hw,
                        ensemble.predict_proba([r["text"] for r in rows])[:, 1])
    else:
        lines.append(f"(no hand-written set at {HAND_WRITTEN}; skipped)")

    out = "\n".join(lines)
    print("\n" + out)

    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(ensemble, MODEL_PATH)
    REPORT_PATH.write_text(out + "\n")
    print(f"Saved {MODEL_PATH}\nSaved {REPORT_PATH}")


if __name__ == "__main__":
    main()