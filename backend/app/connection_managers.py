"""Connections a settings area sets up and owns (a "managed" connection).

Some connections come in a bundle that one place in Settings creates and keeps
consistent: Settings › Google connects Gmail, Calendar and Drive with one
client and one shared sign-in. A manager is that place, registered next to what
it manages (``google_workspace``), and the rest of Möbius reads it from here,
so a future bundle (or a general app replacing one) plugs in the same way:

- **Ownership.** Acting on one of its connections alone (its own sign-in, its
  own client, signing it out, removing it) would split the bundle, so those
  per-connection routes refuse; the connection list reports ``managed_by`` so
  every surface points there. Switching one on or off, renaming it and
  re-checking it stay available everywhere.
- **Permissions.** Each service knows which permission allows which tool. The
  relay lists every tool, marks the ones a permission not granted yet would
  allow, and when one is called asks the owner for that permission
  (``add_permission`` returns the provider's sign-in URL adding it to the
  existing grant: MCP step-up authorization).
- **Held actions.** ``holds_actions`` marks servers that pause an action for
  the owner's confirmation (MCP form elicitation), so the relay declares the
  capability, asks the owner and gives agents' calls time to wait.
- **Files.** Each service names the tools that take a file, so an agent can
  give one by path and the relay inserts its contents (``connection_files``).
- **Adapters.** A service whose tools lack something names an adapter, which
  adds an input of Möbius's own and acts on it around the service's call
  (``gmail_sender``: the address a draft goes out from, that a draft is sent
  as the owner approved it, and that an app's agents send nothing else).
- **Names apps declare.** Each service has a stable name,
  ``<manager key>/<service key>`` (``google/calendar``), which an app lists in
  its manifest's ``agent.connections`` so its agents may use that one
  connection (``agent_roles``). A new service is nameable without code.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from fastapi import HTTPException

if TYPE_CHECKING:
  from app.connection_files import FileInput


class CallRefused(Exception):
  """Why Möbius did not pass a call on, written for the agent."""


@dataclass(frozen=True)
class PreparedCall:
  """A call as its adapter readied it. Each function gets fresh sign-in headers."""

  arguments: object  # what the service gets
  # Brings the service's result up to date.
  finish: Callable[[dict, dict[str, str]], Awaitable[dict]] | None = None
  # What the call sends that its arguments only point at, as Markdown lines
  # for the card if the service holds it for the owner.
  card: str = ""
  # What Möbius itself asks the owner before the call is made, whether or not
  # the service holds it too; empty when it asks nothing.
  ask: str = ""
  # Raises ``CallRefused`` when that is no longer what the owner approved.
  recheck: Callable[[dict[str, str]], Awaitable[None]] | None = None
  # Whether no other such call may run on the connection from ``recheck`` until
  # it is done: what was checked cannot change before it is sent.
  alone: bool = False


class ToolAdapter(Protocol):
  # Whether agents an app started send nothing the owner has not approved.
  ASKS_BEFORE_APP_SENDS: bool

  def describe(self, name: str, tool: dict, *, app_chat: bool = False) -> dict:
    """The tool as agents see it; ``app_chat``: agents an app started."""
  def refuse(self, name: str, arguments: object, *, app_chat: bool = False) -> None:
    """Raises ``CallRefused`` for a call that is never made, before the owner is
    asked for anything it would need."""
  async def prepare(
    self, name: str, arguments: object, headers: dict[str, str], *, app_chat: bool = False,
  ) -> PreparedCall:
    """The call to make. ``headers`` sign in to the service. Raises ``CallRefused``."""


class Permission(Protocol):
  label: str  # what the owner reads, e.g. "Drafts and sending"
  scope: str  # the provider's permission (OAuth scope) it grants


class Service(Protocol):
  key: str   # stable within its manager, e.g. "calendar"
  url: str   # the MCP server
  name: str  # e.g. "Gmail"
  files: Mapping[str, FileInput]  # tool -> where it takes a file
  adapter: ToolAdapter | None

  def knows_tool(self, tool: str) -> bool: ...
  def allows_tool(self, tool: str, granted_scopes) -> bool: ...
  def permission_for(self, tool: str) -> Permission | None: ...


@dataclass(frozen=True)
class Manager:
  key: str               # stable, names its services for apps, e.g. "google"
  name: str              # where the owner manages them, e.g. "Settings › Google"
  settings_section: str  # its Settings section id (lib/settingsSections.js)
  connection: str        # what the owner calls the bundle, e.g. "Google"
  services: tuple        # the Service each managed connection URL is
  # (db, scope) -> the provider's sign-in URL that adds ``scope`` to the grant.
  add_permission: Callable[..., Awaitable[str]]
  holds_actions: bool = False

  def service(self, url: str | None) -> Service | None:
    return next((s for s in self.services if s.url == url), None)


_managers: list[Manager] = []
# Managers built into Möbius register themselves when their module loads.
_BUILT_IN = ("app.google_workspace",)


def register(manager: Manager) -> None:
  if manager not in _managers:
    _managers.append(manager)


def managers() -> list[Manager]:
  import importlib
  for module in _BUILT_IN:
    importlib.import_module(module)
  return _managers


def manager_for(url: str | None) -> Manager | None:
  return next((m for m in managers() if m.service(url) is not None), None)


def service_names() -> list[str]:
  """Every managed service by the name an app declares it with (``google/calendar``)."""
  return [f"{m.key}/{s.key}" for m in managers() for s in m.services]


def service_named(name: str) -> Service | None:
  manager_key, _, service_key = name.partition("/")
  return next(
    (s for m in managers() if m.key == manager_key for s in m.services if s.key == service_key),
    None,
  )


def services_named(names: Iterable[str]) -> list[Service]:
  """The registered services these declared names stand for, in order. A name
  no longer registered is skipped: it grants nothing and has no label."""
  return [service for service in map(service_named, names) if service is not None]


def public(url: str | None) -> dict | None:
  """``managed_by`` for the connection list, or None for an ordinary connection."""
  manager = manager_for(url)
  if manager is None:
    return None
  return {"name": manager.name, "settings_section": manager.settings_section, "connection": manager.connection}


def refuse_if_managed(url: str | None) -> None:
  """Refuse a per-connection action its manager owns (sign-in, client, sign-out, removal)."""
  manager = manager_for(url)
  if manager is not None:
    raise HTTPException(
      status_code=409,
      detail=f"{manager.name} manages this connection. Change it there.",
    )
