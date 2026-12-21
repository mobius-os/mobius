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
  monkeypatch.setattr(local_metrics.os, "sched_getaffinity", lambda pid: set(range(16)))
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


@pytest.mark.parametrize("membership,mount", [
  ("cpu,cpuacct", "cpuacct,cpu"),
  ("cpuacct,cpu", "cpu,cpuacct"),
])
def test_combined_v1_cpu_mount_can_name_the_controllers_in_either_order(system, membership, mount):
  proc, cgroup = system
  _write(proc, "self/cgroup", f"4:{membership}:/container\n")
  _write(cgroup, f"{mount}/container/cpuacct.usage", "45000000\n")
  _write(cgroup, f"{mount}/cpu.cfs_quota_us", "75000\n")
  _write(cgroup, f"{mount}/cpu.cfs_period_us", "100000\n")
  groups = local_metrics._container_cgroups()
  assert local_metrics._cpu_usage_usec(groups) == 45000
  assert local_metrics._cpu_quota_cores(groups) == 0.75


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


def test_network_is_a_rate_whatever_the_gap_between_polls(monkeypatch):
  clock = _Clock(monkeypatch)
  monkeypatch.setattr(local_metrics, "_last", None)
  groups = {"cpu": [], "cpuacct": [], "memory": []}
  local_metrics._sample_pair(groups)
  labels = []
  # A steady 1 MiB/s stream, polled after 15 s, 1 s and 15 s.
  for gap in (15, 1, 15):
    clock.t += gap
    clock.net = (clock.net[0] + gap * 1024 ** 2, clock.net[1] + gap * 512 * 1024)
    prev, now = local_metrics._sample_pair(groups)
    labels.append(local_metrics._network_section(prev, now))
  assert labels == [{"rx_label": "1 MB/s", "tx_label": "512 KB/s", "percent": ""}] * 3


def test_network_that_cannot_be_read_is_unknown_not_zero(monkeypatch):
  clock = _Clock(monkeypatch)
  monkeypatch.setattr(local_metrics, "_last", None)
  monkeypatch.setattr(local_metrics, "_net_totals", lambda: None)
  groups = {"cpu": [], "cpuacct": [], "memory": []}
  prev, now = local_metrics._sample_pair(groups)
  assert local_metrics._network_section(prev, now) == {"rx_label": "", "tx_label": "", "percent": ""}
  # A counter that went backwards (an interface was reset) is unknown too.
  reset = local_metrics._network_section(
    local_metrics._Sample(1.0, None, (500, 500)), local_metrics._Sample(2.0, None, (10, 10)),
  )
  assert reset == {"rx_label": "", "tx_label": "", "percent": ""}


def test_the_first_poll_measures_a_short_window_instead_of_reporting_zero(monkeypatch):
  clock = _Clock(monkeypatch)
  monkeypatch.setattr(local_metrics, "_last", None)
  real_take = local_metrics._take_sample

  def take(groups):
    sample = real_take(groups)
    clock.net = (clock.net[0] + 10 * 1024, clock.net[1])  # 10 KB per read
    return sample

  monkeypatch.setattr(local_metrics, "_take_sample", take)
  prev, now = local_metrics._sample_pair({"cpu": [], "cpuacct": [], "memory": []})
  assert now.at - prev.at == pytest.approx(local_metrics._MIN_SAMPLE_S)
  assert local_metrics._network_section(prev, now)["rx_label"] == "100 KB/s"


def test_with_no_container_limit_the_meters_compare_against_the_host(system):
  proc, cgroup = system
  _write(cgroup, "cgroup.controllers", "cpu memory\n")
  _write(proc, "self/cgroup", "0::/\n")
  _write(cgroup, "cpu.max", "max 100000\n")
  _write(cgroup, "memory.max", "max\n")
  _write(cgroup, "memory.current", str(4 * 1024 ** 3))

  groups = local_metrics._container_cgroups()
  sample = local_metrics._Sample(1.0, 0, None)
  later = local_metrics._Sample(2.0, 4_000_000, None)
  # No quota: the bar fills against the whole machine, labelled as the host's.
  cpu = local_metrics._cpu_section(groups, sample, later)
  assert cpu == {"label": "4.00 vCPU", "limit_label": "16 host vCPU", "percent": "25%"}
  memory = local_metrics._memory_section(groups)
  assert memory["limit_label"].endswith(" host")
  assert memory["percent"] == "26%"


def test_the_local_card_adds_no_runtime_line_that_repeats_it():
  # The card already shows "Self-hosted" and its Active badge; empty runtime
  # labels make the meters leave the line out.
  runtime = local_metrics.collect_local_metrics()["runtime"]
  assert not any(runtime.values())


def test_a_container_pinned_to_some_cores_reads_them_as_its_limit(system, monkeypatch):
  proc, cgroup = system
  _write(cgroup, "cgroup.controllers", "cpu memory\n")
  _write(proc, "self/cgroup", "0::/\n")
  _write(cgroup, "cpu.max", "max 100000\n")
  # Pinned to 2 of the host's 16 cores with no quota: 2 vCPU is the limit,
  # not the host's 16, so a busy container can reach a full bar.
  monkeypatch.setattr(local_metrics.os, "sched_getaffinity", lambda pid: {0, 1})
  groups = local_metrics._container_cgroups()
  cpu = local_metrics._cpu_section(
    groups, local_metrics._Sample(1.0, 0, None), local_metrics._Sample(2.0, 2_000_000, None),
  )
  assert cpu == {"label": "2.00 vCPU", "limit_label": "2 vCPU", "percent": "100%"}
  # A quota tighter than the pinned cores still wins.
  _write(cgroup, "cpu.max", "50000 100000\n")
  assert local_metrics._cpu_limit(groups) == (0.5, False)


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_memory_leaves_out_file_cache_the_kernel_can_drop(system, version):
  proc, cgroup = system
  gb = 1024 ** 3
  if version == "v2":
    _write(cgroup, "cgroup.controllers", "cpu memory\n")
    _write(proc, "self/cgroup", "0::/\n")
    _write(cgroup, "memory.current", str(int(3.8 * gb)))
    _write(cgroup, "memory.max", str(4 * gb))
    _write(cgroup, "memory.stat", f"anon {int(1.8 * gb)}\nactive_file {gb}\ninactive_file {gb}\n")
  else:
    _write(proc, "self/cgroup", "3:memory:/docker/abc\n")
    _write(cgroup, "memory/memory.usage_in_bytes", str(int(3.8 * gb)))
    _write(cgroup, "memory/memory.limit_in_bytes", str(4 * gb))
    # v1 usage is hierarchical, so the hierarchical total_* counters apply.
    _write(cgroup, "memory/memory.stat", (
      f"active_file 1\ninactive_file 1\n"
      f"total_active_file {gb}\ntotal_inactive_file {gb}\n"
    ))

  # 3.8 GB in use, 2 GB of it file cache: the working set is 1.8 GB (45%),
  # not 95%.
  memory = local_metrics._memory_section(local_metrics._container_cgroups())
  assert memory == {"label": "1.8 GB", "limit_label": "4 GB", "percent": "45%"}


@pytest.mark.parametrize("leaf_limit, inherited", [
  (2 ** 63 - 4096, 1024 ** 3),  # unlimited leaf under a hidden 1 GB parent cap
  (4 * 1024 ** 3, 1024 ** 3),   # a looser explicit leaf cap
])
def test_docker_cgroup_v1_reads_the_limit_inherited_from_a_hidden_parent(system, leaf_limit, inherited):
  proc, cgroup = system
  # Only the container's group is mounted, so its parents cannot be read; the
  # kernel still reports the effective inherited cap in memory.stat.
  _write(proc, "self/cgroup", "3:memory:/docker/abc\n")
  _write(cgroup, "memory/memory.usage_in_bytes", str(512 * 1024 ** 2))
  _write(cgroup, "memory/memory.limit_in_bytes", str(leaf_limit))
  _write(cgroup, "memory/memory.stat", f"hierarchical_memory_limit {inherited}\n")

  memory = local_metrics._memory_section(local_metrics._container_cgroups())
  assert memory == {"label": "512 MB", "limit_label": "1 GB", "percent": "50%"}


@pytest.mark.parametrize("broken", [
  "12 0", "7 0 0 0 0 0 0 0 unknown", "bad 0 0 0 0 0 0 0 9", "-1 0 0 0 0 0 0 0 9",
])
def test_partial_network_totals_cannot_become_a_rate_baseline(system, broken):
  proc, _ = system
  first = "eth0: 100 0 0 0 0 0 0 0 30 0 0 0 0 0 0 0\n"
  _write(proc, "net/dev", first + f"eth1: {broken}\n")
  previous = local_metrics._Sample(10, None, local_metrics._net_totals())
  _write(proc, "net/dev", first + "eth1: 9100 0 0 0 0 0 0 0 800 0 0 0 0 0 0 0\n")
  current = local_metrics._Sample(11, None, local_metrics._net_totals())
  assert current.net == (9200, 830)
  assert local_metrics._network_section(previous, current)["rx_label"] == ""
  assert previous.net is None


def test_empty_network_read_is_not_a_zero_counter(system):
  proc, _ = system
  _write(proc, "net/dev", "")
  assert local_metrics._net_totals() is None


def test_network_counters_ignore_loopback_and_allow_real_zeroes(system):
  proc, _ = system
  _write(proc, "net/dev", (
    "Inter-| Receive | Transmit\n"
    "lo: 512 0 0 0 0 0 0 0 512 0 0 0 0 0 0 0\n"
    "eth0: 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
  ))
  assert local_metrics._net_totals() == (0, 0)
