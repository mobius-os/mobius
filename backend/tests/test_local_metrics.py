"""The self-hosted meters read this container's own cgroup, not an ancestor's."""
from pathlib import Path

import pytest

from app import local_metrics


def _write(root: Path, relative: str, text: str) -> None:
  path = root / relative
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(text)


@pytest.fixture
def system(tmp_path, monkeypatch):
  proc, cgroup = tmp_path / "proc", tmp_path / "cgroup"
  proc.mkdir()
  cgroup.mkdir()
  _write(proc, "meminfo", "MemTotal:       16384000 kB\n")
  monkeypatch.setattr(local_metrics, "_PROC", proc)
  monkeypatch.setattr(local_metrics, "_CGROUP", cgroup)
  monkeypatch.setattr(local_metrics, "_last", None)
  monkeypatch.setattr(local_metrics.os, "cpu_count", lambda: 16)
  return proc, cgroup


def test_docker_cgroup_v1_reads_the_container_group_and_its_quota(system):
  proc, cgroup = system
  # Docker's default v1 namespace is the host's: membership names the
  # container's path, but its group is mounted as the controller root.
  _write(proc, "self/cgroup", (
    "12:memory:/docker/abc\n"
    "4:cpu,cpuacct:/docker/abc\n"
    "1:name=systemd:/docker/abc\n"
  ))
  _write(cgroup, "cpu,cpuacct/cpuacct.usage", "5000000000\n")
  _write(cgroup, "cpu,cpuacct/cpu.cfs_quota_us", "50000\n")
  _write(cgroup, "cpu,cpuacct/cpu.cfs_period_us", "100000\n")
  _write(cgroup, "memory/memory.usage_in_bytes", str(512 * 1024 ** 2))
  _write(cgroup, "memory/memory.limit_in_bytes", str(1024 ** 3))

  groups = local_metrics._container_cgroups()
  assert local_metrics._cpu_usage_usec(groups) == 5_000_000
  assert local_metrics._cpu_quota_cores(groups) == 0.5
  memory = local_metrics._memory_section(groups)
  assert memory == {"label": "512 MB", "limit_label": "1 GB", "percent": "50%"}


def test_cgroup_v1_with_the_whole_hierarchy_mounted_reads_the_nested_group(system):
  proc, cgroup = system
  _write(proc, "self/cgroup", "4:cpu,cpuacct:/docker/abc\n3:memory:/docker/abc\n")
  _write(cgroup, "cpu,cpuacct/cpuacct.usage", "900000000000\n")
  _write(cgroup, "cpu,cpuacct/cpu.cfs_quota_us", "-1\n")
  _write(cgroup, "cpu,cpuacct/cpu.cfs_period_us", "100000\n")
  _write(cgroup, "cpu,cpuacct/docker/abc/cpuacct.usage", "2000000000\n")
  _write(cgroup, "cpu,cpuacct/docker/abc/cpu.cfs_quota_us", "150000\n")
  _write(cgroup, "cpu,cpuacct/docker/abc/cpu.cfs_period_us", "100000\n")
  _write(cgroup, "memory/memory.usage_in_bytes", str(7 * 1024 ** 3))
  _write(cgroup, "memory/docker/abc/memory.usage_in_bytes", str(256 * 1024 ** 2))
  _write(cgroup, "memory/docker/abc/memory.limit_in_bytes", str(2 ** 63 - 4096))

  groups = local_metrics._container_cgroups()
  assert local_metrics._cpu_usage_usec(groups) == 2_000_000
  assert local_metrics._cpu_quota_cores(groups) == 1.5
  assert local_metrics._mem_current(groups) == 256 * 1024 ** 2


def test_nested_cgroup_v2_reads_the_container_not_its_ancestor(system):
  proc, cgroup = system
  _write(cgroup, "cgroup.controllers", "cpu memory\n")
  _write(proc, "self/cgroup", "0::/kubepods/pod1/ctr\n")
  # The ancestor holds the whole pod's usage; the container is a child of it.
  _write(cgroup, "kubepods/pod1/memory.current", str(7 * 1024 ** 3))
  _write(cgroup, "kubepods/pod1/memory.max", str(1024 ** 3))
  _write(cgroup, "kubepods/pod1/cpu.max", "200000 100000\n")
  _write(cgroup, "kubepods/pod1/ctr/memory.current", str(512 * 1024 ** 2))
  _write(cgroup, "kubepods/pod1/ctr/memory.max", "max\n")
  _write(cgroup, "kubepods/pod1/ctr/cpu.max", "max 100000\n")
  _write(cgroup, "kubepods/pod1/ctr/cpu.stat", "usage_usec 3000000\nuser_usec 1\n")

  groups = local_metrics._container_cgroups()
  assert local_metrics._cpu_usage_usec(groups) == 3_000_000
  # The pod's quota binds the container even though its own reads "max".
  assert local_metrics._cpu_quota_cores(groups) == 2
  memory = local_metrics._memory_section(groups)
  assert memory == {"label": "512 MB", "limit_label": "1 GB", "percent": "50%"}


class _Clock:
  """A controllable clock, CPU counter and network counter."""

  def __init__(self, monkeypatch):
    self.t, self.cpu_usec, self.net = 100.0, 1_000_000, (0, 0)
    monkeypatch.setattr(local_metrics, "time", self)
    monkeypatch.setattr(local_metrics, "_cpu_usage_usec", lambda groups: self.cpu_usec)
    monkeypatch.setattr(local_metrics, "_net_totals", lambda: self.net)

  def monotonic(self):
    return self.t

  def sleep(self, seconds):
    self.t += seconds


def test_an_overlapping_poll_never_rewinds_the_newer_baseline(monkeypatch):
  import threading
  import time as real_time

  clock = _Clock(monkeypatch)
  monkeypatch.setattr(local_metrics, "_last", None)
  groups = {"cpu": [], "cpuacct": [], "memory": []}
  out = []
  with local_metrics._lock:
    waiting = threading.Thread(target=lambda: out.append(local_metrics._sample_pair(groups)))
    waiting.start()
    real_time.sleep(0.05)  # the waiting poll is now blocked on the lock
    # Meanwhile another poll publishes a newer sample.
    newer = local_metrics._Sample(115.0, 2_000_000, (5 * 1024 ** 2, 0))
    local_metrics._last = newer
    clock.t, clock.cpu_usec, clock.net = 116.0, 2_000_000, (5 * 1024 ** 2, 0)
  waiting.join()

  prev, now = out[0]
  assert prev is newer
  assert now.at == 116.0 and local_metrics._last is now
  # No CPU time and no traffic since the newer sample: nothing is counted twice.
  clock.t = 131.0
  prev, now = local_metrics._sample_pair(groups)
  assert local_metrics._cpu_section(groups, prev, now)["label"] == "0.00 vCPU"
  assert now.net == prev.net
