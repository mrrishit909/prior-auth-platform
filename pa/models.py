"""The two learned components and their naive baselines.

1. Denial-letter reason classifier (TF-IDF + logistic regression) vs a keyword rule.
2. Approval-likelihood model (gradient boosting, isotonic-calibrated) vs the payer x procedure base rate.
   It only orders the work queue. Nothing in the product denies or delays care on this score.
"""
import pickle
import re

import numpy as np
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline

from .catalog import DENIAL_REASONS, PROCEDURES

DENIAL_VERSION, APPROVAL_VERSION = "denial-clf-1.0.0", "approval-gb-1.0.0"
REVIEW_BELOW = 0.6     # denial-reason predictions under this confidence go to a person
CARC = {reason: code for reason, (code, _) in DENIAL_REASONS.items()}

KEYWORDS = [   # first match wins: what a quick rule-based parser would do
    ("duplicate", r"duplicate"), ("experimental", r"experimental|investigational"), ("coverage_terminated", r"terminated|eligib"),
    ("not_covered", r"not a covered|exclu"), ("missing_documentation", r"documentation|incomplete|lacks information"),
    ("medical_necessity", r"medical(ly)? necess"),
]


def keyword_reason(text):
    low = text.lower()
    return next((reason for reason, pat in KEYWORDS if re.search(pat, low)), "medical_necessity")


def train_denial(texts, labels):
    return make_pipeline(TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1),
                         LogisticRegression(C=10, max_iter=2000)).fit(texts, labels)


PROC_INDEX = {p: i for i, p in enumerate(PROCEDURES)}
FEATURES = ["n_requirements", "n_missing", "share_met", "payer_strictness", "procedure", "urgent", "min_confidence", "note_gap", "therapy_gap"]


def features(n_requirements, n_missing, payer_strictness, procedure, urgent, min_confidence, note_gap, therapy_gap):
    return [n_requirements, n_missing, 1 - n_missing / max(1, n_requirements), payer_strictness, PROC_INDEX[procedure],
            int(urgent), min_confidence, int(note_gap), int(therapy_gap)]


def train_approval(X, y):
    base = HistGradientBoostingClassifier(max_depth=3, max_iter=150, learning_rate=0.08, categorical_features=[FEATURES.index("procedure")],
                                          random_state=0)
    return CalibratedClassifierCV(base, method="isotonic", cv=3).fit(np.asarray(X, float), np.asarray(y))


def dumps(model):
    return pickle.dumps(model)


def loads(blob):
    return pickle.loads(blob)     # artifact written by our own training job into our own database
