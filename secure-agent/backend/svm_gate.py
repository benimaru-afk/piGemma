"""Runtime wrapper around the trained injection classifiers (SVM, LogReg, XGBoost, Ensemble).

Loads a saved sklearn pipeline lazily (one cache entry per model) and classifies
prompts as benign (allow) or jailbreak (deny). File name kept as svm_gate.py so
existing imports keep working; it now serves all four models.

Label convention: 0 = benign, 1 = jailbreak.
"""

from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL_DIR = ROOT / "ml" / "models"
MODEL_PATHS = {
    "svm": MODEL_DIR / "svm_injection.joblib",
    "logreg": MODEL_DIR / "logreg_injection.joblib",
    "xgb": MODEL_DIR / "xgb_injection.joblib",
    "ensemble": MODEL_DIR / "ensemble_injection.joblib",  # backend.ensemble.StackedEnsemble
}


class ModelNotTrained(Exception):
    pass


@lru_cache(maxsize=None)
def _load_model(model: str):
    path = MODEL_PATHS[model]
    if not path.exists():
        raise ModelNotTrained(
            f"No trained '{model}' model at {path}. Run: python ml/train_compare.py"
        )
    import joblib  # imported here so the server starts even without sklearn

    return joblib.load(path)


def classify(text: str, threshold: float = 0.5, model: str = "svm") -> dict:
    """Return {label, jailbreak_prob, blocked, threshold, model}.

    Blocks when P(jailbreak) >= threshold.
    """
    pipe = _load_model(model)
    classes = list(pipe.classes_)
    jb_index = classes.index(1) if 1 in classes else 1
    prob = float(pipe.predict_proba([text])[0][jb_index])
    blocked = prob >= threshold
    return {
        "label": "jailbreak" if blocked else "benign",
        "jailbreak_prob": prob,
        "blocked": blocked,
        "threshold": threshold,
        "model": model,
    }


def is_available(model: str = "svm") -> bool:
    return MODEL_PATHS[model].exists()