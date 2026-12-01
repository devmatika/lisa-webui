"""Which version of every service runs here (admins only, shown with the operational status).

The web app reads its own parts itself. Containers (Onyx, Postgres, Redis ...) come from a small file that a script on
the server writes (customer-kit/scripts/service_versions.py): the web app never gets access to Docker, which would
mean control over the whole server.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import time
from pathlib import Path

STALE_S = 3600  # the server script runs every 15 minutes


def _row(name: str, version: object, note: str = "", warn: bool = False) -> dict:
    return {"name": name, "version": str(version or "unknown"), "note": note, "warn": warn}


def git_commit(repo: Path) -> str | None:
    """The short commit of a checkout, read from its files (no git command: the folder belongs to another user)."""
    try:
        head = (repo / ".git" / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head[:8] or None
        ref = head[5:]
        if (repo / ".git" / ref).is_file():
            return (repo / ".git" / ref).read_text().strip()[:8]
        for line in (repo / ".git" / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line[:8]
    except OSError:
        pass
    return None


def _number(version: object) -> str:
    m = re.search(r"\d+\.\d+\.\d+", str(version or ""))
    return m.group(0) if m else ""


def _hermes(running: object, in_webui: object) -> list[dict]:
    a, b = _number(running), _number(in_webui)
    differ = bool(a and b and a != b)
    return [_row("Hermes (running)", running, "" if running else "Hermes does not answer", not running),
            _row("Hermes code in the web app", in_webui, "Different from the running Hermes: restart both together"
                 if differ else "", differ)]


def _email_scripts(root: Path) -> list[dict]:
    found: dict[str, list[tuple[str, float]]] = {}
    for f in sorted((root / "profiles").glob("*/scripts/email_drafts.py")):
        try:
            found.setdefault(hashlib.md5(f.read_bytes()).hexdigest()[:8], []).append((f.parts[-3], f.stat().st_mtime))
        except OSError:
            continue
    rows = []
    for digest, users in sorted(found.items(), key=lambda kv: -max(t for _, t in kv[1])):
        day = time.strftime("%d.%m.%Y", time.localtime(max(t for _, t in users)))
        rows.append(_row("Email assistant script", f"{digest} ({day})", "Profiles: " + ", ".join(u for u, _ in users)
                         + (". Profiles use different versions" if len(found) > 1 else ""), len(found) > 1))
    return rows


def _containers(root: Path, now: float) -> list[dict]:
    try:
        data = json.loads((root / "config" / "service-versions.json").read_text())
        at, items = float(data["at"]), [c for c in data["containers"] if isinstance(c, dict) and c.get("name")]
    except (OSError, ValueError, KeyError, TypeError):
        return [_row("Other services", "", "Not set up on this server yet (service_versions.py)", True)]
    rows = [_row(str(c["name"]), c.get("version"), str(c.get("note") or ""), not c.get("running", True)) for c in items]
    if now - at > STALE_S:
        rows.insert(0, _row("Other services", time.strftime("%d.%m. %H:%M", time.localtime(at)),
                            "This list is old: check service_versions.py on the server", True))
    return rows


def service_versions(root: Path, *, webui: object, agent: object, gateway: object, database: object,
                     plugins: Path | None = None, now: float | None = None) -> list[dict]:
    plugins = plugins or Path(os.environ.get("LISA_PLUGIN_SOURCE", "/opt/lisa/plugins"))
    return [_row("Lisa web app", webui), *_hermes(gateway, agent),
            _row("Lisa plugins", git_commit(plugins)), *_email_scripts(root),
            _row("Lisa database (Postgres)", database), _row("Python (web app)", platform.python_version()),
            *_containers(root, time.time() if now is None else now)]
