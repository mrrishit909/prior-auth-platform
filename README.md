# Prior Authorization & Clinical Appeals Platform

A case-management system for prior authorization: it resolves the payer's policy for a requested procedure, checks each criterion
against the patient's chart, shows what evidence is missing, submits the case, reads the denial, and drafts an appeal in which every
claim cites a policy passage or a chart record. A physician must approve the appeal before it is sent.

Built from blueprint 1 of an "Enterprise SaaS + AI" build book as a **vertical slice**: one complete workflow on synthetic data,
with the platform parts (tenancy, audit, async jobs, idempotency) real, and the rest listed under [Not built](#not-built-and-why).

**All data is synthetic. Payers are fictional. This is not medical or coverage advice and has never touched a real payer.**

## Run it

```bash
docker compose up --build        # migrates, seeds 4,201 patients, serves http://localhost:8101/ui/
docker compose run --rm test     # 30 tests against a throwaway database
```

Open http://localhost:8101/ui/ and press **Run all steps**, or drive the same six steps from a terminal with `make bootstrap demo`.
API docs: http://localhost:8101/docs. Demo tokens (local only): `north-coordinator-demo`, `north-physician-demo`, `north-admin-demo`.

## The demo, step by step

1. Create a case for an MRI of the lumbar spine with contrast. Coverage and the policy in force (Kestrel Mutual, `KES-72158` v3) are resolved.
2. Four criteria come back, each with its policy passage: diagnosis, six physical-therapy visits in 90 days, a neurological exam note in 30 days, eGFR before contrast.
3. Three are met. The eGFR of 71.4 qualifies; the only exam note on file is 74 days old, so that criterion is missing.
4. A new note arrives as a FHIR `DocumentReference`. Matching is re-run (4 of 4), a person accepts the links, the case is submitted. Submitting before that returns `409 requirements_unmet`.
5. The payer denies: "a course of physiotherapy of adequate length was not shown". The classifier reads the reason (medical necessity); retrieval links the sentence to criterion §2.2 although the policy says "physical therapy", not "physiotherapy".
6. A worker drafts the appeal with 15 citations. The coordinator's attempt to sign it gets `403`; the physician signs; the simulated payer overturns. Analytics and the audit chain update.

## Architecture

```mermaid
flowchart LR
  UI[Web UI<br/>static, API client] --> API
  subgraph API[FastAPI monolith]
    G[auth · RBAC · idempotency · RFC 7807] --> I[clinical-ingestion<br/>FHIR to events]
    G --> C[case-orchestrator<br/>state machine]
    C --> R[rules-engine]
    C --> E[evidence-engine]
    G --> P[policy-indexer<br/>BM25 + dense]
    G --> A[appeals-service]
    G --> N[analytics]
  end
  API -->|tenant tx, RLS| PG[(PostgreSQL 16)]
  C -->|job row in same tx| PG
  W[worker<br/>SKIP LOCKED, retry, dead-letter] --> PG
  W --> A
  C --> S[payer channel<br/>simulator]
```

One deployable API process plus one worker. The blueprint's ten services are modules with the same boundaries
(`pa/ingestion.py`, `pa/rules.py`, `pa/retrieval.py`, `pa/appeal.py`, sections of `pa/api.py`), so they can be split later.

| Concern | How it is done |
|---|---|
| Tenant isolation | Every request runs `SET LOCAL ROLE app_rw` and sets `app.tenant_id`; Postgres row-level security filters tenant tables. Another tenant's case is a 404. |
| Async work | A job row is written in the same transaction as the state change (the outbox property), claimed with `FOR UPDATE SKIP LOCKED`, retried with exponential backoff, parked as `dead` with its reason. `GET /v1/jobs/{id}` shows status and attempts. |
| Idempotency | Every write accepts `Idempotency-Key`; the key row is inserted first in the same transaction, so a concurrent retry waits and then gets the first response. Re-sent FHIR resources are ignored by `(patient, source_ref)`. |
| Audit | Append-only table (trigger blocks UPDATE/DELETE/TRUNCATE); each row stores the SHA-256 of the previous one, and `GET /v1/audit` re-verifies the chain. Rules and model versions are recorded with each decision. |
| PHI | Names, addresses and member ids are Fernet-encrypted before insert. Logs carry ids only. The appeal letter uses the MRN, never demographics. |
| Observability | JSON request logs with request, tenant and actor ids; Prometheus text at `/metrics` (request counts, latency histogram, job queue depth and age). |

## Data model

`migrations/002_prior_auth.sql` is the blueprint's schema (patients, coverage, clinical_events, payer_policies, policy_requirements,
auth_cases, case_evidence, payer_submissions, denials, appeals), with additions marked `(+)`. `001_core.sql` holds tenants, tokens,
idempotency keys, jobs, the audit chain and the model registry.

## API

| Method | Endpoint | Purpose |
|---|---|---|
| POST | `/v1/clinical/bundles` | Ingest a FHIR R4 bundle, normalize house codes to LOINC/CPT |
| POST | `/v1/cases` | Create a case; resolve coverage and the policy version in force |
| GET | `/v1/cases` | Work queue, lowest approval likelihood first, cursor pagination |
| GET | `/v1/cases/{id}/requirements` | Criteria with citations, matched evidence and gaps |
| POST | `/v1/cases/{id}/evidence:refresh` · `evidence:accept` | Re-run matching · a person confirms the links |
| POST | `/v1/cases/{id}/submit` | Validate and submit the request, or the approved appeal |
| POST | `/v1/cases/{id}/denials` | Ingest a denial, classify the reason, link the criterion |
| POST | `/v1/cases/{id}/appeals:draft` | 202 + job: grounded appeal draft |
| POST | `/v1/cases/{id}/approve` | Physician sign-off (role-gated) |
| GET | `/v1/policies/search` | Hybrid search with payer and procedure filters |
| GET | `/v1/analytics/payers` · `/v1/audit` · `/v1/jobs/{id}` | Metrics · audit chain · job status |

Full contract: [`docs/openapi.json`](docs/openapi.json) (OpenAPI 3.1). Errors are `application/problem+json` with a stable `code`.

## Intelligence layer, measured

Full tables in [`docs/evaluation.md`](docs/evaluation.md), regenerated by `python -m pa.evaluate`.

| Component | Result | Naive baseline |
|---|---|---|
| Policy passage retrieval (hybrid, within the case's policy) | recall@1 0.661, MRR 0.804 | BM25 alone: 0.209, 0.458 |
| Approval likelihood (time-ordered split) | AUC 0.907 | payer x procedure rate: AUC 0.66 |
| Denial reason, letter wordings never seen in training | accuracy 0.652 | keyword rules: 0.167 |

The denial classifier is weak on unseen wording, and the product is built around that: a reason code on the letter decides when there
is one, and a prediction under 0.6 confidence is flagged `needs_review` for a person. The approval score only orders the work queue.
Because the data is synthetic, these numbers show the components recover planted structure; they say nothing about real payer mail.

## The hardest tradeoff

Whether the appeal should be written by a language model. A model writes better prose, but an appeal is a clinical and legal
statement, and the failure that matters is one unsupported sentence. So the draft is assembled from templates where every claim line
must carry a citation that resolves to a stored policy passage, chart event or the denial itself; `appeal.ungrounded()` rejects
anything else and the job fails rather than hand a physician an ungrounded letter. A model can be put behind the same gate later.
The cost today is stiff prose and no handling of free-form clinical argument.

## Threat model (summary)

| Threat | Mitigation here | Gap |
|---|---|---|
| One tenant reading another's patients | RLS on tenant tables + tenant-scoped role per transaction; tests attempt the breakout | Child tables (events, evidence) rely on joins through tenant-owned parents |
| Stolen or guessed token | Tokens stored as SHA-256 only; deny-by-default permissions per role | Static demo tokens, no expiry, no OIDC |
| PHI in logs, prompts or letters | Encrypted columns; id-only logs; no model prompts exist | Clinical note text is stored in clear in `clinical_events.payload` |
| Tampering with the decision trail | Append-only trigger + hash chain, verified on read | A superuser can still rewrite the whole chain; no external anchor |
| Replay or double submit | Idempotency keys, row locks on the case, unique source refs | No rate limiting |
| Malformed or oversized uploads | Bundle validated before any write; 5 MB limit; only `text/plain` notes parsed | No malware scan, no signed uploads |

## Not built, and why

- **Kafka, Redis, MinIO, OpenTelemetry collector, Grafana**: the Postgres job table covers the one async workflow; adding five containers would not change what the demo proves.
- **Terraform and CI/CD**: no cloud account was used, and unapplied Terraform is not evidence. `docker compose run --rm test` is the gate.
- **OIDC/SAML, SCIM**: bearer tokens with roles stand in. The permission check is the same shape.
- **Real payer channels (X12 278, portals), eligibility checks**: a simulator stands in for the payer; it re-checks the criterion at issue.
- **Next.js front end**: the UI is one static page that calls the API (or replays a recorded run when hosted statically).
- **Neural embeddings, an LLM**: the dense retriever is latent semantic analysis; extraction and drafting are deterministic.
- **Model drift monitoring, webhooks, break-glass access**: not started.

## Commercial sketch

Buyer: specialty clinics and revenue-cycle teams. Pricing shape from the blueprint: platform fee + provider seats + per-authorization
usage. The UI's "What is it worth?" panel computes denials avoided and staff cost saved from the seeded denial rates; every other
input is a labelled assumption you can change.

## Layout

```
core/        platform kit: db + RLS, jobs, audit chain, HTTP (auth, problems, idempotency, metrics), scenario runner, load test
pa/          the product: catalog, ingestion, rules, retrieval, models, appeal, seed, evaluate, api
migrations/  forward-only SQL
web/         UI, scenario.json (the demo as data), demo.json (recorded run)
tests/       30 tests: rules, retrieval, grounding, e2e demo, authz matrix, tenant breakout, retries, audit tampering
docs/        evaluation.md, performance.md, openapi.json
```
