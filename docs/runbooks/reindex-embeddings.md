# Reindex embeddings runbook

Embeddings are stored per chunk. The vectors from different embedding models are
not comparable, so a model switch, a restore of a pre-`0003` dump, or a suspected
corrupt index must be fixed by re-embedding the stored sources — never by mixing
old and new vectors in `chunks`.

Canonical dimension is 1024 (`EMBEDDING_DIMENSION` in
`apps/api/src/raguard_api/documents/contracts.py`), HNSW cosine index
`ix_chunks_embedding`, FTS index `ix_chunks_search_vector`. Migration `0003` is
fail-closed exactly because a dimension or model change invalidates stored
vectors: it refuses while `chunks` holds rows.

## When to run it

- `EMBEDDING_MODEL` or `EMBEDDING_PROVIDER` changes (both the API and the worker
  read the same variables; see `apps/api/src/raguard_api/config.py` and
  `apps/worker/src/raguard_worker/settings.py`).
- A dump is restored whose vectors predate the current model or dimension.
- Ingestion completed but a document's chunks look wrong (empty or truncated
  results for a document that parses cleanly).

## Interface

`raguard-reindex` re-parses and re-chunks each document from its **stored source
object** in the object store, re-embeds the chunks, and replaces the document's
chunks atomically — old chunks are not visible mid-run, and the document ends
`indexed` or `failed` with the existing allowlisted `failure_reason`
(`malformed`, `encrypted`, `limit`, `source_missing`).

```text
raguard-reindex --all                    # every `indexed` document in scope
raguard-reindex --document <uuid>        # one document
raguard-reindex --tenant <uuid>          # limit the run (with --all) to one tenant
raguard-reindex --dry-run                # list what would be reindexed, mutate nothing
raguard-reindex --help
```

`--all` selects documents whose status is `indexed` — a document left `pending`
or `failed` is not a reindex candidate (re-upload or triage it first, see
`docs/runbooks/ingest-backlog-triage.md`). `--document` addresses one document
by id within the optional `--tenant` scope.

Exit codes: `0` success, `2` invalid arguments, unknown document, or an
unusable configuration, `1` at least one document failed (the run continues
across documents and reports each one).

The script is a console script of the `raguard-worker` package
(`apps/worker/pyproject.toml` → `raguard_worker.reindex:main`), so it uses the
worker's own ingestion pipeline — same parser bounds, chunker parameters and
embedder, and the same atomic chunk replacement as the ingestion job:

```bash
uv run raguard-reindex --help
```

It needs the worker's ingestion environment — `DATABASE_URL`,
`OBJECT_STORE_ENDPOINT_URL`, `OBJECT_STORE_BUCKET`, `OBJECT_STORE_ACCESS_KEY`,
`OBJECT_STORE_SECRET_KEY`, `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, and for the
Ollama path `OLLAMA_BASE_URL`/`OLLAMA_EMBEDDING_MODEL` (`OPENAI_API_KEY` for the
OpenAI path). Redis is not required by the script itself; it does need the
worker's chunking/ingestion bounds to be valid, because the worker settings are
built the same way.

## Procedure

1. **Back up.** A reindex rewrites every chunk it touches:

   ```bash
   POSTGRES_USER=raguard POSTGRES_PASSWORD=<secret> POSTGRES_DB=raguard \
     scripts/backup-postgres.sh ./backups
   ```

2. **Quiesce the write and read paths** so no ingestion job commits chunks while
   the reindex runs, and no query embeds with the new model against old chunks:

   ```bash
   docker compose -f infra/compose.yaml --profile app stop api worker
   ```

3. **Set the new embedding configuration** in `.env` (`EMBEDDING_MODEL`,
   and `EMBEDDING_PROVIDER` if it changes too).

4. **Dry run first** — it lists the target documents and mutates nothing:

   ```bash
   uv run raguard-reindex --dry-run --all
   # one tenant: uv run raguard-reindex --dry-run --all --tenant <tenant-uuid>
   # output: raguard-reindex: would reindex document_id=… tenant_id=… status=indexed
   ```

5. **Run it**, scoped as narrowly as the change allows:

   ```bash
   uv run raguard-reindex --all
   echo "exit=$?"      # 0 ok · 2 invalid arguments/unknown document/config · 1 some document failed
   # one line per document: raguard-reindex: document_id=… status=indexed|failed reason=…
   # summary:              raguard-reindex: documents=N reindexed=N failed=N skipped=N
   ```

6. **Verify the index:**

   ```bash
   docker compose -f infra/compose.yaml exec postgres \
     psql -U raguard -d raguard -c \
     "SELECT status, failure_reason, count(*) FROM documents GROUP BY 1,2 ORDER BY 1;"
   ```

   Every document should be `indexed` (or `failed` with a reason you can explain);
   substitute your `POSTGRES_USER`/`POSTGRES_DB` when they differ from the compose
   defaults. With the `observability` profile up,
   `raguard_documents_total{status="indexed"}` at `GET /metrics` shows the same
   totals.

7. **Restart with the new model** and smoke both paths — the API embeds queries
   with the same model the chunks were built with:

   ```bash
   docker compose -f infra/compose.yaml --profile app up -d api worker
   curl -s -X POST http://localhost/api/search -b cookies.txt \
     -H 'content-type: application/json' -d '{"query":"<known term>"}'
   ```

## Failure handling

- A document that fails with `malformed`, `encrypted` or `limit` will fail again:
  the source object itself is the problem. Re-upload a corrected file or delete
  the document (`DELETE /api/documents/{id}`).
- `source_missing` means the object store no longer holds the document's source;
  it cannot be re-embedded and must be re-uploaded.
- A provider outage or rate limit during the run leaves the remaining documents
  untouched (chunks are replaced per document, atomically). Fix the provider and
  re-run; the reindex is idempotent per document.

## Rollback

Embeddings cannot be "un-rotated" in place: set the previous `EMBEDDING_MODEL`
back, restart the API/worker with it, and reindex again — or restore the backup
taken in step 1 (`docs/runbooks/backup-restore.md`).

## Related

- `docs/runbooks/migration-rollback.md` (migration `0003` dimension note)
- `docs/runbooks/ingest-backlog-triage.md`
- `docs/runbooks/backup-restore.md`
