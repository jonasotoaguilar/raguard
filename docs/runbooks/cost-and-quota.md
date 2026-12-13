# Cost & quota runbook

raguard's spend comes from two provider surfaces — **embeddings** (one call per
`EMBEDDING_BATCH_SIZE`-sized chunk batch at ingestion, one per query) and **chat
completions** (one per chat request, plus bounded retries) — and from the
self-hosted infrastructure the stack runs on. Everything that bounds either side
is an environment setting; nothing is hard-coded per tenant.

The fully local path (`EMBEDDING_PROVIDER=ollama` and/or `CHAT_PROVIDER=ollama`
with the `local-ai` profile) removes provider cost entirely; CPU inference works
without GPU assumptions.

## Bounds that already exist

| Setting | Default | Effect |
|---|---|---|
| `MAX_UPLOAD_BYTES` | `20971520` (20 MiB) | Rejects oversized uploads before they reach storage |
| `MAX_PDF_PAGES` / `MAX_TEXT_CHARACTERS` / `MAX_CHUNKS` | `500` / `5_000_000` / `10_000` | Caps per-document ingestion work; exceeding them fails the document with `failure_reason='limit'` |
| `CHUNK_SIZE` / `CHUNK_OVERLAP` | `1000` / `100` | More chunks ⇒ more embedding calls and larger prompts |
| `EMBEDDING_BATCH_SIZE` | `64` | Chunks per embedding call (`ceil(chunks / 64)` calls per document) |
| `RETRIEVAL_TOP_K` / `RETRIEVAL_TOP_K_MAX` | `10` / `50` | Chunks injected into the chat prompt |
| `RETRIEVAL_CANDIDATES` | `50` | Candidates per retrieval signal before fusion |
| `CHAT_MAX_OUTPUT_TOKENS` | `500` (max `2000`) | Completion-token ceiling per chat call |
| `CHAT_RETRIES` | `2` (range `0..2`) | Extra completion attempts on provider failure — each retry is a new call |
| `PROVIDER_TIMEOUT_SECONDS` | `30` | Bounds a hung provider call |
| `RATE_LIMIT_REQUESTS` / `RATE_LIMIT_WINDOW_SECONDS` | `60` / `60` | Per tenant+user (or client IP) request ceiling over `/api/*` |
| `CHAT_RETENTION_DAYS` | `0` (disabled, max `3650`) | Storage: history is kept until an operator opts into a TTL |

Settings are validated at startup (`apps/api/src/raguard_api/config.py`,
`apps/worker/src/raguard_worker/settings.py`): an out-of-range value fails the
process instead of silently applying a looser bound.

## Measuring spend

1. **Provider console is authoritative** for billed tokens — raguard does not
   proxy billing.
2. **Per-tenant chat accounting:** every completed chat completion writes one
   append-only `usage_events` row (migration `0008`) on the request's own
   transaction, and the caller's tenant totals are readable at
   `GET /api/org/usage?days=<n>` — capability `org.settings.manage`; `days`
   defaults to `30` and accepts `1..365`, anything outside that range is a `422`
   — as
   `{since, chat_completion: {requests, prompt_tokens, completion_tokens}}`,
   where `since` is the cutoff the totals cover. Token counts come from the
   provider response (OpenAI `usage`, Ollama `prompt_eval_count`/`eval_count`);
   a provider response without usage data records zeros rather than failing the
   request, so token totals stuck at `0` while `requests` grows means the
   provider is not reporting usage.
3. **Request volume and shape** from `GET /metrics`:
   `raguard_http_requests_total{method,path_template,status}` separates chat and
   search traffic from everything else; `raguard_http_rate_limited_total` shows
   rejected pressure.
4. **Corpus size** for the embedding side:

   ```bash
   docker compose -f infra/compose.yaml exec postgres \
     psql -U raguard -d raguard -c \
     "SELECT count(*) AS chunks, count(DISTINCT document_id) AS documents FROM chunks;"
   ```

   Re-embedding cost is `ceil(total_chunks / EMBEDDING_BATCH_SIZE)` calls —
   relevant before any `EMBEDDING_MODEL` change
   (`docs/runbooks/reindex-embeddings.md`).

## Enforcing a budget

There is **no per-tenant spend cap in the code**: the enforced ceilings are the
per-tenant+user request rate, the per-document ingestion bounds, and the chat
output-token ceiling above. Set a hard spend limit where the money is actually
billed:

- Use a separate provider project/key per environment and set its quota in the
  provider console; a revoked key surfaces as `503 service_unavailable` on
  `/api/search` and `/api/chat`, and as `failed` ingestion documents.
- Prefer the local path for evaluation, demos, or any workload whose quality
  does not need a hosted model.

Tightening a bound is a configuration change plus a restart of its consumer:

```bash
# API-only bounds (chat, retrieval, rate limit)
docker compose -f infra/compose.yaml --profile app up -d api
# Worker-only bounds (chunking, embedding batches, ingestion caps)
docker compose -f infra/compose.yaml --profile app up -d worker
```

A tightened bound applies to the next request or the next job — it does not
re-embed or re-chunk what is already stored.

## Reducing cost without losing quality

- Lower `RETRIEVAL_TOP_K` (prompt size) only against the evaluation set, so
  precision does not regress past the PRD target:

  ```bash
  uv run raguard-eval --dataset eval/datasets/mvp-v1 --config eval/config.json \
    --output eval/reports/latest.json --fail-under-precision 0.70
  ```

  The dataset has 20 cases, so the gate is a floor — pair any tuning with a
  review of real queries.
- Lower `CHAT_MAX_OUTPUT_TOKENS` for short-answer workloads; the answer is
  citation-bearing text, not a long document.
- Enable `CHAT_RETENTION_DAYS` to bound stored history (storage, not provider
  spend) — `docs/runbooks/backup-restore.md` for the backup implications.
- Raise `CHUNK_SIZE` to emit fewer, larger chunks (fewer embedding calls) and
  re-run the evaluation gate before accepting it.

## Incidents with a cost signature

- **Unexpected spend spike with normal traffic** → check retries: a failing
  provider with `CHAT_RETRIES=2` multiplies calls, and ingestion retries re-embed
  whole documents. See `docs/runbooks/incident-response.md` and
  `docs/runbooks/ingest-backlog-triage.md`.
- **Rate-limit storm** → the request ceiling is the quota you already own; confirm
  the bucketing identity (`TRUST_PROXY_HEADERS` with Caddy as sole ingress)
  before raising it.
- **Repeated full reindexes** → each one re-embeds the corpus; confirm the model
  is stable before re-running.

## Related

- `docs/runbooks/reindex-embeddings.md`
- `docs/runbooks/ingest-backlog-triage.md`
- `docs/runbooks/incident-response.md`
