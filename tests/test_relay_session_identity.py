"""One session has one mailbox: found by runtime, host profile and session id, not by project."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import time

import pytest

from app.tools import relay_session_bind
from core.relay import RelayConflictError
from storage.sqlite import SQLiteStorageProvider
from storage.sqlite_schema import RelaySessionRecord

A, B, C = (f"git:example.test/team/{name}" for name in ("first", "second", "third"))
HOME, OTHER = "a" * 64, "b" * 64
RUNTIMES = ["claude-code", "codex", "hermes", "opencode"]


def turn(client, project, runtime="codex", session="s", profile=HOME, status=200, **fields):
    body = {"runtime": runtime, "session_ref": session, "container_ref": project, **fields}
    if profile is not None:
        body["session_namespace"] = profile
    response = client.post("/relay/turn", json=body)
    assert response.status_code == status, response.text
    return response.json()


def endpoint(answer):
    return answer["session"]["endpoint_id"]


def send(client, recipient, text="hello", project=A, session="sender", **fields):
    turn(client, project, session=session)
    response = client.post("/relay/messages", json={
        "sender_runtime": "codex", "sender_session_ref": session, "container_ref": project,
        "session_namespace": HOME, "recipient": recipient, "payload": text, **fields,
    })
    assert response.status_code == 200, response.text
    return response.json()["deliveries"][0]["delivery_id"]


def db_path(client):
    return client.app.state.pallium_service._storage._relay_engine.url.database


def rows(client):
    with sqlite3.connect(db_path(client)) as db:
        return db.execute(
            "SELECT id, container_ref, session_ref, session_namespace, state, alias FROM relay_sessions ORDER BY id"
        ).fetchall()


def close(client, project, runtime="codex", session="s", profile=HOME):
    body = {"runtime": runtime, "session_ref": session, "container_ref": project}
    return client.post("/relay/sessions/close", json=body if profile is None else {**body, "session_namespace": profile})


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_one_mailbox_in_every_project(client, runtime):
    mailbox = endpoint(turn(client, A, runtime))
    delivery = send(client, mailbox)
    away = turn(client, B, runtime, max_chars=4000)
    assert endpoint(away) == mailbox and away["session"]["container_ref"] == A
    assert [item["delivery_id"] for item in away["deliveries"]] == [delivery]
    assert endpoint(turn(client, A, runtime)) == mailbox
    assert len([row for row in rows(client) if row[2] == "s"]) == 1


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_an_address_of_someone_else_in_the_second_project_does_not_matter(client, runtime):
    mailbox = endpoint(turn(client, A, runtime))
    stranger = endpoint(turn(client, B, runtime, profile=OTHER))
    assert endpoint(turn(client, B, runtime)) == mailbox != stranger


@pytest.mark.parametrize("projects", [(A, A), (A, B)])
def test_two_profiles_with_one_session_id_stay_apart(client, projects):
    first, second = projects
    mine, theirs = endpoint(turn(client, first)), endpoint(turn(client, second, profile=OTHER))
    assert mine != theirs
    delivery = send(client, mine, project=C)
    assert turn(client, second, profile=OTHER, max_chars=4000)["deliveries"] == []
    listed = client.get("/relay/sessions", params={
        "runtime": "codex", "session_ref": "s", "container_ref": C, "session_namespace": OTHER}).json()
    assert [row["endpoint_id"] for row in listed] == [theirs]
    # A request that names no profile finds the addresses of that project, as any address book
    # does. It acts for neither, and cannot create a third.
    query = {"runtime": "codex", "session_ref": "s", "container_ref": first}
    found = {row["endpoint_id"] for row in client.get("/relay/sessions", params=query).json()}
    assert found == ({mine, theirs} if first == second else {mine})
    assert client.get("/relay/pending-candidate", params=query).json() is None
    assert turn(client, first, profile=None, register_session=False)["session"] is None
    before = rows(client)
    turn(client, first, profile=None, status=409)
    assert close(client, first, profile=None).status_code == 404
    assert rows(client) == before
    assert [d["delivery_id"] for d in turn(client, second, max_chars=4000)["deliveries"]] == [delivery]


def test_concurrent_first_turns_make_one_mailbox(client):
    with client, ThreadPoolExecutor(8) as pool:  # One running app, as in the service.
        found = set(pool.map(lambda n: endpoint(turn(client, [A, B, C][n % 3])), range(24)))
    assert len(found) == 1 and len(rows(client)) == 1


@pytest.mark.parametrize("old_projects", [(A,), (B,), (A, B)])
def test_an_old_address_is_refused_untouched_until_it_is_listed(client, old_projects, tmp_path, capsys):
    old = [endpoint(turn(client, project, profile=None)) for project in old_projects]
    waiting = send(client, old[0], project=C)
    before = rows(client)
    assert "approved list" in turn(client, A, status=409, max_chars=4000)["detail"]
    assert turn(client, A, register_session=False, max_chars=4000)["deliveries"] == []
    assert rows(client) == before
    # Today's callers still use it, by project.
    assert client.get("/relay/sessions", params={
        "runtime": "codex", "session_ref": "s", "container_ref": old_projects[0]}).json()[0]["endpoint_id"] == old[0]

    entry = {"endpoint_id": old[0], "runtime": "codex", "session_ref": "s", "scope_generation": 0, "session_namespace": HOME}
    listed = tmp_path / "list.json"
    listed.write_text(json.dumps([entry]), encoding="utf-8")
    command = [str(listed), "--db-url", f"sqlite:///{db_path(client)}"]
    assert relay_session_bind.main(command) == 0  # A check writes nothing.
    assert rows(client) == before
    assert relay_session_bind.main([*command, "--apply"]) == 0
    after = rows(client)
    assert relay_session_bind.main([*command, "--apply"]) == 0
    assert rows(client) == after
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"entries": 1, "would_change": 1}, {"entries": 1, "changed": 1}, {"entries": 1, "changed": 0}]
    assert {(row[0], row[1], row[4], row[5]) for row in after} == {(row[0], row[1], row[4], row[5]) for row in before}

    # The next turn finds it, with its waiting mail and a new message, each once.
    new = send(client, old[0], "again", project=C)
    first = turn(client, B, max_chars=8000)
    assert endpoint(first) == old[0]
    assert [item["delivery_id"] for item in first["deliveries"]] == [waiting, new]
    assert turn(client, B, max_chars=8000)["deliveries"] == []
    # An old caller can no longer make another one.
    turn(client, C, profile=None, status=409)


def test_a_list_is_written_whole_or_not_at_all(client):
    good, stale, foreign = (endpoint(turn(client, A, session=name, profile=None)) for name in ("good", "stale", "foreign"))
    storage = client.app.state.pallium_service._storage

    def entry(row, name, generation=0, profile=HOME):
        return {"endpoint_id": row, "runtime": "codex", "session_ref": name, "scope_generation": generation, "session_namespace": profile}

    before = rows(client)
    for bad in (entry(stale, "stale", 1), entry(stale, "good"), entry("relay-session-" + "0" * 32, "stale"), {}, entry(stale, "stale", profile="short")):
        with pytest.raises((RelayConflictError, ValueError)):
            storage.relay_bind_sessions([entry(good, "good"), bad])
        assert rows(client) == before
    assert storage.relay_bind_sessions([entry(foreign, "foreign", profile=OTHER)]) == 1
    before = rows(client)
    with pytest.raises(RelayConflictError):
        storage.relay_bind_sessions([entry(good, "good"), entry(foreign, "foreign")])
    # An entry that is already in place still has to be the one the list was made for.
    turn(client, C, session="foreign", profile=OTHER, previous_container_ref=A, previous_endpoint_id=foreign, previous_scope_generation=0)
    before = rows(client)
    with pytest.raises(RelayConflictError):
        storage.relay_bind_sessions([entry(good, "good"), entry(foreign, "foreign", profile=OTHER)])
    assert rows(client) == before
    # Two old addresses cannot both become the one mailbox.
    second = endpoint(turn(client, B, session="good", profile=None))
    with pytest.raises(RelayConflictError):
        storage.relay_bind_sessions([entry(good, "good"), entry(second, "good")])
    assert rows(client)[: len(before)] is not None and not any(row[3] == HOME and row[2] == "good" for row in rows(client))


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "hermes"])
def test_only_a_host_turn_opens_a_mailbox(client, runtime):
    fields = {"runtime": runtime, "register_session": False, "max_chars": 4000}
    assert turn(client, A, **fields)["session"] is None and rows(client) == []
    mailbox = endpoint(turn(client, A, runtime))
    named = client.post("/relay/sessions/name", json={
        "runtime": runtime, "session_ref": "s", "container_ref": C, "session_namespace": HOME, "alias": "worker"})
    assert named.status_code == 200 and named.json()["endpoint_id"] == mailbox
    assert close(client, C, runtime).status_code == 200
    assert turn(client, A, **fields)["deliveries"] == []
    assert client.app.state.pallium_service._storage.relay_mark_active(
        runtime=runtime, session_ref="s", container_ref=A, session_namespace=HOME) is False
    assert rows(client)[0][4] == "closed"
    back = turn(client, B, runtime)["session"]
    assert (back["endpoint_id"], back["container_ref"], back["state"], back["alias"]) == (mailbox, A, "recent", None)


@pytest.mark.parametrize("state", ["active", "unreachable", "closed"])
@pytest.mark.parametrize("runtime", ["claude-code", "codex", "hermes"])
def test_a_turn_that_only_reads_keeps_an_active_mailbox_recent_and_revives_no_other(client, runtime, state):
    """A session may work for days on wakes alone. But reading does not show that a wake can reach it."""
    mailbox = endpoint(turn(client, A, runtime))
    delivery = send(client, mailbox, project=C)
    long_ago = "2020-01-01 00:00:00.000000"
    with sqlite3.connect(db_path(client)) as db:
        db.execute("UPDATE relay_sessions SET state = ?, last_seen_at = ? WHERE id = ?", (state, long_ago, mailbox))
    answer = turn(client, B, runtime, register_session=False, max_chars=4000)
    with sqlite3.connect(db_path(client)) as db:
        after, seen = db.execute("SELECT state, last_seen_at FROM relay_sessions WHERE id = ?", (mailbox,)).fetchone()
        mail = db.execute("SELECT state, attempts FROM relay_deliveries WHERE id = ?", (delivery,)).fetchone()
    assert after == state and (seen != long_ago) is (state == "active")
    assert [item["delivery_id"] for item in answer["deliveries"]] == ([delivery] if state == "active" else [])
    assert mail == (("claimed", 1) if state == "active" else ("pending", 0))
    if state == "active":
        assert answer["session"]["state"] == "recent"


@pytest.mark.parametrize("destination, taken", [(A, False), (B, False), (B, True)],
                         ids=["same project", "other project", "a move already made"])
@pytest.mark.parametrize("own", [False, True], ids=["nothing listed", "another address listed"])
def test_an_unlisted_address_is_never_moved_or_read_by_a_profile(client, own, destination, taken):
    old = endpoint(turn(client, A, profile=None))
    delivery = send(client, old, project=C)
    move = {"previous_container_ref": A, "previous_endpoint_id": old, "previous_scope_generation": 0}
    if taken:
        turn(client, B, profile=None, max_chars=1, **move)
    if own:
        listed = endpoint(turn(client, C, profile=None))
        client.app.state.pallium_service._storage.relay_bind_sessions([{
            "endpoint_id": listed, "runtime": "codex", "session_ref": "s", "scope_generation": 0, "session_namespace": HOME}])
    before = rows(client)
    response = client.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "s", "session_namespace": HOME, "container_ref": destination, "max_chars": 4000, **move})
    assert response.status_code in {404, 409} and rows(client) == before
    with sqlite3.connect(db_path(client)) as db:
        assert db.execute("SELECT state, attempts FROM relay_deliveries WHERE id = ?", (delivery,)).fetchone() == ("pending", 0)


def test_the_mailbox_can_still_be_moved_and_stays_the_same(client):
    mailbox = endpoint(turn(client, A))
    delivery = send(client, mailbox, project=C)
    move = {"previous_container_ref": A, "previous_endpoint_id": mailbox, "previous_scope_generation": 0}
    answer = turn(client, B, max_chars=4000, **move)
    moved = answer["session"]
    assert (moved["endpoint_id"], moved["container_ref"], moved["scope_generation"]) == (mailbox, B, 1)
    # A moved mailbox keeps the mail that was addressed in its first project.
    assert [d["delivery_id"] for d in answer["deliveries"]] == [delivery]
    assert turn(client, B, **move)["session"]["scope_generation"] == 1  # The same move, asked again.
    turn(client, C, status=404, **move)  # It is no longer there.
    turn(client, C, status=409, **{**move, "previous_container_ref": B, "previous_scope_generation": 5})
    assert endpoint(turn(client, A)) == mailbox


def test_work_references_sends_and_replies_use_the_mailbox(client):
    mailbox = endpoint(turn(client, A))
    work = {"scope_ref": "roadmap:v1:git:example.test/team/first#roadmap", "local_ref": "feature:x"}
    structural = {"scope_ref": A, "local_ref": "branch:x"}
    who = {"runtime": "codex", "session_ref": "s", "container_ref": B, "session_namespace": HOME}
    assert turn(client, B, structural_work_refs=[structural])["structural_work_refs_status"] == "complete"
    assert client.post("/relay/sessions/work-refs/attach", json={**who, **work}).status_code == 200
    listed = client.get("/relay/sessions/work-refs", params=who).json()
    assert listed["session"]["endpoint_id"] == mailbox and len(listed["work_refs"]) == 2
    assert client.post("/relay/sessions/work-refs/detach", json={**who, **work}).json()["detached"] is True

    peer = endpoint(turn(client, C, "claude-code", session="peer"))
    sent = client.post("/relay/messages", json={
        "sender_runtime": "codex", "sender_session_ref": "s", "container_ref": B, "session_namespace": HOME,
        "recipient": peer, "payload": "question"})
    assert sent.status_code == 200
    got = turn(client, A, "claude-code", session="peer", max_chars=4000)["deliveries"][0]
    assert got["sender_endpoint_id"] == mailbox
    replied = client.post("/relay/replies", json={
        "delivery_id": got["delivery_id"], "receipt": got["receipt"], "container_ref": A, "payload": "answer"})
    assert replied.status_code == 200, replied.text
    assert [d["payload"] for d in turn(client, B, max_chars=4000)["deliveries"]] == ["answer"]


def test_mail_sent_to_an_additional_old_address_stays_there(client):
    kept, extra = (endpoint(turn(client, project, profile=None)) for project in (A, B))
    client.app.state.pallium_service._storage.relay_bind_sessions([{
        "endpoint_id": kept, "runtime": "codex", "session_ref": "s", "scope_generation": 0, "session_namespace": HOME}])
    delivery = send(client, extra, project=C)
    assert turn(client, B, max_chars=4000)["deliveries"] == []
    found = turn(client, B, profile=None, max_chars=4000, register_session=False)["deliveries"]
    assert [item["delivery_id"] for item in found] == [delivery]


@pytest.mark.parametrize("bad", ["", "short", "A" * 64, "a" * 65])
def test_a_profile_that_is_no_hash_is_refused(client, bad):
    turn(client, A, profile=bad, status=422)
    assert rows(client) == []


OLD_TABLE = """CREATE TABLE relay_sessions (
    id VARCHAR NOT NULL PRIMARY KEY, runtime VARCHAR NOT NULL, session_ref VARCHAR NOT NULL,
    container_ref VARCHAR NOT NULL, title VARCHAR, alias VARCHAR, state VARCHAR NOT NULL,
    first_seen_at DATETIME NOT NULL, last_seen_at DATETIME NOT NULL, closed_at DATETIME,
    trial_enrolled INTEGER DEFAULT 0 NOT NULL,
    CONSTRAINT uq_relay_session_scope UNIQUE (container_ref, runtime, session_ref),
    CONSTRAINT uq_relay_session_alias UNIQUE (alias))"""


def _old_database(path, count):
    SQLiteStorageProvider(f"sqlite:///{path}").close()
    with sqlite3.connect(path) as db:
        columns = [row[1] for row in db.execute("PRAGMA table_info(relay_sessions)") if row[1] != "session_namespace"]
        db.execute("DROP TABLE relay_sessions")
        db.execute(OLD_TABLE)
        assert {row[1] for row in db.execute("PRAGMA table_info(relay_sessions)")} == set(columns)
        db.executemany(
            "INSERT INTO relay_sessions (id, runtime, session_ref, container_ref, title, alias, state, first_seen_at, last_seen_at) "
            "VALUES (?, 'codex', ?, ?, NULL, ?, 'active', '2026-01-01', '2026-01-02')",
            ((f"relay-session-{n:032x}", f"s{n % (count // 2)}", f"git:p{n}", f"@n{n}" if n < 3 else None) for n in range(count)),
        )
    return "id, runtime, session_ref, container_ref, title, alias, state, first_seen_at, last_seen_at, closed_at, trial_enrolled"


def test_the_table_is_rebuilt_once_and_a_failure_leaves_the_old_one(tmp_path, monkeypatch):
    path = tmp_path / "relay.db"
    columns = _old_database(path, 20_000)

    def content():
        with sqlite3.connect(path) as db:
            return db.execute(f"SELECT {columns} FROM relay_sessions ORDER BY id").fetchall(), db.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE tbl_name LIKE 'relay_sessions%' ORDER BY name").fetchall()

    before = content()
    broken = {**SQLiteStorageProvider._INDEX_MIGRATIONS, "idx_relay_sessions_unbound": "CREATE UNIQUE INDEX broken ON relay_sessions(state)"}
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStorageProvider, "_INDEX_MIGRATIONS", broken)
        with pytest.raises(Exception):
            SQLiteStorageProvider(f"sqlite:///{path}")
    assert content() == before

    SQLiteStorageProvider(f"sqlite:///{path}").close()
    after = content()
    assert after[0] == before[0]
    schema = {name: sql for _, name, sql in after[1]}
    assert "uq_relay_session_scope" not in schema["relay_sessions"] and "session_namespace" in schema["relay_sessions"]
    assert {"idx_relay_sessions_bound", "idx_relay_sessions_unbound", "idx_relay_sessions_global_exact"} <= set(schema)
    SQLiteStorageProvider(f"sqlite:///{path}").close()
    assert content() == after


def test_finding_a_session_reads_one_index_row(tmp_path):
    path = tmp_path / "relay.db"
    _old_database(path, 20_000)
    storage = SQLiteStorageProvider(f"sqlite:///{path}")
    try:
        from sqlalchemy import select
        from storage.sqlite_relay import _session_identity

        for profile, index in ((HOME, "idx_relay_sessions_bound"), (None, "idx_relay_sessions_unbound")):
            query = select(RelaySessionRecord.id).where(*_session_identity("codex", "s1", "git:p1", profile))
            compiled = query.compile(storage._relay_engine)
            with storage._relay_engine.connect() as db:
                plan = db.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN {compiled}", tuple(compiled.params[name] for name in compiled.positiontup)).fetchall()
            assert len(plan) == 1 and "SEARCH" in plan[0][3] and "idx_relay_sessions" in plan[0][3], plan
        started = time.perf_counter()
        for n in range(20):
            storage.relay_list_sessions(container_ref=A, runtime="codex", session_ref=f"s{n}", include_inactive=True,
                                        recent_seconds=60, session_namespace=HOME)
        assert time.perf_counter() - started < 2
    finally:
        storage.close()


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
def test_the_real_hook_and_tools_share_the_mailbox_from_another_project(client, monkeypatch, tmp_path, runtime):
    """A tool call that still names the first project neither makes nor blocks an address."""
    import asyncio
    from types import SimpleNamespace

    import httpx
    from mcp.server.fastmcp import Context

    from app.mcp import context
    from app.mcp.server import create_server
    from tests.test_agent_relay_hooks import _load

    hook = _load("one_mailbox_" + runtime, f"integrations/{runtime}/hooks/common.py")
    monkeypatch.setattr(hook, "SESSIONS_DIR", tmp_path / "hooks")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("PALLIUM_AGENT_REF", runtime)
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "fixture-socket")
    monkeypatch.setattr(context, "_host_claude_session", lambda _: "s")
    if runtime == "codex":
        monkeypatch.setattr(Context, "request_context", property(lambda _: SimpleNamespace(meta={"threadId": "s"})))
    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        **{"transport": httpx.ASGITransport(app=client.app, client=("127.0.0.1", 50000)), **kwargs}))

    def tool(name, **arguments):
        result, _ = asyncio.run(create_server().call_tool("pallium_relay_" + name, arguments))
        return json.loads(result[0].text)

    def work_in(project):
        answer = hook.relay_turn(runtime, "s", project, max_chars=4000, timeout=5, request=lambda method, path, body, **_: (
            client.request(method, path, json=body).raise_for_status().json()))
        for item in answer["deliveries"]:
            assert client.post("/relay/deliveries/ack", json={
                "delivery_id": item["delivery_id"], "claim_token": item["claim_token"],
                "container_ref": hook.session_mailbox("s")[0]}).status_code == 200
        return answer

    mailbox = endpoint(work_in(A))
    assert endpoint(work_in(B)) == mailbox
    assert tool("receive", container_ref=A)["deliveries"] == []

    exact = send(client, mailbox, "exact")
    assert [item["delivery_id"] for item in work_in(B)["deliveries"]] == [exact]
    sent = tool("send", container_ref=B, sender_runtime=runtime, sender_session_ref="s", message="question",
                recipient=endpoint(turn(client, A, session="sender")))
    assert sent["sender_endpoint_id"] == mailbox
    asked, = turn(client, A, session="sender", max_chars=4000)["deliveries"]
    assert client.post("/relay/replies", json={
        "delivery_id": asked["delivery_id"], "receipt": asked["receipt"], "container_ref": A,
        "payload": "answer"}).status_code == 200
    received, = tool("receive", container_ref=B)["deliveries"]
    assert received["payload"] == "answer"
    assert "error" not in tool("ack", container_ref=B, delivery_id=received["delivery_id"], receipt=received["receipt"])

    assert endpoint(work_in(A)) == mailbox
    assert [(row[0], row[1]) for row in rows(client) if row[2] == "s"] == [(mailbox, A)]
    with sqlite3.connect(db_path(client)) as db:
        assert db.execute("SELECT state, attempts FROM relay_deliveries WHERE recipient_endpoint_id = ?", (mailbox,)
                          ).fetchall() == [("delivered", 1)] * 2


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
@pytest.mark.parametrize("own", ["s", None], ids=["another session", "own session unknown"])
def test_a_managed_tool_sends_and_names_only_as_its_own_session(client, monkeypatch, runtime, own):
    """Another session of the same profile is as foreign as one of another profile."""
    import asyncio
    from types import SimpleNamespace

    import httpx
    from mcp.server.fastmcp import Context
    from mcp.server.fastmcp.exceptions import ToolError

    from app.mcp import context
    from app.mcp.server import create_server

    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("PALLIUM_AGENT_REF", runtime)
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "fixture-socket")
    monkeypatch.setattr(context, "_host_claude_session", lambda _: own)
    if runtime == "codex":
        monkeypatch.setattr(Context, "request_context", property(lambda _: SimpleNamespace(meta={"threadId": own} if own else {})))
    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        **{"transport": httpx.ASGITransport(app=client.app, client=("127.0.0.1", 50000)), **kwargs}))
    profile = context.host_namespace(runtime)
    turn(client, A, runtime, profile=profile)
    other = endpoint(turn(client, B, runtime, session="other", profile=profile))
    before = rows(client)
    for session in ("other", "s") if own is None else ("other",):
        for name, arguments in (
            ("send", {"sender_runtime": runtime, "sender_session_ref": session, "recipient": other, "message": "x"}),
            ("name", {"current_runtime": runtime, "current_session_ref": session, "name": "taken-over"}),
        ):
            with pytest.raises(ToolError, match="not this session|identity|THREAD_REF|thread"):
                asyncio.run(create_server().call_tool("pallium_relay_" + name, {"container_ref": A, **arguments}))
    assert rows(client) == before
    with sqlite3.connect(db_path(client)) as db:
        assert db.execute("SELECT count(*) FROM relay_deliveries").fetchone() == (0,)


def test_a_codex_wake_that_arrives_after_the_close_leaves_the_mailbox_closed(client, monkeypatch, tmp_path):
    from app.codex_wake import _wake_prompt
    from tests.test_agent_relay_hooks import _load

    hook = _load("closed_codex_prompt", "integrations/codex/hooks/user_prompt_submit.py")
    common = hook._common
    profile = common.SESSION_NAMESPACE
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "hooks")
    mailbox = endpoint(turn(client, A, profile=profile))
    delivery = send(client, mailbox, project=C)
    assert close(client, A, profile=profile).status_code == 200

    def request(method, path, body, **_):
        response = client.request(method, path, json=body)
        return response.json() if response.content else None

    monkeypatch.setattr(hook, "relay_request", request)
    monkeypatch.setattr(common, "relay_request", request)
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: A)

    def prompt(text):
        monkeypatch.setattr(hook, "read_hook_input", lambda: {"session_id": "s", "cwd": str(tmp_path), "prompt": text})
        hook._HOOK_STARTED_AT = time.monotonic()
        with pytest.raises(SystemExit):
            hook.main()
        with sqlite3.connect(db_path(client)) as db:
            mail = db.execute("SELECT state, attempts FROM relay_deliveries WHERE id = ?", (delivery,)).fetchone()
        return [row[4] for row in rows(client) if row[0] == mailbox], mail

    assert prompt(_wake_prompt(delivery)) == (["closed"], ("pending", 0))
    assert prompt(hook.RELAY_WAKE_PROMPT) == (["closed"], ("pending", 0))
    assert prompt("a typed prompt") == (["active"], ("delivered", 1))
