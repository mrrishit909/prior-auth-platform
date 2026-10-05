"""Grounded appeal drafting. Every claim line carries citation markers that resolve to a policy passage [P],
a clinical event [E] or the denial itself [D]; `ungrounded` is the gate that refuses a draft that does not.

The draft is assembled from templates, not written by a language model: in this build the grounding contract
and the physician sign-off are the product, and a model can later be slotted in behind the same gate.
"""
import re

VERSION = "appeal-template-1.0.0"
MARK = re.compile(r"\[([PED]\d+)\]")


def draft(case, denial, requirements):
    """requirements: [{label, anchor, text, evidence: [{id, source_ref, rationale}], denied: bool}] -> (text, citations)"""
    cites, n = [], {"P": 0, "E": 0, "D": 0}

    def cite(kind, ref, quote):
        n[kind] += 1
        cites.append({"marker": f"{kind}{n[kind]}", "kind": {"P": "policy", "E": "evidence", "D": "denial"}[kind], "ref": ref, "quote": quote})
        return f"[{kind}{n[kind]}]"

    def evidence_lines(r):
        return [f"- {e['rationale']} (record {e['source_ref'] or 'demographics'}) {cite('E', str(e['id']), e['rationale'])}" for e in r["evidence"]]

    policy = f"{case['policy_key']} v{case['policy_version']}"
    out = ["APPEAL OF ADVERSE DETERMINATION", "",
           f"Member record: {case['mrn']}    Payer: {case['payer']}    Reference: {case['external_case_id'] or 'n/a'}",
           f"Service requested: {case['procedure_code']} {case['procedure']}", "",
           "1. The determination",
           f"- Denial received {denial['received_at'].date().isoformat()} (reason code {denial['denial_code']}): \"{denial['denial_text']}\" {cite('D', str(denial['id']), denial['denial_text'])}", ""]
    at_issue = [r for r in requirements if r["denied"]]
    if at_issue:
        out.append("2. The criterion at issue, and the evidence that it is met")
        for r in at_issue:
            out.append(f"- Policy {policy} {r['anchor']} requires: \"{r['text']}\" {cite('P', r['anchor'], r['text'])}")
            out += evidence_lines(r)
        out.append("")
    out.append(f"{3 if at_issue else 2}. {'Remaining criteria' if at_issue else 'Criteria'} of policy {policy}, each documented in the record")
    for r in requirements:
        if not r["denied"]:
            out.append(f"- {r['anchor']} {r['label']} {cite('P', r['anchor'], r['text'])}")
            out += evidence_lines(r)
    out += ["", "Request", "On the evidence cited above, the criteria of the policy in force are met. We request that the determination be reversed.",
            "", "Attestation: pending review and approval by the treating physician."]
    return "\n".join(out), cites


def ungrounded(text, citations):
    """Problems that make a draft unsafe to send: a claim line with no citation, or a marker that resolves to nothing."""
    known = {c["marker"] for c in citations}
    problems = []
    for line in text.splitlines():
        if line.startswith("- "):
            marks = MARK.findall(line)
            if not marks:
                problems.append(f"claim without citation: {line[:80]}")
            problems += [f"unknown citation [{m}]" for m in marks if m not in known]
    return problems
