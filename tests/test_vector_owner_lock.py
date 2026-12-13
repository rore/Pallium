"""One vector-index owner per main SQLite database: the API lifespan and the rebuild CLI exclude each other."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import run as app_run
from app.config import AppConfig, EmbeddingProviderConfig
from app.dependencies import acquire_vector_owner
from app.main import _start_reconcile_thread, create_app
from core.indexing import build_index_entry
from core.rebuild_coordinator import RebuildCoordinator
from storage.sqlite import SQLiteStorageProvider
from storage.vector_index import VectorIndexConfig, generation_dir
from tests.test_vector_startup import StubEmbeddingProvider, _minimal_config

REPO = Path(__file__).resolve().parents[1]


class GatedProvider(StubEmbeddingProvider):
    """Pauses embedding on one named thread until released."""

    def __init__(self) -> None:
        super().__init__()
        self.gate_thread, self.entered, self.release, self.texts = None, threading.Event(), threading.Event(), 0

    def embed(self, texts, **kwargs):
        self.texts += len(texts)
        if threading.current_thread().name == self.gate_thread:
            self.entered.set()
            assert self.release.wait(30)
        return super().embed(texts, **kwargs)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'main.db'}"
    config = _minimal_config(
        sqlite_url=url,
        vector_index=VectorIndexConfig(enabled=True, index_path=str(tmp_path / "vectors.index"),
                                       embedding_provider="local"),
        embedding_providers={"local": EmbeddingProviderConfig(name="local", kind="fastembed", model="test-model")},
    )
    provider = GatedProvider()
    monkeypatch.setattr("app.dependencies.build_embedding_provider", lambda config, *, provider_name: provider)
    monkeypatch.setattr(AppConfig, "from_env", staticmethod(lambda: config))
    monkeypatch.setattr(RebuildCoordinator, "start", RebuildCoordinator.run_sync)  # Deterministic API rebuilds.
    # Drive replay explicitly; publication faults must not race a background tick.
    monkeypatch.setattr("app.main._start_reconcile_thread", lambda *_args, **_kwargs: threading.Event())
    storage = SQLiteStorageProvider(url, config.resolved_relay_sqlite_url)
    for i in range(5):
        add_vector_row(storage, f"row {i}")
    yield config, provider, storage, tmp_path
    storage.close()


def add_vector_row(storage, value: str) -> str:
    entry = build_index_entry(target_kind="source_item", target_id=value, index_type="vector",
                              text_view=value, text_view_name="v", provider_name="p", provider_version="1")
    storage.create_index_entry(entry)
    return entry.id


def sql_ids(storage) -> set[str]:
    with storage._engine.connect() as connection:
        return {row[0] for row in connection.execute(text("SELECT id FROM index_entries WHERE index_type = 'vector'"))}


def store_snapshot(storage, root: Path) -> tuple:
    with storage._engine.connect() as connection:
        state = tuple(connection.execute(text("SELECT * FROM vector_state")).one())
        dirty = sorted(connection.execute(text("SELECT entry_id, rev FROM vector_dirty")).all())
    gens = generation_dir(root / "vectors.index")
    return state, dirty, sorted(p.name for p in gens.iterdir()) if gens.exists() else []


def served_ids(client) -> set[str]:
    index = client.app.state.pallium_service._vector_embedder._holder.index
    return set(index.known_entry_ids()) if index is not None else set()


def wait_exact(client, storage) -> None:
    client.app.state.pallium_service.reconcile_vector_index(raise_errors=True)
    assert served_ids(client) == sql_ids(storage)


def test_live_api_refuses_cli_rebuild_without_store_change(env, monkeypatch):
    config, _provider, storage, root = env
    with TestClient(create_app(config)) as client:
        wait_exact(client, storage)
        before = store_snapshot(storage, root)
        opened = []
        monkeypatch.setattr("app.dependencies.build_storage_provider", lambda config: opened.append(1))
        assert app_run.run(["rebuild-vector-index"]) == 1
        assert opened == [] and store_snapshot(storage, root) == before
        # SQLite-only writers (workers, cleaner) take no lock and their rows still replay.
        added = add_vector_row(storage, "worker row")
        wait_exact(client, storage)
        assert added in served_ids(client)


def test_rebuilding_cli_excludes_a_second_publisher(env):
    config, provider, storage, root = env
    with TestClient(create_app(config)) as client:
        memory_id = remember_lexical_probe(client)
        wait_exact(client, storage)
    provider.gate_thread = "cli-rebuild"
    result = {}
    cli = threading.Thread(target=lambda: result.setdefault("code", app_run.run(["rebuild-vector-index"])),
                           name="cli-rebuild")
    cli.start()
    try:
        assert provider.entered.wait(30)
        before = store_snapshot(storage, root)
        with TestClient(create_app(config)) as client:
            service = client.app.state.pallium_service
            assert service._vector_embedder.degraded_reason == "vector index owned by another process"
            assert service._vector_embedder._holder.index is None
            assert client.app.state._rebuild_coordinator is None and client.app.state._reconcile_done is None
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["degraded_reasons"] == ["vector_owner_conflict"]
            assert health.json()["embedding_provider_ok"] and not health.json()["vector_index_ready"]
            assert client.get("/status").json()["storage"]["vector_index_mb"] is not None
            assert_lexical_and_relay(client, memory_id)
        assert store_snapshot(storage, root) == before  # The losing API published nothing, at shutdown too.
    finally:
        provider.release.set()
        cli.join(30)
    assert result["code"] == 0 and storage.vector_state()["gen"]
    with TestClient(create_app(config)) as client:  # The released claim passes to the next owner.
        wait_exact(client, storage)


@pytest.mark.parametrize("first_generation", [True, False], ids=["after-generation", "before-first-generation"])
def test_generation_published_between_load_and_start_is_reloaded(env, monkeypatch, first_generation):
    config, provider, storage, _root = env
    if first_generation:
        with TestClient(create_app(config)):
            pass  # First owner publishes generation 1.
    app = create_app(config)  # Construction loads before owning the index: generation 1, or an empty interim index.
    loaded = app.state.pallium_service._vector_embedder._holder.index.generation
    assert (loaded is not None) == first_generation
    late = add_vector_row(storage, "written before the CLI rebuild")
    assert app_run.run(["rebuild-vector-index"]) == 0  # Publishes generation 2 and trims the late row's revision.
    assert storage.vector_state()["gen"] != loaded
    rebuilds = []
    monkeypatch.setattr(RebuildCoordinator, "start", lambda self: rebuilds.append(self.status()))
    with TestClient(app) as client:
        assert client.app.state.pallium_service._vector_embedder._holder.index.generation == storage.vector_state()["gen"]
        assert rebuilds == []  # The verified current generation is served; no redundant rebuild starts.
        wait_exact(client, storage)
        assert late in served_ids(client)


def remember_lexical_probe(client):
    response = client.post("/memory/remember", json={
        "container_ref": "git:test", "actor_ref": "test-actor", "visibility": "private",
        "thread_ref": "test-session", "agent_ref": "test-agent", "type": "decision",
        "text": "Quartz lantern remains in vault",
    })
    assert response.status_code == 200, response.text
    return response.json()["memory_object_id"]


def assert_lexical_and_relay(client, memory_id):
    query = client.post("/query", json={
        "container_ref": "git:test", "actor_ref": "test-actor", "visibility": "private",
        "thread_ref": "next-session", "text": "quartz lantern",
    })
    assert query.status_code == 200, query.text
    assert memory_id in {hit["memory_object_id"] for hit in query.json()["results"]}
    assert client.get("/relay/sessions", params={"container_ref": "git:test"}).status_code == 200


def test_postclaim_vector_revalidation_failure_leaves_lexical_and_relay_running(env, monkeypatch):
    config, _provider, storage, root = env
    with TestClient(create_app(config)) as client:
        memory_id = remember_lexical_probe(client)
        wait_exact(client, storage)
    app = create_app(config)
    service = app.state.pallium_service
    assert service._index_holder.index.generation == storage.vector_state()["gen"]
    before = store_snapshot(storage, root)

    def unavailable():
        raise OSError("vector state read failed after taking the lock")

    monkeypatch.setattr(service._storage, "vector_state", unavailable)
    with TestClient(app) as client:
        assert not service._index_holder.is_available
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["degraded_reasons"] == ["vector_checkpoint_revalidation_failed"]
        assert not health.json()["vector_index_ready"]
        assert_lexical_and_relay(client, memory_id)
        lock = acquire_vector_owner(config.sqlite_url)
        assert lock
        lock.release()
    assert store_snapshot(storage, root) == before


@pytest.mark.parametrize("issue", ["short_embedding", "publication_pending"])
def test_bootstrap_becomes_ready_only_after_current_holder_replays(env, monkeypatch, issue):
    config, provider, storage, _root = env
    with TestClient(create_app(config)):
        pass  # Publish a starting generation.
    late = None
    if issue == "publication_pending":
        storage.vector_rebuild_begin("interrupted")
    else:
        late = add_vector_row(storage, "late")

    app = create_app(config)
    app.state._production_bootstrap = True
    service = app.state.pallium_service
    real_replay = service.reconcile_vector_index
    selected = service._storage
    real_state, real_publish, real_dirty = selected.vector_state, selected.vector_publish, selected.vector_dirty_after
    first, retry_waiting, retry, replay_entered, finish = (threading.Event() for _ in range(5))
    committed = False

    def publish(**kwargs):
        nonlocal committed, late
        assert real_publish(**kwargs)
        committed = True
        late = add_vector_row(storage, "post-fence")
        raise OSError("commit response lost")

    def state():
        if committed and not retry.is_set():
            raise OSError("pointer read unavailable")
        return real_state()

    real_embed = provider.embed

    def embed(texts, **kwargs):
        if threading.current_thread().name == "vector-reconcile" and not first.is_set():
            return []  # One short response, before retry is admitted.
        return real_embed(texts, **kwargs)

    def dirty(*args, **kwargs):
        if threading.current_thread().name == "vector-reconcile" and first.is_set():
            replay_entered.set()
            assert finish.wait(10)
        return real_dirty(*args, **kwargs)

    def reconcile(**kwargs):
        if first.is_set():
            retry_waiting.set()
            assert retry.wait(10)
        try:
            return real_replay(**kwargs)
        finally:
            first.set()

    def start_reconcile(*args, **kwargs):
        return _start_reconcile_thread(*args, interval=0.01, **kwargs)

    if issue == "publication_pending":
        monkeypatch.setattr(selected, "vector_publish", publish)
        monkeypatch.setattr(selected, "vector_state", state)
    else:
        monkeypatch.setattr(provider, "embed", embed)
    monkeypatch.setattr(selected, "vector_dirty_after", dirty)
    monkeypatch.setattr(service, "reconcile_vector_index", reconcile)
    monkeypatch.setattr("app.main._start_reconcile_thread", start_reconcile)

    with TestClient(app) as client:
        try:
            assert retry_waiting.wait(10)
            assert app.state._reconcile_failed.is_set() == (issue == "short_embedding")
            assert not app.state._reconcile_done.is_set()
            assert not client.get("/health").json()["vector_index_ready"]
            assert late is not None and late not in served_ids(client)
            retry.set()
            assert replay_entered.wait(10)
            assert not service._vector_embedder.publication_pending
            assert not client.get("/health").json()["vector_index_ready"]
            assert late not in served_ids(client)
            finish.set()
            assert app.state._reconcile_done.wait(10)
            assert not app.state._reconcile_failed.is_set()
            assert client.get("/health").json()["vector_index_ready"]
            assert late in served_ids(client)
        finally:
            retry.set()
            finish.set()


@pytest.mark.parametrize("column", ["gen_meta", "rebuild_meta", "gen_rev"])
def test_api_recovers_damaged_vector_state_and_serves_requests(env, column):
    config, _provider, storage, _root = env
    scope = {"container_ref": "git:test", "actor_ref": "test-actor", "visibility": "private"}
    with TestClient(create_app(config)) as client:
        remembered = client.post("/memory/remember", json={
            **scope, "thread_ref": "test-session", "agent_ref": "test-agent",
            "type": "decision", "text": "Quartz lantern remains in vault",
        })
        assert remembered.status_code == 200, remembered.text
        memory_id = remembered.json()["memory_object_id"]
        wait_exact(client, storage)
    before = storage.vector_state()
    if column == "rebuild_meta":
        storage.vector_rebuild_begin("interrupted")
    value = before["rev"] + 100 if column == "gen_rev" else "[" * 10_000 + "0" + "]" * 10_000
    with storage._engine.begin() as connection:
        connection.execute(text(f"UPDATE vector_state SET {column} = :value"), {"value": value})

    with TestClient(create_app(config)) as client:
        wait_exact(client, storage)
        repaired = storage.vector_state()
        assert repaired["gen"] != before["gen"] and repaired["rebuild_op"] is None
        assert 0 <= repaired["gen_rev"] <= repaired["rev"]
        query = client.post("/query", json={**scope, "text": "quartz lantern", "thread_ref": "next-session"})
        assert query.status_code == 200, query.text
        assert memory_id in {hit["memory_object_id"] for hit in query.json()["results"]}
        assert client.get("/relay/sessions", params={"container_ref": scope["container_ref"]}).status_code == 200
        late = add_vector_row(storage, "a later worker row")
        wait_exact(client, storage)
        assert late in served_ids(client)


@pytest.mark.parametrize("overlap", ["embedding", "snapshot"])
def test_http_correction_survives_rebuild_handoff(env, monkeypatch, overlap):
    import core.vector_embed as vector_embed

    config, provider, storage, _root = env
    scope = {"container_ref": "git:test", "actor_ref": "test-actor", "visibility": "private"}
    original_text, corrected_text = "Quartz lantern in vault", "Opal compass in archive"
    with TestClient(create_app(config)) as client:
        response = client.post("/memory/remember", json={
            **scope, "thread_ref": "test-session", "agent_ref": "test-agent",
            "type": "decision", "text": original_text,
        })
        assert response.status_code == 200, response.text
        mid = response.json()["memory_object_id"]
        wait_exact(client, storage)
        service = client.app.state.pallium_service
        holder = service._index_holder

        def vector_id():
            return next(entry.id for entry in storage.list_index_entries_for_target("memory_object", mid)
                        if entry.index_type == "vector")

        def query_vector_ids():
            response = client.post("/query/debug", json={
                **scope, "thread_ref": "next-session", "text": corrected_text,
            })
            assert response.status_code == 200, response.text
            return {hit["index_entry_id"] for stage in response.json()["trace"]["stages"]
                    if stage["stage_name"] == "vector" for hit in stage["selected_hits"]}

        old_id = vector_id()
        assert old_id in query_vector_ids()
        old = holder.index
        writing, release_write, embedding, release_embed = (threading.Event() for _ in range(4))
        real_embed, real_write = provider.embed, vector_embed.write_generation

        def embed(texts, **kwargs):
            if (overlap == "embedding" and threading.current_thread() is not rebuild
                    and kwargs.get("mode") == "passage" and any("Opal compass" in t for t in texts)):
                embedding.set()
                assert release_embed.wait(10)
            return real_embed(texts, **kwargs)

        def write(directory, generation, snapshot):
            writing.set()
            assert release_write.wait(10)
            return real_write(directory, generation, snapshot)

        monkeypatch.setattr(provider, "embed", embed)
        monkeypatch.setattr(vector_embed, "write_generation", write)
        coordinator = RebuildCoordinator(
            storage=service._storage, embedding_provider=provider, index_holder=holder,
            index_path=Path(config.vector_index.index_path), target_model_name=provider.model_name(),
            target_dimensions=provider.dimensions(), target_schema_version=old.embedding_schema_version,
            reason="handoff witness", progress_interval=3600,
        )
        responses = []
        request = threading.Thread(target=lambda: responses.append(client.post(
            f"/memory/{mid}/correct", json={"corrected_text": corrected_text, "reason": "updated"},
        )))
        rebuild = threading.Thread(target=coordinator.run_sync)
        rebuild.start()
        try:
            assert writing.wait(10)
            request.start()
            if overlap == "snapshot":
                request.join(10)
                assert not request.is_alive(), "snapshot I/O blocked correction"
                assert responses[0].status_code == 200, responses[0].text
                assert holder.index is old
            else:
                assert embedding.wait(10)
                release_write.set()
                rebuild.join(10)
                assert not rebuild.is_alive(), "foreground embedding blocked swap"
                assert coordinator.status()["status"] == "completed"
                assert holder.index is not old and vector_id() not in served_ids(client)
        finally:
            release_write.set()
            release_embed.set()
            rebuild.join(10)
            if request.ident is not None:
                request.join(10)
        assert not rebuild.is_alive() and not request.is_alive()
        assert responses[0].status_code == 200, responses[0].text
        assert coordinator.status()["status"] == "completed"
        assert holder.index is not old
        new_id = vector_id()
        assert new_id in query_vector_ids() and old_id not in query_vector_ids()
        assert new_id in served_ids(client) and old_id not in served_ids(client)
        if overlap == "snapshot":
            state = storage.vector_state()
            dirty = storage.vector_dirty_after(state["gen_rev"], 10)[1]
            assert {entry_id for entry_id, _rev in dirty} >= {old_id, new_id}

    with TestClient(create_app(config)) as client:
        wait_exact(client, storage)
        assert new_id in served_ids(client) and old_id not in served_ids(client)


def test_unresolved_cli_publication_returns_failure_and_next_api_adopts_generation(env, monkeypatch):
    config, _provider, storage, root = env
    real_publish = SQLiteStorageProvider.vector_publish
    real_state = SQLiteStorageProvider.vector_state
    committed = []

    def publish(self, **kwargs):
        assert real_publish(self, **kwargs)
        committed.append(kwargs["gen"])
        raise OSError("commit response lost")

    def state(self):
        if committed:
            raise OSError("readback unavailable")
        return real_state(self)

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStorageProvider, "vector_publish", publish)
        patch.setattr(SQLiteStorageProvider, "vector_state", state)
        assert app_run.run(["rebuild-vector-index"]) == 1
    assert committed == [storage.vector_state()["gen"]]
    assert len(list(generation_dir(root / "vectors.index").iterdir())) == 2
    with TestClient(create_app(config)) as client:
        assert client.app.state.pallium_service._index_holder.index.generation == committed[0]
        wait_exact(client, storage)


def test_unresolved_api_publication_reports_degraded_and_preserves_files_on_shutdown(env, monkeypatch):
    config, _provider, storage, root = env
    with TestClient(create_app(config)) as client:
        wait_exact(client, storage)
        service = client.app.state.pallium_service
        real_publish, real_state = service._storage.vector_publish, service._storage.vector_state
        committed = []

        def publish(**kwargs):
            assert real_publish(**kwargs)
            committed.append(kwargs["gen"])
            raise OSError("commit response lost")

        def state():
            if committed:
                raise OSError("readback unavailable")
            return real_state()

        old = service._index_holder.index.generation
        monkeypatch.setattr(service._storage, "vector_publish", publish)
        monkeypatch.setattr(service._storage, "vector_state", state)
        row = add_vector_row(storage, "new")
        service._vector_embedder._checkpoint_interval = 0
        service.reconcile_vector_index(raise_errors=True)
        assert committed == [storage.vector_state()["gen"]]
        assert row in served_ids(client)
        health = client.get("/health")
        assert health.status_code == 200 and health.json()["status"] == "degraded"
        assert health.json()["degraded_reasons"] == ["vector_publication_pending"]
        assert not client.get("/status").json()["vector_index_ready"]
        assert client.post("/query", json={"text": "search", "container_ref": "git:test"}).status_code == 200
        assert client.get("/relay/sessions", params={"container_ref": "git:test"}).status_code == 200
    generations = generation_dir(root / "vectors.index")
    assert len(committed) == 1
    assert {path.name.split(".")[0] for path in generations.iterdir()} == {old, committed[0]}
    with TestClient(create_app(config)) as client:
        wait_exact(client, storage)
        assert row in served_ids(client)


def test_owner_is_held_until_publishers_stop(env, monkeypatch):
    config, _provider, storage, _root = env
    held = []
    original = SQLiteStorageProvider.vector_publish

    def publish(self, **kwargs):
        held.append(acquire_vector_owner(config.sqlite_url) is False)  # Another handle must be refused.
        return original(self, **kwargs)

    monkeypatch.setattr(SQLiteStorageProvider, "vector_publish", publish)
    with TestClient(create_app(config)) as client:
        wait_exact(client, storage)
        add_vector_row(storage, "published by the final checkpoint")
        wait_exact(client, storage)
    assert len(held) >= 2 and all(held)  # The startup rebuild and the final checkpoint both ran as owner.
    lock = acquire_vector_owner(config.sqlite_url)
    assert lock
    lock.release()


def test_offline_cli_resumes_an_abandoned_rebuild_and_releases(env):
    config, provider, storage, _root = env
    from core.vector_index_holder import VectorIndexHolder

    holder = VectorIndexHolder()
    interrupted = RebuildCoordinator(
        storage=storage, embedding_provider=provider, index_holder=holder,
        index_path=Path(config.vector_index.index_path), target_model_name="test-model", target_dimensions=4,
        target_schema_version=__import__("semantic.agent_conversation_memory_embedding",
                                         fromlist=["x"]).EMBEDDING_SCHEMA_VERSION,
        reason="test", batch_size=2, progress_interval=0, daily_write_budget=float("inf"),
    )
    calls = {"n": 0}
    original = provider.embed

    def stop_after_two(texts, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            interrupted._stop_event.set()
        return original(texts, **kwargs)

    provider.embed = stop_after_two
    interrupted.run_sync()
    provider.embed = original
    state = storage.vector_state()
    assert state["rebuild_op"] and state["rebuild_cursor"]
    provider.texts = 0
    assert app_run.run(["rebuild-vector-index"]) == 0
    state = storage.vector_state()
    assert state["rebuild_op"] is None and state["gen"]
    assert provider.texts < len(sql_ids(storage))  # Resumed from the committed cursor, not rescanned.
    lock = acquire_vector_owner(config.sqlite_url)
    assert lock
    lock.release()


def probe_in_subprocess(cwd: Path, urls: list[str]) -> list:
    probe = ("import sys; from app.dependencies import acquire_vector_owner; "
             "print([acquire_vector_owner(u) for u in sys.argv[1:]])")
    output = subprocess.run(
        [sys.executable, "-c", probe, *urls], cwd=cwd, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), os.environ.get("PYTHONPATH", "")])},
    )
    assert output.returncode == 0, output.stderr[-2000:]
    return output.stdout.strip().splitlines()[-1]


def test_path_and_uri_aliases_in_another_process_meet_the_same_owner(tmp_path):
    db = tmp_path / "da ta" / "main.db"  # A space exercises URI percent escapes.
    db.parent.mkdir()
    lock = acquire_vector_owner(f"sqlite:///{db}")
    assert lock
    uri = db.as_uri()  # file:///C:/.../da%20ta/main.db on Windows, file:///.../da%20ta/main.db elsewhere.
    aliases = [
        f"sqlite:///{tmp_path / 'da ta' / '..' / 'da ta' / 'main.db'}", "sqlite:///da ta/main.db",
        f"sqlite:///{uri}?uri=true", f"sqlite:///file://localhost{uri[len('file://'):]}?uri=true&mode=rw",
        "sqlite:///file:da%20ta/main.db?uri=true",
    ]
    if sys.platform == "win32":
        aliases.append(f"sqlite:///{str(db).upper()}")
    try:
        assert probe_in_subprocess(tmp_path, aliases) == str([False] * len(aliases))
    finally:
        lock.release()


@pytest.mark.skipif(sys.platform == "win32", reason="a colon names an NTFS stream, rejected below")
def test_file_prefix_without_uri_is_a_plain_filename(tmp_path):
    lock = acquire_vector_owner(f"sqlite:///{tmp_path / 'file:main.db'}")
    assert lock
    try:
        assert probe_in_subprocess(tmp_path, ["sqlite:///file:main.db"]) == str([False])
    finally:
        lock.release()


def test_private_memory_needs_no_owner_and_unresolvable_urls_fail_closed():
    for url in ("sqlite:///:memory:", "sqlite://", "sqlite:///file:shared?mode=memory&uri=true",
                "sqlite:///file::memory:?uri=true", "sqlite:///file:?uri=true"):
        assert acquire_vector_owner(url) is None, url
    unsupported = ["sqlite:///file://remote/share/main.db?uri=true", "postgresql://localhost/db",
                   "sqlite:///main.db?uri=true&uri=false", "sqlite:///file:/mem?vfs=memdb&uri=true",
                   "sqlite:///file:shm?mode=memory&cache=shared&uri=true",
                   "sqlite:///file::memory:?cache=shared&uri=true", "sqlite:///file::memory:?uri=true&cache=shared",
                   "sqlite:///file:parent/../main.db?uri=true", "sqlite:///file:parent/%2e%2e/main.db?uri=true"]
    if sys.platform == "win32":
        unsupported.append("sqlite:///file:main.db")  # Without uri=true this names an NTFS stream.
    for url in unsupported:
        with pytest.raises(ValueError):
            acquire_vector_owner(url)


def test_only_connection_private_memory_bypasses_the_owner():
    """Two engines in one process: shared-cache memory is one database (rejected), plain memory is two."""
    from sqlalchemy import create_engine

    def shared(url: str) -> bool:
        first, second = create_engine(url), create_engine(url)
        try:
            with first.connect() as a, second.connect() as b:
                a.execute(text("CREATE TABLE probe (x INTEGER)"))
                a.commit()
                return b.execute(text("SELECT name FROM sqlite_master WHERE name = 'probe'")).first() is not None
        finally:
            first.dispose(), second.dispose()

    assert shared("sqlite:///file:owner-probe?mode=memory&cache=shared&uri=true")
    with pytest.raises(ValueError):
        acquire_vector_owner("sqlite:///file:owner-probe?mode=memory&cache=shared&uri=true")
    for url in ("sqlite:///:memory:", "sqlite:///file:owner-private?mode=memory&uri=true"):
        assert not shared(url) and acquire_vector_owner(url) is None
