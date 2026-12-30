"""Provider-plan usage snapshots for Settings and the chat brain.

Reads are the common case. Mutations are deliberately narrow: Codex reset
redemption rides its official app-server client, while Claude's guarded
extra-usage and limit-reset controls mirror private routes used by Claude Code.
Every irreversible reset claim is revalidated against a fresh provider offer.
Allowance mutations invalidate readings at their owning boundary, not when a
particular view happens to reopen.
"""

from __future__ import annotations

import asyncio
import copy
import concurrent.futures as _cf
import functools
import hashlib
import json
import logging
import math
import os
import shutil
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from starlette.concurrency import run_in_threadpool

from app import providers
from app.runtime_identity import broker_request
from app.storage_io import atomic_write

log = logging.getLogger(__name__)

_CLAUDE_EXTRA_USAGE_URL = (
  "https://api.anthropic.com/api/oauth/organizations/"
  "{organization_uuid}/overage_spend_limit"
)
_CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
_CLAUDE_RESET_USAGE_URL = (
  "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1"
)
_CLAUDE_RESET_URL = (
  "https://api.anthropic.com/api/organizations/"
  "{organization_uuid}/reset_rate_limits"
)
_CLAUDE_RESET_PROGRAM = "cedar_ember"
_PROVIDER_TIMEOUT_SECONDS = 12.0
# Every open chat pane refreshes its provider's allowance when a turn ends, so
# parallel chats and browsers converge on this read. Claude's usage service
# rate-limits it; one reading per half minute is ample for a gauge.
_PROVIDER_USAGE_FRESH_SECONDS = 30.0
# Reading Codex's allowance starts its whole app-server process, so while
# nothing here spends it the reading is held longer. Spending it here
# (`spending_allowance`) or an explicit refresh (`provider_usage_due`) ends
# the longer hold.
_PROVIDER_USAGE_IDLE_SECONDS = {"codex": 5 * 60.0}
_PROVIDER_USAGE_STALE_SECONDS = 10 * 60.0
# When a provider refuses the read (HTTP 429 without a usable Retry-After), the
# next probe waits this long, doubling per consecutive refusal up to the stale
# bound. Probing again sooner only extends the refusal.
_PROVIDER_USAGE_REFUSED_BACKOFF_SECONDS = 60.0
# Claude's usage-only endpoint can briefly return no windows while ordinary
# chat authentication and model discovery remain healthy. Retry only this
# observed cold-read failure; Codex already owns a bounded protocol timeout and
# Möbius can truthfully have no measurable balance yet.
_CLAUDE_COLD_RETRY_DELAYS = (0.25, 0.75)

# One browser query is shared across panes, but several browser sessions can
# still open the same provider at once. Keep the external probe single-flight
# per installation/provider and retain one recent successful observation for
# short outages. Production has one configured data_dir and three providers,
# so these maps are intrinsically bounded by the provider registry.

@dataclass
class _CachedProviderUsage:
  observed_at: float
  # Monotonic time before which callers reuse ``snapshot`` without probing:
  # the fresh window after a read, or a backoff after the provider refused.
  next_check_at: float
  snapshot: dict[str, Any]
  stale: bool = False
  consecutive_refusals: int = 0


class ProviderUsageRefused(RuntimeError):
  """The provider rate-limited the usage read itself (not the chat)."""

  def __init__(self, provider_id: str, retry_after: float | None):
    super().__init__(f"{provider_id} usage read rate-limited")
    self.retry_after = retry_after


def _retry_after_seconds(response: httpx.Response) -> float | None:
  try:
    value = float(response.headers.get("retry-after", ""))
  except ValueError:
    return None
  return value if math.isfinite(value) and value > 0 else None


def _refusal_backoff(refusals: int) -> float:
  # Stop doubling at the ceiling, even after days of continuous refusals.
  delay = _PROVIDER_USAGE_REFUSED_BACKOFF_SECONDS
  for _ in range(refusals - 1):
    if delay >= _PROVIDER_USAGE_STALE_SECONDS:
      break
    delay *= 2
  return min(delay, _PROVIDER_USAGE_STALE_SECONDS)


# Readers and invalidators all run on the server's one event loop: the
# asyncio lock coalesces probes, and the generation fences an invalidation
# that lands while a probe awaits. Nothing here is shared with other threads.
_provider_usage_cache: dict[tuple[str, str], _CachedProviderUsage] = {}
_provider_usage_locks: dict[tuple[str, str], asyncio.Lock] = {}
_provider_usage_generation: dict[tuple[str, str], int] = {}
_provider_usage_due_at: dict[tuple[str, str], float] = {}
_provider_allowance_spenders: dict[tuple[str, str], int] = {}
_claude_reset_locks: dict[tuple[str, str], asyncio.Lock] = {}


def forget_provider_usage(provider_id: str, data_dir: str) -> None:
  """Discard superseded allowance readings, including probes still in flight."""
  key = _cache_key(provider_id, data_dir)
  _provider_usage_generation[key] = _provider_usage_generation.get(key, 0) + 1
  _provider_usage_cache.pop(key, None)
  _last_reading_path(data_dir, provider_id).unlink(missing_ok=True)


def provider_usage_due(provider_id: str, data_dir: str) -> None:
  """Hold the current reading, or one still in flight, no longer than usual.

  For work that spends allowance, and for a caller that needs the freshest
  reading. It never shortens the ordinary fresh window or a refusal
  backoff, so many turns ending together still share one probe.
  """
  key = _cache_key(provider_id, data_dir)
  _provider_usage_due_at[key] = time.monotonic()
  cached = _provider_usage_cache.get(key)
  if cached is not None and not cached.stale and cached.snapshot.get("state") == "ready":
    cached.next_check_at = min(
      cached.next_check_at, cached.observed_at + _PROVIDER_USAGE_FRESH_SECONDS,
    )


@contextmanager
def spending_allowance(provider_id: str, data_dir: str) -> Iterator[None]:
  """Keep readings on the ordinary fresh window while this work spends allowance.

  Wraps every call here that uses the provider's plan: a turn, a compaction
  or a side question. The longer idle hold returns once none is running.
  """
  key = _cache_key(provider_id, data_dir)
  _provider_allowance_spenders[key] = _provider_allowance_spenders.get(key, 0) + 1
  provider_usage_due(provider_id, data_dir)
  try:
    yield
  finally:
    _provider_allowance_spenders[key] -= 1
    provider_usage_due(provider_id, data_dir)


def provider_allowance_changed(provider_id: str, data_dir: str) -> None:
  """Discard superseded readings before asking every open display to reread.

  A provider can commit an allowance change before its response is lost.
  Mutation callers use this boundary even on uncertain outcomes; it refreshes
  observations, never repeats an account action or erases reset receipts.
  """
  forget_provider_usage(provider_id, data_dir)
  from app.broadcast import get_system_broadcast
  get_system_broadcast().publish({
    "type": "provider_usage_changed", "provider": provider_id,
  })


class ClaudeResetOfferChanged(RuntimeError):
  """The confirmed Claude reset no longer matches the provider's offer."""

_CLAUDE_WINDOW_LABELS = {
  "five_hour": "5-hour",
  "seven_day": "Weekly",
  "seven_day_opus": "Opus weekly",
  "seven_day_sonnet": "Sonnet weekly",
  "seven_day_oauth_apps": "Connected apps weekly",
  "seven_day_overage_included": "Extra usage weekly",
  "monthly": "Monthly",
  "monthly_agent_sdk": "Agent SDK monthly",
  "agent_sdk_monthly": "Agent SDK monthly",
}
_CLAUDE_WINDOW_ORDER = tuple(_CLAUDE_WINDOW_LABELS)
# Typed meanings the chat's brain gauge selects by; every other window is
# shown by label only.
_CLAUDE_WINDOW_KINDS = {"five_hour": "five_hour", "seven_day": "weekly"}

_PLAN_LABELS = {
  "free": "Free plan",
  "go": "Go plan",
  "plus": "Plus plan",
  "pro": "Pro plan",
  "prolite": "Pro plan",
  "max": "Max plan",
  "team": "Team plan",
  "business": "Business plan",
  "self_serve_business_usage_based": "Business plan",
  "enterprise": "Enterprise plan",
  "enterprise_cbp_usage_based": "Enterprise plan",
  "edu": "Education plan",
  "api": "API billing",
  "api_key": "API billing",
}


def plan_label(raw: Any) -> str | None:
  if hasattr(raw, "value"):
    raw = raw.value
  if not isinstance(raw, str) or not raw.strip():
    return None
  value = raw.strip().lower().replace("-", "_").replace(" ", "_")
  if value == "unknown":
    return None
  known = _PLAN_LABELS.get(value)
  if known:
    return known
  return f"{value.replace('_', ' ').title()} plan"


def _percent(raw: Any, *, precision: int = 1) -> float | int | None:
  if isinstance(raw, bool):
    return None
  try:
    value = float(raw)
  except (TypeError, ValueError):
    return None
  if not 0 <= value:
    return None
  # Past the limit (for example on extra usage) a provider can report more
  # than 100%. That is the reading that matters most, so show it as full
  # rather than dropping the whole window.
  value = min(value, 100.0)
  rounded = round(value, precision)
  return int(rounded) if rounded.is_integer() else rounded


def _reset_iso(raw: Any) -> str | None:
  if raw is None or isinstance(raw, bool):
    return None
  if isinstance(raw, (int, float)):
    seconds = float(raw)
    if seconds > 10_000_000_000:
      seconds /= 1000
    try:
      return datetime.fromtimestamp(seconds, tz=UTC).isoformat()
    except (OSError, OverflowError, ValueError):
      return None
  if not isinstance(raw, str) or not raw.strip():
    return None
  value = raw.strip()
  try:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
  except ValueError:
    return None
  if parsed.tzinfo is None:
    parsed = parsed.replace(tzinfo=UTC)
  return parsed.astimezone(UTC).isoformat()


def _reset_expired(raw: Any) -> bool:
  expiry = _reset_iso(raw)
  return expiry is not None and datetime.fromisoformat(expiry) <= datetime.now(UTC)


def _humanize_window_id(window_id: str) -> str:
  return window_id.replace("_", " ").strip().title()


def _window(
  window_id: str,
  kind: str,
  label: str,
  used_percent: Any,
  resets_at: Any,
) -> dict[str, Any] | None:
  used = _percent(used_percent)
  if used is None:
    return None
  return {
    "id": window_id,
    "kind": kind,
    "label": label,
    "used_percent": used,
    "resets_at": _reset_iso(resets_at),
  }


def normalize_claude_usage(
  payload: Any,
  *,
  subscription_type: Any = None,
) -> dict[str, Any]:
  """Normalize Claude's evolving usage document into stable display windows."""
  source = payload if isinstance(payload, dict) else {}
  ordered_ids = [
    *[key for key in _CLAUDE_WINDOW_ORDER if key in source],
    *[key for key in source if key not in _CLAUDE_WINDOW_LABELS],
  ]
  windows: list[dict[str, Any]] = []
  for window_id in ordered_ids:
    raw = source.get(window_id)
    if not isinstance(raw, dict):
      continue
    normalized = _window(
      window_id,
      _CLAUDE_WINDOW_KINDS.get(window_id, "other"),
      _CLAUDE_WINDOW_LABELS.get(window_id, _humanize_window_id(window_id)),
      raw.get("utilization", raw.get("used_percentage")),
      raw.get("resets_at", raw.get("resetsAt")),
    )
    if normalized is not None:
      windows.append(normalized)
  # Extra usage is a separate paid allowance. It is not a plan-window reset:
  # a subscription can be at its session limit while this budget is enabled.
  # Keep only the decision-grade facts the recovery UI needs; amounts remain
  # provider-owned billing data and can be absent for unlimited accounts.
  raw_extra = source.get("extra_usage")
  raw_extra = raw_extra if isinstance(raw_extra, dict) else {}
  extra_enabled = raw_extra.get("is_enabled") is True
  extra_used = _percent(raw_extra.get("utilization"))
  # Enabled and available are separate facts. Without provider utilization,
  # the UI may report the setting but must not promise a chargeable retry.
  extra_available = False
  if extra_enabled:
    extra_available = None if extra_used is None else extra_used < 100
  extra_usage = {
    "enabled": extra_enabled,
    "available": extra_available,
    "used_percent": extra_used,
    "manageable": isinstance(raw_extra.get("is_enabled"), bool),
  }
  return {
    "state": "ready" if windows else "unavailable",
    "plan_label": plan_label(subscription_type),
    "windows": windows,
    "credit_balance": None,
    "extra_usage": extra_usage,
    "reset_credits": _claude_reset_credits(source.get("cedar_ember")),
  }


def _claude_reset_credits(summary: Any) -> dict[str, Any] | None:
  """Normalize Claude Code's private ``cedar_ember`` reset offer.

  The provider chooses the next grant and reports whether it is usable now.
  Möbius never guesses eligibility from the visible usage percentages: only a
  currently selected, provider-marked usable grant becomes redeemable.
  """
  if not isinstance(summary, dict) or not isinstance(summary.get("eligible"), bool):
    return None
  raw_grants = summary.get("grants")
  credits_complete = isinstance(raw_grants, list)
  raw_grants = raw_grants if credits_complete else []
  grants: list[dict[str, Any]] = []
  total = 0
  for raw in raw_grants:
    if not isinstance(raw, dict):
      credits_complete = False
      continue
    grant_id = raw.get("id")
    resets_left = raw.get("resets_left")
    if (
      not isinstance(grant_id, str)
      or not grant_id
      or isinstance(resets_left, bool)
      or not isinstance(resets_left, int)
      or resets_left < 0
    ):
      credits_complete = False
      continue
    total += resets_left
    grants.append({
      "id": grant_id,
      "title": raw.get("label") if isinstance(raw.get("label"), str) else None,
      "resets_left": resets_left,
      "expires_at": _reset_iso(raw.get("ends_at")),
      "usable_now": raw.get("usable_now") is True,
      "use_requires_limit": raw.get("use_requires_limit") is not False,
      "paused": raw.get("paused") is True,
      "clears": [
        value for value in raw.get("clears", [])
        if isinstance(value, str)
      ] if isinstance(raw.get("clears"), list) else [],
    })
  next_id = summary.get("next_grant_id")
  selected = next((grant for grant in grants if grant["id"] == next_id), None)
  redeemable = bool(
    summary.get("eligible") is True
    and selected is not None
    and selected["resets_left"] > 0
    and selected["usable_now"] is True
    and selected["paused"] is False
    and not _reset_expired(selected["expires_at"])
  )
  return {
    "available_count": total,
    "credits": grants,
    "credits_complete": credits_complete,
    "eligible": summary.get("eligible") is True,
    "ineligible_reason": (
      summary.get("ineligible_reason")
      if isinstance(summary.get("ineligible_reason"), str) else None
    ),
    "at_limit": summary.get("at_limit") is True,
    "next_credit_id": selected["id"] if selected is not None else None,
    "redeemable": redeemable,
    "weekly_resets_at": _reset_iso(summary.get("weekly_resets_at")),
    "cooldown_until": _reset_iso(summary.get("cooldown_until")),
  }


def _codex_window_label(raw: dict[str, Any], fallback: str) -> str:
  duration = raw.get("window_duration_mins", raw.get("windowDurationMins"))
  if duration == 300:
    return "5-hour"
  if duration == 10_080:
    return "7-day"
  if isinstance(duration, (int, float)) and duration > 0:
    hours = duration / 60
    if hours.is_integer():
      return f"{int(hours)}-hour"
  return fallback


def _codex_window_kind(raw: dict[str, Any], window_id: str) -> str:
  duration = raw.get("window_duration_mins", raw.get("windowDurationMins"))
  if duration == 10_080 or (duration is None and window_id == "secondary"):
    return "weekly"
  if duration == 300 or (duration is None and window_id == "primary"):
    return "five_hour"
  return "other"


def normalize_codex_usage(
  payload: Any,
  *,
  plan_type: Any = None,
) -> dict[str, Any]:
  """Normalize Codex account/rate-limit protocol data for Settings."""
  source = payload if isinstance(payload, dict) else {}
  limits = source.get("rate_limits", source.get("rateLimits"))
  limits = limits if isinstance(limits, dict) else {}
  plan = plan_type or limits.get("plan_type", limits.get("planType"))
  windows: list[dict[str, Any]] = []
  for key, fallback in (("primary", "Current window"), ("secondary", "Weekly")):
    raw = limits.get(key)
    if not isinstance(raw, dict):
      continue
    normalized = _window(
      key,
      _codex_window_kind(raw, key),
      _codex_window_label(raw, fallback),
      raw.get("used_percent", raw.get("usedPercent")),
      raw.get("resets_at", raw.get("resetsAt")),
    )
    if normalized is not None:
      windows.append(normalized)

  credit_balance = None
  credits = limits.get("credits")
  if isinstance(credits, dict):
    if credits.get("unlimited") is True:
      credit_balance = "Unlimited credits"
    elif credits.get("has_credits", credits.get("hasCredits")) is True:
      balance = credits.get("balance")
      if isinstance(balance, str) and balance.strip():
        credit_balance = f"{balance.strip()} credits"

  return {
    "state": "ready" if windows else "unavailable",
    "plan_label": plan_label(plan),
    "windows": windows,
    "credit_balance": credit_balance,
    "reset_credits": _codex_reset_credits(
      source.get("rate_limit_reset_credits", source.get("rateLimitResetCredits"))
    ),
  }


def _epoch_to_iso(value: Any) -> str | None:
  """Codex reports credit timestamps as Unix seconds; the UI wants ISO-8601."""
  if isinstance(value, bool):
    return None
  try:
    return datetime.fromtimestamp(int(value), tz=UTC).isoformat()
  except (TypeError, ValueError, OverflowError, OSError):
    return None


def _codex_reset_credits(summary: Any) -> dict[str, Any] | None:
  """Surface banked rate-limit resets for Settings.

  The read RPC always carries ``available_count``; the ``credits`` detail rows
  (with expiry) are present only when Codex's backend chooses to include them,
  so callers must render gracefully from the count alone. Only rows the backend
  still marks redeemable are forwarded — a ``redeemed``/``redeeming`` row would
  invite a click that can only fail.
  """
  if not isinstance(summary, dict):
    return None
  available = summary.get("available_count", summary.get("availableCount"))
  try:
    available = int(available)
  except (TypeError, ValueError):
    return None
  if available < 0:
    return None

  rows: list[dict[str, Any]] = []
  raw_rows = summary.get("credits")
  if isinstance(raw_rows, list):
    for raw in raw_rows:
      if not isinstance(raw, dict):
        continue
      status = raw.get("status")
      if status not in (None, "available", "unknown"):
        continue
      credit_id = raw.get("id")
      rows.append({
        "id": credit_id if isinstance(credit_id, str) else None,
        "title": raw.get("title"),
        "description": raw.get("description"),
        "expires_at": _epoch_to_iso(raw.get("expires_at", raw.get("expiresAt"))),
        "granted_at": _epoch_to_iso(raw.get("granted_at", raw.get("grantedAt"))),
      })

  return {"available_count": available, "credits": rows}


def _units(raw: Any) -> float | None:
  if isinstance(raw, bool):
    return None
  try:
    value = float(raw)
  except (TypeError, ValueError):
    return None
  return value if value >= 0 else None


def _first_units(source: dict[str, Any], keys: tuple[str, ...]) -> float | None:
  for key in keys:
    value = _units(source.get(key))
    if value is not None:
      return value
  return None


# What Möbius shows as one credit, in micro-credits: $1 buys 1,000 credits.
# The same step as frontend/src/lib/creditsMoney.js.
_MICRO_PER_SHOWN_CREDIT = 1_000


def bought_credits_unusable(payload: dict[str, Any]) -> bool:
  """Whether the owner has bought credits that cannot pay for models now, such
  as while a card payment is disputed: the gateway then counts none of them in
  ``spendable_units``, only what it holds itself.
  """
  credits, balance = payload.get("credits"), payload.get("balance")
  if not isinstance(credits, dict) or not isinstance(balance, dict):
    return False
  spendable, available = (
    _units(balance.get(name)) for name in ("spendable_units", "available_units"))
  if spendable is None or available is None or not _units(credits.get("bought_micro")):
    return False
  return spendable <= max(0, available - (_units(balance.get("debt_units")) or 0))


def _mobius_credit_balance(payload: dict[str, Any]) -> str | None:
  """Everything the owner's credits can still pay for, as ``"3640.25 credits"``.

  Unrounded: the screens round it as they round every credit amount. None
  while the credits they bought cannot be read.
  """
  parts = [_units(payload["credits"].get(name)) for name in (
    "bought_micro", "model_only_micro", "owed_micro")]
  if None in parts:
    return None
  bought, model_only, owed = parts
  if bought_credits_unusable(payload):
    bought = 0
  micro = int(max(0, bought + model_only - owed))
  return f"{Decimal(micro) / _MICRO_PER_SHOWN_CREDIT:f} credits"


def normalize_mobius_usage(payload: Any) -> dict[str, Any]:
  """Normalize the owner's Möbius credit.

  A gateway that reports the one credit balance gives a balance and no gauge:
  money in a wallet has no "full". An older one's grants fill one gauge.
  """
  source = payload if isinstance(payload, dict) else {}
  if isinstance(source.get("credits"), dict):
    shown = _mobius_credit_balance(source)
    return {
      "state": "ready" if shown is not None else "unavailable",
      "plan_label": "Möbius",
      "windows": [],
      "credit_balance": shown,
      # Credits can be there and not pay, such as while a payment is disputed.
      "credit_spendable": bool(_units((source.get("balance") or {}).get("spendable_units"))),
    }
  balance = source.get("balance")
  balance = balance if isinstance(balance, dict) else source
  plan = source.get("plan")
  plan = plan if isinstance(plan, dict) else {}
  raw_plan_label = plan.get("label")
  mobius_plan_label = (
    raw_plan_label.strip()
    if isinstance(raw_plan_label, str) and raw_plan_label.strip()
    else "Möbius"
  )

  used_percent = _percent(
    balance.get("used_percent", balance.get("usedPercent"))
  )
  remaining_percent = _percent(
    balance.get("remaining_percent", balance.get("remainingPercent")),
    precision=2,
  )
  remaining = _first_units(balance, ("spendable_units", "remaining_units"))
  used = _first_units(balance, ("used_units", "spent_units", "consumed_units"))
  total = _first_units(
    balance,
    ("total_units", "granted_units", "credit_limit_units", "limit_units"),
  )
  grants = balance.get("grants")
  grants = grants if isinstance(grants, list) else []
  eligible_grants = [
    grant for grant in grants
    if isinstance(grant, dict)
    and grant.get("revoked") is not True
  ]
  active_grants = [
    grant for grant in eligible_grants
    if (_first_units(grant, ("available_units",)) or 0) > 0
  ]
  if total is None:
    grant_totals = [
      _first_units(
        grant,
        ("original_units", "granted_units", "amount_units", "total_units"),
      )
      for grant in eligible_grants
    ]
    known_totals = [value for value in grant_totals if value is not None]
    if known_totals:
      total = sum(known_totals)
  if total is None and used is not None and remaining is not None:
    total = used + remaining
  if used is None and total is not None and remaining is not None:
    used = max(0, total - remaining)
  if remaining_percent is None and remaining is not None and total and total > 0:
    remaining_percent = _percent((remaining / total) * 100, precision=2)
  if used_percent is None:
    if used is not None and total is not None and total > 0:
      used_percent = _percent((used / total) * 100)

  window = (
    _window("api_credits", "api_credits", "API credits", used_percent, None)
    if used_percent is not None else None
  )
  if window is not None:
    window["remaining_percent"] = remaining_percent
    expiries = [
      normalized
      for grant in active_grants
      if (normalized := _reset_iso(grant.get("expires_at"))) is not None
    ]
    window["expires_at"] = min(expiries) if expiries else None
  return {
    "state": "ready" if window is not None else "unavailable",
    "plan_label": mobius_plan_label,
    "windows": [window] if window is not None else [],
    "credit_balance": None,
  }


async def _fetch_claude_usage(data_dir: str) -> dict[str, Any]:
  subscription_type = providers.claude_subscription_type(data_dir)
  token = await providers.claude_access_token(data_dir)
  headers = {
    "Authorization": f"Bearer {token}",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20",
    "Content-Type": "application/json",
  }
  async with httpx.AsyncClient(timeout=5.0) as client:
    for delay in (0.0, *_CLAUDE_COLD_RETRY_DELAYS):
      if delay:
        await asyncio.sleep(delay)
      # The reset-offer read skips spend data, so paid extra usage comes from
      # the ordinary read; the reset read contributes only its offer.
      responses = await asyncio.gather(
        client.get(_CLAUDE_USAGE_URL, headers=headers),
        client.get(_CLAUDE_RESET_USAGE_URL, headers=headers),
      )
      for response in responses:
        if response.status_code == 429:
          raise ProviderUsageRefused("claude", _retry_after_seconds(response))
        response.raise_for_status()
      usage, reset = (response.json() for response in responses)
      if isinstance(usage, dict) and isinstance(reset, dict):
        usage = {**usage, "cedar_ember": reset.get("cedar_ember")}
      snapshot = normalize_claude_usage(
        usage,
        subscription_type=subscription_type,
      )
      if snapshot.get("state") != "unavailable":
        break
    return snapshot


async def set_claude_extra_usage(
  data_dir: str,
  *,
  enabled: bool,
) -> dict[str, Any]:
  """Toggle an already-provisioned Claude extra-usage allowance.

  Claude Code 2.1.273 uses this exact route for its reversible overage
  switch. First-time setup is deliberately excluded because it also chooses
  a spend limit and payment method, which remain provider-owned.
  """
  token = await providers.claude_access_token(data_dir)
  organization_uuid = providers.claude_organization_uuid(data_dir)
  headers = {
    "Authorization": f"Bearer {token}",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20",
    "Content-Type": "application/json",
  }
  try:
    async with httpx.AsyncClient(timeout=12.0) as client:
      response = await client.put(
        _CLAUDE_EXTRA_USAGE_URL.format(
          organization_uuid=organization_uuid,
        ),
        headers=headers,
        json={"is_enabled": enabled},
      )
      response.raise_for_status()
  finally:
    provider_allowance_changed("claude", data_dir)
  return await read_provider_usage("claude", data_dir)


def _claude_reset_intent_path(data_dir: str, organization_uuid: str) -> Path:
  account = hashlib.sha256(organization_uuid.encode("utf-8")).hexdigest()[:32]
  return (
    Path(data_dir) / ".provider-usage" / "claude-reset-intents"
    / f"{account}.json"
  )


def _load_claude_reset_intent(path: Path) -> dict[str, Any] | None:
  try:
    source = json.loads(path.read_text(encoding="utf-8"))
  except FileNotFoundError:
    return None
  except (OSError, ValueError):
    return {"invalid": True}
  if not isinstance(source, dict) or source.get("version") != 1:
    return {"invalid": True}
  request_id = source.get("request_id")
  credit_id = source.get("credit_id")
  resets_left_before = source.get("resets_left_before")
  last_result = source.get("last_result")
  if (
    not isinstance(request_id, str)
    or not request_id
    or not isinstance(credit_id, str)
    or not credit_id
    or isinstance(resets_left_before, bool)
    or not isinstance(resets_left_before, int)
    or resets_left_before <= 0
    or (
      last_result is not None
      and (
        not isinstance(last_result, dict)
        or last_result.get("outcome") not in {"reset", "already_used", "cooldown"}
      )
    )
  ):
    return {"invalid": True}
  return {
    "version": 1,
    "request_id": request_id,
    "credit_id": credit_id,
    "resets_left_before": resets_left_before,
    "last_result": last_result,
  }


def _write_claude_reset_intent(
  path: Path,
  *,
  request_id: str,
  credit_id: str,
  resets_left_before: int,
  last_result: dict[str, Any] | None = None,
) -> None:
  atomic_write(
    path,
    json.dumps({
      "version": 1,
      "request_id": request_id,
      "credit_id": credit_id,
      "resets_left_before": resets_left_before,
      "last_result": last_result,
    }, sort_keys=True) + "\n",
    mode=0o600,
  )


def _clear_claude_reset_intent(path: Path) -> None:
  with suppress(FileNotFoundError):
    path.unlink()


def _claude_reset_offer_superseded(snapshot: Any, credit_id: str) -> bool:
  """Return whether a fresh provider snapshot retired the pending offer."""
  if not _claude_reset_offers_complete(snapshot):
    return False
  summary = snapshot["reset_credits"]
  credits = summary["credits"]
  next_credit_id = summary.get("next_credit_id")
  if isinstance(next_credit_id, str) and next_credit_id != credit_id:
    return True
  credit = next((
    item for item in credits
    if isinstance(item, dict) and item.get("id") == credit_id
  ), None)
  if credit is None:
    return True
  return _reset_expired(credit.get("expires_at"))


def _claude_reset_offers_complete(snapshot: Any) -> bool:
  """Return whether absence from this snapshot is provider evidence."""
  if not isinstance(snapshot, dict):
    return False
  summary = snapshot.get("reset_credits")
  if not isinstance(summary, dict):
    return False
  credits = summary.get("credits")
  if not isinstance(credits, list):
    return False
  # Hand-built internal snapshots predate this marker; a concrete list was
  # already their completeness witness. Normalized provider data marks a
  # malformed or missing grants field explicitly instead of coercing it into
  # an authoritative empty catalogue.
  return summary.get("credits_complete", True) is True


def _claude_reset_offer(
  snapshot: Any,
  credit_id: str,
  *,
  require_redeemable: bool,
) -> int | None:
  if not isinstance(snapshot, dict):
    return None
  summary = snapshot.get("reset_credits")
  if not isinstance(summary, dict):
    return None
  if require_redeemable and (
    summary.get("redeemable") is not True
    or summary.get("next_credit_id") != credit_id
  ):
    return None
  credits = summary.get("credits")
  if not isinstance(credits, list):
    return None
  for credit in credits:
    if not isinstance(credit, dict) or credit.get("id") != credit_id:
      continue
    if require_redeemable and _reset_expired(credit.get("expires_at")):
      return None
    resets_left = credit.get("resets_left")
    if (
      not isinstance(resets_left, bool)
      and isinstance(resets_left, int)
      and resets_left >= 0
    ):
      return resets_left
  return None


def _unknown_claude_reset() -> dict[str, Any]:
  return {
    "outcome": "unknown",
    "reason": "pending_reconciliation",
    "resets_left": None,
    "cleared": [],
    "weekly_resets_at": None,
    "pending": True,
  }


def _claude_reset_result(payload: Any) -> dict[str, Any] | None:
  source = payload if isinstance(payload, dict) else {}
  outcome = source.get("result")
  allowed = {
    "reset", "already_used", "not_limited", "cooldown", "ineligible",
    "unavailable",
  }
  if outcome not in allowed:
    return None
  return {
    "outcome": outcome,
    "reason": source.get("reason") if isinstance(source.get("reason"), str) else None,
    "resets_left": (
      source.get("resets_left")
      if (
        not isinstance(source.get("resets_left"), bool)
        and isinstance(source.get("resets_left"), int)
      ) else None
    ),
    "cleared": [
      value for value in source.get("cleared", []) if isinstance(value, str)
    ] if isinstance(source.get("cleared"), list) else [],
    "weekly_resets_at": _reset_iso(source.get("weekly_resets_at")),
  }


async def redeem_claude_reset(
  data_dir: str,
  *,
  credit_id: str,
  expected_resets_left: int,
) -> dict[str, Any]:
  """Validate and redeem one Claude reset as a durable account operation.

  The intent is persisted before the private provider request. An ambiguous
  response therefore leaves one stable request id to reconcile or replay,
  rather than allowing a retry to become a second irreversible claim.
  """
  organization_uuid = providers.claude_organization_uuid(data_dir)
  account_key = (str(Path(data_dir).resolve()), organization_uuid)
  intent_path = _claude_reset_intent_path(data_dir, organization_uuid)
  lock = _claude_reset_locks.setdefault(account_key, asyncio.Lock())
  async with lock:
    intent = _load_claude_reset_intent(intent_path)
    if intent is not None and intent.get("invalid") is True:
      return _unknown_claude_reset()

    current = await read_provider_usage("claude", data_dir, force_refresh=True)
    replaying = intent is not None
    if intent is not None:
      if not _claude_reset_offers_complete(current):
        return intent["last_result"] or _unknown_claude_reset()
      pending_credit_id = intent["credit_id"]
      before = intent["resets_left_before"]
      now = _claude_reset_offer(
        current, pending_credit_id, require_redeemable=False,
      )
      last_result = intent["last_result"]
      if last_result is not None and now is not None and now < before:
        _clear_claude_reset_intent(intent_path)
        return {**last_result, "reconciled": True}
      if last_result is None and now is not None and now < before:
        _clear_claude_reset_intent(intent_path)
        return {
          "outcome": "reset",
          "reason": "reconciled_after_interruption",
          "resets_left": now,
          "cleared": [],
          "weekly_resets_at": None,
          "reconciled": True,
        }
      if _claude_reset_offer_superseded(current, pending_credit_id):
        _clear_claude_reset_intent(intent_path)
        intent = None
        replaying = False
      elif credit_id != pending_credit_id:
        return _unknown_claude_reset()
      elif last_result is not None:
        return last_result
      else:
        request_id = intent["request_id"]
        claim_credit_id = pending_credit_id

    if intent is None:
      resets_left = _claude_reset_offer(
        current, credit_id, require_redeemable=True,
      )
      if resets_left is None or resets_left != expected_resets_left:
        raise ClaudeResetOfferChanged(
          "Claude's reset offer changed before it could be claimed"
        )
      token = await providers.claude_access_token(data_dir)
      request_id = str(uuid.uuid4())
      claim_credit_id = credit_id
      _write_claude_reset_intent(
        intent_path,
        request_id=request_id,
        credit_id=claim_credit_id,
        resets_left_before=resets_left,
      )

    # Token retrieval is side-effect free. Do it after a pending intent has
    # been selected so retries can never mint a replacement request id.
    if replaying:
      token = await providers.claude_access_token(data_dir)
    headers = {
      "Authorization": f"Bearer {token}",
      "anthropic-version": "2023-06-01",
      "anthropic-beta": "oauth-2025-04-20",
      "Content-Type": "application/json",
    }
    try:
      async with httpx.AsyncClient(timeout=25.0) as client:
        response = await client.post(
          _CLAUDE_RESET_URL.format(organization_uuid=organization_uuid),
          headers=headers,
          json={
            "program": _CLAUDE_RESET_PROGRAM,
            "grant_id": claim_credit_id,
            "request_id": request_id,
          },
        )
        response.raise_for_status()
        result = _claude_reset_result(response.json())
    except httpx.HTTPStatusError:
      # A response status after a submitted claim is not proof that Claude
      # spent nothing. In particular, a replay of a committed request may be
      # rejected while the usage snapshot still shows the old count. Keep the
      # same request id until provider usage proves whether it was consumed.
      return _unknown_claude_reset()
    except (httpx.RequestError, ValueError):
      return _unknown_claude_reset()
    finally:
      provider_allowance_changed("claude", data_dir)

    if result is None:
      return _unknown_claude_reset()
    outcome = result["outcome"]
    if outcome == "reset" or (
      replaying and outcome in {"already_used", "cooldown"}
    ):
      # A confirmed or replay-confirmed claim can precede Claude's usage
      # snapshot. Keep its receipt until the provider advances the grant or
      # count; elapsed time alone can never authorize a second spend.
      _write_claude_reset_intent(
        intent_path,
        request_id=request_id,
        credit_id=claim_credit_id,
        resets_left_before=(
          intent["resets_left_before"] if intent is not None else resets_left
        ),
        last_result=result,
      )
    elif outcome == "unavailable":
      return _unknown_claude_reset()
    else:
      # These outcomes are definitive no-ops: no reset was spent by this
      # request, so the same offer may be evaluated again from fresh state.
      _clear_claude_reset_intent(intent_path)
    return result


def _codex_plan_type(account_response: Any) -> Any:
  account = getattr(account_response, "account", None)
  account = getattr(account, "root", account)
  return getattr(account, "plan_type", None)


def _read_codex_client(client: Any) -> tuple[Any, Any]:
  """Start and read one Codex client entirely on its owned worker."""
  from openai_codex.generated.v2_all import GetAccountRateLimitsResponse

  client.start()
  client.initialize()
  account = client.account_read()
  limits = client.request(
    "account/rateLimits/read",
    None,
    response_model=GetAccountRateLimitsResponse,
  )
  return account, limits


async def _run_on_codex_client(data_dir: str, work: Any, *, timeout_error: str) -> Any:
  """Run one blocking Codex app-server interaction on a bounded, reaped client.

  ``work`` is a sync callable that receives a started ``CodexClient`` and owns
  the whole request; it runs on worker one while worker two stays free to close
  the transport and unblock the interaction on timeout.
  """
  from openai_codex.client import CodexClient, CodexConfig

  codex_bin = shutil.which("codex")
  if not codex_bin:
    raise RuntimeError("codex CLI not found")
  env = dict(os.environ)
  env["CODEX_HOME"] = str(Path(data_dir) / "cli-auth" / "codex")
  client = CodexClient(CodexConfig(
    codex_bin=codex_bin,
    cwd=data_dir,
    env=env,
    client_name="mobius_settings",
    client_title="Möbius Settings",
  ))

  # Keep Settings' short-lived client off the process-wide default executor.
  # Live Codex turns may each hold one default worker while waiting for a
  # notification; queuing start/read/close behind them made this probe leak an
  # app-server exactly when the system was busiest. Worker one owns the whole
  # blocking interaction; worker two remains available to close the transport
  # and unblock it on timeout.
  executor = _cf.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="mobius-codex-usage",
  )
  loop = asyncio.get_running_loop()

  def in_worker(fn, /, *args):
    return loop.run_in_executor(executor, functools.partial(fn, *args))

  task = in_worker(work, client)
  try:
    return await asyncio.wait_for(
      asyncio.shield(task),
      timeout=_PROVIDER_TIMEOUT_SECONDS,
    )
  except TimeoutError:
    await in_worker(client.close)
    with suppress(Exception):
      await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
    raise RuntimeError(timeout_error)
  finally:
    try:
      await in_worker(client.close)
    finally:
      try:
        # A close may time out a stubborn worker without ending it. Advise
        # executable pages only after that worker has actually stopped.
        if task.done():
          from app.file_cache import reclaim_provider_cache_sync
          await in_worker(reclaim_provider_cache_sync, "codex")
      finally:
        executor.shutdown(wait=False, cancel_futures=True)


async def _fetch_codex_usage(data_dir: str) -> dict[str, Any]:
  """Read Codex plan limits with a bounded, explicitly reaped app-server."""
  from openai_codex.client import CodexClient, CodexConfig

  codex_bin = shutil.which("codex")
  if not codex_bin:
    raise RuntimeError("codex CLI not found")
  env = dict(os.environ)
  env["CODEX_HOME"] = str(Path(data_dir) / "cli-auth" / "codex")
  client = CodexClient(CodexConfig(
    codex_bin=codex_bin,
    cwd=data_dir,
    env=env,
    client_name="mobius_settings",
    client_title="Möbius Settings",
  ))

  # Keep Settings' short-lived client off the process-wide default executor.
  # Live Codex turns may each hold one default worker while waiting for a
  # notification; queuing start/read/close behind them made this probe leak an
  # app-server exactly when the system was busiest. Worker one owns the whole
  # blocking read; worker two remains available to close the transport and
  # unblock it on timeout.
  executor = _cf.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="mobius-codex-usage",
  )
  loop = asyncio.get_running_loop()

  def in_worker(fn, /, *args):
    return loop.run_in_executor(executor, functools.partial(fn, *args))

  from app.codex_session_lock import acquire_codex_session_activity_async
  ownership = await acquire_codex_session_activity_async(data_dir)
  task = in_worker(_read_codex_client, client)
  try:
    account, limits = await asyncio.wait_for(
      asyncio.shield(task),
      timeout=_PROVIDER_TIMEOUT_SECONDS,
    )
  except TimeoutError:
    await in_worker(client.close)
    with suppress(Exception):
      await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
    raise RuntimeError("codex usage read timed out")
  finally:
    try:
      await in_worker(client.close)
    finally:
      try:
        if task.done():
          from app.file_cache import reclaim_provider_cache_sync
          await in_worker(reclaim_provider_cache_sync, "codex")
      finally:
        executor.shutdown(wait=False, cancel_futures=True)
        ownership.release()

  raw = limits.model_dump(mode="json", by_alias=False)
  return normalize_codex_usage(raw, plan_type=_codex_plan_type(account))


def _consume_codex_reset(credit_id: str | None) -> Any:
  """Build the worker that redeems one banked reset over the official RPC."""

  def work(client: Any) -> dict[str, Any]:
    from openai_codex.generated.v2_all import (
      ConsumeAccountRateLimitResetCreditParams,
      ConsumeAccountRateLimitResetCreditResponse,
    )

    client.start()
    client.initialize()
    params = ConsumeAccountRateLimitResetCreditParams(
      credit_id=credit_id or None,
      # One logical attempt per HTTP redeem; the UI confirms before sending, so
      # a fresh key per call is correct and a user retry is a new attempt.
      idempotency_key=str(uuid.uuid4()),
    )
    response = client.request(
      "account/rateLimitResetCredit/consume",
      params.model_dump(mode="json", by_alias=True, exclude_none=True),
      response_model=ConsumeAccountRateLimitResetCreditResponse,
    )
    return {"outcome": response.outcome.value}

  return work


async def redeem_codex_reset(
  data_dir: str,
  credit_id: str | None = None,
) -> dict[str, Any]:
  """Redeem a banked Codex rate-limit reset via the official consume RPC.

  Returns the backend outcome (``reset``, ``nothingToReset``, ``noCredit``,
  ``alreadyRedeemed``). Redeeming is immediate and irreversible, so the caller
  must have already confirmed intent.
  """
  try:
    return await _run_on_codex_client(
      data_dir,
      _consume_codex_reset(credit_id),
      timeout_error="codex reset redeem timed out",
    )
  finally:
    provider_allowance_changed("codex", data_dir)


async def _fetch_mobius_usage() -> dict[str, Any]:
  payload = await broker_request("GET", "/v1/balance", timeout=5.0)
  return normalize_mobius_usage(payload)


def _unavailable(plan_label: str | None = None) -> dict[str, Any]:
  return {
    "state": "unavailable",
    "plan_label": plan_label,
    "windows": [],
    "credit_balance": None,
  }


def _cache_key(provider_id: str, data_dir: str) -> tuple[str, str]:
  return (str(Path(data_dir).resolve()), provider_id)


def _last_reading_path(data_dir: str, provider_id: str) -> Path:
  return Path(data_dir) / ".provider-usage" / f"{provider_id}-last-reading.json"


def _remember_reading(provider_id: str, data_dir: str, snapshot: dict) -> None:
  """Keep the last good reading on disk so a restart does not erase it.

  The in-memory cache already bridges short outages with a recent reading;
  a restart is such an outage, and the provider often refuses the first
  reads after it, so without this the gauge vanished for minutes.
  """
  path = _last_reading_path(data_dir, provider_id)
  try:
    _discard_abandoned_stages(path)
    atomic_write(
      path,
      json.dumps({"observed_at": time.time(), "snapshot": snapshot}) + "\n",
      mode=0o600,
    )
  except OSError:
    log.debug("%s usage reading not persisted", provider_id, exc_info=True)


def _discard_abandoned_stages(path: Path) -> None:
  """Remove temp files a crash left inside an earlier atomic_write.

  The only writer of this reading is synchronous on the server's one event
  loop, so no write can be in flight here and any stage left is abandoned.
  """
  for staged in path.parent.glob(f".{path.name}.*.tmp"):
    with suppress(OSError):
      staged.unlink()


def _restored_reading(
  provider_id: str, data_dir: str,
) -> _CachedProviderUsage | None:
  """The reading from before a restart, aged by the time since it was taken.

  It is due for a probe at once and served only as far as the ordinary
  fallback rules allow (``_fallback_reading``).
  """
  try:
    saved = json.loads(_last_reading_path(data_dir, provider_id).read_text())
    age = time.time() - float(saved["observed_at"])
    snapshot = saved["snapshot"]
  except (OSError, ValueError, KeyError, TypeError, OverflowError):
    return None
  if not (math.isfinite(age) and age >= 0):
    return None
  if not isinstance(snapshot, dict) or snapshot.get("state") != "ready":
    return None
  return _CachedProviderUsage(
    observed_at=time.monotonic() - age,
    next_check_at=0.0,
    snapshot=snapshot,
  )


def _fallback_reading(
  cached: _CachedProviderUsage, now: float,
) -> dict[str, Any] | None:
  """What an older reading may still say while the provider gives no new one.

  A recent reading whose windows are all current is served whole. Past the
  stale bound, or once any window has reset, only the weekly window is kept,
  until its own reset: a week moves slowly, so its last figure stays useful,
  while a short window or an account fact that old would mislead.
  """
  snapshot = cached.snapshot
  if snapshot.get("state") != "ready":
    return None
  if (
    now - cached.observed_at <= _PROVIDER_USAGE_STALE_SECONDS
    and _snapshot_resets_are_current(snapshot)
  ):
    kept = copy.deepcopy(snapshot)
  else:
    current = datetime.now(UTC)
    windows = snapshot.get("windows", [])
    weekly = [
      copy.deepcopy(window) for window in windows
      if window.get("kind") == "weekly"
      and _reset_iso(window.get("resets_at")) is not None
      and not _window_has_reset(window, current)
    ]
    if not weekly:
      return None
    kept = {
      "state": "ready",
      "plan_label": snapshot.get("plan_label"),
      "windows": weekly,
      # A gauge for one of these reads as unknown, not as absent from the plan.
      "expired_kinds": sorted(
        {window.get("kind") or "other" for window in windows} - {"weekly"}
      ),
      "credit_balance": None,
      "observed_at": snapshot.get("observed_at"),
    }
  kept["stale"] = True
  return kept


def _held_usage(key: tuple[str, str]) -> dict[str, Any] | None:
  """The answer to give without probing, or None when a probe is due."""
  cached = _provider_usage_cache.get(key)
  now = time.monotonic()
  if cached is None or now >= cached.next_check_at:
    return None
  if not cached.stale and cached.snapshot.get("state") == "ready":
    # A reset can fall inside the fresh hold. Let the first reader after
    # it refresh under the usual lock, without shortening refusal backoff.
    if not _snapshot_resets_are_current(cached.snapshot):
      return None
  if cached.stale:
    # Still inside a refusal backoff; the old reading may have expired in it.
    return _fallback_reading(cached, now) or {
      **_unavailable(cached.snapshot.get("plan_label")),
      "stale": False,
      "refused": cached.consecutive_refusals > 0,
    }
  snapshot = copy.deepcopy(cached.snapshot)
  snapshot["stale"] = False
  return snapshot


def _snapshot_resets_are_current(
  snapshot: dict[str, Any],
  *,
  now: datetime | None = None,
) -> bool:
  """Never carry an observation across a provider allowance reset."""
  current = now or datetime.now(UTC)
  return not any(
    _window_has_reset(window, current)
    for window in snapshot.get("windows", [])
  )


def _window_has_reset(window: Any, current: datetime) -> bool:
  if not isinstance(window, dict):
    return False
  normalized = _reset_iso(window.get("resets_at"))
  return normalized is not None and datetime.fromisoformat(normalized) <= current


def _without_past_reset_windows(snapshot: dict[str, Any]) -> dict[str, Any]:
  """Drop windows a lagging provider still reports from before their reset.

  Only those rows are stale. The other windows and the account facts in the
  same response (extra usage, reset offers) are current and kept, even when
  no window survives and the reading is no longer a ready gauge.
  """
  current = datetime.now(UTC)
  windows = [
    window for window in snapshot.get("windows", [])
    if not _window_has_reset(window, current)
  ]
  if len(windows) == len(snapshot.get("windows", [])):
    return snapshot
  return {
    **snapshot,
    "state": "ready" if windows else "unavailable",
    "windows": windows,
  }


async def _provider_snapshot(provider_id: str, data_dir: str) -> dict[str, Any]:
  provider = providers.PROVIDERS[provider_id]
  # check_auth may be a broker round trip (Möbius); keep it off the loop.
  if await run_in_threadpool(provider.check_auth, data_dir) is not None:
    return {
      "state": "disconnected",
      "plan_label": None,
      "windows": [],
      "credit_balance": None,
    }
  try:
    if provider_id == "claude":
      return await _fetch_claude_usage(data_dir)
    if provider_id == "codex":
      return await _fetch_codex_usage(data_dir)
    if provider_id == "mobius":
      return await _fetch_mobius_usage()
  except ProviderUsageRefused:
    raise
  except Exception as exc:  # best-effort read; Settings must still open
    log.warning("%s plan usage unavailable: %s", provider_id, exc)
    return _unavailable(_configured_plan_label(provider_id, data_dir))
  return _unavailable()


def _configured_plan_label(provider_id: str, data_dir: str) -> str | None:
  if provider_id == "mobius":
    return "Möbius"
  subscription = (
    providers.claude_subscription_type(data_dir)
    if provider_id == "claude"
    else providers.codex_subscription_type(data_dir)
  )
  return plan_label(subscription)


def configured_plan_labels(data_dir: str) -> dict[str, str]:
  """Read the locally stored plan labels without contacting either provider."""
  return {
    "claude": (
      plan_label(providers.claude_subscription_type(data_dir))
      or "Claude plan"
    ),
    "codex": (
      plan_label(providers.codex_subscription_type(data_dir))
      or "Codex plan"
    ),
  }


async def read_provider_usage(
  provider_id: str,
  data_dir: str,
  *,
  force_refresh: bool = False,
) -> dict[str, Any]:
  """Return one coalesced provider usage observation with bounded fallback.

  A connected provider's usage service is advisory and can fail independently
  from chat authentication. A recent successful observation is safer and more
  useful than erasing the gauge after one failed probe, but a window must never
  live past its own reset, and only the weekly one past the stale bound
  (``_fallback_reading``). Every answer is held until its entry's
  ``next_check_at``: the fresh window after a read (longer for an idle Codex),
  or a growing backoff after the provider refuses the read, so parallel chats
  and browsers never turn one refusal into a sustained rate limit.
  """
  key = _cache_key(provider_id, data_dir)
  held = None if force_refresh else _held_usage(key)
  if held is not None:
    return held

  lock = _provider_usage_locks.setdefault(key, asyncio.Lock())
  async with lock:
    # Another request may have refreshed while this one waited.
    held = None if force_refresh else _held_usage(key)
    if held is not None:
      return held

    prior = _provider_usage_cache.get(key)
    if prior is None:
      prior = _restored_reading(provider_id, data_dir)
      if prior is not None:
        _provider_usage_cache[key] = prior
    # A sign-in can finish while an earlier account's read is in flight. Do
    # not let that older response repopulate the cache after sign-in cleared it.
    for attempt in range(2):
      generation = _provider_usage_generation.get(key, 0)
      refusals = 0
      started_at = time.monotonic()
      try:
        snapshot = await _provider_snapshot(provider_id, data_dir)
        next_check_at = time.monotonic() + _PROVIDER_USAGE_FRESH_SECONDS
      except ProviderUsageRefused as refused:
        refusals = (prior.consecutive_refusals if prior else 0) + 1
        backoff = refused.retry_after or _refusal_backoff(refusals)
        log.warning(
          "%s usage read rate-limited; next probe in %.0fs",
          provider_id, backoff,
        )
        # A refusal passes, unlike a plan with nothing to read; the gauge asks
        # again only for the former.
        snapshot = {
          **_unavailable(_configured_plan_label(provider_id, data_dir)),
          "refused": True,
        }
        next_check_at = time.monotonic() + backoff
      if generation == _provider_usage_generation.get(key, 0):
        break
      prior = None
    else:
      # A second sign-in during the retry is unusual; stay honest instead of
      # assigning either in-flight account's reading to the new one.
      return _unavailable(_configured_plan_label(provider_id, data_dir))

    now = time.monotonic()
    if snapshot.get("state") == "ready":
      # A lagging provider may still return a window past its reset. Hold
      # what remains rather than triggering another request on every poll.
      # It is still a successful read: even with no gauge left, its account
      # facts supersede the older reading here and on disk. A saved reading
      # that is not ready is never restored, so no fallback revives it.
      current = _without_past_reset_windows(snapshot)
      observed = copy.deepcopy(current)
      observed["observed_at"] = datetime.now(UTC).isoformat()
      observed["stale"] = False
      # A late answer that lost a window is asked again soon, never held.
      if (
        current is snapshot
        and not _provider_allowance_spenders.get(key)
        and _provider_usage_due_at.get(key, -math.inf) < started_at
      ):
        next_check_at = max(
          next_check_at, now + _PROVIDER_USAGE_IDLE_SECONDS.get(provider_id, 0.0),
        )
      _provider_usage_cache[key] = _CachedProviderUsage(
        observed_at=now,
        next_check_at=next_check_at,
        snapshot=observed,
      )
      _remember_reading(provider_id, data_dir, observed)
      return copy.deepcopy(observed)

    if snapshot.get("state") == "disconnected":
      _provider_usage_cache.pop(key, None)
      _last_reading_path(data_dir, provider_id).unlink(missing_ok=True)
      return snapshot

    fallback = _fallback_reading(prior, now) if prior is not None else None
    if fallback is not None:
      # Keep the original observation age for the stale ceiling.
      prior.next_check_at = next_check_at
      prior.stale = True
      prior.consecutive_refusals = refusals
      # A forced read wants current evidence only; later displays still have
      # the older reading.
      return {**snapshot, "stale": False} if force_refresh else fallback

    unavailable = copy.deepcopy(snapshot)
    unavailable["stale"] = False
    _provider_usage_cache[key] = _CachedProviderUsage(
      observed_at=now,
      next_check_at=next_check_at,
      snapshot=unavailable,
      consecutive_refusals=refusals,
    )
    return unavailable


# Windows that do not limit an ordinary turn on the plan: paid extra usage and
# third-party apps signed in with the account.
_NON_TURN_WINDOWS = frozenset({
  "extra_usage", "seven_day_overage_included", "seven_day_oauth_apps",
})
# Windows that limit one model family only.
_MODEL_FAMILY_WINDOWS = {"seven_day_opus": "opus", "seven_day_sonnet": "sonnet"}


def usage_confirms_allowance(snapshot: dict[str, Any], model: str | None) -> bool:
  """Whether a reading is provider evidence that `model` has room to run.

  ``state: ready`` alone only means the read succeeded; a limited account
  reads ready with a full window. A stale fallback, a refused or unavailable
  read, or a reading without relevant windows proves nothing. A window this
  does not recognise counts, so an unknown limit never causes an early retry.
  """
  if snapshot.get("state") != "ready" or snapshot.get("stale"):
    return False
  if snapshot.get("credit_spendable") is True:
    return True  # A balance has no window: it can pay or it cannot.

  def limits_model(window: dict[str, Any]) -> bool:
    family = _MODEL_FAMILY_WINDOWS.get(window["id"])
    if family is not None:
      return not model or family in model.lower()
    return window["id"] not in _NON_TURN_WINDOWS

  windows = [w for w in snapshot.get("windows") or [] if limits_model(w)]
  return bool(windows) and all(w["used_percent"] < 100 for w in windows)
