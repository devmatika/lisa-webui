"""Service versions for admins (api.enterprise.versions): our own parts, plus the containers a server script writes down."""
import json
from pathlib import Path

from api.enterprise import versions as v
from api.enterprise.routes import ROUTES


def rows(tmp_path, **kw):
    args = {"webui": "1.0.1+x", "agent": "v0.23.1", "gateway": "0.23.1", "database": "16.4", "plugins": tmp_path / "plugins", "now": 1000.0}
    return {r["name"]: r for r in v.service_versions(tmp_path, **{**args, **kw})}


def containers(tmp_path, at=1000.0, items=({"name": "onyx-api_server-1", "version": "v4.9.0", "problem": False},)):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config/service-versions.json").write_text(json.dumps({"at": at, "containers": list(items)}))


def test_only_admins_who_may_read_the_audit_log_see_versions():
    assert ROUTES[("GET", "/api/enterprise/ops")][1] == "org.audit.read"
    assert not [k for k in ROUTES if "version" in k[1]]  # no second, less protected way in


def test_own_parts_and_containers_are_listed_one_by_one(tmp_path):
    containers(tmp_path)
    r = rows(tmp_path)
    assert (r["Lisa web app"]["version"], r["Hermes (running)"]["version"], r["Lisa database (Postgres)"]["version"]) == ("1.0.1+x", "0.23.1", "16.4")
    assert r["onyx-api_server-1"]["version"] == "v4.9.0" and not any(x["warn"] for x in r.values())


def test_warns_when_hermes_and_the_web_app_use_different_versions_or_hermes_is_down(tmp_path):
    assert rows(tmp_path, agent="v0.23.5-2-gabc", gateway="0.23.1")["Hermes code in the web app"]["warn"]
    assert not rows(tmp_path, agent="v0.23.1+matika.24", gateway="0.23.1")["Hermes code in the web app"]["warn"]
    assert rows(tmp_path, gateway=None)["Hermes (running)"]["warn"]


def test_warns_when_profiles_use_different_email_scripts(tmp_path):
    for name, text in (("a", "one"), ("b", "one")):
        d = tmp_path / "profiles" / name / "scripts"
        d.mkdir(parents=True)
        (d / "email_drafts.py").write_text(text)
    r = rows(tmp_path)["Email assistant script"]
    assert r["note"] == "Profiles: a, b" and not r["warn"]
    (tmp_path / "profiles/b/scripts/email_drafts.py").write_text("two")
    assert rows(tmp_path)["Email assistant script"]["warn"]


def test_missing_broken_old_or_stopped_is_said_and_never_an_error(tmp_path):
    assert "Not set up" in rows(tmp_path)["Other services"]["note"]
    containers(tmp_path, at=1.0, items=[{"name": "redis", "version": "7.4", "problem": True, "note": "unhealthy"},
                                       {"name": "old", "version": "1", "note": "not running"}])
    r = rows(tmp_path, now=99999.0)
    assert "old" in r["Other services"]["note"] and r["redis"]["warn"] and not r["old"]["warn"]
    (tmp_path / "config/service-versions.json").write_text("[broken")
    assert rows(tmp_path)["Other services"]["warn"]


def test_commit_is_read_from_the_checkout_files(tmp_path):
    g = tmp_path / ".git"
    (g / "refs/heads/feature").mkdir(parents=True)
    (g / "HEAD").write_text("ref: refs/heads/feature/x\n")
    (g / "refs/heads/feature/x").write_text("91846520aaaa\n")
    assert v.git_commit(tmp_path) == "91846520"
    (g / "refs/heads/feature/x").unlink()
    (g / "packed-refs").write_text("# pack-refs\nabcdef1234567 refs/heads/feature/x\n")
    assert v.git_commit(tmp_path) == "abcdef12"
    assert v.git_commit(Path("/nonexistent")) is None


def test_the_real_status_handler_includes_versions_with_and_without_hermes(tmp_path, monkeypatch):
    """Runs the real handler: a mistake in it (e.g. a missing import) must not take the whole status page down."""
    import contextlib
    import io
    import urllib.request

    import pytest
    pytest.importorskip("sqlalchemy")
    from api import helpers
    from api.enterprise import db as edb, routes
    from api.enterprise.models import Base

    monkeypatch.setenv("LISA_ENTERPRISE", "1")
    monkeypatch.setenv("LISA_DATABASE_URL", f"sqlite:///{tmp_path / 'lisa.db'}")
    edb.reset_for_tests()
    Base.metadata.create_all(edb.engine())
    answers = []
    monkeypatch.setattr(helpers, "j", lambda handler, data, *a, **k: answers.append(data) or True)

    @contextlib.contextmanager
    def healthy(url, timeout=None):
        body = io.BytesIO(b'{"status": "ok", "version": "0.23.1"}')
        body.status = 200
        yield body

    def down(url, timeout=None):
        raise OSError("refused")
    try:
        for opener, gateway, version in ((healthy, "ok", "0.23.1"), (down, "down (OSError)", "unknown")):
            monkeypatch.setattr(urllib.request, "urlopen", opener)
            assert routes._ops(object(), {})
            out = answers.pop()
            assert out["gateway"] == gateway and out["users"] == {"active": 0, "disabled": 0}
            assert {r["name"]: r["version"] for r in out["versions"]}["Hermes (running)"] == version
        monkeypatch.setattr("api.enterprise.versions.service_versions", lambda *a, **k: 1 / 0)
        assert routes._ops(object(), {}) and answers.pop()["versions"] == []  # versions broke: the status still works
    finally:
        edb.reset_for_tests()
