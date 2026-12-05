"""One private Hermes profile per user, built from the user's role templates.

The profile is created empty (never cloned from the operator's profile, which would copy its
credentials and memory), then Lisa writes:
  config.yaml  the default profile's model settings, the role's toolsets for every surface the
               user can reach (WebUI chat = ``cli``, Telegram, API), and the media isolation policy
               proven in Phase 0 (``gateway.profile_isolation`` etc.)
  .env         only the model-provider keys from the default profile (no Google / ClickUp / mail
               credentials: those are per user or per grant) and a fresh per-profile API key
  lisa-owner.json  which Lisa user owns this profile, for audits
  lisa-allowlist.json + plugins/org-authz  the execution-time second line of defence: tools outside
               the role's toolsets are blocked even if they reach the agent some other way
Revocation parks the profile (``gateway.parked``) and asks the running gateway to rescan, which
stops serving it at once; re-enabling removes the marker and rescans again.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

SURFACES = ("cli", "telegram", "mattermost", "api_server")
# Bump when what a profile gets changes (new tools, settings): on the next start Lisa rebuilds every
# assistant once, so an upgrade needs no "Apply" in the setup wizard. 2 = mail tools;
# 3 = Staff/Manager/Admin default Google + Outlook plugins after grant release;
# 4 = companion approval plugins + copy approvals/persona from the organisation template.
# 5 = seed SOUL/MEMORY/skills from the company profile (LISA_COMPANY_PROFILE, default matika).
# 6 = Google Calendar/Docs/Sheets create capabilities with integration.google (Drive upload still drive_write).
# 7 = Mattermost surface (per-user profile_routes like Telegram).
PROFILE_LAYOUT = 7
FRONT_DESK = "front-desk"
PLUGIN_SOURCE = Path("/opt/lisa/plugins")  # mounted read-only by the Lisa stack
REQUIRED_PLUGINS = ("org-authz",)
# Shared company know-how (ClickUp playbooks, meetings, …). Mailbox-specific skills stay off.
COMPANY_SKILL_DIRS = (
    "clickup-task-management", "meeting-memory", "note-taking", "productivity", "research",
    "lead-enrichment", "media", "web", "devops", "software-development", "autonomous-ai-agents",
    "creative", "social-media", "apple",
)
# Write-gate companions installed whenever the matching integration is granted.
APPROVAL_COMPANIONS = {
    "integration.google": ("business-action-approval",),
    "integration.outlook": ("business-action-approval",),
    "integration.email": ("business-action-approval",),
    "integration.clickup": ("clickup-approval",),
}
ALL_APPROVAL_PLUGINS = frozenset({"business-action-approval", "clickup-approval"})
# Role toolsets that are provided by Lisa plugins rather than Hermes core.
PLUGIN_TOOLSETS = {"knowledge": "lisa_knowledge"}
# Runtime paths inside the Hermes gateway container. Shared Google client libs are the
# company profile's .gws-venv, bind-mounted at /opt/lisa/gws-venv on the gateway.
GOOGLE_SCRIPT = "/opt/hermes/skills/productivity/google-workspace/scripts/google_api.py"
GOOGLE_PYTHON = "/opt/lisa/gws-venv/bin/python"
# Company .env keys every assistant should inherit for shared skills (YouTube transcripts, research).
SHARED_SKILL_ENV = (
    "SUPADATA_API_KEY",  # YouTube / video transcripts
    "SCRAPECREATORS_API_KEY",
    "REDDIT_CLIENT_ID",
    "REDDIT_CLIENT_SECRET",
    "BRAVE_API_KEY",
    "EXA_API_KEY",
    "TAVILY_API_KEY",
    "FIRECRAWL_API_KEY",
)
# Mailbox settings a profile keeps when it is rebuilt: the customer installs, and the e-mail page (its PASS_ENV).
MAILBOX_ENV_PREFIXES = ("MATIKA_MAIL_", "PROFAX_MAIL_", "EMAIL_ASSISTANT_IMAP_PASSWORD")
# Integration permission -> plugin, its toolset, the secrets it may receive, per-user settings.
# A user only ever gets an integration's credentials when one of their roles grants it.
INTEGRATIONS = {
    "integration.google": {"plugin": "google-workspace-tools", "toolset": "google_workspace_tools",
                           "env": (), "user_files": ("google_token.json",), "user_env": (),
                           # shared Google libraries on the company profile; the token is the user's
                           "settings": lambda email: {"python_path": GOOGLE_PYTHON,
                                                      "script_path": GOOGLE_SCRIPT, "account_label": email}},
    # the company account (setup wizard) finds each user's own tasks by e-mail; a personal token wins
    "integration.clickup": {"plugin": "clickup-personal", "toolset": "clickup_personal",
                            "env": ("CLICKUP_COMPANY_TOKEN",), "user_files": (), "user_env": ("CLICKUP_API_TOKEN",),
                            "settings": lambda email: {"account_email": email}},
    "integration.outlook": {"plugin": "microsoft-outlook-tools", "toolset": "microsoft_outlook_tools",
                            "env": ("MS_GRAPH_TENANT_ID", "MS_GRAPH_CLIENT_ID", "MS_GRAPH_CLIENT_SECRET",
                                    "MS_GRAPH_AUTH_MODE"), "user_files": (), "user_env": (),
                            # app-level Graph access can read any mailbox: pin it to the user's own
                            "settings": lambda email: {"account_address": email}},
    # several mailboxes per person; the tools ask the WebUI, which holds the secrets and checks access
    "integration.email": {"plugin": "org-authz", "toolset": "lisa_mail", "env": (), "user_files": (),
                          "user_env": (), "settings": None},
}
MEDIA_POLICY = {"profile_isolation": True, "strict": True, "trust_recent_files": False}
COPIED_CONFIG_KEYS = ("model", "providers", "custom_providers", "fallback_providers", "auxiliary",
                      "timezone", "approvals", "stt", "tts", "voice", "provider_routing", "memory")


def companion_plugins(integrations: list[str]) -> list[str]:
    out: list[str] = []
    for key in integrations:
        out.extend(APPROVAL_COMPANIONS.get(key, ()))
    return list(dict.fromkeys(out))
# The setup wizard stores the Microsoft app and the company ClickUp token under these names; the
# Outlook plugin reads MS_GRAPH_*, and CLICKUP_API_KEY in a user's profile would read as their own.
ENV_ALIASES = {"MICROSOFT_TENANT_ID": "MS_GRAPH_TENANT_ID", "MICROSOFT_CLIENT_ID": "MS_GRAPH_CLIENT_ID",
               "MICROSOFT_CLIENT_SECRET": "MS_GRAPH_CLIENT_SECRET", "CLICKUP_API_KEY": "CLICKUP_COMPANY_TOKEN"}
PROVIDER_KEY = re.compile(r"^(OPENROUTER|OPENAI|ANTHROPIC|GOOGLE|GEMINI|DEEPSEEK|MISTRAL|GROQ|XAI|TOGETHER|"
                          r"FIREWORKS|AZURE_OPENAI|NOUS|CEREBRAS|XIAOMI|GLM|NVIDIA|OLLAMA|LM)_API_KEY$|^OPENAI_BASE_URL$")


def profile_name_for(user_id: str) -> str:
    return f"u-{user_id[:12]}"


def root_home() -> Path:
    from api.profiles import get_hermes_home_for_profile
    return Path(get_hermes_home_for_profile("default"))


def _home(name: str) -> Path:
    return root_home() / "profiles" / name


def _read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]  # as dotenv reads it: a quoted Microsoft secret failed the login
                out[key.strip()] = value
    return out


def gateway_url() -> str:
    """Where the Hermes gateway's API listens inside the stack (deployment wiring, not behaviour)."""
    import os
    return os.environ.get("LISA_GATEWAY_URL", "http://hermes:8642").rstrip("/")


def webui_internal_url() -> str:
    """Where the gateway's knowledge tools reach this WebUI inside the stack (deployment wiring)."""
    import os
    return os.environ.get("LISA_WEBUI_INTERNAL_URL", "http://webui:8787").rstrip("/")


def assert_own_gateway_route(profile_name: str | None, url: str) -> None:
    """A Lisa user profile's turns must run on its own ``/p/<profile>`` route. Anything else (a
    launcher-exported shared URL outranks profile config upstream) would run the employee's chat in
    another profile, so the turn fails instead."""
    name = str(profile_name or "").strip()
    if name and (_home(name) / "lisa-owner.json").exists() and not url.rstrip("/").endswith(f"/p/{name}"):
        raise RuntimeError(f"Refusing to run profile {name!r} on {url!r}: not its own gateway route")


def ensure_root_gateway_url() -> None:
    """The default profile's (shared) gateway URL lives in its config.yaml, never in the process env."""
    path = root_home() / "config.yaml"
    cfg = (yaml.safe_load(path.read_text()) if path.is_file() else None) or {}
    if cfg.get("webui_gateway_base_url") != gateway_url():
        cfg["webui_gateway_base_url"] = gateway_url()
        path.write_text(yaml.safe_dump(cfg, sort_keys=False))


def _surface_toolsets(toolsets: list[str], integrations: list[str]) -> list[str]:
    core = [PLUGIN_TOOLSETS.get(t, t) for t in toolsets]
    return core + [INTEGRATIONS[i]["toolset"] for i in integrations]


def _google_plugin_settings(email: str, permissions) -> dict:
    """Google plugin settings for this user.

    ``integration.google`` covers Calendar/Docs/Sheets/Drive browse plus approval-gated
    creates. Drive *upload* stays behind ``integration.google.drive_write``.
    """
    base = INTEGRATIONS["integration.google"]["settings"](email) or {}
    settings = dict(base)
    caps = dict(settings.get("capabilities") or {})
    caps["drive_read"] = True
    caps["calendar_read"] = True
    caps["calendar_create"] = True
    caps["docs_read"] = True
    caps["docs_create"] = True
    caps["sheets_create"] = True
    caps["drive_upload"] = "integration.google.drive_write" in set(permissions or ())
    settings["capabilities"] = caps
    style = _company_doc_style()
    if style:
        settings["doc_style"] = style
    return settings


def _company_doc_style() -> dict:
    """The organisation's look for new Google Docs (logo, heading colour/font), set once on the company profile."""
    try:
        cfg = yaml.safe_load((company_template_home() / "config.yaml").read_text()) or {}
        style = cfg["plugins"]["entries"]["google-workspace-tools"]["settings"].get("doc_style") or {}
    except Exception:
        return {}
    return {k: str(v) for k, v in style.items() if k in ("logo_url", "heading_color", "heading_font") and v}


def render_config(default_cfg: dict, toolsets: list[str], profile_name: str | None = None,
                  integrations: list[str] = (), email: str = "", permissions=()) -> dict:
    # Prefer the company profile for STT/TTS/voice/memory when the default home is still a stub.
    template_cfg = default_cfg
    try:
        company = company_template_home()
        company_cfg_path = company / "config.yaml"
        if company_cfg_path.is_file() and company != root_home():
            loaded = yaml.safe_load(company_cfg_path.read_text()) or {}
            if isinstance(loaded, dict) and loaded.get("stt"):
                template_cfg = {**default_cfg, **{k: loaded[k] for k in COPIED_CONFIG_KEYS if k in loaded}}
    except Exception:
        logger.warning("Could not load company template config; using default profile", exc_info=True)
    cfg = {k: template_cfg[k] for k in COPIED_CONFIG_KEYS if k in template_cfg}
    if profile_name:
        # WebUI chat runs on the gateway under this profile's own route and key, never in-process.
        cfg["webui_gateway_base_url"] = f"{gateway_url()}/p/{profile_name}"
    cfg["platform_toolsets"] = {surface: _surface_toolsets(toolsets, list(integrations)) for surface in SURFACES}
    cfg["gateway"] = dict(MEDIA_POLICY)
    plugins = list(dict.fromkeys(
        list(REQUIRED_PLUGINS)
        + [INTEGRATIONS[i]["plugin"] for i in integrations]
        + companion_plugins(list(integrations))
    ))
    cfg["plugins"] = {"enabled": plugins}
    entries = {}
    for i in integrations:
        if not INTEGRATIONS[i]["settings"]:
            continue
        if i == "integration.google":
            entries[INTEGRATIONS[i]["plugin"]] = {"settings": _google_plugin_settings(email, permissions)}
        else:
            entries[INTEGRATIONS[i]["plugin"]] = {"settings": INTEGRATIONS[i]["settings"](email)}
    if entries:
        cfg["plugins"]["entries"] = entries
    return cfg


def allowed_tools(toolsets: list[str]) -> list[str]:
    """Tool names behind the role's core toolsets, resolved with Hermes' own toolset definitions."""
    from toolsets import resolve_toolset
    return sorted({tool for ts in toolsets if ts not in PLUGIN_TOOLSETS for tool in resolve_toolset(ts)})


def _install_plugins(home: Path, integrations: list[str] = ()) -> None:
    import shutil
    wanted = list(dict.fromkeys(
        list(REQUIRED_PLUGINS)
        + [INTEGRATIONS[i]["plugin"] for i in integrations]
        + companion_plugins(integrations)
    ))
    removable = ({v["plugin"] for v in INTEGRATIONS.values()} | ALL_APPROVAL_PLUGINS) - set(REQUIRED_PLUGINS)
    for stale in (home / "plugins").glob("*") if (home / "plugins").is_dir() else []:
        if stale.name not in wanted and stale.name in removable:
            shutil.rmtree(stale, ignore_errors=True)  # grant or companion no longer needed
    for name in wanted:
        src = PLUGIN_SOURCE / name
        if not (src / "plugin.yaml").is_file():
            raise RuntimeError(f"Lisa plugin '{name}' is missing at {src}; refusing to provision without it")
        dst = home / "plugins" / name
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "tests", "test_*"))


def company_template_home(root: Path | None = None) -> Path:
    """Profile that holds the organisation's taught SOUL/MEMORY/skills (shared Matika knowledge).

    ``LISA_COMPANY_PROFILE`` names a Hermes profile under ``profiles/``; when unset we prefer
    ``matika`` if present, otherwise the default (root) home that the setup wizard edits.
    """
    import os
    base = root or root_home()
    name = (os.environ.get("LISA_COMPANY_PROFILE") or "").strip() or "matika"
    candidate = base / "profiles" / name
    if (candidate / "SOUL.md").is_file() or (candidate / "memories").is_dir():
        return candidate
    return base


def _seed_persona_from_default(home: Path, root: Path) -> None:
    """Copy company SOUL/MEMORY from the org template; seed USER.md only on first provision."""
    template = company_template_home(root)
    soul_src = template / "SOUL.md"
    if not soul_src.is_file():
        soul_src = root / "SOUL.md"
    if soul_src.is_file():
        (home / "SOUL.md").write_text(soul_src.read_text(encoding="utf-8"), encoding="utf-8")
    mem_src = template / "memories" if (template / "memories").is_dir() else root / "memories"
    mem_dst = home / "memories"
    mem_dst.mkdir(parents=True, exist_ok=True)
    memory_src = mem_src / "MEMORY.md"
    if not memory_src.is_file() and (mem_src / "USER.md").is_file() and template != root:
        # Older Matika installs kept company facts in USER.md only.
        memory_src = mem_src / "USER.md"
    if memory_src.is_file():
        text = memory_src.read_text(encoding="utf-8")
        if memory_src.name == "USER.md":
            text = "# Company memory (seeded from shared profile)\n\n" + text
        (mem_dst / "MEMORY.md").write_text(text, encoding="utf-8")
    user_dst = mem_dst / "USER.md"
    user_src = mem_src / "USER.md"
    if not user_dst.is_file() and user_src.is_file():
        user_dst.write_text(user_src.read_text(encoding="utf-8"), encoding="utf-8")
    _seed_company_skills(home, template)


def _seed_company_skills(home: Path, template: Path) -> None:
    """Link shared company skills into the user profile (no mailbox/email skills)."""
    import os
    src_root = template / "skills"
    if not src_root.is_dir():
        return
    dst_root = home / "skills"
    dst_root.mkdir(parents=True, exist_ok=True)
    desc = src_root / "DESCRIPTION.md"
    if desc.is_file():
        (dst_root / "DESCRIPTION.md").write_text(desc.read_text(encoding="utf-8"), encoding="utf-8")
    for name in COMPANY_SKILL_DIRS:
        src = src_root / name
        if not src.is_dir():
            continue
        dst = dst_root / name
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            import shutil
            shutil.rmtree(dst)
        os.symlink(os.path.relpath(src, dst_root), dst)
    # Shared Pipecat STT bridge used by Telegram voice notes.
    bridge_src = template / "bin" / "hermes-stt-bridge.sh"
    if not bridge_src.is_file():
        bridge_src = root_home() / "profiles" / "matika" / "bin" / "hermes-stt-bridge.sh"
    if bridge_src.is_file():
        bin_dir = home / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        bridge_dst = bin_dir / "hermes-stt-bridge.sh"
        if bridge_dst.is_symlink() or bridge_dst.is_file():
            bridge_dst.unlink()
        os.symlink(os.path.relpath(bridge_src, bin_dir), bridge_dst)


def _write_allowlist(home: Path, toolsets: list[str], integrations: list[str] = ()) -> None:
    plugin_toolsets = [PLUGIN_TOOLSETS[t] for t in toolsets if t in PLUGIN_TOOLSETS]
    plugin_toolsets += [INTEGRATIONS[i]["toolset"] for i in integrations]
    (home / "lisa-allowlist.json").write_text(json.dumps({"toolsets": list(toolsets),
                                                          "tools": allowed_tools(toolsets),
                                                          "plugin_toolsets": plugin_toolsets}, indent=1))


def _write_private(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o600)


def provision(user_id: str, toolsets: list[str], permissions=(), email: str = "") -> str:
    """Create (or refresh) the user's profile; returns its name. Idempotent: run it again after any
    role change and the profile matches the roles exactly (grants added, revoked ones removed)."""
    name = profile_name_for(user_id)
    perms = set(permissions or ())
    integrations = [p for p in INTEGRATIONS if p in perms]
    _build(name, toolsets, owner=user_id, integrations=integrations, email=email, permissions=perms)
    return name


def ensure_front_desk(refresh: bool = False) -> None:
    """Catch-all profile for Telegram senders who are not linked: no tools, no memory of anyone.
    ``refresh`` rebuilds it after the organisation's model settings changed."""
    if refresh or not (_home(FRONT_DESK) / "lisa-owner.json").exists():
        _build(FRONT_DESK, [], owner=FRONT_DESK)


def _build(name: str, toolsets: list[str], *, owner: str, integrations: list[str] = (),
           email: str = "", permissions=()) -> None:
    home = _home(name)
    if not home.exists():
        from hermes_cli.profiles import create_profile
        create_profile(name, no_skills=True, no_alias=True)
    root = root_home()
    default_cfg = yaml.safe_load((root / "config.yaml").read_text()) if (root / "config.yaml").is_file() else {}
    (home / "config.yaml").write_text(yaml.safe_dump(
        render_config(default_cfg or {}, toolsets, name, integrations, email, permissions), sort_keys=False))
    root_env = _read_env(root / ".env")
    for alias, canonical in ENV_ALIASES.items():
        if root_env.get(alias) and not root_env.get(canonical):
            root_env[canonical] = root_env[alias]
    if root_env.get("MS_GRAPH_CLIENT_SECRET"):
        # each user's mailbox is pinned by address, which only app (client-credentials) auth allows
        root_env.setdefault("MS_GRAPH_AUTH_MODE", "app")
    granted_env = {k for i in integrations for k in INTEGRATIONS[i]["env"]}
    env = {k: v for k, v in root_env.items() if PROVIDER_KEY.match(k) or k in granted_env}
    # Credentials the user connected themselves survive re-provisioning only while still granted.
    own_env = _read_env(home / ".env")
    kept_user_env = {k for i in integrations for k in INTEGRATIONS[i]["user_env"]}
    # Shared company STT + any bot token already on this profile (cron delivery) must survive refresh.
    # So must the passwords of mailboxes already set up on this profile, or its e-mail job can no longer log in.
    kept_shared = {"PIPECAT_INTERNAL_TOKEN", "TELEGRAM_BOT_TOKEN", "HIMALAYA_CONFIG",
                   "HIMALAYA_DEFAULT_ACCOUNT"} | {k for k in own_env if k.startswith(MAILBOX_ENV_PREFIXES)}
    env.update({k: v for k, v in own_env.items() if k in kept_user_env or k in kept_shared})
    company_env = _read_env(company_template_home(root) / ".env")
    if company_env.get("PIPECAT_INTERNAL_TOKEN") and not env.get("PIPECAT_INTERNAL_TOKEN"):
        env["PIPECAT_INTERNAL_TOKEN"] = company_env["PIPECAT_INTERNAL_TOKEN"]
    elif root_env.get("PIPECAT_INTERNAL_TOKEN") and not env.get("PIPECAT_INTERNAL_TOKEN"):
        env["PIPECAT_INTERNAL_TOKEN"] = root_env["PIPECAT_INTERNAL_TOKEN"]
    # Shared skill credentials (YouTube/Reddit/search) from the company profile.
    for key in SHARED_SKILL_ENV:
        if company_env.get(key) and not env.get(key):
            env[key] = company_env[key]
        elif root_env.get(key) and not env.get(key):
            env[key] = root_env[key]
    kept_files = {f for i in integrations for f in INTEGRATIONS[i]["user_files"]}
    for spec in INTEGRATIONS.values():
        for f in spec["user_files"]:
            if f not in kept_files:
                (home / f).unlink(missing_ok=True)
    env["API_SERVER_KEY"] = _read_env(home / ".env").get("API_SERVER_KEY") or secrets.token_urlsafe(32)
    if "knowledge" in toolsets:  # where the knowledge tools ask; the WebUI checks the user's area grants
        env["LISA_KNOWLEDGE_URL"] = webui_internal_url()
    if "integration.email" in integrations:  # where the mail tools ask; the WebUI checks the accounts
        env["LISA_WEBUI_URL"] = webui_internal_url()
    _write_private(home / ".env", "".join(f"{k}={v}\n" for k, v in env.items()))
    _install_plugins(home, integrations)
    _write_allowlist(home, toolsets, integrations)
    try:
        _seed_persona_from_default(home, root)
    except Exception:
        logger.warning("Could not seed persona files for profile %s", name, exc_info=True)
    (home / "lisa-owner.json").write_text(json.dumps({"user_id": owner}))  # last: enforcement starts here
    try:  # ClickUp / meetings read config/identity-mapping.json relative to this profile
        from api.enterprise import identity_mapping
        identity_mapping.publish_existing(root)
    except Exception:
        logger.warning("Could not publish identity-mapping into profiles", exc_info=True)
    _invalidate_webui_profile_cache()
    rescan()


GATEWAY_RESTART_REQUEST = ".lisa-gateway-restart-request"


def _request_gateway_restart_fallback(root) -> None:
    """Ask the host watcher to ``docker restart hermes`` if pause-for-update sticks in draining.

    On this Docker/s6 stack, ``pause-for-update`` often leaves the gateway in ``draining`` forever
    (Mattermost/Telegram then answer ``runtime_draining``). The host cron
    ``lisa-gateway-watch.sh`` restarts the container when this stamp is present.
    """
    try:
        path = root / GATEWAY_RESTART_REQUEST
        path.write_text(f"{utcnow_iso()}\n")
        path.chmod(0o600)
    except Exception:
        logger.warning("Could not write gateway restart request stamp", exc_info=True)


def utcnow_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def restart_gateway() -> dict | None:
    """Graceful gateway restart so it re-reads allowlists / profile_routes.

    Asks the gateway to drain via the control socket, then stamps a fallback file so a host
    watcher can force-restart the container if draining never finishes (common on the Matika
    Docker multiplex stack — otherwise Mattermost keeps returning ``runtime_draining``).
    """
    root = root_home()
    _request_gateway_restart_fallback(root)
    try:
        from gateway.control_socket import pause_gateway_for_update
        return pause_gateway_for_update(root)
    except Exception:
        logger.warning("Gateway restart request failed; host watcher / next restart will apply routes",
                       exc_info=True)
        return None


def park(name: str) -> None:
    (_home(name) / "gateway.parked").write_text("disabled by Lisa\n")
    rescan()


def unpark(name: str) -> None:
    (_home(name) / "gateway.parked").unlink(missing_ok=True)
    rescan()


def rescan() -> dict | None:
    """Ask the gateway serving this Hermes root to reconcile profiles now (park/unpark/new)."""
    try:
        from gateway.control_socket import rescan_gateway_profiles
        return rescan_gateway_profiles(root_home())
    except Exception:
        logger.warning("Gateway rescan failed; the gateway picks the change up on its next 30 s scan",
                       exc_info=True)
        return None


def _invalidate_webui_profile_cache() -> None:
    from api.profiles import _invalidate_list_profiles_cache
    _invalidate_list_profiles_cache()


__all__ = ["PROFILE_LAYOUT", "profile_name_for", "provision", "ensure_front_desk", "restart_gateway", "root_home",
           "park", "unpark", "rescan", "render_config", "allowed_tools",
           "assert_own_gateway_route", "ensure_root_gateway_url"]
