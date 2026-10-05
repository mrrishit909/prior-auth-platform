"""Offline evaluation of the three intelligence components against naive baselines.

    python -m pa.evaluate          # rebuilds the seeded world in memory and writes docs/evaluation.md
"""
import datetime
import pathlib
import random
from collections import defaultdict

import numpy as np
from sklearn.metrics import accuracy_score, brier_score_loss, f1_score, roc_auc_score

from . import catalog as cat
from . import models, retrieval


def eval_denial(seed=3, per_cell=40):
    """Train on letter wordings 0-3 of each reason. Test twice: on fresh letters in those wordings, and on
    wordings 4-5, which the model has never seen and which avoid the obvious keywords on purpose."""
    rng = random.Random(seed)
    crit = [p for ps in cat.DENIAL_PARAPHRASE.values() for p in ps]
    data = {"train": [], "seen": [], "unseen": []}
    for reason, (_, wordings) in cat.DENIAL_REASONS.items():
        for i, w in enumerate(wordings):
            for split in (["train", "seen"] if i < 4 else ["unseen"]):
                data[split] += [(w.format(criterion=rng.choice(crit)), reason) for _ in range(per_cell)]
    clf = models.train_denial(*zip(*data["train"]))
    out = {"n_train": len(data["train"]), "n_test": len(data["unseen"]), "threshold": models.REVIEW_BELOW}
    for split in ("seen", "unseen"):
        x, y = zip(*data[split])
        proba = clf.predict_proba(x)
        pred, conf = clf.classes_[proba.argmax(1)], proba.max(1)
        base = [models.keyword_reason(t) for t in x]
        auto = conf >= models.REVIEW_BELOW
        out[split] = {"accuracy": round(accuracy_score(y, pred), 3), "macro_f1": round(f1_score(y, pred, average="macro"), 3),
                      "baseline_accuracy": round(accuracy_score(y, base), 3), "baseline_macro_f1": round(f1_score(y, base, average="macro"), 3),
                      "auto_share": round(float(auto.mean()), 3),
                      "auto_accuracy": round(accuracy_score(np.asarray(y)[auto], pred[auto]), 3) if auto.any() else None}
    out["model"] = {"accuracy_unseen_wordings": out["unseen"]["accuracy"], "accuracy_seen_wordings": out["seen"]["accuracy"]}
    out["baseline"] = {"name": "keyword rules", "accuracy_unseen_wordings": out["unseen"]["baseline_accuracy"], "accuracy_seen_wordings": out["seen"]["baseline_accuracy"]}
    return out


def eval_retrieval(w):
    """Query = how a payer reviewer words an unmet criterion; gold = that criterion's passage in the policy in force."""
    index = retrieval.Index(w["chunks"])
    queries = []
    for p in w["policies"]:
        if p["effective_to"] is None:
            for r in p["reqs"]:
                for text in cat.DENIAL_PARAPHRASE.get(f"{r['type']}:{r['code']}") or cat.DENIAL_PARAPHRASE[r["type"]]:
                    queries.append((f"{cat.PROCEDURES[p['procedure_code']]}: {text}", p, r["anchor"]))
    out = {"n_queries": len(queries), "n_passages": len(w["chunks"]), "rows": []}
    for scope in ("policy", "payer", "none"):
        for mode in ("bm25", "dense", "hybrid"):
            hit1 = rr = 0
            for q, p, anchor in queries:
                f = {"policy_id": p["id"]} if scope == "policy" else {"payer_id": p["payer_id"], "current": True} if scope == "payer" else {}
                got = index.search(q, k=10, mode=mode, **f)
                rank = next((i for i, g in enumerate(got, 1) if g["policy_id"] == p["id"] and g["anchor"] == anchor), None)
                hit1 += rank == 1
                rr += 1 / rank if rank else 0
            out["rows"].append({"filter": scope, "mode": mode, "recall_at_1": round(hit1 / len(queries), 3), "mrr": round(rr / len(queries), 3)})
    return out


def eval_approval(w):
    """Time-ordered split: fit on the first 75% of decided cases, score the most recent 25%."""
    order = np.argsort([m["t"] for m in w["meta"]])
    X, y = np.asarray(w["X"], float)[order], np.asarray(w["y"])[order]
    meta = [w["meta"][i] for i in order]
    cut = int(len(y) * 0.75)
    model = models.train_approval(X[:cut], y[:cut])
    p = model.predict_proba(X[cut:])[:, 1]
    rate = defaultdict(lambda: [0, 0])
    for m, yi in zip(meta[:cut], y[:cut]):
        rate[(m["payer"], m["procedure"])][0] += yi
        rate[(m["payer"], m["procedure"])][1] += 1
    overall = y[:cut].mean()
    b = np.array([(rate[(m["payer"], m["procedure"])][0] / rate[(m["payer"], m["procedure"])][1]) if rate[(m["payer"], m["procedure"])][1] else overall
                  for m in meta[cut:]])
    bins = []
    for lo in np.arange(0, 1, 0.2):
        sel = (p >= lo) & (p < lo + 0.2 + 1e-9)
        if sel.sum():
            bins.append({"bin": f"{lo:.1f}-{lo + 0.2:.1f}", "n": int(sel.sum()), "predicted": round(float(p[sel].mean()), 3), "observed": round(float(y[cut:][sel].mean()), 3)})
    return {"n_train": cut, "n_test": len(y) - cut, "approval_rate_test": round(float(y[cut:].mean()), 3),
            "model": {"auc": round(roc_auc_score(y[cut:], p), 3), "brier": round(brier_score_loss(y[cut:], p), 4)},
            "baseline": {"name": "payer x procedure approval rate", "auc": round(roc_auc_score(y[cut:], b), 3), "brier": round(brier_score_loss(y[cut:], b), 4)},
            "calibration": bins}


def gap_lift(w):
    """Which documentation gap hurts most: denial rate when a criterion type is missing vs when nothing is missing."""
    names = models.FEATURES
    X, y = np.asarray(w["X"], float), np.asarray(w["y"])
    none = 1 - y[X[:, names.index("n_missing")] == 0].mean()
    rows = [{"gap": "nothing missing", "n": int((X[:, names.index("n_missing")] == 0).sum()), "denial_rate": round(float(none), 3)}]
    for col, label in (("note_gap", "clinical note missing"), ("therapy_gap", "physical therapy missing")):
        sel = X[:, names.index(col)] == 1
        rows.append({"gap": label, "n": int(sel.sum()), "denial_rate": round(float(1 - y[sel].mean()), 3)})
    return rows


def run(w):
    return {"denial": eval_denial(), "retrieval": eval_retrieval(w), "approval": eval_approval(w), "gaps": gap_lift(w)}


def report(m, n_patients):
    d, r, a = m["denial"], m["retrieval"], m["approval"]
    lines = [
        "# Evaluation", "",
        f"Generated by `python -m pa.evaluate` on the seeded synthetic world ({n_patients} patients). All data is synthetic, so these numbers show",
        "that each component beats its naive baseline on the planted structure. They are not evidence of performance on real payer mail or real charts.", "",
        "## 1. Denial-letter reason classifier", "",
        f"Six reasons, six letter wordings each. Trained on wordings 1-4 ({d['n_train']} letters). Wordings 5-6 are never seen in training and avoid",
        "the obvious keywords on purpose (\"an exact copy of this request\" instead of \"duplicate\"), which is the hard case for any parser.", "",
        "| Test letters | Model accuracy | Model macro F1 | Keyword-rule accuracy | Keyword-rule macro F1 |", "|---|---|---|---|---|",
        f"| Seen wordings, new content | {d['seen']['accuracy']} | {d['seen']['macro_f1']} | {d['seen']['baseline_accuracy']} | {d['seen']['baseline_macro_f1']} |",
        f"| Unseen wordings | {d['unseen']['accuracy']} | {d['unseen']['macro_f1']} | {d['unseen']['baseline_accuracy']} | {d['unseen']['baseline_macro_f1']} |", "",
        f"Because unseen wording is where it fails, a prediction below {d['threshold']} confidence is not trusted: the denial is flagged `needs_review` and a person",
        f"picks the reason. On unseen wordings {d['unseen']['auto_share']:.0%} of letters clear the threshold, and those are {d['unseen']['auto_accuracy']} accurate;",
        f"on seen wordings {d['seen']['auto_share']:.0%} clear it at {d['seen']['auto_accuracy']}.", "",
        "## 2. Policy passage retrieval", "",
        f"{r['n_queries']} queries (a reviewer's paraphrase of an unmet criterion) against {r['n_passages']} policy passages. Gold = the criterion's passage in the policy in force.", "",
        "| Metadata filter | Ranker | Recall@1 | MRR |", "|---|---|---|---|"]
    lines += [f"| {x['filter']} | {x['mode']} | {x['recall_at_1']} | {x['mrr']} |" for x in r["rows"]]
    lines += ["", "With no filter the same criterion exists in three payers' policies and two versions, so the exact passage is ambiguous by construction:",
              "the payer / plan / code filter is what makes the answer citable. `dense` is latent semantic analysis, not a neural embedding model.", "",
              "## 3. Approval-likelihood model (work-queue ordering only)", "",
              f"Time-ordered split: fitted on the first {a['n_train']} decided cases, scored on the latest {a['n_test']} (approval rate {a['approval_rate_test']}).", "",
              "| | AUC | Brier score |", "|---|---|---|",
              f"| Calibrated gradient boosting (`{models.APPROVAL_VERSION}`) | {a['model']['auc']} | {a['model']['brier']} |",
              f"| Baseline: {a['baseline']['name']} | {a['baseline']['auc']} | {a['baseline']['brier']} |", "",
              "Calibration on the test cases:", "", "| Predicted band | Cases | Mean predicted | Observed approval |", "|---|---|---|---|"]
    lines += [f"| {b['bin']} | {b['n']} | {b['predicted']} | {b['observed']} |" for b in a["calibration"]]
    lines += ["", "## 4. Which documentation gap costs most", "", "| Chart state at submission | Cases | Denial rate |", "|---|---|---|"]
    lines += [f"| {g['gap']} | {g['n']} | {g['denial_rate']} |" for g in m["gaps"]]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    from . import seed
    world = seed.build_world(today=datetime.date(2026, 10, 1))
    out = pathlib.Path(__file__).resolve().parent.parent / "docs" / "evaluation.md"
    out.write_text(report(run(world), len(world["patients"])))
    print(out.read_text())
