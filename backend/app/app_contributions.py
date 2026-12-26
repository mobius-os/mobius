"""What an app adds to Möbius's own screens, and what it changes in them.

``mobius.json`` declares it under ``contributes``::

  "contributes": {
    "actions": [{"id": "save", "title": "Save to Notes", "in": ["message"], "opens": "saver"}],
    "components": [{"id": "saver", "title": "Save to Notes"}],
    "parts": [{"part": "composer", "file": "ui/composer.jsx"}]
  }

- An **action** is a button in a place; pressing it opens a component.
- A **component** is the app's own module in its usual sandboxed frame, with the
  permissions the owner accepted. The module exports ``appBlockSessions``.
- A **part** is a named piece of Möbius the app's file wraps, or with
  ``"replaces": true`` replaces. It runs in the shell's page as the owner and no
  permission can hold it back, so only an app made on this Möbius may have one
  (``page_code_allowed``; compiled by ``app_page_code``).

Places and parts name something about Möbius, never an app. Ones this Möbius
does not know are left out rather than refused, so a newer app still installs
on an older Möbius. Adding one is an entry below and the one spot in the shell
that shows it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

ACTION_PLACES = frozenset({"message", "composer", "chat", "app", "project"})
COMPONENT_PLACES = frozenset({"reply", "new-chat"})
# part -> the file under frontend/src that draws it and exports
# ``part('<name>', …)``. What an app may count on is that file's props.
PARTS = {
  "composer": "components/ChatView/ChatInputBar.jsx",
  "drawer": "components/Drawer/Drawer.jsx",
  "reply": "components/ChatView/AssistantReply.jsx",
  "code-block": "components/ChatView/markdown/blocks.jsx",
  "new-chat": "components/ChatView/ChatLandingGreeting.jsx",
}

_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
_TITLE_MAX = 40
_NOTHING = {"actions": [], "components": [], "parts": []}


class ContributionError(ValueError):
  """A ``contributes`` declaration the app must fix."""


def _entries(value: Any, field: str, name: str = "id") -> list[tuple[str, Mapping]]:
  if value is None:
    return []
  if not isinstance(value, list):
    raise ContributionError(f"Manifest `contributes.{field}` must be an array.")
  entries, seen = [], set()
  for index, entry in enumerate(value):
    where = f"contributes.{field}[{index}]"
    if not isinstance(entry, Mapping):
      raise ContributionError(f"Manifest `{where}` must be an object.")
    ident = entry.get(name)
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
      raise ContributionError(f"Manifest `{where}.{name}` must be a lowercase name such as `save`.")
    if ident in seen:
      raise ContributionError(f"Manifest `contributes.{field}` lists `{ident}` twice.")
    seen.add(ident)
    entries.append((where, entry))
  return entries


def _shown(where: str, entry: Mapping, known: frozenset[str]) -> dict[str, Any]:
  title, places = entry.get("title"), entry.get("in", [])
  if not isinstance(title, str) or not title.strip() or len(title.strip()) > _TITLE_MAX:
    raise ContributionError(f"Manifest `{where}.title` must be 1 to {_TITLE_MAX} characters.")
  if not isinstance(places, list) or any(not isinstance(place, str) for place in places):
    raise ContributionError(f"Manifest `{where}.in` must be an array of place names.")
  return {"id": entry["id"], "title": title.strip(), "in": sorted(known.intersection(places))}


def normalize(manifest: Mapping) -> dict[str, list[dict[str, Any]]] | None:
  """The declaration this Möbius can honour, or None when there is none.

  Raises ContributionError for a mistake; a place or part it does not know is
  dropped.
  """
  declared = manifest.get("contributes")
  if declared is None:
    return None
  if not isinstance(declared, Mapping):
    raise ContributionError("Manifest `contributes` must be an object.")

  components = []
  for where, entry in _entries(declared.get("components"), "components"):
    component = _shown(where, entry, COMPONENT_PLACES)
    if (height := entry.get("height")) is not None:
      if type(height) is not int or not 24 <= height <= 640:
        raise ContributionError(f"Manifest `{where}.height` must be 24 to 640.")
      component["height"] = height
    components.append(component)

  known = {component["id"] for component in components}
  actions = []
  for where, entry in _entries(declared.get("actions"), "actions"):
    if not isinstance(entry.get("opens"), str) or entry["opens"] not in known:
      raise ContributionError(f"Manifest `{where}.opens` must be the id of one of its components.")
    actions.append({**_shown(where, entry, ACTION_PLACES), "opens": entry["opens"]})

  parts = []
  source_files = manifest.get("source_files") or []
  for where, entry in _entries(declared.get("parts"), "parts", "part"):
    file, replaces = entry.get("file"), entry.get("replaces", False)
    if not isinstance(file, str) or file not in source_files:
      raise ContributionError(f"Manifest `{where}.file` must name one of `source_files`.")
    if not isinstance(replaces, bool):
      raise ContributionError(f"Manifest `{where}.replaces` must be true or false.")
    if entry["part"] in PARTS:
      parts.append({"part": entry["part"], "file": file, "replaces": replaces})

  found = {"actions": actions, "components": components, "parts": parts}
  return found if any(found.values()) else None


def from_contract(contract: Any) -> dict[str, list[dict[str, Any]]]:
  """The accepted contributions, empty when the app declares none."""
  accepted = contract.get("contributes") if isinstance(contract, Mapping) else None
  return {**_NOTHING, **accepted} if isinstance(accepted, dict) else _NOTHING


def page_code_allowed(app: Any) -> bool:
  """Only an app made on this Möbius: a Store app's code has had no safety
  review, and once in the page nothing else limits it."""
  return getattr(app, "manifest_url", None) is None


def active(app: Any) -> dict[str, list[dict[str, Any]]]:
  """What the shell may show for this app now: nothing until the owner has
  answered a Store app's permissions, the one approval it needs."""
  from app.app_consent import dormant

  if dormant(app):
    return _NOTHING
  contributes = from_contract(getattr(app, "capability_contract", None))
  return contributes if page_code_allowed(app) else {**contributes, "parts": []}
