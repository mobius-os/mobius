"""Canonical resolution of which background AI agent a scheduled app uses.

A "background agent" is a scheduled app run (for example Reflection or Memory)
that drives a Claude/Codex turn, with a fallback provider for the nights the
primary is unavailable (usage limit, outage). The platform once carried several
copies of this resolution and they drifted. This module is the source of truth
for the system ordering and for the normalization every background agent shares.

Two layers:

- **System** — the owner's Settings > background agents, in
  ``/data/shared/agent-settings.json`` under ``background_agents``: a
  ``providers`` list (one row per provider, ordered, with enabled flags) is the
  single source of truth.

- **Caller override** — a background agent may declare its own pick in ONE
  uniform shape (see :func:`resolve_background_agents`). Each app owns the
  translation from its own settings screen into that shape, so this module
  knows no app's name, settings format, or UI conventions. Normalization stays
  here so every background agent cleans a choice identically: a per-app copy of
  that step is exactly what drifted before and must not grow back.

A "choice" is ``{"provider", "model", "effort"}``; model/effort stay None when
unset so the provider SDK uses its own default (this is deliberately NOT
``providers.background_agent_settings``, which fills ``effort="medium"`` for the
Settings UI's display — the runner path wants the SDK default).

This scheduled-agent policy is intentionally separate from the optional
Subagents app. That app governs explicit, bounded coding delegation from a live
chat, including its own enable switches and recursion limit; it is not a
dependency of Memory, Reflection, or another scheduled app.
"""

from __future__ import annotations

import logging

from app import providers

log = logging.getLogger(__name__)

DEFAULT_PROVIDER = providers.DEFAULT_PROVIDER


def _clean_choice(raw: dict | None, *, default_provider: str | None = None,
                  label: str = "settings") -> dict | None:
  """Normalize one ``{provider, model, effort}`` choice, or None if unusable.

  Drops a model that clearly belongs to the other provider (a stale cross-
  provider pin) and honors an explicit ``enabled: false``. model/effort are left
  None when unset — the SDK then uses its own default.
  """
  if not isinstance(raw, dict):
    return None
  if raw.get("enabled") is False:
    return None
  provider = raw.get("provider")
  if provider not in providers.PROVIDERS:
    provider = default_provider if default_provider in providers.PROVIDERS else None
  if provider not in providers.PROVIDERS:
    return None
  model = raw.get("model")
  model = model.strip() if isinstance(model, str) and model.strip() else None
  if model and providers._model_belongs_to_other_provider(model, provider):
    log.info("%s model %r mismatches provider %r; dropping", label, model, provider)
    model = None
  model = providers.saved_background_model(provider, model)
  effort = raw.get("effort")
  effort = effort.strip() if isinstance(effort, str) and effort.strip() else None
  return {"provider": provider, "model": model, "effort": effort}


def _same_choice(a: dict | None, b: dict | None) -> bool:
  if not a or not b:
    return False
  return (
    a.get("provider") == b.get("provider")
    and (a.get("model") or None) == (b.get("model") or None)
    and (a.get("effort") or None) == (b.get("effort") or None)
  )


def _system_choices(data_dir: str) -> list[dict]:
  """The ordered, de-duplicated system provider choices from Settings."""
  default_provider = providers.resolve_default_provider(data_dir)
  global_settings = providers._load_agent_settings(data_dir)
  raw = global_settings.get("background_agents")
  background = raw if isinstance(raw, dict) else {}

  choices: list[dict] = []
  raw_choices = background.get("providers")
  if isinstance(raw_choices, list):
    for index, raw_choice in enumerate(raw_choices):
      choice = _clean_choice(raw_choice, label=f"system provider {index + 1}")
      if choice and not any(_same_choice(choice, existing) for existing in choices):
        choices.append(choice)

  if not choices:
    primary = _clean_choice(
      {"provider": default_provider, "model": global_settings.get("model"),
       "effort": global_settings.get("effort")},
      default_provider=default_provider, label="system default")
    if primary:
      choices.append(primary)

  if not choices:
    choices.append({"provider": default_provider, "model": None, "effort": None})
  return choices


def resolve_background_agents(data_dir: str, override: dict | None = None) -> dict:
  """Resolve ``{"primary", "fallback"}`` choices for a background-agent run.

  ``override`` is the caller's own declaration, in one uniform shape shared by
  every background agent::

    {"primary":  {"provider", "model", "effort"} | None,
     "fallback": {"provider", "model", "effort"} | None}

  An ABSENT key means "no preference — inherit the system default". A PRESENT
  key owns that slot outright, so an explicit ``None`` fallback means "run
  without a second agent" rather than "inherit one". A present primary that
  normalizes to nothing usable falls back to the system primary rather than
  leaving the run with no agent at all.

  Each app translates its own settings screen into this shape; this module
  deliberately knows no app's name or settings format. ``fallback`` is None
  when there is no distinct second agent.
  """
  providers.sync_app_model_providers(data_dir)
  declared = override if isinstance(override, dict) else {}

  choices = _system_choices(data_dir)
  primary = choices[0]
  fallback = choices[1] if len(choices) > 1 else None

  if "primary" in declared:
    declared_primary = _clean_choice(
      declared.get("primary"),
      default_provider=(primary or {}).get("provider") or DEFAULT_PROVIDER,
      label="caller primary",
    )
    if declared_primary:
      primary = declared_primary

  if "fallback" in declared:
    fallback = _clean_choice(declared.get("fallback"), label="caller fallback")

  if _same_choice(primary, fallback):
    fallback = None
  return {"primary": primary, "fallback": fallback}


def resolve_background_provider(
  data_dir: str, db, *, prefer_provider: str | None = None,
) -> dict:
  """Pick the provider for unattended / app-initiated agent work.

  Walks the owner's ordered background-agents list (``_system_choices``) and
  returns the first choice whose provider is connected AND currently within
  quota (``provider_availability.provider_within_quota``). If none qualify, it
  falls back to the first connected entry, else the first entry — the owner's
  stated rule: try each in order, and if none have quota use the first anyway
  (it will hit its limit, which is acceptable).

  ``prefer_provider`` (e.g. the chat's current provider on a reused autopilot
  chat) leads the walk when it is present in the list and within quota, so a
  transient quota flip does not needlessly fragment a running conversation onto
  a different provider.

  Returns a full ``{provider, model, effort}`` choice; model/effort may be None
  (the SDK then uses its own default). This is the single quota-aware resolver
  every unattended provider selection routes through, replacing the older
  primary-only pick that never actually failed over on a usage limit.
  """
  from app.provider_availability import provider_within_quota

  choices = _system_choices(data_dir)
  if prefer_provider:
    for index, choice in enumerate(choices):
      if choice["provider"] == prefer_provider and index != 0:
        choices = [choice] + [c for c in choices if c is not choice]
        break

  def connected(choice: dict) -> bool:
    return providers.PROVIDERS[choice["provider"]].check_auth(data_dir) is None

  for choice in choices:
    if connected(choice) and provider_within_quota(db, choice["provider"]):
      return choice
  for choice in choices:
    if connected(choice):
      return choice
  return choices[0]


def resolve_background_chat_choice(
  data_dir: str, db, *, prefer_provider: str | None = None,
) -> dict:
  """Return one complete provider + frozen chat-settings choice.

  Background chat creators must persist the provider, model, and effort from
  the same resolved choice.  Returning those values as one card keeps callers
  from selecting a fallback provider while accidentally snapshotting the
  interactive model/effort (or dropping the background effort altogether).
  """
  choice = resolve_background_provider(
    data_dir, db, prefer_provider=prefer_provider,
  )
  provider = str(choice["provider"])
  if provider == "mobius" and not providers.PROVIDERS["mobius"].declaration["models"]:
    # A scheduled run may precede the first picker read after a restart.
    # This synchronous resolver already probes provider availability; hydrate
    # only this cold service catalogue, never unrelated connected providers.
    import httpx
    try:
      providers.PROVIDERS["mobius"]._refresh_catalogue(data_dir)
    except (OSError, ValueError, httpx.HTTPError) as exc:
      if not providers.PROVIDERS["mobius"].declaration["models"]:
        raise RuntimeError("Möbius model catalogue is unavailable; no background model was selected") from exc
  # A background choice with no pinned model means the provider's background
  # default, not the interactive model currently stored in owner settings.
  model = choice.get("model") or providers.default_model(provider, background=True)
  selection = providers.snapshot_chat_agent_settings(
    data_dir, provider, model=model, effort=choice.get("effort"),
  )
  if selection is None:
    raise RuntimeError(
      f"Background model {model or '(none)'} is unavailable for {provider}; "
      "choose a current model."
    )
  return {"provider": provider, "agent_settings": selection}
