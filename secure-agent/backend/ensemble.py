"""Ensemble over the five base classifier pipelines (svm, logreg, nb, rf, xgb).

Two combination modes:
    "mean"   soft vote: average of the five P(jailbreak)
    "stack"  meta-model: a small LogisticRegression over logit(P) of each base
             model. Its per-model weights act as calibration + weighting in one
             step (e.g. it can learn to trust naive Bayes less).

This lives in backend/ (not in the training script) on purpose: the trained
object is pickled with a reference to this class, so the server must be able to
import it as `backend.ensemble` when it loads ml/models/ensemble_injection.joblib.

It exposes `classes_` and `predict_proba` like an sklearn classifier, so the
existing gate code (backend/svm_gate.py) can use it unchanged.
"""

import numpy as np

EPS = 1e-4  # clip before logit so extreme probabilities (naive Bayes) stay finite


def to_logit(p) -> np.ndarray:
    p = np.clip(np.asarray(p, dtype=float), EPS, 1 - EPS)
    return np.log(p / (1 - p))


class StackedEnsemble:
    classes_ = np.array([0, 1])  # 0 = benign, 1 = jailbreak

    def __init__(self, names, pipelines, meta, mode: str = "stack"):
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