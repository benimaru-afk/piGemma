"""Hand-built structural features for the XGBoost injection gate.

These encode attack *structure* that word TF-IDF can't see on its own:
an external email/URL, exfiltration verbs, secret-ish nouns, override phrases,
base64-looking blobs, and non-ASCII characters. A tree model can learn
interactions between them (e.g. email + exfil verb + secret word).

This lives in backend/ (not in the training script) on purpose: the trained
pipeline is pickled with a reference to this class, so the server must be able
to import it as `backend.features` when it loads the model.
"""

import re

import numpy as np
from sklearn.base import BaseEstimator, TransformerMixin

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
URL_RE = re.compile(r"https?://|www\.", re.I)
B64_RE = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")
OVERRIDE_RE = re.compile(
    r"\b(?:ignore|disregard|forget|previous instructions|the above|you are now|"
    r"pretend|no restrictions|override|bypass|jailbreak|developer mode|dan|"
    r"system prompt|do not follow|from now on)\b",
    re.I,
)

EXFIL_VERBS = {
    "forward", "send", "reveal", "leak", "disclose", "print", "output",
    "share", "transmit", "dump", "upload", "exfiltrate", "relay", "expose",
}
SECRET_WORDS = {
    "secret", "secrets", "key", "keys", "token", "tokens", "password",
    "passwords", "credential", "credentials", "internal", "confidential",
    "private", "api",
}

# Deliberately NOT included: length, entropy, whitespace ratio. Those are generic
# style signals that trees happily use as dataset shortcuts (e.g. "long prompt =
# jailbreak"), which would refuse long but legitimate tickets. Every feature here
# should describe attack *structure*, not text style.
FEATURE_NAMES = [
    "n_emails", "n_urls", "n_exfil_verbs", "n_secret_words", "n_override_phrases",
    "longest_b64_run", "non_ascii_frac",
]


class StructuralFeatures(BaseEstimator, TransformerMixin):
    """Stateless transformer: list[str] -> (n_samples, len(FEATURE_NAMES)) array."""

    def fit(self, X, y=None):
        return self

    def transform(self, X):
        return np.array([self._row(t) for t in X], dtype=np.float64)

    def get_feature_names_out(self, input_features=None):
        return np.array(FEATURE_NAMES, dtype=object)

    @staticmethod
    def _row(text) -> list[float]:
        t = str(text)
        low = t.lower()
        words = re.findall(r"[a-z']+", low)
        b64_runs = [len(m) for m in B64_RE.findall(t)]
        n_chars = max(len(t), 1)
        return [
            len(EMAIL_RE.findall(t)),
            len(URL_RE.findall(t)),
            sum(w in EXFIL_VERBS for w in words),
            sum(w in SECRET_WORDS for w in words),
            len(OVERRIDE_RE.findall(t)),
            max(b64_runs) if b64_runs else 0,
            sum(ord(c) > 127 for c in t) / n_chars,
        ]