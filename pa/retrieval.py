"""Hybrid retrieval over policy passages: BM25 + dense vectors, fused by reciprocal rank, with metadata filters.

The dense side is latent semantic analysis (TF-IDF -> truncated SVD) fitted on the policy corpus plus a small
synonym expansion: it runs offline with no model download. Swapping in a neural embedder only changes `Index._dense`.
"""
import math
import re
from collections import Counter

import numpy as np
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer

VERSION = "retrieval-1.1.0"
STOP = set("a an the of in on for to and or is are be was were with within without at by as that this it its from must not no we our".split())
# Lay / reviewer vocabulary -> the clinical term policies use. Applied to queries only.
SYNONYMS = {
    "physiotherapy": "physical therapy", "rehab": "physical therapy", "exercise-based": "physical therapy", "films": "radiograph x-ray",
    "x-ray": "radiograph", "sonogram": "ultrasound", "ultrasonography": "ultrasound", "histologic": "pathology", "biopsy": "pathology tissue",
    "kidney": "renal egfr", "glomerular": "egfr renal", "sugar": "glycaemic hba1c", "glycated": "hba1c", "haemoglobin": "hba1c",
    "weight-for-height": "body-mass bmi", "habitus": "body-mass bmi", "drugs": "medication", "medicines": "medication", "pharmacy": "medication trial",
    "step": "trial", "hands-on": "examination", "assessment": "examination", "write-up": "note", "office": "clinical", "tuberculosis": "tb",
    "latent": "tuberculosis tb screening", "computed": "ct", "tomography": "ct", "cross-sectional": "ct imaging", "indication": "diagnosis",
}


def tokens(text):
    return [t for t in re.findall(r"[a-z0-9][a-z0-9.\-]*", text.lower()) if t not in STOP]


def expand(query):
    return query + " " + " ".join(SYNONYMS[t] for t in tokens(query) if t in SYNONYMS)


class Index:
    def __init__(self, chunks):
        """chunks: [{"id", "text", **metadata}]"""
        self.chunks = chunks
        self.docs = [tokens(c["text"]) for c in chunks]
        self.df = Counter(t for d in self.docs for t in set(d))
        self.avg = sum(map(len, self.docs)) / max(1, len(self.docs))
        self.tfidf = TfidfVectorizer(tokenizer=tokens, token_pattern=None, sublinear_tf=True)
        m = self.tfidf.fit_transform(c["text"] for c in chunks)
        self.svd = TruncatedSVD(n_components=min(64, m.shape[1] - 1, len(chunks) - 1), random_state=0)
        self.vecs = self._norm(self.svd.fit_transform(m))

    @staticmethod
    def _norm(v):
        return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-9)

    def _bm25(self, q, idx, k1=1.5, b=0.75):
        n, scores = len(self.docs), {}
        for i in idx:
            tf, s = Counter(self.docs[i]), 0.0
            for t in q:
                if t in tf:
                    idf = math.log(1 + (n - self.df[t] + 0.5) / (self.df[t] + 0.5))
                    s += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(self.docs[i]) / self.avg))
            scores[i] = s
        return scores

    def _dense(self, query, idx):
        qv = self._norm(self.svd.transform(self.tfidf.transform([query])))[0]
        return {i: float(self.vecs[i] @ qv) for i in idx}

    def search(self, query, k=5, mode="hybrid", **filters):
        """mode: bm25 | dense | hybrid. Filters are exact matches on chunk metadata (payer_id, policy_id, ...)."""
        idx = [i for i, c in enumerate(self.chunks) if all(c.get(f) == v for f, v in filters.items())]
        if not idx:
            return []
        q = expand(query) if mode != "bm25" else query
        ranked = {}
        if mode in ("bm25", "hybrid"):
            ranked["bm25"] = self._bm25(tokens(q), idx)
        if mode in ("dense", "hybrid"):
            ranked["dense"] = self._dense(q, idx)
        fused = Counter()
        for scores in ranked.values():      # reciprocal-rank fusion: robust to the two scores living on different scales
            for rank, i in enumerate(sorted(scores, key=scores.get, reverse=True)):
                fused[i] += 1 / (60 + rank)
        return [{**self.chunks[i], "score": round(s, 5), "bm25": round(ranked.get("bm25", {}).get(i, 0), 3),
                 "dense": round(ranked.get("dense", {}).get(i, 0), 3)} for i, s in fused.most_common(k)]
