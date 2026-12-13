# Ingestion backlog triage runbook

Ingestion is asynchronous: `POST /api/documents` stores the object, writes a
`pending` row, and enqueues one Arq job (`ingest:{document_id}`) that the worker
picks up and drives to `indexed` or `failed`. A backlog means the queue is not
being drained — the worker is down, Redis is unreachable, the embedding provider
is failing, or one document is poisoning its own job.

## Signals

- `raguard_documents_total{status="pending"}` rising on `GET /metrics` (paired with
  `raguard_ingestion_queue_depth`), or the backlog alert in `infra/alerts.yml`
  firing (growing `pending` count, and documents stuck `pending` beyond
  `PENDING_AGE_SECONDS`).
- The compose `worker` healthcheck reporting unhealthy (it fails when the worker
  is not consuming).
- Worker log lines from the sweep cron (runs every minute): a post-sweep
  remaining count for unready rows, and `alert_stale_pending` carrying the
  document ids of `pending` rows older than `PENDING_AGE_SECONDS`
  (default `900` s; `apps/worker/src/raguard_worker/cleanup.py`).

## Triage (in this order)

```bash
# 1. Is the worker alive and consuming?
docker compose -f infra/compose.yaml ps worker
docker compose -f infra/compose.yaml logs worker --tail=100

# 2. Is the queue draining? (Arq default queue; in-progress keys hold leased jobs)
docker compose -f infra/compose.yaml exec redis sh -c \
  'redis-cli -a "$REDIS_PASSWORD" --no-auth-warning LLEN arq:queue'
docker compose -f infra/compose.yaml exec redis sh -c \
  'redis-cli -a "$REDIS_PASSWORD" --no-auth-warning --scan --pattern "arq:in-progress:*" | wc -l'

# 3. What does the database say? (use your POSTGRES_USER/POSTGRES_DB when they differ)
docker compose -f infra/compose.yaml exec postgres \
  psql -U raguard -d raguard -c \
  "SELECT status, failure_reason, count(*) FROM documents GROUP BY 1,2 ORDER BY 1;"
docker compose -f infra/compose.yaml exec postgres \
  psql -U raguard -d raguard -c \
  "SELECT id, created_at FROM documents WHERE status = 'pending' AND created_at < now() - interval '15 minutes' ORDER BY created_at LIMIT 20;"
```

Interpreting the three answers:

- **Queue non-empty, worker not consuming** → the worker is down or cannot reach
  Redis. Restart it (`docker compose -f infra/compose.yaml up -d worker`) and
  watch the queue length fall. A crash at startup is almost always configuration:
  `WorkerSettings` fails fast when `wait < freshness < sweep age` is violated or
  the embedding provider selector is unknown.
- **Queue empty, documents still `pending`** → the jobs were consumed but did not
  complete. Read the worker log for the document id; a provider outage or 429
  shows up as retries with backoff, and the job is redelivered up to
  `max_tries` (10) before the document is written `failed`.
- **Documents `failed`** → the cause is in `failure_reason`, which is a closed
  allowlist:

  | `failure_reason` | Cause | Action |
  |---|---|---|
  | `malformed` | The parser could not read the file | Re-upload a valid PDF/Markdown file |
  | `encrypted` | Password-protected PDF | Re-upload an unencrypted copy |
  | `limit` | Past `MAX_PDF_PAGES` / `MAX_TEXT_CHARACTERS` / `MAX_CHUNKS` | Split the document, or raise the bound deliberately |
  | `source_missing` | The object store no longer holds the source | Re-upload; the document cannot be repaired in place |

## Known behaviours that are not incidents

- **No re-enqueue endpoint.** There is no API to requeue a document. Recovery is
  re-upload (a new document row), or the worker's at-least-once redelivery and
  the sweep cron for rows still in flight.
- **Ghost jobs after a delete.** `DELETE /api/documents/{id}` does not cancel the
  queued `ingest:{document_id}` job (the queue only exposes `enqueue`). The
  worker acknowledges it on the missing row and recreates nothing — a log line
  for a deleted document is expected, not data resurrection.
- **Duplicate upload of the same file** creates a second document with its own
  job; the deterministic job id deduplicates replays of the *same* document, not
  two uploads.
- **Stale rows.** The sweep cron removes unready rows whose object cleanup was
  compensated, bounded by `sweep_batch_size` (100) per run.

## Raising throughput

Before changing worker settings, confirm the bottleneck: a large queue with an
idle worker is a consumer problem, not a concurrency one. If the provider is
healthy and the worker is saturated, scale consumers rather than loosening
bounds:

```bash
docker compose -f infra/compose.yaml up -d --scale worker=2
```

Batching is bounded by `EMBEDDING_BATCH_SIZE` (64 chunks per embedding call);
`CHUNK_SIZE`/`CHUNK_OVERLAP` change the number of chunks and therefore the number
of embedding calls (`docs/runbooks/reindex-embeddings.md` for the consequences of
changing them).

## Closing criteria

1. Queue length back to zero (or steady at the arrival rate).
2. No `pending` row older than `PENDING_AGE_SECONDS`.
3. Every remaining `failed` document has a reason you can explain and a chosen
   action (re-upload, split, delete).
4. Worker health reports healthy and no backlog alert is firing.

## Related

- `docs/runbooks/incident-response.md`
- `docs/runbooks/reindex-embeddings.md`
- `docs/runbooks/cost-and-quota.md`
