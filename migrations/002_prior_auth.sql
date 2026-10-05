-- Domain model. Table and column names follow the blueprint's persistence model; additions are marked (+).

CREATE TABLE payers (id uuid PRIMARY KEY, name text NOT NULL UNIQUE, strictness numeric NOT NULL);                    -- (+) payer_id needs a home

CREATE TABLE patients (
  id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES tenants, external_mrn text NOT NULL, dob date NOT NULL,
  encrypted_demographics jsonb NOT NULL,
  UNIQUE (tenant_id, external_mrn));
SELECT enable_tenant_rls('patients');

CREATE TABLE coverage (
  id uuid PRIMARY KEY, patient_id uuid NOT NULL REFERENCES patients, payer_id uuid NOT NULL REFERENCES payers, plan_id text NOT NULL,
  member_ref_ciphertext text NOT NULL, valid_from date NOT NULL, valid_to date);
CREATE INDEX coverage_patient ON coverage (patient_id);

CREATE TABLE clinical_events (
  id uuid PRIMARY KEY, patient_id uuid NOT NULL REFERENCES patients, event_type text NOT NULL, code_system text, code text,
  occurred_at timestamptz NOT NULL, source_ref text NOT NULL, payload jsonb NOT NULL,
  UNIQUE (patient_id, source_ref));                               -- source-system idempotency: re-sending a bundle adds nothing
CREATE INDEX clinical_events_lookup ON clinical_events (patient_id, event_type, occurred_at DESC);

CREATE TABLE payer_policies (
  id uuid PRIMARY KEY, payer_id uuid NOT NULL REFERENCES payers, policy_key text NOT NULL, version text NOT NULL,
  effective_from date NOT NULL, effective_to date, source_uri text NOT NULL, checksum text NOT NULL,
  procedure_code text NOT NULL, title text NOT NULL,                                                                  -- (+)
  UNIQUE (payer_id, policy_key, version));

CREATE TABLE policy_requirements (
  id uuid PRIMARY KEY, policy_id uuid NOT NULL REFERENCES payer_policies, requirement_type text NOT NULL, canonical_code text,
  rule_json jsonb NOT NULL, citation_anchor text NOT NULL,
  label text NOT NULL);                                                                                               -- (+)

CREATE TABLE policy_chunks (                                                                                          -- (+) retrieval unit
  id uuid PRIMARY KEY, policy_id uuid NOT NULL REFERENCES payer_policies, anchor text NOT NULL, text text NOT NULL);

CREATE TABLE auth_cases (
  id uuid PRIMARY KEY, tenant_id uuid NOT NULL REFERENCES tenants, patient_id uuid NOT NULL REFERENCES patients,
  procedure_code text NOT NULL, diagnosis_codes text[] NOT NULL, status text NOT NULL, priority text NOT NULL DEFAULT 'routine',
  due_at timestamptz, assigned_to uuid,
  policy_id uuid REFERENCES payer_policies, created_at timestamptz NOT NULL DEFAULT now(),                           -- (+)
  decided_at timestamptz, approval_likelihood numeric, model_version text, seeded boolean NOT NULL DEFAULT false);   -- (+)
CREATE INDEX auth_cases_worklist ON auth_cases (tenant_id, status, due_at);
SELECT enable_tenant_rls('auth_cases');

CREATE TABLE case_evidence (
  id uuid PRIMARY KEY, case_id uuid NOT NULL REFERENCES auth_cases, requirement_id uuid NOT NULL REFERENCES policy_requirements,
  clinical_event_id uuid REFERENCES clinical_events, confidence numeric NOT NULL, accepted_by uuid, accepted_at timestamptz,
  rationale text NOT NULL,                                                                                            -- (+)
  UNIQUE (case_id, requirement_id, clinical_event_id));
CREATE INDEX case_evidence_case ON case_evidence (case_id);

CREATE TABLE payer_submissions (
  id uuid PRIMARY KEY, case_id uuid NOT NULL REFERENCES auth_cases, channel text NOT NULL, external_case_id text,
  submitted_at timestamptz NOT NULL, response_payload jsonb NOT NULL,
  kind text NOT NULL DEFAULT 'initial');                                                                              -- (+) initial | appeal

CREATE TABLE denials (
  id uuid PRIMARY KEY, case_id uuid NOT NULL REFERENCES auth_cases, denial_code text, denial_text text NOT NULL,
  received_at timestamptz NOT NULL, normalized_reason text,
  requirement_id uuid REFERENCES policy_requirements, parser_version text);                                           -- (+)

CREATE TABLE appeals (
  id uuid PRIMARY KEY, case_id uuid NOT NULL REFERENCES auth_cases, draft_version int NOT NULL, draft_text text NOT NULL,
  approved_by uuid, submitted_at timestamptz,
  citations jsonb NOT NULL DEFAULT '[]', outcome text,                                                                -- (+)
  UNIQUE (case_id, draft_version));

-- Postgres does not index foreign-key columns by itself; the analytics query joins all three per case.
CREATE INDEX denials_case ON denials (case_id, received_at);
CREATE INDEX submissions_case ON payer_submissions (case_id, submitted_at);
CREATE INDEX auth_cases_policy ON auth_cases (policy_id);
