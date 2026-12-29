from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
import os
from functools import partial
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from api.routes import create_router
from core.claude_wake import ClaudeWakeRegistry
from core.codex_wake import CodexWakeRegistry, CodexWakeReservation
from core.relay_activation import current_platform, relay_activation_snapshot
from app.codex_wake import retained_activation_snapshot
from app.codex_wake import (
    correlate_codex_relay_wake_claim,
    get_codex_wake_registry,
    reconcile_codex_relay_wake_reservations,
    release_codex_relay_wake,
    relay_wake_log_refs,
    schedule_codex_relay_wake,
)
from app.claude_wake import (
    claude_wake_binding_verifier, schedule_claude_relay_wake, take_claude_consumer_wake,
)
from app.claude_wake_binding import binding_for_relay_database, claim_wake_directory
from app.config import AppConfig, EmbeddingProviderConfig, SemanticPackageConfig
from app.runtime_logging import startup_stage
from core.contracts import MemoryRetentionPolicy
from core.observability import IntegrationDebugLogger, QueryStats
from core.relay import RelayNotFoundError, RelayService, RelayUnavailableError
from core.service import PalliumService
from core.vector_index_holder import VectorIndexHolder
from providers.embedding.base import EmbeddingProvider
from providers.llm.aicore_anthropic import AICoreAnthropicLLMProvider
from providers.llm.aicore_auth import AICoreDeploymentCatalog, AICoreTokenProvider
from providers.llm.anthropic_claude import AnthropicClaudeLLMProvider
from providers.llm.base import LLMProvider
from providers.llm.openai_compatible import OpenAICompatibleLLMProvider
from providers.llm.redacting_wrapper import RedactingLLMProviderWrapper
from retrieval.base import RetrievalProvider
from retrieval.lexical import LexicalRetrievalProvider
from retrieval.vector import VectorRetrievalProvider
from semantic.base import SemanticPlugin
from semantic.agent_conversation_memory import (
    AGENT_CONVERSATION_MEMORY_RETENTION_POLICY,
    AgentConversationMemoryPlugin,
)
from semantic.agent_work_trace import AGENT_WORK_TRACE_RETENTION_POLICY, AgentWorkTracePlugin
from semantic.agent_conversation_memory_routing import RoutingOverrides
from semantic.demo_agent_memory import DemoAgentMemoryPlugin
from semantic.llm_agent_memory import LLMAgentMemoryPlugin
from storage.base import StorageProvider
from storage.sqlite import SQLiteStorageProvider
from storage.sqlite_vector_state import valid_vector_revision
import storage.vector_index as vector_index_module
from storage.vector_index import VectorIndex, VectorIndexConfig, generation_dir

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuildResult:
    service: PalliumService
    storage: StorageProvider
    index_holder: VectorIndexHolder
    rebuild_needed: bool
    rebuild_reason: str
    index_path: Path | None
    embedding_provider: EmbeddingProvider | None


def build_storage_provider(config: AppConfig) -> StorageProvider:
    if config.storage_backend != "sqlite":
        raise ValueError(f"Unsupported storage backend: {config.storage_backend}")
    return SQLiteStorageProvider(database_url=config.sqlite_url, relay_database_url=config.resolved_relay_sqlite_url)


def build_llm_provider(config: AppConfig, *, provider_name: str, model: str) -> LLMProvider:
    """Construct an LLM provider from config, wrapped in the shared
    redaction barrier (:class:`RedactingLLMProviderWrapper`).

    The wrapper redacts every string leaf of the model's response
    before returning it. This closes the leak channel that would
    otherwise let LLM-extracted memory (thread_summary,
    task_checkpoint, investigation_outcome, task_trace, ...) carry
    a secret directly into ``MemoryObject.payload`` even after the
    write barrier at ingest redacted the source.

    Every provider path (openai_compatible, anthropic_claude,
    aicore_anthropic) is wrapped uniformly — the barrier's presence
    is not a per-provider choice.
    """
    provider_config = config.provider_config(provider_name)
    if not provider_config.base_url:
        raise ValueError(f"LLM provider '{provider_name}' requires a base URL")

    provider_kind = provider_config.kind.lower()
    inner: LLMProvider
    if provider_kind == "openai_compatible":
        inner = OpenAICompatibleLLMProvider(
            provider_name=provider_name,
            model=model,
            base_url=provider_config.base_url,
            api_key=provider_config.api_key,
            timeout_seconds=provider_config.timeout_seconds,
            retry_policy=provider_config.retry_policy,
        )
    elif provider_kind in {"anthropic_claude", "claude", "anthropic"}:
        inner = AnthropicClaudeLLMProvider(
            provider_name=provider_name,
            model=model,
            base_url=provider_config.base_url,
            api_key=provider_config.api_key,
            timeout_seconds=provider_config.timeout_seconds,
            retry_policy=provider_config.retry_policy,
            auth_style=provider_config.auth_style,
            max_tokens=provider_config.max_tokens,
        )
    elif provider_kind == "aicore_anthropic":
        aicore_cfg = provider_config.aicore
        if not aicore_cfg:
            raise ValueError(
                f"LLM provider '{provider_name}' (kind=aicore_anthropic) "
                "requires an [aicore] configuration sub-table"
            )
        token_provider = AICoreTokenProvider(
            client_id=aicore_cfg.client_id,
            client_secret=aicore_cfg.client_secret,
            auth_url=aicore_cfg.auth_url,
            timeout_seconds=provider_config.timeout_seconds,
        )
        deployment_catalog = AICoreDeploymentCatalog(
            base_url=aicore_cfg.base_url,
            resource_group=aicore_cfg.resource_group,
            token_provider=token_provider,
            timeout_seconds=provider_config.timeout_seconds,
        )
        inner = AICoreAnthropicLLMProvider(
            provider_name=provider_name,
            model=model,
            base_url=aicore_cfg.base_url,
            resource_group=aicore_cfg.resource_group,
            token_provider=token_provider,
            deployment_catalog=deployment_catalog,
            timeout_seconds=provider_config.timeout_seconds,
            retry_policy=provider_config.retry_policy,
            max_tokens=provider_config.max_tokens,
        )
    else:
        raise ValueError(f"Unsupported LLM provider kind: {provider_config.kind}")

    return RedactingLLMProviderWrapper(inner)


def build_embedding_provider(config: AppConfig, *, provider_name: str) -> EmbeddingProvider:
    """Build an EmbeddingProvider from config. Dispatches on ``kind``."""
    provider_config: EmbeddingProviderConfig = config.embedding_provider_config(provider_name)

    provider_kind = provider_config.kind.lower()
    if provider_kind == "fastembed":
        from providers.embedding.fastembed_provider import FastEmbedProvider

        return FastEmbedProvider(
            model=provider_config.model,
            dimensions=provider_config.dimensions,
        )

    if provider_kind == "onnx":
        from providers.embedding.onnx_provider import OnnxEmbeddingProvider

        kwargs: dict[str, Any] = {
            "cache_dir": provider_config.cache_dir,
            "query_prefix": provider_config.query_prefix,
            "passage_prefix": provider_config.passage_prefix,
            "max_tokens": provider_config.max_tokens,
        }
        if provider_config.model:
            kwargs["model"] = provider_config.model
        if provider_config.dimensions is not None:
            kwargs["dimensions"] = provider_config.dimensions
        return OnnxEmbeddingProvider(**kwargs)

    raise ValueError(f"Unsupported embedding provider kind: {provider_config.kind}")


def build_semantic_plugins(config: AppConfig, routing_overrides: RoutingOverrides | None = None) -> dict[str, SemanticPlugin]:
    plugins: dict[str, SemanticPlugin] = {}

    for package_name, package_config in config.semantic_packages.items():
        if not package_config.enabled:
            continue
        if package_config.implementation in {
            "llm_agent_memory", "agent_conversation_memory", "agent_work_trace", "conversational_knowledge",
        }:
            missing = [field for field, value in (("llm_provider", package_config.llm_provider), ("model", package_config.model)) if not value]
            if missing:
                missing_fields = ", ".join(missing)
                raise ValueError(f"Enabled semantic package {package_name!r} requires {missing_fields}")
        plugin = _build_plugin_for_package(config=config, package_config=package_config, routing_overrides=routing_overrides)
        if plugin is not None:
            plugins[package_name] = plugin

    return plugins


def _build_plugin_for_package(*, config: AppConfig, package_config: SemanticPackageConfig, routing_overrides: RoutingOverrides | None = None) -> SemanticPlugin | None:
    implementation = package_config.implementation
    if implementation == "demo_agent_memory":
        return DemoAgentMemoryPlugin()

    if implementation in {"llm_agent_memory", "agent_conversation_memory"}:
        if not package_config.llm_provider or not package_config.model:
            return None
        provider = build_llm_provider(
            config,
            provider_name=package_config.llm_provider,
            model=package_config.model,
        )
        providers_by_role = _resolve_providers_by_role(config, package_config, provider)
        default_prompt_variant = "strict_typed_memory_v5_compact_examples" if implementation == "llm_agent_memory" else "strict_typed_memory_v6_work_state_examples"
        prompt_variant = package_config.prompt_variant or default_prompt_variant
        if implementation == "llm_agent_memory":
            return LLMAgentMemoryPlugin(provider=providers_by_role.get("write_extraction", provider), prompt_variant=prompt_variant)
        return AgentConversationMemoryPlugin(
            provider=provider,
            prompt_variant=prompt_variant,
            consolidation_config=package_config.consolidation,
            routing_overrides=routing_overrides,
            providers_by_role=providers_by_role or None,
        )

    if implementation == "agent_work_trace":
        if not package_config.llm_provider or not package_config.model:
            return None
        provider = build_llm_provider(
            config,
            provider_name=package_config.llm_provider,
            model=package_config.model,
        )
        return AgentWorkTracePlugin(
            provider=provider,
            operational_fact_derivation_enabled=(
                config.features.operational_fact_derivation
            ),
        )

    if implementation == "conversational_knowledge":
        if not package_config.llm_provider or not package_config.model:
            return None
        provider = build_llm_provider(
            config,
            provider_name=package_config.llm_provider,
            model=package_config.model,
        )
        providers_by_role = _resolve_providers_by_role(config, package_config, provider)
        # Default: use sonnet for fact_consolidation (contradiction detection
        # needs stronger reasoning than haiku provides — tested P=0.94 R=1.00
        # vs haiku P=0.82 R=0.82). Override via model_roles config if needed.
        if "fact_consolidation" not in providers_by_role and package_config.model:
            sonnet_model = _upgrade_to_sonnet(package_config.model)
            if sonnet_model != package_config.model:
                providers_by_role["fact_consolidation"] = build_llm_provider(
                    config, provider_name=package_config.llm_provider, model=sonnet_model,
                )
        from semantic.conversational_knowledge import ConversationalKnowledgePlugin
        return ConversationalKnowledgePlugin(
            provider=provider,
            providers_by_role=providers_by_role or None,
        )

    raise ValueError(f"Unsupported semantic package implementation: {implementation}")


def _resolve_providers_by_role(
    config: AppConfig,
    package_config: SemanticPackageConfig,
    default_provider: LLMProvider,
) -> dict[str, LLMProvider]:
    if not package_config.model_roles:
        return {}
    by_role: dict[str, LLMProvider] = {}
    provider_cache: dict[str, LLMProvider] = {}
    if package_config.model:
        provider_cache[package_config.model] = default_provider
    for role, role_model in package_config.model_roles.items():
        if role_model not in provider_cache:
            provider_cache[role_model] = build_llm_provider(
                config, provider_name=package_config.llm_provider, model=role_model,
            )
        by_role[role] = provider_cache[role_model]
    _apply_role_defaults(by_role)
    return by_role


_LIGHTWEIGHT_ROLE_DEFAULTS: dict[str, tuple[str, ...]] = {
    "note_extraction": ("consolidation", "thread_aggregation", "query_ambiguity_resolution"),
}


def _apply_role_defaults(by_role: dict[str, LLMProvider]) -> None:
    """Fill in missing roles from existing ones in the same tier."""
    for role, donors in _LIGHTWEIGHT_ROLE_DEFAULTS.items():
        if role not in by_role:
            for donor in donors:
                if donor in by_role:
                    by_role[role] = by_role[donor]
                    break


def _upgrade_to_sonnet(model: str) -> str:
    """Derive a sonnet model identifier from a haiku one.

    Returns the original model unchanged if it doesn't contain 'haiku'.
    """
    if "haiku" in model:
        return model.replace("haiku", "sonnet")
    return model


def _build_resolver_config(*, provider: LLMProvider, package_config: SemanticPackageConfig) -> dict[str, object] | None:
    if not package_config.resolver_enabled:
        return None
    from semantic.llm_agent_memory import resolve_prompt_variant_for_role
    prompt_variant = resolve_prompt_variant_for_role(
        "query_ambiguity_resolution",
        prompt_variants=package_config.prompt_variants,
        prompt_variant=package_config.prompt_variant,
        default="qar_v1_compact_contract",
    )
    return {
        "resolver_enabled": package_config.resolver_enabled,
        "resolver_timeout_ms": package_config.resolver_timeout_ms,
        "prompt_variant": prompt_variant,
        "provider": provider,
    }


def build_retrieval_provider(storage: StorageProvider) -> RetrievalProvider:
    return LexicalRetrievalProvider(storage)

def _configured_retention_policy(config: AppConfig) -> MemoryRetentionPolicy:
    policies = {
        "agent_conversation_memory": AGENT_CONVERSATION_MEMORY_RETENTION_POLICY,
        "agent_work_trace": AGENT_WORK_TRACE_RETENTION_POLICY,
    }
    merged = MemoryRetentionPolicy()
    for package in config.semantic_packages.values():
        policy = policies.get(package.implementation)
        if policy is None:
            continue
        merged = MemoryRetentionPolicy(
            durable_types=merged.durable_types | policy.durable_types,
            working_types=merged.working_types | policy.working_types,
            orphan_delete_types=merged.orphan_delete_types | policy.orphan_delete_types,
        )
    return merged


def build_service(
    config: AppConfig | None = None,
    routing_overrides: RoutingOverrides | None = None,
    *,
    enable_vector: bool = True,
    query_stats: QueryStats | None = None,
    metrics_store=None,
    storage: StorageProvider | None = None,
) -> BuildResult:
    """Build with caller-owned storage, or create and own storage on failure."""
    resolved_config = config or AppConfig.from_env()
    owns_storage = storage is None
    if owns_storage:
        with startup_stage("service_storage"):
            storage = build_storage_provider(resolved_config)
    try:
        return _build_service_from_storage(
            resolved_config, storage, routing_overrides,
            enable_vector=enable_vector, query_stats=query_stats, metrics_store=metrics_store,
        )
    except BaseException:
        if owns_storage:
            storage.close()
        raise


def _build_service_from_storage(
    resolved_config: AppConfig,
    storage,
    routing_overrides: RoutingOverrides | None,
    *,
    enable_vector: bool,
    query_stats: QueryStats | None,
    metrics_store,
) -> BuildResult:
    with startup_stage("semantic_plugins"):
        plugins = build_semantic_plugins(resolved_config, routing_overrides=routing_overrides)

    active_names = list(plugins.keys())
    logger.info("Active semantic packages: %s", ", ".join(active_names) if active_names else "(none)")

    retrieval = build_retrieval_provider(storage)

    # Vector retrieval (enabled by default, can be disabled for processor subprocesses)
    vector_retrieval: VectorRetrievalProvider | None = None
    vector_index: VectorIndex | None = None
    embedding_provider: EmbeddingProvider | None = None
    index_holder: VectorIndexHolder | None = None
    vector_config = resolved_config.vector_index
    rebuild_needed = False
    rebuild_reason = ""

    if vector_config.enabled and enable_vector:
        # 1. Build embedding provider
        if not vector_config.embedding_provider:
            logger.error("Vector index enabled but no embedding_provider configured. Vector disabled.")
        else:
            try:
                with startup_stage("embedding_provider"):
                    embedding_provider = build_embedding_provider(
                        resolved_config,
                        provider_name=vector_config.embedding_provider,
                    )
            except Exception as exc:
                logger.error("Vector embedding provider failed to initialize: %s. Vector disabled.", exc)
                embedding_provider = None

        # 2. Load the generation SQLite names, or serve an interim index while rebuilding
        if embedding_provider is not None:
            with startup_stage("vector_index_load"):
                vector_index, rebuild_reason = _load_vector_index(vector_config, embedding_provider, storage)
            rebuild_needed = bool(rebuild_reason)

        if vector_index is not None:
            index_holder = VectorIndexHolder(
                vector_index, generation_dir=generation_dir(Path(vector_config.index_path)),
            )

        if not rebuild_needed and vector_index is not None and embedding_provider is not None:
            from core.rebuild_coordinator import raw_source_vector_backfill_needed
            with startup_stage("raw_source_backfill_check"):
                backfill_needed = raw_source_vector_backfill_needed(storage)
            if backfill_needed:
                rebuild_needed = True
                rebuild_reason = "eligible raw sources missing vector entries"

        # 5. Build VectorRetrievalProvider
        if vector_index is not None and embedding_provider is not None:
            effective_min_similarity = vector_config.min_similarity
            if effective_min_similarity is None:
                effective_min_similarity = embedding_provider.recommended_min_similarity()

            vector_retrieval = VectorRetrievalProvider(
                storage=storage,
                embedding_provider=embedding_provider,
                min_similarity=effective_min_similarity,
                index_holder=index_holder,
            )

    # Wrap lexical + vector into composite retrieval if vector is available
    if vector_retrieval is not None:
        from retrieval.composite import CompositeRetrievalProvider
        retrieval = CompositeRetrievalProvider(
            lexical=retrieval,
            vector=vector_retrieval,
        )

    # Build type registry from plugins that support type registration
    from core.type_registry import TypeRegistry
    type_registry = TypeRegistry()
    for plugin in plugins.values():
        register_routing_types = getattr(plugin, "register_routing_types", None)
        if callable(register_routing_types):
            register_routing_types(type_registry)

    # Shadow-only sub-task selector (REPORT6 validation experiment). Default
    # off. Reuses the default package's LLM provider/model. If the default
    # package has no LLM provider, or the provider fails to build, the shadow
    # stays disabled (runner=None) — never blocks startup.
    shadow_subtask_selector = None
    obs = resolved_config.observability
    if obs.shadow_subtask_selector_enabled:
        pkg = resolved_config.semantic_packages.get(resolved_config.default_use_case)
        if pkg is not None and pkg.enabled and pkg.llm_provider and pkg.model:
            try:
                from semantic.agent_conversation_memory_subtask_selector_shadow import (
                    SubtaskSelectorShadowRunner,
                )
                selector_provider = build_llm_provider(
                    resolved_config, provider_name=pkg.llm_provider, model=pkg.model,
                )
                shadow_subtask_selector = SubtaskSelectorShadowRunner(
                    storage=storage,
                    provider=selector_provider,
                    model=pkg.model,
                    timeout_ms=obs.shadow_subtask_selector_timeout_ms,
                )
                logger.info("Shadow sub-task selector ENABLED (model=%s)", pkg.model)
            except Exception:
                logger.warning("Shadow sub-task selector disabled: provider build failed", exc_info=True)
        else:
            logger.warning(
                "Shadow sub-task selector enabled but default package '%s' has no LLM provider; disabled",
                resolved_config.default_use_case,
            )

    service = PalliumService(
        storage=storage,
        retrieval=retrieval,
        semantic_plugins=plugins,
        default_use_case=resolved_config.default_use_case,
        configured_use_cases=tuple(resolved_config.semantic_packages),
        retention_policy=_configured_retention_policy(resolved_config),
        observability=IntegrationDebugLogger(enabled=resolved_config.observability.integration_debug),
        retention_enabled=resolved_config.retention.enabled,
        retention_lease_seconds=resolved_config.retention.lease_seconds,
        retention_batch_size=resolved_config.retention.batch_size,
        embedding_provider=embedding_provider,
        index_holder=index_holder,
        vector_index_enabled=vector_config.enabled and enable_vector,
        type_registry=type_registry if len(type_registry) > 0 else None,
        routing_overrides=routing_overrides,
        query_stats=query_stats,
        metrics_store=metrics_store,
        metrics_retention_days=resolved_config.observability.metrics_retention_days,
        # Phase 3a (2026-06-27): per-type / per-container abstention policy.
        # Default is empty → bit-exact no-op vs prior behaviour. See
        # docs/specs/2026-06-27-injection-policy-abstention.md.
        injection_policy=resolved_config.injection.policy,
        shadow_subtask_selector=shadow_subtask_selector,
    )

    return BuildResult(
        service=service,
        storage=storage,
        index_holder=index_holder or VectorIndexHolder(),
        rebuild_needed=rebuild_needed,
        rebuild_reason=rebuild_reason,
        index_path=Path(vector_config.index_path) if vector_config.enabled else None,
        embedding_provider=embedding_provider,
    )


def _load_vector_index(
    config: VectorIndexConfig,
    embedding_provider: EmbeddingProvider,
    storage,
) -> tuple[VectorIndex | None, str]:
    """Load the verified generation named by SQLite; otherwise return an interim index and a rebuild reason.

    Returns ``(None, "")`` if numpy (the vector extra) is not installed.

    An interim index (a pre-generation usearch index read once, or an empty
    index) serves searches but is never replayed or checkpointed; the rebuild
    publishes its replacement.
    """
    from semantic.agent_conversation_memory_embedding import EMBEDDING_SCHEMA_VERSION

    index_path = Path(config.index_path)
    target = (embedding_provider.model_name(), embedding_provider.dimensions(), EMBEDDING_SCHEMA_VERSION)
    if vector_index_module.np is None:
        logger.error("numpy not installed. Vector index disabled. pip install 'pallium[vector]'")
        return None, ""
    state = storage.vector_state()
    index: VectorIndex | None = None
    reason = ""
    if state["gen"]:
        try:
            revision = state["gen_rev"]
            if not valid_vector_revision(revision, state["rev"]):
                raise ValueError(f"invalid checkpoint revision {revision!r} at SQLite revision {state['rev']}")
            index = VectorIndex.load_generation(generation_dir(index_path), state["gen"], state["gen_meta"])
        except Exception as exc:  # Any unreadable checkpoint means a rebuild, never a failed startup.
            reason = f"vector checkpoint rejected: {exc}"
            logger.error("Vector checkpoint %s rejected (%s); rebuilding from SQLite", state["gen"], exc)
        else:
            current = (index.model_name, index.dimensions, index.embedding_schema_version)
            if current != target:
                reason = f"model changed: {current} -> {target}"
                if current[:2] != target[:2]:  # Another model's scores are not comparable; a schema change's are.
                    index = _empty_target_index(index_path, target)
            else:
                index.epoch, index.applied_rev, index.covered_rev = state["epoch"], revision, revision
    else:
        reason = "no vector checkpoint"
    if not reason and state["rebuild_op"]:
        reason = "resuming interrupted rebuild"
    if index is None:
        try:
            if index_path.exists() and Path(f"{index_path}.meta.json").exists():
                index = VectorIndex.load(index_path)  # Pre-generation index, served until the rebuild publishes.
                if (index.model_name, index.dimensions) != target[:2]:
                    logger.warning("Legacy vector index is for another model; serving no vectors until the rebuild")
                    index = None
        except Exception as exc:
            logger.warning("Legacy vector index not loaded: %s", exc)
        if index is None:
            index = _empty_target_index(index_path, target)
    return index, reason


def acquire_vector_owner(sqlite_url: str):
    """Claim the one vector-index owner of a main SQLite database, without blocking.

    Returns the held lock, False when another process owns it, or None for a
    connection-private SQLite memory or temporary database. Shared-cache memory
    (visible to other engines in this process) and custom VFSes raise. The file is resolved
    as SQLAlchemy's pysqlite dialect and SQLite open it (a plain filename, or a
    file: URI only with uri=true), and the lock file sits beside it, so every
    alias and every home sharing that file meets the same lock. A form that
    cannot be resolved exactly raises: fail closed.
    """
    import re
    import sys
    from urllib.parse import parse_qs, unquote, urlsplit

    from sqlalchemy import util
    from sqlalchemy.engine import make_url

    from app.cli.service import _PalliumLock

    url = make_url(sqlite_url)
    if url.get_backend_name() != "sqlite" or url.host or url.port or url.username:
        raise ValueError("unsupported vector owner database URL")
    if any(not isinstance(value, str) for value in url.query.values()):
        raise ValueError("repeated SQLite URL parameters")
    database = url.database or ""
    file_uri = util.asbool(url.query.get("uri", False)) and database.startswith("file:")
    if file_uri:
        # SQLite URI rules: empty or localhost authority, percent-decoded path, Windows "/C:/" drive form.
        parts = urlsplit(database)
        if parts.netloc not in ("", "localhost") or parts.fragment:
            raise ValueError("unsupported SQLite URI authority")
        params = parse_qs(parts.query)
        for key, value in url.query.items():
            params.setdefault(key, []).append(value)
        if "vfs" in params:
            raise ValueError("unsupported SQLite VFS")  # e.g. memdb names are shared across connections.
        path = unquote(parts.path)
        if "memory" in params.get("mode", []) or path in ("", ":memory:"):
            if "shared" in params.get("cache", []):
                raise ValueError("shared-cache SQLite memory is visible to other engines in this process")
            return None
        if sys.platform == "win32" and re.match(r"/[A-Za-z]:", path):
            path = path[1:]
    elif database in ("", ":memory:"):
        return None
    else:
        path = database  # Without uri=true even "file:..." is a plain filename.
    if sys.platform == "win32" and ":" in os.path.splitdrive(path)[1]:
        raise ValueError("unsupported SQLite filename")  # A stream name, not a file of its own.
    if file_uri and ".." in Path(path).parts:
        # SQLite can resolve a symlink before traversing .., unlike the plain pysqlite filename path.
        raise ValueError("unsupported parent traversal in SQLite file URI")
    resolved = Path(path if file_uri else os.path.abspath(path)).resolve()
    lock = _PalliumLock(resolved.with_name(f"{resolved.name}.vector-owner.lock"))
    return lock if lock.acquire() else False


def _empty_target_index(index_path: Path, target: tuple[str, int, int]) -> VectorIndex:
    return VectorIndex(index_path, target[1], target[0], embedding_schema_version=target[2])


def build_claude_wake_registry(relay_sqlite_url: str) -> ClaudeWakeRegistry:
    binding = binding_for_relay_database(relay_sqlite_url)
    if binding is None:
        return ClaudeWakeRegistry()
    claim_wake_directory(binding)
    return ClaudeWakeRegistry(state_dir=Path(binding["wake_dir"]))


def dispatch_relay_wake(
    result: object,
    scope: object,
    *,
    relay_service: RelayService | None,
    registry: ClaudeWakeRegistry,
    codex_registry: CodexWakeRegistry,
    trace_callback: Callable[[dict[str, object]], object] | None = None,
) -> None:
    """Route a persisted Relay candidate through its existing runtime adapter."""
    if relay_service is None or not isinstance(result, dict) or not isinstance(scope, dict):
        return
    deliveries = result.get("deliveries")
    if not isinstance(deliveries, list) or not deliveries or not isinstance(deliveries[0], dict):
        return
    delivery = deliveries[0]
    runtime = delivery.get("recipient_runtime")
    session_ref = delivery.get("recipient_session_ref")
    container_ref = delivery.get("recipient_container_ref")
    if not all(isinstance(value, str) and value for value in (runtime, session_ref, container_ref)):
        return
    target_scope = {"container_ref": container_ref}
    target_result = {**result, "recipient": f"{runtime}:{session_ref}"}
    if runtime == "claude-code":
        endpoint_id = delivery.get("recipient_endpoint_id")

        def on_unreachable(attempt_started_at):
            try:
                scope = relay_service.session_scope_by_endpoint(endpoint_id)
            except (RelayNotFoundError, ValueError):
                return
            relay_service.mark_unreachable(**scope, attempt_started_at=attempt_started_at)

        if not registry.consumer_enrolled(session_ref, container_ref, endpoint_id):
            registry.signal_reconcile()  # Reads mail for every idle session: never for a direct signal.
        schedule_claude_relay_wake(
            target_result,
            target_scope,
            registry=registry,
            relay_service=relay_service,
            on_unreachable=on_unreachable,
            trace_callback=trace_callback,
        )
    elif runtime == "codex":
        # The finite trial installs its endpoint guard under this same lock
        # before the pending delivery is created. Keep the guard check and
        # native reservation indivisible with that installation.
        with codex_registry._lock:
            if _trial_endpoint_suppressed(relay_service, delivery.get("recipient_endpoint_id")):
                return
            schedule_codex_relay_wake(
                target_result,
                target_scope,
                relay_service=relay_service,
                registry=codex_registry,
                trace_callback=trace_callback,
            )


def _trial_endpoint_suppressed(
    relay_service: RelayService, endpoint_id: object,
) -> bool:
    try:
        return relay_service.codex_trial_native_suppressed(endpoint_id)
    except Exception:
        # A failed authority read cannot permit a native launch that could
        # duplicate the separately fenced service-owned trial action.
        return True

def recover_expired_relay_wakes(
    relay_service: RelayService,
    registry: ClaudeWakeRegistry,
    codex_registry: CodexWakeRegistry | None = None,
    trace_callback: Callable[[dict[str, object]], object] | None = None,
) -> None:
    """Recheck and dispatch persisted pending work without changing Relay state."""
    codex_registry = codex_registry or get_codex_wake_registry()
    reservations = codex_registry.reservations()
    reserved_delivery_ids = {reservation.delivery_id for reservation in reservations}
    reconcile_codex_relay_wake_reservations(
        relay_service, registry=codex_registry, reservations=reservations,
        trace_callback=trace_callback,
    )
    signaled: set[str] = set()
    refused: set[tuple[str, str]] = set()  # Busy Claude windows, asked once a pass. Their next idle starts another.
    for candidate in relay_service.wake_candidates(include_coalesced=True):
        try:
            window = candidate["container_ref"], candidate["recipient_endpoint_id"]
            if window in refused:
                continue
            enrolled = candidate["recipient_runtime"] == "claude-code" and registry.consumer_enrolled(
                candidate["recipient_session_ref"], candidate["container_ref"], candidate["recipient_endpoint_id"],
            )
            if enrolled and candidate["recipient_endpoint_id"] in signaled:
                continue  # One hint covers everything due for this session.
            if candidate["recipient_runtime"] == "claude-code" and not enrolled and registry.refuses_every_wake(
                candidate["recipient_session_ref"], candidate["container_ref"], candidate["recipient_endpoint_id"],
            ):
                refused.add(window)
                continue
            current = relay_service.wake_candidates(
                delivery_id=candidate["delivery_id"]
            )
            if current != [candidate]:
                continue
            runtime = candidate["recipient_runtime"]
            if runtime == "codex" and candidate["delivery_id"] in reserved_delivery_ids:
                continue
            session_ref = candidate["recipient_session_ref"]
            if runtime == "codex":
                delivery_ref, session_fp, container_fp = relay_wake_log_refs(
                    candidate["delivery_id"], session_ref, candidate["container_ref"]
                )
                logger.info(
                    "relay wake_recovery runtime=codex source=persisted "
                    "delivery_ref=%s session_fp=%s container_fp=%s",
                    delivery_ref,
                    session_fp,
                    container_fp,
                )
            else:
                logger.info(
                    "relay wake_recovery runtime=%s source=persisted", runtime
                )
            dispatch_relay_wake(
                {
                    "recipient": f"{runtime}:{session_ref}",
                    "deliveries": [{
                        "delivery_id": candidate["delivery_id"],
                        "state": candidate["state"],
                        "recipient_endpoint_id": candidate["recipient_endpoint_id"],
                        "recipient_runtime": runtime,
                        "recipient_session_ref": session_ref,
                        "recipient_container_ref": candidate["container_ref"],
                    }],
                },
                {
                    "container_ref": candidate["container_ref"],
                },
                relay_service=relay_service,
                registry=registry,
                codex_registry=codex_registry,
                trace_callback=trace_callback,
            )
            if enrolled:
                signaled.add(candidate["recipient_endpoint_id"])
        except Exception:
            logger.exception("Relay wake recovery failed")


def build_router(
    service: PalliumService,
    *,
    audit_log_enabled: bool = False,
    relay_storage=None,
    claude_wake_registry: ClaudeWakeRegistry | None = None,
    codex_wake_registry: CodexWakeRegistry | None = None,
    relay_runner: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
    relay_wake_runner: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
    relay_read_runner: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
    diagnostic_runner: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
    relay_trace_enqueue: Callable[[Callable[[dict[str, object]], object], dict[str, object]], bool] | None = None,
):
    relay_service = None
    if relay_storage is not None:
        try:
            relay_service = RelayService(relay_storage)
        except RelayUnavailableError:
            pass
    registry = claude_wake_registry if claude_wake_registry is not None else ClaudeWakeRegistry()
    codex_registry = codex_wake_registry if codex_wake_registry is not None else get_codex_wake_registry()

    def _relay_trace(event: dict[str, object]) -> bool:
        if relay_service is None or relay_trace_enqueue is None:
            return False
        return relay_trace_enqueue(
            relay_service.record_trace_event, event
        )

    _relay_wake_dispatch = partial(
        dispatch_relay_wake, relay_service=relay_service, registry=registry,
        codex_registry=codex_registry, trace_callback=_relay_trace,
    )

    def _relay_ack_release(result: object, scope: object) -> None:
        if relay_service is None or not isinstance(result, dict) or not isinstance(scope, dict):
            return
        delivery_id = result.get("delivery_id")
        if not isinstance(delivery_id, str):
            return

        endpoint_id = result.get("recipient_endpoint_id")
        live_scope = None
        if isinstance(endpoint_id, str):
            try:
                live_scope = relay_service.session_scope_by_endpoint(endpoint_id)
            except (RelayNotFoundError, RelayUnavailableError, ValueError):
                pass
        # Both sources are runtime-owned: the live endpoint or durable ACK row.
        runtime = live_scope.get("runtime") if live_scope is not None else result.get("recipient_runtime")
        if runtime == "claude-code" or runtime not in {"claude-code", "codex", "opencode"}:
            registry.release_delivery(delivery_id)
        if runtime == "codex" or runtime not in {"claude-code", "codex", "opencode"}:
            release_codex_relay_wake(delivery_id, registry=codex_registry)
        if live_scope is None:
            return
        session_ref = live_scope.get("session_ref")
        container_ref = live_scope.get("container_ref")
        if not all(isinstance(value, str) and value for value in (
            runtime, session_ref, container_ref,
        )):
            return
        candidate = relay_service.pending_candidate(**live_scope)
        if candidate is not None:
            _relay_wake_dispatch(
                {
                    "recipient": f"{runtime}:{live_scope['session_ref']}",
                    "deliveries": [{
                        "delivery_id": candidate["delivery_id"],
                        "state": candidate["state"],
                        "recipient_endpoint_id": candidate.get("recipient_endpoint_id"),
                        "recipient_runtime": runtime,
                        "recipient_session_ref": live_scope["session_ref"],
                        "recipient_container_ref": live_scope["container_ref"],
                    }],
                },
                {"container_ref": live_scope["container_ref"]},
            )
    def _relay_activation(
        row: dict[str, Any], *, reserved_endpoints: frozenset[str] | None = None,
    ) -> dict[str, object]:
        endpoint_id = row.get("endpoint_id") or row.get("recipient_endpoint_id") or row.get("id")
        projection = row
        if relay_service is not None and "recipient_endpoint_id" in row and "endpoint_id" not in row:
            projection = {}
            if isinstance(endpoint_id, str):
                try:
                    projection = relay_service.session_view_by_endpoint(endpoint_id)
                except (RelayNotFoundError, RelayUnavailableError, ValueError):
                    projection = {}
        session_ref = projection.get("session_ref", projection.get("recipient_session_ref"))
        container_ref = projection.get("container_ref", projection.get("recipient_container_ref"))
        runtime = projection.get("runtime", projection.get("recipient_runtime"))
        claude_state = registry.state_for(
            recipient_endpoint_id=endpoint_id, session_ref=session_ref, container_ref=container_ref,
            scope_generation=projection.get("scope_generation"),
        ) if runtime == "claude-code" and all(isinstance(value, str) for value in (endpoint_id, session_ref, container_ref)) else None
        codex_reserved = runtime == "codex" and isinstance(endpoint_id, str) and (
            endpoint_id in reserved_endpoints if reserved_endpoints is not None
            else codex_registry.snapshot_if_usable(endpoint_id) is not None
        )
        opencode_registered = runtime == "opencode" and isinstance(endpoint_id, str) and relay_service is not None and relay_service.opencode_wake_active(endpoint_id)
        return retained_activation_snapshot(relay_activation_snapshot(projection, platform=current_platform(), claude_state=claude_state, codex_reserved=codex_reserved, opencode_registered=opencode_registered))

    def _relay_activation_factory(actual_callback):
        if actual_callback is not _relay_activation:
            return actual_callback
        reserved_endpoints = frozenset(
            item.recipient_endpoint_id for item in codex_registry.reservations_if_usable()
        )
        return partial(_relay_activation, reserved_endpoints=reserved_endpoints)

    def _relay_turn_snapshot(request: dict[str, Any]) -> CodexWakeReservation | None:
        if request.get("runtime") != "codex":
            return None
        delivery_id = request.get("wake_delivery_id")
        session_ref = request.get("session_ref")
        # The mail names its mailbox. The request names the project the session works in.
        return next(
            (
                reservation for reservation in codex_registry.reservations_if_usable()
                if reservation.delivery_id == delivery_id
                and reservation.session_ref == session_ref
            ),
            None,
        )

    def _relay_turn_admission(
        request: object, result: object, reservation: CodexWakeReservation | None
    ) -> None:
        if not isinstance(request, dict):
            return
        session_ref = request.get("session_ref")
        if not isinstance(session_ref, str) or not session_ref:
            return
        session = result.get("session") if isinstance(result, dict) else None
        session = session if isinstance(session, dict) else {}
        container_ref = session.get("container_ref") or request.get("container_ref", "")
        if request.get("runtime") == "codex":
            wake_delivery_id = request.get("wake_delivery_id")
            # Persistent exact claims already commit their generation with the delivery.
            if isinstance(wake_delivery_id, str) and reservation is not None and not codex_registry.persistent:
                correlate_codex_relay_wake_claim(
                    wake_delivery_id,
                    session_ref,
                    container_ref,
                    result,
                    reservation,
                    registry=codex_registry,
                )
        elif request.get("runtime") == "claude-code":
            # A Stop hook that confirmed idle before this turn owns the busy
            # transition itself; a late stamp here would overwrite its idle.
            if request.get("claude_turn_admission") == "none":
                return
            registry.mark_busy(
                runtime="claude-code",
                session_ref=session_ref,
                container_ref=container_ref,
                endpoint_id=session.get("endpoint_id"),
            )

    return create_router(
        service,
        audit_log_enabled=audit_log_enabled,
        relay_service=relay_service,
        claude_wake_registry=registry,
        claude_wake_verify_binding=(
            claude_wake_binding_verifier(relay_service) if relay_service is not None else None
        ),
        claude_wake_take=(
            partial(take_claude_consumer_wake, registry, relay_service, trace_callback=_relay_trace)
            if relay_service is not None else None
        ),
        relay_send_callback=(
            _relay_wake_dispatch
            if relay_service is not None
            else None
        ),
        relay_turn_admission_callback=_relay_turn_admission,
        relay_turn_snapshot_callback=_relay_turn_snapshot,
        relay_ack_callback=(_relay_ack_release if relay_service is not None else None),
        relay_activation_callback=(_relay_activation if relay_service is not None else None),
        relay_activation_callback_factory=(_relay_activation_factory if relay_service is not None else None),
        relay_runner=relay_runner,
        relay_wake_runner=relay_wake_runner,
        relay_read_runner=relay_read_runner,
        diagnostic_runner=diagnostic_runner,
    )
