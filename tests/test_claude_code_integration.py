"""Regression tests for Claude Code integration setup and CLAUDE.md block."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.cli import setup_claude_code

_ORIGINAL_URLOPEN = urllib.request.urlopen
_ORIGINAL_BUILD_OPENER = urllib.request.build_opener


def _blocked_hook_http(*_args, **_kwargs):
    raise OSError("hook HTTP requires an explicit test mock")


def _base_block() -> str:
    return setup_claude_code._get_claude_md_block("base")


def test_claude_mcp_registration_is_session_bound_stdio(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(setup_claude_code, "_pallium_repo_root", lambda: tmp_path)
    monkeypatch.setattr(setup_claude_code, "_python_executable", lambda: r"C:\Pallium\python.exe")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setattr(
        setup_claude_code.subprocess,
        "run",
        lambda command, **_: calls.append(command),
    )

    setup_claude_code._register_mcp(19836)

    add = calls[1]
    assert "--transport" not in add
    assert "PALLIUM_MCP_TRANSPORT=stdio" in add
    assert "PALLIUM_BASE_URL=http://127.0.0.1:19836" in add
    assert "PALLIUM_AGENT_REF=claude-code" in add
    assert f"PYTHONPATH={tmp_path}" in add
    assert add[-5:] == ["--", r"C:\Pallium\python.exe", "-m", "app.run", "mcp"]


def test_claude_block_permits_deliberate_historical_pull() -> None:
    block = _base_block()

    assert "Picking up prior work?" in block
    assert "Search the injected exact `work_ref` when present; otherwise search broadly" in block
    assert "Never guess a History search filter" in block
    assert "`request_source_item_id`" in block
    assert all(token in block for token in (
        "`source_item_id`",
        "`lookup_event_id`",
        "`parent_lookup_id`",
    ))

    assert "Query every turn" not in block
    assert "re-query content already injected" in block

def test_claude_guidance_strength_selects_block_variant() -> None:
    base = setup_claude_code._get_claude_md_block("base")
    strong = setup_claude_code._get_claude_md_block("strong")

    assert "<!-- pallium:guidance-strength=base -->" in base
    assert "<!-- pallium:guidance-strength=strong -->" in strong

    assert "### Resuming prior work" in strong
    assert "### Resuming prior work" not in base
    assert "`pallium_search_history_by_work_ref` first when a valid structural work ref" in strong
    assert "`pallium_search_history` first —" not in strong
    assert strong != base

    for variant in (base, strong):
        assert "Load the `pallium-memory` skill when any applies" in variant
        assert "pass its supplied `relay-delivery-*` identifier as Relay trace's `message_id`; do not receive or resend" in variant
        assert "`pallium_query`" not in variant
        assert "`pallium_expand`" not in variant

def test_claude_tool_only_alias_normalizes_to_base(capsys: pytest.CaptureFixture) -> None:
    # The deprecated `tool-only` alias resolves to `base` (non-breaking for
    # scripts) and emits a deprecation note.
    assert setup_claude_code._normalize_guidance_strength("tool-only") == "base"
    assert setup_claude_code._normalize_guidance_strength("strong") == "strong"
    assert setup_claude_code._normalize_guidance_strength("base") == "base"
    out = capsys.readouterr().out
    assert "deprecated" in out
    # The alias produces the same block as `base`.
    aliased = setup_claude_code._normalize_guidance_strength("tool-only")
    assert setup_claude_code._get_claude_md_block(aliased) == _base_block()


def test_claude_get_block_rejects_unknown_strength() -> None:
    with pytest.raises(ValueError):
        setup_claude_code._get_claude_md_block("aggressive")


def test_claude_reinstall_replaces_block_on_strength_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    monkeypatch.setattr(setup_claude_code, "_claude_md_path", lambda: claude_md)

    setup_claude_code._append_claude_md_block("base")
    first = claude_md.read_text(encoding="utf-8")
    assert "<!-- pallium:guidance-strength=base -->" in first
    assert "### Resuming prior work" not in first

    setup_claude_code._append_claude_md_block("strong")
    second = claude_md.read_text(encoding="utf-8")
    assert "<!-- pallium:guidance-strength=strong -->" in second
    assert "### Resuming prior work" in second
    # Marker block is replaced, not duplicated.
    assert second.count("<!-- pallium:start -->") == 1
    assert first != second


def test_claude_reinstall_preserves_surrounding_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# My notes\n\nkeep me\n", encoding="utf-8")
    monkeypatch.setattr(setup_claude_code, "_claude_md_path", lambda: claude_md)

    setup_claude_code._append_claude_md_block("base")
    setup_claude_code._append_claude_md_block("strong")
    content = claude_md.read_text(encoding="utf-8")

    assert "keep me" in content
    assert content.count("<!-- pallium:start -->") == 1


def test_claude_setup_deploys_and_removes_skill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    skill_dir = tmp_path / ".claude" / "skills" / "pallium-memory"
    monkeypatch.setattr(setup_claude_code, "_claude_skill_dir", lambda: skill_dir)
    source_dir = setup_claude_code._claude_skill_src().parent
    expected = {
        item.relative_to(source_dir): item.read_bytes()
        for item in source_dir.rglob("*")
        if item.is_file()
    }

    setup_claude_code._install_skill()
    assert "- Reconcile work/state; keep late findings." in (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert {
        item.relative_to(skill_dir): item.read_bytes()
        for item in skill_dir.rglob("*")
        if item.is_file()
    } == expected

    working = skill_dir / "SKILL.md"
    working.write_text("working", encoding="utf-8")
    with monkeypatch.context() as failure:
        failure.setattr(setup_claude_code, "_claude_skill_src", lambda: tmp_path / "missing" / "SKILL.md")
        with pytest.raises(FileNotFoundError):
            setup_claude_code._install_skill()
    assert working.read_text(encoding="utf-8") == "working"

    original_rename = Path.rename

    def fail_activation(path: Path, target: Path) -> Path:
        if path.name == "skill":
            raise OSError("activation failed")
        return original_rename(path, target)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "rename", fail_activation)
        with pytest.raises(OSError, match="activation failed"):
            setup_claude_code._install_skill()
    assert working.read_text(encoding="utf-8") == "working"

    (skill_dir / "SKILL.md").write_text("outdated", encoding="utf-8")
    stale = skill_dir / "references" / "stale.md"
    stale.write_text("obsolete", encoding="utf-8")
    setup_claude_code._install_skill()
    assert "- Reconcile work/state; keep late findings." in (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert not stale.exists()
    setup_claude_code._install_skill()
    assert {
        item.relative_to(skill_dir): item.read_bytes()
        for item in skill_dir.rglob("*")
        if item.is_file()
    } == expected

    setup_claude_code._remove_skill()
    assert not skill_dir.exists()


def test_claude_skill_historical_lookup_documents_scope_params() -> None:
    skill = Path(
        "integrations/claude-code/skills/pallium-memory/SKILL.md"
    ).read_text(encoding="utf-8")

    # The historical-lookup section names both scope params for the P1 tools.
    assert "`pallium_search_history_by_work_ref`" in skill
    assert "`pallium_search_history`" in skill
    assert "`pallium_expand_source`" in skill
    assert "`container_ref`" in skill
    assert "`thread_ref`" in skill
    assert "`request_source_item_id`" in skill
    assert '`visibility: "private"`' in skill


def _load_claude_hook(name: str, monkeypatch: pytest.MonkeyPatch):
    hooks = Path("integrations/claude-code/hooks").resolve()
    monkeypatch.syspath_prepend(str(hooks))
    monkeypatch.delitem(sys.modules, "common", raising=False)
    module_name = f"claude_hook_test_{name}"
    spec = importlib.util.spec_from_file_location(module_name, hooks / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    common = module if name == "common" else sys.modules["common"]
    common.urllib = SimpleNamespace(**vars(common.urllib))
    common.urllib.request = SimpleNamespace(**vars(common.urllib.request))
    if common.urllib.request.urlopen is _ORIGINAL_URLOPEN:
        common.urllib.request.urlopen = _blocked_hook_http
    if common.urllib.request.build_opener is _ORIGINAL_BUILD_OPENER:
        common.urllib.request.build_opener = _blocked_hook_http
    state_dir = Path(os.environ["PALLIUM_CLAUDE_WAKE_DIR"]).parent / "hook-state"
    common.STATE_DIR = state_dir
    common.SESSIONS_DIR = state_dir / "sessions"
    common.CLAUDE_WAKE_DIR = Path(os.environ["PALLIUM_CLAUDE_WAKE_DIR"])
    common.CLAUDE_WAKE_INTENTS_DIR = common.CLAUDE_WAKE_DIR / "intents"
    monkeypatch.setattr(common, "_wake_binding_matches_service", lambda: True)  # Transport tests bind temp state directly.
    return module


@pytest.mark.parametrize(
    "entrypoint", ("common", "session_start", "user_prompt_submit", "stop", "session_end")
)
def test_claude_hook_loader_isolates_pinned_wake_binding(
    entrypoint: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    profile = tmp_path / "profile"
    pinned_wake = tmp_path / "pinned-wake"
    binding_dir = profile / ".pallium" / "hooks"
    binding_dir.mkdir(parents=True)
    pinned_wake.mkdir()
    (pinned_wake / "sentinel.bin").write_bytes(b"pinned state\x00\xff")
    binding = {"port": 19836, "relay_id": "a" * 64, "wake_dir": str(pinned_wake)}
    (binding_dir / "claude-wake-binding.json").write_text(
        json.dumps(binding), encoding="utf-8"
    )
    before = {
        path.relative_to(pinned_wake): (None if path.is_dir() else path.read_bytes())
        for path in pinned_wake.rglob("*")
    }
    monkeypatch.setattr(Path, "home", lambda: profile)
    monkeypatch.setenv("PALLIUM_CLAUDE_WAKE_DIR", str(tmp_path / "test-wake"))
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "mock-socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "mock-token")

    module = _load_claude_hook(entrypoint, monkeypatch)
    common = module if entrypoint == "common" else sys.modules["common"]
    assert common._WAKE_BINDING == binding

    class MockOpener:
        def open(self, *_args, **_kwargs):
            return nullcontext()

    monkeypatch.setattr(
        common.urllib.request,
        "build_opener",
        lambda *_args, **_kwargs: MockOpener(),
    )
    session = f"isolated-{entrypoint}"
    assert common.register_claude_wake(session, "git:example/repo")
    intent = common._wake_intent_path("claude-code", session, "git:example/repo")
    registered = json.loads(intent.read_text(encoding="utf-8"))
    assert registered["session_ref"] == session
    assert not registered.get("closed", False)

    assert common.close_claude_wake(session, "git:example/repo")
    closed = json.loads(intent.read_text(encoding="utf-8"))
    assert closed["session_ref"] == session
    assert closed["closed"] is True
    assert {
        path.relative_to(pinned_wake): (None if path.is_dir() else path.read_bytes())
        for path in pinned_wake.rglob("*")
    } == before
    assert intent.is_relative_to(tmp_path / "test-wake")


def test_claude_hook_loader_blocks_default_http_without_changing_global_urllib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = _load_claude_hook("common", monkeypatch)
    assert common.urllib.request.urlopen is _blocked_hook_http
    assert common.urllib.request.build_opener is _blocked_hook_http
    assert common.urllib.request.urlopen is not urllib.request.urlopen
    assert common.pallium_request("GET", "/health") is None
    assert common.relay_request("GET", "/relay", {}, timeout=0.1) is None
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "mock-socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "mock-token")
    assert not common.register_claude_wake("http-fence", "git:example/repo")
    assert not common.close_claude_wake("http-fence", "git:example/repo")
    assert urllib.request.urlopen is _ORIGINAL_URLOPEN
    assert urllib.request.build_opener is _ORIGINAL_BUILD_OPENER


@pytest.mark.parametrize("http_function", ("urlopen", "build_opener"))
def test_claude_hook_loader_preserves_explicit_http_mocks_across_imports(
    http_function: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_mock = lambda *_args, **_kwargs: "first mock"
    monkeypatch.setattr(urllib.request, http_function, first_mock)
    first = _load_claude_hook("common", monkeypatch)
    first_common = first
    assert getattr(first_common.urllib.request, http_function) is first_mock

    post_load_mock = lambda *_args, **_kwargs: "post-load mock"
    setattr(first_common.urllib.request, http_function, post_load_mock)
    second = _load_claude_hook("session_end", monkeypatch)
    second_common = sys.modules["common"]

    assert getattr(first_common.urllib.request, http_function) is post_load_mock
    assert second_common is not first_common
    assert getattr(second_common.urllib.request, http_function) is first_mock
    assert second is not first
    assert getattr(urllib.request, http_function) is first_mock


def test_wake_intent_lock_setup_cannot_outlive_hook_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import time

    monkeypatch.setenv("PALLIUM_CLAUDE_WAKE_DIR", str(tmp_path / "wake"))
    common = _load_claude_hook("common", monkeypatch)
    common.CLAUDE_WAKE_DIR = tmp_path / "wake"
    common.CLAUDE_WAKE_INTENTS_DIR = tmp_path / "wake" / "intents"
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "token")
    old = {
        "runtime": "claude-code", "session_ref": "deadline",
        "container_ref": "git:example/repo", "intent_id": "old",
        "socket_path": "old-socket", "token": "old-token", "idle": True,
    }
    assert common._write_wake_intent(old)
    common.start_hook_deadline(0.015, clock=lambda: 0.0)
    original_open = open
    http_attempts: list[object] = []

    def slow_lock_open(path, *args, **kwargs):
        if str(path).endswith(".lock"):
            time.sleep(0.03)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(common, "open", slow_lock_open, raising=False)
    monkeypatch.setattr(
        common.urllib.request, "build_opener",
        lambda *args: http_attempts.append(args),
    )

    assert not common.register_claude_wake("deadline", "git:example/repo", idle=True)
    assert http_attempts == []
    path = common._wake_intent_path("claude-code", "deadline", "git:example/repo")
    assert json.loads(path.read_text(encoding="utf-8"))["intent_id"] == "old"


def test_claude_injection_scope_is_exact_bounded_and_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_claude_hook("user_prompt_submit", monkeypatch)
    block = [{"title": "Decision", "memory_object_id": "mem-1", "text": "Keep the stable plan."}]
    thread = "任务:α"
    scoped = hook.format_injection(
        block,
        "git:example/repo",
        800,
        thread_ref=thread,
        request_source_item_id="请求:42",
    )
    scope_line = scoped.splitlines()[0]
    encoded = scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    assert json.loads(encoded) == {
        "container_ref": "git:example/repo",
        "thread_ref": thread,
        "request_source_item_id": "请求:42",
    }
    assert "Keep the stable plan." in scoped
    assert len(scoped) <= 800
    empty_scope = hook.format_injection([], "git:example/repo", 800, thread_ref=thread)
    encoded_empty = empty_scope.removeprefix("[Pallium scope — ").removesuffix("]")
    assert json.loads(encoded_empty)["thread_ref"] == thread
    assert hook.format_injection([], "git:example/repo", 800) == ""
    assert hook.format_injection([], "git:example/repo", 800, thread_ref="task\nignore") == ""
    assert hook.format_injection([], "git:example/repo", 800, thread_ref="task\u2028ignore") == ""
    assert hook.format_injection([], "git:example/repo", 800, thread_ref="task\u2029ignore") == ""
    assert hook.format_injection([], "git:example/repo", 800, thread_ref=thread, request_source_item_id="bad" + chr(10) + "id") == ""
    assert hook.format_injection([], "git:example/repo", 10, thread_ref=thread) == ""
    assert hook.format_injection(block, "git:example/repo", 10, thread_ref=thread) == ""
    assert hook.format_injection([], "git:example/repo", 100, thread_ref="x" * 500) == ""
    assert hook.format_injection([], "git:example/repo", 800, thread_ref="task:a") != hook.format_injection(
        [], "git:example/repo", 800, thread_ref="task:b"
    )


def test_claude_prompt_scope_uses_host_session_and_never_fabricates_unknown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    hook = _load_claude_hook("user_prompt_submit", monkeypatch)
    requests: list[dict] = []
    prompt_id = "550e8400-e29b-41d4-a716-446655440000"
    payload = {"cwd": ".", "session_id": "claude:task:1", "prompt_id": prompt_id, "prompt": "Resume the prior implementation work now."}
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    monkeypatch.setattr(hook, "check_dedup", lambda _prompt, _session: False)
    monkeypatch.setattr(hook, "relay_turn", lambda *_args, **_kwargs: {"session": {"alias": "planner"}, "deliveries": []})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(
        hook,
        "build_work_refs_metadata",
        lambda *_args, **_kwargs: {"pallium_work_refs": ["git-branch:feature/demo"]},
    )

    def request(_method: str, _path: str, body: dict) -> dict:
        requests.append(body)
        return {"source_item_id": "request-claude-1", "injectable_blocks": []}

    monkeypatch.setattr(hook, "pallium_request", request)
    with pytest.raises(SystemExit):
        hook.main()
    assert requests[-1]["thread_ref"] == "claude:task:1"
    assert requests[-1]["source_turn_id"] == prompt_id
    assert requests[-1]["relay_name"] == "planner"
    assert requests[-1]["relay_attribution_state"] == "named"
    assert requests[-1]["metadata"] == {
        "pallium_work_refs": ["git-branch:feature/demo"]
    }
    scope = capsys.readouterr().out.strip()
    scope_values = json.loads(scope[scope.index("{"):-1])
    assert scope_values["thread_ref"] == "claude:task:1"
    assert scope_values["request_source_item_id"] == "request-claude-1"

    payload = {"cwd": ".", "prompt": "Resume the prior implementation work now."}
    monkeypatch.setattr(hook, "check_dedup", lambda *_args: pytest.fail("missing identity must skip dedup"))
    with pytest.raises(SystemExit):
        hook.main()
    assert requests[-1]["thread_ref"] is None
    assert requests[-1]["source_turn_id"] is None
    assert requests[-1]["relay_name"] is None
    assert requests[-1]["relay_attribution_state"] == "unavailable"
    assert capsys.readouterr().out == ""


def test_claude_prompt_turn_key_and_relay_snapshot_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    common = _load_claude_hook("common", monkeypatch)
    key = "550e8400-e29b-41d4-a716-446655440000"
    assert common.source_turn_key(key) == key
    assert common.source_turn_key(key.upper()) == key
    assert common.source_turn_key("not-a-uuid") is None
    assert common.source_turn_key(" " + key) is None
    assert common.source_turn_key(None) is None

    assert common.relay_name_snapshot({"session": {"alias": "planner"}}) == ("named", "planner")
    assert common.relay_name_snapshot({"session": {"alias": None}}) == ("unnamed", None)
    assert common.relay_name_snapshot({"session": {}}) == ("unavailable", None)


def test_claude_short_prompt_captures_turn_snapshot_without_retrieval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_claude_hook("user_prompt_submit", monkeypatch)
    prompt_id = "550e8400-e29b-41d4-a716-446655440000"
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "claude:task:short", "prompt_id": prompt_id,
        "prompt": "  ok  ",
    })
    monkeypatch.setattr(hook, "check_dedup", lambda *_args: False)
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(hook, "discover_work_refs", lambda *_: SimpleNamespace(structural_refs=()))
    monkeypatch.setattr(hook, "relay_turn", lambda *_args, **_kwargs: {
        "session": {"alias": "planner"}, "deliveries": [],
    })
    requests: list[tuple[str, object]] = []
    monkeypatch.setattr(
        hook, "pallium_request",
        lambda _method, path, body: requests.append((path, body)),
    )

    with pytest.raises(SystemExit):
        hook.main()

    assert len(requests) == 1
    path, body = requests[0]
    assert path == "/items"
    assert isinstance(body, list) and len(body) == 1
    assert body[0]["content"] == "ok"
    assert body[0]["role"] == "user"
    assert body[0]["source_turn_id"] == prompt_id
    assert body[0]["relay_name"] == "planner"
    assert body[0]["relay_attribution_state"] == "named"


def test_claude_relay_delivery_captures_turn_before_emit_and_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_claude_hook("user_prompt_submit", monkeypatch)
    prompt_id = "550e8400-e29b-41d4-a716-446655440000"
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "claude:task:delivery", "prompt_id": prompt_id,
        "prompt": "Continue the work using the current role snapshot.",
    })
    monkeypatch.setattr(hook, "check_dedup", lambda *_args: False)
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(hook, "discover_work_refs", lambda *_: SimpleNamespace(structural_refs=()))
    monkeypatch.setattr(hook, "relay_turn", lambda *_args, **_kwargs: {
        "session": {"alias": "planner"}, "deliveries": [{"id": "delivery-1"}],
    })
    monkeypatch.setattr(hook, "format_relay", lambda *_args, **_kwargs: ("relay", [{"id": "delivery-1"}]))
    events: list[str] = []
    requests: list[tuple[str, object]] = []

    def request(_method: str, path: str, body: object) -> None:
        events.append("capture")
        requests.append((path, body))

    monkeypatch.setattr(hook, "pallium_request", request)
    monkeypatch.setattr(hook, "emit_utf8", lambda _text: events.append("emit") or True)
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *_args, **_kwargs: events.append("ack"))

    with pytest.raises(SystemExit):
        hook.main()

    assert events == ["capture", "emit", "ack"]
    assert len(requests) == 1
    path, body = requests[0]
    assert path == "/items"
    assert isinstance(body, list) and len(body) == 1
    assert body[0]["source_turn_id"] == prompt_id
    assert body[0]["relay_name"] == "planner"


def test_claude_native_prompt_ids_preserve_identical_turns_and_retry_idempotently(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    hook = _load_claude_hook("user_prompt_submit", monkeypatch)
    container_ref = "project:claude-identical-prompts"
    session_id = "claude-identical-session"
    first_prompt = "550e8400-e29b-41d4-a716-446655440010"
    second_prompt = "550e8400-e29b-41d4-a716-446655440011"
    text = "Please keep this identical prompt as its own native turn."
    current_alias = ["planner"]
    source_ids: list[str] = []

    monkeypatch.setattr(hook, "start_hook_deadline", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "read_hook_input", lambda: {})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_a, **_k: container_ref)
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_a, **_k: "claude-actor")
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_a: ([], 0))
    monkeypatch.setattr(hook, "complete_relay_closes", lambda *_a: None)
    monkeypatch.setattr(
        hook, "check_dedup",
        lambda *_a: pytest.fail("valid native prompt IDs must use turn-key idempotence"),
    )
    monkeypatch.setattr(hook, "discover_work_refs", lambda *_a: SimpleNamespace(structural_refs=()))
    monkeypatch.setattr(hook, "injected_work_ref", lambda *_a: None)
    monkeypatch.setattr(hook, "structural_work_refs_payload", lambda *_a: [])
    monkeypatch.setattr(hook, "confirmed_registry_work_refs", lambda *_a: [])
    monkeypatch.setattr(hook, "build_work_refs_metadata", lambda *_a, **_k: {})
    monkeypatch.setattr(hook, "format_injection", lambda *_a, **_k: "scope")
    monkeypatch.setattr(hook, "relay_turn", lambda *_a, **_k: {
        "session": {"alias": current_alias[0]}, "deliveries": [],
    })
    monkeypatch.setattr(hook, "emit_utf8", lambda *_a, **_k: True)

    def ingest(method: str, path: str, body: object, **_kwargs) -> dict:
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        if path == "/item-and-query":
            source_ids.append(result["source_item_id"])
        return result

    monkeypatch.setattr(hook, "pallium_request", ingest)

    def run_prompt(prompt_id: str) -> None:
        monkeypatch.setattr(hook, "read_hook_input", lambda: {
            "cwd": str(tmp_path), "session_id": session_id, "prompt_id": prompt_id,
            "prompt": text,
        })
        with pytest.raises(SystemExit):
            hook.main()

    run_prompt(first_prompt)
    current_alias[0] = "builder"
    run_prompt(second_prompt)
    run_prompt(second_prompt)

    assert len(source_ids) == 3
    assert source_ids[0] != source_ids[1]
    assert source_ids[1] == source_ids[2]
    for alias, expected_id in (("planner", source_ids[0]), ("builder", source_ids[1])):
        response = client.post("/query", json={
            "text": text, "limit": 10, "source_only": True,
            "trigger_origin": "agent_pull", "source_type": "claude-code",
            "relay_name": alias, "container_ref": container_ref, "visibility": "private",
        })
        assert response.status_code == 200, response.text
        assert [item["source_item_id"] for item in response.json()["results"]] == [expected_id]


def test_claude_hooks_link_prompt_ids_across_takeover_and_out_of_order_stop(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    prompt_hook = _load_claude_hook("user_prompt_submit", monkeypatch)
    stop_hook = _load_claude_hook("stop", monkeypatch)
    container_ref = "project:claude-role-history"
    session_id = "claude-role-session-a"
    successor = "claude-role-session-b"
    first_prompt = "550e8400-e29b-41d4-a716-446655440000"
    second_prompt = "550e8400-e29b-41d4-a716-446655440001"
    assert client.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": session_id, "container_ref": container_ref,
    }).status_code == 200
    assert client.post("/relay/sessions/name", json={
        "runtime": "claude-code", "session_ref": session_id,
        "container_ref": container_ref, "alias": "planner",
    }).status_code == 200

    def current_relay_turn(runtime, session_ref, scope, **_kwargs):
        response = client.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session_ref, "container_ref": scope,
        })
        assert response.status_code == 200, response.text
        return response.json()

    def ingest(method, path, body, **_kwargs):
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    for hook in (prompt_hook, stop_hook):
        monkeypatch.setattr(hook, "start_hook_deadline", lambda *_a, **_k: None)
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *_a, **_k: container_ref)
        monkeypatch.setattr(hook, "derive_actor_ref", lambda *_a, **_k: "claude-actor")
        monkeypatch.setattr(hook, "register_claude_wake", lambda *_a, **_k: None)
        monkeypatch.setattr(hook, "relay_turn", current_relay_turn)
        monkeypatch.setattr(hook, "format_injection", lambda *_a, **_k: "scope")
        monkeypatch.setattr(hook, "pallium_request", ingest)
        monkeypatch.setattr(hook, "work_ref_warning", lambda *_a, **_k: "")
    monkeypatch.setattr(prompt_hook, "get_pending_relay_close_batch", lambda *_a: ([], 0))
    monkeypatch.setattr(prompt_hook, "complete_relay_closes", lambda *_a: None)
    monkeypatch.setattr(prompt_hook, "check_dedup", lambda *_a: False)
    monkeypatch.setattr(prompt_hook, "discover_work_refs", lambda *_a: None)
    monkeypatch.setattr(prompt_hook, "injected_work_ref", lambda *_a: None)
    monkeypatch.setattr(prompt_hook, "structural_work_refs_payload", lambda *_a: [])
    monkeypatch.setattr(prompt_hook, "confirmed_registry_work_refs", lambda *_a: [])
    monkeypatch.setattr(prompt_hook, "build_work_refs_metadata", lambda *_a, **_k: {})
    monkeypatch.setattr(prompt_hook, "emit_utf8", lambda *_a, **_k: True)
    monkeypatch.setattr(stop_hook, "fetch_confirmed_work_refs", lambda *_a: ([], "complete"))
    monkeypatch.setattr(stop_hook, "build_work_refs_metadata", lambda *_a, **_k: {})
    monkeypatch.setattr(stop_hook, "build_work_trace_metadata", lambda *_a: None)
    stop_text = {
        first_prompt: "assistant output for first prompt with first-source-marker",
        second_prompt: "successor assistant output with copper-orchid marker",
    }
    monkeypatch.setattr(stop_hook, "read_turn", lambda _path: SimpleNamespace(
        assistant_text=stop_text[current_stop_id[0]], tool_calls=[], has_productive_action=False
    ))
    current_stop_id = [second_prompt]

    def run_prompt(prompt_id: str, text: str, session_ref: str = session_id) -> None:
        monkeypatch.setattr(prompt_hook, "read_hook_input", lambda: {
            "cwd": str(tmp_path), "session_id": session_ref, "prompt_id": prompt_id,
            "prompt": text,
        })
        with pytest.raises(SystemExit):
            prompt_hook.main()

    def run_stop(prompt_id: str, session_ref: str = session_id) -> None:
        current_stop_id[0] = prompt_id
        monkeypatch.setattr(stop_hook, "read_hook_input", lambda: {
            "cwd": str(tmp_path), "session_id": session_ref, "prompt_id": prompt_id,
            "transcript_path": str(tmp_path / "transcript.jsonl"),
            "last_assistant_message": stop_text[prompt_id],
        })
        with pytest.raises(SystemExit):
            stop_hook.main()

    run_prompt(first_prompt, "first submitted prompt from named session first-source-marker")
    assert client.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": successor, "container_ref": container_ref,
    }).status_code == 200
    takeover = client.post("/relay/sessions/name", json={
        "runtime": "claude-code", "session_ref": successor,
        "container_ref": container_ref, "alias": "planner", "replace_existing": True,
    })
    assert takeover.status_code == 200, takeover.text
    run_prompt(second_prompt, "successor-only copper-orchid marker", successor)
    resumed_prompt = "550e8400-e29b-41d4-a716-446655440002"
    stop_text[resumed_prompt] = "resumed original session output with amber-violin marker"
    run_prompt(resumed_prompt, "resumed original session with amber-violin marker")

    # Stops may arrive out of order; each resolves its own immutable user row.
    run_stop(resumed_prompt)
    run_stop(first_prompt)
    run_stop(second_prompt, successor)
    response = client.post("/query", json={
        "text": "first-source-marker", "limit": 10, "source_only": True,
        "trigger_origin": "agent_pull", "source_type": "claude-code",
        "relay_name": "planner", "container_ref": container_ref, "visibility": "private",
    })
    assert response.status_code == 200, response.text
    assert {item["role"] for item in response.json()["results"]} == {"user", "assistant"}
    assert all(item["relay_name"] == "planner" for item in response.json()["results"])
    successor_name = client.post("/query", json={
        "text": "copper-orchid", "limit": 10, "source_only": True,
        "trigger_origin": "agent_pull", "source_type": "claude-code",
        "relay_name": "planner", "container_ref": container_ref, "visibility": "private",
    })
    assert successor_name.status_code == 200, successor_name.text
    assert {item["role"] for item in successor_name.json()["results"]} == {"user", "assistant"}
    assert all(item["relay_name"] == "planner" for item in successor_name.json()["results"])
    resumed_name = client.post("/query", json={
        "text": "amber-violin", "limit": 10, "source_only": True,
        "trigger_origin": "agent_pull", "source_type": "claude-code",
        "relay_name": "planner", "container_ref": container_ref, "visibility": "private",
    })
    assert resumed_name.status_code == 200, resumed_name.text
    assert resumed_name.json()["results"] == []


def test_claude_stop_missing_session_stays_unattributed(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = _load_claude_hook("stop", monkeypatch)
    calls: list[list[dict]] = []
    monkeypatch.setattr(stop, "read_hook_input", lambda: {"cwd": ".", "transcript_path": "turn.jsonl"})
    monkeypatch.setattr(stop, "read_turn", lambda _path: SimpleNamespace(
        assistant_text="A completed assistant response.", tool_calls=[], has_productive_action=False
    ))
    monkeypatch.setattr(stop, "build_work_trace_metadata", lambda _turn: None)
    monkeypatch.setattr(
        stop,
        "build_work_refs_metadata",
        lambda *_args, **_kwargs: {"pallium_work_refs": ["git-branch:feature/demo"]},
    )
    monkeypatch.setattr(stop, "resolve_container_ref", lambda _cwd, _session, *_flags: "git:example/repo")
    monkeypatch.setattr(stop, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(stop, "pallium_request", lambda _method, _path, body: calls.append(body))
    with pytest.raises(SystemExit):
        stop.main()
    assert len(calls) == 1
    assert calls[0][0]["thread_ref"] is None
    assert calls[0][0]["metadata"]["pallium_work_refs"] == [
        "git-branch:feature/demo"
    ]


@pytest.mark.parametrize(
    ("prompt_id", "expected_key"),
    [
        ("550e8400-e29b-41d4-a716-446655440000", "550e8400-e29b-41d4-a716-446655440000"),
        ("invalid", None),
        (None, None),
    ],
)
def test_claude_stop_attaches_only_a_valid_native_prompt_id(
    monkeypatch: pytest.MonkeyPatch, prompt_id: str | None, expected_key: str | None,
) -> None:
    stop = _load_claude_hook("stop", monkeypatch)
    calls: list[list[dict]] = []
    monkeypatch.setattr(stop, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "claude-session", "prompt_id": prompt_id,
        "transcript_path": "turn.jsonl",
        **({"last_assistant_message": "Current assistant response."} if expected_key else {}),
    })
    monkeypatch.setattr(stop, "start_hook_deadline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(stop, "read_turn", lambda _path: SimpleNamespace(
        assistant_text="A completed assistant response.", tool_calls=[], has_productive_action=False
    ))
    monkeypatch.setattr(stop, "relay_turn", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(stop, "register_claude_wake", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(stop, "build_work_trace_metadata", lambda _turn: None)
    monkeypatch.setattr(stop, "fetch_confirmed_work_refs", lambda *_args: ([], "complete"))
    monkeypatch.setattr(stop, "build_work_refs_metadata", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(stop, "work_ref_warning", lambda _metadata: "")
    monkeypatch.setattr(stop, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(stop, "derive_actor_ref", lambda *_args: "local")
    monkeypatch.setattr(stop, "pallium_request", lambda _method, _path, body: calls.append(body))

    with pytest.raises(SystemExit):
        stop.main()
    assert calls[0][0].get("source_turn_id") == expected_key
    assert calls[0][0]["source_id"].startswith("cc-")


def test_claude_keyed_stop_uses_current_payload_not_stale_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = _load_claude_hook("stop", monkeypatch)
    calls: list[list[dict]] = []
    prompt_id = "550e8400-e29b-41d4-a716-446655440000"
    monkeypatch.setattr(stop, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "claude-session", "prompt_id": prompt_id,
        "transcript_path": "turn.jsonl", "last_assistant_message": "Current answer for this prompt.",
    })
    monkeypatch.setattr(stop, "start_hook_deadline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(stop, "read_turn", lambda _path: SimpleNamespace(
        assistant_text="Stale answer from the prior prompt.", tool_calls=[{"tool": "Write"}], has_productive_action=True
    ))
    monkeypatch.setattr(stop, "relay_turn", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(stop, "register_claude_wake", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(stop, "build_work_trace_metadata", lambda _turn: {"files_modified": ["stale.txt"]})
    monkeypatch.setattr(stop, "fetch_confirmed_work_refs", lambda *_args: ([], "complete"))
    monkeypatch.setattr(stop, "build_work_refs_metadata", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(stop, "work_ref_warning", lambda _metadata: "")
    monkeypatch.setattr(stop, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(stop, "derive_actor_ref", lambda *_args: "local")
    monkeypatch.setattr(stop, "pallium_request", lambda _method, _path, body: calls.append(body))

    with pytest.raises(SystemExit):
        stop.main()
    item = calls[0][0]
    assert item["content"] == "Current answer for this prompt."
    assert item["source_turn_id"] == prompt_id
    assert "agent_work_trace_turn" not in item.get("metadata", {})


def test_claude_stop_without_current_message_keeps_transcript_unattributed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = _load_claude_hook("stop", monkeypatch)
    calls: list[list[dict]] = []
    monkeypatch.setattr(stop, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "claude-session",
        "prompt_id": "550e8400-e29b-41d4-a716-446655440000", "transcript_path": "turn.jsonl",
    })
    monkeypatch.setattr(stop, "start_hook_deadline", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(stop, "read_turn", lambda _path: SimpleNamespace(
        assistant_text="Stale answer from the prior prompt.", tool_calls=[], has_productive_action=False
    ))
    monkeypatch.setattr(stop, "relay_turn", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(stop, "register_claude_wake", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(stop, "build_work_trace_metadata", lambda _turn: None)
    monkeypatch.setattr(stop, "fetch_confirmed_work_refs", lambda *_args: ([], "complete"))
    monkeypatch.setattr(stop, "build_work_refs_metadata", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(stop, "work_ref_warning", lambda _metadata: "")
    monkeypatch.setattr(stop, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(stop, "derive_actor_ref", lambda *_args: "local")
    monkeypatch.setattr(stop, "pallium_request", lambda _method, _path, body: calls.append(body))

    with pytest.raises(SystemExit):
        stop.main()
    assert len(calls) == 1
    assert calls[0][0]["content"] == "Stale answer from the prior prompt."
    assert "source_turn_id" not in calls[0][0]


@pytest.mark.parametrize("failure", ("missing", "invalid_cwd", "close"))
def test_session_end_is_fail_safe(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, failure: str) -> None:
    session_end = _load_claude_hook("session_end", monkeypatch)
    monkeypatch.setattr(session_end, "read_hook_input", lambda: {} if failure == "missing" else {"session_id": "session", "cwd": "bad"})
    if failure == "invalid_cwd":
        monkeypatch.setattr(session_end, "resolve_container_ref", lambda *_args: (_ for _ in ()).throw(OSError("invalid cwd")))
    else:
        monkeypatch.setattr(session_end, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(session_end, "close_claude_wake", lambda *_args: (_ for _ in ()).throw(OSError("close failed")))

    session_end.main()
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""

def test_claude_setup_registers_session_end_once_and_uninstall_removes_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    monkeypatch.setattr(setup_claude_code, "_pallium_repo_root", lambda: tmp_path)
    monkeypatch.setattr(setup_claude_code, "_claude_settings_path", lambda: settings)
    monkeypatch.setattr(setup_claude_code, "_register_mcp", lambda *_: None)
    monkeypatch.setattr(setup_claude_code, "_unregister_mcp", lambda: None)
    monkeypatch.setattr(setup_claude_code, "_append_claude_md_block", lambda *_: None)
    monkeypatch.setattr(setup_claude_code, "_remove_claude_md_block", lambda: None)
    monkeypatch.setattr(setup_claude_code, "_install_skill", lambda: None)
    monkeypatch.setattr(setup_claude_code, "_remove_skill", lambda: None)
    monkeypatch.setattr(setup_claude_code, "_ensure_state_dir", lambda: None)
    monkeypatch.setattr(setup_claude_code, "_verify_service", lambda *_: True)
    monkeypatch.setattr(setup_claude_code, "_resolve_wake_binding", lambda *_args, **_kwargs: {"port": 19836, "relay_id": "a" * 64, "wake_dir": str(tmp_path / "wake")})
    monkeypatch.setattr(setup_claude_code, "hook_binding_path", lambda: tmp_path / "binding.json")
    assert setup_claude_code.install() == setup_claude_code.install() == 0
    registered = json.loads(settings.read_text(encoding="utf-8"))
    session_end = [
        hook["command"]
        for entry in registered["hooks"]["SessionEnd"]
        for hook in entry["hooks"]
        if hook["command"].endswith("session_end.py")
    ]
    assert len(session_end) == 1
    monkeypatch.setattr(setup_claude_code.Path, "home", lambda: tmp_path)
    assert setup_claude_code.uninstall() == 0
    assert "SessionEnd" not in json.loads(settings.read_text(encoding="utf-8")).get("hooks", {})


def test_posttool_hook_enabled_on_fresh_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(setup_claude_code, "_pallium_repo_root", lambda: tmp_path)
    monkeypatch.setenv("PALLIUM_POSTTOOL_TRIGGERS", "1")
    settings = {}

    setup_claude_code._register_hooks(settings)
    setup_claude_code._register_hooks(settings)

    managed = [
        hook
        for entry in settings["hooks"]["PostToolUse"]
        for hook in entry["hooks"]
        if hook["command"].endswith("post_tool_use.py")
    ]
    assert len(managed) == 1

def test_posttool_hook_is_opt_in_and_preserves_unrelated_entries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(setup_claude_code, "_pallium_repo_root", lambda: tmp_path)
    unrelated = {"matcher": "Bash", "hooks": [{"type": "command", "command": "other-tool"}]}
    malformed = "keep me"
    managed_command = setup_claude_code._hook_command("post_tool_use.py")
    mixed = {"matcher": "Bash", "hooks": [{"type": "command", "command": managed_command}, {"type": "command", "command": "other-in-same-entry"}]}
    settings = {"hooks": {"PostToolUse": [mixed, unrelated, malformed]}}
    monkeypatch.delenv("PALLIUM_POSTTOOL_TRIGGERS", raising=False)
    setup_claude_code._register_hooks(settings)
    assert settings["hooks"]["PostToolUse"][0]["hooks"] == [mixed["hooks"][1]]
    assert settings["hooks"]["PostToolUse"][1:] == [unrelated, malformed]
    monkeypatch.setenv("PALLIUM_POSTTOOL_TRIGGERS", "1")
    setup_claude_code._register_hooks(settings)
    setup_claude_code._register_hooks(settings)
    managed = [h for e in settings["hooks"]["PostToolUse"] if isinstance(e, dict) for h in e.get("hooks", []) if isinstance(h, dict) and "post_tool_use.py" in h.get("command", "")]
    assert len(managed) == 1
    monkeypatch.delenv("PALLIUM_POSTTOOL_TRIGGERS", raising=False)
    setup_claude_code._register_hooks(settings)
    assert settings["hooks"]["PostToolUse"][0]["hooks"] == [mixed["hooks"][1]]
    assert settings["hooks"]["PostToolUse"][1:] == [unrelated, malformed]


def test_user_prompt_timeout_reconciles_exact_managed_hooks_without_duplication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(setup_claude_code, "_pallium_repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        setup_claude_code, "_python_executable", lambda: r"C:\Pallium\python.exe"
    )
    command = setup_claude_code._hook_command("user_prompt_submit.py")
    first = {
        "type": "command",
        "command": command.replace("/", "\\"),
        "timeout": 8,
        "statusMessage": "keep",
    }
    duplicate = {"type": "command", "command": command, "timeout": 7}
    near_match = {"type": "command", "command": command + "-old", "timeout": 8}
    unrelated = {"type": "command", "command": "other-tool", "timeout": 99}
    malformed_entry = {"matcher": "", "hooks": "keep"}
    settings = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "matcher": "",
                    "label": "keep",
                    "hooks": [first, None, near_match, unrelated],
                },
                {"matcher": "", "hooks": [duplicate]},
                malformed_entry,
                "keep",
            ]
        }
    }

    setup_claude_code._register_hooks(settings)
    setup_claude_code._register_hooks(settings)

    entries = settings["hooks"]["UserPromptSubmit"]
    managed = [
        hook
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
        for hook in entry["hooks"]
        if isinstance(hook, dict)
        and isinstance(hook.get("command"), str)
        and hook["command"].replace("\\", "/") == command
    ]
    assert managed == [first, duplicate]
    assert [hook["timeout"] for hook in managed] == [12, 12]
    assert first["statusMessage"] == "keep"
    assert near_match["timeout"] == 8
    assert unrelated["timeout"] == 99
    assert entries[0]["label"] == "keep"
    assert entries[2:] == [malformed_entry, "keep"]


def test_stop_failure_hook_is_installed_and_restores_idle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A turn that ends on an API error gets no Stop; StopFailure must still mark the session idle."""
    import importlib.util
    import sys

    monkeypatch.setattr(setup_claude_code, "_pallium_repo_root", lambda: tmp_path)
    settings: dict = {}
    setup_claude_code._register_hooks(settings)
    setup_claude_code._register_hooks(settings)
    commands = [h["command"] for e in settings["hooks"]["StopFailure"] for h in e["hooks"]]
    assert len(commands) == 1 and commands[0].endswith("stop_failure.py")

    path = Path(__file__).resolve().parents[1] / "integrations" / "claude-code" / "hooks" / "stop_failure.py"
    spec = importlib.util.spec_from_file_location("claude_stop_failure_hook", path)
    hook = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(hook)
    finally:
        sys.path.pop(0)
    calls = []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"session_id": "s1", "cwd": str(tmp_path), "error": "invalid_request"})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda cwd, sid, *flags: ("container", cwd, sid, flags))
    monkeypatch.setattr(hook, "register_claude_wake", lambda *a, **k: calls.append((a, k)))
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0
    assert calls == [(("s1", ("container", str(tmp_path), "s1", (True, False))), {"idle": True})]
