"""Lisa Enterprise Mattermost linking: pairing/user id -> verified MM id -> the user's own profile."""
from __future__ import annotations

import json
import os

import pytest
import yaml

pytest.importorskip("sqlalchemy")
pytest.importorskip("argon2")


class FakePairing:
    """Stands in for gateway.pairing.PairingStore."""

    def __init__(self):
        self.codes, self.approved, self.revoked = {}, {}, []

    def approve_code(self, platform, code):
        mm = self.codes.pop(code, None)
        if mm is None:
            return None
        self.approved[mm] = {"user_id": mm, "user_name": f"mm{mm[:6]}"}
        return {"user_id": mm, "user_name": f"mm{mm[:6]}"}

    def list_approved(self, platform=None):
        return list(self.approved.values())

    def revoke(self, platform, user_id):
        self.revoked.append(user_id)
        return self.approved.pop(user_id, None) is not None


@pytest.fixture()
def mm(tmp_path, monkeypatch, request):
    from api.enterprise import db as edb
    from api.enterprise import directory, mattermost, provisioner
    from api.enterprise.models import Base, User

    url = os.environ.get("LISA_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'lisa.db'}"
    if url.startswith("postgresql"):
        request.getfixturevalue("allow_outbound_network")
    monkeypatch.setenv("LISA_ENTERPRISE", "1")
    monkeypatch.setenv("LISA_DATABASE_URL", url)
    monkeypatch.setenv("LISA_KNOWLEDGE_DIR", str(tmp_path / "knowledge"))
    edb.reset_for_tests()
    if url.startswith("postgresql"):
        with edb.engine().begin() as conn:
            Base.metadata.drop_all(conn)
            conn.exec_driver_sql("DROP TABLE IF EXISTS alembic_version")
    edb.migrate()
    root = tmp_path / ".hermes"
    root.mkdir()
    (root / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": "m"},
        "gateway": {"profile_routes": [
            {"name": "discord-team", "platform": "discord", "guild_id": "1", "profile": "team"}]},
        "platforms": {"mattermost": {"enabled": False}},
    }))
    (root / ".env").write_text("MATTERMOST_URL=https://mm.example\nMATTERMOST_TOKEN=bot-token\n")
    legacy = root / "profiles" / "matika"
    legacy.mkdir(parents=True)
    (legacy / "config.yaml").write_text(yaml.safe_dump({
        "platforms": {"mattermost": {"enabled": True}}}))
    (legacy / ".env").write_text("MATTERMOST_URL=https://mm.example\nMATTERMOST_TOKEN=bot-token\n")

    pairing, restarts = FakePairing(), []
    monkeypatch.setattr(mattermost, "_store", lambda profile: pairing)
    monkeypatch.setattr(provisioner, "root_home", lambda: root)
    monkeypatch.setattr(provisioner, "ensure_front_desk", lambda: None)
    monkeypatch.setattr(provisioner, "restart_gateway", lambda: restarts.append(1) or {"pausing": True})
    with edb.session() as db:
        directory.seed(db)
        admin = directory.first_run_setup(
            db, org_name="KSP", email="boss@ksp.example", password="boss password 1",
            display_name="Boss")
        anna = directory.create_user(
            db, directory.Actor(admin.id), email="anna@ksp.example", display_name="Anna",
            role_keys=["staff"])
        ben = directory.create_user(
            db, directory.Actor(admin.id), email="ben@ksp.example", display_name="Ben",
            role_keys=["staff"])
        db.get(User, anna.id).hermes_profile = "u-anna"
        db.get(User, ben.id).hermes_profile = "u-ben"
        ids = {"admin": admin.id, "anna": anna.id, "ben": ben.id}
    yield edb, mattermost, pairing, root, ids, restarts
    edb.reset_for_tests()


def _routes(root):
    return yaml.safe_load((root / "config.yaml").read_text())["gateway"]["profile_routes"]


def test_code_links_and_routes_user_id_only_to_their_profile(mm):
    edb, mattermost, pairing, root, ids, restarts = mm
    from api.enterprise.directory import Actor
    mm_id = "3uo8dkh1p7g1mfk49ear5fzs5c"
    pairing.codes["ABCD2345"] = mm_id
    with edb.session() as db:
        mattermost.link(db, Actor(ids["anna"]), ids["anna"], code="ABCD2345")
    with edb.session() as db:
        result = mattermost.apply(db)
    routes = _routes(root)
    assert {
        "name": f"lisa-mm-{mm_id}",
        "platform": "mattermost",
        "user_id": mm_id,
        "profile": "u-anna",
    } in routes
    assert "chat_id" not in next(r for r in routes if r.get("user_id") == mm_id)
    assert routes[-1] == {"name": "lisa-mm-front-desk", "platform": "mattermost", "profile": "front-desk"}
    assert any(r["platform"] == "discord" for r in routes)
    assert result["routes_changed"] and restarts == [1]
    assert f"MATTERMOST_ALLOWED_USERS={mm_id}\n" in (root / ".env").read_text()
    assert pairing.approved == {}
    cfg = yaml.safe_load((root / "config.yaml").read_text())
    assert cfg["platforms"]["mattermost"]["enabled"] is True
    legacy = yaml.safe_load((root / "profiles" / "matika" / "config.yaml").read_text())
    assert legacy["platforms"]["mattermost"]["enabled"] is False


def test_paste_user_id_links_without_pairing(mm):
    edb, mattermost, pairing, root, ids, restarts = mm
    from api.enterprise.directory import Actor
    mm_id = "8fk2jd9s0a7bncm1xqw4tp6r3e"
    with edb.session() as db:
        mattermost.link(db, Actor(ids["anna"]), ids["anna"], mattermost_user_id=mm_id)
    with edb.session() as db:
        mattermost.apply(db)
    assert any(r.get("user_id") == mm_id and r.get("profile") == "u-anna" for r in _routes(root))


def test_url_tail_is_accepted_as_user_id(mm):
    edb, mattermost, pairing, root, ids, restarts = mm
    from api.enterprise.directory import Actor
    mm_id = "8fk2jd9s0a7bncm1xqw4tp6r3e"
    with edb.session() as db:
        mattermost.link(
            db, Actor(ids["anna"]), ids["anna"],
            mattermost_user_id=f"https://mm.example/matika/messages/@anna/{mm_id}",
        )
    with edb.session() as db:
        row = mattermost.active_link(db, ids["anna"])
    assert row.mattermost_user_id == mm_id


def test_a_mattermost_account_cannot_be_linked_to_two_users(mm):
    edb, mattermost, pairing, root, ids, restarts = mm
    from api.enterprise.directory import Actor, DirectoryError
    mm_id = "3uo8dkh1p7g1mfk49ear5fzs5c"
    pairing.codes.update({"ANNA2345": mm_id, "AGAIN234": mm_id})
    with edb.session() as db:
        mattermost.link(db, Actor(ids["anna"]), ids["anna"], code="ANNA2345")
    with pytest.raises(DirectoryError):
        with edb.session() as db:
            mattermost.link(db, Actor(ids["ben"]), ids["ben"], code="AGAIN234")
    with edb.session() as db:
        mattermost.apply(db)
    assert [r["profile"] for r in _routes(root) if r.get("user_id") == mm_id] == ["u-anna"]


def test_unlink_and_disable_remove_route(mm):
    edb, mattermost, pairing, root, ids, restarts = mm
    from api.enterprise import directory
    from api.enterprise.directory import Actor
    a, b = "3uo8dkh1p7g1mfk49ear5fzs5c", "8fk2jd9s0a7bncm1xqw4tp6r3e"
    pairing.codes.update({"ANNA2345": a, "BENB2345": b})
    with edb.session() as db:
        mattermost.link(db, Actor(ids["anna"]), ids["anna"], code="ANNA2345")
        mattermost.link(db, Actor(ids["ben"]), ids["ben"], code="BENB2345")
    with edb.session() as db:
        mattermost.unlink(db, Actor(ids["anna"]), ids["anna"])
        directory.set_status(db, Actor(ids["admin"]), ids["ben"], "disabled")
    with edb.session() as db:
        mattermost.apply(db)
    assert not any(r.get("user_id") in (a, b) for r in _routes(root))
    assert "MATTERMOST_ALLOWED_USERS=\n" in (root / ".env").read_text()


def test_identity_mapping_includes_mattermost(mm):
    edb, mattermost, pairing, root, ids, restarts = mm
    from api.enterprise.directory import Actor
    mm_id = "3uo8dkh1p7g1mfk49ear5fzs5c"
    pairing.codes["ANNA2345"] = mm_id
    with edb.session() as db:
        mattermost.link(db, Actor(ids["anna"]), ids["anna"], code="ANNA2345")
    with edb.session() as db:
        mattermost.apply(db)
    people = json.loads((root / "config" / "identity-mapping.json").read_text())["people"]
    anna = next(p for p in people if p["email"] == "anna@ksp.example")
    assert anna["mattermost"] == {"user_id": mm_id} and anna["person_id"] == ids["anna"]
    assert "mattermost" not in next(p for p in people if p["email"] == "ben@ksp.example")
