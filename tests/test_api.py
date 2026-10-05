"""Integration, end-to-end, security and failure tests against a real Postgres."""
import uuid

import pytest

from core import audit, db, jobs, scenario
from pa import seed

from .conftest import bearer

CO, MD, ADMIN, OTHER = bearer("north", "coordinator"), bearer("north", "physician"), bearer("north", "admin"), bearer("lake", "coordinator")


@pytest.fixture(scope="module")
def demo(client):
    """The portfolio demo, exactly as the web page runs it."""
    results, transcript = scenario.run(client, drain=jobs.drain)
    return results


def test_seed_meets_model_acceptance_thresholds(world):
    m = world["metrics"]
    assert m["approval"]["model"]["auc"] > m["approval"]["baseline"]["auc"] + 0.1
    assert m["approval"]["model"]["brier"] < m["approval"]["baseline"]["brier"]
    assert m["denial"]["unseen"]["accuracy"] > m["denial"]["unseen"]["baseline_accuracy"]
    rows = {(r["filter"], r["mode"]): r["mrr"] for r in m["retrieval"]["rows"]}
    assert rows[("policy", "hybrid")] > max(rows[("policy", "bm25")], rows[("policy", "dense")])


def test_demo_journey_end_to_end(demo):
    assert demo["case"]["status"] == "evidence_pending" and demo["case"]["policy"]["version"] == "3"
    by_type = {r["type"]: r for r in demo["reqs"]["requirements"]}
    assert by_type["note_finding"]["status"] == "missing" and "30 days" in by_type["note_finding"]["gap"]
    assert by_type["lab"]["status"] == "met" and by_type["lab"]["citation"]["anchor"] == "§2.4"
    assert all(r["citation"]["text"] and r["citation"]["source_uri"].startswith("policy://") for r in demo["reqs"]["requirements"])
    assert demo["search"]["results"][0]["anchor"] == "§2.2"
    assert demo["note"]["events_added"] == 1
    assert demo["reqs2"]["met"] == demo["reqs2"]["total"] == 4 and demo["reqs2"]["status"] == "ready"
    assert demo["submitted"]["status"] == "submitted"
    d = demo["denial"]
    assert d["normalized_reason"] == "medical_necessity" and not d["needs_review"]
    assert d["criterion_at_issue"]["label"].startswith("Conservative therapy")
    job = demo["draft"]
    assert job["status"] == "succeeded" and "[P1]" in job["result"]["draft_text"] and job["result"]["unsupported_criteria"] == []
    assert demo["blocked"]["status"] == 403 and demo["blocked"]["code"] == "forbidden"
    assert demo["outcome"]["appeal_outcome"] == "overturned" and demo["outcome"]["status"] == "overturned"
    assert len(demo["analytics"]["payers"]) == 3 and demo["audit"]["chain_valid"]
    actions = [e["action"] for e in demo["audit"]["events"]]
    assert {"case.created", "evidence.accepted", "case.submitted", "denial.ingested", "appeal.drafted", "appeal.approved", "appeal.submitted"} <= set(actions)


def test_demo_is_replayable_through_idempotency_keys(client, demo):
    again, _ = scenario.run(client, drain=jobs.drain, upto=1)
    assert again["case"]["id"] == demo["case"]["id"]
    r = client.post("/v1/cases", headers={**CO, "Idempotency-Key": "demo-1:case"}, json={"patient_mrn": "MRN-DEMO-0001", "procedure_code": "73721", "diagnosis_codes": ["M23.21"]})
    assert r.status_code == 422 and r.json()["code"] == "idempotency_key_reused"


def test_policy_version_follows_the_date(world):
    import datetime
    pol = seed.policy_for(world["policies"], "Kestrel Mutual", "72158", datetime.date(2025, 6, 1))
    assert pol["version"] == "2" and seed.policy_for(world["policies"], "Kestrel Mutual", "72158", datetime.date(2026, 6, 1))["version"] == "3"


@pytest.mark.parametrize("headers,method,path,expected", [
    ({}, "GET", "/v1/cases", 401),
    ({"Authorization": "Bearer nope"}, "GET", "/v1/cases", 401),
    (MD, "POST", "/v1/cases", 403),                       # physicians do not create cases
    (CO, "GET", "/v1/audit", 403),                        # coordinators do not read the audit log
    (MD, "GET", "/v1/analytics/payers", 403),
    (ADMIN, "GET", "/v1/audit", 200),
    (CO, "GET", "/v1/cases", 200),
])
def test_authorization_matrix(client, headers, method, path, expected):
    assert client.request(method, path, headers=headers, json={} if method == "POST" else None).status_code == expected


def test_tenant_cannot_reach_another_tenants_data(client, demo):
    cid = demo["case"]["id"]
    assert client.get(f"/v1/cases/{cid}", headers=OTHER).status_code == 404
    assert client.get(f"/v1/cases/{cid}/requirements", headers=OTHER).status_code == 404
    assert client.post(f"/v1/cases/{cid}/submit", headers=OTHER, json={}).status_code == 404
    assert client.post("/v1/cases", headers=OTHER, json={"patient_mrn": "MRN-DEMO-0001", "procedure_code": "72158", "diagnosis_codes": ["M54.16"]}).status_code == 404
    mine = {c["id"] for c in client.get("/v1/cases?limit=100&status=approved", headers=OTHER).json()["items"]}
    north = {c["id"] for c in client.get("/v1/cases?limit=100&status=approved", headers=CO).json()["items"]}
    assert mine and north and not mine & north
    with db.tx() as c:      # and at the database: without a tenant set, the unprivileged role sees nothing
        c.execute("SET LOCAL ROLE app_rw")
        with pytest.raises(Exception):
            c.execute("SELECT count(*) FROM auth_cases").fetchone()


def test_cursor_pagination_walks_the_queue_without_repeats(client):
    seen, cursor = [], None
    while True:
        page = client.get("/v1/cases", headers=CO, params={"limit": 5, **({"cursor": cursor} if cursor else {})}).json()
        seen += [c["id"] for c in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) > 5


def test_problem_json_for_bad_input_and_illegal_transitions(client, demo):
    r = client.post("/v1/cases", headers=CO, json={"patient_mrn": "MRN-DEMO-0001", "procedure_code": "72158", "diagnosis_codes": []})
    assert r.status_code == 422 and r.headers["content-type"].startswith("application/problem+json") and r.json()["code"] == "validation_failed"
    assert client.post("/v1/cases", headers=CO, json={"patient_mrn": "MRN-DEMO-0001", "procedure_code": "99999", "diagnosis_codes": ["X"]}).json()["code"] == "unknown_procedure"
    cid = demo["case"]["id"]
    assert client.post(f"/v1/cases/{cid}/denials", headers=CO, json={"denial_text": "x" * 30}).json()["code"] == "invalid_state"
    assert client.post("/v1/clinical/bundles", headers=CO, json={"resourceType": "Patient"}).json()["code"] == "invalid_bundle"
    assert client.post("/v1/clinical/bundles", headers=CO, content=b"x" * (6 * 1024 * 1024), ).status_code == 413


def test_submit_refuses_unmet_requirements_unless_overridden_with_a_reason(client, world):
    mrn = next(p[2] for p in world["patients"] if p[1] == world["tenants"]["north"]["id"])
    for proc in ("27447", "J0135", "78815"):      # some procedure this chart was not written for: criteria will be unmet
        r = client.post("/v1/cases", headers=CO, json={"patient_mrn": mrn, "procedure_code": proc, "diagnosis_codes": ["M17.11"]})
        if r.status_code == 201 and r.json()["status"] == "evidence_pending":
            break
    cid = r.json()["id"]
    assert client.post(f"/v1/cases/{cid}/submit", headers=CO, json={}).json()["code"] == "requirements_unmet"
    ok = client.post(f"/v1/cases/{cid}/submit", headers=CO, json={"override_reason": "Payer agreed by phone to review as is."})
    assert ok.status_code == 200 and ok.json()["status"] == "submitted"
    last = client.get("/v1/audit?limit=1", headers=ADMIN).json()["events"][0]
    assert last["action"] == "case.submitted" and last["detail"]["override_reason"].startswith("Payer agreed")


def test_resending_a_bundle_adds_nothing(client):
    bundle = scenario.fill(scenario.load()["steps"][3]["calls"][0]["body"], {})
    assert client.post("/v1/clinical/bundles", headers=CO, json=bundle).json()["events_added"] == 0


def test_failing_job_retries_then_lands_in_dead_letter(client, world):
    @jobs.handler("test.poison")
    def poison(c, job):
        raise RuntimeError("boom")
    from core.app import Ctx
    ctx = Ctx(world["tenants"]["north"]["id"], uuid.uuid4(), "t", "admin")
    with db.tx(ctx.tenant_id) as c:
        job = jobs.enqueue(c, ctx, "test.poison", {}, max_attempts=2)
    assert jobs.work_one()
    assert client.get(job["status_url"], headers=CO).json()["status"] == "queued"          # first failure: scheduled for retry
    with db.tx() as c:
        c.execute("UPDATE jobs SET run_after = now() WHERE id = %s", [job["job_id"]])
    assert jobs.work_one()
    dead = client.get(job["status_url"], headers=CO).json()
    assert dead["status"] == "dead" and dead["attempts"] == 2 and "boom" in dead["error"]
    assert job["job_id"] in {j["job_id"] for j in client.get("/v1/jobs?status=dead", headers=CO).json()}
    assert client.get(job["status_url"], headers=OTHER).status_code == 404


def test_stuck_running_job_is_reclaimed_after_the_visibility_timeout(world):
    seen = []
    jobs.HANDLERS["test.ok"] = lambda c, job: seen.append(job["id"]) or {"ok": True}
    from core.app import Ctx
    ctx = Ctx(world["tenants"]["north"]["id"], uuid.uuid4(), "t", "admin")
    with db.tx(ctx.tenant_id) as c:
        job = jobs.enqueue(c, ctx, "test.ok", {})
    with db.tx() as c:      # simulate a worker that died mid-job ten minutes ago
        c.execute("UPDATE jobs SET status = 'running', started_at = now() - interval '10 minutes' WHERE id = %s", [job["job_id"]])
    assert jobs.drain() == 1 and len(seen) == 1


def test_audit_log_is_append_only_and_tamper_evident(world):
    tid = world["tenants"]["north"]["id"]
    with pytest.raises(Exception, match="append-only"):
        with db.tx() as c:
            c.execute("UPDATE audit_events SET action = 'x' WHERE tenant_id = %s", [tid])
    with db.tx() as c:
        assert audit.verify(c, tid)
        c.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_append_only")       # what a rogue DBA would have to do
        c.execute("UPDATE audit_events SET detail = '{\"links\": 0}' WHERE id = (SELECT min(id) FROM audit_events WHERE tenant_id = %s)", [tid])
        assert not audit.verify(c, tid)
        raise_rollback = True
        c.rollback() if raise_rollback else None


def test_metrics_and_health(client):
    assert client.get("/healthz").json()["status"] == "ok"
    text = client.get("/metrics").text
    assert 'http_requests_total{method="GET",route="/v1/cases"' in text and "jobs{status=" in text


def test_demographics_are_not_stored_in_clear(world):
    with db.tx() as c:
        row = c.execute("SELECT encrypted_demographics::text AS t, (SELECT member_ref_ciphertext FROM coverage LIMIT 1) AS m FROM patients LIMIT 1").fetchone()
    assert "family" not in row["t"] and "Springfield" not in row["t"] and not row["m"].startswith("SUB")
