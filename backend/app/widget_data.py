"""Live data for home-screen widgets: the sources a widget spec may name.

A widget's script never reaches the network (widgets/runtime.js). A spec that
needs live numbers names one source here (``"data": {"source", "params"}``);
the phone or the chat preview fetches that source's value for the saved widget
(``GET /api/widgets/<id>/data``, or a phone with the widget's data key:
``GET /api/widget-data/<id>``) at each refresh and hands it to the script as
``ctx.data``. The server decides what data exists, so a widget can show only
what a source here chooses to compute for the owner.

A source is a name, a plain-language description, its parameters, and a
function returning JSON of at most ``LIMITS.dataBytes`` (16 KB). Adding one is
adding an entry to ``SOURCES``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app import models
from app.cron_tz import valid_timezone

MAX_DATA_BYTES = 16384


class DataSourceError(ValueError):
  """A source or its parameters can't be used; the message says why, for the owner's agent."""


@dataclass(frozen=True)
class Param:
  kind: type  # int, str or bool
  description: str
  default: Any = None
  minimum: int | None = None
  maximum: int | None = None
  max_length: int = 100

  def read(self, name: str, raw: Any) -> Any:
    if raw is None:
      return self.default
    if self.kind is bool:
      if isinstance(raw, bool):
        return raw
      if str(raw).lower() in ("true", "1"):
        return True
      if str(raw).lower() in ("false", "0"):
        return False
      raise DataSourceError(f"{name} is true or false.")
    if self.kind is int:
      try:
        value = int(raw) if not isinstance(raw, bool) and float(raw) == int(float(raw)) else None
      except (TypeError, ValueError, OverflowError):  # inf, 1e400
        value = None
      if value is None:
        raise DataSourceError(f"{name} is a whole number.")
      if (self.minimum is not None and value < self.minimum) or (self.maximum is not None and value > self.maximum):
        raise DataSourceError(f"{name} is from {self.minimum} to {self.maximum}.")
      return value
    value = str(raw)
    if len(value) > self.max_length:
      raise DataSourceError(f"{name} is at most {self.max_length} characters.")
    return value


@dataclass(frozen=True)
class DataSource:
  name: str
  description: str
  compute: Callable[[Session, models.Owner, dict[str, Any], datetime], Any]
  params: dict[str, Param] = field(default_factory=dict)

  def describe(self) -> dict[str, Any]:
    return {
      "name": self.name,
      "description": self.description,
      "params": {name: {"type": p.kind.__name__, "description": p.description, "default": p.default}
                 for name, p in self.params.items()},
    }

  def read_params(self, raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is not None and not isinstance(raw, dict):
      raise DataSourceError(f"{self.name}'s params are an object of names and values.")
    raw = raw or {}
    unknown = sorted(set(raw) - set(self.params))
    if unknown:
      raise DataSourceError(f"{self.name} has no parameter {', '.join(unknown)}; it takes {', '.join(self.params) or 'none'}.")
    return {name: p.read(name, raw.get(name)) for name, p in self.params.items()}


def owner_zone(owner: models.Owner) -> ZoneInfo:
  """The owner's reported time zone, else UTC."""
  zone = owner.timezone if owner.timezone and valid_timezone(owner.timezone) else "UTC"
  return ZoneInfo(zone)


# ----------------------------------------------------------------- agent-usage

_TOKEN_KEYS = {
  "input_tokens": "inputTokens",
  "output_tokens": "outputTokens",
  "cache_read_input_tokens": "cacheReadTokens",
  "cache_creation_input_tokens": "cacheWriteTokens",
  "total_tokens": "tokens",
}


def _agent_usage(db: Session, owner: models.Owner, params: dict[str, Any], now: datetime) -> dict[str, Any]:
  """Agent turns, tokens and cost per day in the owner's zone, oldest day first.

  Counts every chat run Möbius recorded (helpers and background chats too), as
  each provider reported it. Cost is the provider's own estimate and is
  missing for providers that report none.
  """
  zone = owner_zone(owner)
  days = params["days"]
  today = now.astimezone(zone).date()
  first = today - timedelta(days=days - 1)
  start_utc = datetime.combine(first, datetime.min.time(), zone).astimezone(timezone.utc).replace(tzinfo=None)

  columns = [models.ChatRun.started_at, models.ChatRun.root_run_id, models.ChatRun.id, models.ChatRun.cost_usd]
  columns += [getattr(models.ChatRun, name) for name in _TOKEN_KEYS]
  query = db.query(*columns).filter(models.ChatRun.started_at >= start_utc)
  if params["provider"]:
    query = query.filter(models.ChatRun.provider == params["provider"])

  def empty(day):
    return {"date": day.isoformat(), "weekday": day.strftime("%a"), "turns": 0,
            **{key: 0 for key in _TOKEN_KEYS.values()}, "costUsd": 0.0}

  buckets = {first + timedelta(days=i): empty(first + timedelta(days=i)) for i in range(days)}
  turns: dict[Any, set] = {day: set() for day in buckets}
  for row in query.all():
    started = row.started_at.replace(tzinfo=timezone.utc).astimezone(zone).date()
    bucket = buckets.get(started)
    if bucket is None:
      continue
    turns[started].add(row.root_run_id or row.id)
    for name, key in _TOKEN_KEYS.items():
      bucket[key] += int(getattr(row, name) or 0)
    bucket["costUsd"] += float(row.cost_usd or 0)

  ordered = []
  for day in sorted(buckets):
    bucket = buckets[day]
    bucket["turns"] = len(turns[day])
    bucket["costUsd"] = round(bucket["costUsd"], 2)
    ordered.append(bucket)
  totals = {key: sum(d[key] for d in ordered) for key in ["turns", *_TOKEN_KEYS.values()]}
  totals["costUsd"] = round(sum(d["costUsd"] for d in ordered), 2)
  return {"provider": params["provider"] or None, "timezone": str(zone), "today": today.isoformat(),
          "days": ordered, "totals": totals}


SOURCES: dict[str, DataSource] = {
  source.name: source
  for source in (
    DataSource(
      name="agent-usage",
      description=("Agent turns, tokens and estimated cost per day in the owner's time zone, oldest first: "
                   "days[] of {date, weekday, turns, tokens, inputTokens, outputTokens, cacheReadTokens, "
                   "cacheWriteTokens, costUsd}, plus totals, today and timezone. Counts every run Möbius "
                   "recorded; cost is the provider's own estimate (API prices), not a bill."),
      compute=_agent_usage,
      params={
        "days": Param(int, "How many days, ending today.", default=7, minimum=1, maximum=31),
        "provider": Param(str, "Only this agent provider (claude, codex, mobius…); empty for all.", default="",
                          max_length=32),
      },
    ),
  )
}


def source_named(name: Any) -> DataSource:
  # Specs reach here before the runtime checks them, so the name may be anything.
  source = SOURCES.get(name) if isinstance(name, str) else None
  if source is None:
    raise DataSourceError(f"There is no widget data source {name!r}; there are {', '.join(sorted(SOURCES))}.")
  return source


def compute(db: Session, owner: models.Owner, name: str, raw_params: dict[str, Any] | None,
            now: datetime | None = None) -> dict[str, Any]:
  """``{data, at}``: the source's value now and when it was computed (epoch ms)."""
  source = source_named(name)
  params = source.read_params(raw_params)
  now = now or datetime.now(timezone.utc)
  data = source.compute(db, owner, params, now)
  size = len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
  if size > MAX_DATA_BYTES:
    raise DataSourceError(f"{name} produced {size} bytes; a widget's data is at most {MAX_DATA_BYTES}.")
  return {"data": data, "at": int(now.timestamp() * 1000)}
