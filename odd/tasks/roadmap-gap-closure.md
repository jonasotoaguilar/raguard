# roadmap-gap-closure

Close the measured gaps between raguard's PRD/ARCHITECTURE promises and the delivered code: privileged-action audit trail, admin user provisioning, deletion of stale citation payloads, bounded list endpoints, embedding reindex path, ingestion observability, session lifecycle, authz route coverage, enforced precision gate, usage metering, and documentation truth pass.
Single delivery: one feature branch `feat/roadmap-gap-closure`, one PR, merged after CI is green.
Evidence base: `gentle-ai-explore` gap report (2026-12-13) with `path:line` citations, reconciled against `PRD.md`, `ARCHITECTURE.md`, `README.md`, `openspec/specs/*`.

## Specs

S1 **Audit trail of privileged actions.** A new append-only table `audit_events` (migration `0007_audit_events`) stores, per row: `id`, `tenant_id`, `actor_user_id` (nullable), `action` (text), `target_type` (text), `target_id` (text, nullable), `metadata` (JSONB, non-null, default `{}`), `created_at` (timezone-aware, server default). Every privileged mutation writes exactly one row **inside the same transaction as the mutation**, so a rolled-back mutation leaves no audit row: user capability update (`PATCH /api/org/roles/{id}`), membership role change (`PATCH /api/org/memberships/{id}`), user creation (`POST /api/org/users`), document visibility change, document grant create, document grant delete, document delete, and successful login. `GET /api/org/audit` returns the caller's tenant events newest-first, `limit` default 50 max 200, requires capability `org.settings.manage`, and never returns another tenant's rows. `action` strings are a closed allowlist of dotted names (`user.created`, `user.capabilities_updated`, `membership.role_updated`, `document.visibility_updated`, `document.grant_created`, `document.grant_deleted`, `document.deleted`, `auth.login_succeeded`). If the insert fails the mutation fails (no silent audit loss).

S2 **Admin user provisioning.** `POST /api/org/users` with body `{email, password, role_id}` creates a user and a membership in the caller's tenant, gated by capability `users.manage`. Responses: `201` with the created user (`id`, `email`; never the password hash — the `users` table has no `created_at` column and this feature does not add one); `403` without the capability; `409` when the email already exists (message `"email already registered"`); `404` when `role_id` is not a role of the caller's tenant; `422` for a malformed payload (invalid email, password shorter than the existing minimum enforced elsewhere in the repo). The stored password uses the same hasher as login. A created user can immediately `POST /api/auth/login` and see only the caller's tenant. The web admin users view gains a create-user form that surfaces `409`/`404`/`403` inline without crashing and refreshes the list on success.

S3 **Document deletion purges stale citation payloads.** Deleting a document removes every stored citation carrying that `document_id` from persisted chat messages: `messages.citations` keeps only the citations of still-existing documents. The stored answer text is unchanged. `GET /api/conversations/{id}` therefore returns no citation content belonging to a deleted document, even before the read-time authorization filter runs. Cited documents that still exist are untouched, and a conversation with no citations for the deleted document is byte-identical before and after.

S4 **Bounded list endpoints.** `GET /api/documents`, `GET /api/conversations`, and `GET /api/conversations/{id}` messages accept optional `limit` (default 100, max 500) and `offset` (default 0); values out of range return `422`. The response body keeps its current shape (a JSON array for the two list endpoints) so existing clients keep working; ordering is unchanged and deterministic. The web views keep working without modification.

S5 **Embedding reindex path.** A new console script `raguard-reindex` (workspace package `raguard-api` or `raguard-worker`, matching how `raguard-bootstrap` is wired) re-embeds already-ingested documents from their stored source object: `--all` for the whole tenant scope, `--document <uuid>` for one document, `--dry-run` to list without mutating, `--tenant <uuid>` optional. Each document is re-parsed, re-chunked and re-embedded, replacing its chunks atomically (old chunks are not visible mid-run), and its status ends `indexed` or `failed` with the existing allowlisted `failure_reason`. Exit codes: `0` success, `2` invalid arguments or unknown document, `1` at least one document failed. The runbook documents the `EMBEDDING_MODEL` change procedure using it.

S6 **Ingestion observability.** When Prometheus metrics are enabled, the API `/metrics` payload exposes ingestion gauges derived from the database and queue: documents per status (`raguard_documents_total{status="pending|indexed|failed"}`) and queue depth for the ingestion queue. `infra/alerts.yml` gains an alert for a growing `pending` backlog and for documents stuck `pending` beyond a documented threshold. The compose `worker` service gains a healthcheck that fails when the worker is not consuming, and `docs/runbooks/ingest-backlog-triage.md` explains what to do when the alert fires.

S7 **Session lifecycle and login lockout.** `POST /api/auth/refresh` issues a new access token for a still-valid, non-revoked token (no body required beyond the bearer token) and `POST /api/auth/logout` revokes the presented token. Revocation is checked on every authenticated request, so a revoked token returns `401` immediately. Repeated failed logins for the same account lock further attempts for a bounded window (5 failures within 15 minutes → `429` with `Retry-After`), independent of the existing per-IP bucket, and a successful login clears the counter. Both endpoints stay out of the `X-Request-ID`/error-envelope conventions' way and reuse the existing error shape.

S8 **Authorization route coverage is enforced by a test.** A test enumerates the application's registered HTTP routes and fails when a route that is not on an explicit public allowlist does not resolve an `AuthorizationScope` dependency, so a new router that bypasses the shared scope dependency fails the suite. The allowlist is small, explicit and justified in the test (login, refresh, health, readiness, metrics).

S9 **Precision gate is enforced.** CI runs the offline evaluation with `--fail-under-precision 0.70` (the PRD target), so a retrieval regression fails the merge gate instead of printing a number. The dataset-size limitation is stated in the harness docs.

S10 **Documentation is true.** `PRD.md`, `ARCHITECTURE.md` and `README.md` no longer claim that delivered work is planned and no longer claim undelivered work is complete: web UI, document deletion, per-document grants, chat history, retention, RLS opt-in, compose app services and observability are described by what the code does today. `ARCHITECTURE.md` open decisions are updated to the decisions recorded here (deletion semantics for citations: purged; audit: delivered; reindex: delivered). New runbooks under `docs/runbooks/`: `secrets-and-jwt-rotation.md`, `migration-rollback.md`, `incident-response.md`, `reindex-embeddings.md`, `ingest-backlog-triage.md`, `cost-and-quota.md`.

S11 **Per-tenant usage metering.** Chat completion calls record token usage per tenant: a new append-only table `usage_events` (migration `0008_usage_events`) stores `id`, `tenant_id`, `kind` (`chat_completion`), `model`, `prompt_tokens`, `completion_tokens`, `created_at`. `GET /api/org/usage` (capability `org.settings.manage`) returns totals for the caller's tenant over an optional `days` window (default 30) as `{since, chat_completion: {requests, prompt_tokens, completion_tokens}}`. A provider response without usage data records zeros rather than failing the request.

## Tasks

| ID | Spec | What | Route | Commit |
|----|------|------|-------|--------|
| T1 | S10 | Documentation truth pass + six runbooks | worker | `docs: reconcile product docs with delivered code` |
| T2 | S1 | `audit_events` migration + audit module + `GET /api/org/audit` + wiring in org/documents/auth routes + tests | worker | `feat(audit): record privileged actions` |
| T3 | S2 | `POST /api/org/users` + web create-user form + tests | worker | `feat(org): admin-invited user provisioning` |
| T4 | S3 | Purge document citations from stored messages on delete + tests | worker | `fix(chat): purge deleted-document citations` |
| T5 | S4 | `limit`/`offset` on documents, conversations and messages + tests | worker | `feat(api): bound list endpoints` |
| T6 | S5 | `raguard-reindex` console script + tests | worker | `feat(worker): embedding reindex path` |
| T7 | S6 | Ingestion gauges, backlog alerts, worker healthcheck + tests | worker | `feat(observability): ingestion queue visibility` |
| T8 | S7 | Refresh, logout, revocation, per-account login lockout + tests | worker | `feat(auth): token refresh, revocation and login lockout` |
| T9 | S8 | Route-coverage enforcement test | worker | `test(authz): enforce scope dependency coverage` |
| T10 | S9 | CI precision gate | inline | `ci(eval): enforce precision gate` |
| T11 | S11 | `usage_events` migration + metering + `GET /api/org/usage` + tests | worker | `feat(usage): per-tenant token accounting` |
| T12 | all | Full suite + independent verification on the whole diff | inline | — |
| T13 | all | Issue, labels, PR, CI green, merge | inline | — |

## Log

L1 (user, verbatim): «recuerdas en que habiamos quedado?»
L2 (user, verbatim): «que falta del roadmap? o que consideras que le falta al proyecto? de funcionalidades o mejoras a lo existente»
L3 (user, verbatim): «bueno, adelante, implementa todo lo faltante, usa single pr nomas, solo detente si necesitas que decida algo porque tu no puedes, no pares hasta implementar y dejar todo mergeado»
L4 (orchestrator decision, derived from L3 + PRD): scope is the 2026-12-13 explore gap report, minus items that would need a product decision the human must own. Deferred on purpose: (a) PostgreSQL RLS enabled by default — `ARCHITECTURE.md:421` keeps it an explicit opt-in backstop, flipping the session path is a data-access change nobody asked for; (b) expanding the labeled evaluation dataset — needs authored labels, not code; (c) self-serve signup — PRD §7 non-goal.
L5 (orchestrator decision, PRD §10 open decision resolved): document deletion now purges stored citation payloads for that document immediately (S3). Rationale: the user-visible meaning of "delete" is that the content stops being retrievable in any surface; retaining the snapshot in JSONB contradicts that while adding no verifiable value.
L6 (orchestrator decision): list endpoints stay array-shaped and gain optional `limit`/`offset` (S4) instead of moving to a cursor envelope, so no existing contract breaks.
L7 (orchestrator decision, S2 clarification): `POST /api/org/users` returns `{id, email}`; no `users.created_at` column is added, because the only consumer is the admin form and the table has no such column today.
