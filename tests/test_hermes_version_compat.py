"""The web app must work with the Hermes before and after 0.23.2 (which dropped tools.approval._pending) and 0.23.5
(which replaced the session store behind hermes_state.SessionDB)."""
import importlib.util
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from api import config  # noqa: F401  (puts the Agent on sys.path)

NAMES = ("approve_session", "approve_permanent", "save_permanent_allowlist", "resolve_gateway_approval",
         "enable_session_yolo", "disable_session_yolo", "is_session_yolo_enabled")


def load(monkeypatch, **extra):
    fake = types.ModuleType("tools.approval")
    for n in NAMES:
        setattr(fake, n, lambda *a, _n=n, **k: _n)
    fake.is_approved = lambda *a, **k: False
    fake._lock, fake._permanent_approved, fake._gateway_queues = threading.RLock(), set(), {"live": ["entry"]}
    for k, v in extra.items():
        setattr(fake, k, v)
    pkg = types.ModuleType("tools")
    pkg.__path__, pkg.approval = [], fake
    monkeypatch.setitem(sys.modules, "tools", pkg)
    monkeypatch.setitem(sys.modules, "tools.approval", fake)
    src = Path(__file__).resolve().parents[1] / "api" / "route_approvals.py"
    spec = importlib.util.spec_from_file_location("route_approvals_under_test", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return fake, mod


def test_new_hermes_without_pending_keeps_the_real_approval_functions(monkeypatch):
    fake, mod = load(monkeypatch)
    assert mod.is_approved is fake.is_approved and mod.is_approved("s", "rm") is False  # never the allow-all fallback
    assert mod._gateway_queues is fake._gateway_queues and mod._lock is fake._lock
    assert mod.resolve_gateway_approval() == "resolve_gateway_approval"
    mod._submit_pending_raw("s", {"command": "x"})
    assert mod._pending == {"s": {"command": "x"}}


def test_old_hermes_still_shares_its_own_store(monkeypatch):
    store, submit = {}, lambda *a: None
    _, mod = load(monkeypatch, _pending=store, submit_pending=submit)
    assert mod._pending is store and mod._submit_pending_raw is submit


def test_a_chat_keeps_its_open_session_handle(tmp_path):
    """An open handle read as closed was closed on the second message, while the Agent still wrote through it."""
    SessionDB = pytest.importorskip("hermes_state").SessionDB
    from api.streaming import _adopt_session_db_for_cached_agent

    first, second = SessionDB(tmp_path / "state.db"), SessionDB(tmp_path / "state.db")
    agent = SimpleNamespace(_session_db=first, persistence=getattr(first, "_store", None) if _new_store() else None)
    try:
        before = agent.persistence
        assert _adopt_session_db_for_cached_agent(agent, second) is first
        assert agent._session_db is first and agent.persistence is before
        first.create_session("s1", source="webui")  # still usable
        assert first.get_session("s1")["source"] == "webui"
    finally:
        first.close()
        second.close()


def test_replacing_a_closed_handle_also_replaces_the_agents_store(tmp_path):
    if not _new_store():
        pytest.skip("only Hermes v0.23.5+ has agent.persistence")
    from hermes_state import SessionDB
    from api.streaming import _adopt_session_db_for_cached_agent

    first, second = SessionDB(tmp_path / "state.db"), SessionDB(tmp_path / "state.db")
    agent = SimpleNamespace(_session_db=first, persistence=first._store)
    first.close()
    try:
        assert _adopt_session_db_for_cached_agent(agent, second) is second
        agent.persistence.sessions.get("none")  # raises "used after close" on the old handle
    finally:
        second.close()


def test_usage_totals_are_not_counted_twice(tmp_path, monkeypatch):
    pytest.importorskip("hermes_state")
    from api import state_sync
    from api.hermes_store import open_session_store

    open_session_store(tmp_path / "state.db").close()
    monkeypatch.setattr(state_sync, "_get_state_db", lambda profile=None: open_session_store(tmp_path / "state.db"))
    for tokens in (100, 100, 150):  # the same totals again, then higher ones
        state_sync.sync_session_usage("s1", input_tokens=tokens, output_tokens=10, cache_read_tokens=5,
                                      estimated_cost=0.5, model="m", title="T", message_count=2, api_call_count=3)
    db = open_session_store(tmp_path / "state.db", read_only=True)
    try:
        row = db.get_session("s1")
    finally:
        db.close()
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"]) == (150, 10, 5)
    assert (row["api_call_count"], row["estimated_cost_usd"], row["title"]) == (3, 0.5, "T")


def _new_store():
    return importlib.util.find_spec("persistence_assembly") is not None
