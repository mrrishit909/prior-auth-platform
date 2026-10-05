"""Deterministic rules engine: does the clinical record satisfy one policy criterion, and which events prove it?

Pure functions over plain dicts so the same code serves the API, the payer simulator, training and the tests.
An event is {id, event_type, code_system, code, occurred_at (aware datetime), payload}.
"""
import datetime
import operator

from .catalog import CODE_LABELS, CONCEPT_LABELS, CONCEPTS, RX_NAMES

VERSION = "rules-1.2.0"
OPS = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt}


def _recent(events, as_of, days, **match):
    lo = as_of - datetime.timedelta(days=days)
    return sorted((e for e in events if lo <= e["occurred_at"] <= as_of and all(e[k] == v for k, v in match.items())),
                  key=lambda e: e["occurred_at"], reverse=True)


def concept_hits(text, concept):
    low = text.lower()
    return [p for p in CONCEPTS[concept] if p in low]


def evaluate(rtype, rule, events, as_of, dob):
    """-> {"met": bool, "evidence": [(event, confidence, rationale)], "gap": str | None}"""
    day = lambda e: e["occurred_at"].date().isoformat()   # noqa: E731
    if rtype == "diagnosis":
        ev = [e for e in events if e["event_type"] == "Condition" and e["occurred_at"] <= as_of
              and any((e["code"] or "").startswith(p) for p in rule["icd10_prefixes"])]
        return _out(ev[:3], [(e, 1.0, f"Diagnosis {e['code']} recorded {day(e)}") for e in ev[:3]],
                    f"No diagnosis in {', '.join(rule['icd10_prefixes'])} on record")
    if rtype == "prior_procedure":
        ev = [e for e in _recent(events, as_of, rule["within_days"], event_type="Procedure") if e["code"] in rule["codes"]]
        what = CODE_LABELS.get(rule["codes"][0], rule["codes"][0])
        met = len(ev) >= rule["min_count"]
        return _out(met, [(e, 1.0, f"{what.capitalize()} ({e['code']}) on {day(e)}") for e in ev],
                    f"{len(ev)} of {rule['min_count']} required {what}{'s' if rule['min_count'] > 1 else ''} found in the last {rule['within_days']} days")
    if rtype == "medication_trial":
        ev = [e for e in _recent(events, as_of, rule["within_days"], event_type="MedicationRequest") if e["code"] in rule["rxnorm"]]
        days = sum(e["payload"].get("days_supply", 0) for e in ev)
        return _out(days >= rule["min_days"],
                    [(e, 1.0, f"{RX_NAMES.get(e['code'], e['code']).capitalize()}, {e['payload'].get('days_supply', 0)} days supplied from {day(e)}") for e in ev],
                    f"{days} of {rule['min_days']} required days of therapy found in the last {rule['within_days']} days")
    if rtype == "lab":
        ev = [e for e in _recent(events, as_of, rule["within_days"], event_type="Observation") if e["code"] == rule["loinc"]]
        name = CODE_LABELS.get(rule["loinc"], rule["loinc"])
        if not ev:
            return _out(False, [], f"No {name} result in the last {rule['within_days']} days")
        latest, value = ev[0], ev[0]["payload"].get("value")
        ok = value is not None and OPS[rule["op"]](value, rule["value"])
        return _out(ok, [(latest, 1.0, f"{name} {value} on {day(latest)} (needs {rule['op']} {rule['value']})")] if ok else [],
                    f"Latest {name} is {value} on {day(latest)}; policy needs {rule['op']} {rule['value']}")
    if rtype == "note_finding":
        scored = []
        for e in _recent(events, as_of, rule["within_days"], event_type="DocumentReference"):
            hits = concept_hits(e["payload"].get("text", ""), rule["concept"])
            if len(hits) >= 2:      # one stray phrase ("gait normal") is not an examination
                scored.append((e, min(0.95, 0.5 + 0.15 * len(hits)), f"Note of {day(e)} documents: {', '.join(hits)}"))
        return _out(scored, scored[:2], f"No note in the last {rule['within_days']} days documents a {CONCEPT_LABELS[rule['concept']]}")
    if rtype == "age":
        age = (as_of.date() - dob).days // 365
        return _out(age >= rule["min"], [(None, 1.0, f"Age {age} on request date")] if age >= rule["min"] else [], f"Age {age} is below {rule['min']}")
    raise ValueError(f"unknown requirement type {rtype}")


def _out(met, evidence, gap):
    met = bool(met)
    return {"met": met, "evidence": evidence if met else [], "partial": [] if met else evidence, "gap": None if met else gap}
