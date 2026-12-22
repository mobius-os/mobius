"""One capacity-monitor tick: snapshot -> history -> forecast -> alert.

Factored out of ``runtime_supervisors`` so the sample/forecast/alert-suppression
decision is unit-testable without an event loop, a DB session, or push
delivery. A synchronous caller may provide ``notify`` directly. The async
supervisor persists the notification itself, then acknowledges that durable
row through ``record_alert_delivery``; a failed persistence attempt therefore
retries instead of being suppressed as though it succeeded.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from app.capacity import TIER_RANK, capacity_snapshot, set_latest_snapshot
from app.capacity_attribution import (
  TICK_MAX_AGE_SECONDS,
  domains_not_measured,
  measure_domains,
)
from app.capacity_history import (
  alert_body,
  alert_notification_id,
  alert_tiers,
  escalated_tiers,
  forecast as compute_forecast,
  load_alert_state,
  load_samples,
  record_sample,
  sample_from_snapshot,
  save_alert_state,
)


def _tick_domains(
  data_dir: str,
  snapshot: dict[str, Any],
  reader: Callable[[str | Path], dict[str, dict[str, Any]]] | None,
) -> dict[str, Any]:
  """Size the folders only while free space is at the notice tier or worse."""
  tier = snapshot.get("alert_tier")
  if tier is not None:
    return measure_domains(
      data_dir, tier=tier, max_age_seconds=TICK_MAX_AGE_SECONDS, reader=reader,
    )
  unreadable = snapshot.get("data_free_bytes") is None
  return domains_not_measured(
    data_dir,
    "free space could not be read" if unreadable
    else "free space is above the notice tier",
  )


def run_capacity_tick(
  data_dir: str,
  *,
  snapshot_fn: Callable[..., dict[str, Any]] = capacity_snapshot,
  domains_reader: Callable[[str | Path], dict[str, dict[str, Any]]] | None = None,
  notify: Callable[..., None] | None = None,
  day: str | None = None,
) -> dict[str, Any]:
  """Run one monitor tick and return what happened (for tests + logging).

  * takes a capacity snapshot, and sizes the folders only when the disk is at
    the notice tier or worse (``capacity_attribution``); the snapshot's
    ``domains_status`` says whether they were measured, reused or skipped,
  * appends a compact row to the bounded history ring,
  * computes the forecast over the retained window,
  * caches the enriched snapshot for the operator status route,
  * emits an alert via ``notify`` ONLY when a watched volume's tier escalates
    (storm-suppressed per volume: the data volume and a separate system disk),
  * records the new tier only after synchronous delivery succeeds; callers
    doing async delivery acknowledge it with :func:`record_alert_delivery`,
  * records recovery immediately so a later escalation is re-armed.

  ``notify`` is a callback ``(*, tier, notification_id, title, body, snapshot,
  forecast)`` — the loop supplies one that opens a DB session and calls
  ``push.notify_owner``; tests supply a fake.
  """
  snapshot = snapshot_fn(data_dir)
  record_sample(data_dir, sample_from_snapshot(snapshot))
  snapshot.update(_tick_domains(data_dir, snapshot, domains_reader))
  forecast_result = compute_forecast(load_samples(data_dir, limit=1000))
  snapshot["forecast"] = forecast_result
  set_latest_snapshot(snapshot)

  tier = snapshot.get("alert_tier")
  tiers = alert_tiers(snapshot)
  previous = load_alert_state(data_dir)
  # A failed reading is not a recovery. Carry the delivered baseline through
  # both silent ticks and acknowledgements for the other volume, without
  # inventing a reading in the snapshot or notification.
  root = (snapshot.get("mounts") or {}).get("host_root") or {}
  if tier is None and snapshot.get("data_free_bytes") is None:
    tiers["tier"] = previous.get("tier")
  if tiers["system_tier"] is None and root.get("free_bytes") is None:
    tiers["system_tier"] = previous.get("system_tier")
  previous_tier = previous.get("tier")
  escalated = escalated_tiers(tiers, previous)
  alerted = bool(escalated)
  notification_id = alert_notification_id(
    escalated.get("tier"), system_tier=escalated.get("system_tier"), day=day,
  ) if alerted else None
  body = alert_body(snapshot, forecast_result) if alerted else None
  delivered = False
  if alerted and notify is not None:
    try:
      notify(
        tier=max(escalated.values(), key=lambda value: TIER_RANK[value]),
        notification_id=notification_id,
        title="Storage capacity alert",
        body=body,
        snapshot=snapshot,
        forecast=forecast_result,
      )
      record_alert_delivery(data_dir, tiers)
      delivered = True
    except Exception:
      # Keep the prior tier baseline so this exact idempotent alert retries on
      # the next tick. Delivery failure must not break the monitor loop, but it
      # also must not masquerade as a delivered notification.
      pass

  # Recovery silently re-arms that volume. Escalation is recorded only by an
  # acknowledged delivery above (or by the async supervisor after its durable
  # row exists), so a recovered volume never hides another's pending alert.
  if not delivered:
    recovered = {
      key: value for key, value in tiers.items()
      if TIER_RANK.get(value or "none", 0) < TIER_RANK.get(previous.get(key) or "none", 0)
    }
    if recovered:
      save_alert_state(data_dir, {**previous, **recovered})

  return {
    "tier": tier,
    "tiers": tiers,
    "previous_tier": previous_tier,
    "alerted": alerted,
    "delivered": delivered,
    "notification_id": notification_id,
    "body": body,
    "forecast": forecast_result,
    "snapshot": snapshot,
  }


def record_alert_delivery(data_dir: str, tiers: dict[str, str | None]) -> None:
  """Acknowledge a durably persisted alert so later ticks may suppress it.

  Use the tick's returned ``tiers``, which retain the previous baseline
  for any volume that couldn't be read.
  """
  save_alert_state(data_dir, dict(tiers))
