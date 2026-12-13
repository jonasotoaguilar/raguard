# Migration rollback runbook (Alembic)

Migrations live in `apps/api/alembic/versions/`. `apps/api/alembic/env.py` takes
the URL from `DATABASE_URL` (the SQLAlchemy URL, `postgresql+psycopg://…`), not
from `alembic.ini`, so run every command with the same environment the API uses.
Migrations must run under the owner credential — the `raguard_app` role holds no
grants on `users`/`tenants` and cannot migrate.

## Before you migrate

```bash
# 1. Back up first: a downgrade can drop data
POSTGRES_USER=raguard POSTGRES_PASSWORD=<secret> POSTGRES_DB=raguard \
  scripts/backup-postgres.sh ./backups

# 2. Record the current revision and the graph
export DATABASE_URL=postgresql+psycopg://raguard:<secret>@127.0.0.1:5432/raguard
uv run alembic -c apps/api/alembic.ini current
uv run alembic -c apps/api/alembic.ini history

# 3. Stop the write path so no ingestion transaction commits mid-migration
docker compose -f infra/compose.yaml stop worker
```

## Apply

```bash
uv run alembic -c apps/api/alembic.ini upgrade head
uv run alembic -c apps/api/alembic.ini current   # confirm the landed revision
uv run alembic -c apps/api/alembic.ini check     # ORM/schema drift: no new operations
```

## Roll back

```bash
# one revision back
uv run alembic -c apps/api/alembic.ini downgrade -1

# or to an explicit revision
uv run alembic -c apps/api/alembic.ini downgrade <revision>
```

Roll back the **code and the schema together**. A downgraded schema under new
code (or new code under a downgraded schema) produces runtime errors rather than
a working state; deploy the matching image/commit in the same window.

Each revision's `downgrade()` in `apps/api/alembic/versions/` is authoritative
for what it destroys:

- `0001` drops `memberships`, `roles`, `users`, `tenants` — all identity data.
- `0002` drops `chunks` then `documents` (indexes first) — embeddings and document metadata; re-ingest from the object store afterwards.
- `0003` is fail-closed in both directions: it raises while `chunks` still holds rows, and prints the reindex/re-upload instruction instead of converting vectors.
- `0004` drops `messages` and `conversations` (and the conversation sequence) — chat history.
- `0005` drops `document_grants` **and** the `documents.visibility` column with its check constraint — per-document restrictions are gone and every document is served under tenant visibility again.
- `0006` drops the `tenant_isolation` policies and disables RLS, but keeps the `raguard_app` role on purpose so hardened deployments keep working.

When the target revision's `downgrade()` would destroy data you still need,
restore a dump instead of downgrading — see `docs/runbooks/backup-restore.md`.

## Verify and restart

1. `uv run alembic -c apps/api/alembic.ini current` reports the intended revision.
2. `GET /health` → `200 {"status":"ok"}`; `GET /ready` → `200 {"status":"ok",...}` (a `503 degraded` means PostgreSQL or Redis still fails — do not proceed).
3. Restart the worker and confirm it consumes:

   ```bash
   docker compose -f infra/compose.yaml up -d worker
   docker compose -f infra/compose.yaml ps worker
   ```

4. Smoke: `POST /api/search` for a known term returns results, or upload one
   document and watch it reach `indexed` (`GET /api/documents`).

## Related

- `docs/runbooks/backup-restore.md`
- `docs/runbooks/reindex-embeddings.md`
- `docs/runbooks/incident-response.md`
