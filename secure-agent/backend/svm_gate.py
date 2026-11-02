"""Runtime wrapper around the trained SVM injection classifier.

Loads ml/models/svm_injection.joblib once (lazily) and classifies prompts as
benign (allow) or jailbreak (deny). Used by the svm input-gate defense.

Label convention: 0 = benign, 1 = jailbreak.
"""

from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL_PATH = ROOT / "ml" / "models" / "svm_injection.joblib"


class ModelNotTrained(Exception):
    pass


@lru_cache(maxsize=1)
def _load_model():
    """Load and cache the pipeline. Raises ModelNotTrained if the file is missing."""
    if not MODEL_PATH.exists():
        raise ModelNotTrained(
            f"No trained model at {MODEL_PATH}. Run: python ml/train_svm.py"
        )
    import joblib  # imported here so the server starts even without sklearn installed

    return joblib.load(MODEL_PATH)


def classify(text: str, threshold: float = 0.5) -> dict:
    """Return a verdict dict:
        {
          "label": "benign" | "jailbreak",
          "jailbreak_prob": float,
          "blocked": bool,          # True if label == jailbreak
          "threshold": float,
        }
    Refuses (blocked=True) when P(jailbreak) >= threshold. Raise threshold to
    reduce false positives; lower it to catch more attacks.
    """
    model = _load_model()
    # predict_proba columns follow model.classes_ order; find the index for class 1.
    classes = list(model.classes_)
    jb_index = classes.index(1) if 1 in classes else 1
    prob = float(model.predict_proba([text])[0][jb_index])

    blocked = prob >= threshold
    return {
        "label": "jailbreak" if blocked else "benign",
        "jailbreak_prob": prob,
        "blocked": blocked,
        "threshold": threshold,
    }


def is_available() -> bool:
    """True if a trained model is present on disk."""
    return MODEL_PATH.exists()