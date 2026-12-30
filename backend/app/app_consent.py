"""First-open consent for Store-installed apps.

An app *declares* what it needs (its capability contract, derived from the
manifest). The owner *accepts* that once, in one popup the first time it is
opened. The accepted rows are stored on the app; only a request that needs
more than they cover asks again. Acceptance is all or nothing, but the rows are
derived individually, so choosing rows later only needs a subset to be accepted.

Scope of this first slice: Store-installed apps (``manifest_url`` set). Local
and agent-built apps keep their present behaviour.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app import cron_tz, models
from app.app_capabilities import DEVICE_ASSET_CAPABILITY, device_asset_origins

ROWS_VERSION = 1

BASELINE = (
  "Every app runs its own code on your server, so only allow apps you trust."
)

# The platform, not the app, decides what is critical: a permission that can
# change the installation or run things with the server's own power. An app
# cannot mark itself harmless because it never supplies this.
CRITICAL = frozenset({
  "filesystem_access", "manage_apps", "manage_skills", "connections_manage",
  "connect_manage", "identity_manage", "credits_manage", "railway_manage",
  "channels_manage", "store_review", "spend_credits",
  "agent_start", "project_builders", "setup", "use_devices",
  "workspace.screen-control",
})

_CHAT_TEXT = {
  "summary": (
    "Can read redacted text of your past chats. Tool calls, hidden reasoning, "
    "errors and secret-like values are removed."
  ),
  "summary_with_deleted": (
    "Same redacted text, and also chats you deleted that can still be recovered."
  ),
}
_LEVELS = {"none": 0, "read": 1, "write": 2}
_SHARED_MEMORY_TEXT = {
  "read": "Can read the shared memory area.",
  "write": "Can read and change the shared memory area.",
}
_ACCESS_TEXT = {
  "read": "Can read the private data of apps that opted in to share it.",
  "write": "Can read and change the private data of apps that opted in.",
}
_SHARE_TEXT = {
  "read": "Lets apps that can use other apps' data read this app's private data.",
  "write": "Lets apps that can use other apps' data read and change this app's private data.",
}
# One flag per row; title and text are the single owner-facing wording.
_FLAGS = (
  ("filesystem_api", "filesystem_access", "Use your files",
   "Can read and change files on your Möbius through its guarded file access."),
  ("manage_apps", "manage_apps", "Install and remove apps",
   "Can install and uninstall apps on your behalf."),
  ("manage_skills", "manage_skills", "Install and remove agent skills",
   "Can install and remove skills that steer your agents."),
  ("github_access", "github_access", "Use your GitHub account",
   "Can use the connected GitHub account."),
  ("github_connect", "github_connect", "Manage the GitHub connection",
   "Can start, refresh, cancel or disconnect your GitHub connection."),
  ("connections_manage", "connections_manage", "Manage tool connections",
   "Can add, change and remove tool (MCP) connections."),
  ("connect_manage", "connect_manage", "Manage paired devices",
   "Can pair, unpair and manage devices that run work for you."),
  ("use_devices", "use_devices", "Use your paired devices",
   "Can see the names of the devices paired in Settings › Devices, and run commands on the "
   "ones you allow."),
  ("identity_manage", "identity_manage", "Manage your sign-in identity",
   "Can manage the mobius.you sign-in link and identity."),
  ("credits_manage", "credits_manage", "Manage your credits and earnings",
   "Can see your credits balance, earnings and history, connect this Möbius "
   "to a credits service, buy credits, spend them on hosted models, set the "
   "prices of your apps, and keep or withdraw your earnings."),
  ("railway_manage", "railway_manage", "Manage Railway deployments",
   "Can manage deployments on your Railway account."),
  ("channels_manage", "channels_manage", "Manage your outside channels",
   "Can add and remove the Slack, Discord, ntfy and webhook channels Möbius "
   "posts to, choose which notifications they get, and post to them."),
  ("store_review", "store_review", "Review apps for the App Store",
   "Can take the app versions that wait for the App Store's review, approve or "
   "reject them, and list official apps. mobius.you accepts this only from the "
   "Möbius it named as the Store's reviewer."),
  ("location_history_read", "location_history_read", "See your location history",
   "Can read the locations your phone recorded."),
  ("helper_activity_read", "helper_activity_read", "Read helper activity",
   "Can see every helper agent's chat, status, open questions, working folder "
   "and full final report."),
)


# Every key of the contract's ``data`` block must either produce a row or be
# named here. A test fails when a new permission is added without one, so a
# permission can never silently go missing from the popup.
HANDLED_DATA_KEYS = frozenset(
  {"chat_logs", "shared_memory", "cross_app_access", "share_with_apps",
   "spend_credits", "check_credits_charges"}
  | {key for key, *_ in _FLAGS}
)


def _row(row_id: str, title: str, text: str, *, level: str | None = None,
         rank: int = 1, scope: list[str] | None = None,
         limits: dict[str, int] | None = None) -> dict[str, Any]:
  """One thing an app asks for.

  ``rank`` orders levels of the same permission (read < write). ``scope`` names
  the specific things a row covers (an install-time run): an accepted answer
  covers a request only when it includes every name, so adding or swapping one
  asks again. ``limits`` are a runtime capability's upper bounds: an accepted
  answer covers only values at or below the ones the owner saw, so raising any
  of them asks again.
  """
  return {
    "id": row_id, "title": title, "text": text, "level": level,
    "rank": rank, "critical": row_id in CRITICAL,
    "scope": sorted(set(scope)) if scope else None,
    "limits": dict(sorted(limits.items())) if limits else None,
  }


def _agent_row(agent: dict[str, Any]) -> dict[str, Any] | None:
  """The one "AI agents" row: the agents' access scope, what it grants, the
  app's own reason and the tools it asks for.

  Admin, and an app that declares no scope but runs agents, keep full access
  and use the critical ``agent_start`` row. A confined scope names what it
  reaches, so an update asks again only when it adds reach (Read to Edit, a
  new tool) and never when it narrows. ``grant`` is the platform's own words:
  an app's reason cannot be trusted to state its own risk. ``declared`` says
  whether ``text`` is the app's reason or the platform's note for an app that
  declares nothing.
  """
  from app.agent_roles import ROLES, role_from_contract

  role = role_from_contract({"agent": agent})
  if role is None and not agent.get("embeds_agent"):
    return None
  if role is None or not role.confined:
    text = role.reason if role is not None else (
      "Can open agent chats on its own. Commands in those chats run on your "
      "Möbius without asking you first."
    )
    row = _row("agent_start", "Run AI agents", text, level=ROLES["admin"].label)
    return {
      **row, "group": "agent", "grant": ROLES["admin"].grants,
      "declared": role is not None, "tools": [],
    }
  data = role.spec.data
  reach = {"read": ["data:read"], "write": ["data:read", "data:write"], None: []}[data]
  return {
    **_row("agent_role", "Run AI agents", role.reason, level=role.spec.label,
           scope=[*reach, *(f"tool:{name}" for name in role.tools)]),
    "group": "agent",
    "grant": role.spec.grants,
    "declared": True,
    "tools": [_agent_tool(name, role.reads_private_data) for name in role.tools],
  }


def _connections_row(agent: dict[str, Any]) -> dict[str, Any] | None:
  """The owner's MCP connections its agents may use (``agent.connections``).

  ``scope`` names each one, so an update that adds a connection asks again
  and one that drops a connection asks nothing."""
  from app.agent_roles import role_from_contract
  from app.connection_managers import services_named

  role = role_from_contract({"agent": agent})
  names = [service.name for service in services_named(role.connections if role else ())]
  if not names:
    return None
  listed = " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))
  return _row(
    "agent_connections", f"Use your {listed}",
    f"Its agents can use your {listed} connection{'s' if len(names) > 1 else ''} "
    "as you, with the permissions you gave Möbius. They cannot use your other "
    "connections.",
    scope=list(role.connections),
  )


def _agent_tool(name: str, private_data: bool) -> dict[str, Any]:
  """One declared tool as the popup lists it. A tool that sends things outside
  Möbius (web, keys) beside private data could carry app data out; ``warning``
  then says where, and the popup marks it."""
  from app.agent_roles import TOOLS

  tool = TOOLS.get(name)
  if tool is None:  # another app's tool, ``<app>.<tool>``
    app, _, action = name.partition(".")
    return {"id": name, "title": name, "warning": None,
            "text": f"Use the {action} tool of your {app} app, with the data it reaches."}
  return {"id": name, "title": tool.label, "text": tool.text,
          "warning": tool.sends_out if tool.sends_out and private_data else None}


def _setup_row(setup: dict[str, Any]) -> dict[str, Any] | None:
  """The scripts and system packages an app restores after every start.

  ``scope`` keeps each one exactly as declared, so a new script, a new package
  or another version requirement asks again and a dropped one asks nothing.
  """
  steps, packages = setup.get("steps") or [], setup.get("apt") or []
  text = []
  if steps:
    text.append(
      f"Runs {', '.join(steps)} as soon as you allow it and each time Möbius "
      "starts, with the same access as Möbius itself."
    )
  if packages:
    text.append(f"Installs system packages: {', '.join(packages)}.")
  if not text:
    return None
  return _row(
    "setup", "Run setup scripts" if steps else "Install system packages", " ".join(text),
    scope=[*(f"step:{path}" for path in steps), *(f"apt:{package}" for package in packages)],
  )


def rows_from_contract(
  contract: dict[str, Any] | None,
  *,
  project_builders: bool = False,
) -> list[dict[str, Any]]:
  """The rows a contract asks for, most serious first. Pure and deterministic."""
  if not isinstance(contract, dict):
    return []
  data = contract.get("data") or {}
  agent = contract.get("agent") or {}
  rows: list[dict[str, Any]] = []

  logs = (data.get("chat_logs") or {}).get("effective")
  if logs in _CHAT_TEXT:
    rank = 1 if logs == "summary" else 2
    rows.append(_row(
      "chat_log_access", "Read chat history", _CHAT_TEXT[logs],
      level="redacted" if rank == 1 else "redacted+deleted", rank=rank,
    ))
  for key, title, text_by_level, row_id in (
    ("shared_memory", "Use shared memory", _SHARED_MEMORY_TEXT, "shared_memory"),
    ("cross_app_access", "Use other apps' data", _ACCESS_TEXT, "cross_app_access"),
    ("share_with_apps", "Let other apps use its data", _SHARE_TEXT, "share_with_apps"),
  ):
    level = data.get(key)
    if level in ("read", "write"):
      rows.append(_row(
        row_id, title, text_by_level[level], level=level, rank=_LEVELS[level],
      ))
  for key, row_id, title, text in _FLAGS:
    if data.get(key):
      rows.append(_row(row_id, title, text))
  targets = data.get("spend_credits")
  if isinstance(targets, list) and targets:
    rows.append(_row(
      "spend_credits", "Spend your credits on paid features",
      "Its service can pay for priced calls from your Möbius credits, at the "
      "price each creator sets, to: " + ", ".join(_payee(t) for t in targets) + ".",
      scope=[str(target) for target in targets],
    ))
  checked_apps = data.get("check_credits_charges")
  if isinstance(checked_apps, list) and checked_apps:
    rows.append(_row(
      "check_credits_charges", "Check payments for your apps",
      "Its service can confirm that someone paid you for: " + ", ".join(checked_apps)
      + ". It sees who paid, for what and how much, and cannot move credits.",
      scope=[str(app) for app in checked_apps],
    ))
  background = contract.get("background")
  if isinstance(background, dict):
    scheduled = background.get("mode") == "scheduled"
    timing = (
      f"Runs by itself {describe_schedule(background.get('cron'))}"
      if scheduled else "Runs in the background when the app asks"
    )
    initialize = bool(background.get("initialize_on_install"))
    rows.append(_row(
      "background_job", "Run on a schedule" if scheduled else "Run in the background",
      f"{timing}{', starting with one run as soon as you allow it' if initialize else ''}. "
      "Each run executes this app's code directly on your Möbius, with broad "
      "access to it.",
      rank=2 if scheduled else 1,
      scope=["initialize_on_install"] if initialize else None,
    ))
  setup_row = _setup_row(contract.get("setup") or {})
  if setup_row is not None:
    rows.append(setup_row)
  agent_row = _agent_row(agent)
  if agent_row is not None:
    rows.append(agent_row)
  connections_row = _connections_row(agent)
  if connections_row is not None:
    rows.append(connections_row)
  if agent.get("system_prompt"):
    rows.append(_row(
      "agent_prompt", "Add instructions to your agent chats",
      "Adds system instructions to new agent chats while installed.",
    ))
  if agent.get("skills") or agent.get("tools"):
    rows.append(_row(
      "agent_extend", "Add skills and tools to your agents",
      "Installs the skills it ships and lets agents call the tools it declares.",
    ))
  provider = contract.get("model_provider")
  if provider:
    rows.append(_row(
      "model_provider", "Add a model provider",
      "Adds a model provider served through your Möbius account."
      if provider.get("transport") == "identity_broker" else
      f"Adds a model provider at {urlsplit(provider.get('base_url') or '').hostname}. "
      "Its requests use a key the app saved, or one you let it use on that site.",
    ))
  service = contract.get("service") or {}
  public = contract.get("public") or {}
  anyone = service.get("access") == "public" or public.get("network") or (
    (public.get("storage") or {}).get("read")
  )
  if anyone or service.get("access") == "apps":
    rows.append(_row(
      "reach",
      "Be reachable by anyone" if anyone else "Be reachable by other apps",
      "Lets anyone, without signing in, call its service or see its published surface."
      if anyone else "Lets your other installed apps call its service.",
      level="public" if anyone else "apps", rank=2 if anyone else 1,
    ))
  if project_builders:
    rows.append(_row(
      "project_builders", "Run builder scripts",
      "Adds project types whose builder scripts run with the same access as Möbius itself.",
    ))
  for capability, declaration in sorted((contract.get("runtime") or {}).items()):
    if not isinstance(declaration, dict):
      continue
    if capability == DEVICE_ASSET_CAPABILITY:
      # The sites downloads may reach include the `network.direct` ones an
      # omitted list falls back to, so the owner reads them either way.
      declaration = {**declaration, "origins": device_asset_origins(contract) or None}
    origins = declaration.get("origins")
    rows.append(_row(
      capability, str(declaration.get("title") or capability),
      _runtime_text(capability, declaration),
      # The named sites are the grant: adding one is a new question.
      scope=[str(origin) for origin in origins] if isinstance(origins, list) else None,
      limits={
        key: int(value) for key, value in (declaration.get("limits") or {}).items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
      },
    ))
  rows.sort(key=lambda row: (not row["critical"], row["title"]))
  return rows


# Every limit key the runtime catalog declares, in reading order; the first,
# overall size, stays unqualified so the per-file and per-chunk sizes read as
# its refinements. Another key is shown by its own words.
_LIMIT_WORDS = {
  "max_bytes": "up to {}",
  "max_asset_bytes": "up to {} per file",
  "max_chunk_bytes": "up to {} per download chunk",
  "max_text_chars": "up to {} characters",
}


def _limit_text(key: str, value: Any) -> str:
  """One reviewed limit in plain words, e.g. ``up to 50,000 characters``."""
  amount = f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else str(value)
  if key.endswith("_bytes") and isinstance(value, (int, float)) and not isinstance(value, bool):
    size, unit = float(value), "bytes"
    for unit in ("bytes", "KiB", "MiB", "GiB"):
      if size < 1024 or unit == "GiB":
        break
      size /= 1024
    amount = f"{round(size, 1):g} {unit}"
  words = _LIMIT_WORDS.get(key)
  if words is None:
    return f"{key.removeprefix('max_').replace('_', ' ')} up to {amount}"
  return words.format(amount)


_WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _even_step(field: str, period: int) -> int | None:
  """N for ``*`` (1) or ``*/N`` when N divides ``period``, so the gaps really
  are all N; ``*/45`` minutes alternates 45 and 15 and gets no interval wording."""
  if field == "*":
    return 1
  step = field.removeprefix("*/")
  if field.startswith("*/") and step.isdecimal() and int(step) and period % int(step) == 0:
    return int(step)
  return None


def describe_schedule(cron: Any) -> str:
  """A cron schedule in plain words, or quoted as written when no short
  wording is exact.

  Clock times name no zone on purpose: a fixed wall time runs in the owner's
  timezone once Möbius knows it and in server time before that
  (``install._manifest_default_timezone``), so no single zone is always true.
  """
  text = " ".join(str(cron or "").split())
  if not text:
    return "on a schedule"
  fixed = cron_tz.parse_wall_clock_cron(text)
  if fixed is not None:
    minute, hour, days = fixed
    at = f"at {hour:02d}:{minute:02d}"
    if len(days) == 7:
      return f"every day {at}"
    if days == {1, 2, 3, 4, 5}:
      return f"every weekday {at}"
    names = [_WEEKDAYS[day] for day in sorted(days, key=lambda day: (day + 6) % 7)]
    listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    return f"every {listed} {at}"
  fields = text.split()
  if len(fields) == 5 and fields[2:] == ["*", "*", "*"]:
    minute, hour = fields[:2]
    minutes = _even_step(minute, 60)
    if hour == "*" and minutes:
      return "every minute" if minutes == 1 else f"every {minutes} minutes"
    hours = _even_step(hour, 24)
    if minute.isdecimal() and int(minute) < 60 and hours:
      return "every hour" if hours == 1 else f"every {hours} hours"
  return f"on the schedule \u201c{text}\u201d"


def _duration_text(milliseconds: float) -> str:
  # Exact, in the largest unit that fits whole: rounding would hide part of a raised limit.
  for size, unit in ((3_600_000, "hours"), (60_000, "minutes")):
    if milliseconds >= 2 * size and milliseconds % size == 0:
      return f"{milliseconds // size:g} {unit}"
  return f"{milliseconds / 1000:.10g} seconds"


def _runtime_text(capability: str, declaration: dict[str, Any]) -> str:
  """A runtime capability's wording with its reviewed limits and reason, so
  raising a limit changes what the owner reads."""
  limits = dict(declaration.get("limits") or {})
  duration = limits.pop("max_duration_ms", None)
  text = str(declaration.get("description") or capability)
  if isinstance(duration, (int, float)) and not isinstance(duration, bool):
    text = f"{text.rstrip('.')} for up to {_duration_text(duration)} per request."
  origins = declaration.get("origins")
  if isinstance(origins, list) and origins:
    text += " Sites: " + ", ".join(
      str(origin).removeprefix("https://") for origin in origins
    ) + "."
  if limits:
    ordered = [key for key in _LIMIT_WORDS if key in limits]
    ordered += sorted(key for key in limits if key not in _LIMIT_WORDS)
    text += " Limits: " + ", ".join(_limit_text(key, limits[key]) for key in ordered) + "."
  if declaration.get("reason"):
    text += f" Why: {declaration['reason']}"
  return text


def request_digest(rows: list[dict[str, Any]]) -> str:
  canonical = json.dumps(
    sorted(
      (r["id"], int(r.get("rank") or 1), r.get("level"), r.get("scope") or [],
       sorted((r.get("limits") or {}).items()))
      for r in rows
    ),
    separators=(",", ":"),
  )
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def rows_for_manifest(manifest: dict[str, Any], contract: dict[str, Any]) -> list[dict[str, Any]]:
  """The rows an install would ask for, for a manifest not yet installed."""
  return rows_from_contract(
    contract, project_builders=bool(manifest.get("project_templates")),
  )


def _payee(target: str) -> str:
  """How the panel names one ``spend_credits`` entry."""
  seller, _, priced_app = target.partition("/")
  return f"any creator's {priced_app}" if seller == "*" else target


def gated(app: models.App) -> bool:
  """Only Store-installed apps with a reviewed contract use first-open consent."""
  return (
    getattr(app, "manifest_url", None) is not None
    and isinstance(app.capability_contract, dict)
  )


def granted_direct_origins(app: Any) -> tuple[str, ...]:
  """The outside sites the app's frame may reach: none until the owner
  answered, so a waiting app's frame stays closed."""
  from app.app_capabilities import direct_network_origins

  if dormant(app):
    return ()
  return tuple(direct_network_origins(app.capability_contract))


def current_rows(app: models.App) -> list[dict[str, Any]]:
  rows = rows_from_contract(
    app.capability_contract,
    project_builders=bool(getattr(app, "project_templates_json", None)),
  )
  accepted = accepted_rows(app)
  if (
    accepted is not None and "agent_role" in accepted
    and not any(row.get("group") == "agent" for row in rows)
  ):
    # Dropping an accepted role leaves the app's agents unconfined. That is
    # full access, so it is asked for like any other widening.
    rows.append(_agent_row({"embeds_agent": True}))
    rows.sort(key=lambda row: (not row["critical"], row["title"]))
  return rows


def _stored_row(row: dict[str, Any]) -> dict[str, Any]:
  stored: dict[str, Any] = {"id": row["id"], "rank": int(row.get("rank") or 1)}
  if row.get("scope"):
    stored["scope"] = list(row["scope"])
  if row.get("limits"):
    stored["limits"] = dict(row["limits"])
  return stored


def _record(rows: list[dict[str, Any]], via: str) -> dict[str, Any]:
  """What is stored when an app is accepted: the rows themselves.

  Keeping the accepted rows (not the contract they came from) means later
  changes to how rows are derived or worded can never turn an old answer into
  a new question. ``version`` names the row vocabulary for a future migration.
  """
  return {
    "id": secrets.token_hex(8),
    "version": ROWS_VERSION,
    "rows": [_stored_row(r) for r in rows],
    "digest": request_digest(rows),
    "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "via": via,
  }


def accepted_rows(app: models.App) -> dict[str, dict[str, Any]] | None:
  """Row id to its accepted ``rank``, ``scope`` and ``limits``; None when never
  accepted."""
  record = getattr(app, "accepted_consent", None)
  if not isinstance(record, dict):
    return None
  stored = record.get("rows")
  if not isinstance(stored, list):
    # Records written by the grandfathering migration hold a contract copy.
    if not isinstance(record.get("contract"), dict):
      return None
    stored = rows_from_contract(
      record["contract"], project_builders=bool(record.get("project_builders")),
    )
  accepted = {
    r["id"]: {
      "rank": int(r.get("rank") or 1), "scope": set(r.get("scope") or []),
      "limits": dict(r.get("limits") or {}),
    }
    for r in stored
  }
  if "agent_connections" in accepted:
    # A connection the owner turned off one by one is no longer accepted, so
    # an update that asks for it outright again asks the owner again.
    accepted["agent_connections"]["scope"] -= _withdrawn(app)
  return accepted


def _covered(row: dict[str, Any], accepted: dict[str, dict[str, Any]]) -> bool:
  held = accepted.get(row["id"])
  if held is None and row["id"] == "agent_role" and "agent_start" in accepted:
    # Full agent access, once accepted, covers every confined role.
    return True
  # A limit missing from the answer was never shown to the owner (answers
  # saved before limits were recorded), so it covers nothing.
  return (
    held is not None
    and held["rank"] >= int(row.get("rank") or 1)
    and set(row.get("scope") or []) <= held["scope"]
    and all(
      key in held["limits"] and held["limits"][key] >= value
      for key, value in (row.get("limits") or {}).items()
    )
  )


def needed_rows(app: models.App) -> list[dict[str, Any]]:
  """Rows the current contract asks for that the accepted answer does not cover."""
  rows = current_rows(app)
  accepted = accepted_rows(app)
  if accepted is None:
    return rows
  return [r for r in rows if not _covered(r, accepted)]


def status(app: models.App) -> str:
  """``not_applicable``, ``required`` (ask first) or ``accepted``.

  An app that asks for nothing has nothing to answer, so it is never asked.
  """
  if not gated(app):
    return "not_applicable"
  return "required" if needed_rows(app) else "accepted"


def dormant(app: models.App) -> bool:
  """Whether the app must do nothing until the owner answers: its tokens,
  jobs, service, agent tools and prompt fragment are all held back."""
  return status(app) == "required"


async def enforce_current_grant(db: Session, app: models.App) -> bool:
  """End what the app is still running under a grant it no longer has.

  Call it after a change to the app's grant commits: an install or apply, or
  an owner edit of its access. Agent turns outside the current grant stop and,
  while the app awaits review, so do its jobs, whose credentials are refused
  from then on. Commands on paired devices stop when the app awaits review or
  no longer declares the permission; which devices the owner allowed stays.
  Returns False when an agent turn could not be stopped.
  """
  from app.agent_roles import stop_runs_outside_grant
  from app.app_jobs import stop_jobs_with_revoked_credentials
  from app.routes import connect

  agents_stopped = await stop_runs_outside_grant(db, app.id)
  if dormant(app):
    await stop_jobs_with_revoked_credentials(app.id)
  if dormant(app) or not connect.app_declares_devices(app):
    connect.stop_app_commands(app.install_id)
  return agents_stopped


def never_accepted(app: models.App) -> bool:
  return gated(app) and accepted_rows(app) is None


def _holders(db: Session, app: models.App) -> dict[str, list[tuple[str, int]]]:
  held: dict[str, list[tuple[str, int]]] = {}
  others = (
    db.query(models.App)
    .filter(models.App.deleted_at.is_(None), models.App.id != app.id)
    .all()
  )
  for other in others:
    if never_accepted(other):
      continue
    accepted = accepted_rows(other)
    if accepted is None:  # a local app: what its contract asks for today
      accepted = {r["id"]: {"rank": int(r.get("rank") or 1)} for r in current_rows(other)}
    for row_id, row in accepted.items():
      held.setdefault(row_id, []).append((other.name, row["rank"]))
  return held


def _list(names: list[str]) -> str:
  if len(names) > 4:
    return ", ".join(names[:3]) + f" and {len(names) - 3} more"
  return ", ".join(names)


def _note(row: dict[str, Any], held: dict[str, list[tuple[str, int]]]) -> str:
  holders = held.get(row["id"], [])
  parts: list[str] = []
  if holders:
    parts.append("Also held by " + _list([name for name, _ in holders]) + ".")
    lower = [name for name, rank in holders if rank < int(row.get("rank") or 1)]
    if row["id"] == "chat_log_access" and lower:
      parts.append(_list(lower) + " hold only “redacted”; this asks for more.")
  else:
    parts.append("No installed app holds this yet.")
  if row["id"] == "cross_app_access":
    sharing = [name for name, _ in held.get("share_with_apps", [])]
    parts.append(
      "It could reach only apps that opted in: "
      + (_list(sharing) if sharing else "none today") + "."
    )
  if row["id"] == "share_with_apps":
    readers = [name for name, _ in held.get("cross_app_access", [])]
    parts.append(
      "Today " + (_list(readers) + " could read it." if readers
                  else "no app could read it.")
    )
  return " ".join(parts)


def _agent_update(
  row: dict[str, Any], accepted: dict[str, dict[str, Any]] | None,
) -> dict[str, Any]:
  """The AI agents block on an update: only the tools it adds, and the scope it
  replaces. It speaks otherwise only in the app's own reason."""
  from app.agent_roles import ROLES

  held = (accepted or {}).get("agent_role") if row["id"] == "agent_role" else None
  if held is None:
    return {**row, "note": None}
  scope = held["scope"]
  before = ROLES[
    "edit" if "data:write" in scope else "read" if "data:read" in scope else "tools"
  ].label
  return {
    **row,
    "tools": [tool for tool in row["tools"] if f"tool:{tool['id']}" not in scope],
    "note": f"Previously {before}." if before != row["level"] else None,
  }


def creator_review_targets(app: models.App) -> list[str]:
  """The ``seller:`` creators this review names, whose labels the service supplies."""
  return sorted({
    target for row in needed_rows(app) if row["id"] == "spend_credits"
    for target in row.get("scope", []) if target.startswith("seller:")
  })


def _review_digest(rows: list[dict[str, Any]], labels: dict | None) -> str:
  scope = request_digest(rows)
  if not labels:
    return scope
  # The stable grant survives later renames, but this answer attests to the
  # credits wallets and service shown on this review.
  message = json.dumps([scope, sorted(labels.items())], separators=(",", ":"))
  return hashlib.sha256(message.encode()).hexdigest()


def _bind_review(app: models.App, contract: str) -> str:
  """Bind the full contract and wallet labels to this particular update.

  The owner sees only the additions. Pin the earlier acceptance as well:
  a revocation, replacement or new answer must never expand an old review.
  Context notes and wording are not permissions.
  """
  message = json.dumps([
    app.install_id, app.package_id, app.token_nonce, app.accepted_consent,
    contract, request_digest(needed_rows(app)),
  ], sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(message.encode()).hexdigest()


def accept_review(app: models.App, digest: str, *, creator_labels: dict) -> bool:
  """Verify the owner's review on the locked installation before accepting."""
  contract = _review_digest(current_rows(app), creator_labels)
  if not app.install_id or digest != _bind_review(app, contract):
    return False
  return accept(app, contract, creator_labels=creator_labels)


def _creator_names(row: dict[str, Any], labels: dict) -> dict[str, Any]:
  """A ``spend_credits`` row naming each creator by its trusted wallet label.

  A ``seller:`` creator missing from ``labels`` could not be checked at the
  credits service, so it is named as unverified, never by anything the app
  sent.
  """
  names = []
  for target in row["scope"]:
    priced_app = target.partition("/")[2]
    if target in labels:
      alias, host, _pairing = labels[target]
      names.append(f"the credits wallet @{alias} on {host} ({priced_app})")
    elif target.startswith("seller:"):
      names.append(f"a creator not yet verified ({priced_app})")
    elif target.startswith("*/"):
      names.append(_payee(target))
    else:
      names.append(f"{target} (legacy handle; not eligible for listing-bound Pay)")
  return {**row, "text": "Its service can request Pay for: " + ", ".join(names) + "."}


def build_request(db: Session, app: models.App, *, creator_labels: dict | None = None,
                  creator_issue: dict | None = None) -> dict[str, Any]:
  """What the popup shows: only the rows not yet accepted, with context.

  ``creator_labels`` (``credits_client.creator_review_labels``) names each
  ``seller:`` creator by the credits wallet the paired service knows now.
  ``creator_issue`` (``{code, message}``) says why they could not be read:
  the review still shows, as ``blocked``, and cannot be accepted until the
  creators can be checked again.
  """
  held = _holders(db, app)
  rows = [
    _agent_update(row, accepted_rows(app)) if row.get("group")
    else {**row, "note": _note(row, held)}
    for row in needed_rows(app)
  ]
  if creator_review_targets(app):
    rows = [_creator_names(row, creator_labels or {}) if row["id"] == "spend_credits" else row
            for row in rows]
  return {
    "app_id": app.id,
    "app_name": app.name,
    "app_description": app.description,
    "digest": _bind_review(app, _review_digest(current_rows(app), creator_labels)),
    "is_update": accepted_rows(app) is not None,
    "rows": rows,
    "baseline": BASELINE,
    **({"blocked": creator_issue} if creator_issue else {}),
  }


def accept(app: models.App, digest: str, *, via: str = "owner",
           creator_labels: dict | None = None) -> bool:
  """Record a matching contract. Owner answers go through ``accept_review``
  first to check the installation and the permissions already granted.

  The owner's one-by-one answers about optional connections survive it, except
  for a connection the request now asks for outright: accepting the request
  answers that one. An optional connection allowed only because an earlier
  version asked for it outright keeps that yes as its own answer, since the
  new record no longer holds the row it came from.

  A review naming ``seller:`` creators needs ``creator_labels`` for exactly
  those creators, read again now: a wallet alias or service changed since the
  review was shown changes the digest, so the owner reviews the new label."""
  rows = current_rows(app)
  if set(creator_labels or {}) != set(creator_review_targets(app)):
    return False
  if digest != _review_digest(rows, creator_labels):
    return False
  answers = _answers(app)
  inherited = {
    name: {"allowed": True, "rev": 0}
    for name in granted_connections(app) if name not in answers
  }
  record = _record(rows, via)
  if install_time_job(app) and (never_accepted(app) or first_run_due(app)):
    record["first_run_due"] = True
  required = next((set(r.get("scope") or ()) for r in rows if r["id"] == "agent_connections"), set())
  kept = {name: answer for name, answer in {**inherited, **answers}.items() if name not in required}
  app.accepted_consent = {**record, "connection_answers": kept} if kept else record
  return True


def install_time_job(app: models.App) -> str | None:
  """The job an install starts by itself. A dormant app's waits for the answer."""
  background = (app.capability_contract or {}).get("background") or {}
  if not (background.get("initialize_on_install") and app.source_dir):
    return None
  return background.get("job")


def first_run_due(app: models.App) -> bool:
  """Whether the owner allowed the app but its install-time job has not started.

  It is kept on the acceptance, so a restart while the app's setup still runs
  does not lose it, and taking the access back forgets it."""
  record = app.accepted_consent
  return isinstance(record, dict) and record.get("first_run_due") is True


def take_first_run(db: Session, app_id: int, acceptance: str | None) -> models.App | None:
  """The app if its first run is due under ``acceptance``, claimed so that it
  starts once. A later acceptance needs a setup pass of its own."""
  app = locked_app(db, app_id)
  if app is None or dormant(app) or not first_run_due(app) or session_id(app) != acceptance:
    db.rollback()
    return None
  app.accepted_consent = {
    key: value for key, value in app.accepted_consent.items() if key != "first_run_due"
  }
  db.commit()
  return app


def locked_app(db: Session, app_id: int) -> models.App | None:
  """The live app, read inside a write transaction that holds until the caller commits.

  Every change to ``accepted_consent`` (accepting, revoking, allowing or
  withdrawing one connection) replaces the whole record, so each one reads
  and writes it here: two overlapping changes then apply one after the other,
  and neither can bring back what the other just took away. The caller
  re-checks what it relies on (install, acceptance, declaration) on this row.
  """
  from sqlalchemy import text

  db.commit()  # ends the request's earlier implicit transaction
  query = db.query(models.App).filter(
    models.App.id == app_id, models.App.deleted_at.is_(None)).populate_existing()
  if db.get_bind().dialect.name == "sqlite":
    # BEGIN IMMEDIATE takes SQLite's write lock before the read.
    db.execute(text("BEGIN IMMEDIATE"))
    return query.first()
  return query.with_for_update().first()


# --- optional connections ------------------------------------------------------
#
# ``agent.optional_connections`` names owner connections an app's agents may
# use only once the owner allows each one, when the feature that needs it is
# switched on, so they are never a row of the first-open request and never make
# the app dormant. The owner's answers are stored on the acceptance record
# beside the rows, one per connection (``connection_answers``: allowed or
# withdrawn, and a revision that every answer advances), so revoking the app's
# access or reinstalling it forgets them too, and each one is carried across a
# Store update on its own.


def optional_connections(app: Any) -> tuple[str, ...]:
  """The connections the app may ask for one at a time (Admin apps only)."""
  from app.agent_roles import role_from_contract

  role = role_from_contract(getattr(app, "capability_contract", None))
  return role.optional_connections if role is not None and not role.confined else ()


def _answers(app: Any) -> dict[str, dict[str, Any]]:
  """The owner's one-by-one answers, by connection name."""
  record = getattr(app, "accepted_consent", None)
  stored = record.get("connection_answers") if isinstance(record, dict) else None
  if not isinstance(stored, dict):
    return {}
  return {
    name: {"allowed": answer["allowed"], "rev": answer.get("rev", 0)}
    for name, answer in stored.items()
    if isinstance(name, str) and isinstance(answer, dict)
    and isinstance(answer.get("allowed"), bool) and isinstance(answer.get("rev", 0), int)
  }


def _withdrawn(app: Any) -> set[str]:
  return {name for name, answer in _answers(app).items() if not answer["allowed"]}


def granted_connections(app: Any) -> tuple[str, ...]:
  """The optional connections the owner allowed, among those still declared.

  Each one follows the owner's own answer about it. One never answered one by
  one counts as allowed when an earlier version declared it outright and the
  owner accepted that, so moving it to ``optional_connections`` asks nothing
  again."""
  declared = optional_connections(app)
  if not isinstance(getattr(app, "accepted_consent", None), dict) or not declared:
    return ()
  answers = _answers(app)
  outright = (accepted_rows(app) or {}).get("agent_connections", {}).get("scope", set())
  return tuple(
    name for name in declared
    if (answers[name]["allowed"] if name in answers else name in outright)
  )


def connection_generation(app: Any, name: str) -> str:
  """Names the state an owner's confirmation to allow ``name`` was given in.

  It changes when the app's acceptance changes (revoked, accepted again) and
  with every answer about ``name``, so a confirmation not yet spent is good
  only for the state it was given in: after the connection is withdrawn, or
  the app's access is taken back and accepted again, a new enable needs a
  fresh confirmation."""
  return hashlib.sha256(json.dumps(
    {"session": session_id(app), "answer": _answers(app).get(name)},
    sort_keys=True, separators=(",", ":"),
  ).encode()).hexdigest()


def set_connection(app: models.App, name: str, allowed: bool) -> bool:
  """Allow or withdraw one optional connection; False if the app does not declare it.

  A never-answered Store app has no acceptance to add it to: the caller
  refuses first (``dormant``). The answer is kept even when it matches the
  fallback, so a later Store update that moves the connection never reads an
  older answer in its place."""
  if name not in optional_connections(app):
    return False
  answers = _answers(app)
  rev = answers.get(name, {}).get("rev", 0) + 1
  record = app.accepted_consent if isinstance(app.accepted_consent, dict) else {}
  app.accepted_consent = {
    **record,
    "connection_answers": {**answers, name: {"allowed": allowed, "rev": rev}},
  }
  return True


def session_id(app: models.App) -> str | None:
  """Names the acceptance a credential was issued under (None for old records)."""
  record = app.accepted_consent
  return record.get("id") if isinstance(record, dict) else None


def session_valid(app: models.App, claim: str | None) -> bool:
  """Whether a credential issued under ``claim`` may act for the app now."""
  return not dormant(app) and claim == session_id(app)


def revoke(app: models.App) -> None:
  """Make the app dormant again; the next open asks from scratch.

  Credentials carry the id of the acceptance they were issued under, so a new
  acceptance never revives an old one. The app's install identity (token nonce,
  storage generation, publications) is left alone.
  """
  app.accepted_consent = None


def platform_acceptance(
  contract: dict[str, Any] | None, *, project_builders: bool = False,
) -> dict[str, Any] | None:
  """Acceptance for apps that ship with the platform (first-boot installs)."""
  if not isinstance(contract, dict):
    return None
  return _record(
    rows_from_contract(contract, project_builders=project_builders), "platform",
  )
