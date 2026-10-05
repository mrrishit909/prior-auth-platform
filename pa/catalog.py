"""Reference data: fictional payers, procedures, medical-necessity criteria, code maps and wording banks.

Everything here is invented for the demo. Code *numbers* are real vocabularies (ICD-10-CM, LOINC, RxNorm, CPT/HCPCS,
CARC); descriptions are our own short labels, not the licensed descriptors.
"""

# name -> strictness (0 lenient .. 1 strict). Strictness picks the threshold column below and drives the payer simulator.
PAYERS = {"Alder Health Plan": 0.2, "Kestrel Mutual": 0.5, "Tidewater Assurance": 0.8}
PLANS = ["HMO-STD", "PPO-PLUS", "EPO-CORE"]

SYSTEMS = {
    "http://hl7.org/fhir/sid/icd-10-cm": "ICD10",
    "http://loinc.org": "LOINC",
    "http://www.ama-assn.org/go/cpt": "CPT",
    "http://www.nlm.nih.gov/research/umls/rxnorm": "RXNORM",
}
# Source systems often send house codes. Ingestion maps the ones it knows to a standard vocabulary and keeps the original.
LOCAL_CODES = {
    ("LOCAL", "LAB-EGFR"): ("LOINC", "62238-1"), ("LOCAL", "LAB-A1C"): ("LOINC", "4548-4"),
    ("LOCAL", "LAB-CRP"): ("LOINC", "1988-5"), ("LOCAL", "PT-THEREX"): ("CPT", "97110"),
    ("LOCAL", "RAD-KNEE-XR"): ("CPT", "73560"), ("LOCAL", "VIT-BMI"): ("LOINC", "39156-5"),
}
NSAIDS = {"5640": "ibuprofen", "7258": "naproxen", "41493": "meloxicam", "140587": "celecoxib"}
HEADACHE_RX = {"37418": "sumatriptan", "38404": "topiramate", "8787": "propranolol"}
DMARDS = {"6851": "methotrexate", "9524": "sulfasalazine", "5521": "hydroxychloroquine"}
RX_NAMES = {**NSAIDS, **HEADACHE_RX, **DMARDS}
CODE_LABELS = {
    "97110": "physical therapy visit", "73560": "knee X-ray", "72100": "lumbar spine X-ray", "76700": "abdominal ultrasound",
    "88305": "tissue pathology exam", "71260": "chest CT with contrast", "86480": "TB blood test",
    "62238-1": "eGFR", "4548-4": "HbA1c", "39156-5": "BMI", "1988-5": "CRP",
}

# A note counts as documenting a finding when it contains at least two phrases of the concept.
CONCEPTS = {
    "neuro_exam": ["straight leg raise", "motor strength", "deep tendon reflex", "dermatomal", "sensation to light touch", "gait"],
    "knee_exam": ["mcmurray", "joint line tenderness", "effusion", "lachman", "range of motion"],
    "headache_red_flags": ["papilledema", "focal deficit", "thunderclap", "new onset after age 50", "cranial nerve"],
    "abdominal_exam": ["rebound", "guarding", "bowel sounds", "tenderness to palpation", "distension"],
    "oncology_staging": ["staging", "tumor board", "ecog", "tnm", "treatment plan"],
    "sleep_assessment": ["epworth", "witnessed apnea", "snoring", "daytime somnolence", "neck circumference"],
    "functional_limitation": ["stairs", "walking distance", "night pain", "activities of daily living", "assistive device"],
    "disease_activity": ["swollen joint count", "tender joint count", "das28", "morning stiffness", "synovitis"],
}
CONCEPT_LABELS = {
    "neuro_exam": "neurological examination", "knee_exam": "knee examination", "headache_red_flags": "red-flag neurological findings",
    "abdominal_exam": "abdominal examination", "oncology_staging": "oncology staging note", "sleep_assessment": "sleep assessment",
    "functional_limitation": "functional limitation", "disease_activity": "disease activity assessment",
}


def _by(strictness, lenient, mid, strict):
    return lenient if strictness < 0.35 else mid if strictness < 0.65 else strict


def requirements(procedure, strictness):
    """Criteria for one procedure at one payer strictness: list of (type, canonical_code, rule, label)."""
    s = strictness
    R = {
        "72158": [   # MRI lumbar spine without then with contrast
            ("diagnosis", "M54.1", {"icd10_prefixes": ["M54.1", "M51.1", "M48.06"]}, "Qualifying lumbar diagnosis"),
            ("prior_procedure", "97110", {"codes": ["97110"], "min_count": _by(s, 4, 6, 6), "within_days": 90}, "Conservative therapy (supervised physical therapy)"),
            ("note_finding", "neuro_exam", {"concept": "neuro_exam", "within_days": _by(s, 60, 30, 30)}, "Documented neurological examination"),
            ("lab", "62238-1", {"loinc": "62238-1", "op": ">=", "value": 30, "within_days": _by(s, 90, 30, 30)}, "Renal function before contrast (eGFR)"),
        ],
        "73721": [   # MRI knee
            ("diagnosis", "M23", {"icd10_prefixes": ["M23", "S83"]}, "Qualifying knee diagnosis"),
            ("prior_procedure", "73560", {"codes": ["73560"], "min_count": 1, "within_days": _by(s, 180, 90, 60)}, "Plain radiograph first"),
            ("medication_trial", "NSAID", {"rxnorm": sorted(NSAIDS), "min_days": _by(s, 14, 28, 28), "within_days": 120}, "Trial of anti-inflammatory medication"),
            ("note_finding", "knee_exam", {"concept": "knee_exam", "within_days": 60}, "Documented knee examination"),
        ],
        "70553": [   # MRI brain without then with contrast
            ("diagnosis", "G43", {"icd10_prefixes": ["G43", "R51", "G40"]}, "Qualifying neurological diagnosis"),
            ("medication_trial", "HEADACHE", {"rxnorm": sorted(HEADACHE_RX), "min_days": _by(s, 14, 28, 42), "within_days": 180}, "Trial of first-line headache therapy"),
            ("note_finding", "headache_red_flags", {"concept": "headache_red_flags", "within_days": 30}, "Red-flag findings documented"),
            ("lab", "62238-1", {"loinc": "62238-1", "op": ">=", "value": 30, "within_days": _by(s, 90, 30, 30)}, "Renal function before contrast (eGFR)"),
        ],
        "74177": [   # CT abdomen and pelvis with contrast
            ("diagnosis", "R10", {"icd10_prefixes": ["R10", "K57", "K35"]}, "Qualifying abdominal diagnosis"),
            ("note_finding", "abdominal_exam", {"concept": "abdominal_exam", "within_days": _by(s, 14, 7, 7)}, "Documented abdominal examination"),
            ("lab", "62238-1", {"loinc": "62238-1", "op": ">=", "value": 30, "within_days": 30}, "Renal function before contrast (eGFR)"),
        ] + ([("prior_procedure", "76700", {"codes": ["76700"], "min_count": 1, "within_days": 30}, "Ultrasound first")] if s >= 0.65 else []),
        "78815": [   # PET/CT
            ("diagnosis", "C34", {"icd10_prefixes": ["C34", "C18", "C50"]}, "Biopsy-proven malignancy diagnosis"),
            ("prior_procedure", "88305", {"codes": ["88305"], "min_count": 1, "within_days": 180}, "Tissue pathology on file"),
            ("prior_procedure", "71260", {"codes": ["71260"], "min_count": 1, "within_days": _by(s, 90, 60, 45)}, "Conventional imaging first (CT)"),
            ("note_finding", "oncology_staging", {"concept": "oncology_staging", "within_days": 45}, "Oncology staging note"),
        ],
        "95810": [   # attended sleep study
            ("diagnosis", "G47.33", {"icd10_prefixes": ["G47.3", "R06.83"]}, "Suspected sleep-disordered breathing"),
            ("age", None, {"min": 18}, "Adult patient"),
            ("note_finding", "sleep_assessment", {"concept": "sleep_assessment", "within_days": 90}, "Documented sleep assessment"),
            ("lab", "39156-5", {"loinc": "39156-5", "op": ">=", "value": _by(s, 28, 30, 33), "within_days": 180}, "Body-mass index threshold"),
        ],
        "27447": [   # total knee replacement
            ("diagnosis", "M17", {"icd10_prefixes": ["M17"]}, "Knee osteoarthritis diagnosis"),
            ("prior_procedure", "73560", {"codes": ["73560"], "min_count": 1, "within_days": 180}, "Weight-bearing radiograph"),
            ("prior_procedure", "97110", {"codes": ["97110"], "min_count": _by(s, 6, 9, 12), "within_days": 180}, "Conservative therapy (supervised physical therapy)"),
            ("note_finding", "functional_limitation", {"concept": "functional_limitation", "within_days": 60}, "Documented functional limitation"),
            ("lab", "4548-4", {"loinc": "4548-4", "op": "<", "value": _by(s, 9, 8, 7.5), "within_days": 90}, "Glycaemic control before surgery (HbA1c)"),
        ],
        "J0135": [   # adalimumab
            ("diagnosis", "M05", {"icd10_prefixes": ["M05", "M06", "K50"]}, "Qualifying inflammatory diagnosis"),
            ("medication_trial", "DMARD", {"rxnorm": sorted(DMARDS), "min_days": _by(s, 60, 90, 90), "within_days": 365}, "Trial of a conventional agent"),
            ("prior_procedure", "86480", {"codes": ["86480"], "min_count": 1, "within_days": 365}, "Tuberculosis screening"),
            ("note_finding", "disease_activity", {"concept": "disease_activity", "within_days": 60}, "Disease activity assessment"),
        ],
    }
    return R[procedure]


PROCEDURES = {
    "72158": "MRI lumbar spine, without then with contrast", "73721": "MRI knee, without contrast",
    "70553": "MRI brain, without then with contrast", "74177": "CT abdomen and pelvis, with contrast",
    "78815": "PET/CT, skull base to mid-thigh", "95810": "Attended sleep study",
    "27447": "Total knee replacement", "J0135": "Adalimumab injection",
}
DX_LABELS = {
    "M54.16": "Radiculopathy, lumbar region", "M51.16": "Lumbar disc disorder with radiculopathy", "M23.21": "Old meniscus tear",
    "S83.241A": "Medial meniscus tear", "G43.909": "Migraine, unspecified", "R51.9": "Headache", "R10.31": "Right lower quadrant pain",
    "K57.32": "Diverticulitis of large intestine", "C34.11": "Malignant neoplasm, upper lobe of lung", "C18.7": "Malignant neoplasm of sigmoid colon",
    "G47.33": "Obstructive sleep apnea", "R06.83": "Snoring", "M17.11": "Primary osteoarthritis, right knee", "M17.12": "Primary osteoarthritis, left knee",
    "M05.79": "Rheumatoid arthritis with rheumatoid factor", "K50.90": "Crohn's disease", "I10": "Hypertension", "E11.9": "Type 2 diabetes",
    "E78.5": "Hyperlipidaemia", "J45.909": "Asthma",
}
PROCEDURE_DX = {"72158": ["M54.16", "M51.16"], "73721": ["M23.21", "S83.241A"], "70553": ["G43.909", "R51.9"], "74177": ["R10.31", "K57.32"],
                "78815": ["C34.11", "C18.7"], "95810": ["G47.33", "R06.83"], "27447": ["M17.11", "M17.12"], "J0135": ["M05.79", "K50.90"]}


def criterion_text(rtype, rule, variant=0):
    """Policy wording for a criterion. Two variants so retrieval is not matching a single template."""
    if rtype == "diagnosis":
        return [f"The member's record documents a diagnosis in one of the following ICD-10-CM families: {', '.join(rule['icd10_prefixes'])}.",
                f"A covered indication must be established; qualifying ICD-10-CM code families are {', '.join(rule['icd10_prefixes'])}."][variant]
    if rtype == "prior_procedure":
        what = " or ".join(CODE_LABELS[x] for x in rule["codes"])
        n = rule["min_count"]
        return [f"At least {n} {what}{'s' if n > 1 else ''} (code {', '.join(rule['codes'])}) completed within the {rule['within_days']} days before the request.",
                f"Records must show {n} or more {what} encounter{'s' if n > 1 else ''}, billed as {', '.join(rule['codes'])}, in the preceding {rule['within_days']} days."][variant]
    if rtype == "medication_trial":
        drugs = ", ".join(RX_NAMES[x] for x in rule["rxnorm"])
        return [f"A documented trial of at least {rule['min_days']} days of one of: {drugs}, within the last {rule['within_days']} days, without adequate response.",
                f"Failure of pharmacologic management: {rule['min_days']} or more days supplied of {drugs} during the prior {rule['within_days']} days."][variant]
    if rtype == "lab":
        return [f"{CODE_LABELS[rule['loinc']]} (LOINC {rule['loinc']}) {rule['op']} {rule['value']} resulted within {rule['within_days']} days of the request.",
                f"A laboratory result for {CODE_LABELS[rule['loinc']]} no older than {rule['within_days']} days, with a value {rule['op']} {rule['value']}."][variant]
    if rtype == "note_finding":
        return [f"A clinical note dated within {rule['within_days']} days documents a {CONCEPT_LABELS[rule['concept']]}, including specific findings.",
                f"The treating clinician's {CONCEPT_LABELS[rule['concept']]} must be recorded in the chart no more than {rule['within_days']} days before submission."][variant]
    if rtype == "age":
        return [f"The member is {rule['min']} years of age or older on the date of the request.",
                f"Coverage is limited to members aged {rule['min']} and above."][variant]
    raise ValueError(rtype)


# How a payer reviewer might phrase "this criterion was not met" in a denial letter. Deliberately different
# words from the policy text: the retrieval benchmark has to bridge them.
DENIAL_PARAPHRASE = {
    "diagnosis": ["the submitted diagnosis does not support the requested service", "no covered indication was found in the records provided"],
    "prior_procedure:97110": ["a course of physiotherapy of adequate length was not shown", "we did not find enough rehab sessions on file",
                              "conservative management with exercise-based treatment has not been exhausted"],
    "prior_procedure:73560": ["standard films of the knee were not provided", "no x-ray report accompanied the request"],
    "prior_procedure:76700": ["a sonogram should be attempted before cross-sectional imaging", "ultrasonography results were not included"],
    "prior_procedure:88305": ["histologic confirmation is absent from the file", "we have no biopsy report"],
    "prior_procedure:71260": ["routine cross-sectional imaging has not been performed first", "a recent computed tomography scan of the chest was not supplied"],
    "prior_procedure:86480": ["latent infection testing was not documented", "screening for tuberculosis is missing"],
    "medication_trial": ["an adequate course of first-line drugs was not demonstrated", "the pharmacy history does not show sufficient duration of standard medicines",
                         "step therapy requirements have not been satisfied"],
    "lab:62238-1": ["kidney function was not verified ahead of contrast administration", "a recent glomerular filtration estimate is missing"],
    "lab:4548-4": ["blood sugar control prior to the operation is not shown to be acceptable", "glycated haemoglobin is above the permitted level or absent"],
    "lab:39156-5": ["body habitus criteria were not satisfied", "weight-for-height index does not reach the required figure"],
    "note_finding": ["the physician's hands-on assessment is not in the chart", "office notes lack the specific physical findings we require",
                     "the clinical write-up supporting the request is too old or missing"],
    "age": ["the member does not meet the age rule for this benefit"],
}

# Denial reasons with a CARC code, and six letter wordings each. Wordings 4 and 5 are held out of training.
DENIAL_REASONS = {
    "medical_necessity": ("50", [
        "After review, the requested service does not meet our medical necessity criteria because {criterion}.",
        "The request is denied as not medically necessary: {criterion}.",
        "Our clinical reviewer determined that criteria for coverage are not satisfied; specifically, {criterion}.",
        "Coverage cannot be approved. Reason: guideline requirements unmet, in that {criterion}.",
        "We are unable to authorize this service. The clinical information shows that {criterion}, so the plan's necessity standard is not reached.",
        "Adverse determination. The reviewer could not confirm the service is needed under plan rules, since {criterion}."]),
    "missing_documentation": ("16", [
        "We could not complete review because the request lacks information needed for adjudication. Please send clinical records.",
        "The submission is incomplete. Medical necessity could not be assessed as no chart notes were received.",
        "Additional documentation is required before a decision can be made; the file contains no supporting records.",
        "Denied for insufficient information. Supporting notes, results and history were not attached to the request.",
        "Your request arrived without the paperwork we need. Nothing was enclosed for the reviewer to evaluate necessity.",
        "The case was closed because requested records were never supplied within the response window."]),
    "not_covered": ("96", [
        "This service is not a covered benefit under the member's plan.",
        "The requested item is excluded from the benefit package; no clinical review was performed.",
        "Denied: plan exclusions apply to this service regardless of medical necessity.",
        "The member's contract does not include this service.",
        "Benefit limitation: the policy the member holds does not pay for this type of care.",
        "This is a contractual exclusion and is not eligible for payment under the certificate of coverage."]),
    "experimental": ("55", [
        "The service is considered experimental or investigational for the stated indication.",
        "Denied as investigational: published evidence does not establish effectiveness for this use.",
        "Our technology assessment classifies this procedure as unproven for the diagnosis given.",
        "The requested use is not supported by adequate peer-reviewed evidence and is deemed experimental.",
        "This treatment remains under study for this condition and is not yet an accepted standard.",
        "Because scientific support is lacking for the proposed use, the plan treats it as research-stage."]),
    "duplicate": ("18", [
        "This request duplicates an authorization already on file.",
        "Denied as a duplicate: an identical request was previously processed.",
        "We have an existing determination for the same service and dates.",
        "An exact copy of this request was received and handled earlier.",
        "The same service for the same member was submitted before; this later one is closed without review.",
        "Our records show this was already decided under a prior reference number."]),
    "coverage_terminated": ("27", [
        "The member's coverage ended before the requested date of service.",
        "Denied: the member was not eligible on the service date; the policy had terminated.",
        "Eligibility could not be confirmed. Enrollment ended prior to this request.",
        "Coverage was not in force on the requested date.",
        "The member was no longer enrolled with the plan when the service was scheduled.",
        "No active membership was found for the date in question."]),
}
