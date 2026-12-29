from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
from asyncio import sleep as _dashboard_sleep
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from functools import partial, wraps
from inspect import signature
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select

from app._startup_proof import CHALLENGE_HEADER, PROOF_HEADER, startup_proof
from app.asyncio_windows_accept import apply_patch as _apply_accept_patch
from app.config import AppConfig
from app.runtime_logging import startup_stage
from app import codex_wake
from app.dashboard import mount_dashboard
from app.claude_wake import (
    drain_claude_relay_wakes,
    recover_claude_registration_intents,
    start_claude_wake_reconciler,
    stop_claude_relay_wake_admission,
)
from app.claude_wake_binding import binding_fingerprint, binding_for_relay_database, service_marker_path, write_json_atomic
from app.dependencies import (
    _load_vector_index,
    acquire_vector_owner,
    build_claude_wake_registry,
    build_router,
    build_service,
    build_storage_provider,
    recover_expired_relay_wakes,
)
from app.snapshot import resolve_live_db_path
from app.relay_wake_health import relay_wake_health
from app.relay_trace import RelayTraceWriter
from core.observability import QueryStats
from core.relay import RelayService, RelayUnavailableError
from core.service import PalliumService
from semantic.agent_conversation_memory_routing import RoutingOverrides
from storage.metrics import MetricsStore
from storage.sqlite import SQLiteStorageProvider
from storage.sqlite_schema import (
    HistoricalLookupReuseEventRecord,
    MemoryObjectRecord,
    SourceItemRecord,
)

if TYPE_CHECKING:
    from core.rebuild_coordinator import RebuildCoordinator

logger = logging.getLogger(__name__)

# Patch upstream CPython defect that closes the listening socket on a
# single misbehaving client (WinError 64 etc.). Must run before uvicorn
# binds the server, hence module-level. No-op on non-Windows.
_apply_accept_patch()

RECONCILE_INTERVAL_SECONDS = 2.0

_DASHBOARD_READS = {
    "/status", "/debug/queue/health", "/dashboard/api/relay/summary",
    "/dashboard/api/relay/messages", "/dashboard/api/relay/sessions", "/dashboard/api/relay/overview",
}


def _dashboard_priority(app, *, wait):
    # Pure ASGI: no extra task, body buffering or scheduling point on Relay requests.
    async def handle(scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "GET" and scope["path"] in _DASHBOARD_READS:
            if not await wait(Request(scope, receive)):
                await JSONResponse({"error": "request interrupted"}, status_code=503)(scope, receive, send)
                return
        await app(scope, receive, send)

    return handle


def _write_launch_token() -> Path | None:
    """Write an advisory PID receipt, not readiness or process authority.

    No-op when ``PALLIUM_API_LAUNCH_TOKEN`` is unset, so this stays compatible
    with direct invocations (`python -m app.run serve ...`) that don't go
    through the supervisor.
    """
    if not os.environ.get("PALLIUM_API_LAUNCH_TOKEN"):
        return None
    home_env = os.environ.get("PALLIUM_HOME")
    home = Path(home_env) if home_env else Path.home() / ".pallium"
    run_dir = home / "run"
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        token_path = run_dir / "api_token"
        # Readers must never see a partially written receipt.
        tmp_path = token_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        os.replace(tmp_path, token_path)
        return token_path
    except OSError as exc:
        logger.warning("failed to write launch token: %s", exc)
        return None


def _remove_launch_token(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _start_reconcile_thread(
    service: PalliumService,
    *,
    interval: float = RECONCILE_INTERVAL_SECONDS,
    reconcile_done: threading.Event | None = None,
    reconcile_failed: threading.Event | None = None,
    bootstrap: bool = False,
    owned_threads: list[threading.Thread] | None = None,
    rebuild_coordinator=None,
) -> threading.Event:
    """Start a daemon thread that periodically reconciles SQLite into the vector index.

    The server process is the sole vector index owner. This thread syncs
    IndexEntry records (written by processor subprocesses to SQLite) into
    the in-memory vector index. Searches take no lock and read an immutable
    view, so they run alongside replay and checkpoints.
    """
    stop = threading.Event()

    def replayed() -> None:
        if reconcile_failed is not None:
            reconcile_failed.clear()
        if reconcile_done is not None:
            reconcile_done.set()

    def reconcile() -> None:
        startup = reconcile_done is not None and not reconcile_done.is_set()
        try:
            service.reconcile_vector_index(
                raise_errors=startup, should_stop=stop.is_set, on_replayed=replayed,
            )
        except Exception:
            if startup and reconcile_failed is not None:
                reconcile_failed.set()
            logger.exception("Vector reconciliation failed")

    def loop() -> None:
        rebuild_thread = getattr(rebuild_coordinator, "_thread", None)
        if bootstrap and rebuild_thread is not None:
            # Reconcile the replacement index, not new-model vectors into the old index.
            while rebuild_thread.is_alive() and not stop.is_set():
                rebuild_thread.join(interval)
                rebuild_coordinator.check_stall()
        if bootstrap and not stop.is_set():
            reconcile()
        while not stop.wait(interval):
            if rebuild_coordinator is not None:
                rebuild_coordinator.check_stall()
            reconcile()

    thread = threading.Thread(target=loop, daemon=True, name="vector-reconcile")
    if owned_threads is not None:
        owned_threads.append(thread)
    thread.start()
    return stop


def _build_mcp(bind_host: str | None, *, tool_adapter=None):
    try:
        from app.mcp.server import create_server as create_mcp_server
        # The ASGI listener owns the bind; FastMCP's mount settings do not.
        mcp_server = create_mcp_server(
            host="0.0.0.0", relay_bind_host=bind_host or "", tool_adapter=tool_adapter,
        )
        mcp_app = mcp_server.streamable_http_app()
        return mcp_app, mcp_server.session_manager
    except ImportError:
        logger.warning("MCP endpoint not available: mcp[cli] not installed. Run: pip install 'mcp[cli]'")
        return None, None


def create_app(config: AppConfig | None = None, routing_overrides: RoutingOverrides | None = None,
               *, _relay_expiry_database_url: str | None = None,
               bind_host: str | None = None, _production_mcp_owned: bool = False) -> FastAPI:
    mcp_app, session_manager = (None, None) if _production_mcp_owned else _build_mcp(bind_host)

    resolved_config = config or AppConfig.from_env()
    claude_binding = binding_for_relay_database(resolved_config.resolved_relay_sqlite_url)

    # Create MetricsStore from storage before building the service so we can
    # wire it into QueryStats at construction time.
    metrics_store: MetricsStore | None = None
    early_storage: SQLiteStorageProvider | None = None
    try:
        with startup_stage("early_storage"):
            early_storage = build_storage_provider(resolved_config)
        if isinstance(early_storage, SQLiteStorageProvider):
            metrics_store = MetricsStore(early_storage._session_factory)
    except Exception:
        logger.warning("MetricsStore could not be initialized; metrics persistence disabled", exc_info=True)

    query_stats = QueryStats(metrics_store=metrics_store)
    vector_state_seen = None  # What construction's vector load can have seen; ownership revalidates against it.
    if early_storage is not None:
        with contextlib.suppress(Exception):
            vector_state_seen = early_storage.vector_state()
    try:
        with startup_stage("build_service"):
            build_result = build_service(resolved_config, routing_overrides=routing_overrides, query_stats=query_stats, metrics_store=metrics_store, storage=early_storage)
    except BaseException:
        if early_storage is not None:
            early_storage.close()
        raise
    service = build_result.service
    relay_trace_writer = None
    resources_closed = False

    def close_resources() -> None:
        nonlocal resources_closed
        if resources_closed:
            return
        resources_closed = True
        with contextlib.ExitStack() as cleanup_stack:
            providers = (service._storage, early_storage)
            for index, provider in enumerate(providers):
                if any(provider is previous for previous in providers[:index]):
                    continue
                if isinstance(provider, SQLiteStorageProvider):
                    cleanup_stack.callback(provider.close)
            cleanup_stack.callback(service.close)
            if relay_trace_writer is not None:
                cleanup_stack.callback(relay_trace_writer.close)
    if _relay_expiry_database_url is not None:
        try:
            build_result.storage.enable_managed_relay_expiry(_relay_expiry_database_url)
        except BaseException:
            with contextlib.suppress(BaseException):
                close_resources()
            raise
    relay_limiter = anyio.CapacityLimiter(4)
    # Reads need no write lock. Writes that wait for it must not take their workers.
    relay_read_limiter = anyio.CapacityLimiter(2)
    wake_admission_limiter = anyio.CapacityLimiter(3)
    diagnostic_limiter = anyio.CapacityLimiter(2)
    operations = threading.Condition()
    active_operations = 0
    relay_submitted = relay_finished = 0
    closing = False

    async def wait_for_relay_gap(request: Request) -> bool:
        if request.headers.get("X-Pallium-Dashboard") != "background":
            return True
        # Give simultaneous sends a head start without occupying a diagnostic
        # worker or the dashboard reader. At the cap use normal admission.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 1
        if await request.is_disconnected():
            return False
        while (remaining := deadline - loop.time()) > 0:
            with operations:
                finished = relay_finished
            await _dashboard_sleep(min(.015, remaining))
            if await request.is_disconnected():
                return False
            with operations:
                if closing or resources_closed:
                    return False
                # Equality requires idle at both ends and no intervening submission.
                if finished == relay_submitted:
                    break
        return True

    async def run_operation(operation, limiter, admission_limiter=None):
        nonlocal active_operations, relay_submitted
        worker_started = False
        released_before_start = False
        admission_acquired = False
        borrower = object()
        loop = asyncio.get_running_loop()
        with operations:
            if limiter is diagnostic_limiter and (closing or resources_closed):
                raise HTTPException(503, "Service shutting down")
            active_operations += 1
            if limiter is relay_limiter:
                relay_submitted += 1

        def finish_locked():
            nonlocal active_operations, relay_finished
            active_operations -= 1
            if limiter is relay_limiter:
                relay_finished += 1
            operations.notify_all()

        def tracked_operation():
            nonlocal worker_started
            with operations:
                if released_before_start:
                    return None
                worker_started = True
            try:
                return operation()
            finally:
                try:
                    if admission_acquired:
                        # The worker owns this permit even if its awaiting task cancels.
                        # Shutdown can synchronously drain workers on the loop thread.
                        try:
                            loop.call_soon_threadsafe(admission_limiter.release_on_behalf_of, borrower)
                        except RuntimeError:
                            if not loop.is_closed():
                                raise
                finally:
                    with operations:
                        finish_locked()

        try:
            # Wake work must leave a worker available for durable operations.
            # Count work before either gate so cancellation and shutdown also see it.
            if admission_limiter is not None:
                await admission_limiter.acquire_on_behalf_of(borrower)
                admission_acquired = True
            return await anyio.to_thread.run_sync(
                tracked_operation,
                abandon_on_cancel=False,
                limiter=limiter,
            )
        finally:
            with operations:
                if not worker_started:
                    released_before_start = True
                    finish_locked()
                    if admission_acquired:
                        admission_limiter.release_on_behalf_of(borrower)
    async def run_relay_operation(operation):
        return await run_operation(operation, relay_limiter)

    async def run_relay_read_operation(operation):
        return await run_operation(operation, relay_read_limiter)

    async def run_wake_relay_operation(operation):
        return await run_operation(operation, relay_limiter, wake_admission_limiter)

    async def run_diagnostic_operation(operation):
        return await run_operation(operation, diagnostic_limiter)

    def wait_for_operations(timeout: float | None = None) -> bool:
        with operations:
            return operations.wait_for(lambda: active_operations == 0, timeout=timeout)

    wait_for_relay_operations = wait_for_operations
    # Record service_start lifecycle event (fire-and-forget)
    if metrics_store is not None:
        try:
            metrics_store.record(
                "system", "service_start",
                payload={
                    "packages_enabled": [
                        name
                        for name, package in resolved_config.semantic_packages.items()
                        if package.enabled
                    ]
                },
            )
        except Exception:
            pass

    @contextlib.asynccontextmanager
    async def app_lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        lifespan_started = time.monotonic()
        logger.info("startup stage=lifespan outcome=start pid=%s", os.getpid())
        # The production wrapper owns its token until its initializer settles.
        token_path = (None if getattr(app_instance.state, "_production_bootstrap", False)
                      else _write_launch_token())
        app_instance.state._launch_token_path = token_path
        stop = rebuild_coordinator = vector_owner = None
        vector_owned = False
        claude_wake_reconciler = shadow_service = inventory_service = retained_service = relay_service = None
        owned_threads: list[threading.Thread] = []
        cleaned = False

        def cleanup() -> None:
            nonlocal cleaned, closing
            if cleaned:
                return
            cleaned = True
            with operations:
                closing = True
            app_instance.state._lifespan_complete = False
            stop_claude_relay_wake_admission(claude_wake_registry)
            codex_wake.stop_codex_relay_wake_admission(codex_wake_registry)
            if stop is not None:
                stop.set()
            for worker in (retained_service, inventory_service, shadow_service,
                           claude_wake_reconciler, rebuild_coordinator):
                thread = getattr(worker, "thread", None) or getattr(worker, "_thread", None)
                if thread is not None and thread not in owned_threads:
                    owned_threads.append(thread)
            if rebuild_coordinator is not None:
                try:
                    rebuild_coordinator.stop(timeout=0)
                except Exception:
                    logger.warning("Vector rebuild worker shutdown failed")
            if retained_service is not None:
                try:
                    retained_service.stop()
                except Exception:
                    logger.warning("Codex retained worker shutdown failed")
            codex_wake_registry.retained_service = None
            if inventory_service is not None:
                try:
                    inventory_service.stop()
                except Exception:
                    logger.warning("Codex inventory worker shutdown failed")
            if shadow_service is not None:
                try:
                    shadow_service.stop()
                except Exception:
                    logger.warning("Codex shadow worker shutdown failed")
            claude_wake_registry.set_reconcile_signal(None)
            if claude_wake_reconciler is not None:
                try:
                    claude_wake_reconciler.stop()
                except Exception:
                    logger.warning("Claude wake reconciler shutdown failed")
            _remove_launch_token(token_path)
            # Bounded stop timeouts do not prove that storage users have exited.
            for thread in owned_threads:
                if thread.ident is not None:
                    thread.join()
            wait_for_operations()
            if vector_owned:  # Only an established owner publishes; a lost or unfinished claim never does.
                try:  # Clean close: publish replayed changes so the next start replays less.
                    service.checkpoint_vector_index()
                except Exception:
                    logger.warning("Vector checkpoint at shutdown failed", exc_info=True)
            drain_claude_relay_wakes(claude_wake_registry)
            codex_wake.drain_codex_relay_wakes(codex_wake_registry)
            try:
                close_resources()
            finally:
                if vector_owner:  # Publishers are joined and the final checkpoint is written.
                    vector_owner.release()

        def claim_vector_owner() -> tuple[bool, str]:
            """Own the vector index before any replay, rebuild or checkpoint; reload a superseded generation."""
            nonlocal vector_owner, vector_owned
            holder, provider = build_result.index_holder, build_result.embedding_provider
            rebuild_needed, rebuild_reason = build_result.rebuild_needed, build_result.rebuild_reason
            if provider is None or not holder.is_available:
                return rebuild_needed, rebuild_reason
            try:
                vector_owner = acquire_vector_owner(resolved_config.sqlite_url)
            except Exception:
                logger.exception("Vector owner lock unavailable")
                app_instance.state._vector_owner_problem = "vector_owner_lock_unavailable"
                service._vector_embedder._degrade(holder.index, "vector owner lock unavailable")
                return False, ""
            if vector_owner is False:
                app_instance.state._vector_owner_problem = "vector_owner_conflict"
                service._vector_embedder._degrade(holder.index, "vector index owned by another process")
                return False, ""
            # Construction loaded before this lock: another owner may have published, invalidated or rebuilt since.
            try:
                state = service._storage.vector_state()
                key = ("gen", "gen_rev", "epoch", "rebuild_op")
                if vector_state_seen is None or any(state[k] != vector_state_seen[k] for k in key):
                    logger.warning("Vector checkpoint changed before ownership; reloading generation %s", state["gen"])
                    reloaded, rebuild_reason = _load_vector_index(resolved_config.vector_index, provider, service._storage)
                    if not rebuild_reason:
                        from core.rebuild_coordinator import raw_source_vector_backfill_needed
                        if raw_source_vector_backfill_needed(service._storage):
                            rebuild_reason = "eligible raw sources missing vector entries"
                    with holder.mutation:
                        holder.swap(reloaded)
                    rebuild_needed = bool(rebuild_reason)
            except Exception:
                logger.exception("Vector checkpoint could not be revalidated after acquiring ownership")
                app_instance.state._vector_owner_problem = "vector_checkpoint_revalidation_failed"
                service._vector_embedder._degrade(holder.index, "vector checkpoint revalidation failed")
                if vector_owner:
                    vector_owner.release()
                    vector_owner = None
                return False, ""
            vector_owned = True
            return rebuild_needed, rebuild_reason

        def initialize_runtime() -> None:
            nonlocal stop, rebuild_coordinator, claude_wake_reconciler
            nonlocal shadow_service, inventory_service, retained_service, relay_service
            rebuild_needed, rebuild_reason = claim_vector_owner()
            # Start background rebuild if needed
            if rebuild_needed and build_result.embedding_provider is not None:
                from core.rebuild_coordinator import RebuildCoordinator
                from semantic.agent_conversation_memory_embedding import EMBEDDING_SCHEMA_VERSION

                rebuild_coordinator = RebuildCoordinator(
                    storage=service._storage,
                    embedding_provider=build_result.embedding_provider,
                    index_holder=build_result.index_holder,
                    index_path=build_result.index_path,
                    target_model_name=build_result.embedding_provider.model_name(),
                    target_dimensions=build_result.embedding_provider.dimensions(),
                    target_schema_version=EMBEDDING_SCHEMA_VERSION,
                    reason=rebuild_reason,
                )
                rebuild_coordinator.start()
                app_instance.state._rebuild_coordinator = rebuild_coordinator

            # Start reconcile thread inside lifespan so shutdown stops it cleanly.
            if build_result.index_holder.is_available or rebuild_coordinator is not None:
                reconcile_done = threading.Event()
                app_instance.state._reconcile_done = reconcile_done
                stop = _start_reconcile_thread(
                    service, reconcile_done=reconcile_done, owned_threads=owned_threads,
                    bootstrap=bool(getattr(app_instance.state, "_production_bootstrap", False)),
                    reconcile_failed=app_instance.state._reconcile_failed,
                    rebuild_coordinator=rebuild_coordinator,
                )
                app_instance.state._reconcile_stop = stop
            else:
                app_instance.state._reconcile_done = None

            try:
                binding = claude_binding
                service_port = os.environ.get("PALLIUM_SERVICE_PORT")
                if binding is not None and service_port is not None:
                    port = int(service_port)
                    write_json_atomic(service_marker_path(port), {"port": port, **binding})
                relay_service = RelayService(build_result.storage)
                recover_claude_registration_intents(claude_wake_registry, relay_service, caller="startup")

                def relay_trace(event: dict[str, object]) -> bool:
                    if relay_trace_writer is None:
                        return False
                    return relay_trace_writer.enqueue(
                        relay_service.record_trace_event, event
                    )

                claude_wake_reconciler = start_claude_wake_reconciler(
                    claude_wake_registry,
                    relay_service,
                    claim_recovery=lambda: recover_expired_relay_wakes(
                        relay_service,
                        claude_wake_registry,
                        codex_registry=codex_wake_registry,
                        trace_callback=relay_trace,
                    ),
                    trace_callback=relay_trace,
                )
                claude_wake_registry.set_reconcile_signal(
                    None if claude_wake_reconciler is None else claude_wake_reconciler.signal,
                )
                app_instance.state._claude_wake_reconciler = claude_wake_reconciler
            except RelayUnavailableError:
                app_instance.state._claude_wake_reconciler = None
            except BaseException:
                cleanup()
                raise

            try:
                from app.codex_bridge_pipe import start_shadow_service

                shadow_service = start_shadow_service(build_result.storage)
            except Exception:
                logger.warning("Codex shadow worker unavailable")
            app_instance.state._codex_shadow_service = shadow_service
            try:
                from app.codex_bridge_pipe import start_inventory_service

                inventory_service = start_inventory_service(
                    trial_relay=relay_service, trial_registry=codex_wake_registry,
                )
            except Exception:
                logger.warning("Codex inventory worker unavailable")
            app_instance.state._codex_inventory_service = inventory_service
            try:
                from app.codex_bridge_pipe import start_retained_service

                on_terminal = getattr(app_instance.state, "_on_retained_terminal", None)
                retained_service = (start_retained_service(on_terminal=on_terminal)
                                    if on_terminal is not None else start_retained_service())
            except Exception:
                logger.warning("Codex retained worker unavailable")
            codex_wake_registry.retained_service = retained_service
            app_instance.state._codex_retained_service = retained_service

        try:
            await anyio.to_thread.run_sync(initialize_runtime, abandon_on_cancel=False)
            async with (
                session_manager.run()
                if session_manager is not None
                else contextlib.nullcontext()
            ):
                app_instance.state._lifespan_complete = True
                logger.info("startup stage=lifespan outcome=complete pid=%s elapsed_seconds=%.3f", os.getpid(), time.monotonic() - lifespan_started)
                yield
        finally:
            await anyio.to_thread.run_sync(cleanup, abandon_on_cancel=False)

    app = FastAPI(title="Pallium", version="0.1.0", lifespan=app_lifespan)
    app.add_middleware(_dashboard_priority, wait=wait_for_relay_gap)
    app.state._wait_for_relay_gap = wait_for_relay_gap
    app.state.pallium_service = service
    app.state.metrics_store = metrics_store
    app.state._lifespan_complete = False
    app.state._reconcile_done = None
    app.state._reconcile_failed = threading.Event()
    app.state._rebuild_coordinator = None
    app.state._start_time = time.monotonic()
    app.state._wait_for_operations = wait_for_operations
    app.state._wait_for_relay_operations = wait_for_relay_operations

    @app.get("/health")
    async def health() -> JSONResponse:
        lifespan_ok = getattr(app.state, "_lifespan_complete", False)

        vector_index_configured = service._vector_index is not None
        reconcile_done_event = getattr(app.state, "_reconcile_done", None)
        reconcile_done = reconcile_done_event is not None and reconcile_done_event.is_set()

        # Vector was expected (configured on) but the embedding provider failed
        # to initialize (index is None) → functional but impaired, not "not configured".
        vector_expected = bool(resolved_config.vector_index.enabled)
        owner_problem = getattr(app.state, "_vector_owner_problem", None)
        embedding_provider_ok = not vector_expected or vector_index_configured or owner_problem is not None
        publication_pending = service._vector_embedder.publication_pending

        # Ready when: index present + reconciled, OR vector genuinely not expected.
        # An expected-but-absent index (provider failed) is NOT ready — don't let
        # "index is None" masquerade as "not configured, therefore ready".
        vector_index_ready = not publication_pending and (
            reconcile_done if vector_index_configured else not vector_expected
        )

        ready = lifespan_ok and vector_index_ready

        if not embedding_provider_ok or publication_pending or owner_problem:
            # Impaired: keep HTTP 200 so orchestration doesn't hard-fail; the
            # signal is the status/reasons fields.
            body = {
                "status": "degraded",
                "vector_index_ready": vector_index_ready,
                "embedding_provider_ok": embedding_provider_ok,
                "degraded_reasons": [
                    owner_problem or (
                        "vector_publication_pending" if publication_pending else "vector_embedding_provider_unavailable"
                    )
                ],
            }
            if claude_binding:
                body["claude_wake_relay_id"] = claude_binding["relay_id"]
                body["claude_wake_binding_id"] = binding_fingerprint(claude_binding)
            return JSONResponse(content=body, status_code=200)

        body = {
            "status": "ok" if ready else "initializing",
            "vector_index_ready": vector_index_ready,
            "embedding_provider_ok": True,
        }
        if claude_binding:
            body["claude_wake_relay_id"] = claude_binding["relay_id"]
            body["claude_wake_binding_id"] = binding_fingerprint(claude_binding)
        status_code = 200 if ready else 503
        return JSONResponse(content=body, status_code=status_code)

    app.state._health_response = health

    @app.post("/shutdown")
    def shutdown(request: Request) -> JSONResponse:
        client = request.client
        if client is None or client.host not in ("127.0.0.1", "::1"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        import os, signal
        os.kill(os.getpid(), signal.SIGINT)
        return JSONResponse({"status": "shutting_down"})

    def status_body(include_relay_wake: bool = True) -> JSONResponse:
        storage = service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "status requires SQLite backend"}, status_code=501)

        # --- DB counts (best-effort) ---
        pending_count: int | None = None
        oldest_pending_age: float | None = None
        total_source: int | None = None
        total_memory: int | None = None
        active_memory: int | None = None
        try:
            session_factory = storage._session_factory
            with session_factory() as session:
                pending_count = session.scalar(
                    select(func.count()).select_from(SourceItemRecord).where(
                        SourceItemRecord.processing_status == "pending"
                    )
                ) or 0

                oldest_pending_created = session.scalar(
                    select(func.min(SourceItemRecord.created_at)).where(
                        SourceItemRecord.processing_status == "pending"
                    )
                )

                total_source = session.scalar(
                    select(func.count()).select_from(SourceItemRecord)
                ) or 0

                total_memory = session.scalar(
                    select(func.count()).select_from(MemoryObjectRecord)
                ) or 0

                active_memory = session.scalar(
                    select(func.count()).select_from(MemoryObjectRecord).where(
                        MemoryObjectRecord.lifecycle == "active"
                    )
                ) or 0

            if oldest_pending_created is not None:
                now_utc = datetime.now(timezone.utc)
                if oldest_pending_created.tzinfo is None:
                    oldest_pending_created = oldest_pending_created.replace(tzinfo=timezone.utc)
                oldest_pending_age = round((now_utc - oldest_pending_created).total_seconds(), 1)
        except Exception:
            logger.warning("status: db query failed", exc_info=True)

        # --- Snapshot status (best-effort) ---
        snapshot_info: dict = {"enabled": resolved_config.snapshot.enabled}
        try:
            snapshot_config = resolved_config.snapshot
            if snapshot_config.enabled and snapshot_config.snapshot_path:
                snapshot_dir = Path(snapshot_config.snapshot_path)
                snapshots = sorted(
                    snapshot_dir.glob("pallium-*.manifest.json"),
                    key=lambda p: p.name,
                    reverse=True,
                ) if snapshot_dir.is_dir() else []
                snapshot_info["snapshot_count"] = len(snapshots)
                if snapshots:
                    mtime = snapshots[0].stat().st_mtime
                    snapshot_info["last_snapshot_at"] = (
                        datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
                    )
                else:
                    snapshot_info["last_snapshot_at"] = None
            else:
                snapshot_info["last_snapshot_at"] = None
                snapshot_info["snapshot_count"] = 0
        except Exception:
            logger.warning("status: snapshot info failed", exc_info=True)
            snapshot_info.setdefault("last_snapshot_at", None)
            snapshot_info.setdefault("snapshot_count", None)

        # --- Vector index readiness ---
        vector_index_configured = service._vector_index is not None
        reconcile_done_event = getattr(app.state, "_reconcile_done", None)
        reconcile_done = reconcile_done_event is not None and reconcile_done_event.is_set()
        # Expected-but-failed embedding provider: configured on, yet index is None.
        vector_expected = bool(resolved_config.vector_index.enabled)
        embedding_provider_ok = (
            not vector_expected or vector_index_configured or getattr(app.state, "_vector_owner_problem", None) is not None
        )
        vector_index_ready = not service._vector_embedder.publication_pending and (
            reconcile_done if vector_index_configured else not vector_expected
        )

        # --- Storage sizes (best-effort) ---
        def _file_size_mb(path: str) -> float | None:
            try:
                p = Path(path)
                return round(p.stat().st_size / (1024 * 1024), 2) if p.exists() else None
            except Exception:
                return None

        storage_info: dict = {"sqlite_mb": None, "relay_sqlite_mb": None, "vector_index_mb": None}
        try:
            sqlite_path = resolve_live_db_path(resolved_config.sqlite_url)
            storage_info["sqlite_mb"] = _file_size_mb(sqlite_path)
            relay_path = resolve_live_db_path(resolved_config.resolved_relay_sqlite_url)
            storage_info["relay_sqlite_mb"] = _file_size_mb(relay_path)
            if vector_expected:  # Include persisted generations even if no holder is serving.
                from storage.vector_index import generation_dir
                gen_dir = generation_dir(Path(resolved_config.vector_index.index_path))
                sizes = [path.stat().st_size for path in gen_dir.iterdir() if path.is_file()] if gen_dir.is_dir() else []
                storage_info["vector_index_mb"] = round(sum(sizes) / (1024 * 1024), 2) if sizes else None
        except Exception:
            logger.warning("status: storage size failed", exc_info=True)

        uptime = round(time.monotonic() - app.state._start_time, 1)

        # --- Query stats (best-effort) ---
        query_info: dict | None = None
        try:
            query_info = query_stats.snapshot()
        except Exception:
            logger.warning("status: query stats failed", exc_info=True)

        # --- Vector rebuild status ---
        rebuild_info: dict | None = None
        rebuild_coord = getattr(app.state, "_rebuild_coordinator", None)
        if rebuild_coord is not None:
            rebuild_info = rebuild_coord.status()

        # --- Metrics summary (best-effort, last 24h) ---
        metrics_summary: dict | None = None
        _ms = getattr(app.state, "metrics_store", None)
        if _ms is not None:
            try:
                from datetime import timedelta
                day_ago = datetime.now(timezone.utc) - timedelta(days=1)
                recent = _ms.query(since=day_ago, limit=1000)
                by_cat: dict[str, int] = {}
                for r in recent:
                    by_cat[r.category] = by_cat.get(r.category, 0) + 1
                metrics_summary = {
                    "events_24h": len(recent),
                    "events_24h_by_category": by_cat,
                }
            except Exception:
                logger.warning("status: metrics summary failed", exc_info=True)

        # --- Historical-lookup reuse funnel (armed state + telemetry count) ---
        funnel_info: dict = {
            "armed": resolved_config.observability.historical_lookup_funnel,
            "events_recorded": None,
        }
        try:
            session_factory = storage._session_factory
            with session_factory() as session:
                funnel_info["events_recorded"] = session.scalar(
                    select(func.count()).select_from(HistoricalLookupReuseEventRecord)
                ) or 0
        except Exception:
            logger.warning("status: funnel count failed", exc_info=True)

        ingestion_issues = []
        for package_name, package in resolved_config.semantic_packages.items():
            if (
                not package.enabled
                or package_name not in service._semantic_plugins
                or package.implementation == "demo_agent_memory"
            ):
                continue
            provider = resolved_config.llm_providers.get(package.llm_provider or "")
            if provider is not None and (provider.api_key_env or provider.api_key_file) and not provider.api_key:
                ingestion_issues.append({
                    "package": package_name,
                    "provider": provider.name,
                    "reason": "missing_api_key",
                    "api_key_env": provider.api_key_env,
                })
        ingestion_info = {
            "status": "degraded" if ingestion_issues else "ok",
            "issues": ingestion_issues,
        }

        derived_memory_info = {
            "enabled": bool(service._semantic_plugins),
            "packages": sorted(service._semantic_plugins),
            "injection_enabled": service._default_use_case in service._semantic_plugins,
        }

        return JSONResponse(content={
            "pending_items": pending_count,
            "oldest_pending_age_seconds": oldest_pending_age,
            "total_source_items": total_source,
            "total_memory_objects": total_memory,
            "active_memory_objects": active_memory,
            "snapshot": snapshot_info,
            "storage": storage_info,
            "vector_index_ready": vector_index_ready,
            "embedding_provider_ok": embedding_provider_ok,
            "ingestion": ingestion_info,
            "vector_expected": vector_expected,
            "vector_rebuild": rebuild_info,
            "vector_degraded_reason": service._vector_embedder.degraded_reason,
            "uptime_seconds": uptime,
            "query": query_info,
            "derived_memory": derived_memory_info,
            "metrics_summary": metrics_summary,
            "historical_lookup_funnel": funnel_info,
            "relay_wake": relay_wake_health(
                dashboard_relay_service, getattr(app.state, "_claude_wake_reconciler", None),
                getattr(getattr(app.state, "codex_wake_registry", None), "retained_service", None),
            ) if include_relay_wake else None,
        })

    @app.get("/status")
    async def status(include_relay_wake: bool = True) -> JSONResponse:
        return await run_diagnostic_operation(lambda: status_body(include_relay_wake))

    app.state._status_response = status
    app.state._close_constructed = close_resources

    try:
        try:
            relay_trace_writer = RelayTraceWriter()
        except Exception:
            try:
                logger.warning("relay_trace_lifecycle outcome=unavailable reason=start_failed")
            except Exception:
                pass
        app.state.relay_trace_writer = relay_trace_writer
        try:
            dashboard_relay_service = RelayService(build_result.storage)
        except RelayUnavailableError:
            dashboard_relay_service = None
        codex_wake_registry = codex_wake.get_codex_wake_registry_for_relay_database(
            resolved_config.resolved_relay_sqlite_url, relay_service=dashboard_relay_service,
        )
        codex_wake_registry.wake_transport = resolved_config.codex_wake_transport
        codex_wake_registry.queue_executable = resolved_config.codex_cli_path
        app.state.codex_wake_registry = codex_wake_registry
        mount_dashboard(
            app,
            show_roi=resolved_config.features.dashboard_roi,
            relay_service=dashboard_relay_service,
            codex_wake_registry=codex_wake_registry,
            diagnostic_runner=run_diagnostic_operation,
        )
        claude_wake_registry = build_claude_wake_registry(resolved_config.resolved_relay_sqlite_url)
        app.state.claude_wake_registry = claude_wake_registry
        app.include_router(build_router(
            service,
            audit_log_enabled=resolved_config.observability.query_audit_log,
            relay_storage=build_result.storage,
            claude_wake_registry=claude_wake_registry,
            codex_wake_registry=codex_wake_registry,
            relay_runner=run_relay_operation,
            relay_wake_runner=run_wake_relay_operation,
            relay_read_runner=run_relay_read_operation,
            diagnostic_runner=run_diagnostic_operation,
            relay_trace_enqueue=(
                (lambda writer, event: relay_trace_writer.enqueue(writer, event))
                if relay_trace_writer is not None else None
            ),
        ))
        if mcp_app is not None:
            app.mount("", mcp_app)
            logger.info("MCP endpoint available at /mcp")
    except BaseException:
        close_resources()
        raise
    return app


class _StartupGate:
    """Delegate operational scopes only after owned runtime initialization."""

    def __init__(self, app, state):
        self.app, self.state = app, state

    async def __call__(self, scope, receive, send):
        path = scope.get("path")
        if (scope["type"] == "http" and path in ("/mcp", "/mcp/") and self.state._mcp_serving):
            await self.app(scope, receive, send)
            return
        if scope["type"] in ("http", "websocket") and path not in ("/health", "/status", "/shutdown"):
            built = self.state._initialized_app
            if built is not None and not self.state._closing:
                await built(scope, receive, send)
            elif scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            else:
                await JSONResponse({"error": "service not initialized"}, status_code=503)(
                    scope, receive, send,
                )
            return
        await self.app(scope, receive, send)


def app(*, on_retained_terminal: Callable[[], None] | None = None,
        bind_host: str | None = None) -> FastAPI:
    """Production ASGI factory: bind before non-abandoning initialization."""
    launch_nonce = os.environ.get("PALLIUM_API_LAUNCH_TOKEN")
    expiry_database = os.environ.get("PALLIUM_API_RELAY_EXPIRY_DATABASE_URL")
    if expiry_database is not None and (not expiry_database or not launch_nonce):
        raise RuntimeError("Managed Relay expiry requires the supervisor launch context")

    def require_initialized(_name, tool, _get_context):
        @wraps(tool)
        async def guarded(*args, **kwargs):
            if startup.state._initialized_app is None or startup.state._closing:
                try:
                    from mcp.server.fastmcp.exceptions import ToolError
                except ImportError:
                    from mcp.server.fastmcp import ToolError

                raise ToolError("service not initialized")
            return await tool(*args, **kwargs)

        # Older FastMCP releases evaluate postponed annotations in the wrapper's module.
        guarded.__signature__ = signature(tool, eval_str=True)
        return guarded

    @contextlib.asynccontextmanager
    async def lifespan(startup: FastAPI):
        if startup.state._lifespan_entered:
            raise RuntimeError("Production startup lifespan already entered")
        startup.state._lifespan_entered = True
        stopped = asyncio.Event()
        token_path = _write_launch_token()

        async def initialize():
            try:
                factory = partial(create_app, _production_mcp_owned=True)
                if bind_host is not None:
                    factory = partial(factory, bind_host=bind_host)
                if expiry_database is not None:
                    factory = partial(factory, _relay_expiry_database_url=expiry_database)
                built = await anyio.to_thread.run_sync(factory, abandon_on_cancel=False)
                built.state._production_bootstrap = True
                built.state._on_retained_terminal = on_retained_terminal
                if startup.state._closing:
                    await anyio.to_thread.run_sync(built.state._close_constructed, abandon_on_cancel=False)
                    return
                async with built.router.lifespan_context(built):
                    if not startup.state._closing:
                        startup.state._initialized_app = built
                    await stopped.wait()
            except Exception:
                startup.state._initialization_error = "service_initialization_failed"
                logger.exception("Service initialization failed")
            finally:
                startup.state._initialized_app = None

        try:
            async with contextlib.AsyncExitStack() as resources:
                try:
                    mcp_app, session_manager = _build_mcp(bind_host, tool_adapter=require_initialized)
                    if session_manager is not None:
                        await resources.enter_async_context(session_manager.run())
                        startup.mount("", mcp_app)
                        startup.state._mcp_serving = True
                        logger.info("MCP endpoint available at /mcp")
                except Exception:
                    startup.state._initialization_error = "service_initialization_failed"
                    logger.exception("MCP startup failed")
                    yield
                    return

                owner = asyncio.create_task(initialize(), name="pallium-initialize")
                startup.state._owner = owner
                try:
                    yield
                finally:
                    startup.state._closing = True
                    startup.state._initialized_app = None
                    stopped.set()
                    try:
                        await asyncio.shield(owner)
                    except asyncio.CancelledError:
                        # Native task cancellation must not abandon a constructing worker.
                        await asyncio.shield(owner)
                        raise
                    finally:
                        startup.state._mcp_serving = False
        finally:
            _remove_launch_token(token_path)

    startup = FastAPI(title="Pallium", version="0.1.0", lifespan=lifespan)
    startup.state._initialized_app = None
    startup.state._owner = None
    startup.state._lifespan_entered = False
    startup.state._initialization_error = None
    startup.state._closing = False
    startup.state._mcp_serving = False
    startup.add_middleware(_StartupGate, state=startup.state)

    async def startup_response(kind: str, include_relay_wake: bool = True, request: Request | None = None):
        built = startup.state._initialized_app
        # Production status calls the handler directly, bypassing inner middleware.
        if request is not None and built is not None and not startup.state._closing:
            admitted = await built.state._wait_for_relay_gap(request)
            if startup.state._closing or built is not startup.state._initialized_app:
                built = None
            elif not admitted:
                return JSONResponse({"error": "request interrupted"}, status_code=503)
        if built is None or startup.state._closing:
            error = startup.state._initialization_error
            body = {
                "status": "failed" if error else "initializing",
                "initialized": False, "ready": False,
                "vector_index_ready": False, "embedding_provider_ok": False,
            }
            if error:
                body["initialization_error"] = error
            return JSONResponse(body, status_code=503)
        response = await (
            built.state._health_response() if kind == "health"
            else built.state._status_response(include_relay_wake)
        )
        body = json.loads(response.body)
        rebuild = built.state._rebuild_coordinator
        rebuild_status = rebuild.status() if rebuild is not None else None
        failed = built.state._reconcile_failed.is_set() or (
            rebuild_status is not None and rebuild_status["status"] in ("failed", "interrupted")
        )
        ready = bool(body.get("vector_index_ready")) and not failed and (
            rebuild is None or rebuild_status is not None and rebuild_status["status"] == "completed"
        )
        body.update(initialized=True, ready=ready, vector_index_ready=ready)
        if kind == "health":
            if failed:
                body["status"] = "degraded"
                body["initialization_error"] = "vector_bootstrap_failed"
                response.status_code = 200
            elif body.get("embedding_provider_ok") and body.get("status") != "degraded":
                body["status"] = "ok" if ready else "initializing"
                response.status_code = 200 if ready else 503
        elif failed:
            body["initialization_error"] = "vector_bootstrap_failed"
        return JSONResponse(body, status_code=response.status_code)

    @startup.get("/health")
    async def health(request: Request):
        response = await startup_response("health")
        if launch_nonce:
            challenges = request.headers.getlist(CHALLENGE_HEADER)
            if len(challenges) == 1:
                proof = startup_proof(launch_nonce, challenges[0])
                if proof is not None:
                    response.headers[PROOF_HEADER] = proof
        return response

    @startup.get("/status")
    async def status(request: Request, include_relay_wake: bool = True):
        return await startup_response("status", include_relay_wake, request)

    @startup.post("/shutdown")
    def shutdown(request: Request):
        if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        import signal
        os.kill(os.getpid(), signal.SIGINT)
        return JSONResponse({"status": "shutting_down"})

    return startup
