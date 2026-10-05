# Performance

Load profile: three read endpoints in rotation (work queue, payer analytics, hybrid policy search) against the Docker stack
(one uvicorn process, Postgres 16), seeded with 4,201 patients, 32,223 clinical events and 4,201 cases. Closed loop, 10 seconds per level.
Reproduce with `make demo && make load-test`.

Hardware: arm64, 12 cores, Darwin (client and server on the same machine)

| Concurrency | Requests | Throughput | p50 | p95 | p99 | Errors |
|---|---|---|---|---|---|---|
| 1 | 1239 | 123.9 req/s | 3.6 ms | 17.8 ms | 19.5 ms | 0.00% |
| 8 | 3366 | 335.5 req/s | 17.6 ms | 50.0 ms | 57.6 ms | 0.00% |
| 32 | 3139 | 311.2 req/s | 89.8 ms | 134.5 ms | 146.3 ms | 0.00% |

Target: p95 under 750 ms for interactive reads. Met at every level; throughput stops growing after 8 clients because the API is a single
Python process (CPU-bound on JSON encoding and the search), so p95 rises with queueing instead of errors appearing.

**What the first run found.** Before indexes on `denials(case_id)` and `payer_submissions(case_id)` the same test gave 21 req/s with a
p95 of 2.6 s at 32 clients: the analytics query did a sequential scan per case in its lateral joins. Postgres does not index foreign keys
automatically. Two indexes moved it to the table above.

Not measured: the 100k-patient corpus the blueprint names (`python -m pa.seed --patients 100000` builds it; it was not load-tested here),
write-heavy traffic, and anything multi-node.
