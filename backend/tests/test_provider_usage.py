"""Provider-plan usage normalization and Settings endpoint contracts."""

import asyncio
import base64
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace

import httpx
import pytest


def test_normalize_claude_usage_keeps_current_and_model_windows():
  from app.provider_usage import normalize_claude_usage

  snapshot = normalize_claude_usage(
    {
      "five_hour": {
        "utilization": 34.2,
        "resets_at": "2026-07-30T17:00:00Z",
      },
      "seven_day": {
        "utilization": 61,
        "resets_at": "2026-08-03T00:00:00+00:00",
      },
      "seven_day_opus": {
        "utilization": 12,
        "resets_at": "2026-08-03T00:00:00Z",
      },
      "extra_usage": {"is_enabled": False},
    },
    subscription_type="max",
  )

  assert snapshot["state"] == "ready"
  assert snapshot["plan_label"] == "Max plan"
  assert [window["label"] for window in snapshot["windows"]] == [
    "5-hour", "Weekly", "Opus weekly",
  ]
  assert [window["kind"] for window in snapshot["windows"]] == [
    "five_hour", "weekly", "other",
  ]
  assert snapshot["windows"][0]["used_percent"] == 34.2
  assert snapshot["windows"][0]["resets_at"] == "2026-07-30T17:00:00+00:00"


def test_a_window_past_its_limit_shows_full_instead_of_vanishing():
  """An over-limit reading is the one the owner most needs to see."""
  from app.provider_usage import normalize_claude_usage

  snapshot = normalize_claude_usage({
    "seven_day": {"utilization": 104.5, "resets_at": "2026-10-03T03:00:00Z"},
    "five_hour": {"utilization": -3, "resets_at": "2026-10-03T03:00:00Z"},
  })

  weekly = [w for w in snapshot["windows"] if w["kind"] == "weekly"]
  assert [w["used_percent"] for w in weekly] == [100]
  assert [w["id"] for w in snapshot["windows"]] == ["seven_day"]


def test_normalize_codex_usage_reads_primary_secondary_and_credits():
  from app.provider_usage import normalize_codex_usage

  snapshot = normalize_codex_usage(
    {
      "rate_limits": {
        "primary": {
          "used_percent": 21,
          "window_duration_mins": 300,
          "resets_at": 1785430800,
        },
        "secondary": {
          "used_percent": 54,
          "window_duration_mins": 10080,
          "resets_at": 1785715200,
        },
        "credits": {
          "has_credits": True,
          "unlimited": False,
          "balance": "18.50",
        },
      },
    },
    plan_type="plus",
  )

  assert snapshot["state"] == "ready"
  assert snapshot["plan_label"] == "Plus plan"
  assert [window["label"] for window in snapshot["windows"]] == [
    "5-hour", "7-day",
  ]
  assert [window["kind"] for window in snapshot["windows"]] == [
    "five_hour", "weekly",
  ]
  assert snapshot["windows"][1]["used_percent"] == 54
  assert snapshot["credit_balance"] == "18.50 credits"
  assert snapshot["reset_credits"] is None


def test_normalize_codex_usage_surfaces_redeemable_reset_credits():
  from app.provider_usage import normalize_codex_usage

  snapshot = normalize_codex_usage(
    {
      "rate_limits": {"primary": {"used_percent": 90, "resets_at": 1785430800}},
      "rate_limit_reset_credits": {
        "available_count": 2,
        "credits": [
          {
            "id": "credit-a",
            "title": "Weekly reset",
            "status": "available",
            "granted_at": 1785000000,
            "expires_at": 1787592000,
          },
          # Already-redeemed rows must not become clickable offers.
          {"id": "credit-b", "status": "redeemed", "expires_at": 1787592000},
        ],
      },
    },
    plan_type="plus",
  )

  resets = snapshot["reset_credits"]
  assert resets["available_count"] == 2
  assert [row["id"] for row in resets["credits"]] == ["credit-a"]
  assert resets["credits"][0]["expires_at"] == "2026-08-24T17:20:00+00:00"


@pytest.mark.parametrize("invalid", [2 ** 63 - 1, -62135596801, True])
def test_bad_credit_date_does_not_discard_usage_or_other_dates(invalid):
  from app.provider_usage import normalize_codex_usage

  snapshot = normalize_codex_usage({
    "rate_limits": {"primary": {"used_percent": 21}},
    "rate_limit_reset_credits": {
      "available_count": 1,
      "credits": [{"id": "a", "expires_at": invalid, "granted_at": 1785000000}],
    },
  })

  assert snapshot["windows"][0]["used_percent"] == 21
  credit = snapshot["reset_credits"]["credits"][0]
  assert credit["expires_at"] is None
  assert credit["granted_at"] == datetime.fromtimestamp(1785000000, UTC).isoformat()


def test_normalize_codex_usage_reset_credits_count_only_without_detail_rows():
  from app.provider_usage import normalize_codex_usage

  snapshot = normalize_codex_usage(
    {
      "rate_limits": {"primary": {"used_percent": 10, "resets_at": 1785430800}},
      # availableCount known, detail rows not fetched (null) — still surfaced.
      "rate_limit_reset_credits": {"available_count": 1, "credits": None},
    },
    plan_type="plus",
  )

  assert snapshot["reset_credits"] == {"available_count": 1, "credits": []}


def test_normalize_codex_usage_preserves_an_explicit_zero_reset_count():
  from app.provider_usage import normalize_codex_usage

  snapshot = normalize_codex_usage({
    "rate_limits": {"primary": {"used_percent": 10, "resets_at": 1785430800}},
    "rate_limit_reset_credits": {"available_count": 0, "credits": []},
  }, plan_type="plus")

  assert snapshot["reset_credits"] == {"available_count": 0, "credits": []}


def test_normalize_mobius_usage_reads_api_credit_consumption():
  from app.provider_usage import normalize_mobius_usage

  snapshot = normalize_mobius_usage({
    "plan": {"label": "Trial"},
    "balance": {
      "spendable_units": 650_000,
      "grants": [{
        "amount_units": 2_000_000,
        "available_units": 650_000,
        "revoked": False,
        "expires_at": "2026-09-07T19:40:34.682998Z",
      }],
    },
  })

  assert snapshot["state"] == "ready"
  assert snapshot["plan_label"] == "Trial"
  assert snapshot["windows"] == [{
    "id": "api_credits",
    "kind": "api_credits",
    "label": "API credits",
    "used_percent": 67.5,
    "resets_at": None,
    "remaining_percent": 32.5,
    "expires_at": "2026-09-07T19:40:34.682998+00:00",
  }]
  assert snapshot["credit_balance"] is None


@pytest.mark.parametrize("bought, model_only, owed, shown", [
  (5_000_000, 2_400_000, 0, "7400 credits"),
  (1_234_566_999, 0, 0, "1234566.999 credits"),
  (0, 400, 0, "0.4 credits"),
  (0, 0, 7_000, "0 credits"),
])
def test_normalize_mobius_usage_reports_one_credit_balance(bought, model_only, owed, shown):
  from app.provider_usage import normalize_mobius_usage

  payload = {
    "balance": {"spendable_units": 9, "grants": [{"original_units": 9, "available_units": 9}]},
    "credits": {
      "usd_per_credit": "0.5", "bought_micro": bought,
      "model_only_micro": model_only, "owed_micro": owed,
    },
  }
  assert normalize_mobius_usage(payload) == {
    "state": "ready", "plan_label": "Möbius", "windows": [], "credit_balance": shown,
    "credit_spendable": True,
  }
  payload["balance"]["spendable_units"] = 0
  assert normalize_mobius_usage(payload)["credit_spendable"] is False
  # What was bought is unknown, so no total is claimed.
  payload["credits"]["bought_micro"] = None
  assert normalize_mobius_usage(payload)["state"] == "unavailable"


@pytest.mark.parametrize("model_units, spendable, shown", [
  (2_000_000, 7_000_000, "7400 credits"),
  (2_000_000, 2_000_000, "2400 credits"),
  (0, 0, "0 credits"),
])
def test_bought_credits_that_cannot_be_spent_are_not_counted(model_units, spendable, shown):
  from app.provider_usage import normalize_mobius_usage

  snapshot = normalize_mobius_usage({
    "balance": {
      "available_units": model_units, "debt_units": 0, "spendable_units": spendable, "grants": []},
    "credits": {
      "usd_per_credit": "0.833333", "bought_micro": 5_000_000,
      "model_only_micro": 2_400_000 if model_units else 0, "owed_micro": 0,
    },
  })
  assert snapshot["credit_balance"] == shown


@pytest.mark.parametrize("lost", [False, True])
def test_keeping_earnings_as_credits_replaces_the_held_mobius_reading(client, auth, monkeypatch, lost):
  from app import credits_client
  from app.routes import credits

  calls = []
  monkeypatch.setattr(credits, "mobius_account_changed", lambda: calls.append("account"))
  monkeypatch.setattr(credits, "provider_allowance_changed", lambda provider, _dir: calls.append(provider))

  def convert(_pairing, _amount):
    assert calls == []
    if lost:
      raise credits_client.CreditsUnavailable("no answer")
    return {"status": "done"}

  monkeypatch.setattr(credits_client, "convert_earnings", convert)
  answer = client.post("/api/identity/credits/v2/payouts/convert", headers=auth,
                       json={"pairing": "p", "amount_micro": 5_000_000})

  assert answer.status_code == (502 if lost else 200), answer.text
  # A lost answer may still have moved the earnings.
  assert calls == ["account", "mobius"]


@pytest.mark.parametrize("status, reread", [("paid", True), ("pending", False)])
def test_a_paid_topup_replaces_the_held_mobius_reading(client, auth, monkeypatch, status, reread):
  from app import broadcast, credits_client, provider_usage
  from app.config import get_settings
  from app.routes import credits

  data_dir = get_settings().data_dir
  key = provider_usage._cache_key("mobius", data_dir)
  now = time.monotonic()
  monkeypatch.setitem(provider_usage._provider_usage_cache, key, provider_usage._CachedProviderUsage(
    observed_at=now, next_check_at=now + 30, snapshot={"state": "ready", "credit_balance": "0 credits"}))
  published, forgotten = [], []
  monkeypatch.setattr(broadcast.get_system_broadcast(), "publish", published.append)
  monkeypatch.setattr(credits, "mobius_account_changed", lambda: forgotten.append(True))
  monkeypatch.setattr(credits_client, "read_topup", lambda _id: {"status": status})

  answer = client.get("/api/identity/credits/topups/topup-1", headers=auth)

  assert answer.status_code == 200 and answer.json() == {"status": status}
  assert (key not in provider_usage._provider_usage_cache) is reread
  assert forgotten == ([True] if reread else [])
  assert published == ([{"type": "provider_usage_changed", "provider": "mobius"}] if reread else [])


def test_normalize_mobius_usage_keeps_an_exhausted_grant_measurable():
  from app.provider_usage import normalize_mobius_usage

  snapshot = normalize_mobius_usage({
    "plan": {"label": "Trial"},
    "balance": {
      "spendable_units": 0,
      "grants": [{
        "amount_units": 2_000_000,
        "available_units": 0,
        "revoked": False,
      }],
    },
  })

  assert snapshot["windows"][0]["used_percent"] == 100
  assert snapshot["windows"][0]["remaining_percent"] == 0
  assert snapshot["credit_balance"] is None


def test_normalizers_report_unavailable_without_inventing_limits():
  from app.provider_usage import (
    normalize_claude_usage,
    normalize_codex_usage,
    normalize_mobius_usage,
  )

  claude = normalize_claude_usage({}, subscription_type="pro")
  codex = normalize_codex_usage({"rate_limits": {}}, plan_type="team")

  assert claude == {
    "state": "unavailable",
    "plan_label": "Pro plan",
    "windows": [],
    "credit_balance": None,
    "extra_usage": {
      "enabled": False,
      "available": False,
      "used_percent": None,
      "manageable": False,
    },
    "reset_credits": None,
  }
  assert codex == {
    "state": "unavailable",
    "plan_label": "Team plan",
    "windows": [],
    "credit_balance": None,
    "reset_credits": None,
  }
  assert normalize_mobius_usage({"balance": {"spendable_units": 500}}) == {
    "state": "unavailable",
    "plan_label": "Möbius",
    "windows": [],
    "credit_balance": None,
  }


def test_provider_usage_reads_only_requested_plan(monkeypatch, tmp_path):
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  seen = []

  async def fake_snapshot(provider_id, _data_dir):
    await asyncio.sleep(0)
    seen.append(provider_id)
    return {"state": "ready", "windows": [{"id": "primary"}]}

  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  body = asyncio.run(provider_usage.read_provider_usage("codex", str(tmp_path)))

  assert body["state"] == "ready"
  assert body["stale"] is False
  assert seen == ["codex"]


@pytest.mark.asyncio
async def test_provider_usage_coalesces_concurrent_live_reads(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  started = asyncio.Event()
  release = asyncio.Event()
  calls = 0

  async def fake_snapshot(_provider_id, _data_dir):
    nonlocal calls
    calls += 1
    started.set()
    await release.wait()
    return {
      "state": "ready",
      "plan_label": "Max plan",
      "windows": [{
        "id": "seven_day",
        "kind": "weekly",
        "label": "Weekly",
        "used_percent": 24,
        "resets_at": "2099-09-05T03:00:00+00:00",
      }],
      "credit_balance": None,
    }

  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  first = asyncio.create_task(
    provider_usage.read_provider_usage("claude", str(tmp_path))
  )
  await started.wait()
  second = asyncio.create_task(
    provider_usage.read_provider_usage("claude", str(tmp_path))
  )
  await asyncio.sleep(0)
  release.set()
  first_result, second_result = await asyncio.gather(first, second)

  assert calls == 1
  assert first_result == second_result
  assert first_result["stale"] is False


@pytest.mark.asyncio
async def test_provider_usage_coalesces_concurrent_failed_cold_reads(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  monkeypatch.setattr(provider_usage, "_CLAUDE_COLD_RETRY_DELAYS", ())
  started = asyncio.Event()
  release = asyncio.Event()
  calls = 0

  async def fake_snapshot(_provider_id, _data_dir):
    nonlocal calls
    calls += 1
    started.set()
    await release.wait()
    return provider_usage._unavailable("Max plan")

  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  first = asyncio.create_task(
    provider_usage.read_provider_usage("claude", str(tmp_path))
  )
  await started.wait()
  second = asyncio.create_task(
    provider_usage.read_provider_usage("claude", str(tmp_path))
  )
  await asyncio.sleep(0)
  release.set()
  first_result, second_result = await asyncio.gather(first, second)

  assert calls == 1
  assert first_result == second_result
  assert first_result["state"] == "unavailable"


_READY_CLAUDE_PAYLOAD = {
  "seven_day": {"utilization": 24, "resets_at": "2099-09-05T03:00:00+00:00"},
}


def _claude_usage_http(monkeypatch, provider_usage, responses):
  """Serve each ``(status, json)`` in order to one Claude usage read attempt.

  An attempt is the ordinary read plus the reset-offer read; both get the
  attempt's response unless it is a ``{"usage": ..., "reset": ...}`` pair.
  """
  seen = []

  def handler(request):
    kind = "reset" if "cedar_ember" in str(request.url) else "usage"
    attempt = responses[sum(1 for prior in seen if prior == kind)]
    seen.append(kind)
    status, body = attempt[kind] if isinstance(attempt, dict) else attempt
    return httpx.Response(status, json=body, headers={"retry-after": "0"})

  real_client = httpx.AsyncClient

  def client(**kwargs):
    return real_client(transport=httpx.MockTransport(handler), **kwargs)

  async def token(_data_dir):
    return "secret-token"

  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers, "claude_subscription_type", lambda _d: "max",
  )
  return seen


@pytest.mark.asyncio
async def test_cold_claude_read_with_no_windows_is_retried(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  monkeypatch.setattr(provider_usage, "_CLAUDE_COLD_RETRY_DELAYS", (0,))
  seen = _claude_usage_http(monkeypatch, provider_usage, [
    (200, {}),
    (200, _READY_CLAUDE_PAYLOAD),
  ])

  result = await provider_usage._fetch_claude_usage(str(tmp_path))

  assert len(seen) == 4
  assert result["state"] == "ready"


@pytest.mark.asyncio
async def test_claude_usage_keeps_paid_extra_usage_beside_the_reset_offer(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  _claude_usage_http(monkeypatch, provider_usage, [{
    "usage": (200, {
      **_READY_CLAUDE_PAYLOAD,
      "extra_usage": {"is_enabled": True, "utilization": 25},
    }),
    "reset": (200, {
      **_READY_CLAUDE_PAYLOAD,
      "cedar_ember": {"eligible": False, "grants": []},
    }),
  }])

  snapshot = await provider_usage._fetch_claude_usage(str(tmp_path))

  assert snapshot["extra_usage"] == {
    "enabled": True,
    "available": True,
    "used_percent": 25.0,
    "manageable": True,
  }
  assert snapshot["reset_credits"]["eligible"] is False


@pytest.mark.asyncio
async def test_rate_limited_claude_read_is_refused_without_immediate_retry(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  monkeypatch.setattr(provider_usage, "_CLAUDE_COLD_RETRY_DELAYS", (0, 0))
  seen = _claude_usage_http(monkeypatch, provider_usage, [
    (429, {"error": {"type": "rate_limit_error"}}),
  ])

  with pytest.raises(provider_usage.ProviderUsageRefused) as refused:
    await provider_usage._fetch_claude_usage(str(tmp_path))

  assert len(seen) == 2
  # Claude sends "Retry-After: 0", which is not a usable backoff.
  assert refused.value.retry_after is None


def _usage_window(kind, used_percent, resets_at="2099-09-05T03:00:00+00:00"):
  window_id, label = {
    "five_hour": ("five_hour", "5-hour"), "weekly": ("seven_day", "Weekly"),
  }[kind]
  return {
    "id": window_id, "kind": kind, "label": label,
    "used_percent": used_percent, "resets_at": resets_at,
  }


def _scripted_claude_reads(
  monkeypatch, provider_usage, tmp_path, refusals, *, windows=None,
):
  """A ready read, then ``refusals`` in order, on a controllable clock.

  The first read has one 5-hour window unless ``windows`` says otherwise.
  """
  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  clock = [100.0]
  monkeypatch.setattr(provider_usage.time, "monotonic", lambda: clock[0])
  monkeypatch.setattr(
    provider_usage.providers, "claude_subscription_type", lambda _d: "max",
  )
  outcomes = [
    {
      "state": "ready",
      "plan_label": "Max plan",
      "windows": windows or [_usage_window("five_hour", 24)],
      "credit_balance": None,
    },
    *refusals,
  ]
  probes = []

  async def fake_snapshot(_provider_id, _data_dir):
    probes.append(clock[0])
    outcome = outcomes.pop(0)
    if isinstance(outcome, Exception):
      raise outcome
    return outcome

  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  read = lambda: provider_usage.read_provider_usage("claude", str(tmp_path))
  return clock, probes, read


@pytest.mark.asyncio
async def test_usage_refusal_holds_last_reading_and_backs_off_before_probing(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  refused = provider_usage.ProviderUsageRefused("claude", None)
  clock, probes, read = _scripted_claude_reads(
    monkeypatch, provider_usage, tmp_path, [refused, refused],
  )
  backoff = provider_usage._PROVIDER_USAGE_REFUSED_BACKOFF_SECONDS

  await read()
  clock[0] += provider_usage._PROVIDER_USAGE_FRESH_SECONDS
  first_refusal = await read()
  assert first_refusal["state"] == "ready" and first_refusal["stale"] is True
  assert len(probes) == 2

  # Many panes asking during the backoff get the held reading, no probe.
  clock[0] += backoff - 1
  held = await read()
  assert held["stale"] is True and held["windows"][0]["used_percent"] == 24
  assert len(probes) == 2

  # The next refusal doubles the wait.
  clock[0] += 1
  await read()
  assert len(probes) == 3
  clock[0] += 2 * backoff - 1
  await read()
  assert len(probes) == 3


@pytest.mark.asyncio
async def test_an_unavailable_answer_says_whether_the_provider_refused(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  refused = provider_usage.ProviderUsageRefused(
    "claude", provider_usage._PROVIDER_USAGE_STALE_SECONDS * 2,
  )
  clock, probes, read = _scripted_claude_reads(
    monkeypatch, provider_usage, tmp_path,
    [refused, refused, provider_usage._unavailable()],
  )
  await read()
  clock[0] += provider_usage._PROVIDER_USAGE_FRESH_SECONDS
  assert (await read())["stale"]
  # The old reading expires inside the backoff, then a new probe is refused.
  clock[0] += provider_usage._PROVIDER_USAGE_STALE_SECONDS + 1
  expired = await read()
  assert expired["state"] == "unavailable" and expired["refused"] is True
  clock[0] += provider_usage._PROVIDER_USAGE_STALE_SECONDS
  assert (await read())["refused"] is True
  assert (await read())["refused"] is True
  assert len(probes) == 3
  # Nothing to read is not a refusal.
  clock[0] += provider_usage._PROVIDER_USAGE_STALE_SECONDS * 2
  assert not (await read()).get("refused")


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["inf", "1e309"])
async def test_unusable_retry_after_does_not_stop_future_usage_probes(
  monkeypatch, tmp_path, header,
):
  from app import provider_usage

  response = httpx.Response(429, headers={"Retry-After": header})
  delay = provider_usage._retry_after_seconds(response)
  refused = provider_usage.ProviderUsageRefused("claude", delay)
  clock, probes, read = _scripted_claude_reads(
    monkeypatch, provider_usage, tmp_path, [refused, {"state": "ready", "windows": []}],
  )
  await read()
  clock[0] += provider_usage._PROVIDER_USAGE_FRESH_SECONDS
  assert (await read())["stale"]
  clock[0] += provider_usage._PROVIDER_USAGE_REFUSED_BACKOFF_SECONDS
  assert not (await read())["stale"]
  assert len(probes) == 3


@pytest.mark.asyncio
async def test_prolonged_usage_refusals_keep_the_capped_interval(monkeypatch, tmp_path):
  from app import provider_usage

  refused = provider_usage.ProviderUsageRefused("claude", None)
  clock, probes, read = _scripted_claude_reads(
    monkeypatch, provider_usage, tmp_path, [refused, {"state": "ready", "windows": []}],
  )
  await read()
  key = provider_usage._cache_key("claude", str(tmp_path))
  provider_usage._provider_usage_cache[key].consecutive_refusals = 1024
  clock[0] += provider_usage._PROVIDER_USAGE_STALE_SECONDS + 1
  assert (await read())["state"] == "unavailable"
  clock[0] += provider_usage._PROVIDER_USAGE_STALE_SECONDS - 1
  assert (await read())["state"] == "unavailable"
  assert len(probes) == 2
  clock[0] += 1
  assert (await read())["state"] == "ready"
  assert len(probes) == 3


@pytest.mark.asyncio
async def test_usage_refusal_backoff_never_serves_an_expired_reading(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  clock, probes, read = _scripted_claude_reads(
    monkeypatch, provider_usage, tmp_path,
    [provider_usage.ProviderUsageRefused("claude", 3600.0)],
  )

  await read()
  clock[0] += provider_usage._PROVIDER_USAGE_FRESH_SECONDS
  assert (await read())["stale"] is True
  clock[0] += provider_usage._PROVIDER_USAGE_STALE_SECONDS
  expired = await read()

  assert expired["state"] == "unavailable"
  assert expired["plan_label"] == "Max plan"
  assert len(probes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("backoff", ["inside", "after"])
async def test_weekly_figure_outlives_the_stale_bound_while_the_provider_refuses(
  monkeypatch, tmp_path, backoff,
):
  """Long refusals used to blank the weekly figure after ten minutes.

  Only that figure lives on, marked stale; the 5-hour one from the same
  reading is too old to show.
  """
  from app import provider_usage

  retry_after = 3600.0 if backoff == "inside" else None
  clock, probes, read = _scripted_claude_reads(
    monkeypatch, provider_usage, tmp_path,
    [provider_usage.ProviderUsageRefused("claude", retry_after) for _ in range(2)],
    windows=[_usage_window("five_hour", 80), _usage_window("weekly", 65)],
  )
  await read()
  clock[0] += provider_usage._PROVIDER_USAGE_FRESH_SECONDS
  recent = await read()
  assert [w["kind"] for w in recent["windows"]] == ["five_hour", "weekly"]
  clock[0] += provider_usage._PROVIDER_USAGE_STALE_SECONDS

  for _ in range(2):
    old = await read()
    assert old["state"] == "ready" and old["stale"] is True
    assert [(w["kind"], w["used_percent"]) for w in old["windows"]] == [("weekly", 65)]
    assert not provider_usage.usage_confirms_allowance(old, None)
  assert len(probes) == (2 if backoff == "inside" else 3)


@pytest.mark.asyncio
async def test_a_five_hour_reset_during_refusals_keeps_the_weekly_figure(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  # The scripted clock freezes the event loop's own timer, so advance the
  # wall clock the reset is compared with instead of sleeping.
  class Clock(datetime):
    minutes = 0

    @classmethod
    def now(cls, tz=None):
      return datetime.now(tz) + timedelta(minutes=cls.minutes)

  monkeypatch.setattr(provider_usage, "datetime", Clock)
  soon = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
  clock, _probes, read = _scripted_claude_reads(
    monkeypatch, provider_usage, tmp_path,
    [provider_usage.ProviderUsageRefused("claude", None)],
    windows=[_usage_window("five_hour", 80, soon), _usage_window("weekly", 65)],
  )
  await read()
  Clock.minutes = 2
  clock[0] += provider_usage._PROVIDER_USAGE_FRESH_SECONDS
  result = await read()

  assert result["stale"] is True
  assert [w["kind"] for w in result["windows"]] == ["weekly"]
  assert result["expired_kinds"] == ["five_hour"]


@pytest.mark.asyncio
@pytest.mark.parametrize("resets_at, state", [
  ("2099-09-05T03:00:00+00:00", "ready"),
  ("2020-01-01T00:00:00+00:00", "unavailable"),
  (None, "unavailable"),
])
async def test_an_old_weekly_figure_needs_a_known_reset_still_ahead(
  monkeypatch, tmp_path, resets_at, state,
):
  import time

  from app import provider_usage

  path = provider_usage._last_reading_path(str(tmp_path), "claude")
  path.parent.mkdir(parents=True)
  path.write_text(json.dumps({
    "observed_at": time.time() - provider_usage._PROVIDER_USAGE_STALE_SECONDS - 5,
    "snapshot": {
      **WEEKLY_READY, "windows": [_usage_window("weekly", 65, resets_at)],
    },
  }))

  async def refused(*args):
    raise provider_usage.ProviderUsageRefused("claude", None)

  monkeypatch.setattr(provider_usage, "_provider_snapshot", refused)
  result = await provider_usage.read_provider_usage("claude", str(tmp_path))
  assert result["state"] == state


@pytest.mark.asyncio
async def test_provider_usage_keeps_recent_success_through_transient_failure(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  monkeypatch.setattr(provider_usage, "_CLAUDE_COLD_RETRY_DELAYS", ())
  clock = [100.0]
  monkeypatch.setattr(provider_usage.time, "monotonic", lambda: clock[0])
  live = [{
    "state": "ready",
    "plan_label": "Max plan",
    "windows": [{
      "id": "seven_day",
      "kind": "weekly",
      "label": "Weekly",
      "used_percent": 24,
      "resets_at": "2099-09-05T03:00:00+00:00",
    }],
    "credit_balance": None,
  }]

  async def fake_snapshot(_provider_id, _data_dir):
    return live.pop(0) if live else provider_usage._unavailable("Max plan")

  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  first = await provider_usage.read_provider_usage("claude", str(tmp_path))
  clock[0] += provider_usage._PROVIDER_USAGE_FRESH_SECONDS + 1
  fallback = await provider_usage.read_provider_usage("claude", str(tmp_path))

  assert first["stale"] is False
  assert fallback["state"] == "ready"
  assert fallback["stale"] is True
  assert fallback["windows"][0]["used_percent"] == 24


@pytest.mark.asyncio
async def test_forced_provider_usage_read_never_falls_back_to_stale_success(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  monkeypatch.setattr(provider_usage, "_CLAUDE_COLD_RETRY_DELAYS", ())
  live = [{
    "state": "ready",
    "plan_label": "Max plan",
    "windows": [],
    "credit_balance": None,
  }]

  async def fake_snapshot(_provider_id, _data_dir):
    return live.pop(0) if live else provider_usage._unavailable("Max plan")

  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  first = await provider_usage.read_provider_usage("claude", str(tmp_path))
  forced = await provider_usage.read_provider_usage(
    "claude", str(tmp_path), force_refresh=True,
  )

  assert first["state"] == "ready"
  assert forced["state"] == "unavailable"
  assert forced["stale"] is False
  # The failed check still leaves the older reading for later displays.
  later = await provider_usage.read_provider_usage("claude", str(tmp_path))
  assert later["state"] == "ready" and later["stale"] is True


@pytest.mark.asyncio
async def test_provider_usage_never_reuses_a_snapshot_past_its_reset(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  monkeypatch.setattr(provider_usage, "_CLAUDE_COLD_RETRY_DELAYS", ())
  clock = [100.0]
  monkeypatch.setattr(provider_usage.time, "monotonic", lambda: clock[0])
  live = [{
    "state": "ready",
    "plan_label": "Max plan",
    "windows": [{
      "id": "seven_day",
      "kind": "weekly",
      "label": "Weekly",
      "used_percent": 99,
      "resets_at": "2020-01-01T00:00:00+00:00",
    }],
    "credit_balance": None,
  }]

  async def fake_snapshot(_provider_id, _data_dir):
    return live.pop(0) if live else provider_usage._unavailable("Max plan")

  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  await provider_usage.read_provider_usage("claude", str(tmp_path))
  clock[0] += provider_usage._PROVIDER_USAGE_FRESH_SECONDS + 1
  result = await provider_usage.read_provider_usage("claude", str(tmp_path))

  assert result["state"] == "unavailable"


@pytest.mark.asyncio
async def test_idle_codex_usage_is_held_until_a_turn_or_a_refresh(monkeypatch, tmp_path):
  from app import provider_usage

  clock = [1000.0]
  monkeypatch.setattr(provider_usage.time, "monotonic", lambda: clock[0])
  probes = []
  turn_ends_during_probe = [False]

  async def probe(provider_id, _data_dir):
    probes.append(provider_id)
    clock[0] += 3
    if turn_ends_during_probe[0]:
      provider_usage.provider_usage_due(provider_id, str(tmp_path))
    return {"state": "ready", "windows": [{"used_percent": len(probes)}]}

  monkeypatch.setattr(provider_usage, "_provider_snapshot", probe)

  async def used(provider_id="codex"):
    reading = await provider_usage.read_provider_usage(provider_id, str(tmp_path))
    return reading["windows"][0]["used_percent"]

  assert await used() == 1
  clock[0] += 290
  assert await used() == 1

  # A turn just ended, so the next look asks Codex again. Another ends while
  # Codex is being asked, and may be missing from that answer.
  provider_usage.provider_usage_due("codex", str(tmp_path))
  turn_ends_during_probe[0] = True
  assert await used() == 2
  turn_ends_during_probe[0] = False
  clock[0] += 20
  assert await used() == 2, "many readers still share the ordinary window"
  clock[0] += 11
  assert await used() == 3
  clock[0] += 301
  assert await used() == 4

  # Only Codex is slow to ask; Claude keeps the ordinary window.
  assert await used("claude") == 5
  clock[0] += 31
  assert await used("claude") == 6


@pytest.mark.asyncio
async def test_codex_usage_stays_current_while_anything_spends_it(monkeypatch, tmp_path):
  from app import provider_usage

  clock = [1000.0]
  monkeypatch.setattr(provider_usage.time, "monotonic", lambda: clock[0])
  probes = []

  async def probe(*_args):
    probes.append(clock[0])
    return {"state": "ready", "windows": [{"used_percent": len(probes)}]}

  monkeypatch.setattr(provider_usage, "_provider_snapshot", probe)

  async def used_after(seconds):
    clock[0] += seconds
    reading = await provider_usage.read_provider_usage("codex", str(tmp_path))
    return reading["windows"][0]["used_percent"]

  spending = lambda: provider_usage.spending_allowance("codex", str(tmp_path))
  assert await used_after(0) == 1
  with pytest.raises(RuntimeError), spending():
    assert await used_after(60) == 2, "starting ends the hold already in place"
    with spending():
      assert await used_after(60) == 3
    assert await used_after(60) == 4, "another turn is still running"
    raise RuntimeError("the turn failed")
  assert await used_after(60) == 5
  assert await used_after(290) == 5, "idle again"


@pytest.mark.asyncio
@pytest.mark.parametrize("next_state", ["ready", "refused", "unavailable"])
async def test_usage_reset_inside_fresh_hold(monkeypatch, tmp_path, next_state):
  from app import provider_usage

  class Clock(datetime):
    second_now = 59

    @classmethod
    def now(cls, tz=None):
      return cls(2030, 1, 1, second=cls.second_now, tzinfo=tz)

  monkeypatch.setattr(provider_usage, "datetime", Clock)
  monkeypatch.setattr(provider_usage, "_configured_plan_label", lambda *a: None)
  calls = []

  async def probe(*args):
    calls.append(Clock.second_now)
    if len(calls) == 1:
      return {"state": "ready", "windows": [
        {"resets_at": "2030-01-03T00:00:00Z"},
        {"resets_at": "2030-01-01T00:00:59Z", "used_percent": 99},
      ]}
    if next_state == "refused":
      raise provider_usage.ProviderUsageRefused("claude", 60)
    if next_state == "unavailable":
      return provider_usage._unavailable(None)
    return {"state": "ready", "windows": [{"used_percent": 1}]}

  monkeypatch.setattr(provider_usage, "_provider_snapshot", probe)

  async def read():
    return await provider_usage.read_provider_usage("claude", str(tmp_path))

  Clock.second_now = 58
  before = await read()
  assert await read() == before
  Clock.second_now = 59
  first, second = await asyncio.gather(read(), read())
  assert calls == [58, 59]
  assert first == second
  if next_state == "ready":
    assert first["windows"] == [{"used_percent": 1}]
  else:
    assert first["state"] == "unavailable"


@pytest.mark.asyncio
async def test_delayed_usage_response_does_not_trigger_a_probe_loop(monkeypatch, tmp_path):
  from app import provider_usage

  calls = []

  async def probe(*args):
    calls.append(1)
    return {"state": "ready", "windows": [{"resets_at": "2020-01-01T00:00:00Z"}]}

  monkeypatch.setattr(provider_usage, "_provider_snapshot", probe)
  for _ in range(3):
    result = await provider_usage.read_provider_usage("claude", str(tmp_path))
    assert result["state"] == "unavailable"
  assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("late_windows", [1, 2])
async def test_late_codex_answer_is_not_held_like_an_idle_one(monkeypatch, tmp_path, late_windows):
  """Codex may answer with windows already past their reset; the next look recovers."""
  from app import provider_usage

  clock = [1000.0]
  monkeypatch.setattr(provider_usage.time, "monotonic", lambda: clock[0])
  resets = ["2099-01-01T00:00:00Z"] * 2
  answers = [["2020-01-01T00:00:00Z"] * late_windows + resets[late_windows:], resets]

  async def probe(*_args):
    return {"state": "ready", "windows": [{"resets_at": at} for at in answers.pop(0)]}

  monkeypatch.setattr(provider_usage, "_provider_snapshot", probe)

  async def windows():
    return len((await provider_usage.read_provider_usage("codex", str(tmp_path)))["windows"])

  assert await windows() == 2 - late_windows
  clock[0] += 31
  provider_usage.provider_usage_due("codex", str(tmp_path))
  assert await windows() == 2


# Account facts only: without utilization, extra usage adds no gauge window.
_LAGGING_CLAUDE_ACCOUNT = {
  "extra_usage": {"is_enabled": True},
  "cedar_ember": {
    "eligible": True,
    "next_grant_id": "grant-next",
    "grants": [{"id": "grant-next", "resets_left": 1, "usable_now": True}],
  },
}


@pytest.mark.asyncio
async def test_lagging_usage_window_drops_only_that_window(monkeypatch, tmp_path):
  from app import provider_usage

  calls = []

  async def probe(*args):
    calls.append(1)
    return provider_usage.normalize_claude_usage({
      "five_hour": {"utilization": 99, "resets_at": "2020-01-01T00:00:00Z"},
      "seven_day": {"utilization": 40, "resets_at": "2099-01-01T00:00:00Z"},
      **_LAGGING_CLAUDE_ACCOUNT,
    })

  monkeypatch.setattr(provider_usage, "_provider_snapshot", probe)
  for _ in range(3):
    result = await provider_usage.read_provider_usage("claude", str(tmp_path))
    assert result["state"] == "ready"
    assert [window["label"] for window in result["windows"]] == ["Weekly"]
    assert result["extra_usage"]["enabled"] is True
    assert result["reset_credits"]["next_credit_id"] == "grant-next"
  assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("force_refresh", [False, True])
async def test_lagging_usage_windows_keep_account_controls(
  monkeypatch, tmp_path, force_refresh,
):
  from app import provider_usage

  calls = []

  async def probe(*args):
    calls.append(1)
    return provider_usage.normalize_claude_usage({
      "five_hour": {"utilization": 99, "resets_at": "2020-01-01T00:00:00Z"},
      **_LAGGING_CLAUDE_ACCOUNT,
    })

  monkeypatch.setattr(provider_usage, "_provider_snapshot", probe)
  for _ in range(2):
    result = await provider_usage.read_provider_usage(
      "claude", str(tmp_path), force_refresh=force_refresh,
    )
    assert result["state"] == "unavailable"
    assert result["windows"] == []
    # The extra-usage toggle's preflight and readback depend on these.
    assert result["extra_usage"]["manageable"] is True
    assert result["extra_usage"]["enabled"] is True
    assert result["reset_credits"]["next_credit_id"] == "grant-next"
  assert len(calls) == (2 if force_refresh else 1)


@pytest.mark.asyncio
async def test_lagging_usage_supersedes_the_older_reading(monkeypatch, tmp_path):
  """A successful read with only lagging rows still replaces the old reading.

  Its account facts are newer than the held gauge's, in memory and on disk,
  so neither the next hold nor a restart revives the older toggle and offer.
  """
  from app import provider_usage

  def account(enabled, grant_id):
    return {
      "extra_usage": {"is_enabled": enabled},
      "cedar_ember": {
        "eligible": True,
        "next_grant_id": grant_id,
        "grants": [{"id": grant_id, "resets_left": 1, "usable_now": True}],
      },
    }

  answers = [
    provider_usage.normalize_claude_usage({
      "seven_day": {"utilization": 40, "resets_at": "2099-01-01T00:00:00Z"},
      **account(False, "grant-a"),
    }),
    provider_usage.normalize_claude_usage({
      "five_hour": {"utilization": 99, "resets_at": "2020-01-01T00:00:00Z"},
      **account(True, "grant-b"),
    }),
    provider_usage.ProviderUsageRefused("claude", None),
  ]
  calls = []

  async def probe(*args):
    calls.append(1)
    answer = answers.pop(0)
    if isinstance(answer, Exception):
      raise answer
    return answer

  monkeypatch.setattr(provider_usage, "_provider_snapshot", probe)
  data_dir = str(tmp_path)
  key = provider_usage._cache_key("claude", data_dir)

  async def read():
    return await provider_usage.read_provider_usage("claude", data_dir)

  first = await read()
  assert first["extra_usage"]["enabled"] is False
  provider_usage._provider_usage_cache[key].next_check_at = 0.0  # hold ends

  for _ in range(2):  # the refresh, then a read inside its hold
    result = await read()
    assert result["state"] == "unavailable"
    assert result["stale"] is False
    assert result["extra_usage"]["enabled"] is True
    assert result["reset_credits"]["next_credit_id"] == "grant-b"
  assert len(calls) == 2

  provider_usage._provider_usage_cache.clear()  # the restart
  after_restart = await read()
  assert len(calls) == 3
  assert after_restart["state"] == "unavailable"
  assert after_restart.get("extra_usage") is None
  assert after_restart.get("reset_credits") is None


def test_settings_provider_usage_endpoint(client, auth, monkeypatch):
  from app import provider_usage

  expected = {"state": "ready", "windows": []}
  seen = []

  async def fake_read(provider_id, _data_dir):
    seen.append(provider_id)
    return expected

  monkeypatch.setattr(provider_usage, "read_provider_usage", fake_read)
  response = client.get("/api/settings/provider-usage/codex", headers=auth)

  assert response.status_code == 200
  assert response.json() == expected
  assert seen == ["codex"]

  due = []
  monkeypatch.setattr(provider_usage, "provider_usage_due", lambda provider, _dir: due.append(provider))
  client.get("/api/settings/provider-usage/codex", headers=auth)
  assert due == []
  client.get("/api/settings/provider-usage/codex?refresh=true", headers=auth)
  assert due == ["codex"]


def test_settings_provider_usage_rejects_unknown_provider(client, auth):
  response = client.get("/api/settings/provider-usage/other", headers=auth)

  assert response.status_code == 404


def test_codex_subscription_type_reads_display_claim(tmp_path):
  from app import providers

  payload = {
    "https://api.openai.com/auth": {
      "chatgpt_plan_type": "plus",
    },
  }
  encoded = base64.urlsafe_b64encode(
    json.dumps(payload).encode(),
  ).decode().rstrip("=")
  auth_path = tmp_path / "cli-auth" / "codex" / "auth.json"
  auth_path.parent.mkdir(parents=True)
  auth_path.write_text(json.dumps({
    "tokens": {"id_token": f"header.{encoded}.signature"},
  }))

  assert providers.codex_subscription_type(str(tmp_path)) == "plus"


def test_configured_plan_labels_never_fetch_usage(monkeypatch):
  from app import provider_usage, providers

  monkeypatch.setattr(
    providers,
    "claude_subscription_type",
    lambda _data_dir: "max",
  )
  monkeypatch.setattr(
    providers,
    "codex_subscription_type",
    lambda _data_dir: "plus",
  )

  assert provider_usage.configured_plan_labels("/data") == {
    "claude": "Max plan",
    "codex": "Plus plan",
  }


@pytest.mark.asyncio
async def test_codex_usage_ignores_saturated_default_executor(
  monkeypatch, tmp_path,
):
  from app import provider_usage
  from app import file_cache

  calls = []
  monkeypatch.setattr(
    file_cache, 'reclaim_provider_cache_sync',
    lambda _: calls.append(('cache_advice', threading.current_thread().name)),
  )

  class FakeLimits:
    def model_dump(self, **_kwargs):
      return {"rate_limits": {}}

  class FakeClient:
    def __init__(self, _config):
      pass

    def _record(self, name):
      calls.append((name, threading.current_thread().name))

    def start(self):
      self._record("start")

    def initialize(self):
      self._record("initialize")

    def account_read(self):
      self._record("account_read")
      return SimpleNamespace(
        account=SimpleNamespace(root=SimpleNamespace(plan_type="plus")),
      )

    def request(self, *_args, **_kwargs):
      self._record("request")
      return FakeLimits()

    def close(self):
      self._record("close")

  codex_package = ModuleType("openai_codex")
  codex_package.__path__ = []
  codex_client = ModuleType("openai_codex.client")
  codex_client.CodexClient = FakeClient
  codex_client.CodexConfig = lambda **kwargs: kwargs
  generated_package = ModuleType("openai_codex.generated")
  generated_package.__path__ = []
  generated_v2 = ModuleType("openai_codex.generated.v2_all")
  generated_v2.GetAccountRateLimitsResponse = object
  monkeypatch.setitem(sys.modules, "openai_codex", codex_package)
  monkeypatch.setitem(sys.modules, "openai_codex.client", codex_client)
  monkeypatch.setitem(sys.modules, "openai_codex.generated", generated_package)
  monkeypatch.setitem(sys.modules, "openai_codex.generated.v2_all", generated_v2)
  monkeypatch.setattr(provider_usage.shutil, "which", lambda _name: "/codex")

  loop = asyncio.get_running_loop()
  release = threading.Event()
  occupied = threading.Event()
  saturated = ThreadPoolExecutor(max_workers=1)
  replacement = ThreadPoolExecutor(max_workers=1)
  loop.set_default_executor(saturated)

  def occupy_default_worker():
    occupied.set()
    release.wait()

  blocker = loop.run_in_executor(None, occupy_default_worker)
  while not occupied.is_set():
    await asyncio.sleep(0)

  try:
    result = await asyncio.wait_for(
      provider_usage._fetch_codex_usage(str(tmp_path)), timeout=1,
    )
    assert result["plan_label"] == "Plus plan"
    assert {name for name, _thread in calls} >= {
      "start", "initialize", "account_read", "request", "close", "cache_advice",
    }
    assert all(
      thread.startswith("mobius-codex-usage") for _name, thread in calls
    )
  finally:
    release.set()
    await blocker
    loop.set_default_executor(replacement)
    saturated.shutdown(wait=True)


def test_normalize_claude_usage_surfaces_enabled_extra_usage():
  from app.provider_usage import normalize_claude_usage

  snapshot = normalize_claude_usage({
    "five_hour": {"utilization": 100, "resets_at": "2026-09-18T10:30:00Z"},
    "extra_usage": {
      "is_enabled": True,
      "monthly_limit": 50000,
      "used_credits": 12500,
      "utilization": 25,
      "currency": "USD",
    },
  })

  assert snapshot["extra_usage"] == {
    "enabled": True,
    "available": True,
    "used_percent": 25,
    "manageable": True,
  }


def test_normalize_claude_usage_does_not_invent_extra_usage_availability():
  from app.provider_usage import normalize_claude_usage

  unknown = normalize_claude_usage({
    "five_hour": {"utilization": 100},
    "extra_usage": {"is_enabled": True},
  })
  exhausted = normalize_claude_usage({
    "five_hour": {"utilization": 100},
    "extra_usage": {"is_enabled": True, "utilization": 100},
  })

  assert unknown["extra_usage"] == {
    "enabled": True,
    "available": None,
    "used_percent": None,
    "manageable": True,
  }
  assert exhausted["extra_usage"] == {
    "enabled": True,
    "available": False,
    "used_percent": 100.0,
    "manageable": True,
  }


def test_normalize_claude_usage_surfaces_only_provider_selected_reset():
  from app.provider_usage import normalize_claude_usage

  snapshot = normalize_claude_usage({
    "five_hour": {"utilization": 100},
    "cedar_ember": {
      "eligible": True,
      "at_limit": True,
      "next_grant_id": "grant-next",
      "grants": [
        {
          "id": "grant-next",
          "label": "Weekly reset",
          "resets_left": 2,
          "ends_at": "2099-10-01T12:00:00Z",
          "clears": ["five_hour", "seven_day"],
          "usable_now": True,
          "use_requires_limit": True,
          "paused": False,
        },
        {
          "id": "grant-later",
          "resets_left": 1,
          "usable_now": False,
        },
      ],
    },
  })

  resets = snapshot["reset_credits"]
  assert resets["available_count"] == 3
  assert resets["next_credit_id"] == "grant-next"
  assert resets["redeemable"] is True
  assert resets["credits"][0]["expires_at"] == "2099-10-01T12:00:00+00:00"


def test_normalize_claude_usage_rejects_expired_selected_reset():
  from app.provider_usage import normalize_claude_usage

  resets = normalize_claude_usage({
    "five_hour": {"utilization": 100},
    "cedar_ember": {
      "eligible": True,
      "at_limit": True,
      "next_grant_id": "grant-expired",
      "grants": [{
        "id": "grant-expired",
        "resets_left": 1,
        "ends_at": "2000-01-01T00:00:00Z",
        "usable_now": True,
        "paused": False,
      }],
    },
  })["reset_credits"]

  assert resets["next_credit_id"] == "grant-expired"
  assert resets["redeemable"] is False


def test_normalize_claude_usage_keeps_ineligible_offer_non_redeemable():
  from app.provider_usage import normalize_claude_usage

  resets = normalize_claude_usage({
    "five_hour": {"utilization": 10},
    "cedar_ember": {
      "eligible": False,
      "ineligible_reason": "surface",
      "next_grant_id": None,
      "grants": [],
    },
  })["reset_credits"]

  assert resets == {
    "available_count": 0,
    "credits": [],
    "credits_complete": True,
    "eligible": False,
    "ineligible_reason": "surface",
    "at_limit": False,
    "next_credit_id": None,
    "redeemable": False,
    "weekly_resets_at": None,
    "cooldown_until": None,
  }


@pytest.mark.parametrize(
  "grants",
  [None, ["invalid-row"], [{"id": "grant-next", "resets_left": "2"}]],
)
def test_normalize_claude_usage_marks_malformed_grant_catalogue_incomplete(
  grants,
):
  from app.provider_usage import normalize_claude_usage

  resets = normalize_claude_usage({
    "five_hour": {"utilization": 100},
    "cedar_ember": {
      "eligible": True,
      "next_grant_id": "grant-next",
      "grants": grants,
    },
  })["reset_credits"]

  assert resets["credits"] == []
  assert resets["credits_complete"] is False
  assert resets["redeemable"] is False


@pytest.mark.asyncio
async def test_set_claude_extra_usage_uses_bounded_existing_plan_toggle(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  calls = []

  class Response:
    def raise_for_status(self):
      return None

  class Client:
    def __init__(self, **kwargs):
      calls.append(("client", kwargs))

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def put(self, url, *, headers, json):
      calls.append(("put", url, headers, json))
      return Response()

  async def token(_data_dir):
    return "secret-token"

  async def refreshed(provider_id, data_dir):
    calls.append(("refresh", provider_id, data_dir))
    return {"extra_usage": {"enabled": True}}

  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", Client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers,
    "claude_organization_uuid",
    lambda _data_dir: "00000000-0000-4000-8000-000000000001",
  )
  monkeypatch.setattr(provider_usage, "read_provider_usage", refreshed)

  result = await provider_usage.set_claude_extra_usage(
    str(tmp_path), enabled=True,
  )

  put = next(call for call in calls if call[0] == "put")
  assert put[1].endswith(
    "/api/oauth/organizations/00000000-0000-4000-8000-000000000001/"
    "overage_spend_limit"
  )
  assert put[2]["Authorization"] == "Bearer secret-token"
  assert put[3] == {"is_enabled": True}
  assert not any("setup_overage_billing" in str(call) for call in calls)
  assert result == {"extra_usage": {"enabled": True}}


@pytest.mark.asyncio
async def test_redeem_claude_reset_uses_private_guarded_claim_once(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  calls = []

  class Response:
    def raise_for_status(self):
      return None

    def json(self):
      return {
        "result": "reset",
        "resets_left": 1,
        "cleared": ["five_hour"],
        "weekly_resets_at": "2026-09-26T03:00:00Z",
      }

  class Client:
    def __init__(self, **kwargs):
      calls.append(("client", kwargs))

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def post(self, url, *, headers, json):
      calls.append(("post", url, headers, json))
      return Response()

  async def token(_data_dir):
    return "secret-token"

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "state": "ready",
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 2}],
      },
    }

  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", Client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers,
    "claude_organization_uuid",
    lambda _data_dir: "00000000-0000-4000-8000-000000000001",
  )
  monkeypatch.setattr(provider_usage, "read_provider_usage", current)

  result = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  posts = [call for call in calls if call[0] == "post"]
  assert len(posts) == 1
  post = posts[0]
  assert post[1].endswith(
    "/api/organizations/00000000-0000-4000-8000-000000000001/"
    "reset_rate_limits"
  )
  assert post[2]["Authorization"] == "Bearer secret-token"
  assert post[3]["program"] == "cedar_ember"
  assert post[3]["grant_id"] == "grant-next"
  assert isinstance(post[3]["request_id"], str)
  assert result == {
    "outcome": "reset",
    "reason": None,
    "resets_left": 1,
    "cleared": ["five_hour"],
    "weekly_resets_at": "2026-09-26T03:00:00+00:00",
  }
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), "00000000-0000-4000-8000-000000000001",
  )
  assert provider_usage._load_claude_reset_intent(intent_path)["last_result"] == result


@pytest.mark.asyncio
async def test_claude_reset_serializes_concurrent_double_submit(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  resets_left = 2
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "state": "ready",
      "reset_credits": {
        "redeemable": resets_left > 0,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": resets_left}],
      },
    }

  class Response:
    def raise_for_status(self):
      return None

    def json(self):
      return {"result": "reset", "resets_left": 1}

  class Client:
    def __init__(self, **_kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, _url, *, headers, json):
      nonlocal resets_left
      posts.append(json)
      await asyncio.sleep(0)
      resets_left -= 1
      return Response()

  async def token(_data_dir):
    return "secret-token"

  monkeypatch.setattr(provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", Client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers,
    "claude_organization_uuid",
    lambda _data_dir: "00000000-0000-4000-8000-000000000001",
  )

  outcomes = await asyncio.gather(
    provider_usage.redeem_claude_reset(
      str(tmp_path), credit_id="grant-next", expected_resets_left=2,
    ),
    provider_usage.redeem_claude_reset(
      str(tmp_path), credit_id="grant-next", expected_resets_left=2,
    ),
    return_exceptions=True,
  )

  assert len(posts) == 1
  assert [item["outcome"] for item in outcomes] == ["reset", "reset"]


@pytest.mark.asyncio
async def test_claude_reset_success_keeps_receipt_until_usage_catches_up(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  resets_left = 2
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": resets_left}],
      },
    }

  class Response:
    def raise_for_status(self):
      return None

    def json(self):
      return {"result": "reset", "resets_left": 1}

  class Client:
    def __init__(self, **_kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, _url, *, headers, json):
      posts.append(json)
      return Response()

  async def token(_data_dir):
    return "secret-token"

  organization_uuid = "00000000-0000-4000-8000-000000000001"
  monkeypatch.setattr(provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", Client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers, "claude_organization_uuid",
    lambda _data_dir: organization_uuid,
  )

  first = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  provider_usage._claude_reset_locks.clear()  # the receipt survives a server restart
  repeated = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), organization_uuid,
  )
  assert first == repeated
  assert first["outcome"] == "reset"
  assert len(posts) == 1
  assert provider_usage._load_claude_reset_intent(intent_path)["last_result"] == first

  resets_left = 1
  reconciled = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  assert reconciled["outcome"] == "reset"
  assert reconciled["reconciled"] is True
  assert not intent_path.exists()

  with pytest.raises(provider_usage.ClaudeResetOfferChanged):
    await provider_usage.redeem_claude_reset(
      str(tmp_path), credit_id="grant-next", expected_resets_left=2,
    )
  assert len(posts) == 1

  await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=1,
  )
  assert len(posts) == 2
  assert posts[0]["request_id"] != posts[1]["request_id"]


@pytest.mark.asyncio
async def test_claude_reset_reconciles_provider_commit_after_response_loss(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  resets_left = 2
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "state": "ready",
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": resets_left}],
      },
    }

  class Client:
    def __init__(self, **_kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, _url, *, headers, json):
      nonlocal resets_left
      posts.append(json)
      resets_left = 1
      raise httpx.ReadTimeout("response lost after provider commit")

  async def token(_data_dir):
    return "secret-token"

  monkeypatch.setattr(provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", Client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers,
    "claude_organization_uuid",
    lambda _data_dir: "00000000-0000-4000-8000-000000000001",
  )

  uncertain = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  reconciled = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert uncertain["outcome"] == "unknown"
  assert uncertain["pending"] is True
  assert reconciled == {
    "outcome": "reset",
    "reason": "reconciled_after_interruption",
    "resets_left": 1,
    "cleared": [],
    "weekly_resets_at": None,
    "reconciled": True,
  }
  assert len(posts) == 1


@pytest.mark.asyncio
async def test_claude_reset_reuses_persisted_request_id_after_transport_loss(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "state": "ready",
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 2}],
      },
    }

  class Response:
    def raise_for_status(self):
      return None

    def json(self):
      return {"result": "reset", "resets_left": 1}

  class Client:
    def __init__(self, **_kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, _url, *, headers, json):
      posts.append(json)
      if len(posts) == 1:
        raise httpx.ReadTimeout("response lost before provider commit")
      return Response()

  async def token(_data_dir):
    return "secret-token"

  monkeypatch.setattr(provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", Client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers,
    "claude_organization_uuid",
    lambda _data_dir: "00000000-0000-4000-8000-000000000001",
  )

  first = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), "00000000-0000-4000-8000-000000000001",
  )
  persisted = provider_usage._load_claude_reset_intent(intent_path)
  assert persisted is not None
  assert persisted.get("invalid") is not True
  provider_usage._claude_reset_locks.clear()  # simulate a restarted process
  second = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert first["outcome"] == "unknown"
  assert second["outcome"] == "reset"
  assert len(posts) == 2
  assert posts[0]["request_id"] == persisted["request_id"]
  assert posts[0]["request_id"] == posts[1]["request_id"]


def _install_claude_reset_mocks(
  monkeypatch, provider_usage, *, current, post,
) -> str:
  class Client:
    def __init__(self, **_kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, url, *, headers, json):
      return await post(url, headers=headers, json=json)

  async def token(_data_dir):
    return "secret-token"

  organization_uuid = "00000000-0000-4000-8000-000000000001"
  monkeypatch.setattr(provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", Client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers, "claude_organization_uuid",
    lambda _data_dir: organization_uuid,
  )
  return organization_uuid


@pytest.mark.asyncio
async def test_claude_reset_replay_409_keeps_intent_while_usage_is_stale(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 2}],
      },
    }

  class Client:
    def __init__(self, **_kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, url, *, headers, json):
      posts.append(json)
      if len(posts) == 1:
        raise httpx.ReadTimeout("response lost after provider commit")
      return httpx.Response(409, request=httpx.Request("POST", url))

  async def token(_data_dir):
    return "secret-token"

  organization_uuid = "00000000-0000-4000-8000-000000000001"
  monkeypatch.setattr(provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(provider_usage.httpx, "AsyncClient", Client)
  monkeypatch.setattr(provider_usage.providers, "claude_access_token", token)
  monkeypatch.setattr(
    provider_usage.providers, "claude_organization_uuid",
    lambda _data_dir: organization_uuid,
  )

  first = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  provider_usage._claude_reset_locks.clear()  # restart before the replay
  second = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  third = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert [first["outcome"], second["outcome"], third["outcome"]] == [
    "unknown", "unknown", "unknown",
  ]
  assert len(posts) == 3
  assert len({post["request_id"] for post in posts}) == 1
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), organization_uuid,
  )
  assert provider_usage._load_claude_reset_intent(intent_path)["request_id"] == (
    posts[0]["request_id"]
  )


@pytest.mark.asyncio
async def test_claude_reset_pending_intent_yields_to_authoritative_successor(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "state": "ready",
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-new",
        "credits": [
          {"id": "grant-pending", "resets_left": 2},
          {"id": "grant-new", "resets_left": 1},
        ],
      },
    }

  async def post(_url, *, headers, json):
    posts.append(json)
    return SimpleNamespace(
      raise_for_status=lambda: None,
      json=lambda: {"result": "reset", "resets_left": 0},
    )

  organization_uuid = _install_claude_reset_mocks(
    monkeypatch, provider_usage, current=current, post=post,
  )
  provider_usage._write_claude_reset_intent(
    provider_usage._claude_reset_intent_path(str(tmp_path), organization_uuid),
    request_id="stable-pending-request",
    credit_id="grant-pending",
    resets_left_before=2,
  )
  result = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-new", expected_resets_left=1,
  )

  assert result["outcome"] == "reset"
  assert len(posts) == 1
  assert posts[0]["grant_id"] == "grant-new"
  assert posts[0]["request_id"] != "stable-pending-request"
  assert provider_usage._load_claude_reset_intent(
    provider_usage._claude_reset_intent_path(str(tmp_path), organization_uuid),
  )["request_id"] == posts[0]["request_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
  "outcome", ["already_used", "cooldown", "not_limited", "ineligible"],
)
async def test_claude_reset_fresh_non_consuming_result_retires_intent(
  tmp_path, monkeypatch, outcome,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 2}],
      },
    }

  async def post(_url, *, headers, json):
    posts.append(json)
    return SimpleNamespace(
      raise_for_status=lambda: None,
      json=lambda: {"result": outcome},
    )

  _install_claude_reset_mocks(
    monkeypatch, provider_usage, current=current, post=post,
  )

  first = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  second = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert first["outcome"] == outcome
  assert second["outcome"] == outcome
  assert len(posts) == 2
  assert posts[0]["request_id"] != posts[1]["request_id"]


@pytest.mark.asyncio
async def test_claude_reset_ambiguous_results_keep_one_request_id(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 2}],
      },
    }

  async def post(_url, *, headers, json):
    posts.append(json)
    if len(posts) == 2:
      raise httpx.ReadTimeout("response lost")
    if len(posts) == 3:
      response = httpx.Response(
        401, request=httpx.Request("POST", "https://api.anthropic.com"),
      )
      response.raise_for_status()
    outcome = "unavailable" if len(posts) == 1 else "reset"
    return SimpleNamespace(
      raise_for_status=lambda: None,
      json=lambda: {"result": outcome, "resets_left": 1},
    )

  _install_claude_reset_mocks(
    monkeypatch, provider_usage, current=current, post=post,
  )

  results = [
    await provider_usage.redeem_claude_reset(
      str(tmp_path), credit_id="grant-next", expected_resets_left=2,
    )
    for _ in range(4)
  ]

  assert [item["outcome"] for item in results] == [
    "unknown", "unknown", "unknown", "reset",
  ]
  assert len({post["request_id"] for post in posts}) == 1


@pytest.mark.asyncio
async def test_claude_reset_fresh_http_error_keeps_request_id(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 2}],
      },
    }

  async def post(_url, *, headers, json):
    posts.append(json)
    if len(posts) == 1:
      response = httpx.Response(
        401, request=httpx.Request("POST", "https://api.anthropic.com"),
      )
      response.raise_for_status()
    return SimpleNamespace(
      raise_for_status=lambda: None,
      json=lambda: {"result": "reset", "resets_left": 1},
    )

  _install_claude_reset_mocks(
    monkeypatch, provider_usage, current=current, post=post,
  )

  first = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  second = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert first["outcome"] == "unknown"
  assert second["outcome"] == "reset"
  assert len({post["request_id"] for post in posts}) == 1


@pytest.mark.asyncio
async def test_claude_reset_expired_offer_cannot_be_reclaimed(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{
          "id": "grant-next",
          "resets_left": 2,
          "expires_at": "2000-01-01T00:00:00Z",
        }],
      },
    }

  async def post(_url, *, headers, json):
    posts.append(json)
    raise AssertionError("expired grants must not reach Claude")

  organization_uuid = _install_claude_reset_mocks(
    monkeypatch, provider_usage, current=current, post=post,
  )
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), organization_uuid,
  )
  provider_usage._write_claude_reset_intent(
    intent_path,
    request_id="expired-grant-request",
    credit_id="grant-next",
    resets_left_before=2,
    last_result={
      "outcome": "reset",
      "reason": None,
      "resets_left": 1,
      "cleared": [],
      "weekly_resets_at": None,
    },
  )

  with pytest.raises(provider_usage.ClaudeResetOfferChanged):
    await provider_usage.redeem_claude_reset(
      str(tmp_path), credit_id="grant-next", expected_resets_left=2,
    )

  assert posts == []
  assert not intent_path.exists()


@pytest.mark.asyncio
async def test_claude_reset_receipt_never_reclaims_unchanged_offer(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 2}],
      },
    }

  async def post(_url, *, headers, json):
    posts.append(json)
    return SimpleNamespace(
      raise_for_status=lambda: None,
      json=lambda: {"result": "reset", "resets_left": 1},
    )

  organization_uuid = _install_claude_reset_mocks(
    monkeypatch, provider_usage, current=current, post=post,
  )
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), organization_uuid,
  )
  provider_usage._write_claude_reset_intent(
    intent_path,
    request_id="confirmed-request",
    credit_id="grant-next",
    resets_left_before=2,
    last_result={
      "outcome": "reset",
      "reason": None,
      "resets_left": 1,
      "cleared": [],
      "weekly_resets_at": None,
    },
  )
  result = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert result["outcome"] == "reset"
  assert posts == []
  assert provider_usage._load_claude_reset_intent(intent_path)[
    "request_id"
  ] == "confirmed-request"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["not_limited", "ineligible"])
async def test_claude_reset_replayed_definitive_noop_retires_intent(
  tmp_path, monkeypatch, outcome,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 2}],
      },
    }

  async def post(_url, *, headers, json):
    posts.append(json)
    return SimpleNamespace(
      raise_for_status=lambda: None,
      json=lambda: {"result": outcome},
    )

  organization_uuid = _install_claude_reset_mocks(
    monkeypatch, provider_usage, current=current, post=post,
  )
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), organization_uuid,
  )
  provider_usage._write_claude_reset_intent(
    intent_path,
    request_id="stable-request",
    credit_id="grant-next",
    resets_left_before=2,
  )

  result = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert result["outcome"] == outcome
  assert posts[0]["request_id"] == "stable-request"
  assert not intent_path.exists()


@pytest.mark.asyncio
async def test_claude_reset_incomplete_snapshot_keeps_request_id_across_restart(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  reads = 0
  posts = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    nonlocal reads
    assert force_refresh is True
    reads += 1
    if reads == 1:
      return provider_usage.normalize_claude_usage({
        "five_hour": {"utilization": 100},
        "cedar_ember": {
          "eligible": True,
          "next_grant_id": "grant-next",
          "grants": [{
            "id": "grant-next",
            "resets_left": "2",
            "usable_now": True,
          }],
        },
      })
    return provider_usage.normalize_claude_usage({
      "five_hour": {"utilization": 100},
      "cedar_ember": {
        "eligible": True,
        "next_grant_id": "grant-next",
        "grants": [{
          "id": "grant-next",
          "resets_left": 2,
          "usable_now": True,
          "paused": False,
        }],
      },
    })

  async def post(_url, *, headers, json):
    posts.append(json)
    return SimpleNamespace(
      raise_for_status=lambda: None,
      json=lambda: {"result": "reset", "resets_left": 1},
    )

  organization_uuid = _install_claude_reset_mocks(
    monkeypatch, provider_usage, current=current, post=post,
  )
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), organization_uuid,
  )
  provider_usage._write_claude_reset_intent(
    intent_path,
    request_id="stable-across-restart",
    credit_id="grant-next",
    resets_left_before=2,
  )

  first = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )
  provider_usage._claude_reset_locks.clear()
  second = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert first["outcome"] == "unknown"
  assert second["outcome"] == "reset"
  assert [post["request_id"] for post in posts] == ["stable-across-restart"]


@pytest.mark.asyncio
async def test_claude_reset_missing_grant_retires_unresolved_intent(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  organization_uuid = "00000000-0000-4000-8000-000000000001"
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), organization_uuid,
  )
  provider_usage._write_claude_reset_intent(
    intent_path,
    request_id="vanished-request",
    credit_id="grant-vanished",
    resets_left_before=1,
  )

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": False,
        "next_credit_id": None,
        "credits": [],
      },
    }

  monkeypatch.setattr(provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(
    provider_usage.providers, "claude_organization_uuid",
    lambda _data_dir: organization_uuid,
  )

  with pytest.raises(provider_usage.ClaudeResetOfferChanged):
    await provider_usage.redeem_claude_reset(
      str(tmp_path), credit_id="grant-vanished", expected_resets_left=1,
    )

  assert not intent_path.exists()


@pytest.mark.asyncio
async def test_claude_reset_receipt_outcome_precedes_account_count_change(
  tmp_path, monkeypatch,
):
  from app import provider_usage

  provider_usage._claude_reset_locks.clear()
  organization_uuid = "00000000-0000-4000-8000-000000000001"
  intent_path = provider_usage._claude_reset_intent_path(
    str(tmp_path), organization_uuid,
  )
  receipt = {
    "outcome": "already_used",
    "reason": None,
    "resets_left": 2,
    "cleared": [],
    "weekly_resets_at": None,
  }
  provider_usage._write_claude_reset_intent(
    intent_path,
    request_id="stable-request",
    credit_id="grant-next",
    resets_left_before=2,
    last_result=receipt,
  )

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    assert force_refresh is True
    return {
      "reset_credits": {
        "redeemable": True,
        "next_credit_id": "grant-next",
        "credits": [{"id": "grant-next", "resets_left": 1}],
      },
    }

  monkeypatch.setattr(provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(
    provider_usage.providers, "claude_organization_uuid",
    lambda _data_dir: organization_uuid,
  )

  result = await provider_usage.redeem_claude_reset(
    str(tmp_path), credit_id="grant-next", expected_resets_left=2,
  )

  assert result == {**receipt, "reconciled": True}
  assert not intent_path.exists()


WEEKLY_READY = {
  "state": "ready",
  "plan_label": "Max plan",
  "windows": [{
    "id": "seven_day", "kind": "weekly", "label": "Weekly",
    "used_percent": 42, "resets_at": "2099-09-05T03:00:00+00:00",
  }],
  "credit_balance": None,
}


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['reset', 'extra_usage'])
@pytest.mark.parametrize('response_lost', [False, True])
async def test_claude_allowance_mutations_clear_all_old_readings_and_notify(
  monkeypatch, tmp_path, action, response_lost,
):
  from app import broadcast, provider_usage

  data_dir = str(tmp_path)
  mutations = []
  events = []
  percent = 100
  offer = {
    'redeemable': True, 'next_credit_id': 'grant-next',
    'credits': [{'id': 'grant-next', 'resets_left': 2}],
  }

  async def snapshot(provider_id, _data_dir):
    return {**WEEKLY_READY, 'reset_credits': offer, 'windows': [{
      **WEEKLY_READY['windows'][0],
      'used_percent': percent if provider_id == 'claude' else 80,
    }]}

  async def mutation(method):
    nonlocal percent
    mutations.append(method)
    percent = 7
    if response_lost:
      raise httpx.ReadError('response lost')
    return SimpleNamespace(
      raise_for_status=lambda: None,
      json=lambda: {'result': 'reset', 'resets_left': 1},
    )

  class Client:
    def __init__(self, **_kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, *_args, **_kwargs):
      return await mutation('post')

    async def put(self, *_args, **_kwargs):
      return await mutation('put')

  async def token(_data_dir):
    return 'test-only-token'

  key = provider_usage._cache_key('claude', data_dir)

  def publish(event):
    assert key not in provider_usage._provider_usage_cache
    assert not provider_usage._last_reading_path(data_dir, 'claude').exists()
    events.append(event)

  monkeypatch.setattr(provider_usage, '_provider_snapshot', snapshot)
  monkeypatch.setattr(provider_usage.httpx, 'AsyncClient', Client)
  monkeypatch.setattr(provider_usage.providers, 'claude_access_token', token)
  monkeypatch.setattr(provider_usage.providers, 'claude_organization_uuid', lambda _dir: 'test-account')
  monkeypatch.setattr(broadcast, 'get_system_broadcast', lambda: SimpleNamespace(publish=publish))
  await provider_usage.read_provider_usage('claude', data_dir)
  other = await provider_usage.read_provider_usage('codex', data_dir)
  generation = provider_usage._provider_usage_generation.get(key, 0)

  if action == 'reset':
    result = await provider_usage.redeem_claude_reset(
      data_dir, credit_id='grant-next', expected_resets_left=2,
    )
    assert result['outcome'] == ('unknown' if response_lost else 'reset')
    # Reading invalidation never erases the receipt that prevents double spend.
    assert provider_usage._claude_reset_intent_path(data_dir, 'test-account').exists()
  elif response_lost:
    with pytest.raises(httpx.ReadError, match='response lost'):
      await provider_usage.set_claude_extra_usage(data_dir, enabled=True)
  else:
    await provider_usage.set_claude_extra_usage(data_dir, enabled=True)

  assert events == [{'type': 'provider_usage_changed', 'provider': 'claude'}]
  assert provider_usage._provider_usage_generation[key] == generation + 1
  assert mutations == [('post' if action == 'reset' else 'put')]
  refreshed = await provider_usage.read_provider_usage('claude', data_dir)
  assert refreshed['windows'][0]['used_percent'] == 7
  assert await provider_usage.read_provider_usage('codex', data_dir) == other


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', [
  'reset', 'nothingToReset', 'noCredit', 'alreadyRedeemed', 'response_lost',
])
async def test_codex_reset_discards_old_readings_before_notifying_open_chats(
  monkeypatch, tmp_path, outcome,
):
  from app import broadcast, provider_usage

  data_dir = str(tmp_path)
  probes = []
  redemptions = []
  events = []
  reading = {**WEEKLY_READY, 'windows': [{
    **WEEKLY_READY['windows'][0], 'used_percent': 100,
  }]}

  async def snapshot(provider_id, _data_dir):
    probes.append(provider_id)
    return reading

  async def redeem(_data_dir, _work, *, timeout_error):
    redemptions.append(_data_dir)
    if outcome == 'response_lost':
      raise RuntimeError(timeout_error)
    return {'outcome': outcome}

  def publish(event):
    # An event can immediately trigger a read in another browser.
    assert provider_usage._cache_key('codex', data_dir) not in provider_usage._provider_usage_cache
    assert not provider_usage._last_reading_path(data_dir, 'codex').exists()
    events.append(event)

  monkeypatch.setattr(provider_usage, '_provider_snapshot', snapshot)
  monkeypatch.setattr(provider_usage, '_run_on_codex_client', redeem)
  monkeypatch.setattr(broadcast, 'get_system_broadcast', lambda: SimpleNamespace(publish=publish))
  await provider_usage.read_provider_usage('codex', data_dir)
  claude = await provider_usage.read_provider_usage('claude', data_dir)
  assert provider_usage._last_reading_path(data_dir, 'codex').exists()

  if outcome == 'response_lost':
    with pytest.raises(RuntimeError, match='codex reset redeem timed out'):
      await provider_usage.redeem_codex_reset(data_dir, 'confirmed-credit')
  else:
    assert await provider_usage.redeem_codex_reset(data_dir, 'confirmed-credit') == {'outcome': outcome}

  assert redemptions == [data_dir]  # Refresh never repeats the irreversible consume.
  assert events == [{'type': 'provider_usage_changed', 'provider': 'codex'}]
  # Use the provider's actual new reading, not an invented zero.
  reading = {**WEEKLY_READY, 'windows': [{
    **WEEKLY_READY['windows'][0], 'used_percent': 7,
  }]}
  after = await provider_usage.read_provider_usage('codex', data_dir)
  assert after['windows'][0]['used_percent'] == 7
  assert probes == ['codex', 'claude', 'codex']
  assert await provider_usage.read_provider_usage('claude', data_dir) == claude


@pytest.mark.asyncio
async def test_codex_reset_during_usage_probe_cannot_restore_pre_reset_allowance(
  monkeypatch, tmp_path,
):
  from app import broadcast, provider_usage

  started = asyncio.Event()
  finish_old = asyncio.Event()
  probes = 0

  async def snapshot(_provider_id, _data_dir):
    nonlocal probes
    probes += 1
    if probes == 1:
      started.set()
      await finish_old.wait()
    return {**WEEKLY_READY, 'windows': [{
      **WEEKLY_READY['windows'][0], 'used_percent': 100 if probes == 1 else 7,
    }]}

  async def redeem(*args, **kwargs):
    return {'outcome': 'reset'}

  monkeypatch.setattr(provider_usage, '_provider_snapshot', snapshot)
  monkeypatch.setattr(provider_usage, '_run_on_codex_client', redeem)
  monkeypatch.setattr(broadcast, 'get_system_broadcast', lambda: SimpleNamespace(publish=lambda _event: None))
  read = asyncio.create_task(provider_usage.read_provider_usage('codex', str(tmp_path)))
  await started.wait()
  try:
    await provider_usage.redeem_codex_reset(str(tmp_path))
  finally:
    finish_old.set()
  after = await read
  assert probes == 2
  assert after['windows'][0]['used_percent'] == 7
  saved = json.loads(provider_usage._last_reading_path(str(tmp_path), 'codex').read_text())
  assert saved['snapshot']['windows'][0]['used_percent'] == 7


@pytest.mark.asyncio
async def test_account_switch_during_usage_probe_cannot_restore_old_allowance(
  monkeypatch, tmp_path,
):
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  started = asyncio.Event()
  finish_old = asyncio.Event()
  probes = 0

  async def fake_snapshot(_provider_id, _data_dir):
    nonlocal probes
    probes += 1
    if probes == 1:
      started.set()
      await finish_old.wait()
      return {**WEEKLY_READY, 'windows': [{
        **WEEKLY_READY['windows'][0], 'used_percent': 100,
      }]}
    return {**WEEKLY_READY, 'windows': [{
      **WEEKLY_READY['windows'][0], 'used_percent': 0,
    }]}

  monkeypatch.setattr(provider_usage, '_provider_snapshot', fake_snapshot)
  read = asyncio.create_task(provider_usage.read_provider_usage('codex', str(tmp_path)))
  await started.wait()
  provider_usage.forget_provider_usage('codex', str(tmp_path))
  finish_old.set()
  result = await read

  assert probes == 2
  assert result['windows'][0]['used_percent'] == 0
  assert (await provider_usage.read_provider_usage('codex', str(tmp_path)))[
    'windows'
  ][0]['used_percent'] == 0


def test_the_last_reading_survives_a_restart_while_the_provider_refuses(
  monkeypatch, tmp_path,
):
  """A restart empties memory, and the first reads after it are often refused.

  The last good reading bridges that gap as a stale gauge instead of the
  weekly figure vanishing until the provider answers again.
  """
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  answers = [WEEKLY_READY]

  async def fake_snapshot(_provider_id, _data_dir):
    answer = answers.pop(0)
    if isinstance(answer, Exception):
      raise answer
    return answer

  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  first = asyncio.run(provider_usage.read_provider_usage("claude", str(tmp_path)))
  assert first["state"] == "ready"

  provider_usage._provider_usage_cache.clear()  # the restart
  answers.append(provider_usage.ProviderUsageRefused("claude", None))
  after_restart = asyncio.run(
    provider_usage.read_provider_usage("claude", str(tmp_path))
  )

  assert after_restart["state"] == "ready"
  assert after_restart["stale"] is True
  assert after_restart["windows"][0]["used_percent"] == 42
  # The refusal backoff still holds: a second request does not probe again.
  assert asyncio.run(
    provider_usage.read_provider_usage("claude", str(tmp_path))
  )["stale"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
  "observed_at", [2_000_000_000, "NaN", "Infinity", "-Infinity", 10 ** 400],
  ids=["future", "nan", "infinite", "negative-infinite", "overflow"],
)
async def test_restart_rejects_a_reading_with_an_invalid_age(
  monkeypatch, tmp_path, observed_at,
):
  from app import provider_usage

  path = provider_usage._last_reading_path(str(tmp_path), "claude")
  path.parent.mkdir(parents=True)
  path.write_text(json.dumps({"observed_at": observed_at, "snapshot": WEEKLY_READY}))
  monkeypatch.setattr(provider_usage.time, "time", lambda: 1_900_000_000)

  async def refused(*args):
    raise provider_usage.ProviderUsageRefused("claude", None)

  monkeypatch.setattr(provider_usage, "_provider_snapshot", refused)
  result = await provider_usage.read_provider_usage("claude", str(tmp_path))
  assert result["state"] == "unavailable"


@pytest.mark.parametrize("kind, state", [("five_hour", "unavailable"), ("weekly", "ready")])
def test_only_the_weekly_figure_is_restored_past_the_stale_bound(
  monkeypatch, tmp_path, kind, state,
):
  import json
  import time

  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  path = provider_usage._last_reading_path(str(tmp_path), "claude")
  path.parent.mkdir(parents=True)
  path.write_text(json.dumps({
    "observed_at": time.time() - provider_usage._PROVIDER_USAGE_STALE_SECONDS - 5,
    "snapshot": {**WEEKLY_READY, "windows": [_usage_window(kind, 42)]},
  }))

  async def refused(_provider_id, _data_dir):
    raise provider_usage.ProviderUsageRefused("claude", None)

  monkeypatch.setattr(provider_usage, "_provider_snapshot", refused)
  body = asyncio.run(provider_usage.read_provider_usage("claude", str(tmp_path)))

  assert body["state"] == state
  assert body["stale"] is (state == "ready")


@pytest.mark.asyncio
async def test_usage_snapshot_checks_provider_auth_off_the_event_loop(monkeypatch, tmp_path):
  """Möbius check_auth is a synchronous broker call (3 s timeout); a stalled
  broker must not freeze every other request on the loop."""
  from app import provider_usage
  loop_thread = threading.get_ident()
  seen = []

  def check_auth(_self, _data_dir):
    seen.append(threading.get_ident())
    return "not connected"

  # Class level: undoing an instance patch would leave the original bound on
  # the shared provider instance, shadowing later class-level patches.
  monkeypatch.setattr(
    type(provider_usage.providers.PROVIDERS["mobius"]), "check_auth", check_auth,
  )
  snapshot = await provider_usage._provider_snapshot("mobius", str(tmp_path))
  assert snapshot["state"] == "disconnected"
  assert seen and loop_thread not in seen


@pytest.mark.asyncio
async def test_sequential_disconnect_clears_a_successful_reading(monkeypatch, tmp_path):
  from app import provider_usage

  data_dir = str(tmp_path)
  answers = [WEEKLY_READY, {**WEEKLY_READY, "state": "disconnected"}]

  async def snapshot(_provider_id, _data_dir):
    return answers.pop(0)

  monkeypatch.setattr(provider_usage, "_provider_snapshot", snapshot)
  assert (await provider_usage.read_provider_usage("codex", data_dir))["state"] == "ready"
  result = await provider_usage.read_provider_usage("codex", data_dir, force_refresh=True)
  assert result["state"] == "disconnected"
  assert provider_usage._cache_key("codex", data_dir) not in provider_usage._provider_usage_cache
  assert not provider_usage._last_reading_path(data_dir, "codex").exists()


def test_abandoned_staged_reading_is_removed_by_the_next_stage(monkeypatch, tmp_path):
  """A crash inside atomic_write leaves a .tmp stage; the next successful
  reading removes its own provider's and leaves another provider's alone."""
  from app import provider_usage

  data_dir = str(tmp_path)
  path = provider_usage._last_reading_path(data_dir, "codex")
  path.parent.mkdir(parents=True)
  abandoned = path.parent / f".{path.name}.crashed.tmp"
  other_provider = path.parent / ".claude-last-reading.json.crashed.tmp"
  for staged in (abandoned, other_provider):
    staged.write_text("{}")

  async def snapshot(_provider_id, _data_dir):
    return WEEKLY_READY

  monkeypatch.setattr(provider_usage, "_provider_snapshot", snapshot)
  assert asyncio.run(provider_usage.read_provider_usage("codex", data_dir))["state"] == "ready"

  assert not abandoned.exists()
  assert other_provider.exists()
  assert json.loads(path.read_bytes())["snapshot"]["state"] == "ready"
  assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["ready", "unavailable", "refused"])
@pytest.mark.parametrize("invalidation", ["auth", "allowance"])
async def test_account_change_while_a_probe_awaits_publishes_only_the_new_account(
  monkeypatch, tmp_path, invalidation, retry,
):
  """An invalidation landing while a probe awaits the provider wins: neither
  that probe's answer nor the previous account's reading is served, cached,
  or left on disk for a restart to restore, even when the retry fails."""
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  data_dir = str(tmp_path)
  key = provider_usage._cache_key("codex", data_dir)
  path = provider_usage._last_reading_path(data_dir, "codex")
  previous = {**WEEKLY_READY, "credit_balance": "previous"}
  started = asyncio.Event()
  finish_previous = asyncio.Event()
  probes = 0

  async def snapshot(_provider_id, _data_dir):
    nonlocal probes
    probes += 1
    if probes == 1:
      return previous
    if probes == 2:
      started.set()
      await finish_previous.wait()
      return previous
    if retry == "refused":
      raise provider_usage.ProviderUsageRefused("codex", None)
    if retry == "unavailable":
      return provider_usage._unavailable()
    return {**WEEKLY_READY, "credit_balance": "current"}

  monkeypatch.setattr(provider_usage, "_provider_snapshot", snapshot)
  await provider_usage.read_provider_usage("codex", data_dir)
  assert path.exists()
  # Past the fresh hold but inside the stale bound, so the previous reading
  # would otherwise be a servable fallback for a failed probe.
  provider_usage._provider_usage_cache[key].next_check_at = 0
  invalidate = (
    provider_usage.forget_provider_usage if invalidation == "auth"
    else provider_usage.provider_allowance_changed
  )

  read = asyncio.create_task(provider_usage.read_provider_usage("codex", data_dir))
  await started.wait()
  invalidate("codex", data_dir)
  assert key not in provider_usage._provider_usage_cache
  assert not path.exists()
  finish_previous.set()
  result = await read

  assert probes == 3
  cached = provider_usage._provider_usage_cache[key]
  if retry == "ready":
    assert result["credit_balance"] == "current"
    assert cached.snapshot["credit_balance"] == "current"
    assert json.loads(path.read_text())["snapshot"]["credit_balance"] == "current"
  else:
    assert result["state"] == "unavailable"
    assert result["stale"] is False
    assert cached.snapshot["state"] == "unavailable"
    assert cached.consecutive_refusals == (1 if retry == "refused" else 0)
    assert not path.exists()
  provider_usage._provider_usage_cache.clear()  # the restart
  restored = provider_usage._restored_reading("codex", data_dir)
  if retry == "ready":
    assert restored.snapshot["credit_balance"] == "current"
  else:
    assert restored is None


@pytest.mark.asyncio
async def test_reads_queued_behind_a_refused_probe_share_its_backoff(
  monkeypatch, tmp_path,
):
  """Parallel chats waiting on one refused probe serve its held answer: one
  refusal stays one provider request until the provider's Retry-After ends."""
  from app import provider_usage

  provider_usage._provider_usage_cache.clear()
  provider_usage._provider_usage_locks.clear()
  data_dir = str(tmp_path)
  key = provider_usage._cache_key("codex", data_dir)
  started = asyncio.Event()
  release = asyncio.Event()
  probes = 0

  async def snapshot(_provider_id, _data_dir):
    nonlocal probes
    probes += 1
    if probes == 1:
      return WEEKLY_READY
    started.set()
    await release.wait()
    raise provider_usage.ProviderUsageRefused("codex", 120)

  monkeypatch.setattr(provider_usage, "_provider_snapshot", snapshot)
  ready = await provider_usage.read_provider_usage("codex", data_dir)
  provider_usage._provider_usage_cache[key].next_check_at = 0

  first = asyncio.create_task(provider_usage.read_provider_usage("codex", data_dir))
  await started.wait()
  queued = [
    asyncio.create_task(provider_usage.read_provider_usage("codex", data_dir))
    for _ in range(3)
  ]
  await asyncio.sleep(0)
  assert not any(task.done() for task in queued)
  release.set()
  results = await asyncio.gather(first, *queued)

  assert probes == 2
  assert results == [{**ready, "stale": True}] * 4
  cached = provider_usage._provider_usage_cache[key]
  assert cached.consecutive_refusals == 1
  assert cached.next_check_at >= provider_usage.time.monotonic() + 100
  assert await provider_usage.read_provider_usage("codex", data_dir) == {
    **ready, "stale": True,
  }
  assert probes == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["ready", "unavailable", "refused", "disconnected"])
@pytest.mark.parametrize("invalidation", ["auth", "allowance"])
@pytest.mark.parametrize("failure", ["unavailable", "refused"])
async def test_account_change_while_a_probe_fails_never_serves_the_previous_account(
  monkeypatch, tmp_path, failure, invalidation, retry,
):
  """The awaited probe fails instead of answering: its captured fallback
  still belongs to the previous account, so the retry's outcome is served
  and the previous reading is neither returned nor left on disk."""
  from app import provider_usage

  monkeypatch.setattr(provider_usage, "_provider_usage_cache", {})
  monkeypatch.setattr(provider_usage, "_provider_usage_locks", {})
  monkeypatch.setattr(provider_usage, "_provider_usage_generation", {})
  monkeypatch.setattr(provider_usage, "_configured_plan_label", lambda *_a: "Plan")
  data_dir = str(tmp_path)
  key = provider_usage._cache_key("codex", data_dir)
  path = provider_usage._last_reading_path(data_dir, "codex")
  previous = {**WEEKLY_READY, "credit_balance": "previous"}
  started = asyncio.Event()
  release = asyncio.Event()
  probes = 0

  async def snapshot(_provider_id, _data_dir):
    nonlocal probes
    probes += 1
    if probes == 1:
      return previous
    if probes == 2:
      started.set()
      await release.wait()
      state = failure
    else:
      state = retry
    if state == "refused":
      raise provider_usage.ProviderUsageRefused("codex", None)
    if state == "ready":
      return {**WEEKLY_READY, "credit_balance": "current"}
    return {"state": state, "windows": [], "credit_balance": None}

  monkeypatch.setattr(provider_usage, "_provider_snapshot", snapshot)
  await provider_usage.read_provider_usage("codex", data_dir)
  provider_usage._provider_usage_cache[key].next_check_at = 0
  invalidate = (
    provider_usage.forget_provider_usage if invalidation == "auth"
    else provider_usage.provider_allowance_changed
  )

  read = asyncio.create_task(provider_usage.read_provider_usage("codex", data_dir))
  await started.wait()
  invalidate("codex", data_dir)
  release.set()
  result = await read

  assert probes == 3
  assert result.get("credit_balance") != "previous"
  if retry == "ready":
    assert result["credit_balance"] == "current"
    assert json.loads(path.read_text())["snapshot"]["credit_balance"] == "current"
  else:
    assert result["state"] != "ready"
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unavailable", "refused"])
async def test_a_disconnect_and_a_later_failing_probe_cannot_revive_the_old_reading(
  monkeypatch, tmp_path, failure,
):
  """A probe queued behind a disconnecting probe waits for it, then fails
  without falling back to the reading the disconnect cleared."""
  from app import provider_usage

  monkeypatch.setattr(provider_usage, "_provider_usage_cache", {})
  monkeypatch.setattr(provider_usage, "_provider_usage_locks", {})
  monkeypatch.setattr(provider_usage, "_provider_usage_generation", {})
  monkeypatch.setattr(provider_usage, "_configured_plan_label", lambda *_a: "Plan")
  data_dir = str(tmp_path)
  started = asyncio.Event()
  release = asyncio.Event()
  probes = 0

  async def snapshot(_provider_id, _data_dir):
    nonlocal probes
    probes += 1
    if probes == 1:
      return WEEKLY_READY
    if probes == 2:
      started.set()
      await release.wait()
      return {"state": "disconnected", "windows": [], "credit_balance": None}
    if failure == "refused":
      raise provider_usage.ProviderUsageRefused("codex", None)
    return provider_usage._unavailable()

  monkeypatch.setattr(provider_usage, "_provider_snapshot", snapshot)
  await provider_usage.read_provider_usage("codex", data_dir)
  provider_usage._provider_usage_cache[
    provider_usage._cache_key("codex", data_dir)
  ].next_check_at = 0

  disconnecting = asyncio.create_task(provider_usage.read_provider_usage("codex", data_dir))
  await started.wait()
  failing = asyncio.create_task(provider_usage.read_provider_usage("codex", data_dir))
  await asyncio.sleep(0)
  assert probes == 2 and not failing.done()
  release.set()

  assert (await disconnecting)["state"] == "disconnected"
  assert (await failing)["state"] == "unavailable"
  assert not provider_usage._last_reading_path(data_dir, "codex").exists()


@pytest.mark.parametrize("change, expected", [
  ({}, True), ({"credit_spendable": False}, False), ({"stale": True}, False),
])
def test_a_spendable_credit_balance_is_an_allowance(change, expected):
  from app import provider_usage

  snapshot = provider_usage.normalize_mobius_usage({
    "balance": {"available_units": 0, "spendable_units": 5_000_000},
    "credits": {
      "usd_per_credit": "0.869565", "bought_micro": 5_750_000,
      "model_only_micro": 0, "owed_micro": 0,
    },
  })
  assert provider_usage.usage_confirms_allowance({**snapshot, **change}, "evolve") is expected


@pytest.mark.parametrize(("window_id", "model", "expected"), [
  ("seven_day", "claude-opus-5-5", False),
  ("extra_usage", "claude-opus-5-5", True),
  ("seven_day_oauth_apps", "claude-opus-5-5", True),
  ("seven_day_sonnet", "claude-opus-5-5", True),
  ("seven_day_opus", "claude-opus-5-5", False),
  ("seven_day_opus", None, False),
  ("a_new_window", "claude-opus-5-5", False),
])
def test_only_windows_that_limit_the_model_block_an_allowance(
  window_id, model, expected,
):
  from app import provider_usage

  snapshot = provider_usage.normalize_claude_usage({
    "five_hour": {"utilization": 6},
    window_id: {"utilization": 100},
  })
  assert provider_usage.usage_confirms_allowance(snapshot, model) is expected
