"""Unit tests for the pure parts: rules, retrieval, appeal grounding, ingestion normalization."""
import base64
import datetime

import pytest

from pa import appeal, ingestion, models, retrieval, rules

NOW = datetime.datetime(2026, 10, 1, 12, tzinfo=datetime.UTC)
DOB = datetime.date(1980, 5, 1)


def ev(kind, code, days_ago, **payload):
    return {"id": f"{kind}-{code}-{days_ago}", "event_type": kind, "code_system": None, "code": code,
            "occurred_at": NOW - datetime.timedelta(days=days_ago), "payload": payload}


def test_prior_procedure_counts_only_inside_the_window():
    rule = {"codes": ["97110"], "min_count": 3, "within_days": 90}
    events = [ev("Procedure", "97110", d) for d in (5, 40, 89, 91, 200)]
    out = rules.evaluate("prior_procedure", rule, events, NOW, DOB)
    assert out["met"] and len(out["evidence"]) == 3
    out = rules.evaluate("prior_procedure", rule, events[1:], NOW, DOB)
    assert not out["met"] and out["gap"].startswith("2 of 3") and out["evidence"] == []


def test_lab_uses_latest_result_and_threshold():
    rule = {"loinc": "62238-1", "op": ">=", "value": 30, "within_days": 30}
    assert rules.evaluate("lab", rule, [ev("Observation", "62238-1", 3, value=78)], NOW, DOB)["met"]
    late_bad = [ev("Observation", "62238-1", 3, value=22), ev("Observation", "62238-1", 20, value=80)]
    assert not rules.evaluate("lab", rule, late_bad, NOW, DOB)["met"]          # the newer, failing value wins
    assert "No eGFR" in rules.evaluate("lab", rule, [ev("Observation", "62238-1", 45, value=80)], NOW, DOB)["gap"]


def test_note_needs_two_findings_not_one_stray_phrase():
    rule = {"concept": "neuro_exam", "within_days": 30}
    one = [ev("DocumentReference", "note", 2, text="Gait normal. Return as needed.")]
    two = [ev("DocumentReference", "note", 2, text="Straight leg raise positive; motor strength 4/5.")]
    assert not rules.evaluate("note_finding", rule, one, NOW, DOB)["met"]
    out = rules.evaluate("note_finding", rule, two, NOW, DOB)
    assert out["met"] and out["evidence"][0][1] == pytest.approx(0.8)
    old = [ev("DocumentReference", "note", 31, text="Straight leg raise positive; motor strength 4/5.")]
    assert not rules.evaluate("note_finding", rule, old, NOW, DOB)["met"]


def test_medication_trial_sums_days_supply_and_age_rule():
    rule = {"rxnorm": ["5640", "7258"], "min_days": 28, "within_days": 120}
    evs = [ev("MedicationRequest", "5640", 60, days_supply=14), ev("MedicationRequest", "7258", 30, days_supply=14)]
    assert rules.evaluate("medication_trial", rule, evs, NOW, DOB)["met"]
    assert not rules.evaluate("medication_trial", rule, evs[:1], NOW, DOB)["met"]
    assert rules.evaluate("age", {"min": 18}, [], NOW, DOB)["met"]
    assert not rules.evaluate("age", {"min": 18}, [], NOW, datetime.date(2015, 1, 1))["met"]


def test_local_codes_are_normalized_and_bad_resources_rejected():
    r = {"resourceType": "Observation", "id": "o1", "code": {"coding": [{"system": "LOCAL", "code": "LAB-EGFR"}]},
         "valueQuantity": {"value": 61}, "effectiveDateTime": "2026-09-30T10:00:00"}
    t, system, code, at, ref, payload = ingestion.normalize(r)
    assert (system, code, ref) == ("LOINC", "62238-1", "Observation/o1") and payload["source_code"] == "LAB-EGFR" and at.tzinfo
    pdf = {"resourceType": "DocumentReference", "id": "d1", "date": "2026-09-30", "content": [{"attachment": {"contentType": "application/pdf", "data": ""}}]}
    with pytest.raises(ValueError):
        ingestion.normalize(pdf)
    with pytest.raises(ValueError):
        ingestion.split({"resourceType": "Bundle", "entry": [{"resource": r}]})        # no Patient


def test_phi_is_encrypted_at_rest_format():
    token = ingestion.encrypt({"name": "Avery Abbott"})
    assert "Avery" not in token and ingestion.decrypt(token) == {"name": "Avery Abbott"}
    assert base64.urlsafe_b64decode(token.encode())      # Fernet token


def test_hybrid_retrieval_bridges_lay_words_and_respects_filters():
    chunks = [{"id": 1, "payer_id": "a", "text": "At least 6 physical therapy visits completed within 90 days."},
              {"id": 2, "payer_id": "a", "text": "eGFR result within 30 days before contrast."},
              {"id": 3, "payer_id": "b", "text": "At least 4 physical therapy visits completed within 90 days."},
              {"id": 4, "payer_id": "a", "text": "A clinical note documents a neurological examination."}]
    ix = retrieval.Index(chunks)
    assert ix.search("not enough physiotherapy sessions", payer_id="a")[0]["id"] == 1
    assert ix.search("kidney function not verified", payer_id="a")[0]["id"] == 2
    assert {h["id"] for h in ix.search("physiotherapy", payer_id="b")} == {3}
    assert ix.search("anything", payer_id="nobody") == []


def test_appeal_grounding_gate():
    case = {"policy_key": "KES-72158", "policy_version": "3", "mrn": "MRN-1", "payer": "Kestrel Mutual", "external_case_id": "X1",
            "procedure_code": "72158", "procedure": "MRI"}
    denial = {"id": "d1", "received_at": NOW, "denial_code": "50", "denial_text": "therapy not shown"}
    reqs = [{"label": "Therapy", "anchor": "§2.2", "text": "6 visits", "denied": True, "evidence": [{"id": "e1", "source_ref": "Procedure/1", "rationale": "PT visit"}]},
            {"label": "Diagnosis", "anchor": "§2.1", "text": "dx", "denied": False, "evidence": [{"id": "e2", "source_ref": "Condition/1", "rationale": "M54.16"}]}]
    text, cites = appeal.draft(case, denial, reqs)
    assert appeal.ungrounded(text, cites) == []
    assert {c["kind"] for c in cites} == {"policy", "evidence", "denial"}
    assert "MRN-1" in text and "Avery" not in text                              # no demographics in the letter
    assert appeal.ungrounded(text + "\n- The patient is in severe pain.", cites)[0].startswith("claim without citation")
    assert appeal.ungrounded(text + "\n- See record [E99]", cites) == ["unknown citation [E99]"]


def test_keyword_baseline():
    assert models.keyword_reason("Denied as a duplicate request") == "duplicate"
    assert models.keyword_reason("no idea") == "medical_necessity"
