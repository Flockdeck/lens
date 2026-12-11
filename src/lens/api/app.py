"""FastAPI app factory: `uvicorn lens.api.app:create_app --factory`."""

import asyncio
import ipaddress
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.platform_collector import PlatformCollector
from prometheus_client.process_collector import ProcessCollector
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.responses import Response as StarletteResponse
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

import lens.web
from lens.api.limits import (
    BodySizeLimit,
    RequestTooLarge,
    request_too_large_handler,
)
from lens.api.local import LocalOnly
from lens.api.logging import setup_logging
from lens.api.routers import (
    batches,
    config,
    health,
    sessions,
    stats,
)
from lens.api.routers import (
    settings as settings_router,
)
from lens.config import Settings, get_settings
from lens.db.session import make_engine, read_sessionmaker

log = logging.getLogger("lens.api")

# The web directory serves only these kinds of file. An allow-list, not a list of hidden
# suffixes: Windows opens a name without regard to case, drops trailing dots and spaces and
# accepts stream suffixes such as `::$DATA`, so `__init__.PY` and `__init__.py.` reach the real
# source file and a deny-list on the text of the name misses them.
_SERVED_SUFFIXES = (".html", ".css", ".js", ".svg", ".txt", ".woff2", ".ico", ".png")
# Responses under these prefixes carry recording-derived data: never cache them.
_NO_STORE_PREFIXES = ("/sessions", "/batches", "/stats", "/config", "/settings")


def warn_if_not_loopback(host: str) -> bool:
    """Log a warning when the API is about to listen beyond this machine. Returns True if it
    did. For `lens api --host`: the default should be 127.0.0.1; pass 0.0.0.0
    explicitly only where something else (e.g. a container network) limits who can connect."""
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        logging.getLogger("lens.api").warning(
            "listening on a non-loopback address; recordings are sensitive and must not be "
            "reachable from other machines",
            extra={"host": host},
        )
    return not loopback


def _is_served(path: str) -> bool:
    """True for the root, a folder (served as its index.html) or a name whose suffix is on the
    allow-list. Case, trailing dots and spaces are ignored the way Windows ignores them, so a
    name that would open a source file under another spelling is not on it either."""
    if path in ("", ".") or path.endswith("/"):
        return True
    name = path.replace("\\", "/").rsplit("/", 1)[-1].rstrip(". ").lower()
    return name.endswith(_SERVED_SUFFIXES)


class WebFiles(StaticFiles):
    """StaticFiles that serves only web assets, never the package's Python sources, and that makes
    the browser check with the server each time (a cheap 304 when nothing changed), so an upgraded
    program never runs against the scripts of the old one."""

    async def get_response(self, path: str, scope: Scope) -> StarletteResponse:
        if not _is_served(path):
            response = await super().get_response("\0not-found", scope)
        else:
            response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(settings: Settings | None = None, *, run_worker: bool = False) -> FastAPI:
    """`run_worker=True` (what `lens serve` does) migrates the database and runs the
    enrichment worker and retention cleanup inside the app's own event loop, so one process is
    the whole service. Tests leave it off and drive the worker themselves."""
    settings = settings or get_settings()
    setup_logging(settings.log_level, settings.log_file, settings.data_dir)

    engine = make_engine(settings)

    # No interactive docs: the stock page loads its scripts from a CDN, and nothing may call out.
    app = FastAPI(
        title="lens",
        lifespan=_lifespan(settings, engine, run_worker),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_exception_handler(RequestTooLarge, request_too_large_handler)
    # Added first, so innermost: counts streamed upload bytes (also for chunked bodies).
    app.add_middleware(BodySizeLimit, max_bytes=settings.max_request_bytes, path="/batches")
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
    app.state.read_sessionmaker = read_sessionmaker(engine)
    _observe(app)

    app.include_router(health.router)
    app.include_router(batches.router)
    app.include_router(sessions.router)
    app.include_router(stats.router)
    app.include_router(config.router)
    app.include_router(settings_router.router)
    # Added last, so outermost: a request for another host name, or a write from another site's
    # page, is turned away before anything else sees it. It stands in for an API token
    # (api/local.py).
    app.add_middleware(LocalOnly, allowed_hosts=settings.allowed_hosts)

    web_dir = Path(lens.web.__file__).parent
    app.mount("/", WebFiles(directory=web_dir, html=True), name="web")
    return app


def _lifespan(
    settings: Settings, engine: AsyncEngine, run_worker: bool
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """The app's lifespan: with `run_worker`, the migration and the worker at start, and the
    worker drained at the end; always, the enricher, store and engine closed at the end."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        worker: asyncio.Task[None] | None = None
        if run_worker:
            from lens.db.migrate import upgrade_async
            from lens.runtime_settings import DynamicEnricher
            from lens.storage.base import build_store
            from lens.worker.loop import run_worker as worker_loop

            await upgrade_async(settings)
            app.state.store = build_store(settings)
            app.state.enricher = DynamicEnricher(app.state.sessionmaker, settings)
            worker = asyncio.create_task(
                worker_loop(
                    app.state.sessionmaker, app.state.store, app.state.enricher, settings, stop
                )
            )
        yield
        if worker is not None:
            stop.set()  # drains: in-flight items get `shutdown_grace_seconds`, then are re-queued
            await _quietly("worker stopped badly", worker)
        enricher = getattr(app.state, "enricher", None)
        if enricher is not None and hasattr(enricher, "aclose"):
            await _quietly("enricher close failed", enricher.aclose())
        store = getattr(app.state, "store", None)  # only set once the lazy provider built it
        if store is not None:
            await _quietly("store close failed", store.aclose())
        await engine.dispose()

    return lifespan


async def _quietly(message: str, done: Awaitable[None]) -> None:
    """Await `done`, logging `message` with the exception's type, and nothing else of it, if it
    fails: shutting down goes on."""
    try:
        await done
    except Exception as exc:
        log.warning(message, extra={"exc_type": type(exc).__name__})


def _observe(app: FastAPI) -> None:
    """Set up the app's metrics, and the middleware that gives each request an id, counts and
    times it, logs it and marks recording data as not to be cached."""
    registry = CollectorRegistry()
    ProcessCollector(registry=registry)
    PlatformCollector(registry=registry)
    app.state.registry = registry
    app.state.queue_depth = Gauge(
        "lens_queue_items",
        "Batch items by status",
        ["status"],
        registry=registry,
    )
    requests_total = Counter(
        "lens_http_requests_total",
        "HTTP requests",
        ["method", "route", "status"],
        registry=registry,
    )
    request_seconds = Histogram(
        "lens_http_request_seconds",
        "HTTP request latency",
        ["method", "route"],
        registry=registry,
    )

    @app.middleware("http")
    async def observe(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = uuid.uuid4().hex
        started = time.perf_counter()
        status_code = 500
        response: Response
        try:
            response = await call_next(request)
            status_code = response.status_code
        except Exception:
            # Log the type and file:line frames only (see JsonFormatter); never the message.
            log.error(
                "unhandled exception",
                extra={"request_id": request_id, "method": request.method},
                exc_info=True,
            )
            response = JSONResponse(
                {"detail": "internal server error", "request_id": request_id}, status_code=500
            )
        response.headers["X-Request-ID"] = request_id
        if request.url.path.startswith(_NO_STORE_PREFIXES):
            response.headers["Cache-Control"] = "no-store"
        elapsed = time.perf_counter() - started
        route = getattr(request.scope.get("route"), "path", "unmatched")
        requests_total.labels(request.method, route, str(status_code)).inc()
        request_seconds.labels(request.method, route).observe(elapsed)
        extra: dict[str, Any] = {
            "request_id": request_id,
            "method": request.method,
            "route": route,
            "status": status_code,
            "duration_ms": round(elapsed * 1000, 1),
        }
        log.info("request", extra=extra)
        return response
