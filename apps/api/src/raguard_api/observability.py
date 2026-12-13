"""F7 structured observability: request ids, JSON access logs, health/ready/metrics.

Single access-log line per request is emitted by :class:`ObservabilityMiddleware`
(a ``request`` INFO record on ``raguard_api.access``); the record carries only
``method``/``path`` (no query string)/``status``/``duration_ms`` plus the
propagated request id. Auth headers, cookies, tokens, and bodies are never
attached to records — the formatter below only renders an allowlisted field
set, so there is no channel for secrets to leak through logs.

``/metrics`` renders the in-process request registry plus, when the app composes
the ingestion source (S6), the ingestion gauges scraped from PostgreSQL and the
Arq queue on each scrape: ``raguard_documents_total{status="pending|indexed|
failed"}`` and ``raguard_ingestion_queue_depth``. A failing scrape read drops
only its own gauge group; the rest of the payload is always served.

Uvicorn decision (deliberate, documented here so it is not "fixed" later):
this module never touches the ``uvicorn``/``uvicorn.access`` loggers. Uvicorn
keeps its own access log for process-level concerns; operators wanting a
single access stream run uvicorn with ``--no-access-log`` and rely on ours.
Mutating uvicorn loggers at import would also make test imports side-effect
ful, which the ``create_app`` factory style explicitly avoids.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from arq.constants import default_queue_name as ARQ_QUEUE_NAME
from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.middleware.base import BaseHTTPMiddleware

from raguard_api.documents.contracts import DocumentStatus

REQUEST_ID_HEADER = "X-Request-ID"
MAX_REQUEST_ID_LENGTH = 128

READY_TIMEOUT_SECONDS = 2.0

HISTOGRAM_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

#: Fixed method allowlist for metric labels. ``/health``/``/ready``/``/metrics``
#: bypass rate limiting, so any client can send arbitrary method tokens;
#: labeling series with the raw method would let callers mint unlimited
#: series. Everything outside the allowlist collapses to ``"OTHER"``.
ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})

OTHER_METHOD_LABEL = "OTHER"

#: S6 ingestion gauges: one series per document status (the closed public
#: vocabulary) plus the ingestion queue depth. Both are scraped, never
#: accumulated in process, so a restart cannot report stale counts.
INGESTION_STATUSES = tuple(status.value for status in DocumentStatus)
DOCUMENTS_TOTAL_METRIC = "raguard_documents_total"
INGESTION_QUEUE_DEPTH_METRIC = "raguard_ingestion_queue_depth"


def normalize_method_label(method: str) -> str:
    """Map a raw HTTP method to its fixed metric label."""
    candidate = (method or "").upper()
    return candidate if candidate in ALLOWED_METHODS else OTHER_METHOD_LABEL


request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "raguard_request_id", default=None
)

access_logger = logging.getLogger("raguard_api.access")
logger = logging.getLogger(__name__)


def get_request_id() -> str | None:
    """Request id for the current task, if inside a request."""
    return request_id_ctx.get()


def _coerce_request_id(raw: str | None) -> str:
    candidate = (raw or "").strip()
    if candidate and len(candidate) <= MAX_REQUEST_ID_LENGTH:
        return candidate
    return uuid.uuid4().hex


class JsonFormatter(logging.Formatter):
    """One JSON object per line with a fixed, secret-free field set.

    ``request_id`` falls back to the request contextvar so log calls that do
    not pass an explicit ``extra`` still correlate; ``method``/``path``/
    ``status``/``duration_ms`` come from the access record ``extra`` and are
    ``None`` for non-request logs. Only these keys are ever rendered.
    """

    FIELDS = (
        "timestamp",
        "level",
        "logger",
        "message",
        "request_id",
        "method",
        "path",
        "status",
        "duration_ms",
    )

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None) or request_id_ctx.get(),
            "method": getattr(record, "method", None),
            "path": getattr(record, "path", None),
            "status": getattr(record, "status", None),
            "duration_ms": getattr(record, "duration_ms", None),
        }
        return json.dumps(payload, separators=(",", ":"))


def configure_logging(*, json_format: bool = True) -> None:
    """Point the API root logger (``raguard_api``) at the F7 formatter.

    Idempotent: previous handlers installed by this function are replaced, so
    repeated ``create_app`` calls (tests, reload) never duplicate lines. The
    stdlib root and uvicorn loggers are left untouched by design (see module
    docstring); only the level of the ``raguard_api`` logger is ensured.
    """
    api_logger = logging.getLogger("raguard_api")
    for handler in list(api_logger.handlers):
        if getattr(handler, "_raguard_observability", False):
            api_logger.removeHandler(handler)
    if json_format:
        formatter: logging.Formatter = JsonFormatter()
    else:
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    handler._raguard_observability = True  # type: ignore[attr-defined]
    api_logger.addHandler(handler)
    if api_logger.level == logging.NOTSET:
        api_logger.setLevel(logging.INFO)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class IngestionSource(Protocol):
    """Scrape-time ingestion gauges (S6): document status counts, queue depth."""

    async def document_counts(self) -> dict[str, int]: ...
    async def queue_depth(self) -> int: ...


def render_ingestion_gauges(
    *, documents: Mapping[str, int] | None = None, queue_depth: int | None = None
) -> str:
    """Render the ingestion gauges; an unavailable half is omitted, never faked.

    Every status in the closed vocabulary renders, including zero, so
    backlog/stuck alert expressions always resolve a series instead of going
    silently empty when the last pending document drains.
    """
    lines: list[str] = []
    if documents is not None:
        lines += [
            f"# HELP {DOCUMENTS_TOTAL_METRIC} Documents per ingestion status.",
            f"# TYPE {DOCUMENTS_TOTAL_METRIC} gauge",
        ]
        for status in INGESTION_STATUSES:
            lines.append(
                f'{DOCUMENTS_TOTAL_METRIC}{{status="{_escape_label(status)}"}}'
                f" {int(documents.get(status, 0))}"
            )
    if queue_depth is not None:
        lines += [
            f"# HELP {INGESTION_QUEUE_DEPTH_METRIC} Jobs waiting in the ingestion queue.",
            f"# TYPE {INGESTION_QUEUE_DEPTH_METRIC} gauge",
            f"{INGESTION_QUEUE_DEPTH_METRIC} {int(queue_depth)}",
        ]
    return "\n".join(lines) + ("\n" if lines else "")


class DatabaseQueueIngestionSource:
    """S6 ingestion gauges read from PostgreSQL and the Arq queue at scrape time.

    One grouped count over ``documents`` plus ``ZCARD`` on the ingestion queue
    (arq keeps queues as sorted sets, so the cardinality is the pending-job
    depth). Clients are built per scrape through injectable factories — the
    same convention as the readiness checks — so nothing is cached and tests
    never touch the network.
    """

    def __init__(
        self,
        *,
        session_factory: Any,
        redis_url: str,
        queue_name: str = ARQ_QUEUE_NAME,
        redis_client_factory: Callable[[str], Any] | None = None,
        timeout_seconds: float = READY_TIMEOUT_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._redis_url = redis_url
        self._queue_name = queue_name
        self._redis_client_factory = redis_client_factory or _create_redis_client
        self._timeout_seconds = timeout_seconds

    async def document_counts(self) -> dict[str, int]:
        from sqlalchemy import func, select

        from raguard_api.documents.models import Document

        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(Document.status, func.count()).group_by(Document.status)
                )
            ).all()
        counts = dict.fromkeys(INGESTION_STATUSES, 0)
        for status, count in rows:
            if status in counts:
                counts[status] = int(count)
        return counts

    async def queue_depth(self) -> int:
        client = self._redis_client_factory(self._redis_url)
        try:
            depth = await asyncio.wait_for(
                client.zcard(self._queue_name), timeout=self._timeout_seconds
            )
        finally:
            await _close_redis(client)
        return int(depth)


class _Histogram:
    """Fixed-bucket Prometheus histogram: O(1) memory per series.

    Keeps one counter per finite bucket plus the implicit ``+Inf`` slot, so a
    process that serves millions of requests holds the same memory as one
    that serves ten.
    """

    __slots__ = ("_counts", "count", "total")

    def __init__(self) -> None:
        self._counts = [0] * len(HISTOGRAM_BUCKETS)
        self.count = 0
        self.total = 0.0

    def observe(self, value: float) -> None:
        self.count += 1
        self.total += value
        for index, bucket in enumerate(HISTOGRAM_BUCKETS):
            if value <= bucket:
                self._counts[index] += 1

    def cumulative(self) -> list[int]:
        """Per-bucket cumulative counts in Prometheus ``le`` semantics."""
        return list(self._counts)


class MetricsRegistry:
    """Minimal in-process Prometheus registry (no new dependencies).

    Series use the FastAPI route template (``/api/documents/{id}``) as the
    ``path_template`` label — never the raw path — so high-cardinality ids
    cannot explode series count. Unmatched paths (404s) use ``"unknown"``.
    """

    def __init__(self) -> None:
        self._requests: dict[tuple[str, str, str], int] = {}
        # Fixed-bucket aggregation: memory is O(series), never O(requests).
        # Each series keeps one counter per HISTOGRAM_BUCKETS entry plus the
        # +Inf overflow slot, so a long-running process cannot grow without
        # bound (the pre-fix version appended every raw sample forever).
        self._durations: dict[tuple[str, str], _Histogram] = {}
        self._ready = 1
        self._rate_limited = 0

    def observe_request(
        self, *, method: str, path_template: str, status: int, duration_seconds: float
    ) -> None:
        label = normalize_method_label(method)
        key = (label, path_template, str(status))
        self._requests[key] = self._requests.get(key, 0) + 1
        histogram = self._durations.get((label, path_template))
        if histogram is None:
            histogram = _Histogram()
            self._durations[(label, path_template)] = histogram
        histogram.observe(max(0.0, float(duration_seconds)))

    def set_ready(self, ready: bool) -> None:
        self._ready = 1 if ready else 0

    def inc_rate_limited(self) -> None:
        """Count an F4 rejection (called by the rate-limit middleware)."""
        self._rate_limited += 1

    def reset(self) -> None:
        self._requests.clear()
        self._durations.clear()
        self._ready = 1
        self._rate_limited = 0

    def render(self) -> str:
        lines = [
            "# HELP raguard_http_requests_total Total HTTP requests.",
            "# TYPE raguard_http_requests_total counter",
        ]
        for method, template, status in sorted(self._requests):
            count = self._requests[(method, template, status)]
            lines.append(
                f'raguard_http_requests_total{{method="{_escape_label(method)}",'
                f'path_template="{_escape_label(template)}",status="{_escape_label(status)}"}}'
                f" {count}"
            )
        lines += [
            "# HELP raguard_http_request_duration_seconds HTTP request duration in seconds.",
            "# TYPE raguard_http_request_duration_seconds histogram",
        ]
        for method, template in sorted(self._durations):
            histogram = self._durations[(method, template)]
            labels = f'method="{_escape_label(method)}",path_template="{_escape_label(template)}"'
            for bucket, cumulative in zip(HISTOGRAM_BUCKETS, histogram.cumulative(), strict=True):
                lines.append(
                    f"raguard_http_request_duration_seconds_bucket{{{labels},"
                    f'le="{bucket}"}} {cumulative}'
                )
            lines.append(
                f'raguard_http_request_duration_seconds_bucket{{{labels},le="+Inf"}}'
                f" {histogram.count}"
            )
            lines.append(f"raguard_http_request_duration_seconds_sum{{{labels}}} {histogram.total}")
            lines.append(
                f"raguard_http_request_duration_seconds_count{{{labels}}} {histogram.count}"
            )
        lines += [
            "# HELP raguard_ready Readiness gauge (1 ready, 0 degraded).",
            "# TYPE raguard_ready gauge",
            f"raguard_ready {self._ready}",
            "# HELP raguard_http_rate_limited_total Total requests rejected by rate limiting.",
            "# TYPE raguard_http_rate_limited_total counter",
            f"raguard_http_rate_limited_total {self._rate_limited}",
        ]
        return "\n".join(lines) + "\n"


_default_registry = MetricsRegistry()


def get_default_registry() -> MetricsRegistry:
    """Process-wide registry shared by the middleware and /metrics."""
    return _default_registry


class ObservabilityMiddleware(BaseHTTPMiddleware):
    """Request-id + access log + metrics in one pass (outermost middleware).

    Must be added after the rate-limit middleware so denials (which never
    reach ``call_next`` of inner layers) are still observed, logged, and
    stamped with the request id on their way out.
    """

    def __init__(self, app: Any, *, registry: MetricsRegistry | None = None) -> None:
        super().__init__(app)
        self._registry = registry or get_default_registry()

    async def dispatch(self, request: Request, call_next):
        request_id = _coerce_request_id(request.headers.get(REQUEST_ID_HEADER))
        request.state.request_id = request_id
        token = request_id_ctx.set(request_id)
        start = time.perf_counter()
        try:
            response = await call_next(request)
            status = response.status_code
        except Exception:
            status = 500
            raise
        finally:
            duration_seconds = time.perf_counter() - start
            route = request.scope.get("route")
            template = getattr(route, "path", None) or "unknown"
            self._registry.observe_request(
                method=request.method,
                path_template=template,
                status=status,
                duration_seconds=duration_seconds,
            )
            # url.path never includes the query string; duration with ms precision.
            access_logger.info(
                "request",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status": status,
                    "duration_ms": round(duration_seconds * 1000, 3),
                },
            )
            request_id_ctx.reset(token)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response


def _create_redis_client(redis_url: str) -> Any:
    """Build a Redis client for a one-shot scrape/readiness read (lazy import)."""
    import redis.asyncio as redis_async

    return redis_async.from_url(redis_url)


async def _close_redis(client: Any) -> None:
    """Close a per-read client; the close path must never fail the read."""
    aclose = getattr(client, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:  # noqa: BLE001 - close path must not fail readiness or scrape
        pass


async def _default_db_check(session_factory: Any) -> None:
    from sqlalchemy import text

    async with session_factory() as session:
        await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=READY_TIMEOUT_SECONDS)


async def _default_redis_check(redis_url: str) -> None:
    client = _create_redis_client(redis_url)
    try:
        await asyncio.wait_for(client.ping(), timeout=READY_TIMEOUT_SECONDS)
    finally:
        await _close_redis(client)


CheckFn = Callable[[], Awaitable[None]]


def create_observability_router(
    *,
    session_factory: Any = None,
    redis_url: str = "",
    checks: dict[str, CheckFn] | None = None,
    registry: MetricsRegistry | None = None,
    ingestion: IngestionSource | None = None,
) -> APIRouter:
    """Liveness, readiness, and Prometheus exposition (no rate limiting).

    ``checks`` overrides ``{"db": ..., "redis": ...}`` with test doubles; each
    check raises on failure. Responses never carry internal detail — labels
    are ``ok``/``error`` only. ``ingestion`` enables the S6 scrape-time gauges;
    without it the payload is the in-process registry alone.
    """
    active_registry = registry or get_default_registry()
    if checks is not None:
        db_check = checks.get("db")
        redis_check = checks.get("redis")
    else:
        db_check = None
        redis_check = None
    if db_check is None:
        if session_factory is None:
            raise ValueError("session_factory or checks['db'] is required")

        async def db_check() -> None:
            await _default_db_check(session_factory)

    if redis_check is None:

        async def redis_check() -> None:
            await _default_redis_check(redis_url)

    router = APIRouter()

    @router.get("/health")
    async def _health() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/ready")
    async def _ready() -> Response:
        results = await asyncio.gather(
            _run_check("postgres", db_check),
            _run_check("redis", redis_check),
            return_exceptions=False,
        )
        checks_out = {name: state for name, state in results}
        ready = all(state == "ok" for _, state in results)
        active_registry.set_ready(ready)
        if ready:
            return Response(
                content=json.dumps({"status": "ok", "checks": checks_out}, separators=(",", ":")),
                media_type="application/json",
            )
        return Response(
            content=json.dumps({"status": "degraded", "checks": checks_out}, separators=(",", ":")),
            status_code=503,
            media_type="application/json",
        )

    @router.get("/metrics")
    async def _metrics() -> Response:
        body = active_registry.render()
        if ingestion is not None:
            body += await _render_ingestion(ingestion)
        return Response(
            content=body,
            media_type="text/plain; version=0.0.4",
        )

    return router


async def _collect_optional[T](collect: Callable[[], Awaitable[T]], label: str) -> T | None:
    """Run one scrape-time read; a failure drops only that gauge group."""
    try:
        return await collect()
    except Exception:  # noqa: BLE001 - a grafana/alert gap must not break /metrics
        logger.warning("ingestion gauge collection failed: %s", label)
        return None


async def _render_ingestion(source: IngestionSource) -> str:
    documents = await _collect_optional(source.document_counts, "document status counts")
    queue_depth = await _collect_optional(source.queue_depth, "ingestion queue depth")
    return render_ingestion_gauges(documents=documents, queue_depth=queue_depth)


async def _run_check(name: str, check: CheckFn) -> tuple[str, str]:
    try:
        await check()
    except Exception:  # noqa: BLE001 - readiness maps every failure to "error"
        logger.warning("readiness check failed: %s", name)
        return (name, "error")
    return (name, "ok")
