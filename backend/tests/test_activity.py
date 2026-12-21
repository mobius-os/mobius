"""Activity log: emitter + debounce + rotation + retention + read endpoint."""

import json
import os
import time
import tracemalloc
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from test_app_fixtures import create_local_app

from app import activity
from app.config import get_settings


def _activity_path() -> Path:
  return Path(get_settings().data_dir) / "logs" / "activity.jsonl"


def _read_lines() -> list[dict]:
  path = _activity_path()
  if not path.exists():
    return []
  return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


# --- Emitter -----------------------------------------------------------


def test_log_event_writes_one_jsonl_line():
  activity.log_event("app_open", app_id=7, slug="news")
  lines = _read_lines()
  assert len(lines) == 1
  ev = lines[0]
  assert ev["ev"] == "app_open"
  assert ev["app_id"] == 7
  assert ev["slug"] == "news"
  assert "ts" in ev
  # Timestamp parseable + tz-aware.
  parsed = datetime.fromisoformat(ev["ts"])
  assert parsed.tzinfo is not None


def test_log_event_appends_multiple_lines_in_order():
  activity.log_event("app_open", app_id=1, slug="a")
  activity.log_event("app_install", app_id=1, slug="a", source="store")
  activity.log_event("storage_write", app_id=1, path="notes.json", size_delta=42)
  lines = _read_lines()
  assert [e["ev"] for e in lines] == ["app_open", "app_install", "storage_write"]


def test_log_event_ascii_escapes_a_lone_surrogate():
  assert activity.log_event("app_error", message="bad-\ud800-tail") is True
  assert _read_lines()[0]["message"] == "bad-\ud800-tail"


def test_log_event_repairs_an_interrupted_partial_tail():
  path = _activity_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  current = datetime.now(timezone.utc).isoformat()
  path.write_bytes(f'{{"ev":"old","ts":"{current}"}}\n{{"ev":'.encode())
  assert activity.log_event("app_open", app_id=2, slug="new") is True
  assert [event["ev"] for event in _read_lines()] == ["old", "app_open"]


def test_only_durable_batches_fsync(monkeypatch):
  calls = []
  monkeypatch.setattr(activity.os, "fsync", lambda fd: calls.append(fd))
  assert activity.log_event("app_open", app_id=1, slug="fast") is True
  assert calls == []
  assert activity.log_events(
    [("app_signal", {"app_id": 1, "id": "durable"})], durable=True,
  ) is True
  assert len(calls) == 1


def test_log_event_disabled_via_env(monkeypatch):
  monkeypatch.setenv("MOBIUS_ACTIVITY_LOG", "off")
  activity.log_event("app_open", app_id=99, slug="silent")
  assert _read_lines() == []


def test_log_event_swallows_oserror(monkeypatch):
  """A disk-full / permission error from the write must not propagate
  — log is sidecar telemetry, never load-bearing."""
  def _boom(*a, **kw):
    raise OSError("disk full")
  with patch.object(Path, "open", _boom):
    # No raise = pass.
    activity.log_event("app_open", app_id=1, slug="x")


def test_log_event_accepts_caller_ts():
  """If the caller passes ts=, the emitter doesn't clobber it. Lets
  an external emitter stamp the event before the API receives it."""
  custom = "2026-01-15T10:30:00+00:00"
  activity.log_event("cron_outcome", ts=custom, app_id=3,
                     job="fetch.sh", exit_code=0, duration_ms=1234)
  ev = _read_lines()[0]
  assert ev["ts"] == custom
  assert ev["exit_code"] == 0


# --- Debounce ----------------------------------------------------------


def test_storage_write_debounce_blocks_within_window():
  now = datetime.now(timezone.utc)
  assert activity.should_emit_storage_write(7, "notes.json", now=now) is True
  # Same key, 30s later — still inside the 60s window.
  later = now + timedelta(seconds=30)
  assert activity.should_emit_storage_write(7, "notes.json", now=later) is False


def test_storage_write_debounce_allows_after_window():
  now = datetime.now(timezone.utc)
  assert activity.should_emit_storage_write(8, "notes.json", now=now) is True
  later = now + timedelta(seconds=61)
  assert activity.should_emit_storage_write(8, "notes.json", now=later) is True


def test_storage_write_debounce_per_key():
  """(app_id, path) is the cache key — different paths or different
  apps must not suppress each other."""
  now = datetime.now(timezone.utc)
  assert activity.should_emit_storage_write(1, "a.json", now=now) is True
  assert activity.should_emit_storage_write(1, "b.json", now=now) is True
  assert activity.should_emit_storage_write(2, "a.json", now=now) is True
  # Same key suppressed though:
  assert activity.should_emit_storage_write(1, "a.json", now=now) is False


def test_storage_write_debounce_reclaims_expired_keys_under_churn():
  """Expired paths leave the cache instead of accumulating for process life."""
  start = datetime(2026, 7, 1, tzinfo=timezone.utc)
  for i in range(3):
    assert activity.should_emit_storage_write(1, f"{i}.json", now=start)
  assert activity.should_emit_storage_write(
    1, "hot.json", now=start + timedelta(seconds=30),
  )

  later = start + timedelta(seconds=61)
  assert not activity.should_emit_storage_write(1, "hot.json", now=later)
  assert list(activity._debounce) == [(1, "hot.json")]


def test_debounce_caches_preserve_every_key_inside_window():
  """Active keys remain debounced without an arbitrary working-set limit."""
  now = datetime(2026, 7, 1, tzinfo=timezone.utc)

  for path in ("a", "b", "c"):
    assert activity.should_emit_storage_write(1, path, now=now)
  for message in ("a", "b", "c"):
    assert activity.should_emit_app_error(1, message, now=now)

  assert len(activity._debounce) == 3
  assert len(activity._error_debounce) == 3
  for key in ("a", "b", "c"):
    assert activity.should_emit_storage_write(1, key, now=now) is False
    assert activity.should_emit_app_error(1, key, now=now) is False


def test_request_error_storm_appends_only_one_summary_per_window():
  # This test owns the minute-bucket boundary, not weekly log rotation. Keep
  # its simulated burst near the real write clock so the active file cannot
  # rotate merely because a fixed fixture date aged past ROTATION_DAYS.
  start = datetime.now(timezone.utc)
  for offset_ms in range(1000):
    activity.record_request_error(
      "GET", "/api/storage/apps/{app_id}/{path:path}", 404, 66,
      now=start + timedelta(milliseconds=offset_ms),
    )
  assert _read_lines() == []

  activity.record_request_error(
    "GET", "/api/storage/apps/{app_id}/{path:path}", 404, 66,
    now=start + timedelta(seconds=61),
  )
  assert _read_lines()[0]["count"] == 1000
  assert activity.flush_request_errors() == 1
  assert [event["count"] for event in _read_lines()] == [1000, 1]


def test_request_errors_aggregate_by_safe_route_template(client, auth):
  raw_path = "/api/storage/apps/66/private-token-shaped-name.json"
  for _ in range(3):
    response = client.get(
      raw_path, params={"token": "must-not-be-logged"}, headers=auth,
    )
    assert response.status_code == 404

  assert activity.flush_request_errors() == 1
  request_errors = [
    event for event in _read_lines() if event["ev"] == "request_error"
  ]
  assert len(request_errors) == 1
  event = request_errors[0]
  assert event["app_id"] == 66
  assert event["method"] == "GET"
  assert event["route"] == "/api/storage/apps/{app_id}/{path:path}"
  assert event["status"] == 404
  assert event["count"] == 3
  assert event["duration_ms"] >= 0
  serialized = json.dumps(event)
  assert "private-token-shaped-name" not in serialized
  assert "must-not-be-logged" not in serialized


# --- Rotation + retention ---------------------------------------------


def _force_mtime(path: Path, days_ago: int) -> None:
  """Backdate a file's mtime so the rotation check fires."""
  ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).timestamp()
  os.utime(path, (ts, ts))


def test_rotation_moves_old_file_aside():
  """Active file whose FIRST event is older than ROTATION_DAYS gets
  renamed to activity.YYYY-WW.jsonl; the next write lands in a fresh
  activity.jsonl. (Age is keyed to the first event's ts, not mtime —
  mtime is reset by every append and so never trips rotation.)"""
  old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(
    timespec="seconds"
  )
  activity.log_event("app_open", app_id=1, slug="old", ts=old_ts)
  active = _activity_path()
  assert active.exists()

  activity.log_event("app_open", app_id=2, slug="new")
  # After the rotation, the active file holds only the new event.
  fresh = _read_lines()
  assert len(fresh) == 1
  assert fresh[0]["slug"] == "new"
  # One rotated archive sits next to it.
  archives = list(active.parent.glob("activity.*.jsonl"))
  assert len(archives) == 1, f"got {archives}"
  archived = [json.loads(l) for l in archives[0].read_text().splitlines() if l.strip()]
  assert len(archived) == 1
  assert archived[0]["slug"] == "old"


def test_retention_sweeps_archives_older_than_90_days():
  """A rotated archive whose mtime is past RETENTION_DAYS is deleted
  the next time rotation fires."""
  active = _activity_path()
  active.parent.mkdir(parents=True, exist_ok=True)

  # Lay down a fake-old archive directly.
  stale = active.parent / "activity.2025-W01.jsonl"
  stale.write_text('{"ev":"app_open","ts":"2025-01-01T00:00:00+00:00","app_id":1}\n')
  _force_mtime(stale, days_ago=120)

  # Lay down the active file + backdate so rotation fires.
  active.write_text('{"ev":"app_open","ts":"2026-04-01T00:00:00+00:00","app_id":1}\n')
  _force_mtime(active, days_ago=10)

  # Next emit triggers rotation, which also sweeps.
  activity.log_event("app_open", app_id=99, slug="trigger")

  assert not stale.exists(), "stale archive should have been swept"


def test_rotation_does_not_clobber_existing_archive():
  """If an archive with the natural rotation name already exists
  (clock jumped, two rotations same ISO week), we suffix with a
  counter rather than overwrite history."""
  active = _activity_path()
  active.parent.mkdir(parents=True, exist_ok=True)

  active.write_text('{"ev":"app_open","ts":"2026-04-01T00:00:00+00:00","app_id":1}\n')
  _force_mtime(active, days_ago=10)

  # Pre-create the archive at the name rotation would pick. The suffix is
  # derived from the file's FIRST event ts (what rotation now keys on),
  # not mtime.
  expected_suffix = datetime.fromisoformat(
    "2026-04-01T00:00:00+00:00"
  ).strftime("%G-W%V")
  collision = active.parent / f"activity.{expected_suffix}.jsonl"
  collision.write_text('PRE-EXISTING\n')

  activity.log_event("app_open", app_id=99, slug="trigger")

  # Pre-existing archive untouched.
  assert collision.read_text() == "PRE-EXISTING\n"
  # A second archive with a numeric suffix appears.
  rotated = sorted(active.parent.glob("activity.*.jsonl"))
  assert len(rotated) >= 2


# --- Read iterator -----------------------------------------------------


def test_read_events_filters_by_window():
  base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
  activity.log_event("app_open", ts=base.isoformat(), app_id=1, slug="a")
  activity.log_event("app_open", ts=(base + timedelta(hours=2)).isoformat(),
                     app_id=2, slug="b")
  activity.log_event("app_open", ts=(base + timedelta(hours=4)).isoformat(),
                     app_id=3, slug="c")

  events = list(activity.read_events(
    since=base + timedelta(hours=1),
    until=base + timedelta(hours=3),
  ))
  assert [e["app_id"] for e in events] == [2]


def test_read_events_filters_by_app_id():
  base = datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc)
  activity.log_event("app_open", ts=base.isoformat(), app_id=1, slug="a")
  activity.log_event("app_open", ts=base.isoformat(), app_id=2, slug="b")

  events = list(activity.read_events(
    since=base - timedelta(minutes=1),
    until=base + timedelta(minutes=1),
    app_id=2,
  ))
  assert len(events) == 1
  assert events[0]["app_id"] == 2


# --- new event emits fire from their routes (#4 instrumentation) ----------


def test_create_chat_emits_chat_created(client, auth):
  """POST /api/chats records a chat_created event carrying the new chat id."""
  res = client.post("/api/chats", headers=auth, json={})
  assert res.status_code in (200, 201)
  chat_id = res.json()["id"]
  created = [e for e in _read_lines() if e["ev"] == "chat_created"]
  assert len(created) == 1
  assert created[0]["chat_id"] == chat_id


def test_delete_app_emits_app_uninstall(client, auth):
  """DELETE /api/apps/{id} records an app_uninstall event (the missing half
  of the install/uninstall pair the churn digest needs)."""
  app_id = create_local_app(client, auth, name="Churn Test")["id"]
  res = client.delete(f"/api/apps/{app_id}", headers=auth)
  assert res.status_code in (200, 204)
  uninstalls = [e for e in _read_lines() if e["ev"] == "app_uninstall"]
  assert len(uninstalls) == 1
  assert uninstalls[0]["app_id"] == app_id


def test_read_events_spans_rotated_archives():
  """Cross-week read: events that landed in an archive BEFORE the most
  recent rotation must still appear in a window that covers them.
  The reflection agent runs at 6am Monday with a 24h window; if Sunday's
  rotation already pushed Sunday-evening events into an archive, those
  would silently vanish from the read response."""
  active = _activity_path()
  active.parent.mkdir(parents=True, exist_ok=True)
  # Lay down an archive with an event from "last week".
  archive = active.parent / "activity.2026-W18.jsonl"
  archive.write_text(
    '{"ev":"app_open","ts":"2026-05-03T22:00:00+00:00","app_id":1,"slug":"a"}\n'
    '{"ev":"app_open","ts":"2026-05-03T23:30:00+00:00","app_id":2,"slug":"b"}\n'
  )
  # Active file: an event from "this week" (post-rotation).
  active.write_text(
    '{"ev":"app_open","ts":"2026-05-04T06:00:00+00:00","app_id":3,"slug":"c"}\n'
  )

  # Window covers both files: late Sunday into Monday morning.
  events = list(activity.read_events(
    since=datetime(2026, 5, 3, 21, 0, 0, tzinfo=timezone.utc),
    until=datetime(2026, 5, 4, 7, 0, 0, tzinfo=timezone.utc),
  ))
  ids = [e["app_id"] for e in events]
  assert ids == [1, 2, 3], f"got {ids}"


def test_read_events_keeps_snapshotted_active_inode_across_rotation(monkeypatch):
  """Rotation after source enumeration must not make the old active file vanish.

  This injects a write in the exact historical gap: the reader has opened its
  source snapshot, but has not consumed the active file yet. The write rotates
  that pathname and creates a new active file. The reader must still consume
  the already-open old inode.
  """
  old_ts = datetime.now(timezone.utc) - timedelta(days=8)
  activity.log_event(
    "app_open", ts=old_ts.isoformat(), app_id=1, slug="before-rotation",
  )
  original_snapshot = activity._event_source_snapshot

  @contextmanager
  def rotate_after_snapshot(active):
    with original_snapshot(active) as sources:
      activity.log_event("app_open", app_id=2, slug="rotation-trigger")
      yield sources

  monkeypatch.setattr(activity, "_event_source_snapshot", rotate_after_snapshot)
  events = list(activity.read_events(
    since=old_ts - timedelta(minutes=1),
    until=datetime.now(timezone.utc) + timedelta(minutes=1),
  ))
  assert [event["slug"] for event in events] == ["before-rotation"]


def test_read_events_archive_only_window():
  """A window that ends BEFORE the active file's earliest event must
  still return the matching archive events."""
  active = _activity_path()
  active.parent.mkdir(parents=True, exist_ok=True)
  archive = active.parent / "activity.2026-W18.jsonl"
  archive.write_text(
    '{"ev":"app_open","ts":"2026-05-03T22:00:00+00:00","app_id":1,"slug":"a"}\n'
  )
  active.write_text(
    '{"ev":"app_open","ts":"2026-05-04T06:00:00+00:00","app_id":99,"slug":"c"}\n'
  )
  # Window deliberately excludes the active file's event.
  events = list(activity.read_events(
    since=datetime(2026, 5, 3, 21, 0, 0, tzinfo=timezone.utc),
    until=datetime(2026, 5, 3, 23, 0, 0, tzinfo=timezone.utc),
  ))
  assert [e["app_id"] for e in events] == [1]


def test_read_events_archive_with_counter_suffix():
  """The counter-suffixed collision variant (activity.YYYY-W##.2.jsonl)
  is also picked up — rotation never silently drops it."""
  active = _activity_path()
  active.parent.mkdir(parents=True, exist_ok=True)
  (active.parent / "activity.2026-W18.jsonl").write_text(
    '{"ev":"app_open","ts":"2026-05-03T10:00:00+00:00","app_id":1,"slug":"a"}\n'
  )
  (active.parent / "activity.2026-W18.2.jsonl").write_text(
    '{"ev":"app_open","ts":"2026-05-03T11:00:00+00:00","app_id":2,"slug":"b"}\n'
  )
  events = list(activity.read_events(
    since=datetime(2026, 5, 3, 0, 0, 0, tzinfo=timezone.utc),
    until=datetime(2026, 5, 4, 0, 0, 0, tzinfo=timezone.utc),
  ))
  assert sorted(e["app_id"] for e in events) == [1, 2]


@pytest.mark.parametrize("damaged", [b"null", b"[]", b'{"value":"\xff"}'])
def test_activity_skips_damaged_records_before_and_after_rotation(damaged):
  path = _activity_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  now = datetime.now(timezone.utc)
  old = now - timedelta(days=activity.ROTATION_DAYS + 1)
  event = {"ev": "app_open", "ts": old.isoformat(), "slug": "old"}
  path.write_bytes(damaged + b"\n" + json.dumps(event).encode() + b"\n")

  assert activity.log_event("app_open", slug="new")
  assert [line["slug"] for line in _read_lines()] == ["new"]
  events = activity.read_events(old, datetime.now(timezone.utc))
  assert [line["slug"] for line in events] == ["old", "new"]


@pytest.mark.parametrize("damaged", [b"true", b"\xff"])
def test_activity_read_keeps_events_on_both_sides_of_damage(damaged):
  path = _activity_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  now = datetime.now(timezone.utc)
  event = json.dumps({"ev": "app_open", "ts": now.isoformat()}).encode()
  path.write_bytes(b"\n".join([event, damaged, event]) + b"\n")
  assert len(list(activity.read_events(now, now))) == 2


@pytest.mark.parametrize("ending", [b"\r", b"\r\n", b"\n"])
def test_activity_read_keeps_record_boundaries_for_every_line_ending(ending):
  path = _activity_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  now = datetime.now(timezone.utc)
  events = [
    json.dumps({"ev": "app_open", "ts": now.isoformat(), "slug": slug}).encode()
    for slug in ("a", "b")
  ]
  path.write_bytes(events[0] + ending + b"\xff" + ending + events[1] + b"\n")
  assert [e["slug"] for e in activity.read_events(now, now)] == ["a", "b"]


def test_activity_append_rotates_old_cr_only_file_without_losing_it():
  path = _activity_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  old = datetime.now(timezone.utc) - timedelta(days=activity.ROTATION_DAYS + 1)
  records = [
    json.dumps({"ev": "app_open", "ts": old.isoformat(), "slug": slug})
    for slug in ("a", "b")
  ]
  path.write_bytes("".join(r + "\r" for r in records).encode())

  assert activity.log_event("app_open", slug="new")
  assert [line["slug"] for line in _read_lines()] == ["new"]
  events = activity.read_events(old, datetime.now(timezone.utc))
  assert [e["slug"] for e in events] == ["a", "b", "new"]


def test_activity_append_keeps_recent_cr_terminated_records():
  path = _activity_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  now = datetime.now(timezone.utc)
  record = json.dumps({"ev": "app_open", "ts": now.isoformat(), "slug": "a"})
  path.write_bytes(record.encode() + b"\r" + b'{"ev":"app_op')

  assert activity.log_event("app_open", slug="new")
  assert path.read_bytes().startswith(record.encode() + b"\r{")
  since = now - timedelta(minutes=1)
  events = activity.read_events(since, datetime.now(timezone.utc))
  assert [e["slug"] for e in events] == ["a", "new"]


def test_activity_start_lookup_streams_a_long_cr_only_file():
  # Every append reads the start ts under the write lock; with no LF in the
  # file, it must still stop at the first record instead of the whole file.
  path = _activity_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  now = datetime.now(timezone.utc)
  record = json.dumps({"ev": "app_open", "ts": now.isoformat(), "slug": "a" * 200})
  path.write_bytes((record + "\r").encode() * 20_000)
  assert path.stat().st_size > 4 * 1024 * 1024

  tracemalloc.start()
  try:
    assert activity._active_file_started(path) == now
    _, peak = tracemalloc.get_traced_memory()
  finally:
    tracemalloc.stop()
  assert peak < 1024 * 1024


def test_read_events_skips_malformed_lines():
  """A corrupt JSON line in the middle must not block the rest from
  yielding."""
  path = _activity_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  with path.open("a", encoding="utf-8") as f:
    f.write('{"ev":"app_open","ts":"2026-01-01T00:00:00+00:00","app_id":1}\n')
    f.write('this is not json\n')
    f.write('{"ev":"app_open","ts":"2026-01-02T00:00:00+00:00","app_id":2}\n')
  events = list(activity.read_events(
    since=datetime(2025, 1, 1, tzinfo=timezone.utc),
    until=datetime(2027, 1, 1, tzinfo=timezone.utc),
  ))
  assert [e["app_id"] for e in events] == [1, 2]


# --- Skill observability: log_skill_load + most_used_skills -----------


def test_log_skill_load_writes_skill_loaded_line():
  activity.log_skill_load("chat-1", "humanizer")
  lines = _read_lines()
  assert len(lines) == 1
  assert lines[0]["ev"] == "skill_loaded"
  assert lines[0]["chat_id"] == "chat-1"
  assert lines[0]["skill"] == "humanizer"
  assert "ts" in lines[0]


def test_log_skill_load_drops_blank_skill():
  """A blank/whitespace skill name carries no signal — dropped."""
  activity.log_skill_load("chat-1", "")
  activity.log_skill_load("chat-1", "   ")
  assert _read_lines() == []


def test_most_used_skills_counts_and_ranks():
  base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
  for skill in ["humanizer", "humanizer", "verify", "humanizer", "verify"]:
    activity.log_skill_load(
      "chat-1", skill, ts=base.isoformat(),
    )
  ranked = activity.most_used_skills(
    since=base - timedelta(hours=1),
    until=base + timedelta(hours=1),
  )
  assert ranked == [
    {"skill": "humanizer", "count": 3},
    {"skill": "verify", "count": 2},
  ]


def test_most_used_skills_respects_window():
  base = datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc)
  activity.log_skill_load("c", "old", ts=base.isoformat())
  activity.log_skill_load(
    "c", "new", ts=(base + timedelta(hours=5)).isoformat(),
  )
  ranked = activity.most_used_skills(
    since=base + timedelta(hours=1),
    until=base + timedelta(hours=6),
  )
  assert ranked == [{"skill": "new", "count": 1}]


def test_most_used_skills_empty_window_returns_empty_list():
  now = datetime.now(timezone.utc)
  assert activity.most_used_skills(
    since=now - timedelta(hours=1), until=now,
  ) == []


# --- Read endpoint -----------------------------------------------------


def test_read_endpoint_streams_jsonl(client, auth):
  """GET /api/admin/activity returns one event per line as ndjson."""
  base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
  activity.log_event("app_open", ts=base.isoformat(), app_id=1, slug="a")
  activity.log_event("app_install", ts=base.isoformat(),
                     app_id=1, slug="a", source="store")

  r = client.get(
    "/api/admin/activity",
    params={"since": base.isoformat()},
    headers=auth,
  )
  assert r.status_code == 200, r.text
  assert r.headers["content-type"].startswith("application/x-ndjson")
  lines = [json.loads(l) for l in r.text.splitlines() if l.strip()]
  assert len(lines) == 2
  assert {l["ev"] for l in lines} == {"app_open", "app_install"}


def test_read_endpoint_requires_since(client, auth):
  r = client.get("/api/admin/activity", headers=auth)
  assert r.status_code == 422  # FastAPI's required-query-param shape


def test_read_endpoint_rejects_app_token(client, owner_token):
  """App-scoped JWTs cannot read the cross-app activity feed. The
  service-token is a full owner JWT, which DOES pass."""
  owner_headers = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, owner_headers, name="Activity fixture")["id"]
  minted = client.post("/api/auth/app-token", json={"app_id": app_id}, headers=owner_headers)
  assert minted.status_code == 200, minted.text
  app_jwt = minted.json()["token"]
  r = client.get(
    "/api/admin/activity",
    params={"since": datetime.now(timezone.utc).isoformat()},
    headers={"Authorization": f"Bearer {app_jwt}"},
  )
  assert r.status_code == 403


def test_read_endpoint_rejects_no_auth(client):
  r = client.get(
    "/api/admin/activity",
    params={"since": datetime.now(timezone.utc).isoformat()},
  )
  assert r.status_code == 401


def test_read_endpoint_filters_by_app_id(client, auth):
  base = datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc)
  activity.log_event("app_open", ts=base.isoformat(), app_id=1, slug="a")
  activity.log_event("app_open", ts=base.isoformat(), app_id=2, slug="b")
  r = client.get(
    "/api/admin/activity",
    params={"since": base.isoformat(), "app_id": 2},
    headers=auth,
  )
  assert r.status_code == 200
  lines = [json.loads(l) for l in r.text.splitlines() if l.strip()]
  assert [l["app_id"] for l in lines] == [2]


def test_read_endpoint_invalid_window_400(client, auth):
  """until < since is a 400 rather than a confused empty stream."""
  now = datetime.now(timezone.utc)
  earlier = (now - timedelta(hours=1)).isoformat()
  r = client.get(
    "/api/admin/activity",
    params={"since": now.isoformat(), "until": earlier},
    headers=auth,
  )
  assert r.status_code == 400


# --- Emit endpoint -----------------------------------------------------


def test_emit_endpoint_appends_event(client, auth):
  r = client.post(
    "/api/admin/activity/emit",
    json={"ev": "cron_outcome", "app_id": 7, "job": "fetch.sh",
          "exit_code": 0, "duration_ms": 1500},
    headers=auth,
  )
  assert r.status_code == 204, r.text
  lines = _read_lines()
  assert len(lines) == 1
  assert lines[0]["ev"] == "cron_outcome"
  assert lines[0]["exit_code"] == 0
  assert lines[0]["duration_ms"] == 1500


def test_emit_endpoint_accepts_skill_loaded(client, auth):
  """skill_loaded is a known event the emit endpoint accepts."""
  r = client.post(
    "/api/admin/activity/emit",
    json={"ev": "skill_loaded", "chat_id": "c1", "skill": "humanizer"},
    headers=auth,
  )
  assert r.status_code == 204, r.text
  lines = _read_lines()
  assert lines[0]["ev"] == "skill_loaded"
  assert lines[0]["skill"] == "humanizer"


def test_skills_endpoint_returns_ranked_most_used(client, auth):
  """GET /api/admin/activity/skills aggregates skill_loaded events."""
  base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
  for skill in ["humanizer", "verify", "humanizer"]:
    activity.log_skill_load("c1", skill, ts=base.isoformat())
  r = client.get(
    "/api/admin/activity/skills",
    params={"since": base.isoformat()},
    headers=auth,
  )
  assert r.status_code == 200, r.text
  assert r.json() == {
    "skills": [
      {"skill": "humanizer", "count": 2},
      {"skill": "verify", "count": 1},
    ]
  }


def test_skills_endpoint_requires_auth(client):
  r = client.get(
    "/api/admin/activity/skills",
    params={"since": datetime.now(timezone.utc).isoformat()},
  )
  assert r.status_code == 401


def test_emit_endpoint_rejects_unknown_event(client, auth):
  r = client.post(
    "/api/admin/activity/emit",
    json={"ev": "made_up", "app_id": 1},
    headers=auth,
  )
  assert r.status_code == 400


def test_emit_endpoint_requires_auth(client):
  r = client.post(
    "/api/admin/activity/emit",
    json={"ev": "app_open", "app_id": 1, "slug": "x"},
  )
  assert r.status_code == 401


# --- Wiring: app_open via /api/apps/{id}/frame -------------------------


def _make_app(client, auth):
  return create_local_app(client, auth, name="wiretest")["id"]


def test_frame_fetch_emits_app_open(client, auth):
  app_id = _make_app(client, auth)
  r = client.get(f"/api/apps/{app_id}/frame")
  assert r.status_code == 200, r.text

  lines = _read_lines()
  opens = [l for l in lines if l["ev"] == "app_open"]
  assert len(opens) == 1
  assert opens[0]["app_id"] == app_id
  assert opens[0]["slug"] == "wiretest"


def test_frame_304_does_not_emit_app_open(client, auth):
  """If-None-Match returns 304 — no event. Otherwise every cache
  revalidation would double-count opens."""
  app_id = _make_app(client, auth)
  # Prime: first request returns ETag and emits.
  r1 = client.get(f"/api/apps/{app_id}/frame")
  assert r1.status_code == 200
  etag = r1.headers["etag"]
  # Reset log so the 304 assertion is unambiguous.
  _activity_path().unlink()

  r2 = client.get(
    f"/api/apps/{app_id}/frame",
    headers={"If-None-Match": etag},
  )
  assert r2.status_code == 304
  assert _read_lines() == []


# --- Wiring: app_install via /api/apps/install -------------------------


def test_install_endpoint_emits_app_install(client, auth, monkeypatch):
  """A successful install emits one app_install event with source=store."""
  # The install route relies on httpx + the cron scaffold. Use the
  # same mocking shape test_apps_install.py uses to drive a happy
  # path through the pipeline.
  from pathlib import Path
  from unittest.mock import patch, MagicMock
  import io
  from PIL import Image

  monkeypatch.setattr(
    "app.install.CRON_SCAFFOLD", Path("/nonexistent/scaffold.sh"),
  )

  def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (139, 108, 247)).save(buf, format="PNG")
    return buf.getvalue()

  class _Ctx:
    def __init__(self, status, body):
      self.status_code = status
      self._body = body
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    async def aiter_bytes(self):
      yield self._body
    @property
    def headers(self): return {}

  class _Client:
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    def stream(self, method, url, **kwargs):
      manifest = {
        "id": "tinytest", "name": "Tiny", "version": "1.0.0",
        "description": "test", "entry": "index.jsx", "icon": "icon.png",
      }
      if url.endswith("mobius.json"):
        return _Ctx(200, json.dumps(manifest).encode())
      if url.endswith("index.jsx"):
        return _Ctx(200, b"export default function A() { return <div/> }")
      if url.endswith("icon.png"):
        return _Ctx(200, _png())
      return _Ctx(404, b"")

  with patch("app.install._validate_url_safe",
             lambda u: (u, urlparse(u).netloc, urlparse(u).hostname)), \
       patch("app.install.httpx.AsyncClient", lambda *a, **k: _Client()):
    r = client.post(
      "/api/apps/install", headers=auth,
      json={"manifest_url": "https://x.test/m/mobius.json"},
    )
  assert r.status_code == 201, r.text

  installs = [l for l in _read_lines() if l["ev"] == "app_install"]
  assert len(installs) == 1
  assert installs[0]["source"] == "store"
  assert installs[0]["app_id"] == r.json()["id"]
  assert installs[0]["slug"] == "tinytest"


@pytest.mark.asyncio
async def test_bootstrap_install_emits_with_source_bootstrap(db, monkeypatch):
  """ensure_bootstrap_apps_installed → install_from_manifest(source='bootstrap')
  → event records the right source."""
  from unittest.mock import patch
  from app.bootstrap import ensure_bootstrap_apps_installed
  from app import bootstrap, models

  monkeypatch.delenv("MOEBIUS_SKIP_BOOTSTRAP", raising=False)

  # Have the bootstrap call into the REAL install code path but with
  # the network mocked. Simpler: capture the kwargs and emit the event
  # ourselves to mirror what install_from_manifest does.
  captured = []

  async def _fake_install(
    db, manifest_url, manifest, raw_base, source="url", prepared=None,
  ):
    from app import app_git
    from app.install import InstallResult

    captured.append(source)
    fake = models.App(
      source_dir="/tmp/mobius-tests/store",
      id=42, name="Store", slug="store",
      manifest_url=manifest_url,
    )
    # Mimic install_from_manifest's log call so the assertion below
    # exercises the wiring contract (bootstrap → source='bootstrap').
    activity.log_event(
      "app_install", app_id=fake.id, slug=fake.slug, source=source,
    )
    return InstallResult(
      app=fake,
      mode="install",
      warnings=[],
      manifest={},
      conflict_paths=[],
      divergence="none",
      reconciliation=app_git.ReconciliationReceipt(),
    )

  expected_count = len(bootstrap._CORE_BOOTSTRAP_APPS)
  from unittest.mock import AsyncMock
  with patch("app.bootstrap.install_from_manifest", _fake_install), patch(
    "app.bootstrap.prepare_package", AsyncMock(return_value=None),
  ):
    await ensure_bootstrap_apps_installed(db)

  assert captured == ["bootstrap"] * expected_count
  installs = [l for l in _read_lines() if l["ev"] == "app_install"]
  assert len(installs) == expected_count
  assert all(event["source"] == "bootstrap" for event in installs)


# --- Wiring: storage_write via PUT + DELETE ----------------------------


def test_storage_put_emits_storage_write(client, auth):
  app_id = _make_app(client, auth)
  r = client.put(
    f"/api/storage/apps/{app_id}/notes.json",
    json={"hi": "there"},
    headers=auth,
  )
  assert r.status_code == 204

  writes = [l for l in _read_lines() if l["ev"] == "storage_write"]
  assert len(writes) == 1
  assert writes[0]["app_id"] == app_id
  assert writes[0]["path"] == "notes.json"
  # First write: size_delta is the full file size (>0).
  assert writes[0]["size_delta"] > 0


def test_storage_put_debounces_within_window(client, auth):
  """Two PUTs to the same (app_id, path) within 60s emit ONE event."""
  app_id = _make_app(client, auth)
  for _ in range(3):
    r = client.put(
      f"/api/storage/apps/{app_id}/notes.json",
      json={"v": 1},
      headers=auth,
    )
    assert r.status_code == 204
  writes = [l for l in _read_lines() if l["ev"] == "storage_write"]
  assert len(writes) == 1


def test_storage_delete_emits_storage_write_with_negative_delta(client, auth):
  app_id = _make_app(client, auth)
  # Seed a file first. Use a DIFFERENT path so debounce on the PUT
  # doesn't suppress the delete-side event.
  client.put(
    f"/api/storage/apps/{app_id}/seed.json",
    json={"x": 1}, headers=auth,
  )
  # Drop debounce so the DELETE on the same path actually emits.
  activity._reset_for_tests()

  r = client.delete(
    f"/api/storage/apps/{app_id}/seed.json", headers=auth,
  )
  assert r.status_code == 204
  writes = [l for l in _read_lines() if l["ev"] == "storage_write"
            and l["path"] == "seed.json"
            and l["size_delta"] < 0]
  assert len(writes) == 1


def test_shared_storage_put_emits_storage_write(client, auth):
  """Shared writes (theme.css, agent-experience.md, etc.) emit too —
  the reflection agent treats those as platform activity. app_id=0 +
  scope='shared' is the documented sentinel for platform-level events."""
  r = client.put(
    "/api/storage/shared/agent-experience.md",
    headers={**auth, "Content-Type": "text/plain"},
    content="seed content\n",
  )
  assert r.status_code == 204, r.text

  writes = [l for l in _read_lines() if l["ev"] == "storage_write"]
  assert len(writes) == 1
  assert writes[0]["app_id"] == 0
  assert writes[0]["scope"] == "shared"
  assert writes[0]["path"] == "agent-experience.md"
  assert writes[0]["size_delta"] > 0


def test_shared_storage_delete_emits_negative_delta(client, auth):
  """DELETE of a shared file emits with size_delta = -(prior size)."""
  client.put(
    "/api/storage/shared/scratch.txt",
    headers={**auth, "Content-Type": "text/plain"},
    content="bye\n",
  )
  activity._reset_for_tests()
  r = client.delete("/api/storage/shared/scratch.txt", headers=auth)
  assert r.status_code == 204
  writes = [l for l in _read_lines() if l["ev"] == "storage_write"
            and l.get("scope") == "shared"
            and l["size_delta"] < 0]
  assert len(writes) == 1


def test_shared_storage_put_debounces_within_window(client, auth):
  """Two PUTs to the same shared path within 60s emit ONE event —
  same rate-limit policy as per-app writes."""
  for _ in range(3):
    r = client.put(
      "/api/storage/shared/agent-experience.md",
      headers={**auth, "Content-Type": "text/plain"},
      content="v\n",
    )
    assert r.status_code == 204
  writes = [l for l in _read_lines() if l["ev"] == "storage_write"]
  assert len(writes) == 1
