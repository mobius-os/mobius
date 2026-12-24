"""Tests for multi-domain capacity attribution (#3) + forecast/alerting (#7)."""

from __future__ import annotations

import os

import pytest

from app import capacity, capacity_history
from app.resource_pressure import GIB, MIB


# --- capacity.py: alert ladder ----------------------------------------------


@pytest.mark.parametrize(
  "free,expected",
  [
    (10 * GIB, None),
    (8 * GIB, None),           # exactly at 8 GiB is not below the tier
    (8 * GIB - 1, "notice"),
    (6 * GIB, "notice"),
    (5 * GIB - 1, "warning"),
    (3 * GIB, "warning"),
    (2 * GIB - 1, "critical"),
    (500 * MIB, "critical"),
    (None, None),
  ],
)
def test_data_alert_tier(free, expected):
  assert capacity.data_alert_tier(free) == expected
  # A large volume keeps the absolute bands unchanged.
  assert capacity.data_alert_tier(free, 45 * GIB) == expected


@pytest.mark.parametrize(
  "free,expected",
  [
    (4 * GIB, None),
    (2 * GIB, "notice"),       # below 30% of 8 GiB
    (1 * GIB, "warning"),      # below 20%
    (500 * MIB, "critical"),   # below 10%, still above admission's 5% floor
  ],
)
def test_small_volume_alert_tiers_scale_so_running_out_still_alerts(free, expected):
  """Absolute 8/5/2 GiB bands put a small disk permanently inside a tier it had
  already announced, so filling it up raised no alert. Each band is capped by a
  share of the volume, and the critical alert precedes paused chats."""
  assert capacity.data_alert_tier(free, 8 * GIB) == expected
  ladder = capacity.data_alert_ladder(8 * GIB)
  assert ladder["critical"] > int(8 * GIB * 0.05)


def test_alert_body_names_the_pause_floor_in_plain_words():
  snap = {
    "data_free_bytes": 600 * 10**6,
    "data_total_bytes": 8 * 10**9,
    "mounts": {"data": {"critical_below_bytes": 410 * 10**6}},
  }
  body = capacity_history.alert_body(snap, None)
  assert body == (
    "Möbius has 600 MB of 8.0 GB storage left. Chats pause automatically "
    "below 410 MB. Ask Möbius in a chat to free up space, or grow the volume."
  )


def test_alert_sizes_use_the_decimal_units_their_labels_name():
  # A nominal 5 GB host volume after filesystem overhead. Binary math under a
  # "GB" label would read it as 4.4 GB, further from what the host shows.
  snap = {"data_free_bytes": 1_540_000_000, "data_total_bytes": 4_690_000_000}
  assert capacity_history.alert_body(snap, None).startswith(
    "Möbius has 1.5 GB of 4.7 GB storage left."
  )


# --- capacity.py: bounded, symlink-safe, size-only dir walk -----------------


def test_dir_size_counts_regular_files_only(tmp_path):
  (tmp_path / "a.bin").write_bytes(b"x" * 1000)
  sub = tmp_path / "sub"
  sub.mkdir()
  (sub / "b.bin").write_bytes(b"y" * 500)
  # A symlink must never be followed or counted as a file.
  try:
    os.symlink(tmp_path / "a.bin", tmp_path / "link")
  except OSError:
    pass
  result = capacity._dir_size(tmp_path)
  assert result["exists"] is True
  expected = (tmp_path / "a.bin").stat().st_blocks * 512
  expected += (sub / "b.bin").stat().st_blocks * 512
  assert result["bytes"] == expected
  assert result["truncated"] is False


def test_dir_size_missing_dir():
  result = capacity._dir_size(capacity.Path("/nonexistent/xyz"))
  assert result == {"exists": False, "bytes": 0, "entries": 0, "truncated": False}


def test_data_domains_sizes_cli_auth_without_leaking_names(tmp_path):
  codex = tmp_path / "cli-auth" / "codex"
  codex.mkdir(parents=True)
  (codex / "state_7.sqlite").write_bytes(b"z" * 4096)
  domains = capacity.data_domains(tmp_path)
  expected = (codex / "state_7.sqlite").stat().st_blocks * 512
  assert domains["provider_telemetry_codex"]["bytes"] >= expected
  # Only aggregate byte totals are exposed — never filenames/contents.
  assert set(domains["provider_telemetry_codex"]) == {
    "exists", "bytes", "entries", "truncated",
  }
  assert domains["provider_telemetry_claude"]["exists"] is False


def test_data_domains_includes_large_operational_trees(tmp_path):
  expected = {
    "browser_profiles": "agent-browser-profiles",
    "contributions": "contrib",
    "work": "work",
    "worktrees": "worktrees",
    "compiled": "compiled",
  }
  for index, directory in enumerate(expected.values(), start=1):
    path = tmp_path / directory
    path.mkdir()
    (path / "payload").write_bytes(b"x" * index)

  domains = capacity.data_domains(tmp_path)

  for domain, directory in expected.items():
    payload = tmp_path / directory / "payload"
    assert domains[domain]["bytes"] >= payload.stat().st_blocks * 512


def test_incomplete_du_totals_are_not_ranked(tmp_path, monkeypatch):
  class IncompleteDu:
    returncode = 1

    def communicate(self, timeout):
      return f"4096\t{tmp_path}\n", None

  monkeypatch.setattr(capacity.subprocess, "Popen", lambda *a, **kw: IncompleteDu())
  sizes = capacity._du_domain_sizes({"logs": tmp_path})
  assert sizes["logs"]["bytes"] == 4096
  assert "largest use" not in capacity_history.alert_body({"domains": sizes}, None)
  assert sizes["logs"]["truncated"]


def test_absent_domains_do_not_start_du_without_operands(tmp_path, monkeypatch):
  def unexpected(*args, **kwargs):
    pytest.fail("No roots to measure")

  monkeypatch.setattr(capacity.subprocess, "Popen", unexpected)
  sizes = capacity._du_domain_sizes({"logs": tmp_path / "absent"})
  assert not sizes["logs"]["truncated"]
  assert not sizes["logs"]["exists"]


def test_unreadable_subtree_is_not_a_complete_empty_total(tmp_path, monkeypatch):
  def fail(path):
    raise OSError("read failed")

  with monkeypatch.context() as patch:
    patch.setattr(os, "scandir", fail)
    result = capacity._dir_size(tmp_path)
  assert result["truncated"]


def test_unreadable_database_is_not_a_missing_sidecar(tmp_path, monkeypatch):
  db = tmp_path / "db"
  real_stat = type(db).stat

  def read(path, *args, **kwargs):
    if path == db:
      raise OSError("stat failed")
    return real_stat(path, *args, **kwargs)

  monkeypatch.setattr(type(db), "stat", read)
  assert capacity._files_size([db])["truncated"]
  assert not capacity._files_size([tmp_path / "db-wal"])["truncated"]


def test_du_domain_sizes_marks_only_unfinished_paths_truncated(
  tmp_path, monkeypatch,
):
  first = tmp_path / "first"
  second = tmp_path / "second"
  first.mkdir()
  second.mkdir()

  class TimedOutDu:
    def __init__(self, *_args, **_kwargs):
      self.killed = False
      self.returncode = None

    def communicate(self, timeout=None):
      if timeout is not None:
        raise capacity.subprocess.TimeoutExpired("du", timeout)
      return f"4096\t{first}\n", ""

    def kill(self):
      self.killed = True
      self.returncode = -9

  monkeypatch.setattr(capacity.subprocess, "Popen", TimedOutDu)

  result = capacity._du_domain_sizes({"first": first, "second": second})

  assert result["first"]["bytes"] == 4096
  assert result["first"]["truncated"] is False
  assert result["second"]["truncated"] is True
  assert result["second"]["timed_out"] is True


def test_du_failure_before_the_timeout_kill_is_not_a_complete_total(
  tmp_path, monkeypatch,
):
  # The budget expired, but du had already exited on its own read error.
  readable = tmp_path / "readable"
  denied = tmp_path / "denied"
  readable.mkdir()
  denied.mkdir()

  class FailedBeforeKill:
    returncode = None

    def __init__(self, *_args, **_kwargs):
      pass

    def communicate(self, timeout=None):
      if timeout is not None:
        raise capacity.subprocess.TimeoutExpired("du", timeout)
      self.returncode = 1
      return f"8192\t{readable}\n4096\t{denied}\n", ""

    def kill(self):
      pass  # the child has already exited

  monkeypatch.setattr(capacity.subprocess, "Popen", FailedBeforeKill)
  sizes = capacity._du_domain_sizes({"readable": readable, "denied": denied})
  assert sizes["readable"]["truncated"] and sizes["denied"]["truncated"]
  assert "largest use" not in capacity_history.alert_body({"domains": sizes}, None)


def test_du_error_report_before_a_timeout_kill_is_not_complete(
  tmp_path, monkeypatch,
):
  # du reported a read error, printed that root's subtotal, then was killed.
  first = tmp_path / "first"
  second = tmp_path / "second"
  first.mkdir()
  second.mkdir()

  class ErrorThenKilled:
    returncode = None

    def __init__(self, *_args, **_kwargs):
      pass

    def communicate(self, timeout=None):
      if timeout is not None:
        raise capacity.subprocess.TimeoutExpired("du", timeout)
      return f"4096\t{first}\n", "du: cannot read directory: Permission denied\n"

    def kill(self):
      self.returncode = -9

  monkeypatch.setattr(capacity.subprocess, "Popen", ErrorThenKilled)
  sizes = capacity._du_domain_sizes({"first": first, "second": second})
  assert sizes["first"]["truncated"] is True


def test_root_created_during_du_is_not_a_complete_zero(tmp_path, monkeypatch):
  logs = tmp_path / "logs"
  contributions = tmp_path / "contributions"
  logs.mkdir()

  class AppearsDuringScan:
    returncode = 0

    def __init__(self, argv, **_kwargs):
      assert str(contributions) not in argv

    def communicate(self, timeout=None):
      contributions.mkdir()  # staged tree moved in while du ran
      return f"1048576\t{logs}\n", ""

  monkeypatch.setattr(capacity.subprocess, "Popen", AppearsDuringScan)
  sizes = capacity._du_domain_sizes({"logs": logs, "contributions": contributions})
  assert sizes["logs"]["truncated"] is False
  assert sizes["contributions"]["truncated"] is True
  assert sizes["contributions"]["exists"] is True
  assert "largest use" not in capacity_history.alert_body({"domains": sizes}, None)


def test_root_still_absent_after_du_keeps_ranking(tmp_path, monkeypatch):
  logs = tmp_path / "logs"
  logs.mkdir()

  class Du:
    returncode = 0

    def __init__(self, *_args, **_kwargs):
      pass

    def communicate(self, timeout=None):
      return f"1048576\t{logs}\n", ""

  monkeypatch.setattr(capacity.subprocess, "Popen", Du)
  sizes = capacity._du_domain_sizes({"logs": logs, "contributions": tmp_path / "gone"})
  assert sizes["contributions"] == {
    "exists": False, "bytes": 0, "entries": None, "truncated": False,
  }
  assert "largest use is logs" in capacity_history.alert_body({"domains": sizes}, None)


def test_regular_file_at_a_domain_root_is_measured_and_ranked(tmp_path):
  (tmp_path / "work").write_bytes(b"w" * (2 * MIB))
  (tmp_path / "logs").mkdir()
  (tmp_path / "logs" / "payload").write_bytes(b"l" * MIB)
  sizes = capacity._du_domain_sizes(
    {"work": tmp_path / "work", "logs": tmp_path / "logs"},
  )
  assert sizes["work"]["exists"] is True
  assert sizes["work"]["truncated"] is False
  assert sizes["work"]["bytes"] >= 2 * MIB
  assert "largest use is work" in capacity_history.alert_body({"domains": sizes}, None)


def test_dir_size_measures_a_regular_file_root(tmp_path):
  root = tmp_path / "work"
  root.write_bytes(b"w" * 4096)
  assert capacity._dir_size(root) == {
    "exists": True, "bytes": root.stat().st_blocks * 512, "entries": 1,
    "truncated": False,
  }


def test_symlink_domain_root_stays_an_unfollowed_absent_zero(tmp_path, monkeypatch):
  target = tmp_path / "target"
  target.mkdir()
  (target / "payload").write_bytes(b"x" * MIB)
  link = tmp_path / "work"
  link.symlink_to(target)

  def unexpected(*args, **kwargs):
    pytest.fail("A symlink root must not be passed to du")

  monkeypatch.setattr(capacity.subprocess, "Popen", unexpected)
  assert capacity._du_domain_sizes({"work": link})["work"] == {
    "exists": False, "bytes": 0, "entries": None, "truncated": False,
  }
  assert capacity._dir_size(link)["bytes"] == 0


# --- capacity.py: snapshot ---------------------------------------------------


def _fake_status(free_by_path):
  def reader(path, **_k):
    free = free_by_path.get(path, 40 * GIB)
    return {
      "facts": {"disk": {
        "available": True, "path": path,
        "free_bytes": free, "total_bytes": 45 * GIB, "used_bytes": 45 * GIB - free,
      }},
      "pressure": {"disk": {
        "state": "normal", "free_ratio": free / (45 * GIB),
        "constrained_below_bytes": 2 * GIB, "critical_below_bytes": 1 * GIB,
      }},
    }
  return reader


def test_capacity_snapshot_reports_mounts_and_tier():
  reader = _fake_status({"/": 20 * GIB, "/data": 3 * GIB})
  snap = capacity.capacity_snapshot("/data", status_reader=reader)
  assert snap["mounts"]["host_root"]["free_bytes"] == 20 * GIB
  assert snap["mounts"]["data"]["free_bytes"] == 3 * GIB
  assert snap["data_free_bytes"] == 3 * GIB
  assert snap["alert_tier"] == "warning"  # 3 GiB is below 5, above 2
  assert snap["alert_ladder"] == {"notice": 8 * GIB, "warning": 5 * GIB, "critical": 2 * GIB}
  assert "domains" not in snap


def test_capacity_snapshot_tiers_a_separate_full_system_disk(monkeypatch):
  # A system disk at 0 bytes free failed helper startup while /data looked
  # healthy; the snapshot must name that, not just the data volume.
  monkeypatch.setattr(capacity, "_same_filesystem", lambda *_a: False)
  reader = _fake_status({"/": 0, "/data": 40 * GIB})
  snap = capacity.capacity_snapshot("/data", status_reader=reader)
  assert snap["alert_tier"] is None
  assert snap["system_alert_tier"] == "critical"


def test_capacity_snapshot_leaves_a_system_disk_on_the_same_device_to_the_data_tier(
  monkeypatch,
):
  monkeypatch.setattr(capacity, "_same_filesystem", lambda *_a: True)
  reader = _fake_status({"/": 0, "/data": 40 * GIB})
  snap = capacity.capacity_snapshot("/data", status_reader=reader)
  assert snap["system_alert_tier"] is None


def test_capacity_snapshot_leaves_an_overlay_root_on_the_data_disk_to_the_data_tier(
  monkeypatch,
):
  # Docker's default layout: an overlay root and a named /data volume differ
  # in device id but both report the host's root disk. One low disk must not
  # raise two alerts that contradict each other.
  monkeypatch.setattr(capacity, "_same_filesystem", lambda *_a: False)
  reader = _fake_status({"/": int(1.5 * GIB), "/data": int(1.5 * GIB) - 1024})
  snap = capacity.capacity_snapshot("/data", status_reader=reader)
  assert snap["alert_tier"] == "critical"
  assert snap["system_alert_tier"] is None


# --- capacity_history.py: ring ----------------------------------------------


def test_record_and_load_ring(tmp_path):
  for i in range(5):
    assert capacity_history.record_sample(
      tmp_path, {"ts": float(i), "data_free_bytes": 10 * GIB - i}
    )
  samples = capacity_history.load_samples(tmp_path)
  assert [s["ts"] for s in samples] == [0.0, 1.0, 2.0, 3.0, 4.0]
  assert capacity_history.load_samples(tmp_path, limit=2)[0]["ts"] == 3.0


def test_ring_trims_at_high_water(tmp_path, monkeypatch):
  monkeypatch.setattr(capacity_history, "_HISTORY_HIGH_WATER", 10)
  monkeypatch.setattr(capacity_history, "_HISTORY_TRIM_TARGET", 5)
  for i in range(30):
    capacity_history.record_sample(tmp_path, {"ts": float(i), "data_free_bytes": i})
  samples = capacity_history.load_samples(tmp_path)
  # Strictly bounded: never grows without limit.
  assert len(samples) <= 11
  assert samples[-1]["ts"] == 29.0


# --- capacity_history.py: forecast ------------------------------------------


def test_forecast_insufficient_history():
  assert capacity_history.forecast([])["status"] == "insufficient_history"
  two = [{"ts": 0, "data_free_bytes": 10}, {"ts": 600, "data_free_bytes": 9}]
  assert capacity_history.forecast(two)["status"] == "insufficient_history"


def test_forecast_declining_gives_time_to_exhaustion():
  # 1 GiB lost per 600 s over 30 min, currently 3 GiB free -> ~30 min to zero.
  samples = [
    {"ts": float(i * 300), "data_free_bytes": int(5 * GIB - i * GIB)}
    for i in range(3)  # 5G, 4G, 3G at t=0,300,600
  ]
  result = capacity_history.forecast(samples)
  assert result["status"] == "ok"
  assert result["rate_bytes_per_sec"] < 0
  # 3 GiB / (GiB/300s) = 900 s
  assert result["time_to_exhaustion_seconds"] == pytest.approx(900, rel=0.05)


def test_forecast_rising_has_no_exhaustion():
  samples = [
    {"ts": float(i * 300), "data_free_bytes": int(3 * GIB + i * GIB)}
    for i in range(3)
  ]
  result = capacity_history.forecast(samples)
  assert result["status"] == "ok"
  assert result["rate_bytes_per_sec"] > 0
  assert result["time_to_exhaustion_seconds"] is None


# --- capacity_history.py: alert suppression ---------------------------------


@pytest.mark.parametrize(
  "current,previous,expected",
  [
    ("notice", None, True),      # first entry into a tier alerts
    ("notice", "notice", False), # same tier: already alerted, suppressed
    ("warning", "notice", True), # escalation alerts
    ("critical", "warning", True),
    ("notice", "warning", False),  # recovery: quiet, baseline updates
    (None, "critical", False),     # full recovery: quiet
  ],
)
def test_evaluate_alert_escalation_only(current, previous, expected):
  assert capacity_history.evaluate_alert(current, previous) is expected


def test_alert_notification_id_is_per_tier_per_day():
  assert capacity_history.alert_notification_id("critical", day="20260901") == (
    "capacity-critical-20260901"
  )
  assert capacity_history.alert_notification_id(
    "warning", day="20260901"
  ) != capacity_history.alert_notification_id("critical", day="20260901")


def test_alert_body_includes_top_domain_and_forecast():
  snap = {
    "data_free_bytes": 1_500_000_000,
    "alert_tier": "critical",
    "domains": {
      "database": {"bytes": 1 * GIB},
      "provider_telemetry_codex": {"bytes": 3 * GIB},
    },
  }
  body = capacity_history.alert_body(snap, {"time_to_exhaustion_seconds": 3600})
  assert body.startswith("Möbius has 1.5 GB of storage left.")
  assert "free up space" in body
  assert "provider_telemetry_codex" in body  # the largest domain
  assert "1.0h" in body


def test_alert_body_does_not_rank_partial_domain_totals():
  snap = {
    "data_free_bytes": int(1.5 * GIB),
    "alert_tier": "critical",
    "domains": {
      "provider_telemetry_codex": {"bytes": 8 * GIB, "truncated": False},
      "contributions": {"bytes": 3 * GIB, "truncated": True},
    },
  }

  body = capacity_history.alert_body(snap, None)

  assert "Largest domain" not in body
  assert "scan-limited" in body
  assert "contributions" in body


def test_alert_state_roundtrip(tmp_path):
  capacity_history.save_alert_state(tmp_path, {"tier": "warning"})
  assert capacity_history.load_alert_state(tmp_path) == {"tier": "warning"}
  assert capacity_history.load_alert_state(tmp_path / "empty") == {}


# --- capacity_monitor.py: one full tick, storm-suppressed --------------------


def _snap(free, system_free=20 * GIB):
  return {
    "captured_at": "t",
    "mounts": {
      "host_root": {"free_bytes": system_free, "total_bytes": 150 * GIB},
      "data": {"free_bytes": free},
    },
    "data_free_bytes": free,
    "data_total_bytes": 45 * GIB,
    "alert_tier": capacity.data_alert_tier(free),
    "system_alert_tier": capacity.data_alert_tier(system_free, 150 * GIB),
    "alert_ladder": {},
  }


def _folders(_data_dir):
  return {"provider_telemetry_codex": {"bytes": 3 * GIB}}


def test_run_capacity_tick_alerts_on_escalation_only(tmp_path):
  from app import capacity_monitor
  from app.capacity import latest_snapshot

  calls = []

  def tick(free):
    return capacity_monitor.run_capacity_tick(
      str(tmp_path),
      snapshot_fn=lambda _dd: _snap(free),
      domains_reader=_folders,
      notify=lambda **kw: calls.append(kw),
      day="20260901",
    )

  r1 = tick(int(1.5 * GIB))          # first critical -> alert
  assert r1["tier"] == "critical" and r1["alerted"] is True
  assert calls[-1]["notification_id"] == "capacity-critical-20260901"
  assert "provider_telemetry_codex" in calls[-1]["body"]

  r2 = tick(int(1.4 * GIB))          # still critical -> suppressed
  assert r2["alerted"] is False
  assert len(calls) == 1

  r3 = tick(int(40 * GIB))           # recovery -> no alert, baseline re-armed
  assert r3["tier"] is None and r3["alerted"] is False

  r4 = tick(int(3 * GIB))            # drop to warning -> alert again
  assert r4["tier"] == "warning" and r4["alerted"] is True
  assert calls[-1]["notification_id"] == "capacity-warning-20260901"

  assert "forecast" in (latest_snapshot() or {})


def test_failed_alert_delivery_retries_same_tier_on_next_tick(tmp_path):
  from app import capacity_monitor

  attempts = []

  def failed_delivery(**kwargs):
    attempts.append(kwargs)
    raise RuntimeError("notification persistence unavailable")

  first = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(int(1.5 * GIB)),
    domains_reader=_folders,
    notify=failed_delivery,
    day="20260901",
  )
  assert first["alerted"] is True
  assert first["delivered"] is False

  delivered = []
  second = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(int(1.4 * GIB)),
    domains_reader=_folders,
    notify=lambda **kwargs: delivered.append(kwargs),
    day="20260901",
  )
  assert second["alerted"] is True
  assert second["delivered"] is True
  assert second["notification_id"] == first["notification_id"]
  assert len(attempts) == 1
  assert len(delivered) == 1

  third = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(int(1.3 * GIB)),
    domains_reader=_folders,
    notify=lambda **kwargs: delivered.append(kwargs),
    day="20260901",
  )
  assert third["alerted"] is False
  assert len(delivered) == 1


def test_async_alert_stays_pending_until_durable_delivery_is_acknowledged(tmp_path):
  from app import capacity_monitor

  first = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(int(3 * GIB)),
    domains_reader=_folders,
    notify=None,
    day="20260901",
  )
  second = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(int(3 * GIB)),
    domains_reader=_folders,
    notify=None,
    day="20260901",
  )
  assert first["alerted"] is True
  assert second["alerted"] is True
  assert first["delivered"] is second["delivered"] is False

  capacity_monitor.record_alert_delivery(str(tmp_path), second["tiers"])
  after_ack = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(int(3 * GIB)),
    domains_reader=_folders,
    notify=None,
    day="20260901",
  )
  assert after_ack["alerted"] is False


def test_system_disk_escalation_warns_even_when_data_already_announced_that_tier(
  tmp_path,
):
  from app import capacity_monitor

  calls = []

  def tick(free, system_free):
    return capacity_monitor.run_capacity_tick(
      str(tmp_path),
      snapshot_fn=lambda _dd: _snap(free, system_free),
      notify=lambda **kw: calls.append(kw),
      day="20261207",
    )

  assert tick(3 * GIB, 20 * GIB)["alerted"] is True   # data warning
  system = tick(3 * GIB, 3 * GIB)                      # system reaches warning too
  assert system["alerted"] is True
  assert calls[-1]["notification_id"] == "capacity-system-warning-20261207"
  assert calls[-1]["notification_id"] != calls[0]["notification_id"]
  body = calls[-1]["body"]
  assert "system disk" in body
  assert "chats are not paused and nothing is deleted" in body

  assert tick(3 * GIB, int(2.9 * GIB))["alerted"] is False  # same tiers: quiet
  assert len(calls) == 2


def test_system_disk_alone_low_does_not_claim_data_storage_is_low(tmp_path):
  from app import capacity_monitor

  result = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(40 * GIB, 0),
    notify=None,
    day="20261207",
  )
  assert result["alerted"] is True
  assert result["notification_id"] == "capacity-system-critical-20261207"
  assert result["body"].startswith("The system disk")
  assert "Chats pause automatically" not in result["body"]


def test_alert_state_written_before_system_disk_watching_still_suppresses(tmp_path):
  from app import capacity_monitor

  capacity_history.save_alert_state(tmp_path, {"tier": "warning"})
  result = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(3 * GIB),
    notify=None,
    day="20261207",
  )
  assert result["alerted"] is False


def test_data_recovery_does_not_hide_a_pending_system_disk_alert(tmp_path):
  from app import capacity_monitor

  capacity_history.save_alert_state(tmp_path, {"tier": "critical"})
  pending = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(40 * GIB, 0),
    notify=None,
    day="20261207",
  )
  again = capacity_monitor.run_capacity_tick(
    str(tmp_path),
    snapshot_fn=lambda _dd: _snap(40 * GIB, 0),
    notify=None,
    day="20261207",
  )
  assert pending["alerted"] is again["alerted"] is True
  state = capacity_history.load_alert_state(tmp_path)
  assert state["tier"] is None  # data recovery re-armed
  assert state.get("system_tier") is None  # undelivered system alert still pending


# --- operator endpoint ------------------------------------------------------


def test_debug_capacity_endpoint(client, auth):
  r = client.get("/api/debug/capacity?refresh=1", headers=auth)
  assert r.status_code == 200
  body = r.json()
  assert "mounts" in body
  assert set(body["mounts"]) == {"host_root", "data"}
  assert "alert_ladder" in body
  assert "domains" in body  # refresh=1 forces the domain walk
  assert body["domains_status"]["state"] == "measured"
  # Operator-scoped: unauthenticated is rejected.
  assert client.get("/api/debug/capacity").status_code == 401


@pytest.mark.parametrize("missing", ["data", "system"])
@pytest.mark.parametrize("other_escalates", [False, True])
def test_unreadable_volume_does_not_rearm_a_delivered_warning(
  tmp_path, missing, other_escalates,
):
  from app import capacity_monitor

  def tick(watched, other, day):
    free, system = (watched, other) if missing == "data" else (other, watched)
    result = capacity_monitor.run_capacity_tick(
      str(tmp_path),
      snapshot_fn=lambda _: _snap(free, system),
      domains_reader=_folders,
      day=day,
    )
    if result["alerted"]:
      capacity_monitor.record_alert_delivery(str(tmp_path), result["tiers"])
    return result["alerted"]

  low, healthy = 3 * GIB, 20 * GIB
  other = low if other_escalates else healthy
  assert tick(low, healthy, "20261201")
  assert tick(None, other, "20261202") is other_escalates
  assert not tick(low, other, "20261203")
  assert not tick(healthy, other, "20261203")
  assert tick(low, other, "20261204")
