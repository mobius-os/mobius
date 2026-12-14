"""The per-folder breakdown walks /data only when someone can use it.

Sizing every folder touches hundreds of thousands of entries that the kernel then
caches (and the container's memory meter counts), while the alert ladder and the
forecast need only free space. These tests pin when the walk happens, when it is
reused, and that a snapshot always says which of the two it is showing.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from app import capacity, capacity_attribution, capacity_monitor
from app.capacity_attribution import (
  TICK_MAX_AGE_SECONDS,
  VIEW_MAX_AGE_SECONDS,
  measure_domains,
)
from app.resource_pressure import GIB

HEALTHY = 40 * GIB
NOTICE = 6 * GIB
WARNING = 3 * GIB
CRITICAL = 1 * GIB


@pytest.fixture
def folder_walks(monkeypatch):
  """A recording stand-in for the walk, a controllable clock, and a clean slate."""
  clock = {"now": 1000.0}
  walks: list[str] = []

  def walk(data_dir):
    walks.append(str(data_dir))
    return {"chats": {"bytes": 123, "exists": True}}

  monkeypatch.setattr(capacity_attribution, "_last", None)
  monkeypatch.setattr(
    capacity_attribution, "time", SimpleNamespace(monotonic=lambda: clock["now"]),
  )
  monkeypatch.setattr(capacity_attribution, "data_domains", walk)
  previous_latest = capacity.latest_snapshot()
  capacity.set_latest_snapshot(None)
  yield SimpleNamespace(walks=walks, clock=clock, walk=walk)
  capacity.set_latest_snapshot(previous_latest)


def _snapshot(free):
  return {
    "captured_at": "t",
    "mounts": {"host_root": {"free_bytes": 20 * GIB}, "data": {"free_bytes": free}},
    "data_free_bytes": free,
    "data_total_bytes": 45 * GIB,
    "alert_tier": capacity.data_alert_tier(free),
    "alert_ladder": {},
  }


def _tick(tmp_path, free, walks) -> dict:
  return capacity_monitor.run_capacity_tick(
    str(tmp_path), snapshot_fn=lambda _dd: _snapshot(free),
    domains_reader=walks.walk, notify=None, day="20260901",
  )["snapshot"]


def test_a_healthy_disk_is_never_walked_and_the_snapshot_says_so(
  tmp_path, folder_walks,
):
  for _ in range(3):
    snapshot = _tick(tmp_path, HEALTHY, folder_walks)
    folder_walks.clock["now"] += 300

  assert folder_walks.walks == []
  assert snapshot["domains"] == {}
  assert snapshot["domains_status"] == {
    "state": "skipped", "reason": "free space is above the notice tier",
    "measured_at": None, "age_seconds": None,
  }


@pytest.mark.parametrize("free", [NOTICE, WARNING, CRITICAL])
def test_the_monitor_walks_once_free_space_is_at_the_notice_tier_or_worse(
  tmp_path, folder_walks, free,
):
  snapshot = _tick(tmp_path, free, folder_walks)

  assert len(folder_walks.walks) == 1
  assert snapshot["domains"] == {"chats": {"bytes": 123, "exists": True}}
  assert snapshot["domains_status"]["state"] == "measured"
  assert snapshot["domains_status"]["measured_at"]


def test_the_alert_names_the_largest_folder_even_though_a_healthy_disk_was_not_walked(
  tmp_path, folder_walks,
):
  assert _tick(tmp_path, HEALTHY, folder_walks)["domains_status"]["state"] == "skipped"

  result = capacity_monitor.run_capacity_tick(
    str(tmp_path), snapshot_fn=lambda _dd: _snapshot(NOTICE),
    domains_reader=folder_walks.walk, notify=None, day="20260901",
  )

  assert result["alerted"] is True
  assert "The largest use is chats" in result["body"]


def test_a_tick_inside_the_window_reuses_the_walk_and_one_after_it_walks_again(
  tmp_path, folder_walks,
):
  states = []
  for step in (0, TICK_MAX_AGE_SECONDS - 1, TICK_MAX_AGE_SECONDS):
    folder_walks.clock["now"] = 1000.0 + step
    snapshot = _tick(tmp_path, NOTICE, folder_walks)
    states.append((snapshot["domains_status"]["state"],
                   snapshot["domains_status"]["age_seconds"]))

  assert states == [("measured", 0), ("cached", TICK_MAX_AGE_SECONDS - 1), ("measured", 0)]
  assert len(folder_walks.walks) == 2


def test_a_worse_tier_walks_again_inside_the_window_so_its_alert_names_the_folder_now(
  tmp_path, folder_walks,
):
  _tick(tmp_path, NOTICE, folder_walks)
  folder_walks.clock["now"] += 60
  assert _tick(tmp_path, NOTICE, folder_walks)["domains_status"]["state"] == "cached"

  folder_walks.clock["now"] += 60
  worse = _tick(tmp_path, CRITICAL, folder_walks)
  folder_walks.clock["now"] += 60
  recovered = _tick(tmp_path, WARNING, folder_walks)

  assert worse["domains_status"]["state"] == "measured"
  assert recovered["domains_status"]["state"] == "cached"  # not worse than critical
  assert len(folder_walks.walks) == 2


def test_a_skipped_tick_reports_the_last_walk_as_old_rather_than_dropping_it(
  tmp_path, folder_walks,
):
  _tick(tmp_path, NOTICE, folder_walks)
  folder_walks.clock["now"] += 900

  snapshot = _tick(tmp_path, HEALTHY, folder_walks)

  assert len(folder_walks.walks) == 1
  assert snapshot["domains"] == {"chats": {"bytes": 123, "exists": True}}
  assert snapshot["domains_status"]["state"] == "skipped"
  assert snapshot["domains_status"]["age_seconds"] == 900


def test_unreadable_free_space_is_not_a_reason_to_walk_and_the_snapshot_says_why(
  tmp_path, folder_walks,
):
  snapshot = _tick(tmp_path, None, folder_walks)

  assert folder_walks.walks == []
  assert snapshot["domains_status"]["reason"] == "free space could not be read"


def test_a_walk_of_one_data_directory_is_not_shown_for_another(
  tmp_path, folder_walks,
):
  measure_domains(tmp_path / "a", tier="notice", max_age_seconds=60, reader=folder_walks.walk)
  other = measure_domains(
    tmp_path / "b", tier="notice", max_age_seconds=60, reader=folder_walks.walk,
  )

  assert other["domains_status"]["state"] == "measured"
  assert len(folder_walks.walks) == 2


def test_simultaneous_openers_share_one_walk(tmp_path, folder_walks):
  walks = []

  def slow_walk(_data_dir):
    walks.append(1)
    time.sleep(0.2)
    return {"chats": {"bytes": 1}}

  states: list[str] = []

  def opener():
    result = measure_domains(
      tmp_path, tier=None, max_age_seconds=VIEW_MAX_AGE_SECONDS, reader=slow_walk,
    )
    states.append(result["domains_status"]["state"])

  threads = [threading.Thread(target=opener) for _ in range(4)]
  for thread in threads:
    thread.start()
  for thread in threads:
    thread.join()

  assert len(walks) == 1
  assert sorted(states) == ["cached", "cached", "cached", "measured"]


def test_opening_the_capacity_view_walks_on_demand_then_reuses_it_for_the_window(
  client, auth, folder_walks,
):
  def open_view(query=""):
    response = client.get(f"/api/debug/capacity{query}", headers=auth)
    assert response.status_code == 200
    return response.json()["domains_status"]["state"]

  first = open_view()
  folder_walks.clock["now"] += VIEW_MAX_AGE_SECONDS - 1
  second = open_view()
  forced = open_view("?refresh=1")
  folder_walks.clock["now"] += VIEW_MAX_AGE_SECONDS
  expired = open_view()

  assert [first, second, forced, expired] == ["measured", "cached", "measured", "measured"]
  assert len(folder_walks.walks) == 3


def test_the_capacity_view_keeps_its_shape_and_forecast_beside_the_breakdown(
  client, auth, folder_walks,
):
  body = client.get("/api/debug/capacity", headers=auth).json()

  assert {"mounts", "alert_tier", "alert_ladder", "forecast", "domains",
          "domains_status"} <= set(body)
  assert body["domains"] == {"chats": {"bytes": 123, "exists": True}}
