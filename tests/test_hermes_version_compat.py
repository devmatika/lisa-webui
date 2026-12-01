"""The web app must work with the Hermes before and after 0.23.2 (which dropped tools.approval._pending)."""
import importlib.util
import sys
import threading
import types
from pathlib import Path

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
