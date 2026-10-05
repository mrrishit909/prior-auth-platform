"""clinical-ingestion: FHIR R4 bundle -> patients, coverage and normalized clinical_events.

Idempotent by (patient, source_ref): re-sending a bundle inserts nothing. Demographics and member ids are
encrypted before they reach the database; the engine works from MRN, dates and codes only.
"""
import base64
import datetime
import json
import os
import uuid

from cryptography.fernet import Fernet
from psycopg.types.json import Jsonb

from .catalog import LOCAL_CODES, SYSTEMS

EVENT_TYPES = {"Condition", "Observation", "Procedure", "MedicationRequest", "DocumentReference"}


def _fernet():
    return Fernet(os.environ["PHI_KEY"])


def encrypt(obj):
    return _fernet().encrypt(json.dumps(obj).encode()).decode()


def decrypt(token):
    return json.loads(_fernet().decrypt(token.encode()))


def _when(s):
    d = datetime.datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=datetime.UTC)


def _coding(concept):
    c = (concept or {}).get("coding", [{}])[0]
    system, code = SYSTEMS.get(c.get("system"), c.get("system")), c.get("code")
    if (system, code) in LOCAL_CODES:      # terminology normalization; the house code stays in the payload
        return (*LOCAL_CODES[(system, code)], {"source_system": system, "source_code": code})
    return system, code, {}


def normalize(r):
    """One FHIR resource -> (event_type, code_system, code, occurred_at, source_ref, payload). Raises on malformed input."""
    t = r["resourceType"]
    ref = f"{t}/{r['id']}"
    if t == "Condition":
        system, code, extra = _coding(r["code"])
        return t, system, code, _when(r["recordedDate"]), ref, {"display": r["code"].get("text"), **extra}
    if t == "Observation":
        system, code, extra = _coding(r["code"])
        q = r.get("valueQuantity", {})
        return t, system, code, _when(r["effectiveDateTime"]), ref, {"value": q.get("value"), "unit": q.get("unit"), **extra}
    if t == "Procedure":
        system, code, extra = _coding(r["code"])
        return t, system, code, _when(r["performedDateTime"]), ref, {"display": r["code"].get("text"), **extra}
    if t == "MedicationRequest":
        system, code, extra = _coding(r["medicationCodeableConcept"])
        days = r.get("dispenseRequest", {}).get("expectedSupplyDuration", {}).get("value", 0)
        return t, system, code, _when(r["authoredOn"]), ref, {"days_supply": days, "display": r["medicationCodeableConcept"].get("text"), **extra}
    if t == "DocumentReference":
        att = r["content"][0]["attachment"]
        if att.get("contentType") != "text/plain":      # only plain-text notes are parsed in this build
            raise ValueError(f"{ref}: unsupported attachment type {att.get('contentType')}")
        return t, None, r.get("type", {}).get("text", "note"), _when(r["date"]), ref, {"text": base64.b64decode(att["data"]).decode()}
    raise ValueError(f"unsupported resource {t}")


def split(bundle):
    """-> (patient resource, coverage resources, event rows). Validates before anything is written."""
    if bundle.get("resourceType") != "Bundle":
        raise ValueError("expected a FHIR Bundle")
    resources = [e["resource"] for e in bundle.get("entry", [])]
    patient = next((r for r in resources if r["resourceType"] == "Patient"), None)
    if patient is None:
        raise ValueError("bundle has no Patient resource")
    coverage = [r for r in resources if r["resourceType"] == "Coverage"]
    events = [normalize(r) for r in resources if r["resourceType"] in EVENT_TYPES]
    return patient, coverage, events


def patient_row(tenant_id, p, patient_id=None):
    mrn = next(i["value"] for i in p["identifier"] if i.get("system") == "urn:mrn")
    return (patient_id or uuid.uuid7(), tenant_id, mrn, p["birthDate"],
            Jsonb({"ciphertext": encrypt({"name": p.get("name"), "address": p.get("address")})}))


def ingest_bundle(c, tenant_id, bundle, payer_ids):
    """Write one bundle inside the caller's transaction. Returns counts."""
    p, coverage, events = split(bundle)
    row = patient_row(tenant_id, p)
    c.execute("""INSERT INTO patients (id, tenant_id, external_mrn, dob, encrypted_demographics) VALUES (%s,%s,%s,%s,%s)
                 ON CONFLICT (tenant_id, external_mrn) DO NOTHING""", row)
    pid = c.execute("SELECT id FROM patients WHERE external_mrn = %s", [row[2]]).fetchone()["id"]
    for cov in coverage:
        payer = cov["payor"][0]["display"]
        if payer not in payer_ids:
            raise ValueError(f"unknown payer '{payer}'")
        if not c.execute("SELECT 1 FROM coverage WHERE patient_id = %s AND payer_id = %s AND valid_from = %s",
                         [pid, payer_ids[payer], cov["period"]["start"]]).fetchone():
            c.execute("INSERT INTO coverage (id, patient_id, payer_id, plan_id, member_ref_ciphertext, valid_from, valid_to) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                      [uuid.uuid7(), pid, payer_ids[payer], cov["class"][0]["value"], encrypt(cov["subscriberId"]),
                       cov["period"]["start"], cov["period"].get("end")])
    added = 0
    for t, system, code, at, ref, payload in events:
        added += c.execute("""INSERT INTO clinical_events (id, patient_id, event_type, code_system, code, occurred_at, source_ref, payload)
                              VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (patient_id, source_ref) DO NOTHING""",
                           [uuid.uuid7(), pid, t, system, code, at, ref, Jsonb(payload)]).rowcount
    return {"patient_id": pid, "events_received": len(events), "events_added": added}
