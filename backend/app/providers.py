"""AI provider adapters and the installed-app model registry.

Every provider exposes identity, auth, environment, runtime kind, and a model
catalog. Built-ins and accepted app declarations enter the same PROVIDERS map
used by chat turns, model pickers, and background agents:

  * `ClaudeProvider` — env-shaper for the SDK path. Chat turns run
    through `app.claude_sdk_runner`, which calls `check_auth` and
    `build_env` (for `CLAUDE_CONFIG_DIR` + `AGENT_BROWSER_SESSION`)
    and then drives the Anthropic Agent SDK directly.
  * `CodexProvider` — identity/auth/env shaper. Live Codex chat turns
    run through the Agent SDK: `chat.py` dispatches to
    `codex_sdk_runner.run_codex_sdk_turn`. `codex_events` (not the SDK
    runner) reuses one helper from `codex_appserver.py`
    (`_extract_bash_command`); the provider itself shapes credentials + env.

`MobiusProvider` discovers the service-owned subscription catalogue through
the local identity broker; it needs no app or model-specific client release.

`AppModelProvider` binds one installed app's reviewed Responses endpoint and
model list. New Responses-compatible services need a manifest declaration and
an app-owned setup UI, not another platform runner or picker branch.
"""

import asyncio
import base64
import copy
import hashlib
import hmac
import itertools
import json
import logging
import math
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import urlsplit

from app.manifest_contract import canonical_model_row
from app.storage_io import atomic_write


log = logging.getLogger(__name__)
# Model-registry diagnostics ride a dedicated child logger so lifespan wiring
# (main.py) can route them to the durable chat.log handler without also
# capturing unrelated provider logs. A child of `app.providers`, so records
# still propagate to stdout.
_model_registry_log = logging.getLogger(f"{__name__}.models")


# Known models per provider, ordered the same way the pickers display
# them. Listing known values lets the settings logic detect cross-provider
# model mismatches (e.g. the global file remembers a Codex model but a new
# chat starts on Claude) while live registry fetches remain the broader
# source of truth for newly released IDs.
KNOWN_MODELS = {
  "claude": [
    "claude-fable-5-1",
    "claude-fable-5",
    "claude-opus-5-6",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5",
    # Anthropic switched to dateless pinned IDs starting with 4.6. Keep only
    # provider-owned IDs here; migration 0056 rewrites obsolete platform IDs.
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-opus-4-5-20251101",
    "claude-sonnet-4-6",
    "claude-sonnet-4-5-20250929",
    "claude-haiku-4-5-20251001",
  ],
  "codex": [
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.3-codex-spark",
  ],
}

MODEL_LABELS = {
  "claude-fable-5-1": "Claude Fable 5.1",
}


# Optional model-specific effort capability overrides. Provider defaults remain
# the fallback, so adding a new model normally needs no entry. Add a row only
# when a model supports a narrower, reordered, or extended effort scale; the
# registry carries it to every shell/app picker as data. An empty scale means
# the model takes no effort setting at all, so pickers hide the control and the
# runner never sends one.
MODEL_EFFORT_LEVELS: dict[str, list[str]] = {
  # Anthropic rejects the effort parameter on these models. Live discovery
  # reads the same fact from the Models API capabilities; these rows keep the
  # offline fallback and the runner consistent with it.
  "claude-sonnet-4-5-20250929": [],
  "claude-haiku-4-5-20251001": [],
  # Keep the failure fallback aligned with Codex's shipped catalog. Live
  # discovery below carries each model's own advertised scale, so future
  # changes do not require a platform release.
  "gpt-6.2-sol": ["low", "medium", "high", "xhigh", "max", "ultra"],
  "gpt-6.1-terra": ["low", "medium", "high", "xhigh", "max", "ultra"],
  "gpt-5.6-sol": ["low", "medium", "high", "xhigh", "max", "ultra"],
  "gpt-5.6-terra": ["low", "medium", "high", "xhigh", "max", "ultra"],
  "gpt-5.6-luna": ["low", "medium", "high", "xhigh", "max"],
}

# Usable input context before the provider runtime compacts. Live Codex and
# Möbius catalogs override these values below; the exact map keeps empty chats
# honest when discovery is offline. Claude's model endpoint does not publish a
# context field, so its documented per-model limits live at this adapter seam.
MODEL_CONTEXT_WINDOWS: dict[str, int] = {
  "claude-fable-5-1": 1_000_000,
  "claude-fable-5": 1_000_000,
  "claude-opus-5-6": 1_000_000,
  "claude-opus-5-5": 1_000_000,
  "claude-opus-5": 1_000_000,
  "claude-opus-4-8": 1_000_000,
  "claude-opus-4-7": 1_000_000,
  "claude-opus-4-6": 1_000_000,
  "claude-opus-4-5-20251101": 200_000,
  "claude-sonnet-5": 1_000_000,
  "claude-sonnet-4-6": 1_000_000,
  "claude-sonnet-4-5-20250929": 200_000,
  "claude-haiku-4-5-20251001": 200_000,
  "gpt-6.2-sol": 475_000,
  "gpt-6.1-terra": 475_000,
  "gpt-5.6-sol": 258_400,
  "gpt-5.6-terra": 258_400,
  "gpt-5.6-luna": 258_400,
  "gpt-5.5": 258_400,
  "gpt-5.4": 258_400,
  "gpt-5.4-mini": 258_400,
  "gpt-5.3-codex-spark": 121_600,
}

# Runtime recovery defaults are intentionally independent of picker order.
# Fable is presented first in the interactive picker, but a stale/mismatched
# saved value must not silently opt an unattended retry into usage credits.
# Read them through default_model(), which follows a family past a retirement.
DEFAULT_MODELS = {
  "claude": "claude-opus-5-6",
  "codex": "gpt-6.2-sol",
}

# Curated first-run model visibility: the older models a new owner starts with
# hidden. Every other model is visible — including one a provider ships later,
# whether it arrives only through live discovery or is added to KNOWN_MODELS —
# so extending the offline fallback never hides a new model. The registry
# remains broader so an existing chat can keep rendering an older saved model
# and the owner can reveal any hidden row from Settings. An explicit owner
# preference (including an explicit empty hidden list) always wins.
DEFAULT_HIDDEN_MODELS: dict[str, frozenset[str]] = {
  "claude": frozenset({
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-opus-4-5-20251101",
    "claude-sonnet-4-5-20250929",
    "claude-haiku-4-5-20251001",
  }),
  "codex": frozenset({
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.3-codex-spark",
  }),
}

# Unattended work gets deliberately conservative provider-specific defaults,
# independent of the first model shown in the interactive chat picker.
DEFAULT_BACKGROUND_MODELS = {
  "claude": "claude-opus-5-6",
  "codex": "gpt-6.1-terra",
}

# Earlier built-in defaults that Settings saved as if the owner had picked them.
# List one only once its provider has retired it (claude-opus-4-8 is still
# offered): a listed model is replaced whenever the catalog has not been read
# yet, which would swap a model the owner may really have picked.
PAST_BACKGROUND_DEFAULTS = {"codex": frozenset({"gpt-5.6-terra"})}

# Initial effort when no global default exists. Aligns with the
# picker's middle option so new chats always render the picker with
# something selected — no error handling needed for "user sent without
# picking anything".
DEFAULT_EFFORT = "medium"


def _model_family(model_id: str) -> tuple[str, ...]:
  """A model id without its version: ``gpt-6.2-sol`` is ``("gpt", "sol")``."""
  return tuple(part for part in model_id.split("-") if part.isalpha())


def default_model(provider_id: str, *, background: bool = False) -> str | None:
  """The model to use on this provider when nobody chose one.

  Providers retire models without naming a successor. Once the catalog no
  longer lists the built-in default, the newest listed model of its family
  stands in (catalogs are ordered newest first). A family that is gone keeps
  the built-in default, so the run fails visibly rather than moving to another
  kind of model.
  """
  defaults = DEFAULT_BACKGROUND_MODELS if background else DEFAULT_MODELS
  preferred = defaults.get(provider_id)
  cached = _model_registry_cache.get(provider_id)
  if (
    preferred is None or cached is None
    # These catalogues declare their own current default.
    or isinstance(PROVIDERS.get(provider_id), (MobiusProvider, AppModelProvider))
  ):
    return preferred
  listed = [entry["id"] for entry in cached[1]]
  if preferred in listed:
    return preferred
  family = _model_family(preferred)
  return next((mid for mid in listed if _model_family(mid) == family), preferred)


def saved_background_model(provider_id: str, model: str | None) -> str | None:
  """A saved background model, with a retired built-in default replaced.

  Connecting a provider in Settings saves the default of that day, so such a
  value is Möbius's pick, not the owner's, and follows the default once the
  provider stops listing it. Any other model is the owner's and is returned as
  it is.
  """
  ours = (
    model == DEFAULT_BACKGROUND_MODELS.get(provider_id)
    or model in PAST_BACKGROUND_DEFAULTS.get(provider_id, ())
  )
  cached = _model_registry_cache.get(provider_id)
  if not ours or (cached and any(entry["id"] == model for entry in cached[1])):
    return model
  return default_model(provider_id, background=True)

_AGENT_SETTINGS_LOCK = threading.RLock()



# Claude Code features Möbius owns itself. Auto-memory keeps a parallel,
# unmanaged note store under the Claude login directory and injects its index
# into every Claude request; Möbius memory is the Memory app, so the CLI's own
# is disabled for every Claude process Möbius launches.
#
# A Möbius chat belongs to its owner whichever Claude sign-in is connected.
# Claude Code 2.1.341+ makes `claude -p` refuse to resume a session another
# account or API key started (a rolling change); after the owner reconnects
# with a different login, every resumed turn, fork and side question would
# fail. The account dialog opt-out lets those sessions continue.
CLAUDE_CLI_POLICY_ENV: dict[str, str] = {
  "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
  "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1",
}

class _SettingsOverride(Protocol):
  """Structural boundary for the Pydantic override accepted by this module."""

  def model_dump(self) -> dict[str, Any]:
    ...


def _model_belongs_to_other_provider(model: str, provider: str) -> bool:
  """True when another provider owns `model` and `provider` does not.

  Ownership is the (provider, model) pair: an id that two providers both list
  (an app declaration and Codex discovery, say) stays valid for each of them.
  Use this to reject cross-provider mismatches without blocking unknown /
  future model names — the SDK is the authority on what it accepts; we only
  intercept sending a Codex model to Claude or vice versa."""
  if model in known_model_ids(provider):
    return False
  for p in PROVIDERS:
    if p != provider and model in known_model_ids(p):
      return True
  return False


def _declared_model_ids(provider_ids: Iterable[str]) -> set[str]:
  """Built-in and declared ids of these providers, never discovered ones.

  The one collision rule for both the Möbius catalogue and app declarations:
  an id discovery also lists is shared by (provider, model), not a collision.
  """
  return {mid for pid in provider_ids
          for mid in known_model_ids(pid, include_discovered=False)}


def _load_agent_settings(data_dir: str) -> dict:
  """Loads agent settings from /data/shared/agent-settings.json."""
  with _AGENT_SETTINGS_LOCK:
    path = Path(data_dir) / "shared" / "agent-settings.json"
    if path.exists():
      try:
        settings = json.loads(path.read_text())
        return settings if isinstance(settings, dict) else {}
      except (ValueError, OSError):
        pass
    return {}


def provider_enabled(data_dir: str, provider_id: str) -> bool:
  """One default-on owner switch for any app-provided model connection."""
  return _provider_enabled(_load_agent_settings(data_dir), provider_id)


def _provider_enabled(settings: dict, provider_id: str) -> bool:
  enabled = settings.get("model_providers_enabled")
  if isinstance(enabled, dict) and isinstance(enabled.get(provider_id), bool):
    return enabled[provider_id]
  # Preserve the existing owner's choice when upgrading the first connector.
  if provider_id == "mobius":
    return settings.get("mobius_models_enabled") is not False
  return True


def mobius_models_enabled(data_dir: str) -> bool:
  """Compatibility reader for existing Möbius preferences."""
  return provider_enabled(data_dir, "mobius")


def hidden_model_ids(model_prefs: Any) -> list[str]:
  """Resolve model-picker visibility for an owner.

  Missing preferences use the curated starter set above. Once the owner saves
  Manage models, even ``{"hidden_ids": []}`` is explicit and means show all.
  """
  if isinstance(model_prefs, dict) and "hidden_ids" in model_prefs:
    raw = model_prefs.get("hidden_ids")
    return [entry for entry in (raw or []) if isinstance(entry, str)]
  return [
    model_id
    for provider_id, models in KNOWN_MODELS.items()
    for model_id in models
    if model_id in DEFAULT_HIDDEN_MODELS.get(provider_id, frozenset())
  ]


RECENT_MODEL_LIMIT = 20


def recent_model_ids(model_prefs: Any) -> list[str]:
  """Models used in admitted owner sends, newest first; stale ids are safe."""
  raw = model_prefs.get("recent_ids", []) if isinstance(model_prefs, dict) else []
  if not isinstance(raw, list):
    return []
  return list(dict.fromkeys(
    model_id for model_id in raw
    if isinstance(model_id, str) and model_id
  ))[:RECENT_MODEL_LIMIT]


def remember_recent_model(model_prefs: Any, model_id: str) -> dict:
  """Move a used model to the front without changing visibility."""
  prefs = dict(model_prefs) if isinstance(model_prefs, dict) else {}
  prefs["recent_ids"] = [
    model_id, *(old for old in recent_model_ids(prefs) if old != model_id)
  ][:RECENT_MODEL_LIMIT]
  return prefs


def known_model_ids(
  provider_id: str, *, include_discovered: bool = True,
) -> list[str]:
  """Accepted identities, including newly discovered native-provider models.

  Catalog expiry and availability govern discovery, not ownership: the last
  served catalog is reused without I/O, and offline identities stay when a
  live catalog is partial. App providers retain their declaration as
  authority. Discovery lives only in this process's memory, so after a
  restart a discovered id is unknown here until the model list is fetched
  again; meanwhile the provider saved on the chat, and the provider the
  picker sends with every pick, carry the pair. ``include_discovered=False``
  gives only the built-in and declared ids, which do not depend on timing:
  for an app provider, its accepted declaration without the owner's chosen
  models or the models the app added at runtime, which yield to every
  declaration.
  """
  provider = PROVIDERS.get(provider_id)
  if isinstance(provider, AppModelProvider) and not include_discovered:
    return [model["id"] for model in provider.accepted_declaration["models"]]
  if isinstance(provider, (MobiusProvider, AppModelProvider)):
    return ([model["id"] for model in provider.declaration["models"]]
            + list(provider.declaration.get("replacements", {})))
  if not include_discovered:
    return list(KNOWN_MODELS.get(provider_id, []))
  cached = _model_registry_cache.get(provider_id)
  discovered = [entry["id"] for entry in cached[1]] if cached else []
  return list(dict.fromkeys([*KNOWN_MODELS.get(provider_id, []), *discovered]))


def skills_enabled(data_dir: str) -> bool:
  """Whether the owner opted in to provider-native skills and settings.

  Reads the `skills_enabled` flag from /data/shared/agent-settings.json. On
  Codex it mirrors the shared skills into native discovery (codex_skills); on
  Claude it loads the owner's user and project settings and the skills those
  folders carry. Claude's bundled skills are never offered, and Möbius lists
  its own either way. Absent or malformed reads as off.
  """
  return bool(_load_agent_settings(data_dir).get("skills_enabled") is True)


# The compaction limits the owner may choose, in tokens. Claude Code accepts
# 100k and up; no Claude model has a window above 1M.
CLAUDE_COMPACT_WINDOW_MIN = 100_000
CLAUDE_COMPACT_WINDOW_MAX = 1_000_000


def claude_compact_window(data_dir: str) -> int | None:
  """The context size at which the owner wants Claude chats compacted.

  None leaves Anthropic's own default, which it adjusts remotely. An absent or
  out-of-range value reads as None, so a bad file never changes compaction.
  """
  value = _load_agent_settings(data_dir).get("claude_compact_window")
  if type(value) is not int:
    return None
  in_range = CLAUDE_COMPACT_WINDOW_MIN <= value <= CLAUDE_COMPACT_WINDOW_MAX
  return value if in_range else None


# Anthropic's default compaction size, used until Claude Code reports the
# current one after a reply. Anthropic adjusts it remotely, per model, and
# rarely, so a reported size is not asked for again within the hour.
CLAUDE_DEFAULT_COMPACT_WINDOW = 400_000
_COMPACT_WINDOW_RECHECK_SECONDS = 60 * 60
# model -> (reported size, time.monotonic() of the report)
_reported_compact_windows: dict[str, tuple[int, float]] = {}


def remember_default_compact_window(model: str, window: int) -> None:
  """Keep the default compaction size Claude Code reported for ``model``."""
  _reported_compact_windows[model] = (window, time.monotonic())


def default_compact_window_is_recent(model: str) -> bool:
  """Whether ``model``'s reported default is new enough not to ask again."""
  reported = _reported_compact_windows.get(model)
  return (
    reported is not None
    and time.monotonic() - reported[1] < _COMPACT_WINDOW_RECHECK_SECONDS
  )


def _with_compact_windows(
  data_dir: str, entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
  """Claude's models with the size at which their chats compact now."""
  chosen = claude_compact_window(data_dir)

  def compact_window(entry: dict[str, Any]) -> int:
    reported, _ = _reported_compact_windows.get(
      entry["id"], (CLAUDE_DEFAULT_COMPACT_WINDOW, 0.0),
    )
    limit = chosen or reported
    return min(limit, entry["context_window"])

  return [
    {**entry, "compact_window": compact_window(entry)}
    if entry.get("context_window") else entry
    for entry in entries
  ]


def write_agent_settings(data_dir: str, settings: dict) -> bool:
  """Persists `settings` to /data/shared/agent-settings.json.

  Returns True on success, False on disk/permission failure. The
  caller is responsible for retry / re-marking the source as dirty
  so the mirror isn't silently lost.
  """
  path = Path(data_dir) / "shared" / "agent-settings.json"
  with _AGENT_SETTINGS_LOCK:
    try:
      atomic_write(path, json.dumps(settings, indent=2) + "\n")
      return True
    except OSError:
      return False


def update_agent_settings(data_dir: str, updater) -> bool:
  """Atomically read, mutate, and replace the shared agent settings.

  ``write_agent_settings`` is safe for a full-document replacement, but a
  caller performing its own read followed by a write can still lose a racing
  update. Merge-style callers use this helper so their read and atomic replace
  happen under one process-wide lock.

  Returns False, leaving the file untouched, when it exists but cannot be read
  as a JSON object. Starting from an empty document would replace the owner's
  other choices (a ``"forever"`` tool-output retention among them) with this
  one patch.
  """
  with _AGENT_SETTINGS_LOCK:
    path = Path(data_dir) / "shared" / "agent-settings.json"
    try:
      current = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
      current = {}
    except (OSError, ValueError):
      current = None
    if not isinstance(current, dict):
      log.warning("cannot read %s; leaving it unchanged", path)
      return False
    updated = updater(dict(current))
    if updated is None:
      updated = current
    return write_agent_settings(data_dir, updated)


def forget_app_model_connection_settings(data_dir: str, app_id: int) -> bool:
  """Drop the owner's background-agent row, helper choice and on/off switch
  for an app's model connection.

  App ids are reused after a hard delete; a later app that declares a model
  provider must not inherit this one's priority, model or switch.
  """
  provider_id = f"app-{app_id}"

  def forget(current: dict) -> dict:
    background = current.get("background_agents")
    if isinstance(background, dict) and isinstance(background.get("providers"), list):
      current["background_agents"] = {**background, "providers": [
        row for row in background["providers"]
        if not (isinstance(row, dict) and row.get("provider") == provider_id)
      ]}
    for name in ("model_providers_enabled", "helper_agents"):
      choices = current.get(name)
      if isinstance(choices, dict):
        current[name] = {
          key: value for key, value in choices.items() if key != provider_id
        }
    return current

  return update_agent_settings(data_dir, forget)


# A chat, its branches and the next-chat default all copy the same choice.
CHAT_MODEL_KEYS = ("model", "model_installation", "effort", "effort_by_provider")


def model_installation(provider: str | None) -> str | None:
  """Capture the installation only on a new pick, never to repair a saved one."""
  adapter = PROVIDERS.get(provider)
  return adapter.model_installation if isinstance(adapter, AppModelProvider) else None


def effective_agent_settings(
  data_dir: str,
  chat_overrides: _SettingsOverride | dict[str, Any] | None = None,
  provider: str | None = None,
  *,
  file_layer: dict | None = None,
) -> dict:
  """Merge per-chat choices on top of the owner's latest picker choices.

  Layer order (later wins per key):
    1. Hard-coded effort seed (medium). There is intentionally no model seed:
       until the owner picks a model, ``model`` remains ``None`` and chat-turn
       admission refuses to start provider work.
    2. Global file at /data/shared/agent-settings.json.
    3. Per-chat overrides from Chat.agent_settings_json.

  Provider-aware filtering resolves a saved model that belongs to the other
  provider to ``None``. That unresolved state is deliberate: the picker can
  ask for a valid choice instead of either SDK silently substituting one.

  The picker snapshot keys are CHAT_MODEL_KEYS. Installation is always
  resolved together with its model, never merged across choices.
  """
  prov = provider or "claude"
  if chat_overrides is None:
    overrides = None
  elif hasattr(chat_overrides, "model_dump"):
    overrides = chat_overrides.model_dump()
  else:
    overrides = dict(chat_overrides)
  merged = {
    "model": None,
    "effort": DEFAULT_EFFORT,
  }
  # File layer: only carry the model if it belongs to this provider.
  # Effort is provider-agnostic so it always carries. Also carry the
  # per-provider effort memory so the picker can restore it on
  # provider switch — without this, a brand-new empty chat would lose
  # the user's previously-picked Claude effort the moment they
  # switched to Codex in the panel (and vice versa).
  file_layer = file_layer if file_layer is not None else _load_agent_settings(data_dir)
  if file_layer.get("effort") is not None:
    merged["effort"] = file_layer["effort"]
  if file_layer.get("effort_by_provider") is not None:
    merged["effort_by_provider"] = file_layer["effort_by_provider"]
  # The model and installation come from one layer. In particular a
  # pre-upgrade chat never borrows a newer global pick's installation.
  choice = overrides if overrides and "model" in overrides else file_layer
  model = choice.get("model")
  if isinstance(model, str) and model and not _model_belongs_to_other_provider(model, prov):
    merged["model"] = model
  if overrides:
    merged.update({
      k: v for k, v in overrides.items()
      if k not in ("model", "model_installation") and v is not None
    })
  adapter = PROVIDERS.get(prov)
  if prov.startswith("app-"):
    installation = choice.get("model_installation")
    if installation:
      merged["model_installation"] = installation
    if (not isinstance(adapter, AppModelProvider) or adapter.model_installation != installation
        or not _provider_enabled(file_layer, prov)):
      merged["model"], merged["effort"] = None, None
      return merged
  if adapter is not None:
    merged["model"], merged["effort"] = adapter.resolve_selection(
      merged["model"], merged["effort"],
    )
  return merged


def snapshot_chat_agent_settings(
  data_dir: str,
  provider: str,
  *,
  model: str | None = None,
  effort: str | None = None,
  fallback_model: str | None = None,
  file_layer: dict | None = None,
) -> dict | None:
  """Freeze one coherent, explicit runtime choice onto a new chat.

  Chat rows must not depend indefinitely on the mutable owner-settings file:
  once a model has been selected, creation snapshots that model and the effort
  fields beside it. ``None`` is returned only when neither an explicit/global
  choice nor the caller's deliberate fallback exists — the narrow first-install
  state where the owner's first chat must show the picker.

  A provider-specific creator (app chat, delegation, unattended follow-up)
  supplies its own fallback model so it can never manufacture a model-less
  chat. Native providers may accept unknown future IDs; service-owned and
  app-declared catalogues require current membership. Known cross-provider
  IDs fail instead of being silently rewritten.
  """
  sync_app_model_providers(data_dir)
  if provider not in PROVIDERS:
    raise ValueError(f"unknown provider: {provider}")
  chosen_model = model.strip() if isinstance(model, str) and model.strip() else None
  if chosen_model and _model_belongs_to_other_provider(chosen_model, provider):
    raise ValueError("The selected model does not belong to that provider.")

  overrides: dict[str, Any] = {}
  if chosen_model is not None:
    overrides["model"] = chosen_model
    if installation := model_installation(provider):
      overrides["model_installation"] = installation
  if isinstance(effort, str) and effort.strip():
    overrides["effort"] = effort.strip()
  effective = effective_agent_settings(
    data_dir, overrides or None, provider=provider, file_layer=file_layer,
  )
  if isinstance(PROVIDERS[provider], (MobiusProvider, AppModelProvider)) and chosen_model and not effective.get("model"):
    return None
  if not effective.get("model") and fallback_model and provider.startswith("app-"):
    # A provider-specific creator explicitly chose this provider's default.
    effective["model_installation"] = model_installation(provider)
  chosen_model = effective.get("model") or fallback_model
  if not isinstance(chosen_model, str) or not chosen_model.strip():
    return None
  chosen_model = chosen_model.strip()
  if _model_belongs_to_other_provider(chosen_model, provider):
    raise ValueError("The selected model does not belong to that provider.")

  return _chat_settings_snapshot(chosen_model, effective)


def _chat_settings_snapshot(model: str, settings: dict) -> dict:
  snapshot = {k: settings[k] for k in CHAT_MODEL_KEYS if settings.get(k) is not None}
  snapshot["model"] = model
  return snapshot


def snapshot_owner_chat_choice(
  data_dir: str,
  configured_provider: str | None = None,
  *,
  allow_unselected: bool = False,
) -> tuple[str, dict | None]:
  """Freeze provider and model from one picker revision for a new owner chat.

  Resolving the provider and snapshotting the model each used to read the
  settings file, so a pick landing between the two reads could split a valid
  pair, especially for a future model absent from the offline catalog. The
  file is read once here (``atomic_write`` makes one read a whole revision)
  and that dict feeds both steps. No lock is held: the app registry refresh is
  a database read and the provider checks read sign-in files.
  """
  sync_app_model_providers(data_dir)
  settings = _load_agent_settings(data_dir)
  provider = owner_default_provider(data_dir, configured_provider, settings=settings)
  model = settings.get("model")
  if isinstance(model, str) and model.strip() and (
    settings.get("provider") == provider or provider.startswith("app-")
  ):
    # Freeze the actual pick, not a fallback. As on an existing chat, display
    # and send check whether this pair is still available.
    effective = effective_agent_settings(data_dir, provider=provider, file_layer=settings)
    snapshot = effective if effective["model"] else settings
    return provider, _chat_settings_snapshot(model.strip(), snapshot)
  return provider, snapshot_chat_agent_settings(
    data_dir, provider,
    fallback_model=None if allow_unselected or provider.startswith("app-") else default_model(provider),
    file_layer=settings,
  )


def _background_default_choice(
  provider: str,
  *,
  enabled: bool = False,
  model: str | None = None,
) -> dict:
  return {
    "provider": provider,
    "model": model if model is not None else default_model(provider, background=True),
    "effort": DEFAULT_EFFORT,
    "enabled": enabled,
  }


def _clean_background_choice(
  raw: Any,
  fallback_provider: str | None = None,
  *,
  include_enabled: bool = False,
) -> dict | None:
  if not isinstance(raw, dict):
    return None
  provider = raw.get("provider")
  if provider not in PROVIDERS:
    provider = fallback_provider if fallback_provider in PROVIDERS else None
  if provider not in PROVIDERS:
    return None
  out: dict[str, Any] = {"provider": provider}
  raw_model = raw.get("model")
  if isinstance(raw_model, str) and raw_model.strip():
    model = raw_model.strip()
    if _model_belongs_to_other_provider(model, provider):
      model = default_model(provider, background=True)
  else:
    model = None
  out["model"] = saved_background_model(provider, model)
  effort = raw.get("effort")
  out["effort"] = effort.strip() if isinstance(effort, str) and effort.strip() else None
  if include_enabled:
    out["enabled"] = raw.get("enabled") is not False
  return out


def _clean_helper_agents(raw: Any) -> dict[str, dict]:
  """Valid ``helper_agents`` rows keyed by provider; unknown ones are dropped."""
  rows: dict[str, dict] = {}
  for provider, choice in (raw.items() if isinstance(raw, dict) else ()):
    if provider not in PROVIDERS or not isinstance(choice, dict):
      continue
    model, effort = (
      value.strip() or None if isinstance(value, str) else None
      for value in (choice.get("model"), choice.get("effort"))
    )
    if model and _model_belongs_to_other_provider(model, provider):
      model = None
    rows[provider] = {
      "enabled": choice.get("enabled") is not False, "model": model, "effort": effort,
    }
  return rows


def helper_agent_settings(data_dir: str) -> dict[str, dict]:
  """The owner's choices for helpers an agent starts, keyed by provider.

  Stored in agent-settings.json under ``helper_agents``. A provider without a
  row is available and uses the calling chat's model and effort; None in a row
  means the same for that one value.
  """
  sync_app_model_providers(data_dir)
  return _clean_helper_agents(_load_agent_settings(data_dir).get("helper_agents"))


def import_subagents_app_choices(data_dir: str, config: Any) -> bool:
  """Carry the retired Subagents app's saved choices into Settings, once.

  Any ``helper_agents`` value, an empty one included, means Settings already
  owns these choices and the app's copy is history.
  """
  saved = config.get("providers") if isinstance(config, dict) else None
  if not isinstance(saved, dict) and isinstance(config, dict) and config:
    # The app's first settings covered Codex alone, at the top level.
    saved = {"codex": {
      "enabled": config.get("enabled"), "default_model": config.get("default"),
    }}
  if not isinstance(saved, dict) or "helper_agents" in _load_agent_settings(data_dir):
    return False
  rows = _clean_helper_agents({
    provider: {
      "enabled": row.get("enabled"),
      "model": row.get("default_model"),
      "effort": row.get("default_effort"),
    }
    for provider, row in saved.items() if isinstance(row, dict)
  })
  return update_agent_settings(
    data_dir, lambda current: {"helper_agents": rows, **current},
  )


def background_agent_settings(data_dir: str, default_provider: str | None = None) -> dict:
  """Return the system-level background provider choices.

  Stored in /data/shared/agent-settings.json under:
    {
      "background_agents": {
        "providers": [
          {"provider": "claude", "model": "...", "effort": "...", "enabled": true},
          {"provider": "codex", "model": "...", "effort": "...", "enabled": true}
        ],
      }
    }

  `providers` is the single source of truth: one default per
  provider, plus enabled/order for quota fallback. When the setting is absent,
  only the resolved provider is enabled until the owner opts additional
  providers in.
  """
  sync_app_model_providers(data_dir)
  provider = default_provider if default_provider and provider_selectable(data_dir, default_provider) else DEFAULT_PROVIDER
  file_layer = _load_agent_settings(data_dir)
  raw = file_layer.get("background_agents")
  bg = raw if isinstance(raw, dict) else {}
  rows: list[dict[str, Any]] = []
  seen: set[str] = set()

  def add_row(choice: dict | None, *, enabled_default: bool) -> None:
    if choice is None:
      return
    provider_id = choice["provider"]
    if provider_id in seen or not provider_selectable(data_dir, provider_id):
      return
    row = dict(choice)
    row["model"] = row.get("model")
    row["effort"] = row.get("effort") or DEFAULT_EFFORT
    row["enabled"] = (
      bool(row.get("enabled"))
      if "enabled" in row
      else enabled_default
    )
    rows.append(row)
    seen.add(provider_id)

  raw_rows = bg.get("providers")
  if isinstance(raw_rows, list):
    for raw_choice in raw_rows:
      add_row(
        _clean_background_choice(raw_choice, include_enabled=True),
        enabled_default=True,
      )

  if not rows:
    add_row(
      _background_default_choice(
        provider,
        enabled=True,
      ),
      enabled_default=True,
    )

  for provider_id in PROVIDERS:
    if provider_id not in seen and provider_selectable(data_dir, provider_id):
      rows.append(
        _background_default_choice(
          provider_id,
          enabled=False,
          model=default_model(provider_id, background=True),
        )
      )

  enabled_rows = [dict(row) for row in rows if row.get("enabled") is not False]
  if not enabled_rows:
    rows = [
      {**row, "enabled": row["provider"] == provider}
      for row in rows
    ]
    enabled_rows = [dict(row) for row in rows if row.get("enabled") is not False]

  primary = {k: v for k, v in enabled_rows[0].items() if k != "enabled"}
  fallback = (
    {k: v for k, v in enabled_rows[1].items() if k != "enabled"}
    if len(enabled_rows) > 1 else None
  )
  return {"providers": rows, "primary": primary, "fallback": fallback}


def get_skill_path() -> Path | None:
  """Resolves the agent skill file location. Single source of truth.

  `chat.py` and the SDK runners (`claude_sdk_runner.py`,
  `codex_sdk_runner.py`) all call this. The constitution belongs to the
  platform checkout rather than per-instance data, so the checkout-relative
  copy is authoritative in the normal runtime. The image-baked copy is only a
  degraded-boot fallback for runs without `/data/platform`. Returns None if
  neither exists (callers handle skill-less startup gracefully).
  """
  # The CONSTITUTION (core.md) is the system prompt. The detailed how-to
  # skills it points to live agent-editable under /data/shared/skills/
  # (seeded by init_skills.py). Resolve relative to this module so the live
  # /data/platform clone and ordinary local checkouts each use their own
  # tracked constitution. /app/skill remains the immutable baked fallback.
  repo = Path(__file__).parent.parent.parent / "skill"
  candidates = [
    repo / "core.md",
    Path("/app/skill/core.md"),
  ]
  return next((p for p in candidates if p.exists()), None)


def get_skill_origin(path: Path | None = None) -> str:
  """Classify the resolved constitution for owner-facing observability."""
  resolved = get_skill_path() if path is None else path
  if resolved is None:
    return "missing"
  if resolved == Path("/app/skill/core.md"):
    return "baked_fallback"
  return "platform"


class BaseProvider:
  """Identity + auth surface shared by every provider.

  Every provider needs a display name, an auth preflight, and a base
  environment dict; both live providers (Claude and Codex) run through
  the Agent SDK and hand `build_env` straight to their SDK runner.
  """

  # Display name shown in the setup wizard.
  name: str = ""
  # CLI command name (used to check if the CLI is installed).
  cli_cmd: str = ""
  # Subdirectory under /data/cli-auth/ where credentials are stored.
  auth_dir: str = ""
  runtime_kind: Literal["claude_sdk", "codex_sdk"] | None = None
  # Provider-wide switch boundary; model catalogs can advertise narrower scales.
  switch_efforts: frozenset[str] = frozenset()

  def resolve_selection(
    self, model: str | None, effort: str | None,
  ) -> tuple[str | None, str | None]:
    """The model and effort a turn actually runs with; saved state is unchanged.

    Native providers take the saved choice as is; providers with a declared
    catalogue hold it to what that catalogue offers.
    """
    return model, effort

  def searches_tools(self, model: str | None) -> bool:
    """Whether the engine can defer tools for this model behind a tool search.

    When it cannot, every offered tool's full definition is in every request,
    so installed apps' tools are offered through ``app_tool`` instead.
    """
    return True

  def engine_home(self, data_dir: str) -> Path:
    """The engine's own home (Claude config dir or CODEX_HOME) for this provider."""
    return Path(data_dir) / "cli-auth" / self.auth_dir

  def check_auth(self, data_dir: str) -> str | None:
    """Returns an error message if not authenticated, None if ok."""
    return None

  async def ensure_auth(self, data_dir: str) -> None:
    """Pre-turn auth preparation hook. No-op by default.

    Providers whose runtime reads a credential file that can go stale
    mid-turn override this to refresh it before the turn starts. Best
    effort by contract — a failure here must never block the turn.
    """
    return None

  def build_env(
    self,
    base_env: dict[str, str],
    data_dir: str,
    chat_id: str | None = None,
  ) -> dict[str, str]:
    """Returns the subprocess env (credentials path, per-chat
    agent-browser session) the runtime — SDK or subprocess — inherits.

    Each provider shapes a different set of variables (Claude needs
    `CLAUDE_CONFIG_DIR`; Codex needs `CODEX_HOME`; both inherit the
    per-chat `AGENT_BROWSER_SESSION` when a chat id is available), so
    subclasses always override. Raises on the base
    class to make a missing override loud instead of silently passing
    an unshaped env to the runtime.
    """
    raise NotImplementedError

  def codex_config_overrides(self) -> list[str]:
    return []

  def measured_run_accounting(
    self, cost_usd: float | None, usage: dict | None,
  ) -> tuple[float | None, dict | None]:
    """The run cost and usage this provider's engine truthfully measured.

    Recorded as-is by default; `None` means unknown and is omitted from display.
    """
    return cost_usd, usage

  async def fetch_models(self, data_dir: str) -> list[Any]:
    """Return the provider's live or declared catalog before normalization."""
    raise NotImplementedError


class ClaudeProvider(BaseProvider):
  """Claude Code via the Anthropic Agent SDK.

  Chat turns run through `app.claude_sdk_runner` — there is no
  subprocess fallback. The CLI binary stays pinned in the Dockerfile
  because `routes/auth.py` extracts PKCE OAuth constants from it, but
  it is no longer spawned for chat traffic.
  """

  name = "Claude Code"
  cli_cmd = "claude"
  auth_dir = "claude"
  runtime_kind = "claude_sdk"
  switch_efforts = frozenset({
    "low", "medium", "high", "xhigh", "max", "ultracode",
  })

  async def fetch_models(self, data_dir: str) -> list[Any]:
    return await _fetch_claude_models(data_dir)

  def check_auth(self, data_dir):
    creds = Path(data_dir) / "cli-auth" / "claude" / ".credentials.json"
    try:
      raw = _read_claude_credentials(creds) if creds.exists() else {}
    except (OSError, ValueError):  # also an int past Python's digit limit
      raw = None
    if isinstance(raw, dict) and "claudeAiOauth" not in raw:
      # No file, or one a disconnect left with only MCP sign-ins.
      return (
        "Not signed in. Open Settings and connect "
        "under AI provider."
      )
    oauth = raw.get("claudeAiOauth") if isinstance(raw, dict) else None
    if isinstance(oauth, dict):
      access_token = oauth.get("accessToken")
      refresh_token = oauth.get("refreshToken")
      expires_at = _finite_number(oauth.get("expiresAt"))
      refresh_expires_at = _claude_login_end_ms(oauth.get("refreshTokenExpiresAt"))
      now_ms = time.time() * 1000
      access_is_current = (
        isinstance(access_token, str)
        and bool(access_token.strip())
        and expires_at is not None
        and expires_at - now_ms >= _CLAUDE_TOKEN_REFRESH_MARGIN_MS
      )
      # The CLI's storage and display rule counts an end outside the range
      # it accepts as no end (its own usability check would count it as
      # ended). Möbius follows the storage rule and lets the refresh decide;
      # a successful refresh then drops the bad end.
      refresh_expiry_is_current = (
        refresh_expires_at is None or refresh_expires_at > now_ms
      )
      can_refresh = (
        isinstance(refresh_token, str)
        and bool(refresh_token.strip())
        and refresh_expiry_is_current
      )
      if access_is_current or can_refresh:
        return None
    return (
      "Claude sign-in is incomplete or expired. Open Settings and "
      "reconnect under AI provider."
    )

  async def ensure_auth(self, data_dir: str) -> None:
    """Refresh the Claude OAuth token before a chat turn, if expired.

    The intermittent "401 Invalid authentication credentials" on a fresh
    chat send had two compounding causes: (1) the chat preflight only
    checked the credentials file *exists*, never its `expiresAt`, so an
    expired token reached the CLI; (2) the CLI then refreshes mid-turn,
    and because Anthropic rotates the single-use refresh token, a
    concurrent model-registry refresh could consume the token out from
    under the CLI → 401. Refreshing here (sharing `_claude_refresh_lock`
    with the registry path) serializes the two in-process refreshers and
    removes the at-spawn-expired case by handing the CLI a fresh token. It
    does NOT cover a turn that outlives the token: the token is only
    refreshed within the 60s margin, so a multi-minute build can still cross
    an expiry mid-turn, and the CLI's own refresh then runs outside this
    lock by design (raise `_CLAUDE_TOKEN_REFRESH_MARGIN_MS` above the longest
    expected turn to close that remainder too).

    Best effort by the BaseProvider contract: if the refresh endpoint is
    briefly unreachable we log and proceed — the CLI can still attempt its
    own refresh, and a genuinely dead refresh token surfaces through the
    normal turn-error path (which prompts the user to reconnect) rather
    than blocking every turn here.
    """
    try:
      await claude_access_token(data_dir)
    except Exception as exc:  # noqa: BLE001 - best-effort; never block a turn
      log.warning("claude pre-turn token refresh failed: %s", exc)

  def build_env(
    self,
    base_env: dict[str, str],
    data_dir: str,
    chat_id: str | None = None,
  ) -> dict[str, str]:
    env = dict(base_env)
    creds = Path(data_dir) / "cli-auth" / "claude" / ".credentials.json"
    if creds.exists():
      env["CLAUDE_CONFIG_DIR"] = str(creds.parent)
    env.update(CLAUDE_CLI_POLICY_ENV)
    compact_window = claude_compact_window(data_dir)
    if compact_window is not None:
      # Outranks Anthropic's remote default; Claude Code caps it at the
      # model's real window, so smaller models are unaffected.
      env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(compact_window)
    # Per-chat agent-browser session.  Every agent-browser invocation
    # spawned by the SDK runner picks up AGENT_BROWSER_SESSION via env,
    # so each chat gets its own isolated Chrome instance and they
    # don't fight over the "default" session when building in
    # parallel.  The session is torn down by chat.py in the finally
    # block.
    if chat_id:
      env["AGENT_BROWSER_SESSION"] = f"chat-{chat_id}"
    # A codex process started from a Claude turn inherits THIS environment and
    # reads its credentials from CODEX_HOME, which otherwise only
    # CodexProvider.build_env sets. Left unset it falls back to the empty
    # default config and fails with a 401, so point it at the shared codex auth
    # dir (only when codex is actually connected).
    codex_auth = Path(data_dir) / "cli-auth" / "codex" / "auth.json"
    if codex_auth.exists():
      env["CODEX_HOME"] = str(codex_auth.parent)
    return env


# Möbius owns helpers for every provider (``spawn_agent`` on the control
# server), so every Codex launch switches Codex's own sub-agent tools off.
# ``agents.enabled=false`` is the switch that wins: without it a model catalog
# entry's ``multi_agent_version`` (bundled models say "v2") re-enables the
# ``collaboration.*`` tools regardless of the feature flags. The v2 feature
# outranks that switch in turn, so it must stay off too.
CODEX_NATIVE_HELPERS_OFF = (
  "agents.enabled=false",
  "features.multi_agent=false",
  "features.multi_agent_v2.enabled=false",
)

# Text Codex writes for OpenAI's own models, left out for every other model on
# its engine: how to ask for sandbox escalation (these runs have full access),
# and Codex's bundled skills (its image generator, OpenAI's docs, its skill
# installer). The shared Möbius skills stay in the same native list.
CODEX_FOREIGN_MODEL_TEXT_OFF = (
  "include_permissions_instructions=false",
  "skills.bundled.enabled=false",
)

# Codex has no tool allow-list (no single `tools=[]` flag): a built-in tool
# stays on until it is switched off, and Codex refuses to start on a switch it
# does not know (0.180; test_codex_sdk_contract.py starts it with every one we
# pass). Tool-less runs (compaction, and session forks for /btw and
# Agent Coaching) pass CODEX_TOOLS_OFF last, so it wins over a provider's own
# settings (the Möbius subscription turns web search on for chats).
#
# Traced on Codex 0.180.0 with the fork's MCP-isolation, native-helper and
# tool-off overrides against a local fake Responses endpoint. Code-mode
# models (gpt-5.6-sol, gpt-6-sol and gpt-6.2-sol) send their functions via
# additional_tools; exec still fails with "code-mode host is disabled".
# A non-code-mode model (gpt-5.5) advertises apply_patch and tool_search
# for deferred user messaging; the read-only sandbox rejects patch writes.
# No shell, browser, web search, image, helper-agent or MCP tools were
# advertised in the trace. All switches below were known and off.
#
# Re-trace the same way before changing CODEX_TOOLS_OFF_VERIFIED_FOR, reading
# both `tools` and any `additional_tools` input item. A test fails while it
# differs from the Dockerfile's CODEX_VERSION, and session forks refuse to run
# unless Codex reports every feature below as known and off.
CODEX_TOOLS_OFF_VERIFIED_FOR = "0.180.0"
CODEX_TOOL_FEATURES_OFF = (
  "shell_tool",
  "apps",
  "browser_use",
  "browser_use_external",
  "browser_use_full_cdp_access",
  "computer_use",
  "image_generation",
  "goals",
  "view_image",
  "sleep_tool",
  "code_mode_host",
  # Offers a plugin-install tool when plugins are on.
  "tool_suggest",
)
CODEX_TOOLS_OFF = (
  *(f"features.{name}=false" for name in CODEX_TOOL_FEATURES_OFF),
  'web_search="disabled"',
  # Skills need file reads, so their instructions would be prompt cost only.
  "skills.include_instructions=false",
)


class CodexProvider(BaseProvider):
  """OpenAI Codex provider.

  Live chat runs through the Codex Agent SDK (`codex_sdk_runner`); this
  class shapes identity, auth, and the subprocess env (`CODEX_HOME`, optional
  connected Claude credentials for reverse delegation, plus the per-chat
  agent-browser session).
  """

  name = "Codex"
  cli_cmd = "codex"
  auth_dir = "codex"
  runtime_kind = "codex_sdk"
  # Newer catalogs extend ReasoningEffort with max/ultra and, from 0.177.3,
  # the long-running `persistent` level. Preserve those picker-valid levels
  # at the atomic switch boundary too.
  switch_efforts = frozenset({
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra",
    "persistent",
  })

  async def fetch_models(self, data_dir: str) -> list[Any]:
    return await _fetch_codex_models(data_dir)

  def check_auth(self, data_dir):
    creds = Path(data_dir) / "cli-auth" / "codex" / "auth.json"
    if not creds.exists():
      return (
        "Not signed in to Codex. Open Settings and connect "
        "under AI provider."
      )
    return None

  def build_env(
    self,
    base_env: dict[str, str],
    data_dir: str,
    chat_id: str | None = None,
  ) -> dict[str, str]:
    env = dict(base_env)
    env["CODEX_HOME"] = str(Path(data_dir) / "cli-auth" / "codex")
    # Symmetric with ClaudeProvider's CODEX_HOME handoff: when Claude is
    # connected, a Codex turn that deliberately delegates through
    # `claude -p ...` inherits the right credential directory instead of
    # falling back to an empty default. The provider skill/prompt owns when to
    # delegate; this layer owns making the authenticated subprocess possible.
    claude_creds = (
      Path(data_dir) / "cli-auth" / "claude" / ".credentials.json"
    )
    if claude_creds.exists():
      env["CLAUDE_CONFIG_DIR"] = str(claude_creds.parent)
      env.update(CLAUDE_CLI_POLICY_ENV)
    # Match Claude's per-chat agent-browser isolation. Without this, Codex
    # turns that invoke `agent-browser` all attach to the CLI's global
    # "default" session; a browser launched by one Codex chat can then leak
    # viewport, tabs, and profile choice into another, and chat.py's
    # terminal `agent-browser --session chat-<id> close` misses the live
    # default session.
    if chat_id:
      env["AGENT_BROWSER_SESSION"] = f"chat-{chat_id}"
    return env


def _write_responses_catalog(
  path: Path, declaration: dict[str, Any], *, broker: bool = False,
) -> None:
  """Build Codex's model catalog from a reviewed app declaration."""
  template = json.loads(MobiusProvider._catalog_path().read_text())["models"][0]
  catalog = []
  for priority, model in enumerate(declaration["models"], start=1):
    efforts = model.get("effort_levels", ["low", "medium", "high"])
    row = dict(template)
    row.update({
      "slug": model["id"],
      "display_name": model["label"],
      "description": declaration["name"],
      "priority": priority,
      "context_window": model.get("context_window", 128_000),
      "max_context_window": model.get("context_window", 128_000),
      "auto_compact_token_limit": model.get("auto_compact_token_limit"),
      "input_modalities": model.get("input_modalities", ["text"]),
      "supports_reasoning_summaries": broker,
      "supports_reasoning_summary_parameter": broker,
      "supported_reasoning_levels": [
        {"effort": effort, "description": effort.title()} for effort in efforts
      ],
      "default_reasoning_level": model.get("default_effort") or (
        "medium" if "medium" in efforts else efforts[0] if efforts else "none"
      ),
    })
    if broker:
      for field in ("supports_parallel_tool_calls", "supports_search_tool",
                    "supports_image_detail_original", "supports_reasoning_summaries"):
        row[field] = model.get(field, False)
      row["supports_reasoning_summary_parameter"] = row["supports_reasoning_summaries"]
    catalog.append(row)
  atomic_write(path, json.dumps({"models": catalog}))


class MobiusProvider(BaseProvider):
  """Protected local-broker transport for the platform's Möbius catalogue."""

  cli_cmd = "codex"
  auth_dir = "mobius"
  runtime_kind = "codex_sdk"

  # Account reads sit on every provider-status and auth decision, and the
  # balance is a remote round trip (0.3-0.8 s). Successful reads are held
  # briefly; forget_account_reads() drops them whenever this runtime links an
  # account or activates credit, so a sign-in is visible at once. Failures are
  # never held: a transient broker error must not pin "not linked".
  IDENTITY_HOLD_SECONDS = 5.0
  BALANCE_HOLD_SECONDS = 60.0

  def __init__(self):
    # Named like AppModelProvider.declaration because it has the same shape.
    self.declaration: dict[str, Any] = {
      "name": "Möbius", "transport": "identity_broker",
      "base_url": "http://127.0.0.1:8765/v1", "default_model": None,
      "models": [], "replacements": {},
    }
    self._catalogue_scope = None
    self.name = self.declaration["name"]
    self.switch_efforts = frozenset({"minimal", "low", "medium", "high", "max"})
    self._held_reads: dict[str, tuple[float, dict[str, Any]]] = {}
    self._held_generation = 0
    self._held_lock = threading.Lock()

  async def fetch_models(self, data_dir: str) -> list[Any]:
    # Registry owns refresh cadence and coalescing. Keep the complete snapshot
    # here so execution and the picker use identical capabilities/defaults.
    return await asyncio.to_thread(self._refresh_catalogue, data_dir)

  def _refresh_catalogue(self, data_dir: str) -> list[Any]:
    from app.runtime_identity import broker_client
    with self._held_lock:
      generation = self._held_generation
    identity = self._identity()
    if identity.get("linked") is not True:
      with self._held_lock:
        if generation == self._held_generation:
          self._clear_catalogue()
      raise ValueError("Möbius account is not linked")
    scope = hashlib.sha256(json.dumps([
      identity.get(k) for k in ("issuer", "subject", "instance_id", "key_generation")
    ]).encode()).hexdigest()
    cache_path = Path(data_dir) / "cache" / "mobius-models.json"
    # A restart may reuse public metadata only for the same broker identity.
    # No API key, private route, or model transcript is stored in this cache.
    with self._held_lock:
      if generation != self._held_generation:
        raise ValueError("Möbius account changed during catalogue discovery")
      if self._catalogue_scope != scope:
        self._clear_catalogue()
        self._catalogue_scope = scope
        try:
          saved = json.loads(cache_path.read_text())
          if saved.get("scope") == scope:
            self._publish_catalogue(self._validate_catalogue(saved["catalogue"]))
        except (OSError, ValueError, KeyError, TypeError):
          pass
    with broker_client(timeout=5.0) as client:
      response = client.get("/v1/models")
      response.raise_for_status()
      payload = response.json()
    declaration = self._validate_catalogue(payload)
    public_payload = {
      "contract_version": 1, "default_model": declaration["default_model"],
      "replacements": declaration["replacements"],
      "data": [{**row, "name": row["label"], "owned_by": "mobius"}
               for row in declaration["models"]],
    }
    with self._held_lock:
      if generation != self._held_generation:
        raise ValueError("Möbius account changed during catalogue discovery")
      try:
        atomic_write(cache_path, json.dumps({"scope": scope, "catalogue": public_payload}), mode=0o600)
      except OSError:
        log.warning("Could not save Möbius model metadata cache")
      self._publish_catalogue(declaration)
      return copy.deepcopy(declaration["models"])

  @staticmethod
  def _validate_catalogue(payload: Any) -> dict[str, Any]:
    from app.mobius_catalogue import parse_catalogue
    declaration = parse_catalogue(payload)
    ids = [m["id"] for m in declaration["models"]] + list(declaration["replacements"])
    # Built-in and app-declared ids only: Claude or Codex later discovering
    # one of these ids shares it by (provider, model); it is not a collision
    # that should discard the whole catalogue. Nor is a model an app added at
    # runtime: that row yields once publishing reprojects the app providers.
    # The current Möbius declaration is what this replaces, so it grants no
    # ownership here.
    claimed = _declared_model_ids(pid for pid in PROVIDERS if pid != "mobius")
    if any(mid in claimed for mid in ids):
      raise ValueError("Möbius catalogue collides with another provider")
    return declaration

  def _publish_catalogue(self, declaration: dict[str, Any]) -> None:
    global _app_provider_sync_at
    with _app_provider_apply_lock:
      self.declaration = declaration
      # The next registry read reprojects the app providers against these ids,
      # so a model an app added at runtime with one of them stops being served.
      _app_provider_sync_at = 0.0
      self.switch_efforts = frozenset(
        effort for model in declaration["models"] for effort in model["effort_levels"]
      )
      DEFAULT_MODELS["mobius"] = declaration["default_model"]
      DEFAULT_BACKGROUND_MODELS["mobius"] = declaration["default_model"]

  def _clear_catalogue(self) -> None:
    _model_registry_cache.pop("mobius", None)
    self._publish_catalogue({**self.declaration, "models": [],
                             "default_model": None, "replacements": {}})

  def registry_snapshot(self) -> dict[str, Any]:
    """Read rows and selection metadata from one immutable published version."""
    declaration = self.declaration
    return {
      "models": _live_model_entries("mobius", declaration["models"]),
      "default": declaration["default_model"],
      "replacements": dict(declaration["replacements"]),
    }

  def resolve_model(self, model: str | None) -> str | None:
    """Accept only a currently selectable model; never redirect a saved ID."""
    if not model or not self.declaration["models"]:
      return model
    return model if model in {m["id"] for m in self.declaration["models"]} else None

  def model_effort_levels(self, model: str | None) -> list[str] | None:
    """None means unknown; [] means this selected model rejects effort."""
    for row in self.declaration["models"]:
      if row["id"] == model:
        return row.get("effort_levels")
    return None

  def resolve_selection(
    self, model: str | None, effort: str | None,
  ) -> tuple[str | None, str | None]:
    """Apply declared retirement and effort policy without changing saved state.

    A formerly valid effort may not exist on the successor's scale. Use that
    model's declared default, not a provider-wide guess; an empty scale sends
    no override at all.
    """
    resolved = self.resolve_model(model)
    for row in self.declaration["models"]:
      if row["id"] == resolved:
        levels = row["effort_levels"]
        if not levels:
          return resolved, None
        if effort is not None and effort not in levels:
          return resolved, row["default_effort"]
        break
    return resolved, effort

  def validate_model_effort(self, model: str | None, effort: str | None) -> bool:
    levels = self.model_effort_levels(model)
    if levels is None:
      return effort is None or effort in self.switch_efforts
    return effort is None or effort in levels

  def searches_tools(self, model: str | None) -> bool:
    selected = model or self.declaration["default_model"]
    return any(row["id"] == selected and row.get("supports_search_tool") is True
               for row in self.declaration["models"])

  @staticmethod
  def _catalog_path() -> Path:
    # Runtime wire defaults, independent of the service-owned model list.
    return Path(__file__).with_name("responses_codex_template.json").resolve()

  def forget_account_reads(self) -> None:
    """Drop held identity and balance reads, including reads in flight."""
    with self._held_lock:
      self._held_generation += 1
      self._held_reads.clear()
      self._clear_catalogue()
      self._catalogue_scope = None

  def _held_broker_read(
    self, route: str, *, hold_seconds: float, timeout: float,
  ) -> dict[str, Any]:
    with self._held_lock:
      held = self._held_reads.get(route)
      if held is not None and time.monotonic() - held[0] < hold_seconds:
        return copy.deepcopy(held[1])
      generation = self._held_generation
    from app.runtime_identity import broker_client
    with broker_client(timeout=timeout) as client:
      response = client.get(route)
      response.raise_for_status()
      value = response.json()
    if not isinstance(value, dict):
      raise ValueError(f"invalid broker response for {route}")
    # A read that started before forget_account_reads() may describe the
    # previous account state; serve it to its own caller but never hold it.
    copied = copy.deepcopy(value)
    with self._held_lock:
      if generation == self._held_generation:
        self._held_reads[route] = (time.monotonic(), copied)
    return value

  def _identity(self) -> dict[str, Any]:
    return self._held_broker_read(
      "/identity", hold_seconds=self.IDENTITY_HOLD_SECONDS, timeout=3.0,
    )

  def trial_status(self) -> dict[str, Any]:
    return self._held_broker_read(
      "/v1/balance", hold_seconds=self.BALANCE_HOLD_SECONDS, timeout=5.0,
    )

  def check_auth(self, data_dir: str) -> str | None:
    if not provider_enabled(data_dir, "mobius"):
      return "Möbius models are turned off in Settings."
    try:
      if self._identity().get("linked") is True:
        return None
    except Exception:
      pass
    return "Sign in to your Möbius account in Settings to use Möbius models."

  def codex_config_overrides(self, catalog_path: Path | None = None) -> list[str]:
    quote = json.dumps
    if catalog_path is None:
      from app.config import get_settings
      catalog_path = Path(get_settings().data_dir) / "cli-auth" / "mobius" / "catalog.json"
    return [
      *([f'model={quote(self.declaration["default_model"])}']
        if self.declaration["default_model"] else []),
      'model_provider="mobius_trial"',
      f"model_catalog_json={quote(str(catalog_path))}",
      'model_providers.mobius_trial.name="Möbius subscription"',
      f'model_providers.mobius_trial.base_url={quote(self.declaration["base_url"])}',
      'model_providers.mobius_trial.env_key="MOBIUS_LOCAL_BROKER_KEY"',
      'model_providers.mobius_trial.wire_api="responses"',
      "model_providers.mobius_trial.supports_standalone_web_search=true",
      # A stream that dies mid-answer must not kill the turn: the
      # subscription gateway enforces a 60s no-token ceiling upstream, so one
      # silence can otherwise lose a healthy long turn. Codex re-issues the
      # request when the stream breaks and the runner logs the SDK's
      # will_retry notice rather than showing it to the owner. Bounded at 2 so
      # a persistently broken route cannot spend the owner's balance on an
      # unbounded retry loop.
      "model_providers.mobius_trial.request_max_retries=2",
      "model_providers.mobius_trial.stream_max_retries=2",
      "features.enable_request_compression=false",
      "features.remote_compaction_v2=false",
      "features.apps=false",
      "features.plugins=false",
      *CODEX_NATIVE_HELPERS_OFF,
      *CODEX_FOREIGN_MODEL_TEXT_OFF,
      "features.standalone_web_search=true",
      # The capability is intentionally enabled for this provider; do not
      # surface Codex's generic experimental-feature warning as a chat error.
      "suppress_unstable_features_warning=true",
      "include_apps_instructions=false",
      "include_collaboration_mode_instructions=false",
      'web_search="live"',
      'shell_environment_policy.exclude=["MOBIUS_LOCAL_BROKER_KEY"]',
    ]

  def build_env(
    self,
    base_env: dict[str, str],
    data_dir: str,
    chat_id: str | None = None,
  ) -> dict[str, str]:
    env = dict(base_env)
    secret_keys = {
      key for key in env
      if key.endswith(("_API_KEY", "_API_TOKEN", "_AUTH_TOKEN"))
    }
    for key in secret_keys | {
      "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY",
      "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CONFIG_DIR",
    }:
      env[key] = ""
    config_dir = Path(data_dir) / "cli-auth" / "mobius"
    config_dir.mkdir(parents=True, exist_ok=True)
    catalog_path = config_dir / "catalog.json"
    _write_responses_catalog(catalog_path, self.declaration, broker=True)
    atomic_write(
      config_dir / "config.toml",
      "\n".join(self.codex_config_overrides(catalog_path)) + "\n",
    )
    env["CODEX_HOME"] = str(config_dir)
    # Codex requires an env-key value for custom providers. This is a local
    # protocol marker, not a credential; the broker ignores Authorization from
    # the unprivileged client and obtains one-use capabilities itself.
    env["MOBIUS_LOCAL_BROKER_KEY"] = "local-broker"
    if chat_id:
      env["AGENT_BROWSER_SESSION"] = f"chat-{chat_id}"
    return env


@dataclass(frozen=True)
class MobiusRuntimeSnapshot:
  model: str | None
  effort: str | None
  declaration: dict[str, Any]
  config_overrides: list[str]


@asynccontextmanager
async def mobius_runtime_snapshot(
  data_dir: str, model: str | None, effort: str | None,
) -> AsyncIterator[MobiusRuntimeSnapshot]:
  """Freeze one discovered service catalogue for the entire CLI/SDK lifetime.

  The provider owns discovery, selection and the temporary catalogue. Callers
  retain this context until their Codex process has stopped, not merely until
  startup, so a concurrent registry refresh cannot alter the running model.
  """
  await _fetch_model_entries(data_dir, "mobius")
  provider = copy.copy(PROVIDERS["mobius"])
  provider.declaration = copy.deepcopy(provider.declaration)
  resolved_model, resolved_effort = provider.resolve_selection(model, effort)
  if not resolved_model or not provider.declaration["models"]:
    yield MobiusRuntimeSnapshot(None, None, provider.declaration, [])
    return
  with tempfile.TemporaryDirectory(prefix="mobius-models-") as directory:
    catalog_path = Path(directory) / "catalog.json"
    _write_responses_catalog(catalog_path, provider.declaration, broker=True)
    yield MobiusRuntimeSnapshot(
      resolved_model, resolved_effort, provider.declaration,
      provider.codex_config_overrides(catalog_path),
    )


def model_relay_token(provider_id: str, consent_scope: str = "") -> str:
  """Local credential the agent presents to the model relay for one provider.

  Derived from the server secret, so it needs no storage and survives restarts,
  and it is only honoured by the loopback-only relay. The provider's real key
  never enters the agent process.
  """
  from app.config import get_settings
  return hmac.new(
    get_settings().secret_key.encode(),
    f"mobius-model-relay:v1:{provider_id}:{consent_scope}".encode(),
    hashlib.sha256,
  ).hexdigest()


class RelayKeyRead(NamedTuple):
  key: str | None
  unavailable: str | None


def app_engine_home(data_dir: str | Path, app_id: int) -> Path:
  """An app model provider's engine home (Codex threads, Claude config).

  Platform-owned, like the owner's engine homes: never under the app's own
  storage, where the app could read transcripts or plant engine config
  (Codex config.toml, Claude settings.json hooks).
  """
  return Path(data_dir) / "cli-auth" / f"app-{app_id}"


def remove_legacy_app_engine_homes(data_dir: str | Path, app_ids) -> list[str]:
  """Once, delete engine homes older versions kept in model-provider apps' storage.

  ``apps/<id>/model-runtime`` held that provider's Codex threads and Claude
  config, readable by the app. They are not moved: the app could have written
  engine config there, so nothing in them is trusted; chats on those
  providers start a new thread, reseeded from the chat. Only apps that
  declare a model provider are touched (another app may use that name for
  its own data), and only until a sweep completes; a failed removal is
  logged and retried on the next boot. Returns the removed app ids.
  """
  from app.storage_io import atomic_write, rmtree_strict
  marker = Path(data_dir) / "cli-auth" / ".legacy-app-engine-homes-removed"
  if marker.exists():
    return []
  removed, failed = [], False
  for app_id in sorted(app_ids):
    old = Path(data_dir) / "apps" / str(app_id) / "model-runtime"
    if not (old.is_symlink() or old.is_dir()):
      continue
    try:
      rmtree_strict(old)
      removed.append(str(app_id))
    except OSError as exc:
      failed = True
      _model_registry_log.warning("legacy engine home for app %s not removed: %s", app_id, exc)
  if not failed:
    atomic_write(marker, "")
  return removed


class AppModelProvider(BaseProvider):
  """An accepted app's declarative model connection.

  `responses` and `gemini` declarations run on the Codex engine and
  `anthropic_messages` declarations on the Claude engine. All talk to the
  local model relay (`routes/model_relay.py`) with a relay token; the relay
  holds the real key, repairs request shapes compatible providers reject, and
  translates Responses to Google's Gemini API for `gemini`.
  """

  def __init__(
    self, app_id: int, declaration: dict[str, Any], consent_scope: str = "",
    runtime_models: Iterable[dict[str, Any]] = (), *, install_id: str | None = None,
    chosen: dict[str, Any] | None = None,
  ):
    self.app_id = app_id
    # Picker rows are public to other apps. Send a stable comparison value,
    # not the installation id used by the vault.
    self.model_installation = hashlib.sha256(install_id.encode()).hexdigest() if install_id else None
    # What the owner accepted; consent and relay credentials bind to it.
    self.accepted_declaration = declaration
    # The owner's pick from an opted-in provider's catalogue
    # (``_read_chosen_models``): ``models`` and ``default_model`` replacing the
    # declared ones. Like added rows it is catalogue, not access.
    self.chosen_models = chosen
    # Rows the app added at runtime (app_runtime_models), already checked by
    # the registry. They extend only the catalogue: name, endpoint, protocol
    # and key stay the accepted declaration's.
    self.runtime_models = list(runtime_models)
    # The catalogue every model reader uses: the chosen models (or the
    # declared ones), then added ones, each with an optional field given as
    # null left out.
    offered = {**declaration, **chosen} if chosen else declaration
    self.declaration = {**offered, "models": [
      canonical_model_row(row) for row in (*offered["models"], *self.runtime_models)
    ]}
    # Bound to the acceptance observed by the registry. A stale provider must
    # never mint a credential for a later acceptance of the same declaration.
    self.consent_scope = consent_scope
    self.name = declaration["name"]
    self.provider_id = f"app-{app_id}"
    self.auth_dir = f"app-{app_id}"
    self.protocol = declaration.get("protocol", "responses")
    self.runtime_kind = "claude_sdk" if self.protocol == "anthropic_messages" else "codex_sdk"
    self.cli_cmd = "claude" if self.protocol == "anthropic_messages" else "codex"
    self.switch_efforts = frozenset(
      effort for model in self.declaration["models"]
      for effort in model.get("effort_levels", [])
    ) or frozenset({"low", "medium", "high"})

  def check_auth(self, data_dir: str) -> str | None:
    # Availability only: the key's value is never read. The relay re-checks
    # everything on every request.
    return self.read_relay_key(data_dir, authorize=False).unavailable

  def read_relay_key(
    self, data_dir: str, *, authorize: bool = True, endpoint: str | None = None,
  ) -> RelayKeyRead:
    """Resolve current authorization and the saved key in one blocking read.

    The relay runs this in a worker; a stale registry object or failed consent
    read must be refused before touching the encrypted app secret.
    ``endpoint`` is the path under ``base_url`` the relay is about to call
    (the protocol's main endpoint when omitted): the key's sites must allow it.
    """
    if not provider_enabled(data_dir, self.provider_id):
      return RelayKeyRead(None, f"{self.name} is turned off in its app.")
    # The installation whose accepted declaration this provider serves: a
    # grant given to another installation that had the same id never counts.
    install = _usable_app_model_install(self.app_id, self.accepted_declaration, self.consent_scope)
    if install is None:
      return RelayKeyRead(None, f"{self.name} is unavailable until its app's model access is accepted.")
    from app import key_vault
    # The declared secret name is the vault key the app asked for; the owner's
    # grant to this app, for the provider's own site, makes the models
    # available. An availability check never reads the value itself.
    secret, base_url = self.accepted_declaration["secret_name"], self.accepted_declaration["base_url"]
    destination = {"install": install, "protocol": self.protocol, "endpoint": endpoint}
    if not authorize:
      if key_vault.model_provider_key_sync(self.app_id, secret, base_url, **destination):
        return RelayKeyRead(None, None)
    else:
      try:
        key = key_vault.reveal_model_provider_key(self.app_id, secret, base_url, **destination)
      except key_vault.KeyIsLocked as locked:
        key_vault.tell_owner_an_app_needs_an_unlock_sync(locked.key)
        return RelayKeyRead(None, (
          f"{self.name}'s key “{locked.key}” is locked. Unlock it in Settings › Keys to use these models."
        ))
      if key:
        return RelayKeyRead(key, None)
    return RelayKeyRead(None, (
      f"Connect {self.name} in its app, then approve its key request for "
      f"{urlsplit(base_url).hostname} in Settings › Keys to use these models."
    ))

  async def fetch_models(self, data_dir: str) -> list[Any]:
    return self.declaration["models"]

  def resolve_selection(self, model, effort):
    if model is not None and model not in {row["id"] for row in self.declaration["models"]}:
      return None, None
    # An effort inherited from another provider (Claude's ultracode or xhigh,
    # a level this model lacks) is not sent: the provider's own default
    # applies. A model with no declared levels takes the provider's scale.
    levels = next((
      row.get("effort_levels") for row in self.declaration["models"]
      if row["id"] == (model or self.declaration["default_model"])
    ), None)
    allowed = self.switch_efforts if levels is None else levels
    return model, (effort if effort in allowed else None)

  def relay_token(self) -> str:
    return model_relay_token(self.provider_id, self.consent_scope)

  def measured_run_accounting(self, cost_usd, usage):
    # The engines price tokens at their own vendor's rates, meaningless for
    # another company's model, so no cost is kept. Some compatible providers
    # stream no usage at all and the engine then reports zeros, which would
    # read as a free run: all-zero usage is unknown, not zero.
    counted = isinstance(usage, dict) and any(
      (usage.get(field) or 0) > 0
      for field in ("input_tokens", "output_tokens", "total_tokens")
    )
    return None, (usage if counted else None)

  def _relay_base_url(self) -> str:
    # Direct loopback to the listener: the relay refuses proxied requests.
    from app.config import loopback_listener_url
    return loopback_listener_url(f"/api/model-relay/{self.provider_id}")

  def _runtime_home(self, data_dir: str) -> Path:
    return app_engine_home(data_dir, self.app_id)

  def engine_home(self, data_dir: str) -> Path:
    home = self._runtime_home(data_dir)
    return home / "claude" if self.protocol == "anthropic_messages" else home

  @property
  def _relay_token_env(self) -> str:
    # Outside the per-turn MOBIUS_APP_* namespace (helper_hosts): a shared
    # helper host holds it, as it does any other inference credential.
    return f"MOBIUS_MODEL_RELAY_TOKEN_{self.app_id}"

  def codex_config_overrides(self) -> list[str]:
    provider_id = self.provider_id.replace("-", "_")
    key_name = self._relay_token_env
    return [
      f'model_provider={json.dumps(provider_id)}',
      f'model_providers.{provider_id}.name={json.dumps(self.name)}',
      f'model_providers.{provider_id}.base_url={json.dumps(self._relay_base_url() + "/v1")}',
      f'model_providers.{provider_id}.env_key={json.dumps(key_name)}',
      f'model_providers.{provider_id}.wire_api="responses"',
      f'model_catalog_json={json.dumps(str(self._catalog_path()))}',
      # The relay token is for the inference transport, not shell tools.
      f'shell_environment_policy.exclude=[{json.dumps(key_name)}]',
      'features.enable_request_compression=false',
      'features.apps=false',
      'features.plugins=false',
      *CODEX_FOREIGN_MODEL_TEXT_OFF,
      'web_search="disabled"',
    ]

  def searches_tools(self, model: str | None) -> bool:
    # The shared Responses catalogue row declares no tool search.
    return self.runtime_kind != "codex_sdk"

  def _catalog_path(self) -> Path:
    from app.config import get_settings
    return self._runtime_home(get_settings().data_dir) / "catalog.json"

  def build_env(self, base_env, data_dir, chat_id=None):
    env = dict(base_env)
    # SDKs merge the ambient environment underneath this override mapping.
    # Apply the existing credential-name policy to both sets of names without
    # copying ambient values or stripping unrelated control/run variables.
    for name in os.environ.keys() | env.keys():
      if name.endswith(("_API_KEY", "_API_TOKEN", "_AUTH_TOKEN")) or name in {
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
      }:
        env[name] = ""
    # SDK subprocesses inherit ambient proxy settings. Keep the relay token
    # off those proxies without discarding the owner's other exclusions.
    no_proxy = ",".join(filter(None, (
      os.environ.get("NO_PROXY"), os.environ.get("no_proxy"),
      env.get("NO_PROXY"), env.get("no_proxy"),
    )))
    no_proxy = ",".join(filter(None, (no_proxy, "127.0.0.1", "localhost")))
    env["NO_PROXY"] = no_proxy
    env["no_proxy"] = no_proxy
    if self.protocol == "anthropic_messages":
      return self._claude_relay_env(env, data_dir, chat_id)
    env[self._relay_token_env] = self.relay_token()
    # Isolate custom-provider threads and auth from the owner's Codex login.
    home = self._runtime_home(data_dir)
    home.mkdir(parents=True, exist_ok=True)
    _write_responses_catalog(home / "catalog.json", self.declaration)
    env["CODEX_HOME"] = str(home)
    if chat_id:
      env["AGENT_BROWSER_SESSION"] = f"chat-{chat_id}"
    return env

  def _claude_relay_env(self, env, data_dir, chat_id):
    """Point the Claude engine at the loopback relay with a relay-only token."""
    # Own config dir: sessions and settings never mix with the owner's Claude
    # sign-in, which must not be used for another company's models.
    home = self.engine_home(data_dir)
    home.mkdir(parents=True, exist_ok=True)
    # The same Möbius defaults as the owner's Claude home: Claude's own
    # transcript retention and no Claude co-author trailer on commits.
    from app.provider_session_retention import ensure_claude_settings_defaults
    ensure_claude_settings_defaults(data_dir, config_dir=home)
    env["CLAUDE_CONFIG_DIR"] = str(home)
    # The SDK merges os.environ underneath options.env. Omitting a key here
    # would restore ambient owner auth or select a different inference route.
    for name in (
      "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
      "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "ANTHROPIC_AUTH_TOKEN",
      "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_MODEL",
      "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION",
      "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
      "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_ANTHROPIC_AWS",
      "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_MANTLE",
      "CLAUDE_CODE_USE_GATEWAY", "CLAUDE_CODE_GATEWAY_TOKEN",
      "CLAUDE_CODE_GATEWAY_TOKEN_FILE_DESCRIPTOR",
      "CLAUDE_CODE_SESSION_ACCESS_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    ):
      env[name] = ""
    env.update(CLAUDE_CLI_POLICY_ENV)
    env["ANTHROPIC_BASE_URL"] = self._relay_base_url()
    env["ANTHROPIC_API_KEY"] = self.relay_token()
    # Background and alias model slots must resolve to this provider's models;
    # Anthropic model ids would be unknown to it.
    default_model = self.declaration["default_model"]
    for slot in (
      "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
      "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    ):
      env[slot] = default_model
    # Nothing in this run should reach Anthropic's services (updates, telemetry).
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    if chat_id:
      env["AGENT_BROWSER_SESSION"] = f"chat-{chat_id}"
    return env


GEMINI_KEY_NAME = "gemini"
# Google's Gemini API for AI Studio keys. Consumer subscription sign-in is not
# a supported credential for third-party agents, so the owner saves a key.
GEMINI_DECLARATION: dict[str, Any] = {
  "name": "Google Gemini",
  "base_url": "https://generativelanguage.googleapis.com/v1beta",
  "secret_name": GEMINI_KEY_NAME,
  "protocol": "gemini",
  # On AI Studio's free tier, so a key works before billing is turned on.
  "default_model": "gemini-3.8-flash",
  # Effort levels and defaults are each model's thinking levels as Google's
  # Gemini API documents them (https://ai.google.dev/gemini-api/docs/thinking).
  "models": [
    {"id": model_id, "label": label, "context_window": 1_048_576,
     "effort_levels": levels, "default_effort": default, "input_modalities": ["text", "image"]}
    for model_id, label, levels, default in (
      ("gemini-4-neon", "Gemini 4 Neon", ["low", "medium", "high", "xhigh"], "high"),
      ("gemini-4-carbon", "Gemini 4 Carbon", ["low", "medium", "high"], "medium"),
      ("gemini-4-hydrogen", "Gemini 4 Hydrogen", ["low", "medium", "high", "xhigh"], "high"),
      ("gemini-3.8-flash", "Gemini 3.8 Flash", ["low", "medium", "high"], "medium"),
      ("gemini-3.6-flash", "Gemini 3.6 Flash", ["minimal", "low", "medium", "high"], "medium"),
      ("gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite", ["minimal", "low", "medium", "high"], "minimal"),
    )
  ],
}


class GeminiProvider(AppModelProvider):
  """Google Gemini, built in: the owner's key from Settings, the Codex engine.

  It is an app-style relayed provider with a platform-owned declaration: the
  relay translates the engine's Responses calls to Gemini (protocol
  ``gemini``). The key is the vault key the owner saved from the Gemini page
  in Settings; the destination is fixed here, so no app can redirect it.
  """

  def __init__(self):
    super().__init__(0, GEMINI_DECLARATION)
    self.app_id = None
    self.provider_id = "gemini"
    self.auth_dir = "gemini"

  def read_relay_key(self, data_dir, *, authorize=True, endpoint=None):
    if not provider_enabled(data_dir, self.provider_id):
      return RelayKeyRead(None, "Google Gemini is turned off in Settings.")
    from app import key_vault
    key = key_vault.platform_key_sync(GEMINI_KEY_NAME, reveal=authorize, caller="platform:gemini")
    if key:
      return RelayKeyRead(key if authorize else None, None)
    return RelayKeyRead(None, "Connect Google Gemini with your AI Studio key in Settings › AI providers.")

  def _runtime_home(self, data_dir: str) -> Path:
    return Path(data_dir) / "cli-auth" / "gemini"

  @property
  def _relay_token_env(self) -> str:
    return "MOBIUS_MODEL_RELAY_TOKEN_GEMINI"


# Registry of available providers, keyed by ID.
PROVIDERS: dict[str, BaseProvider] = {
  "mobius": MobiusProvider(),
  "claude": ClaudeProvider(),
  "codex": CodexProvider(),
  "gemini": GeminiProvider(),
}

for _declared in ("mobius", "gemini"):
  DEFAULT_MODELS[_declared] = PROVIDERS[_declared].declaration["default_model"]
  DEFAULT_BACKGROUND_MODELS[_declared] = PROVIDERS[_declared].declaration["default_model"]

PROVIDER_NAMES: frozenset[str] = frozenset(PROVIDERS)


def mobius_account_changed() -> None:
  """Call after this runtime links an account or changes its credit.

  Drops the Möbius provider's held identity and balance reads so the next
  status or auth check asks the broker instead of serving the old account.
  """
  mobius = PROVIDERS["mobius"]
  if isinstance(mobius, MobiusProvider):
    mobius.forget_account_reads()

_app_provider_ids: set[str] = set()
# When the last app-provider load finished (monotonic). Async refreshes share
# one lock, so a concurrent refresh waits for the load already in flight.
_app_provider_sync_at = 0.0
_app_provider_refresh_lock = asyncio.Lock()
# Loads are numbered as their read starts. The synchronous refresh after a
# write (app_runtime_models) and the async off-loop refresh can finish out of
# order. Even a failed post-write read fences older loads: none of them
# can vouch for the committed rows.
_app_provider_load_numbers = itertools.count(1)
_app_provider_applied_load = 0
_app_provider_apply_lock = threading.Lock()


def _app_providers_fresh() -> bool:
  return _app_provider_sync_at != 0.0 and time.monotonic() - _app_provider_sync_at < 1.0


def sync_app_model_providers(data_dir: str, *, force: bool = False) -> None:
  """Project accepted, installed app declarations into the shared registry.

  The database contract, not mutable app source, owns this projection. A short
  read throttle avoids adding one app query to every model/agent decision while
  still making install, update and uninstall visible without a server restart.
  """
  if force or not _app_providers_fresh():
    load = next(_app_provider_load_numbers)
    _apply_app_model_load(load, _read_app_model_declarations())
    _save_active_choices()


async def refresh_app_model_providers(data_dir: str, *, force: bool = False) -> None:
  """``sync_app_model_providers`` for async callers, with the read off-loop.

  The declaration query froze the event loop for seconds on a saturated disk.
  It runs in a worker with its own session and the registry is updated back
  on the loop.
  """
  async with _app_provider_refresh_lock:
    if force or not _app_providers_fresh():
      load = next(_app_provider_load_numbers)
      declarations = await asyncio.to_thread(_read_app_model_declarations)  # unsettled: read-only (app declarations)
      _apply_app_model_load(load, declarations)
      if _active_choices != _saved_choices:
        from app.settled import run_settled
        await run_settled(_save_active_choices)


class AppModelDeclaration(NamedTuple):
  app_id: int
  install_id: str
  declaration: dict
  consent_scope: str
  runtime_rows: list[dict]
  # The owner's validated chosen models (``_read_chosen_models``), if any.
  chosen: dict | None = None
  # Ids other apps hold through rows they added
  # (``app_runtime_models.reserved_ids``); a chosen list may not take one.
  reserved_elsewhere: frozenset[str] = frozenset()


def _apply_app_model_load(load: int, declarations: list[AppModelDeclaration] | None) -> None:
  """Apply load number ``load`` unless a later-started one already applied."""
  global _app_provider_applied_load
  with _app_provider_apply_lock:
    if load < _app_provider_applied_load:
      return
    _app_provider_applied_load = load
    _apply_app_model_declarations(declarations)


def _usable_app_model_rows(db, app_id: int | None = None) -> list[tuple[Any, dict, str]]:
  """``(app row, declaration, relay scope)`` for each app whose consent is active.

  Loads only the contract, consent and installation columns, never app source
  or icon blobs: the registry refresh runs about once a second and the relay
  on every request.
  """
  from sqlalchemy.orm import load_only
  from app import app_consent, models
  query = db.query(models.App).options(load_only(
    models.App.id, models.App.install_id, models.App.capability_contract, models.App.manifest_url,
    models.App.accepted_consent, models.App.project_templates_json, models.App.runtime_models,
  )).filter(models.App.deleted_at.is_(None))
  if app_id is not None:
    query = query.filter(models.App.id == app_id)
  return [
    (app, app.capability_contract["model_provider"], _app_model_relay_scope(app))
    for app in query.all()
    if app.install_id and isinstance(app.capability_contract, dict)
    and isinstance(app.capability_contract.get("model_provider"), dict)
    # Legacy Möbius · You manifests neither serve nor reserve broker ids.
    and app.capability_contract["model_provider"].get("transport") != "identity_broker"
    and not app_consent.dormant(app)
  ]


def _usable_app_model_declarations(db) -> list[AppModelDeclaration]:
  """Capture each accepted installation, its servable rows and the ids other
  apps' added rows reserve in the same read."""
  from app.app_runtime_models import reserved_ids, servable_rows
  reserved = reserved_ids(db)
  return [
    AppModelDeclaration(
      app.id, app.install_id, declaration, scope, servable_rows(declaration, app.runtime_models),
      reserved_elsewhere=frozenset().union(*(
        ids for holder, ids in reserved.items() if holder != app.id
      )),
    )
    for app, declaration, scope in _usable_app_model_rows(db)
  ]


# The model ids each chosen list in use holds, by installation: a later pick
# may not take one while the list still names it. Saved, because after a restart
# the files alone cannot tell which of two conflicting picks was in use.
# None until the first load after a start reads the record.
_active_choices: dict[str, frozenset[str]] | None = None
_saved_choices: dict[str, frozenset[str]] | None = None
_active_choices_lock = threading.Lock()
# Orders the writes without making a registry load wait for the disk.
_save_choices_lock = threading.Lock()


def _active_choices_path() -> Path:
  from app.config import get_settings
  return Path(get_settings().data_dir) / ".active-model-choices.json"


def _known_active_choices() -> dict[str, frozenset[str]]:
  global _active_choices, _saved_choices
  with _active_choices_lock:
    if _active_choices is None:
      try:
        record = json.loads(_active_choices_path().read_bytes())
        saved = {install: frozenset(ids) for install, ids in record.items()}
      except FileNotFoundError:
        saved = {}
      except (OSError, ValueError, AttributeError, TypeError) as exc:
        # App order settles any conflict, as it does when neither is in use.
        _model_registry_log.warning("active model choices unreadable: %s", exc)
        saved = {}
      _active_choices = _saved_choices = saved
    return _active_choices


def _save_active_choices() -> None:
  """Write the record after a load that changed it; a failed write is retried
  by the next load."""
  global _saved_choices
  with _save_choices_lock:
    active = _active_choices
    if active == _saved_choices:
      return
    try:
      atomic_write(_active_choices_path(), json.dumps(
        {install: sorted(ids) for install, ids in sorted(active.items())},
      ))
      _saved_choices = active
    except OSError as exc:
      _model_registry_log.warning("active model choices not saved: %s", exc)


def _with_chosen_models(entries: list[AppModelDeclaration]) -> list[AppModelDeclaration]:
  return [
    entry._replace(chosen=_read_chosen_models(entry.app_id, entry.declaration))
    for entry in entries
  ]


def _read_app_model_declarations() -> list[AppModelDeclaration] | None:
  """Accepted app model declarations as plain data; safe in a worker, where
  the owner's chosen-models file read also belongs (outside the session)."""
  try:
    from app.database import SessionLocal
    with SessionLocal() as db:
      usable = _usable_app_model_declarations(db)
  except Exception as exc:
    _model_registry_log.warning("app model registry read failed: %s", exc)
    return None
  return _with_chosen_models(usable)


# The owner's chosen list is a short catalogue; anything larger is not one.
_CHOSEN_MODELS_MAX_BYTES = 64 * 1024
# app id -> (what the result was checked against, result). The registry refresh
# runs about once a second: an unchanged file is neither re-parsed nor
# re-reported.
_chosen_models_seen: dict[int, tuple[tuple | None, dict | None]] = {}


def chosen_models_file(contract: Any) -> str | None:
  """The storage file an app's accepted contract names for the owner's chosen
  models, or None for an app that did not opt in."""
  declaration = contract.get("model_provider") if isinstance(contract, dict) else None
  name = declaration.get("chosen_models") if isinstance(declaration, dict) else None
  return name if isinstance(name, str) else None


def _open_without_following(path: str, flags: int) -> int:
  # The app can put anything at this name: never follow a link or wait on a FIFO.
  return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _read_chosen_models(app_id: int, declaration: dict) -> dict | None:
  """The owner's validated pick from an opted-in provider's catalogue.

  A declaration naming ``chosen_models`` lets its app keep, in that file at
  the top of the app's storage, ``{"models": [...], "default_model": "id"}``
  written from the owner's choices. The list passes the manifest's own model
  rules. A missing, oversized or invalid file means the reviewed manifest list
  applies (None); access (address, key, protocol) never comes from it.
  """
  name = declaration.get("chosen_models")
  if not isinstance(name, str):
    _chosen_models_seen.pop(app_id, None)
    return None
  from app.config import get_settings
  from app.manifest_contract import ManifestContractError, validate_provider_models
  protocol = declaration.get("protocol", "responses")
  declared_default = declaration["default_model"]
  path = Path(get_settings().data_dir) / "apps" / str(app_id) / name
  seen = _chosen_models_seen.get(app_id)
  problem = None
  raw = b""
  try:
    # Checks, cache identity and bytes all come from this one open file, so a
    # replacement at the path cannot lend its bytes to another file's result.
    with open(path, "rb", opener=_open_without_following) as handle:
      info = os.fstat(handle.fileno())
      identity = (name, protocol, declared_default, info.st_mtime_ns, info.st_size, info.st_ino)
      if seen is not None and seen[0] == identity:
        return seen[1]
      if not stat.S_ISREG(info.st_mode):
        problem = "is not a plain file"
      else:
        raw = handle.read(_CHOSEN_MODELS_MAX_BYTES + 1)
        if len(raw) > _CHOSEN_MODELS_MAX_BYTES:
          problem = "is too large"
  except FileNotFoundError:
    identity = None
  except OSError as exc:
    # A link, a folder or a refused read; reported once while it stays so.
    identity = (name, exc.errno)
    problem = f"cannot be read as a plain file ({exc.strerror})"
  if seen is not None and seen[0] == identity:
    return seen[1]
  chosen = None
  if identity is not None:
    if problem is None:
      try:
        body = json.loads(raw)
        models = body.get("models") if isinstance(body, dict) else None
        ids = [row.get("id") for row in models if isinstance(row, dict)] if isinstance(models, list) else []
        # A default the owner did not choose (or no longer offers) falls to
        # the reviewed default when chosen, else the first chosen model.
        default = body.get("default_model") if isinstance(body, dict) else None
        if default not in ids:
          default = declared_default if declared_default in ids else next(iter(ids), None)
        validate_provider_models(models, default, protocol)
        chosen = {"models": models, "default_model": default}
      except (ValueError, RecursionError, ManifestContractError) as exc:
        problem = str(exc) or type(exc).__name__
    if problem:
      _model_registry_log.warning(
        "app-%s chosen models %s; using its declared models: %s", app_id, name, problem,
      )
  _chosen_models_seen[app_id] = (identity, chosen)
  return chosen


def _app_model_relay_scope(app) -> str:
  """Bind the relay to this installation, acceptance and reviewed endpoint."""
  accepted = app.accepted_consent
  accepted_id = accepted.get("id") if isinstance(accepted, dict) else None
  declaration = app.capability_contract.get("model_provider")
  fingerprint = hashlib.sha256(json.dumps(declaration, sort_keys=True).encode()).hexdigest()
  return f"{app.install_id}:{accepted_id or ''}:{fingerprint}"


def _usable_app_model_install(
  app_id: int, declaration: dict, consent_scope: str,
) -> str | None:
  """The installation of the app whose accepted ``declaration`` a provider
  serves, read with the consent check; None (fail closed) for stale provider
  objects, consent changes, and read errors.

  A registry snapshot is deliberately throttled; it cannot authorize a new
  relay request after revocation or contract replacement.
  """
  try:
    from app.database import SessionLocal
    with SessionLocal() as db:
      return next((
        app.install_id for app, usable, scope in _usable_app_model_rows(db, app_id)
        if (usable, scope) == (declaration, consent_scope)
      ), None)
  except Exception as exc:
    _model_registry_log.warning("app model authorization read failed: %s", exc)
    return None


def _admit_app_models(
  declarations: list[AppModelDeclaration],
) -> tuple[list[tuple[AppModelDeclaration, dict | None]], set[str]]:
  """The app providers one load serves, each with its chosen list or None, and
  every built-in, declared and chosen id they claim.

  The one ownership decision: the registry applies it, and a runtime-models
  write (``app_runtime_models``) refuses the ids it gives other apps.
  """
  accepted: list[AppModelDeclaration] = []
  # Built-in, Möbius and earlier apps' declared ids collide, exactly as for the
  # Möbius catalogue. Claude/Codex discovery does not: an id both list is
  # shared by (provider, model), so registration never depends on discovery
  # timing and an app update cannot evict a live provider and orphan its chats.
  claimed_models = _declared_model_ids(("claude", "codex", "mobius", "gemini"))
  for entry in declarations:
    provider_id = f"app-{entry.app_id}"
    models = entry.declaration.get("models", [])
    if not isinstance(models, list) or not models:
      continue
    model_ids = [row.get("id") for row in models if isinstance(row, dict)]
    if len(model_ids) != len(models) or any(mid in claimed_models for mid in model_ids):
      _model_registry_log.warning("app model provider %s has colliding model ids", provider_id)
      continue
    claimed_models.update(model_ids)
    accepted.append(entry)
  # A chosen list claims ids only after every reviewed declaration has, and
  # never one another app added at runtime or still holds through a list in
  # use, so a pick takes neither another app's provider nor a model its chats
  # use; a list holding an id claimed elsewhere is set aside whole and leaves
  # its app's declared list in place. Lists in use go first; app order decides
  # only between lists that are not.
  active = _known_active_choices()
  picks = {
    entry.install_id: {row["id"] for row in entry.chosen["models"]}
    for entry in accepted if entry.chosen
  }
  held = {install: active.get(install, frozenset()) & ids for install, ids in picks.items()}
  admitted: dict[str, dict] = {}
  for entry in sorted(
    (entry for entry in accepted if entry.chosen), key=lambda entry: not held[entry.install_id],
  ):
    ids = picks[entry.install_id]
    del held[entry.install_id]
    taken = claimed_models.union(entry.reserved_elsewhere, *held.values())
    if (ids - {row["id"] for row in entry.declaration["models"]}) & taken:
      _model_registry_log.warning("app model provider app-%s: a chosen model id collides", entry.app_id)
      continue
    claimed_models |= ids
    admitted[entry.install_id] = entry.chosen
  return [(entry, admitted.get(entry.install_id)) for entry in accepted], claimed_models


def _apply_app_model_declarations(
  declarations: list[AppModelDeclaration] | None,
) -> None:
  """Apply one completed load; a failed read keeps the current registry."""
  global _app_provider_sync_at, _active_choices
  if declarations is None:
    _app_provider_sync_at = 0.0
    return
  next_ids: set[str] = set()
  admitted, claimed_models = _admit_app_models(declarations)
  with _active_choices_lock:
    _active_choices = {
      entry.install_id: frozenset(row["id"] for row in chosen["models"])
      for entry, chosen in admitted if chosen
    }
  choice_changed = False
  # Runtime rows claim ids last: one app's added model never evicts another
  # app's declared or chosen one, and a colliding row is skipped alone rather
  # than taking its provider down.
  for entry, chosen in admitted:
    provider_id = f"app-{entry.app_id}"
    declaration = entry.declaration
    added = []
    for row in entry.runtime_rows:
      if row["id"] in claimed_models:
        _model_registry_log.warning("app model provider %s: added model id %s collides", provider_id, row["id"])
        continue
      claimed_models.add(row["id"])
      added.append(row)
    next_ids.add(provider_id)
    current = PROVIDERS.get(provider_id)
    # A provider this load is the first to register offered no chosen list yet.
    choice_changed |= chosen != (current.chosen_models if isinstance(current, AppModelProvider) else None)
    if (not isinstance(current, AppModelProvider) or current.accepted_declaration != declaration
        or current.chosen_models != chosen
        or current.runtime_models != added or current.consent_scope != entry.consent_scope):
      PROVIDERS[provider_id] = AppModelProvider(
        entry.app_id, declaration, entry.consent_scope, added, install_id=entry.install_id,
        chosen=chosen,
      )
    DEFAULT_MODELS[provider_id] = DEFAULT_BACKGROUND_MODELS[provider_id] = (
      (chosen or declaration)["default_model"]
    )
  for provider_id in _app_provider_ids - next_ids:
    PROVIDERS.pop(provider_id, None)
    DEFAULT_MODELS.pop(provider_id, None)
    DEFAULT_BACKGROUND_MODELS.pop(provider_id, None)
  _app_provider_ids.clear()
  _app_provider_ids.update(next_ids)
  _app_provider_sync_at = time.monotonic()
  if choice_changed:
    # The storage routes force this load after a committed write, so open
    # pickers hear of the pick at once; a file edited on disk is announced by
    # the next load to read it. No provider id: sign-in and allowance stay.
    from app.broadcast import get_system_broadcast
    get_system_broadcast().publish({"type": "model_providers_changed"})


def selectable_provider_ids(data_dir: str) -> list[str]:
  """Registered providers whose owner switch is on, in registry order: the
  providers spawn_agent offers (``MOBIUS_HELPER_PROVIDERS``)."""
  settings = _load_agent_settings(data_dir)
  return [pid for pid in PROVIDERS if _provider_enabled(settings, pid)]


def provider_selectable(data_dir: str, provider_id: str) -> bool:
  """Whether a registered provider has an active, declared model connection."""
  provider = PROVIDERS.get(provider_id)
  return provider is not None and provider_enabled(data_dir, provider_id)

# The default provider when none is configured.
DEFAULT_PROVIDER = "claude"

# When the stored provider is still the historical default but is not
# authenticated, prefer a connected provider over showing a dead default.
# Codex is first because the setup wizard leads with it for new installs.
# The Möbius subscription never silently replaces a user's connected coding
# provider. It remains selectable whenever its own credential preflight passes.
CONNECTED_DEFAULT_ORDER = ("codex", "claude")


def provider_runtime_kind(
  provider: str | BaseProvider | None,
) -> Literal["claude_sdk", "codex_sdk"] | None:
  instance = PROVIDERS.get(provider) if isinstance(provider, str) else provider
  explicit = getattr(instance, "runtime_kind", None)
  if explicit in ("claude_sdk", "codex_sdk"):
    return explicit
  # Compatibility for lightweight provider doubles and installed extensions
  # written before runtime_kind became an explicit adapter field.
  name = getattr(instance, "name", "")
  if name == "Claude Code":
    return "claude_sdk"
  if name == "Codex":
    return "codex_sdk"
  return None


def authenticated_provider_ids(data_dir: str) -> list[str]:
  """Return provider ids whose credential preflight currently passes."""
  ids: list[str] = []
  for provider_id in CONNECTED_DEFAULT_ORDER:
    provider = PROVIDERS.get(provider_id)
    if provider and provider.check_auth(data_dir) is None:
      ids.append(provider_id)
  return ids


def provider_auth_report(data_dir: str) -> dict[str, str | None]:
  """Return non-secret auth results for cheap connected-provider preflights.

  The app-owned subscription depends on authenticated identity state and is
  deliberately outside this unauthenticated hot-probe path.
  """
  report: dict[str, str | None] = {}
  for provider_id in CONNECTED_DEFAULT_ORDER:
    provider = PROVIDERS.get(provider_id)
    if provider is None:
      continue
    try:
      report[provider_id] = provider.check_auth(data_dir)
    except Exception as exc:  # a provider preflight must never crash the probe
      report[provider_id] = f"auth preflight error: {type(exc).__name__}"
  return report


def resolve_default_provider(
  data_dir: str,
  configured_provider: str | None = None,
) -> str:
  """Resolve the provider new chats/settings should present.

  Existing installs have `Owner.provider="claude"` from the original DB
  default even when the user only connected Codex during setup. In that
  case, surfacing Claude as the default creates a dead-end picker. Treat the
  configured provider as authoritative when it is connected, but if it is the
  historical default and is not connected, fall forward to the first connected
  provider.
  """
  provider_id = (
    configured_provider if configured_provider in PROVIDERS else DEFAULT_PROVIDER
  )
  if not provider_selectable(data_dir, provider_id):
    connected = authenticated_provider_ids(data_dir)
    return connected[0] if connected else DEFAULT_PROVIDER
  if (
    provider_id == DEFAULT_PROVIDER
    and PROVIDERS[provider_id].check_auth(data_dir) is not None
  ):
    connected = authenticated_provider_ids(data_dir)
    if connected:
      return connected[0]
  return provider_id


def provider_of_model(
  model: str | None, *, preferred: str | None = None,
) -> str | None:
  """The provider a model id belongs to, or None for unknown/blank ids.

  ``preferred`` (a chat's saved provider or the picker's mirrored one) wins
  when it also owns the id, so a shared id keeps its (provider, model) pair.
  """
  from app.config import get_settings
  sync_app_model_providers(get_settings().data_dir)
  if not isinstance(model, str) or not model:
    return None
  if isinstance(preferred, str) and preferred in PROVIDERS and model in known_model_ids(preferred):
    return preferred
  for provider_id in PROVIDERS:
    if model in known_model_ids(provider_id):
      return provider_id
  return None


def saved_chat_provider(model: str, provider: str) -> str:
  """An app selection names an endpoint, not just a model id.

  Keep the saved provider even after removal. effective_agent_settings then
  rejects the unavailable pair rather than sending to a new owner of the id.
  Native models still repair a stale provider on older chats.
  """
  resolved = provider_of_model(model, preferred=provider) or provider
  if provider.startswith("app-") or resolved.startswith("app-"):
    return provider
  return resolved


def owner_default_provider(
  data_dir: str,
  configured_provider: str | None = None,
  *,
  settings: dict | None = None,
) -> str:
  """Resolve the same saved pair for a new chat, the picker and a first send.

  The picker writes provider and model together. Owner.provider is a separate
  write and can drift, so use it only as a fallback. Legacy model-only choices
  still use catalogue lookup; a remembered app is never a request to switch
  endpoints, even if the app is gone.
  """
  settings = settings if settings is not None else _load_agent_settings(data_dir)
  model = settings.get("model")
  if isinstance(model, str) and model.strip():
    mirrored = settings.get("provider")
    if isinstance(mirrored, str) and mirrored:
      provider = saved_chat_provider(model, mirrored)
      if provider.startswith("app-"):
        return provider
    else:
      provider = provider_of_model(model)
    if provider and provider_selectable(data_dir, provider):
      return provider
  return resolve_default_provider(data_dir, configured_provider)


def get_provider(
  provider_id: str | None = None, *, data_dir: str | None = None
) -> BaseProvider:
  """Resolve a provider; an explicitly removed app must never fall into Claude.

  The app-model registry sync needs a durable-data root. An out-of-band caller
  (a scheduled runner given an explicit `data_dir`) passes it here so provider
  resolution stays off global server settings; only the in-process default path
  falls back to `get_settings().data_dir`.
  """
  if data_dir is None:
    from app.config import get_settings
    data_dir = get_settings().data_dir
  sync_app_model_providers(data_dir)
  return registered_provider(provider_id)


def registered_provider(provider_id: str | None = None) -> BaseProvider:
  """``get_provider`` from the registry as it stands; never reads storage.

  An async caller refreshes with ``refresh_app_model_providers`` first.
  """
  selected = provider_id or DEFAULT_PROVIDER
  if selected not in PROVIDERS:
    raise ValueError(f"Provider {selected!r} is not installed.")
  return PROVIDERS[selected]


def detect_available() -> list[str]:
  """Returns IDs of providers whose CLI tool is installed."""
  return [pid for pid, p in PROVIDERS.items() if shutil.which(p.cli_cmd)]


# ─── Model registry (live fetch + per-provider fallback) ────────────
#
# The chat-settings picker (and the manage-models modal) queries
# `list_models()` to know which models exist for each provider. Two
# upstream sources back this:
#
#   - Anthropic /v1/models — REST API, called via httpx with the
#     OAuth access token from /data/cli-auth/claude/.credentials.json.
#     We don't import the `anthropic` SDK to keep dependency surface
#     flat; one httpx GET is simpler than a transitive dep pull.
#   - Codex `codex debug models` — the CLI prints the raw model catalog
#     JSON under the same ChatGPT-account auth the rest of the Codex
#     bridge uses; no API key needed. (The SDK's `AsyncCodex.models()`
#     was dropped: its pinned enum rejects the current CLI's catalog on
#     every fetch — see `_fetch_codex_models`.)
#
# Cache: 5 minutes per provider. The load-bearing scenario is "Claude
# just released a new model" — a 5-minute TTL means the user sees it
# within minutes of the upstream change, without hammering the API
# on every popover open. Per-provider cache so one provider's stale
# entry doesn't block the other's refresh.
#
# Fallback: if an upstream fetch raises (network, auth, rate limit),
# we keep THAT provider's last live catalog (retrying sooner) or, with
# none, return KNOWN_MODELS[provider]. The other
# provider's live data still flows. This is the "reversibility over
# prevention" axis applied to the picker — a transient outage
# shouldn't break the chat-creation surface.

_MODEL_CACHE_TTL_SECONDS = 5 * 60
# A failed refresh keeps the last live catalog and retries after this, rather
# than downgrading to KNOWN_MODELS for a full TTL.
_MODEL_REFRESH_RETRY_SECONDS = 30.0

# In-process cache. Single-process FastAPI means a dict is enough; if
# we ever scale out we'll need a shared cache, but that's not the
# constraint today.
_model_registry_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
# Per-provider lock so a concurrent caller waiting on a Claude refetch
# isn't blocked by an in-flight Codex refetch (and vice versa). The
# cache itself is read without a lock — Python dict reads are atomic
# under the GIL — and a stale-read race on the boundary just means
# both callers do a refetch and one overwrites the other's entry,
# which is the same result.
_model_registry_locks: dict[str, asyncio.Lock] = {
  pid: asyncio.Lock() for pid in PROVIDERS
}


def _fallback_models(provider_id: str) -> list[dict[str, Any]]:
  """Returns the KNOWN_MODELS list for `provider_id` as registry
  entries. Used when the upstream fetch fails. `available` is set
  explicitly here so non-route callers (tests, internal helpers) get
  the same dict shape the route layer's Pydantic serialization would
  produce."""
  provider = PROVIDERS.get(provider_id)
  if isinstance(provider, (MobiusProvider, AppModelProvider)):
    return _live_model_entries(provider_id, provider.declaration["models"])
  return [
    {
      "id": mid,
      "label": MODEL_LABELS.get(mid, mid),
      "provider": provider_id,
      "available": True,
      **({"effort_levels": MODEL_EFFORT_LEVELS[mid]}
         if mid in MODEL_EFFORT_LEVELS else {}),
      **({"context_window": MODEL_CONTEXT_WINDOWS[mid]}
         if mid in MODEL_CONTEXT_WINDOWS else {}),
    }
    for mid in KNOWN_MODELS.get(provider_id, [])
  ]


def _live_model_entries(
  provider_id: str, live_models: list[Any],
) -> list[dict[str, Any]]:
  """Wrap live provider models as registry entries.

  Static KNOWN_MODELS is only the failure fallback. When a live fetch
  succeeds, the provider SDK/CLI is the source of truth. Providers may return
  plain IDs or lightweight metadata dictionaries. Anthropic supplies a
  human-readable label; Codex supplies each model's effort scale. Entries
  without a provider label use their raw model ID rather than a second naming
  catalog.
  """
  live_by_id: dict[str, dict[str, Any]] = {}
  for raw in live_models:
    if isinstance(raw, str):
      live_by_id[raw] = {"id": raw}
      continue
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
      continue
    live_by_id[raw["id"]] = raw

  # The live catalog is already ordered newest first by each provider. Keep
  # that order intact and do not mix failure-fallback entries into a successful
  # discovery response: the provider is authoritative about what works now.
  ordered_ids = list(live_by_id)
  entries: list[dict[str, Any]] = []
  for model_id in ordered_ids:
    metadata = live_by_id[model_id]
    label = metadata.get("label")
    efforts = metadata.get("effort_levels")
    context_window = metadata.get("context_window")
    if not isinstance(label, str) or not label.strip():
      label = model_id
    else:
      label = label.strip()
    entry = {
      "id": model_id,
      "label": label,
      "provider": provider_id,
      "available": True,
    }
    if isinstance(efforts, list):
      entry["effort_levels"] = efforts
    elif model_id in MODEL_EFFORT_LEVELS:
      entry["effort_levels"] = MODEL_EFFORT_LEVELS[model_id]
    if isinstance(metadata.get("default_effort"), str):
      entry["default_effort"] = metadata["default_effort"]
    if (
      isinstance(context_window, (int, float))
      and not isinstance(context_window, bool)
      and context_window > 0
    ):
      entry["context_window"] = _catalog_context_window(metadata) or round(context_window)
    elif model_id in MODEL_CONTEXT_WINDOWS:
      entry["context_window"] = MODEL_CONTEXT_WINDOWS[model_id]
    entries.append(entry)
  return entries


# Claude CLI OAuth constants — the registry path refreshes an expired
# access token itself rather than 401ing. Duplicated from routes/auth.py on
# purpose: providers.py is a low-level adapter module that must not import a
# route module, and these are public Anthropic values that change rarely.
# Keep in sync with routes/auth._CLAUDE_CLIENT_ID / _TOKEN_URL if Anthropic
# ever rotates them.
_CLAUDE_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
_CLAUDE_OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
# Refresh when fewer than this many ms remain on the access token, so a
# token that expires mid-flight doesn't 401. 60s comfortably covers the
# 10s request timeout plus clock skew.
_CLAUDE_TOKEN_REFRESH_MARGIN_MS = 60_000
# The CLI accepts a stored sign-in end only between 2025-01-01 and ten years
# from now; anything else it treats as no end.
_CLAUDE_LOGIN_END_EARLIEST_MS = 1_735_689_600_000
_CLAUDE_LOGIN_END_HORIZON_MS = 315_360_000_000
# The CLI treats a stored sign-in end more than this far before the access
# token's own expiry as stale and reports no end at all.
_CLAUDE_LOGIN_END_STALE_MS = 3 * 24 * 60 * 60 * 1000
# The top-level credential keys that belong to one Claude account. The CLI's
# own sign-in removes exactly these and keeps the rest (such as mcpOAuth), so
# a new sign-in never inherits another account's; a Möbius disconnect removes
# the same set. (The CLI's logout deletes the whole file, MCP sign-ins too.)
_CLAUDE_ACCOUNT_KEYS = (
  "claudeAiOauth", "organizationUuid", "trustedDeviceToken",
  "trustedDeviceEnrolledAfterRefusalAtMs", "enterpriseGateway", "designOauth",
  "cloudSessionsOauth",
)


def _finite_number(value: Any) -> float | None:
  """A stored time or duration, or None unless it is a finite non-bool number.

  An int is returned exact, unless it is beyond float range: the CLI reads
  that as Infinity, and callers compare it with the float clock."""
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    return None
  try:
    return value if math.isfinite(value) else None
  except OverflowError:
    return None


def _claude_login_end_ms(value: Any) -> float | None:
  """A sign-in end the CLI would accept, or None."""
  end = _finite_number(value)
  if end is None or not (
    _CLAUDE_LOGIN_END_EARLIEST_MS <= end
    <= time.time() * 1000 + _CLAUDE_LOGIN_END_HORIZON_MS
  ):
    return None
  return end


def claude_login_end_after(now_ms: int, lifetime_s: Any) -> int | None:
  """The sign-in end `lifetime_s` seconds after `now_ms`, or None unless the
  lifetime is a finite number and the end is one the CLI accepts.

  Like the CLI, a zero or negative lifetime is recorded as an end at or
  before now (an ended sign-in); only the range check rejects an end."""
  lifetime = _finite_number(lifetime_s)
  if lifetime is None:
    return None
  end = _claude_login_end_ms(now_ms + lifetime * 1000)
  return None if end is None else int(end)


def _token_grant_text(tokens: dict, *path: str) -> str | None:
  """A non-empty string at `path` in a token response, or None when any step
  is missing or malformed (optional fields never fail a grant)."""
  value: Any = tokens
  for key in path:
    value = value.get(key) if isinstance(value, dict) else None
  return value if isinstance(value, str) and value else None


def claude_oauth_after_token_grant(tokens: Any, stored: dict | None) -> dict:
  """The claudeAiOauth block a token endpoint response leaves behind.

  `stored` is the current block for a refresh, whose other keys are kept, or
  None for a new sign-in, whose block also records the account's `email`
  ('' when the response has none). Raises RuntimeError for a response that
  cannot be stored, so the caller stores nothing.

  A new sign-in needs an access token, a refresh token and an `expires_in`
  that ends after now and within the latest sign-in end the CLI accepts. A
  refresh needs an access token; one without is refused, so the next turn
  fails and asks the owner to reconnect. Otherwise its response is kept, since Anthropic has already
  rotated the single-use refresh token: like the CLI, a refresh without a
  `refresh_token` keeps the stored one, and an unusable `expires_in` saves
  the tokens with the access token already expired, so the next use
  refreshes again.

  The sign-in end follows the CLI: a new sign-in records the response's
  `refresh_token_expires_in` (and no end, rather than the CLI's 30-day
  default, when it has none the CLI accepts); a refresh never adds or extends
  the end: it drops a stored end the CLI would reject and keeps the earlier of
  a valid one and the response's."""
  if not isinstance(tokens, dict):
    raise RuntimeError("token response is not an object")
  access_token = _token_grant_text(tokens, "access_token")
  refresh_token = _token_grant_text(tokens, "refresh_token")
  if stored is not None and refresh_token is None:
    refresh_token = _token_grant_text(stored, "refreshToken")
  for field, value in (("access_token", access_token), ("refresh_token", refresh_token)):
    if value is None:
      raise RuntimeError(f"token response missing '{field}'")
  now_ms = int(time.time() * 1000)
  lifetime = _finite_number(tokens.get("expires_in"))
  expires_at = None if lifetime is None else now_ms + lifetime * 1000
  # An access token cannot outlast the latest sign-in end the CLI accepts.
  if expires_at is None or not (
    now_ms < expires_at <= now_ms + _CLAUDE_LOGIN_END_HORIZON_MS
  ):
    if stored is None:
      raise RuntimeError("token response has no usable 'expires_in'")
    expires_at = now_ms
  oauth = {"scopes": []} if stored is None else dict(stored)
  oauth["accessToken"] = access_token
  oauth["refreshToken"] = refresh_token
  oauth["expiresAt"] = int(expires_at)
  end = claude_login_end_after(now_ms, tokens.get("refresh_token_expires_in"))
  if stored is not None:
    stored_end = _claude_login_end_ms(oauth.pop("refreshTokenExpiresAt", None))
    end = stored_end if end is None or stored_end is None else min(stored_end, end)
  if end is not None:
    oauth["refreshTokenExpiresAt"] = end
  scope = _token_grant_text(tokens, "scope")
  if scope is not None:
    oauth["scopes"] = scope.split()
  if stored is None:
    oauth["email"] = _token_grant_text(tokens, "account", "email_address") or ""
  return oauth


# Serializes Claude OAuth refreshes within this process. Anthropic rotates
# the single-use refresh token on every grant, so two concurrent refreshes
# of the same .credentials.json (the chat pre-turn refresh + the model-
# registry fetch) would consume each other's token and 401. A single
# uvicorn worker runs the app, so an in-process lock is the right scope; the
# chat CLI is kept off the refresh path entirely by ensure_auth handing it
# an already-fresh token before the turn.
_claude_refresh_lock = asyncio.Lock()


def _read_claude_oauth(data_dir: str) -> tuple[Path, dict]:
  """Returns (credentials path, claudeAiOauth dict). Raises when the file
  is missing or has no claudeAiOauth block."""
  creds_path = Path(data_dir) / "cli-auth" / "claude" / ".credentials.json"
  if not creds_path.exists():
    raise RuntimeError("claude credentials missing")
  oauth = _read_claude_credentials(creds_path).get("claudeAiOauth")
  if not isinstance(oauth, dict):
    raise RuntimeError("claude credentials malformed")
  return creds_path, oauth


def _write_claude_oauth(creds_path: Path, oauth: dict) -> None:
  """Persist a claudeAiOauth block in the CLI's expected shape (atomic
  tmp+rename so a crash mid-write can't leave a truncated file the chat path
  then reads).

  Writing it back is the point of refreshing here: the chat runner and the
  CLI read the same file, so a refresh on the registry path also un-expires
  the token for everyone else, instead of each caller re-refreshing.

  Read-modify-write the WHOLE file and replace only the claudeAiOauth block:
  the host CLI's .credentials.json (shipped into the container via the
  documented `docker cp ~/.claude/.credentials.json` dev workflow) also
  carries mcpOAuth and organizationUuid. Rewriting just {"claudeAiOauth": …}
  would drop those sibling keys on the first registry-path refresh, which is
  what 'the file stays the single source of truth' is meant to prevent."""
  try:
    raw = _read_claude_credentials(creds_path)
  except (OSError, ValueError):
    raw = {}
  raw["claudeAiOauth"] = oauth
  _replace_claude_credentials(creds_path, raw)


def write_claude_sign_in(creds_path: Path, tokens: Any) -> str:
  """Store a new Claude sign-in from the token endpoint response and return
  its account email ('' when unknown). Raises RuntimeError, storing nothing,
  for a response claude_oauth_after_token_grant refuses.

  Like the CLI's own sign-in, the previous account's keys
  (_CLAUDE_ACCOUNT_KEYS) are dropped and the file's other keys are kept.
  The response's organization uuid is then recorded as the top-level
  `organizationUuid`: that key is Möbius's own convention, read by its usage
  controls through claude_organization_uuid (the CLI records the
  organization elsewhere)."""
  oauth = claude_oauth_after_token_grant(tokens, None)
  try:
    raw = _read_claude_credentials(creds_path)
  except (OSError, ValueError):
    raw = {}
  for key in _CLAUDE_ACCOUNT_KEYS:
    raw.pop(key, None)
  raw["claudeAiOauth"] = oauth
  organization = _token_grant_text(tokens, "organization", "uuid")
  if organization is not None:
    raw["organizationUuid"] = organization
  _replace_claude_credentials(creds_path, raw)
  return oauth["email"]


def _read_claude_credentials(creds_path: Path) -> dict:
  """The credentials file as an object; raises OSError or ValueError, the
  latter for anything json.loads cannot read (including a too-deeply nested
  file, which it reports as RecursionError)."""
  try:
    raw = json.loads(creds_path.read_text())
  except RecursionError as exc:
    raise ValueError("Claude credentials are nested too deeply") from exc
  if not isinstance(raw, dict):
    raise ValueError("Claude credentials are not an object")
  return raw


def _replace_claude_credentials(creds_path: Path, raw: dict) -> None:
  """Atomically replace the credentials file with `raw`. The file mode is
  preserved (the CLI writes 0600); we mirror it on the tmp file and default
  to 0600 when the source is gone."""
  try:
    mode = stat.S_IMODE(creds_path.stat().st_mode)
  except OSError:
    mode = 0o600
  tmp = creds_path.with_suffix(creds_path.suffix + ".tmp")
  fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
  try:
    with os.fdopen(fd, "w") as f:
      json.dump(raw, f)
    os.replace(tmp, creds_path)
  except Exception:
    tmp.unlink(missing_ok=True)
    raise


async def disconnect_provider(data_dir: str, provider_id: str) -> None:
  """Remove only the local provider sign-in, not configuration or MCP access.

  A Claude disconnect removes every account-bound key (_CLAUDE_ACCOUNT_KEYS),
  so no trusted-device token or account id stays on disk, and keeps the rest
  such as MCP sign-ins (the CLI's own logout deletes the whole file). An
  unreadable credentials file raises rather than being discarded.

  Already-running SDKs may retain their session; this is not remote token
  revocation. Login cancellation belongs to the auth route. The Claude lock
  prevents an in-flight model-registry refresh from restoring removed tokens.
  """
  if provider_id == "claude":
    async with _claude_refresh_lock:
      path = Path(data_dir) / "cli-auth" / "claude" / ".credentials.json"
      if path.exists():
        raw = _read_claude_credentials(path)
        for key in _CLAUDE_ACCOUNT_KEYS:
          raw.pop(key, None)
        _replace_claude_credentials(path, raw)
  elif provider_id == "codex":
    (Path(data_dir) / "cli-auth" / "codex" / "auth.json").unlink(missing_ok=True)
  elif provider_id == "gemini":
    from app import key_vault
    try:
      await key_vault.vault_call("DELETE", f"/keys/{GEMINI_KEY_NAME}", caller="owner")
    except key_vault.VaultRefused as exc:
      if exc.status != 404:
        raise OSError("The key vault did not remove the Gemini key.") from exc
  else:
    raise ValueError("This provider's connection is managed elsewhere")


async def _refresh_claude_access_token(oauth: dict) -> dict:
  """Exchanges the stored refresh token for a fresh access token.

  Returns the new claudeAiOauth dict (claude_oauth_after_token_grant).
  Raises when there's no refresh token or the token endpoint rejects the
  exchange — the caller then falls back to KNOWN_MODELS, same as any other
  registry-fetch failure.

  Anthropic's OAuth refresh-token grant rotates the refresh token, so we
  persist whatever the endpoint returns (a stale refresh token would fail
  the NEXT refresh)."""
  import httpx  # local import — only the registry path needs it

  refresh_token = oauth.get("refreshToken")
  if not refresh_token:
    raise RuntimeError("claude credentials have no refresh token")
  async with httpx.AsyncClient(timeout=10.0) as client:
    resp = await client.post(
      _CLAUDE_OAUTH_TOKEN_URL,
      json={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": _CLAUDE_OAUTH_CLIENT_ID,
      },
      headers={"Content-Type": "application/json"},
    )
    resp.raise_for_status()
    data = resp.json()
  return claude_oauth_after_token_grant(data, oauth)


async def claude_access_token(data_dir: str) -> str:
  """Returns a non-expired Claude OAuth access token, refreshing it when the
  stored one has expired (or is within the refresh margin).

  The 401 root cause this fixes: the registry call read `accessToken`
  verbatim and never checked `expiresAt`, so once the CLI's access token
  expired EVERY /v1/models call 401'd and the picker silently fell back to
  the static KNOWN_MODELS list forever (the CLI refreshes its own token for
  chat turns, but that refresh never ran for this out-of-band httpx call).
  We now refresh the same way the CLI does — refresh-token grant against the
  OAuth token endpoint — and write the result back so the file stays the
  single source of truth."""
  def _token_if_fresh(oauth: dict) -> str | None:
    token = oauth.get("accessToken")
    expires_at = _finite_number(oauth.get("expiresAt"))
    if (
      token
      and expires_at is not None
      and expires_at - time.time() * 1000 >= _CLAUDE_TOKEN_REFRESH_MARGIN_MS
    ):
      return token
    return None

  creds_path, oauth = _read_claude_oauth(data_dir)
  fresh = _token_if_fresh(oauth)
  if fresh:
    return fresh
  import httpx  # local import, as in _refresh_claude_access_token

  async with _claude_refresh_lock:
    # Re-read under the lock: a coroutine that refreshed while we waited
    # already wrote a fresh token, so reusing it avoids burning a second
    # single-use rotation (the race this lock exists to close).
    creds_path, oauth = _read_claude_oauth(data_dir)
    fresh = _token_if_fresh(oauth)
    if fresh:
      return fresh
    try:
      refreshed = await _refresh_claude_access_token(oauth)
    except httpx.HTTPStatusError:
      # A chat's own CLI renews the same single-use sign-in outside this lock.
      # Refused because it got there first, its token is already stored.
      fresh = _token_if_fresh(_read_claude_oauth(data_dir)[1])
      if fresh:
        return fresh
      raise
    try:
      _write_claude_oauth(creds_path, refreshed)
    except OSError as exc:
      # The refresh succeeded but persistence failed (read-only fs, perms).
      # The token in hand is still valid for this call; log and use it
      # rather than fall back to the stale KNOWN_MODELS list. Next call
      # re-refreshes.
      log.warning("could not persist refreshed claude token: %s", exc)
    return refreshed["accessToken"]


def claude_subscription_type(data_dir: str) -> str | None:
  """Return the non-secret Claude plan identifier stored with OAuth."""
  try:
    _, oauth = _read_claude_oauth(data_dir)
  except (OSError, RuntimeError, ValueError):
    return None
  value = oauth.get("subscriptionType")
  return value if isinstance(value, str) and value.strip() else None


def claude_login_expires_at(data_dir: str) -> str | None:
  """When the stored Claude sign-in ends (ISO 8601 UTC), or None if unknown.

  This is the `refreshTokenExpiresAt` the CLI reports as `loginExpiresAt`,
  under the CLI's three rules: only a sign-in with a refresh token has an
  end, the end must be a time between 2025-01-01 and ten years from now, and
  an end more than three days before the access token's expiry is stale.
  A refresh never moves the date later; only a new sign-in does. check_auth
  already refuses credentials past it, so this lets the owner reconnect
  beforehand.

  The date is an upper bound, not an exact end: the CLI treats it as a
  window, so the sign-in can end up to three days before it.
  """
  try:
    _, oauth = _read_claude_oauth(data_dir)
  except (OSError, RuntimeError, ValueError):
    return None
  end = _claude_login_end_ms(oauth.get("refreshTokenExpiresAt"))
  if not oauth.get("refreshToken") or end is None:
    return None
  # Compare the raw stored expiry, as the CLI does: a value beyond float
  # range is Infinity there and marks the end stale. Python compares an int
  # with a float exactly, so this cannot overflow.
  access = oauth.get("expiresAt")
  if (isinstance(access, (int, float)) and not isinstance(access, bool)
      and access > end + _CLAUDE_LOGIN_END_STALE_MS):
    return None
  ended = datetime.fromtimestamp(end / 1000, timezone.utc)
  return ended.isoformat(timespec="seconds").replace("+00:00", "Z")


def claude_organization_uuid(data_dir: str) -> str:
  """Return the connected Claude organization identity, never its secrets."""
  creds_path = Path(data_dir) / "cli-auth" / "claude" / ".credentials.json"
  try:
    value = _read_claude_credentials(creds_path).get("organizationUuid")
    parsed = uuid.UUID(value) if isinstance(value, str) else None
  except (OSError, ValueError, AttributeError) as exc:
    raise RuntimeError("Claude organization identity is unavailable") from exc
  if parsed is None:
    raise RuntimeError("Claude organization identity is unavailable")
  return str(parsed)


def codex_subscription_type(data_dir: str) -> str | None:
  """Return the non-secret Codex plan identifier stored in its ID token.

  This is display metadata only. Runtime authentication and live usage still
  go through the Codex app-server, which remains authoritative.
  """
  path = Path(data_dir) / "cli-auth" / "codex" / "auth.json"
  try:
    auth = json.loads(path.read_text())
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    id_token = (
      tokens.get("id_token")
      if isinstance(tokens, dict)
      else auth.get("id_token") if isinstance(auth, dict) else None
    )
    if not isinstance(id_token, str):
      return None
    parts = id_token.split(".")
    if len(parts) != 3:
      return None
    encoded = parts[1] + "=" * (-len(parts[1]) % 4)
    payload = json.loads(base64.urlsafe_b64decode(encoded))
  except (OSError, ValueError, UnicodeError):
    return None
  if not isinstance(payload, dict):
    return None
  namespace = payload.get("https://api.openai.com/auth")
  value = (
    namespace.get("chatgpt_plan_type")
    if isinstance(namespace, dict)
    else payload.get("chatgpt_plan_type")
  )
  return value if isinstance(value, str) and value.strip() else None


async def _fetch_claude_models(data_dir: str) -> list[dict[str, Any]]:
  """Calls Anthropic's /v1/models with the stored OAuth access token.

  Raises on any non-2xx or missing credentials so the caller can fall
  back to KNOWN_MODELS. The Claude Code OAuth flow grants the
  user:inference scope which the models endpoint accepts. We use
  httpx (already a requirement) instead of pulling the `anthropic`
  SDK to keep dependency surface flat.

  The access token is refreshed in `claude_access_token` when expired —
  without that, an expired CLI token 401s here and the picker is stuck on
  the static KNOWN_MODELS fallback until the container restarts.
  """
  import httpx  # local import — only the registry path needs it

  token = await claude_access_token(data_dir)
  headers = {
    "Authorization": f"Bearer {token}",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20",
  }
  async with httpx.AsyncClient(timeout=10.0) as client:
    resp = await client.get(
      "https://api.anthropic.com/v1/models?limit=200",
      headers=headers,
    )
    resp.raise_for_status()
    payload = resp.json()
  models: list[dict[str, Any]] = []
  for entry in payload.get("data", []):
    if not isinstance(entry, dict):
      continue
    mid = entry.get("id")
    if not isinstance(mid, str):
      continue
    model: dict[str, Any] = {"id": mid}
    display_name = entry.get("display_name")
    if isinstance(display_name, str) and display_name.strip():
      model["label"] = display_name.strip()
    # Like the Codex catalog, the provider states each model's context size;
    # MODEL_CONTEXT_WINDOWS is only the offline fallback and lags new models.
    max_input = entry.get("max_input_tokens")
    if isinstance(max_input, int) and not isinstance(max_input, bool):
      model["context_window"] = max_input
    # A model that rejects the effort parameter gets an explicit empty scale;
    # every other model keeps the provider's default scale.
    capabilities = entry.get("capabilities")
    effort = capabilities.get("effort") if isinstance(capabilities, dict) else None
    if isinstance(effort, dict) and effort.get("supported") is False:
      model["effort_levels"] = []
    models.append(model)
  return models


def _codex_model_slug(entry: Any) -> str | None:
  """Extract a model id from SDK objects, raw CLI JSON dicts, or strings."""
  if isinstance(entry, str):
    return entry
  if isinstance(entry, dict):
    if entry.get("visibility") == "hide":
      return None
    slug = entry.get("slug") or entry.get("id")
    return slug if isinstance(slug, str) else None
  if getattr(entry, "visibility", None) == "hide":
    return None
  slug = getattr(entry, "slug", None) or getattr(entry, "id", None)
  return slug if isinstance(slug, str) else None


def _catalog_context_window(raw: Any) -> int | None:
  """Return the catalog's usable pre-compaction input window."""
  if not isinstance(raw, dict):
    return None
  context_window = raw.get("context_window")
  if (
    not isinstance(context_window, (int, float))
    or isinstance(context_window, bool)
    or context_window <= 0
  ):
    return None
  effective_percent = raw.get("effective_context_window_percent")
  if (
    isinstance(effective_percent, (int, float))
    and not isinstance(effective_percent, bool)
    and 0 < effective_percent <= 100
  ):
    context_window *= effective_percent / 100
  return round(context_window)


def _codex_model_entries_from_payload(payload: Any) -> list[dict[str, Any]]:
  """Extract picker metadata from raw Codex catalog JSON.

  ``codex debug models`` is deliberately the loose-schema boundary: the
  generated SDK can lag newly added effort enum members, while this parser can
  preserve the catalog's strings and let the picker display them immediately.
  """
  raw_models = payload.get("models") if isinstance(payload, dict) else payload
  if not isinstance(raw_models, list):
    return []
  entries: list[dict[str, Any]] = []
  for raw in raw_models:
    model_id = _codex_model_slug(raw)
    if not model_id:
      continue
    entry: dict[str, Any] = {"id": model_id}
    display_name = raw.get("display_name") if isinstance(raw, dict) else None
    if isinstance(display_name, str) and display_name.strip():
      entry["label"] = display_name.strip()
    levels = (
      raw.get("supported_reasoning_levels")
      if isinstance(raw, dict) else None
    )
    efforts = [
      level.get("effort")
      for level in (levels or [])
      if isinstance(level, dict) and isinstance(level.get("effort"), str)
    ]
    if efforts:
      entry["effort_levels"] = efforts
    context_window = _catalog_context_window(raw)
    if context_window is not None:
      entry["context_window"] = context_window
    entries.append(entry)
  return entries


async def _fetch_codex_models_from_cli(
  data_dir: str,
) -> list[dict[str, Any]]:
  """Fetch raw Codex model catalog JSON from `codex debug models`.

  This is the model-registry source (`_fetch_codex_models` delegates here). New
  model metadata can add enum values before the SDK types are updated; the CLI
  debug command prints the raw catalog, so model discovery tolerates that drift
  while chat execution still uses the SDK path.
  """
  codex_home = Path(data_dir) / "cli-auth" / "codex"
  codex_bin = shutil.which("codex")
  if not codex_bin:
    raise RuntimeError("codex CLI not found")
  env = dict(os.environ)
  env["CODEX_HOME"] = str(codex_home)
  proc = await asyncio.create_subprocess_exec(
    codex_bin,
    "debug",
    "models",
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE,
    env=env,
  )
  try:
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
  except asyncio.TimeoutError:
    raise RuntimeError("codex debug models timed out")
  finally:
    # A cancelled picker refresh must reap its child before releasing tool pages.
    try:
      if proc.returncode is None:
        try:
          proc.kill()
        except ProcessLookupError:
          pass
        await proc.wait()
    finally:
      # Live turns can occupy the loop's default workers. Cache advice is
      # optional, but waiting behind those turns must not stall model refresh.
      from app.file_cache import reclaim_provider_cache_sync
      try:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mobius-model-cache")
        try:
          await asyncio.get_running_loop().run_in_executor(
            executor, reclaim_provider_cache_sync, "codex",
          )
        finally:
          executor.shutdown(wait=False, cancel_futures=True)
      except Exception:
        log.debug("model probe cache advice failed", exc_info=True)
  if proc.returncode != 0:
    msg = stderr.decode("utf-8", "replace").strip()
    raise RuntimeError(f"codex debug models failed: {msg[:500]}")
  try:
    payload = json.loads(stdout.decode("utf-8"))
  except (UnicodeDecodeError, json.JSONDecodeError) as exc:
    raise RuntimeError("codex debug models returned invalid JSON") from exc
  entries = _codex_model_entries_from_payload(payload)
  if not entries:
    raise RuntimeError("codex debug models returned no model slugs")
  return entries


async def _fetch_codex_models(data_dir: str) -> list[dict[str, Any]]:
  """Reads the Codex model registry from `codex debug models`.

  The Codex SDK's `AsyncCodex.models()` was the former primary source, but the
  pinned SDK's reasoning-effort enum rejects catalog entries the current CLI
  advertises ('max'/'ultra'), so the strict parse raised on every fetch and
  always fell through to this CLI catalog anyway. The CLI `debug models`
  command prints the raw catalog, is the only result ever consumed, and never
  trips on enum drift, so it is now the sole registry source — dropping a
  guaranteed-failing SDK call, its per-fetch warning, and a wasted app-server
  subprocess. Chat execution still runs through the SDK (codex_sdk_runner);
  only model discovery reads the CLI catalog.

  The credential check gates the fetch so an unconnected Codex fails fast
  (no subprocess) and `list_models` serves KNOWN_MODELS.
  """
  codex_home = Path(data_dir) / "cli-auth" / "codex"
  if not (codex_home / "auth.json").exists():
    raise RuntimeError("codex credentials missing")
  return await _fetch_codex_models_from_cli(data_dir)


def _fresh_model_entries(
  provider_id: str, *, force_refresh: bool = False,
) -> list[dict[str, Any]] | None:
  if force_refresh:
    return None
  cached = _model_registry_cache.get(provider_id)
  if cached and time.monotonic() - cached[0] < _MODEL_CACHE_TTL_SECONDS:
    return cached[1]
  return None


# Background catalog refreshes, one per provider at most. Held here so the
# event loop's weak task references cannot drop a refresh mid-flight.
_model_refresh_tasks: dict[str, asyncio.Task] = {}


def _served_model_entries(
  data_dir: str, provider_id: str,
) -> list[dict[str, Any]] | None:
  """Any cached catalog, refreshing an expired one in the background.

  Stale-while-revalidate: an expired catalog is still the best answer for
  this caller (the refresh is a CLI subprocess or remote call, ~1 s), so only
  a provider with no cached catalog at all makes its caller wait. The
  provider's registry lock still admits one refresh at a time, and
  forget_provider_models takes that lock, so a refresh begun under an old
  sign-in cannot outlive the sign-in change.
  """
  cached = _model_registry_cache.get(provider_id)
  if cached is None:
    return None
  if time.monotonic() - cached[0] >= _MODEL_CACHE_TTL_SECONDS:
    _start_model_refresh(data_dir, provider_id)
  return cached[1]


def _start_model_refresh(
  data_dir: str, provider_id: str, *, record_failure: bool = True,
) -> None:
  """Start one background catalog refresh unless one is already running."""
  running = _model_refresh_tasks.get(provider_id)
  # A task whose loop closed never reports done(); it must not block refreshes.
  idle = running is None or running.done() or running.get_loop().is_closed()
  if idle and provider_id in _model_registry_locks:
    task = asyncio.create_task(
      _fetch_model_entries(data_dir, provider_id, record_failure=record_failure),
      name=f"model-catalog-refresh:{provider_id}",
    )
    _model_refresh_tasks[provider_id] = task
    task.add_done_callback(
      lambda done, pid=provider_id: _model_refresh_finished(pid, done)
    )


def prefetch_model_catalog(data_dir: str, provider_id: str | None) -> None:
  """Start refreshing a catalog a starting turn will check, without waiting.

  `model_supports_effort` never answers from an expired catalog: it waits for
  a refresh (a remote call, about 0.2-0.5 s for Claude) right before the CLI
  starts. Starting that refresh when the turn is admitted overlaps it with the
  turn's own setup. The check still decides: it joins this refresh and
  reuses its result. A failed or cancelled prefetch records nothing, so a
  check that starts after it settled still asks the provider itself, and a
  failure that clears during setup is not answered from the fallback. A check
  already waiting when the prefetch fails records that failure, as its own
  failed request would have, instead of waiting through a second request.
  A fresh catalog, an app provider (which answers from its
  declaration) or a refresh already in flight starts nothing.
  """
  if provider_id not in _model_registry_locks:
    return
  if isinstance(PROVIDERS.get(provider_id), AppModelProvider):
    return
  if _fresh_model_entries(provider_id) is None:
    _start_model_refresh(data_dir, provider_id, record_failure=False)


def _model_refresh_finished(provider_id: str, task: asyncio.Task) -> None:
  if _model_refresh_tasks.get(provider_id) is task:
    del _model_refresh_tasks[provider_id]
  if not task.cancelled() and task.exception() is not None:
    _model_registry_log.warning(
      "background model refresh failed for %s: %s",
      provider_id, task.exception(),
    )


async def _fetch_model_entries(
  data_dir: str, provider_id: str, *, force_refresh: bool = False,
  record_failure: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
  """Refresh one provider under its lock, or reuse a concurrent refresh.

  With record_failure=False a failed fetch raises and leaves the cache as it
  was, so the next caller asks the provider again instead of reusing a
  fallback stamped by a speculative refresh.
  """
  async with _model_registry_locks[provider_id]:
    hit = _fresh_model_entries(provider_id, force_refresh=force_refresh)
    if hit is not None:
      return provider_id, hit
    try:
      live_models = await PROVIDERS[provider_id].fetch_models(data_dir)
      entries = _live_model_entries(provider_id, live_models)
    except Exception as exc:  # noqa: BLE001 — fallback is the contract
      if not record_failure:
        raise
      return provider_id, _record_model_fetch_failure(provider_id, exc)
    _model_registry_cache[provider_id] = (time.monotonic(), entries)
    return provider_id, entries


def _record_model_fetch_failure(
  provider_id: str, exc: BaseException,
) -> list[dict[str, Any]]:
  """Cache and return the fallback for a failed fetch. Caller holds the lock."""
  prior = _model_registry_cache.get(provider_id)
  entries = _fallback_models(provider_id)
  keep_live = prior is not None and prior[1] != entries
  _model_registry_log.warning(
    "model registry fetch failed for %s: %s; %s", provider_id, exc,
    "keeping the last live catalog" if keep_live else "using KNOWN_MODELS",
  )
  if keep_live or provider_id == "mobius":
    entries = prior[1] if keep_live else entries
    # Stamp it so it expires after the retry interval, not a full TTL.
    _model_registry_cache[provider_id] = (
      time.monotonic() - _MODEL_CACHE_TTL_SECONDS + _MODEL_REFRESH_RETRY_SECONDS,
      entries,
    )
    return entries
  _model_registry_cache[provider_id] = (time.monotonic(), entries)
  return entries


async def _join_model_refresh(provider_id: str) -> list[dict[str, Any]] | None:
  """Answer from a refresh already in flight, within its one discovery wait.

  A caller that would otherwise queue behind that refresh's lock waits for it
  instead. If it failed (only a turn prefetch raises), the failure is recorded
  as the caller's own failed fetch would have been, rather than starting a
  second remote request after the first one's full timeout. None when nothing
  is in flight or the refresh was cancelled: the caller then fetches itself,
  so a prefetch failure that settled before the caller arrived is retried.
  It is also None when the catalog changed meanwhile (forget_provider_models
  after a sign-in change), so an old sign-in's failure is not recorded.
  """
  running = _model_refresh_tasks.get(provider_id)
  if (
    running is None or running.done()
    or running.get_loop() is not asyncio.get_running_loop()
  ):
    return None
  joined = _model_registry_cache.get(provider_id)
  await asyncio.wait({running})
  if running.cancelled():
    return None
  exc = running.exception()
  if exc is None:
    return running.result()[1]
  async with _model_registry_locks[provider_id]:
    hit = _fresh_model_entries(provider_id)
    if hit is not None:
      return hit
    if _model_registry_cache.get(provider_id) is not joined:
      return None
    return _record_model_fetch_failure(provider_id, exc)


async def _discover_models(
  data_dir: str, force_refresh: bool,
) -> dict[str, list[dict[str, Any]]]:
  """Discover upstream catalogues, retaining each provider's offline fallback."""
  # Serve cached reads (fresh or stale, unless forced) without taking a
  # lock. Only cold and explicitly refreshed providers wait for discovery.
  result: dict[str, list[dict[str, Any]]] = {}
  cold: list[str] = []
  for provider_id, provider in list(PROVIDERS.items()):
    if isinstance(provider, AppModelProvider) or not provider_selectable(data_dir, provider_id):
      continue
    hit = None if force_refresh else _served_model_entries(data_dir, provider_id)
    if hit is not None:
      result[provider_id] = hit
    else:
      cold.append(provider_id)

  if cold:
    # Refetch missing providers in parallel — Claude and Codex have
    # independent upstreams, so there's no reason to serialize them
    # under one lock when both are stale.
    fetched = await asyncio.gather(*(
      _fetch_model_entries(data_dir, pid, force_refresh=force_refresh)
      for pid in cold
    ))
    for pid, entries in fetched:
      result[pid] = entries

  return result


@dataclass(frozen=True)
class ModelRegistrySnapshot:
  models: dict[str, list[dict[str, Any]]]
  defaults: dict[str, str]
  replacements: dict[str, dict[str, str]]
  app_models_current: bool


async def model_registry_snapshot(
  data_dir: str, force_refresh: bool = False,
) -> ModelRegistrySnapshot:
  """Capture picker rows and selection metadata from one registry version."""
  # Broker validation needs current app declarations, but discovery itself
  # can take ownership of an added id. Reproject before taking the snapshot.
  await refresh_app_model_providers(data_dir, force=force_refresh)
  previous = PROVIDERS["mobius"].declaration
  models = await _discover_models(data_dir, force_refresh)
  if PROVIDERS["mobius"].declaration is not previous:
    await refresh_app_model_providers(data_dir)

  with _app_provider_apply_lock:
    current = _app_provider_sync_at != 0.0
    apps = [(pid, provider) for pid, provider in PROVIDERS.items()
            if isinstance(provider, AppModelProvider)]
    defaults = {pid: default_model(pid, background=True) for pid in DEFAULT_BACKGROUND_MODELS}
    broker = PROVIDERS["mobius"].registry_snapshot() if "mobius" in models else None

  # Outside the catalog cache, so a changed limit shows at once.
  if "claude" in models:
    models["claude"] = _with_compact_windows(data_dir, models["claude"])
  replacements = {}
  if broker is not None:
    models["mobius"] = broker["models"]
    defaults["mobius"] = broker["default"]
    replacements["mobius"] = broker["replacements"]
  # App rows are already in memory. A second cache could publish a stale
  # entry after a concurrent removal and outlive the adapter that supplied it.
  for pid, provider in apps:
    if provider_selectable(data_dir, pid):
      models[pid] = _live_model_entries(pid, provider.declaration["models"])
      if provider.model_installation:
        for row in models[pid]:
          row["model_installation"] = provider.model_installation
  return ModelRegistrySnapshot(
    models, {pid: mid for pid, mid in defaults.items() if pid in models and mid},
    replacements, current,
  )


async def list_models(
  data_dir: str,
  force_refresh: bool = False,
) -> dict[str, list[dict[str, Any]]]:
  """Best-effort provider rows, keeping the last catalogue on a read failure."""
  return (await model_registry_snapshot(data_dir, force_refresh)).models


async def model_supports_effort(
  data_dir: str, model: str | None, *, provider_id: str = "claude",
) -> bool:
  """Use a current capability from the selected provider at execution.

  A cold or expired Claude catalog refreshes before answering so a saved
  effort cannot reach a newly effortless model. App providers use their own
  declared catalog and never discover the owner's Claude connection.
  """
  if not model:
    return True
  # A provider removed since admission fails as "not installed".
  provider = registered_provider(provider_id)
  if isinstance(provider, AppModelProvider):
    entries = provider.declaration["models"]
  else:
    entries = _fresh_model_entries(provider_id)
    if entries is None:
      entries = await _join_model_refresh(provider_id)
    if entries is None:
      entries = (await _fetch_model_entries(data_dir, provider_id))[1]
  for entry in entries:
    if entry.get("id") == model:
      return entry.get("effort_levels") != []
  return provider_id != "claude" or MODEL_EFFORT_LEVELS.get(model) != []


def invalidate_model_cache() -> None:
  """Clears the per-provider cache. Used by tests and by the
  manage-models modal's explicit refresh path."""
  _model_registry_cache.clear()


async def forget_provider_models(provider_id: str) -> None:
  """Drop one provider's cached catalog after its sign-in changes.

  A catalog read before sign-in is the offline fallback, and one read before
  sign-out lists models that can no longer run; either would otherwise be
  served for the rest of the cache TTL. Taking the provider's registry lock
  waits out an in-flight fetch, so a result read under the old credentials
  cannot land after the pop. Callers must not hold `_claude_refresh_lock`: a
  Claude fetch may need it while holding the registry lock.
  """
  lock = _model_registry_locks.get(provider_id)
  if lock is None:
    _model_registry_cache.pop(provider_id, None)
    return
  async with lock:
    _model_registry_cache.pop(provider_id, None)
