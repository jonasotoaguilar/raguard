# Secrets & JWT rotation runbook

Every secret is environment input. Nothing is baked into an image, a manifest,
or source: `.env` is gitignored, `.env.example` lists the variables, and
`infra/compose.yaml` fails fast with `… is required` when a mandatory value is
missing. Rotate by changing the source of truth for the environment, then
recreating the consumers — never by editing code or compose defaults.

## Secrets inventory

| Variable | Consumed by | Notes |
|---|---|---|
| `JWT_SECRET` | `api` | HS256 signing key. `Settings` requires ≥ 32 characters and has no default, so the API refuses to start unset. |
| `JWT_ISSUER` / `JWT_AUDIENCE` | `api` | Verified on every token (`raguard` / `raguard-api` by default). Changing either invalidates every issued token. |
| `JWT_EXPIRY_MINUTES` | `api` | Token TTL and session-cookie `max_age` (default `15`). |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | postgres, `api`, `worker` | Owner credential — migrations, bootstrap and login run under it. |
| `REDIS_PASSWORD` | redis, `api`, `worker` | Queue plus rate-limit state (`redis-server --requirepass`). |
| `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD` | minio, `minio-init`, `api`, `worker` | Local object storage only; production uses S3/R2 credentials instead. |
| `OPENAI_API_KEY` | `api`, `worker` | Needed only when `EMBEDDING_PROVIDER`/`CHAT_PROVIDER` select `openai`. |
| `RAGUARD_APP_PASSWORD` | compose `api`/`worker` — only when the hardened RLS `DATABASE_URL` is enabled | Not used by the default stack; see the commented example in `infra/compose.yaml`. |
| `BOOTSTRAP_TENANT_NAME` / `BOOTSTRAP_ADMIN_EMAIL` / `BOOTSTRAP_ADMIN_PASSWORD` | `apps/api/raguard-bootstrap` | Read once by the one-shot bootstrap CLI; the running API never reads them. |

## Rotate the JWT signing key

Verification uses exactly one configured secret with a fixed algorithm
(`apps/api/src/raguard_api/auth/jwt.py`), so rotation is a hard cutover: every
token issued under the old secret stops verifying on its next request and
clients must log in again. There is no dual-key acceptance window.

1. Generate a new secret of at least 32 characters:

   ```bash
   openssl rand -hex 32
   ```

2. Write it to `.env` (or your secret manager) as `JWT_SECRET=…`.
3. Recreate the API so it loads the new environment:

   ```bash
   docker compose -f infra/compose.yaml --profile app up -d api
   # host-side API instead: restart uvicorn with the new environment
   ```

4. Verify login works and old tokens are rejected:

   ```bash
   curl -s -c cookies.txt -o /dev/null -w '%{http_code}\n' \
     -X POST http://localhost/api/auth/login \
     -H 'content-type: application/json' \
     -d '{"email":"<admin-email>","password":"<password>"}'      # 200
   curl -s -o /dev/null -w '%{http_code}\n' \
     http://localhost/api/documents -b cookies.txt               # 200
   curl -s -o /dev/null -w '%{http_code}\n' \
     http://localhost/api/documents -b old-cookies.txt           # 401
   ```

   `401 {"error":{"code":"authentication_failed",…}}` for a pre-rotation token
   is the evidence the old key no longer verifies.

Rollback is the same procedure with the previous value: tokens issued after the
rotation stop working instead. With the default 15-minute TTL the exposure
window of a leaked token is already short, but rotate immediately on suspicion
and treat the old secret as compromised.

The session cookie (`SESSION_COOKIE_NAME`, default `raguard_session`, path
`/api`, `HttpOnly`) carries the token, so no server-side session store needs
clearing. `SESSION_COOKIE_SECURE` must be `true` once the deployment sits behind
real TLS — the compose `app` profile defaults it to `false` only because local
Caddy is plain HTTP.

### Ending a session early

Users end their own session with `POST /api/auth/logout`, which records the
token's `jti` until that token would have expired anyway
(`apps/api/src/raguard_api/auth/session_state.py`). Every authenticated request
checks that list, so a logged-out token stops working immediately; there is
still nothing to clear on the server side. `POST /api/auth/refresh` mints a
fresh token for a still-valid one, which is what keeps a 15-minute TTL from
bouncing users out mid-task.

The revocation list and the per-account failed-login counter (5 failures in 15
minutes → `429` with `Retry-After`) both live in Redis. **While Redis is down
the checks degrade to an in-process bound**: a logout stays effective in the
process that served it, but sibling workers do not see it, so a revoked token
can still authenticate there. If you need revocation to be airtight during a
Redis incident, rotate `JWT_SECRET` instead — that invalidates every session at
once. The same applies to offboarding a user when Redis is unavailable.

## Rotate provider keys

```bash
# 1. Put the new key in .env (OPENAI_API_KEY=…)
# 2. Recreate both consumers: the API embeds queries and runs chat completions,
#    the worker embeds chunks during ingestion
docker compose -f infra/compose.yaml --profile app up -d api worker
# 3. Smoke retrieval against a known term
curl -s -X POST http://localhost/api/search -b cookies.txt \
  -H 'content-type: application/json' -d '{"query":"<known term>"}'
```

A stale or revoked key surfaces as `503 {"error":{"code":"service_unavailable"}}`
on `/api/search` and `/api/chat`, and as `failed` ingestion documents carrying an
allowlisted `failure_reason` (see `docs/runbooks/ingest-backlog-triage.md`).

## Rotate the database, Redis or object-store credential

1. Back up first — `docs/runbooks/backup-restore.md`.
2. Change the credential at its source:
   - PostgreSQL: `ALTER ROLE <user> WITH PASSWORD '<new-secret>';`
   - Redis and MinIO read the value as an environment variable only.
3. Update `.env`, then recreate the consumers together — a partially updated
   stack fails its health checks with the old credential:

   ```bash
   docker compose -f infra/compose.yaml --profile app up -d \
     postgres redis minio api worker
   ```

4. Verify `GET /ready` (`200 {"status":"ok",...}` — PostgreSQL `SELECT 1` and
   Redis `PING`) and one upload (`POST /api/documents` reaching `indexed`), which
   exercises the object-store credential end to end.

Rotating MinIO root credentials does not move existing objects; the bucket and
its data stay in the `miniodata` volume. Confirm access with one upload and its
ingestion job, not by re-creating the bucket.

## Related

- `docs/runbooks/backup-restore.md`
- `docs/runbooks/incident-response.md`
