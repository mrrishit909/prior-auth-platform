"""Public API (modular monolith). The logical services of the blueprint are the sections of this file:
clinical-ingestion, policy-indexer, case-orchestrator + evidence-engine, payer channel, appeals-service, analytics.

    uvicorn pa.api:app          python -m core.jobs pa.api      # the worker
"""
import datetime
import uuid

from fastapi import Depends, Header
from fastapi.encoders import jsonable_encoder
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from core import audit, db, jobs
from core.app import Ctx, Problem, create_app, run

from . import appeal as appeal_mod
from . import catalog as cat
from . import ingestion, models, retrieval, rules

ALL = {"cases:read", "cases:write", "clinical:write", "denials:write", "appeals:approve", "jobs:read", "analytics:read", "policies:read", "audit:read"}
PERMISSIONS = {
    "coordinator": ALL - {"appeals:approve", "audit:read"},       # prepares and submits; cannot sign a clinical appeal
    "physician": {"cases:read", "appeals:approve", "jobs:read", "policies:read"},
    "admin": ALL - {"appeals:approve"},
}
app = create_app("prior-auth-platform", PERMISSIONS)
auth = app.state.auth
IdemKey = Header(None, alias="Idempotency-Key")
OPEN = ("draft", "evidence_pending", "ready")
_cache = {}


def utcnow():
    return datetime.datetime.now(datetime.UTC)


def index():
    """Policy passages are global reference data and small: build the hybrid index once per process."""
    if "index" not in _cache:
        with db.tx() as c:
            _cache["index"] = retrieval.Index(c.execute("""
                SELECT k.id, k.policy_id, k.anchor, k.text, p.payer_id, p.procedure_code, p.policy_key, p.version, p.source_uri,
                       p.effective_to IS NULL AS current FROM policy_chunks k JOIN payer_policies p ON p.id = k.policy_id ORDER BY k.id""").fetchall())
    return _cache["index"]


def model(name):
    if name not in _cache:
        with db.tx() as c:
            row = c.execute("SELECT version, artifact FROM model_registry WHERE name = %s AND state = 'production' ORDER BY created_at DESC LIMIT 1", [name]).fetchone()
        _cache[name] = (row["version"], models.loads(row["artifact"]))
    return _cache[name]


# ---------------------------------------------------------------- shared reads

CASE_SQL = """
SELECT a.*, p.external_mrn AS mrn, p.dob, y.name AS payer, y.strictness, pol.policy_key, pol.version AS policy_version, pol.source_uri, pol.title AS policy_title,
       (SELECT external_case_id FROM payer_submissions s WHERE s.case_id = a.id ORDER BY submitted_at LIMIT 1) AS external_case_id
  FROM auth_cases a JOIN patients p ON p.id = a.patient_id JOIN payer_policies pol ON pol.id = a.policy_id JOIN payers y ON y.id = pol.payer_id
 WHERE a.id = %s"""


def get_case(c, case_id, lock=False):
    case = c.execute(CASE_SQL + (" FOR UPDATE OF a" if lock else ""), [case_id]).fetchone()      # RLS hides other tenants' cases: they 404
    if not case:
        raise Problem(404, "case_not_found")
    case["procedure"] = cat.PROCEDURES[case["procedure_code"]]
    return case


def case_view(case):
    keep = ("id", "status", "priority", "due_at", "mrn", "procedure_code", "procedure", "diagnosis_codes", "payer", "created_at", "decided_at", "external_case_id")
    return {**{k: case[k] for k in keep},
            "policy": {"key": case["policy_key"], "version": case["policy_version"], "source_uri": case["source_uri"], "title": case["policy_title"]},
            "approval_likelihood": {"value": case["approval_likelihood"], "model_version": case["model_version"],
                                    "use": "orders the work queue only; never used to deny or delay a request"}}


def patient_events(c, patient_id):
    return c.execute("SELECT id, event_type, code_system, code, occurred_at, source_ref, payload FROM clinical_events WHERE patient_id = %s", [patient_id]).fetchall()


def assess(c, case):
    """Every criterion of the case's policy, judged against the chart as it stands now."""
    reqs = c.execute("""SELECT r.*, k.text FROM policy_requirements r JOIN policy_chunks k ON k.policy_id = r.policy_id AND k.anchor = r.citation_anchor
                         WHERE r.policy_id = %s ORDER BY r.citation_anchor""", [case["policy_id"]]).fetchall()
    events = patient_events(c, case["patient_id"])
    return [(r, rules.evaluate(r["requirement_type"], r["rule_json"], events, utcnow(), case["dob"])) for r in reqs]


def refresh_evidence(c, case):
    """evidence-engine: rewrite the proposed (not yet accepted) evidence links, then re-derive status and queue score."""
    judged = assess(c, case)
    kept = {(e["requirement_id"], e["clinical_event_id"]) for e in
            c.execute("SELECT requirement_id, clinical_event_id FROM case_evidence WHERE case_id = %s AND accepted_at IS NOT NULL", [case["id"]])}
    c.execute("DELETE FROM case_evidence WHERE case_id = %s AND accepted_at IS NULL", [case["id"]])
    for r, v in judged:
        for ev, conf, why in v["evidence"]:
            if (r["id"], ev and ev["id"]) not in kept:
                c.execute("INSERT INTO case_evidence (id, case_id, requirement_id, clinical_event_id, confidence, rationale) VALUES (%s,%s,%s,%s,%s,%s)",
                          [uuid.uuid7(), case["id"], r["id"], ev and ev["id"], conf, why])
    missing = [r for r, v in judged if not v["met"]]
    conf = min([e[1] for _, v in judged for e in v["evidence"]] or [0.0])
    version, clf = model("approval-likelihood")
    x = models.features(len(judged), len(missing), float(case["strictness"]), case["procedure_code"], case["priority"] == "urgent", conf,
                        any(r["requirement_type"] == "note_finding" for r in missing), any(r["canonical_code"] == "97110" for r in missing))
    case["approval_likelihood"], case["model_version"] = round(float(clf.predict_proba([x])[0, 1]), 4), version
    if case["status"] in OPEN:
        case["status"] = "evidence_pending" if missing else "ready"
    c.execute("UPDATE auth_cases SET status = %s, approval_likelihood = %s, model_version = %s WHERE id = %s",
              [case["status"], case["approval_likelihood"], version, case["id"]])
    return judged


def requirements_view(c, case):
    judged = assess(c, case)
    links = c.execute("""SELECT e.id, e.requirement_id, e.confidence, e.rationale, e.accepted_at, v.source_ref, v.event_type, v.occurred_at
                           FROM case_evidence e LEFT JOIN clinical_events v ON v.id = e.clinical_event_id WHERE e.case_id = %s ORDER BY v.occurred_at DESC""", [case["id"]]).fetchall()
    out = []
    for r, v in judged:
        mine = [e for e in links if e["requirement_id"] == r["id"]]
        out.append({"requirement_id": r["id"], "label": r["label"], "type": r["requirement_type"], "rule": r["rule_json"],
                    "citation": {"policy": case["policy_key"], "version": case["policy_version"], "anchor": r["citation_anchor"], "source_uri": case["source_uri"], "text": r["text"]},
                    "status": "met" if v["met"] else "missing", "gap": v["gap"], "accepted": bool(mine) and all(e["accepted_at"] for e in mine),
                    "evidence": [{k: e[k] for k in ("id", "confidence", "rationale", "accepted_at", "source_ref", "event_type", "occurred_at")} for e in mine]})
    return {"case_id": case["id"], "status": case["status"], "rules_version": rules.VERSION, "met": sum(x["status"] == "met" for x in out), "total": len(out), "requirements": out}


# ---------------------------------------------------------------- clinical-ingestion

@app.post("/v1/clinical/bundles", status_code=201, tags=["clinical-ingestion"], summary="Ingest a FHIR R4 bundle (idempotent by resource id)")
def ingest(bundle: dict, ctx: Ctx = Depends(auth("clinical:write")), idem: str | None = IdemKey):
    def work(c):
        payer_ids = {p["name"]: p["id"] for p in c.execute("SELECT id, name FROM payers")}
        try:
            out = ingestion.ingest_bundle(c, ctx.tenant_id, bundle, payer_ids)
        except (ValueError, KeyError, TypeError) as e:
            raise Problem(422, "invalid_bundle", str(e)) from e
        audit.record(c, ctx, "clinical.ingested", "patient", out["patient_id"], {"events_added": out["events_added"]})
        return 201, out
    return run(ctx, idem, bundle, work)


# ---------------------------------------------------------------- policy-indexer

@app.get("/v1/policies/search", tags=["policy-indexer"], summary="Hybrid (BM25 + dense) search over policy passages with payer / procedure filters")
def policy_search(q: str, payer: str | None = None, procedure_code: str | None = None, mode: str = "hybrid", ctx: Ctx = Depends(auth("policies:read"))):
    if mode not in ("hybrid", "bm25", "dense"):
        raise Problem(422, "validation_failed", "mode must be hybrid, bm25 or dense")
    f = {"current": True}
    if procedure_code:
        f["procedure_code"] = procedure_code
    if payer:
        with db.tx() as c:
            row = c.execute("SELECT id FROM payers WHERE name = %s", [payer]).fetchone()
        if not row:
            raise Problem(404, "payer_not_found")
        f["payer_id"] = row["id"]
    return jsonable_encoder({"retrieval_version": retrieval.VERSION, "results": index().search(q, k=5, mode=mode, **f)})


# ---------------------------------------------------------------- case-orchestrator

class CaseIn(BaseModel):
    patient_mrn: str
    procedure_code: str
    diagnosis_codes: list[str] = Field(min_length=1)
    priority: str = Field("routine", pattern="^(routine|urgent)$")


@app.post("/v1/cases", status_code=201, tags=["cases"], summary="Create an authorization case; resolves coverage and the payer policy in force")
def create_case(body: CaseIn, ctx: Ctx = Depends(auth("cases:write")), idem: str | None = IdemKey):
    def work(c):
        if body.procedure_code not in cat.PROCEDURES:
            raise Problem(422, "unknown_procedure", f"no policy library entry for {body.procedure_code}")
        today = utcnow().date()
        cov = c.execute("""SELECT p.id AS patient_id, v.payer_id FROM patients p JOIN coverage v ON v.patient_id = p.id
                            WHERE p.external_mrn = %s AND v.valid_from <= %s AND (v.valid_to IS NULL OR v.valid_to >= %s)""", [body.patient_mrn, today, today]).fetchone()
        if not cov:
            raise Problem(404, "coverage_not_found", "no patient with active coverage for that MRN")
        pol = c.execute("""SELECT id FROM payer_policies WHERE payer_id = %s AND procedure_code = %s AND effective_from <= %s
                              AND (effective_to IS NULL OR effective_to >= %s)""", [cov["payer_id"], body.procedure_code, today, today]).fetchone()
        if not pol:
            raise Problem(404, "policy_not_found", "payer has no policy in force for this procedure")
        cid = uuid.uuid7()
        c.execute("""INSERT INTO auth_cases (id, tenant_id, patient_id, procedure_code, diagnosis_codes, status, priority, due_at, assigned_to, policy_id)
                     VALUES (%s,%s,%s,%s,%s,'draft',%s,%s,%s,%s)""",
                  [cid, ctx.tenant_id, cov["patient_id"], body.procedure_code, body.diagnosis_codes, body.priority,
                   utcnow() + datetime.timedelta(days=2 if body.priority == "urgent" else 7), ctx.actor_id, pol["id"]])
        case = get_case(c, cid)
        refresh_evidence(c, case)
        audit.record(c, ctx, "case.created", "auth_case", cid, {"procedure": body.procedure_code, "policy": f"{case['policy_key']} v{case['policy_version']}",
                                                                 "rules_version": rules.VERSION, "model_version": case["model_version"]})
        return 201, case_view(case)
    return run(ctx, idem, body, work)


@app.get("/v1/cases", tags=["cases"], summary="Work queue, lowest approval likelihood first (cursor pagination)")
def list_cases(status: str | None = None, limit: int = 25, cursor: str | None = None, ctx: Ctx = Depends(auth("cases:read"))):
    limit = max(1, min(limit, 100))
    after = cursor.split("|") if cursor else ["-1", "00000000-0000-0000-0000-000000000000"]
    with db.tx(ctx.tenant_id) as c:
        rows = c.execute("""SELECT a.id, a.status, a.priority, a.due_at, a.procedure_code, a.approval_likelihood, p.external_mrn AS mrn
                              FROM auth_cases a JOIN patients p ON p.id = a.patient_id
                             WHERE a.status = ANY(%s) AND (coalesce(a.approval_likelihood, 2), a.id) > (%s::numeric, %s::uuid)
                             ORDER BY coalesce(a.approval_likelihood, 2), a.id LIMIT %s""",
                         [[status] if status else list(OPEN), after[0], after[1], limit + 1]).fetchall()
    more, rows = len(rows) > limit, rows[:limit]
    nxt = f"{rows[-1]['approval_likelihood'] if rows[-1]['approval_likelihood'] is not None else 2}|{rows[-1]['id']}" if more else None
    return jsonable_encoder({"items": rows, "next_cursor": nxt})


@app.get("/v1/cases/{case_id}", tags=["cases"])
def read_case(case_id: uuid.UUID, ctx: Ctx = Depends(auth("cases:read"))):
    with db.tx(ctx.tenant_id) as c:
        return jsonable_encoder(case_view(get_case(c, case_id)))


@app.get("/v1/cases/{case_id}/requirements", tags=["cases"], summary="Deterministic payer requirements with source citations and matched evidence")
def requirements(case_id: uuid.UUID, ctx: Ctx = Depends(auth("cases:read"))):
    with db.tx(ctx.tenant_id) as c:
        return jsonable_encoder(requirements_view(c, get_case(c, case_id)))


@app.post("/v1/cases/{case_id}/evidence:refresh", tags=["cases"], summary="Re-run evidence matching against the clinical record")
def evidence_refresh(case_id: uuid.UUID, ctx: Ctx = Depends(auth("cases:write")), idem: str | None = IdemKey):
    def work(c):
        case = get_case(c, case_id, lock=True)
        refresh_evidence(c, case)
        audit.record(c, ctx, "evidence.refreshed", "auth_case", case_id, {"rules_version": rules.VERSION, "status": case["status"]})
        return 200, requirements_view(c, case)
    return run(ctx, idem, {}, work)


class AcceptIn(BaseModel):
    evidence_ids: list[uuid.UUID] | None = None      # None = accept everything currently proposed


@app.post("/v1/cases/{case_id}/evidence:accept", tags=["cases"], summary="A person confirms proposed evidence links")
def evidence_accept(case_id: uuid.UUID, body: AcceptIn, ctx: Ctx = Depends(auth("cases:write")), idem: str | None = IdemKey):
    def work(c):
        case = get_case(c, case_id, lock=True)
        n = c.execute("""UPDATE case_evidence SET accepted_by = %s, accepted_at = now()
                          WHERE case_id = %s AND accepted_at IS NULL AND (%s::uuid[] IS NULL OR id = ANY(%s))""",
                      [ctx.actor_id, case_id, body.evidence_ids, body.evidence_ids]).rowcount
        audit.record(c, ctx, "evidence.accepted", "auth_case", case_id, {"links": n})
        return 200, requirements_view(c, case)
    return run(ctx, idem, body, work)


class SubmitIn(BaseModel):
    override_reason: str | None = Field(None, min_length=10)


@app.post("/v1/cases/{case_id}/submit", tags=["cases"], summary="Validate, then submit the request (or the approved appeal) through the payer channel")
def submit(case_id: uuid.UUID, body: SubmitIn, ctx: Ctx = Depends(auth("cases:write")), idem: str | None = IdemKey):
    def work(c):
        case = get_case(c, case_id, lock=True)
        if case["status"] == "appeal_approved":
            return 200, submit_appeal(c, ctx, case)
        if case["status"] not in OPEN:
            raise Problem(409, "invalid_state", f"a case in status '{case['status']}' cannot be submitted")
        view = requirements_view(c, case)
        gaps = [r["label"] for r in view["requirements"] if r["status"] != "met"]
        unaccepted = [r["label"] for r in view["requirements"] if r["status"] == "met" and not r["accepted"]]
        if (gaps or unaccepted) and not body.override_reason:
            raise Problem(409, "requirements_unmet", f"missing: {gaps or 'none'}; evidence not yet accepted by a person: {unaccepted or 'none'}")
        ext = f"SIM-{uuid.uuid4().hex[:10].upper()}"
        c.execute("INSERT INTO payer_submissions (id, case_id, channel, external_case_id, submitted_at, response_payload) VALUES (%s,%s,'portal-simulator',%s,now(),%s)",
                  [uuid.uuid7(), case_id, ext, Jsonb({"status": "pended", "message": "received; decision to follow"})])
        c.execute("UPDATE auth_cases SET status = 'submitted' WHERE id = %s", [case_id])
        audit.record(c, ctx, "case.submitted", "auth_case", case_id, {"external_case_id": ext, "override_reason": body.override_reason, "gaps": gaps})
        return 200, case_view(get_case(c, case_id))
    return run(ctx, idem, body, work)


# ---------------------------------------------------------------- denials + appeals-service

class DenialIn(BaseModel):
    denial_text: str = Field(min_length=20, max_length=20000)
    denial_code: str | None = None


def parse_denial(text, code):
    """A reason code on the letter decides; otherwise the classifier does, and low confidence means a person must."""
    by_code = {v: k for k, v in models.CARC.items()}
    if code and code.removeprefix("CO-") in by_code:
        return by_code[code.removeprefix("CO-")], code.removeprefix("CO-"), 1.0, "reason-code"
    version, clf = model("denial-reason")
    proba = clf.predict_proba([text])[0]
    reason = clf.classes_[proba.argmax()]
    return reason, models.CARC[reason], float(proba.max()), version


@app.post("/v1/cases/{case_id}/denials", status_code=201, tags=["appeals"], summary="Ingest a denial; classifies the reason and links the policy criterion at issue")
def add_denial(case_id: uuid.UUID, body: DenialIn, ctx: Ctx = Depends(auth("denials:write")), idem: str | None = IdemKey):
    def work(c):
        case = get_case(c, case_id, lock=True)
        if case["status"] != "submitted":
            raise Problem(409, "invalid_state", f"a denial can only arrive for a submitted case, not '{case['status']}'")
        reason, code, conf, parser = parse_denial(body.denial_text, body.denial_code)
        req, hits = None, []
        if reason == "medical_necessity":       # which criterion is the reviewer talking about?
            hits = [h for h in index().search(f"{case['procedure']}: {body.denial_text}", k=8, policy_id=case["policy_id"]) if h["anchor"].startswith("§2.")]
            if hits:
                req = c.execute("SELECT id, label FROM policy_requirements WHERE policy_id = %s AND citation_anchor = %s", [case["policy_id"], hits[0]["anchor"]]).fetchone()
        did = uuid.uuid7()
        c.execute("INSERT INTO denials (id, case_id, denial_code, denial_text, received_at, normalized_reason, requirement_id, parser_version) VALUES (%s,%s,%s,%s,now(),%s,%s,%s)",
                  [did, case_id, code, body.denial_text, reason, req and req["id"], parser])
        c.execute("UPDATE auth_cases SET status = 'denied', decided_at = now() WHERE id = %s", [case_id])
        out = {"denial_id": did, "normalized_reason": reason, "denial_code": code, "confidence": round(conf, 3), "parser_version": parser,
               "needs_review": conf < models.REVIEW_BELOW,
               "criterion_at_issue": req and {"requirement_id": req["id"], "label": req["label"], "anchor": hits[0]["anchor"], "passage": hits[0]["text"],
                                              "retrieval": {"version": retrieval.VERSION, "bm25": hits[0]["bm25"], "dense": hits[0]["dense"],
                                                            "runner_up": hits[1]["anchor"] if len(hits) > 1 else None}}}
        audit.record(c, ctx, "denial.ingested", "auth_case", case_id, {k: out[k] for k in ("normalized_reason", "confidence", "parser_version", "needs_review")})
        return 201, out
    return run(ctx, idem, body, work)


@app.post("/v1/cases/{case_id}/appeals:draft", status_code=202, tags=["appeals"], summary="Queue a grounded appeal draft for physician review")
def appeal_draft(case_id: uuid.UUID, ctx: Ctx = Depends(auth("cases:write")), idem: str | None = IdemKey):
    def work(c):
        case = get_case(c, case_id)
        if case["status"] not in ("denied", "appeal_drafted"):
            raise Problem(409, "invalid_state", f"no denial to appeal in status '{case['status']}'")
        return 202, jobs.enqueue(c, ctx, "appeal.draft", {"case_id": str(case_id)})
    return run(ctx, idem, {}, work)


@jobs.handler("appeal.draft")
def draft_appeal_job(c, job):
    case = get_case(c, job["payload"]["case_id"], lock=True)
    denial = c.execute("SELECT * FROM denials WHERE case_id = %s ORDER BY received_at DESC LIMIT 1", [case["id"]]).fetchone()
    view = requirements_view(c, case)
    reqs = [{"label": r["label"], "anchor": r["citation"]["anchor"], "text": r["citation"]["text"], "denied": r["requirement_id"] == denial["requirement_id"],
             "evidence": [e for e in r["evidence"] if e["accepted_at"]]} for r in view["requirements"]]
    text, cites = appeal_mod.draft(case, denial, reqs)
    problems = appeal_mod.ungrounded(text, cites)
    if problems:      # never hand a physician an ungrounded draft
        raise RuntimeError(f"draft failed grounding check: {problems[:3]}")
    version = c.execute("SELECT coalesce(max(draft_version), 0) + 1 AS v FROM appeals WHERE case_id = %s", [case["id"]]).fetchone()["v"]
    aid = uuid.uuid7()
    c.execute("INSERT INTO appeals (id, case_id, draft_version, draft_text, citations) VALUES (%s,%s,%s,%s,%s)", [aid, case["id"], version, text, Jsonb(cites)])
    c.execute("UPDATE auth_cases SET status = 'appeal_drafted' WHERE id = %s", [case["id"]])
    ctx = Ctx(job["tenant_id"], uuid.UUID(job["payload"]["actor_id"]), "worker", "system")
    audit.record(c, ctx, "appeal.drafted", "auth_case", case["id"], {"draft_version": version, "generator": appeal_mod.VERSION, "citations": len(cites)})
    return {"appeal_id": str(aid), "draft_version": version, "generator": appeal_mod.VERSION, "draft_text": text, "citations": cites,
            "unsupported_criteria": [r["label"] for r in reqs if not r["evidence"]]}


class ApproveIn(BaseModel):
    attestation: str = Field(min_length=10, description="The physician's own statement; stored in the audit log")


@app.post("/v1/cases/{case_id}/approve", tags=["appeals"], summary="Human approval checkpoint: a physician signs the latest appeal draft")
def approve(case_id: uuid.UUID, body: ApproveIn, ctx: Ctx = Depends(auth("appeals:approve")), idem: str | None = IdemKey):
    def work(c):
        case = get_case(c, case_id, lock=True)
        if case["status"] != "appeal_drafted":
            raise Problem(409, "invalid_state", f"nothing awaiting approval in status '{case['status']}'")
        a = c.execute("UPDATE appeals SET approved_by = %s WHERE id = (SELECT id FROM appeals WHERE case_id = %s ORDER BY draft_version DESC LIMIT 1) RETURNING draft_version",
                      [ctx.actor_id, case_id]).fetchone()
        c.execute("UPDATE auth_cases SET status = 'appeal_approved' WHERE id = %s", [case_id])
        audit.record(c, ctx, "appeal.approved", "auth_case", case_id, {"draft_version": a["draft_version"], "attestation": body.attestation, "approved_by": ctx.actor_name})
        return 200, {"case_id": case_id, "status": "appeal_approved", "draft_version": a["draft_version"], "approved_by": ctx.actor_name}
    return run(ctx, idem, body, work)


def submit_appeal(c, ctx, case):
    """Payer simulator for the appeal: the reviewer re-checks the criterion at issue against the evidence the appeal cites."""
    denial = c.execute("SELECT * FROM denials WHERE case_id = %s ORDER BY received_at DESC LIMIT 1", [case["id"]]).fetchone()
    a = c.execute("SELECT * FROM appeals WHERE case_id = %s ORDER BY draft_version DESC LIMIT 1", [case["id"]]).fetchone()
    cited = {x["ref"] for x in a["citations"] if x["kind"] == "evidence"}
    if denial["requirement_id"]:
        supported = c.execute("SELECT count(*) AS n FROM case_evidence WHERE case_id = %s AND requirement_id = %s AND accepted_at IS NOT NULL AND id::text = ANY(%s)",
                              [case["id"], denial["requirement_id"], list(cited)]).fetchone()["n"] > 0
    else:
        supported = denial["normalized_reason"] == "missing_documentation" and bool(cited)
    outcome = "overturned" if supported else "upheld"
    c.execute("UPDATE appeals SET submitted_at = now(), outcome = %s WHERE id = %s", [outcome, a["id"]])
    c.execute("INSERT INTO payer_submissions (id, case_id, channel, external_case_id, submitted_at, response_payload, kind) VALUES (%s,%s,'portal-simulator',%s,now(),%s,'appeal')",
              [uuid.uuid7(), case["id"], case["external_case_id"], Jsonb({"status": outcome})])
    c.execute("UPDATE auth_cases SET status = %s, decided_at = now() WHERE id = %s", [outcome, case["id"]])
    audit.record(c, ctx, "appeal.submitted", "auth_case", case["id"], {"outcome": outcome, "draft_version": a["draft_version"]})
    return {**case_view(get_case(c, case["id"])), "appeal_outcome": outcome}


# ---------------------------------------------------------------- analytics-service

@app.get("/v1/analytics/payers", tags=["analytics"], summary="Approval, denial, turnaround, appeal and backlog figures per payer")
def payer_analytics(ctx: Ctx = Depends(auth("analytics:read"))):
    with db.tx(ctx.tenant_id) as c:
        rows = c.execute("""
            SELECT y.name AS payer,
                   count(*) FILTER (WHERE a.decided_at IS NOT NULL) AS decided,
                   round(avg((d.id IS NULL)::int) FILTER (WHERE a.decided_at IS NOT NULL), 3) AS first_pass_approval_rate,
                   round(avg((d.id IS NOT NULL AND d.normalized_reason IN ('medical_necessity','missing_documentation'))::int) FILTER (WHERE a.decided_at IS NOT NULL), 3) AS avoidable_denial_rate,
                   round((percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM s.decided - s.submitted_at) / 3600) FILTER (WHERE s.decided IS NOT NULL))::numeric, 1) AS median_turnaround_hours,
                   count(ap.id) AS appeals,
                   round(avg((ap.outcome = 'overturned')::int) FILTER (WHERE ap.outcome IS NOT NULL), 3) AS appeal_overturn_rate,
                   count(*) FILTER (WHERE a.status IN ('draft','evidence_pending','ready','submitted')) AS backlog
              FROM auth_cases a
              JOIN payer_policies pol ON pol.id = a.policy_id JOIN payers y ON y.id = pol.payer_id
              LEFT JOIN LATERAL (SELECT id, normalized_reason, received_at FROM denials WHERE case_id = a.id ORDER BY received_at LIMIT 1) d ON true
              LEFT JOIN LATERAL (SELECT submitted_at, coalesce(d.received_at, a.decided_at) AS decided FROM payer_submissions
                                  WHERE case_id = a.id AND kind = 'initial' ORDER BY submitted_at LIMIT 1) s ON true
              LEFT JOIN LATERAL (SELECT id, outcome FROM appeals WHERE case_id = a.id ORDER BY draft_version DESC LIMIT 1) ap ON true
             GROUP BY y.name ORDER BY y.name""").fetchall()
        gaps = c.execute("""SELECT r.label, count(*) AS denials FROM denials d JOIN policy_requirements r ON r.id = d.requirement_id
                              JOIN auth_cases a ON a.id = d.case_id GROUP BY r.label ORDER BY denials DESC LIMIT 6""").fetchall()
        registry = c.execute("SELECT name, version, state, data_snapshot, metrics, baseline, created_at FROM model_registry ORDER BY name").fetchall()
    return jsonable_encoder({"payers": rows, "top_denied_criteria": gaps, "models": registry})
