# Incident response runbook

Covers the operational failures of the self-hosted stack: API down, degraded
dependencies, error/latency spikes, rate-limit storms, ingestion backlog, and
suspected authorization or data-exposure incidents. Triage in that order — most
incidents are resolved by identifying which dependency is failing, not by
changing code.

## First five minutes

```bash
# 1. What is running and what is healthy?
docker compose -f infra/compose.yaml --profile app ps

# 2. Liveness (no dependencies) then readiness (PostgreSQL + Redis)
curl -s http://localhost/api/health    # 200 {"status":"ok"}  |  nothing = API process down
curl -s http://localhost/api/ready     # 200 ok | 503 degraded + per-check ok/error

# 3. Recent API log lines (one JSON line per request on the raguard_api.access logger)
docker compose -f infra/compose.yaml logs api --tail=100

# 4. Worker log lines (ingestion failures, sweep alerts)
docker compose -f infra/compose.yaml logs worker --tail=100
```

Every response carries `X-Request-ID` (client-supplied or a generated UUID4 hex)
and the same id is on the access-log line and in any 500 envelope, so a user
report can be located by id:

```bash
# paths above assume the `app` profile (Caddy on http://localhost);
# with a host-side API use http://localhost:8000 instead
docker compose -f infra/compose.yaml logs api | grep '<request-id>'
```

`/health` requires nothing; `/ready` runs `SELECT 1` against PostgreSQL and
`PING` against Redis with a 2 s timeout each; `/metrics` exposes the Prometheus
registry. None of them are rate-limited, so they stay usable during an incident.

## Alert-driven triage

With the `observability` profile running
(`docker compose -f infra/compose.yaml --profile app --profile observability up -d`,
Prometheus UI at `http://localhost:9090` → Status → Targets / Alerts), the
rules in `infra/alerts.yml` name the failure:

| Alert | Meaning | First checks |
|---|---|---|
| `ApiDown` | Prometheus has not scraped the API for > 1 m | `docker compose … ps api`; `GET /health`; container logs; scrape target errors |
| `NotReady` | `raguard_ready == 0` for 2 m — PostgreSQL or Redis check failed | `GET /ready` for the failing check; `docker compose … ps postgres redis`; `docker compose … logs postgres` |
| `HighErrorRate` | > 5% of responses are 5xx over 5 m | access logs filtered on `status`; `GET /ready`; provider health — chat returns `503 service_unavailable` on provider or citation failure |
| `HighLatencyP95` | Global request p95 above the 10 s PRD budget | provider latency/timeouts (`PROVIDER_TIMEOUT_SECONDS`, `CHAT_RETRIES`); retrieval load (`hnsw.ef_search`, corpus size); reproduce with `scripts/loadtest.py` |
| `RateLimitSurge` | > 1 `429 rate_limited` per second over 5 m | whether traffic is legitimate (raise `RATE_LIMIT_REQUESTS`/`RATE_LIMIT_WINDOW_SECONDS`) or abusive; confirm `TRUST_PROXY_HEADERS` matches the topology (one trusted proxy ⇒ rightmost `X-Forwarded-For` hop) |
| Ingestion backlog | `pending` documents growing, or stuck `pending` past `PENDING_AGE_SECONDS` | `docs/runbooks/ingest-backlog-triage.md` |

Reproduce latency or load problems without guessing:

```bash
RAGUARD_BASE_URL=http://localhost RAGUARD_TOKEN=<jwt> \
  .venv/bin/python scripts/loadtest.py --requests 50 --concurrency 5
# exits 2 when p95 exceeds --threshold (default 10 s), 1 on transport failure
```

## Playbooks

**API process down / crash-looping.** `docker compose … ps api` for the exit
reason, then `docker compose … logs api --tail=200`. A startup exit is almost
always configuration: `Settings` fails fast on a missing `JWT_SECRET`, an
out-of-range bound (`RATE_LIMIT_*`, `RETRIEVAL_*`, `CHAT_*`,
`CHAT_RETENTION_DAYS`), or an unknown provider selector. The log names the
offending variable — fix the environment, recreate the service, re-check
`/health`.

**Degraded readiness (`NotReady`).** PostgreSQL or Redis is unreachable. Verify
the container health first (`docker compose … ps`), then credentials
(`POSTGRES_PASSWORD`, `REDIS_PASSWORD`). Retrieval and chat cannot serve without
PostgreSQL; ingestion additionally needs Redis. If a credential was just rotated,
see `docs/runbooks/secrets-and-jwt-rotation.md`.

**5xx spike.** Distinguish API faults from dependencies: `401`/`403`/`404`/`429`
are expected envelopes, `503 service_unavailable` means a provider or citation
failure, `500 internal_error` means an unhandled API error. `/metrics`
(`raguard_http_requests_total{status=…}`) shows the split by route template.
Roll back the current deployment before debugging in production if the spike
started with a deploy.

**Latency above budget.** Check whether chat completions or retrieval dominate:
chat is bounded by `CHAT_RETRIES` (0..2), `PROVIDER_TIMEOUT_SECONDS`, and
`CHAT_MAX_OUTPUT_TOKENS`; retrieval pays one embedding call plus two parallel
SQL queries. Provider-side slowness is not something raguard can retry away —
switch provider/model deliberately (`docs/runbooks/reindex-embeddings.md` for
embedding changes) rather than raising timeouts under load.

**Rate-limit storm.** 429s are per tenant+user (or client IP without identity)
over a sliding window (`RATE_LIMIT_REQUESTS`/`RATE_LIMIT_WINDOW_SECONDS`,
defaults 60/60), Redis-backed with an in-process fallback if Redis is
unreachable. Confirm the bucketing identity is right (`TRUST_PROXY_HEADERS` +
Caddy as sole ingress) before raising the bound.

**Ingestion stall.** Follow `docs/runbooks/ingest-backlog-triage.md`; the worker,
Redis, the embedding provider, and a single poison document are the four causes.

**Suspected authorization incident or data exposure.** Treat as the highest
severity — this is the product's non-negotiable invariant:

1. Stop the public ingress so no further requests are served:
   `docker compose -f infra/compose.yaml stop api` (or stop Caddy).
2. Preserve evidence: capture `docker compose … logs api` and `logs worker` to a
   file outside the repo before restarting anything; keep the reported
   `X-Request-ID` values.
3. Identify the surface: retrieval and chat filter by tenant plus the
   per-document visibility clause before ranking; document reads/writes and
   conversation reads resolve the tenant from the verified JWT. A route missing
   the shared authorization scope is the realistic regression — check
   `apps/api/src/raguard_api/main.py` wiring and the current diff.
4. Reproduce against the authorization suite:

   ```bash
   uv run pytest -m "not e2e" -k "isolation or release_gates"
   ```

5. Record the privileged actions that occurred around the incident
   (`audit_events`, read tenant-scoped via `GET /api/org/audit` with
   `org.settings.manage`) and rotate `JWT_SECRET` if token compromise is
   plausible (`docs/runbooks/secrets-and-jwt-rotation.md`).
6. Restore service only after the cause is identified; if data loss is involved,
   use `docs/runbooks/backup-restore.md`.

## Guardrails during any incident

- Take a backup before destructive action: `scripts/backup-postgres.sh`.
- Never `docker compose down -v`, `volume rm`, or `volume prune` — that deletes
  PostgreSQL data, MinIO objects, Redis state and downloaded Ollama models.
- Restores overwrite the target database and require `CONFIRM_RESTORE=yes`.
- Change one thing at a time and re-read `/ready` and `/metrics` after each step.

## After the incident

Record: the alert that fired, the `X-Request-ID`s involved, the failing
dependency, what was changed, the verification evidence (`/health`, `/ready`,
`/metrics`, a search and a chat smoke), and any follow-up test or runbook update.
Unvalidated mitigations belong in the follow-up list, not in the incident note
as facts.
