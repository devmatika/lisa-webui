"""Mattermost: one company bot, each employee routed to their own profile.

Mirrors ``telegram.py``. Linking accepts either:
  * a Hermes pairing code (when the person DMs the bot and pairing is available), or
  * the Mattermost user id (from Account Settings → Security / profile URL).

``apply()`` makes the gateway match Postgres:
  * moves the company Mattermost bot onto the **default** profile (shared ingress), disables it
    on the old shared ``matika`` profile when present
  * ``gateway.profile_routes`` on the default profile: one ``user_id`` route per active link →
    that user's Hermes profile, then a catch-all → ``front-desk``
  * ``MATTERMOST_ALLOWED_USERS`` on the shared bot's ``.env`` = linked active users
  * graceful gateway restart when routes/allowlist change

Mattermost DMs use a channel id that is **not** the user id, so routes key on ``user_id`` only
(unlike Telegram where DM ``chat_id == user_id``).
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml
from sqlalchemy import select

from api.enterprise import identity_mapping, provisioner
from api.enterprise.directory import Actor, DirectoryError, audit
from api.enterprise.models import MattermostLink, User, utcnow

logger = logging.getLogger(__name__)
PLATFORM = "mattermost"
FRONT_DESK = "front-desk"
COMPANY_LEGACY_PROFILE = "matika"  # pre-enterprise shared bot home
_MM_ID_RE = re.compile(r"^[a-z0-9]{16,64}$", re.I)

PAIRING_STORES = (FRONT_DESK, "default", COMPANY_LEGACY_PROFILE)


def _store(profile: str):
    from gateway.pairing import PairingStore
    return PairingStore(profile=profile)


def _approve(code: str) -> dict | None:
    for profile in PAIRING_STORES:
        try:
            result = _store(profile).approve_code(PLATFORM, code)
        except Exception:
            logger.debug("Mattermost pairing store %s unavailable", profile, exc_info=True)
            continue
        if result:
            return result
    return None


def active_link(db, user_id: str) -> MattermostLink | None:
    return db.scalar(
        select(MattermostLink).where(MattermostLink.user_id == user_id, MattermostLink.revoked_at.is_(None))
    )


def _normalize_mm_id(raw: str) -> str:
    value = str(raw or "").strip()
    # Accept a pasted profile URL ending in the id.
    if "/" in value:
        value = value.rstrip("/").rsplit("/", 1)[-1]
    value = value.strip()
    if not _MM_ID_RE.match(value):
        raise DirectoryError(
            "That does not look like a Mattermost user id. Open Mattermost → Account Settings "
            "(or your profile URL) and paste the id, or enter the pairing code from the bot."
        )
    return value


def link(db, actor: Actor, user_id: str, code: str = "", mattermost_user_id: str = "") -> MattermostLink:
    """Link the signed-in Lisa user to a Mattermost account (pairing code or explicit user id)."""
    code = str(code or "").strip()
    mm_id = str(mattermost_user_id or "").strip()
    name = ""
    if code and not mm_id:
        result = _approve(code)
        if not result:
            raise DirectoryError(
                "This code is invalid, expired or already used. Write to the Mattermost bot again "
                "for a new one, or paste your Mattermost user id instead."
            )
        mm_id = str(result["user_id"])
        name = str(result.get("user_name") or "")
    elif mm_id:
        mm_id = _normalize_mm_id(mm_id)
    else:
        raise DirectoryError("Enter a pairing code or your Mattermost user id.")

    other = db.scalar(
        select(MattermostLink).where(
            MattermostLink.mattermost_user_id == mm_id, MattermostLink.revoked_at.is_(None)
        )
    )
    if other is not None and other.user_id != user_id:
        audit(db, actor, "mattermost.link_conflict", user_id, mattermost_user_id=mm_id)
        raise DirectoryError("This Mattermost account is already linked to another Lisa user.")
    if other is not None:
        return other
    current = active_link(db, user_id)
    if current is not None:
        current.revoked_at = utcnow()
        db.flush()
    row = MattermostLink(mattermost_user_id=mm_id, user_id=user_id, mattermost_name=name)
    db.add(row)
    db.flush()
    audit(db, actor, "mattermost.linked", user_id, mattermost_user_id=mm_id, mattermost_name=name)
    return row


def unlink(db, actor: Actor, user_id: str) -> bool:
    current = active_link(db, user_id)
    if current is None:
        return False
    current.revoked_at = utcnow()
    audit(db, actor, "mattermost.unlinked", user_id, mattermost_user_id=current.mattermost_user_id)
    return True


def _active_pairs(db) -> list[tuple[MattermostLink, User]]:
    rows = db.execute(
        select(MattermostLink, User)
        .join(User, User.id == MattermostLink.user_id)
        .where(
            MattermostLink.revoked_at.is_(None),
            User.status == "active",
            User.hermes_profile.is_not(None),
        )
        .order_by(MattermostLink.mattermost_user_id)
    )
    return [(lnk, user) for lnk, user in rows]


def desired_routes(pairs) -> list[dict]:
    # user_id only: Mattermost DM channel ids differ from user ids.
    routes = [
        {
            "name": f"lisa-mm-{lnk.mattermost_user_id}",
            "platform": PLATFORM,
            "user_id": lnk.mattermost_user_id,
            "profile": user.hermes_profile,
        }
        for lnk, user in pairs
    ]
    routes.append({"name": "lisa-mm-front-desk", "platform": PLATFORM, "profile": FRONT_DESK})
    return routes


def _write_routes(root: Path, routes: list[dict]) -> bool:
    path = root / "config.yaml"
    cfg = (yaml.safe_load(path.read_text()) if path.is_file() else None) or {}
    gw = cfg.setdefault("gateway", {})
    kept = [r for r in gw.get("profile_routes") or [] if r.get("platform") != PLATFORM]
    new = kept + routes
    if gw.get("profile_routes") == new and gw.get("multiplex_profiles") is True:
        return False
    gw["profile_routes"] = new
    gw["multiplex_profiles"] = True
    path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return True


def _env_get(path: Path, key: str) -> str | None:
    if not path.is_file():
        return None
    for line in path.read_text().splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip()
    return None


def _env_set(path: Path, key: str, value: str) -> bool:
    lines = path.read_text().splitlines() if path.is_file() else []
    kept = [ln for ln in lines if not ln.startswith(key + "=")]
    old = next((ln.split("=", 1)[1] for ln in lines if ln.startswith(key + "=")), None)
    if old == value:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(kept + [f"{key}={value}"]) + "\n")
    path.chmod(0o600)
    return True


def _write_allowlist(root: Path, ids: list[str]) -> bool:
    return _env_set(root / ".env", "MATTERMOST_ALLOWED_USERS", ",".join(ids))


def ensure_shared_bot(root: Path | None = None) -> dict:
    """Own the Mattermost bot on the default profile (Telegram-style shared ingress).

    Copies URL/token from the legacy company profile when the default home lacks them, enables
    ``platforms.mattermost`` on default, and disables it on the legacy profile so only one gateway
    process connects the bot.
    """
    root = root or provisioner.root_home()
    changed = {"env": False, "default_platform": False, "legacy_disabled": False}
    default_env = root / ".env"
    legacy_home = root / "profiles" / COMPANY_LEGACY_PROFILE
    legacy_env = legacy_home / ".env"

    for key in ("MATTERMOST_URL", "MATTERMOST_TOKEN"):
        if _env_get(default_env, key):
            continue
        legacy_val = _env_get(legacy_env, key)
        if legacy_val:
            if _env_set(default_env, key, legacy_val):
                changed["env"] = True

    # Ensure default platforms.mattermost.enabled
    cfg_path = root / "config.yaml"
    cfg = (yaml.safe_load(cfg_path.read_text()) if cfg_path.is_file() else None) or {}
    platforms = cfg.setdefault("platforms", {})
    mm = platforms.get("mattermost")
    if not isinstance(mm, dict):
        mm = {}
    if mm.get("enabled") is not True:
        mm["enabled"] = True
        platforms["mattermost"] = mm
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False))
        changed["default_platform"] = True

    # Disable on legacy company profile to avoid a second WebSocket for the same bot token.
    legacy_cfg_path = legacy_home / "config.yaml"
    if legacy_cfg_path.is_file():
        legacy_cfg = yaml.safe_load(legacy_cfg_path.read_text()) or {}
        legacy_plats = legacy_cfg.setdefault("platforms", {})
        legacy_mm = legacy_plats.get("mattermost")
        if isinstance(legacy_mm, dict) and legacy_mm.get("enabled") is not False:
            legacy_mm["enabled"] = False
            legacy_plats["mattermost"] = legacy_mm
            legacy_cfg_path.write_text(yaml.safe_dump(legacy_cfg, sort_keys=False))
            changed["legacy_disabled"] = True

    return changed


def _revoke_pairing_approvals() -> list[str]:
    revoked = []
    for profile in PAIRING_STORES:
        try:
            store = _store(profile)
            for row in store.list_approved(PLATFORM):
                store.revoke(PLATFORM, str(row.get("user_id")))
                revoked.append(str(row.get("user_id")))
        except Exception:
            logger.debug("Could not revoke Mattermost pairing approvals in %s", profile, exc_info=True)
    return revoked


def _mm_credentials(root: Path) -> tuple[str, str]:
    url = (_env_get(root / ".env", "MATTERMOST_URL") or "").rstrip("/")
    token = _env_get(root / ".env", "MATTERMOST_TOKEN") or ""
    if not url or not token:
        legacy = root / "profiles" / COMPANY_LEGACY_PROFILE / ".env"
        url = url or (_env_get(legacy, "MATTERMOST_URL") or "").rstrip("/")
        token = token or (_env_get(legacy, "MATTERMOST_TOKEN") or "")
    return url, token


def lookup_user_by_email(root: Path, email: str) -> dict | None:
    """Resolve a Mattermost user by email via the company bot token (no secrets logged)."""
    url, token = _mm_credentials(root)
    email = str(email or "").strip()
    if not url or not token or not email:
        return None
    req = urllib.request.Request(
        f"{url}/api/v4/users/email/{urllib.parse.quote(email)}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        logger.warning("Mattermost email lookup failed for %s: HTTP %s", email, exc.code)
        return None
    except Exception:
        logger.warning("Mattermost email lookup failed for %s", email, exc_info=True)
        return None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    return {
        "id": str(data["id"]),
        "username": str(data.get("username") or ""),
        "nickname": str(data.get("nickname") or ""),
    }


def seed_links_from_email(db, actor: Actor | None = None) -> list[str]:
    """Auto-link active Lisa users whose Mattermost email matches, when not already linked."""
    root = provisioner.root_home()
    ensure_shared_bot(root)
    linked: list[str] = []
    actor = actor or Actor(None)
    users = db.scalars(select(User).where(User.status == "active", User.hermes_profile.is_not(None))).all()
    for user in users:
        if active_link(db, user.id) is not None:
            continue
        info = lookup_user_by_email(root, user.email)
        if not info:
            continue
        try:
            link(db, actor, user.id, mattermost_user_id=info["id"])
            row = active_link(db, user.id)
            if row is not None and not row.mattermost_name:
                row.mattermost_name = info.get("username") or info.get("nickname") or ""
            linked.append(user.email)
        except DirectoryError:
            logger.info("Mattermost auto-link skipped for %s (conflict or invalid)", user.email)
    return linked


def apply(db) -> dict:
    """Make the gateway match Postgres. Safe to call after every change."""
    provisioner.ensure_front_desk()
    root = provisioner.root_home()
    bot_changed = ensure_shared_bot(root)
    pairs = _active_pairs(db)
    routes_changed = _write_routes(root, desired_routes(pairs))
    allow_changed = _write_allowlist(root, sorted(lnk.mattermost_user_id for lnk, _ in pairs))
    revoked = _revoke_pairing_approvals()
    identity_mapping.sync(db, root)
    changed = routes_changed or allow_changed or any(bot_changed.values())
    restarted = provisioner.restart_gateway() if changed else None
    return {
        "routes_changed": changed,
        "bot": bot_changed,
        "approvals_revoked": revoked,
        "restart": restarted,
    }
