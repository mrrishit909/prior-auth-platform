"""Deterministic synthetic world: payers, versioned policies, FHIR patient bundles and 18 months of case history.

    python -m pa.seed [--patients 4000]

`build_world` is pure (no database), so the evaluation and the tests use exactly the data the demo runs on.
Dates are anchored to the day the seed runs, so "within 30 days" criteria behave the same whenever you run it.
"""
import argparse
import base64
import datetime
import hashlib
import math
import random
import uuid

from psycopg.types.json import Jsonb

from core import db

from . import catalog as cat
from . import ingestion, models, rules

ICD, LOINC, CPT, RX = (u for u in cat.SYSTEMS)
LOCAL_BY_STD = {std: local for local, std in cat.LOCAL_CODES.items()}
TENANTS = {"north": "Northside Specialty Clinic", "lake": "Lakeview Orthopedics"}
ROLES = ["coordinator", "physician", "admin"]
FIRST = "Avery Blake Casey Devon Emery Finley Harper Jordan Kendall Logan Morgan Parker Quinn Reese Rowan Sage".split()
LAST = "Abbott Barlow Castell Draper Ellery Fenwick Garrow Hollis Ingram Jessop Kirkby Lowell Merrow Norcott Oakes Pruett".split()
FILLER = ["Patient seen in clinic for follow-up.", "Medications and allergies reviewed.", "Vital signs stable.",
          "Plan of care discussed; questions answered.", "Return as needed.", "No acute distress."]
TURNAROUND_H = {"Alder Health Plan": 30, "Kestrel Mutual": 52, "Tidewater Assurance": 85}     # median hours to a decision


def token(tenant, role):
    """Demo credentials. Local development only: a real deployment issues tokens through its identity provider."""
    return f"{tenant}-{role}-demo"


def _uid(rng):
    return uuid.UUID(int=rng.getrandbits(128), version=4)


def _coding(system, code, text=None, rng=None):
    std = (cat.SYSTEMS[system], code)
    if rng and std in LOCAL_BY_STD and rng.random() < 0.15:      # some source systems send house codes
        system, code = LOCAL_BY_STD[std]
    return {"coding": [{"system": system, "code": code}], "text": text}


def note(rid, when, text):
    return {"resourceType": "DocumentReference", "id": rid, "type": {"text": "Progress note"}, "date": when.isoformat(),
            "content": [{"attachment": {"contentType": "text/plain", "data": base64.b64encode(text.encode()).decode()}}]}


def note_text(rng, concept=None, n=0):
    body = rng.sample(FILLER, 3)
    if concept and n:
        body.insert(1, "Findings: " + "; ".join(rng.sample(cat.CONCEPTS[concept], n)) + ".")
    return " ".join(body)


def _events_for(rng, rtype, rule, t, ok, rid):
    """FHIR resources that do (ok) or do not satisfy one criterion as of time t."""
    ago = lambda lo, hi: t - datetime.timedelta(days=rng.uniform(lo, hi))     # noqa: E731
    out = []
    if rtype == "prior_procedure":
        w = rule["within_days"]
        n = rule["min_count"] + rng.randint(0, 2) if ok else rng.randint(0, rule["min_count"] - 1)
        out += [{"resourceType": "Procedure", "id": f"{rid}-{k}", "code": _coding(CPT, rule["codes"][0], cat.CODE_LABELS[rule["codes"][0]], rng),
                 "performedDateTime": ago(2, w - 2).isoformat()} for k in range(n)]
        if not ok and rng.random() < 0.5:        # an old one, outside the look-back window
            out.append({"resourceType": "Procedure", "id": f"{rid}-old", "code": _coding(CPT, rule["codes"][0], None, rng),
                        "performedDateTime": ago(w + 10, w + 200).isoformat()})
    elif rtype == "medication_trial":
        days = rule["min_days"] + rng.choice([0, 7, 30]) if ok else rng.choice([0, rule["min_days"] // 2])
        code = rng.choice(rule["rxnorm"])
        if days:
            out.append({"resourceType": "MedicationRequest", "id": rid, "medicationCodeableConcept": _coding(RX, code, cat.RX_NAMES[code]),
                        "authoredOn": ago(days + 2, max(days + 3, rule["within_days"] - 5)).isoformat(),
                        "dispenseRequest": {"expectedSupplyDuration": {"value": days, "unit": "d"}}})
    elif rtype == "lab":
        w, v, op = rule["within_days"], rule["value"], rule["op"]
        good = v + rng.uniform(2, 50) if op in (">=", ">") else v - rng.uniform(0.3, 2.5)
        bad = v - rng.uniform(1, 8) if op in (">=", ">") else v + rng.uniform(0.2, 2.5)
        if ok:
            when, value = ago(1, w - 1), good
        elif rng.random() < 0.5:
            when, value = ago(w + 5, w + 90), good       # right value, stale
        else:
            when, value = ago(1, w - 1), bad             # recent, fails the threshold
        out.append({"resourceType": "Observation", "id": rid, "code": _coding(LOINC, rule["loinc"], cat.CODE_LABELS[rule["loinc"]], rng),
                    "valueQuantity": {"value": round(value, 1), "unit": "1"}, "effectiveDateTime": when.isoformat()})
    elif rtype == "note_finding":
        w = rule["within_days"]
        if ok:
            out.append(note(rid, ago(1, w - 1), note_text(rng, rule["concept"], rng.randint(2, 4))))
        elif rng.random() < 0.5:
            out.append(note(rid, ago(w + 5, w + 120), note_text(rng, rule["concept"], 3)))    # good note, too old
        else:
            out.append(note(rid, ago(1, w - 1), note_text(rng, rule["concept"], 1)))          # recent, one stray phrase
    return out


def build_policies(rng, today):
    """Two versions per payer x procedure: v2 (2025, older wording, looser thresholds) and v3 (current)."""
    payers = {name: {"id": _uid(rng), "name": name, "strictness": s} for name, s in cat.PAYERS.items()}
    policies, chunks = [], []
    for pname, payer in payers.items():
        short = pname.split()[0].upper()[:3]
        for proc, title in cat.PROCEDURES.items():
            for version, variant, strictness, start, end in [("2", 1, max(0.0, payer["strictness"] - 0.3), datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)),
                                                             ("3", 0, payer["strictness"], datetime.date(2026, 1, 1), None)]:
                pol = {"id": _uid(rng), "payer_id": payer["id"], "payer": pname, "policy_key": f"{short}-{proc}", "version": version,
                       "effective_from": start, "effective_to": end, "procedure_code": proc, "title": f"{title}: medical necessity policy",
                       "source_uri": f"policy://{short.lower()}/{proc}/v{version}", "reqs": []}
                text = [("§1", f"{pname} covers {title} (code {proc}) when all criteria in section 2 are met and documented in the member's record.")]
                for k, (rtype, code, rule, label) in enumerate(cat.requirements(proc, strictness), 1):
                    anchor = f"§2.{k}"
                    pol["reqs"].append({"id": _uid(rng), "type": rtype, "code": code, "rule": rule, "label": label, "anchor": anchor})
                    text.append((anchor, f"{label}. {cat.criterion_text(rtype, rule, variant)}"))
                text.append(("§3", "Requests must include the ordering clinician's notes, relevant results and dates of prior treatment. Incomplete requests are returned."))
                text.append(("§4", "Services that are experimental, duplicative of a recent study, or requested for screening without symptoms are not covered."))
                pol["checksum"] = hashlib.sha256("\n".join(t for _, t in text).encode()).hexdigest()
                policies.append(pol)
                chunks += [{"id": _uid(rng), "policy_id": pol["id"], "payer_id": payer["id"], "anchor": a, "text": f"{title}. {t}",
                            "current": end is None, "procedure_code": proc} for a, t in text]
    return payers, policies, chunks


def policy_for(policies, payer, proc, day):
    return next(p for p in policies if p["payer"] == payer and p["procedure_code"] == proc
                and p["effective_from"] <= day and (p["effective_to"] is None or day <= p["effective_to"]))


def build_patient(rng, i, tenant, policies, now, demo=False):
    """-> (FHIR bundle, story). The story is the authorization request this patient's chart was written around."""
    pid = f"{tenant}-{i:06d}"
    payer = "Kestrel Mutual" if demo else rng.choice(list(cat.PAYERS))
    proc = "72158" if demo else rng.choice(list(cat.PROCEDURES))
    t = now if demo else now - datetime.timedelta(days=rng.uniform(3, 540))
    pol = policy_for(policies, payer, proc, t.date())
    dob = (now - datetime.timedelta(days=365.25 * (rng.uniform(16, 20) if (proc == "95810" and rng.random() < 0.04) else rng.uniform(24, 86)))).date()
    dx = cat.PROCEDURE_DX[proc][0] if demo else rng.choice(cat.PROCEDURE_DX[proc])
    res = [{"resourceType": "Patient", "id": pid, "identifier": [{"system": "urn:mrn", "value": "MRN-DEMO-0001" if demo else f"MRN-{tenant.upper()}-{i:06d}"}],
            "birthDate": dob.isoformat(), "name": [{"family": rng.choice(LAST), "given": [rng.choice(FIRST)]}], "address": [{"city": "Springfield", "state": "FL"}]},
           {"resourceType": "Coverage", "id": f"{pid}-cov", "beneficiary": {"reference": f"Patient/{pid}"}, "payor": [{"display": payer}],
            "class": [{"value": rng.choice(cat.PLANS)}], "subscriberId": f"SUB{rng.randrange(10**9):09d}", "period": {"start": "2024-01-01"}}]
    for k, code in enumerate(rng.sample(["I10", "E11.9", "E78.5", "J45.909"], rng.randint(0, 2))):     # unrelated history
        res.append({"resourceType": "Condition", "id": f"{pid}-bg{k}", "code": _coding(ICD, code, cat.DX_LABELS[code]),
                    "recordedDate": (t - datetime.timedelta(days=rng.uniform(200, 2000))).isoformat()})
    res.append(note(f"{pid}-bgnote", t - datetime.timedelta(days=rng.uniform(5, 300)), note_text(rng)))
    if demo or rng.random() < 0.97:
        res.append({"resourceType": "Condition", "id": f"{pid}-dx", "code": _coding(ICD, dx, cat.DX_LABELS[dx]),
                    "recordedDate": (t - datetime.timedelta(days=rng.uniform(20, 200))).isoformat()})
    for k, r in enumerate(pol["reqs"]):
        # the demo chart: everything documented except the neurological examination, whose only note is too old
        ok = (r["type"] != "note_finding") if demo else rng.random() < 0.8
        if demo and r["type"] == "note_finding":
            res.append(note(f"{pid}-r{k}", t - datetime.timedelta(days=74), note_text(rng, r["rule"]["concept"], 3)))
        else:
            res += _events_for(rng, r["type"], r["rule"], t, ok, f"{pid}-r{k}")
    story = {"payer": payer, "procedure": proc, "t": t, "dx": dx, "urgent": (not demo) and rng.random() < 0.12, "policy": pol, "dob": dob}
    return {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": r} for r in res]}, story


def adjudicate(rng, story, verdicts):
    """Payer simulator for history: more unmet criteria and a stricter payer mean more denials; reviewers also err."""
    pol, s = story["policy"], cat.PAYERS[story["payer"]]
    missing = [r for r, v in zip(pol["reqs"], verdicts) if not v["met"]]
    z = 2.6 - (1.6 + 2.0 * s) * len(missing) + 0.5 * story["urgent"] + rng.gauss(0, 0.6)
    if rng.random() < 0.03 + 0.06 * s:      # a complete request denied anyway: the cases an appeal exists for
        z = -1
    if z > 0:
        return {"approved": True}
    if missing:
        reason = rng.choices(["medical_necessity", "missing_documentation", "not_covered"], [75, 20, 5])[0]
        req = rng.choice(missing)
    else:       # nothing was missing: either a non-clinical reason or the reviewer overlooked evidence
        reason = rng.choices(["medical_necessity", "not_covered", "duplicate", "coverage_terminated", "experimental"], [30, 20, 20, 20, 10])[0]
        req = rng.choice(pol["reqs"])
    code, wordings = cat.DENIAL_REASONS[reason]
    key = f"{req['type']}:{req['code']}"
    crit = rng.choice(cat.DENIAL_PARAPHRASE.get(key) or cat.DENIAL_PARAPHRASE[req["type"]])
    out = {"approved": False, "reason": reason, "code": code, "text": rng.choice(wordings).format(criterion=crit),
           "requirement": req if reason == "medical_necessity" else None}
    if rng.random() < (0.6 if reason in ("medical_necessity", "missing_documentation") else 0.1):
        p = 0.85 if (not missing and reason == "medical_necessity") else 0.35 if reason in ("medical_necessity", "missing_documentation") else 0.05
        out["appeal"] = "overturned" if rng.random() < p else "upheld"
    return out


def case_features(story, verdicts):
    reqs = story["policy"]["reqs"]
    missing = [r for r, v in zip(reqs, verdicts) if not v["met"]]
    conf = min([e[1] for v in verdicts for e in v["evidence"]] or [0.0])
    return models.features(len(reqs), len(missing), cat.PAYERS[story["payer"]], story["procedure"], story["urgent"], conf,
                           any(r["type"] == "note_finding" for r in missing), any(r["code"] == "97110" for r in missing))


def build_world(n_patients=4000, seed=7, today=None):
    rng = random.Random(seed)
    today = today or datetime.datetime.now(datetime.UTC).date()
    now = datetime.datetime.combine(today, datetime.time(15, 0), datetime.UTC)
    payers, policies, chunks = build_policies(rng, today)
    w = {"now": now, "payers": payers, "policies": policies, "chunks": chunks, "tenants": {k: {"id": _uid(rng), "name": v} for k, v in TENANTS.items()},
         "patients": [], "coverage": [], "events": [], "cases": [], "submissions": [], "denials": [], "appeals": [], "X": [], "y": [], "meta": []}
    w["actors"] = {(t, r): {"id": _uid(rng), "name": f"{r.capitalize()} ({TENANTS[t].split()[0]})"} for t in TENANTS for r in ROLES}
    for tenant, n in (("north", n_patients), ("lake", max(50, n_patients // 20))):
        tid = w["tenants"][tenant]["id"]
        for i in range(n + (tenant == "north")):
            demo = tenant == "north" and i == n
            bundle, story = build_patient(rng, i, tenant, policies, now, demo)
            p, coverage, events = ingestion.split(bundle)
            prow = ingestion.patient_row(tid, p, _uid(rng))
            w["patients"].append(prow)
            for cov in coverage:
                w["coverage"].append((_uid(rng), prow[0], payers[story["payer"]]["id"], cov["class"][0]["value"],
                                      ingestion.encrypt(cov["subscriberId"]), cov["period"]["start"], None))
            evs = [{"id": _uid(rng), "event_type": t, "code_system": sys_, "code": code, "occurred_at": at, "source_ref": ref, "payload": payload}
                   for t, sys_, code, at, ref, payload in events]
            w["events"] += [(e["id"], prow[0], e["event_type"], e["code_system"], e["code"], e["occurred_at"], e["source_ref"], Jsonb(e["payload"])) for e in evs]
            if demo:
                w["demo"] = {"patient_id": prow[0], "mrn": prow[2], "story": story}
                continue
            pol, t = story["policy"], story["t"]
            verdicts = [rules.evaluate(r["type"], r["rule"], evs, t, story["dob"]) for r in pol["reqs"]]
            cid, feats = _uid(rng), case_features(story, verdicts)
            if t > now - datetime.timedelta(days=9) :      # the open worklist: recent requests nobody has decided yet
                status = "ready" if all(v["met"] for v in verdicts) else "evidence_pending"
                w["cases"].append((cid, tid, prow[0], story["procedure"], [story["dx"]], status, "urgent" if story["urgent"] else "routine",
                                   t + datetime.timedelta(days=2 if story["urgent"] else 7), w["actors"][(tenant, "coordinator")]["id"], pol["id"], t, None, None, None, True))
                w.setdefault("open", []).append((cid, feats))
                continue
            d = adjudicate(rng, story, verdicts)
            submitted = t + datetime.timedelta(hours=rng.uniform(2, 30))
            decided = submitted + datetime.timedelta(hours=TURNAROUND_H[story["payer"]] * math.exp(rng.gauss(0, 0.5)))
            status = "approved" if d["approved"] else d.get("appeal", "denied")
            w["cases"].append((cid, tid, prow[0], story["procedure"], [story["dx"]], status, "urgent" if story["urgent"] else "routine",
                               t + datetime.timedelta(days=2 if story["urgent"] else 7), w["actors"][(tenant, "coordinator")]["id"], pol["id"], t, decided, None, None, True))
            w["submissions"].append((_uid(rng), cid, "portal", f"EXT-{rng.randrange(10**8):08d}", submitted, Jsonb({"status": "approved" if d["approved"] else "denied"}), "initial"))
            if not d["approved"]:
                w["denials"].append((_uid(rng), cid, d["code"], d["text"], decided, d["reason"], d["requirement"]["id"] if d["requirement"] else None, "seed"))
                if "appeal" in d:
                    w["appeals"].append((_uid(rng), cid, 1, "(historical appeal; text not retained)", w["actors"][(tenant, "physician")]["id"],
                                         decided + datetime.timedelta(days=rng.uniform(1, 10)), Jsonb([]), d["appeal"]))
            if tenant == "north":
                w["X"].append(feats)
                w["y"].append(int(d["approved"]))
                w["meta"].append({"t": t, "payer": story["payer"], "procedure": story["procedure"], "reason": d.get("reason"), "text": d.get("text"),
                                  "requirement": d.get("requirement"), "policy_id": pol["id"], "payer_id": payers[story["payer"]]["id"]})
    return w


def write_world(w):
    from . import evaluate
    metrics = evaluate.run(w)
    denial_texts = [(m["text"], m["reason"]) for m in w["meta"] if m["text"]]
    with db.tx() as c:
        db.many(c, "INSERT INTO tenants (id, name) VALUES (%s,%s)", [(t["id"], t["name"]) for t in w["tenants"].values()])
        db.many(c, "INSERT INTO api_tokens VALUES (%s,%s,%s,%s,%s)",
                      [(hashlib.sha256(token(t, r).encode()).hexdigest(), w["tenants"][t]["id"], a["id"], a["name"], r) for (t, r), a in w["actors"].items()])
        db.many(c, "INSERT INTO payers VALUES (%s,%s,%s)", [(p["id"], p["name"], p["strictness"]) for p in w["payers"].values()])
        for p in w["policies"]:
            c.execute("INSERT INTO payer_policies VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                      [p["id"], p["payer_id"], p["policy_key"], p["version"], p["effective_from"], p["effective_to"], p["source_uri"], p["checksum"], p["procedure_code"], p["title"]])
            db.many(c, "INSERT INTO policy_requirements VALUES (%s,%s,%s,%s,%s,%s,%s)",
                          [(r["id"], p["id"], r["type"], r["code"], Jsonb(r["rule"]), r["anchor"], r["label"]) for r in p["reqs"]])
        db.many(c, "INSERT INTO policy_chunks VALUES (%s,%s,%s,%s)", [(k["id"], k["policy_id"], k["anchor"], k["text"]) for k in w["chunks"]])
        db.copy(c, "patients", ["id", "tenant_id", "external_mrn", "dob", "encrypted_demographics"], w["patients"])
        db.copy(c, "coverage", ["id", "patient_id", "payer_id", "plan_id", "member_ref_ciphertext", "valid_from", "valid_to"], w["coverage"])
        db.copy(c, "clinical_events", ["id", "patient_id", "event_type", "code_system", "code", "occurred_at", "source_ref", "payload"], w["events"])
        db.copy(c, "auth_cases", ["id", "tenant_id", "patient_id", "procedure_code", "diagnosis_codes", "status", "priority", "due_at", "assigned_to",
                                  "policy_id", "created_at", "decided_at", "approval_likelihood", "model_version", "seeded"], w["cases"])
        db.copy(c, "payer_submissions", ["id", "case_id", "channel", "external_case_id", "submitted_at", "response_payload", "kind"], w["submissions"])
        db.copy(c, "denials", ["id", "case_id", "denial_code", "denial_text", "received_at", "normalized_reason", "requirement_id", "parser_version"], w["denials"])
        db.copy(c, "appeals", ["id", "case_id", "draft_version", "draft_text", "approved_by", "submitted_at", "citations", "outcome"], w["appeals"])
        # production models are refit on all history; the registry keeps the held-out scores and the baseline they beat
        snapshot = hashlib.sha256(repr((w["X"], w["y"])).encode()).hexdigest()[:16]
        approval = models.train_approval(w["X"], w["y"])
        for name, version, model, key in [("approval-likelihood", models.APPROVAL_VERSION, approval, "approval"),
                                          ("denial-reason", models.DENIAL_VERSION, models.train_denial(*zip(*denial_texts)), "denial")]:
            c.execute("INSERT INTO model_registry (name, version, data_snapshot, metrics, baseline, artifact) VALUES (%s,%s,%s,%s,%s,%s)",
                      [name, version, snapshot, Jsonb(metrics[key]["model"]), Jsonb(metrics[key]["baseline"]), models.dumps(model)])
        for cid, feats in w.get("open", []):
            c.execute("UPDATE auth_cases SET approval_likelihood = %s, model_version = %s WHERE id = %s",
                      [round(float(approval.predict_proba([feats])[0, 1]), 4), models.APPROVAL_VERSION, cid])
    return metrics


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--patients", type=int, default=4000)
    ap.add_argument("--if-empty", action="store_true")
    a = ap.parse_args()
    db.migrate()
    with db.tx() as c:
        if a.if_empty and c.execute("SELECT 1 FROM tenants LIMIT 1").fetchone():
            return print("already seeded")
    w = build_world(a.patients)
    write_world(w)
    print(f"seeded {len(w['patients'])} patients, {len(w['events'])} clinical events, {len(w['cases'])} cases, {len(w['policies'])} policies")
    print("demo tokens:", ", ".join(token(t, r) for t in TENANTS for r in ROLES))


if __name__ == "__main__":
    main()
