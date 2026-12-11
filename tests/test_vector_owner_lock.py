"""One vector-index owner per main SQLite database: the API lifespan and the rebuild CLI exclude each other."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import run as app_run
from app.config import AppConfig, EmbeddingProviderConfig
from app.dependencies import acquire_vector_owner
from app.main import create_app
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
    deadline = time.monotonic() + 15
    while served_ids(client) != sql_ids(storage):
        assert time.monotonic() < deadline, "served vectors never matched SQLite"
        time.sleep(0.1)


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
            assert client.get("/health").status_code == 200  # Lexical retrieval and Relay stay up.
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
                   "sqlite:///file::memory:?cache=shared&uri=true", "sqlite:///file::memory:?uri=true&cache=shared"]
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
