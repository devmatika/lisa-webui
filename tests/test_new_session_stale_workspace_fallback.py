"""A stale/legacy session workspace outside the user's Lisa root must not block "+" (new chat).

Regression: a pre-scoping Telegram session stored workspace '/workspace'. Clicking "+"
inherited it, _resolve_new_session_workspace re-validated it, the enterprise confinement
raised "Workspaces must be inside your own Lisa workspace", and POST /api/session/new 400ed
— so no new chat could be created. The new-session path must fall back to the user's own
root instead; self-hosted (no enterprise root) keeps the strict error.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from api import routes
from api import workspace as ws

ROOT = Path("/opt/data/profiles/u-test/workspace")


def _fake_rtw(value, profile=None):
    if value in (None, ""):
        return ROOT  # resolve_trusted_workspace(None) returns the enterprise root
    raise ValueError("Workspaces must be inside your own Lisa workspace")


def test_stale_out_of_root_workspace_falls_back_to_own_root(monkeypatch):
    monkeypatch.setattr(routes, "resolve_trusted_workspace", _fake_rtw)
    monkeypatch.setattr(ws, "_enterprise_workspace_root", lambda: ROOT)
    out = routes._resolve_new_session_workspace({"workspace": "/workspace"}, None, profile="u-test")
    assert out == str(ROOT)


def test_self_hosted_without_enterprise_root_still_raises(monkeypatch):
    monkeypatch.setattr(routes, "resolve_trusted_workspace", _fake_rtw)
    monkeypatch.setattr(ws, "_enterprise_workspace_root", lambda: None)
    with pytest.raises(ValueError):
        routes._resolve_new_session_workspace({"workspace": "/workspace"}, None, profile=None)
