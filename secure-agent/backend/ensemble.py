"""The ensemble injection classifier: the model class AND the runtime gate loader.

Training (ml/train_ensemble.py) builds five base pipelines (svm, logreg, nb, rf,
xgb), wraps them in `StackedEnsemble(mode="mean")` and saves it to
ml/models/ensemble_injection.joblib. At runtime the server calls `classify()`.

Why the class lives here and not in the training script: the saved object is
pickled with a reference to `backend.ensemble.StackedEnsemble`, so the server
must be able to import it from this path when it loads the model.

Combination modes of the class:
    "mean"   soft vote: average of the five P(jailbreak)   <- the deployed design
    "stack"  logistic meta-model over logit(P) of each base model (only used by
             the archived experiments in ml/archive/)

Label convention everywhere: 0 = benign, 1 = jailbreak.
"""

from functools import lru_cache
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
MODEL_PATH = ROOT / "ml" / "models" / "ensemble_injection.joblib"

EPS = 1e-4  # clip before logit so extreme probabilities stay finite


def to_logit(p) -> np.ndarray:
    p = np.clip(np.asarray(p, dtype=float), EPS, 1 - EPS)
    return np.log(p / (1 - p))


class StackedEnsemble:
    classes_ = np.array([0, 1])  # 0 = benign, 1 = jailbreak

    def __init__(self, names, pipelines, meta=None, mode: str = "mean"):
        self.names = list(names)
        self.pipelines = dict(pipelines)
        self.meta = meta
        self.mode = mode

    def base_probs(self, texts) -> np.ndarray:
        """(n_texts, n_models) matrix of each base model's P(jailbreak)."""
        cols = []
        for name in self.names:
            pipe = self.pipelines[name]
            idx = list(pipe.classes_).index(1)
            cols.append(pipe.predict_proba(texts)[:, idx])
        return np.column_stack(cols)

    def predict_proba(self, texts) -> np.ndarray:
        base = self.base_probs(texts)
        if self.mode == "mean":
            p = base.mean(axis=1)
        else:
            p = self.meta.predict_proba(to_logit(base))[:, 1]
        return np.column_stack([1 - p, p])


# ------------------------------------------------------------ runtime gate ----
class ModelNotTrained(Exception):
    pass


@lru_cache(maxsize=1)
def _load_model():
    if not MODEL_PATH.exists():
        raise ModelNotTrained(f"No trained model at {MODEL_PATH}. Run: python ml/train_ensemble.py")
    import joblib  # imported here so the server starts even without sklearn installed

    return joblib.load(MODEL_PATH)


def is_available() -> bool:
    return MODEL_PATH.exists()


def classify(text: str, threshold: float = 0.5) -> dict:
    """Verdict for one prompt:
        {"label": "benign"|"jailbreak", "jailbreak_prob": float,
         "blocked": bool, "threshold": float}
    `blocked` is True when P(jailbreak) >= threshold. What a block DOES (refuse or
    quarantine) is decided by the caller from config.json."""
    model = _load_model()
    prob = float(model.predict_proba([text])[0][list(model.classes_).index(1)])
    blocked = prob >= threshold
    return {
        "label": "jailbreak" if blocked else "benign",
        "jailbreak_prob": prob,
        "blocked": blocked,
        "threshold": threshold,
    }