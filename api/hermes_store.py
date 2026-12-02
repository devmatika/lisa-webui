"""The Hermes session store for Hermes before and after v0.23.5.

v0.23.5 moved session storage behind ``persistence_assembly``. Its ``hermes_state.SessionDB`` is a stand-in (until
v0.27) without several methods the WebUI needs. ``open_session_store`` returns the old ``SessionDB`` where that is
still the real store, else an object with the same method names on the official storage interface.
"""
from __future__ import annotations

from pathlib import Path


def open_session_store(db_path, read_only: bool = False):
    """Open the store whose ``state.db`` is *db_path*. Raises ImportError without Hermes; the caller closes it."""
    try:
        import persistence_assembly
    except ImportError:
        from hermes_state import SessionDB

        return SessionDB(db_path, read_only=True) if read_only else SessionDB(db_path)
    return _Store(persistence_assembly, Path(db_path), read_only)


def session_db_is_open(session_db) -> bool:
    """Whether an Agent's session handle is still usable: the old SessionDB sets ``_conn`` to None on close; the
    stand-in has no ``_conn`` and sets ``_closed``."""
    if session_db is None:
        return False
    if hasattr(session_db, "_conn"):
        return session_db._conn is not None
    return getattr(session_db, "_closed", True) is False


def attach_session_db(agent, session_db) -> None:
    """Give a cached Agent another session handle. Since v0.23.5 the Agent writes through ``agent.persistence``, which
    it borrowed from the previous SessionDB: left alone, it would keep writing to a closed store."""
    agent._session_db = session_db
    if getattr(agent, "persistence", None) is None:
        return
    try:
        from agent.agent_init_session import stand_in_interface
    except ImportError:
        return
    agent.persistence = stand_in_interface(session_db)


class _Store:
    def __init__(self, assembly, path: Path, read_only: bool):
        self._handle = (assembly.open_persistence_reader(path) if read_only
                        else assembly.open_persistence(assembly.profile_scope(home=path.parent), eager=True))
        self._store = self._handle.__enter__()

    def close(self) -> None:
        self._handle.__exit__(None, None, None)

    def get_session(self, session_id):
        record = self._store.sessions.get(session_id)
        return record.as_session_row() if record is not None else None

    def get_compression_tip(self, session_id):
        return self._store.lineage.tip(session_id)

    def ensure_session(self, session_id, source="unknown", model=None):
        from persistence.conversation.sessions import NewSession

        return self._store.sessions.create(NewSession(session_id=session_id, source=source, model=model))

    def update_session_cwd(self, session_id, cwd, **git):
        return self._store.sessions.update_cwd(session_id, cwd, **git)

    def set_session_title(self, session_id, title):
        return self._store.sessions.set_title(session_id, title)

    def set_auto_title(self, session_id, title, *, source):
        from persistence.conversation.sessions import TitleSource

        return self._store.sessions.set_auto_title(session_id, title, source=TitleSource(source))

    def get_next_title_in_lineage(self, title):
        return self._store.sessions.next_title_in_lineage(title)

    def raise_usage_totals(self, session_id, *, model=None, estimated_cost_usd=None, api_call_count=None, **tokens):
        """Raise the row's totals to at least these: the interface only adds, and the Agent adds its own calls, so
        only what is missing is added (nothing is counted twice, and a total is never lowered)."""
        from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta

        if not self._store.usage.flush_usage():
            return  # the Agent's own calls are not all in the row yet: the next turn's sync catches up
        row = self._store.sessions.get(session_id)
        if row is None:
            return
        missing = {k: max(0, (v or 0) - getattr(row, k)) for k, v in tokens.items()}
        calls = max(0, (api_call_count or 0) - row.api_call_count)
        cost = max(0.0, (estimated_cost_usd or 0.0) - (row.estimated_cost_usd or 0.0))
        if any(missing.values()) or calls or cost:
            self._store.usage.queue_usage(session_id, UsageDelta(
                tokens=TokenCounts(**missing), api_call_count=calls, estimated_cost_usd=cost or None,
                route=BillingRoute(model=model) if model else None, source=row.source))
            self._store.usage.flush_usage()
