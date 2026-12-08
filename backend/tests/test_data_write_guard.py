"""The test-time guard that keeps code from writing the live /data volume."""

import os
import shutil

import pytest

from tests import data_write_guard


@pytest.fixture
def recorded():
  # Each probe records a denial; drain it so the autouse check stays green.
  yield
  data_write_guard.take_violations()


def test_hardcoded_data_write_is_denied_like_ci(recorded):
  with pytest.raises(PermissionError, match="live data volume"):
    open("/data/shared/.mobius-test-guard-probe", "w")
  assert data_write_guard.take_violations() == [
    "open /data/shared/.mobius-test-guard-probe",
  ]


@pytest.mark.parametrize("operation", [
  lambda: os.open("/data/.mobius-guard-probe", os.O_CREAT | os.O_WRONLY),
  lambda: os.mkdir("/data/.mobius-guard-probe-dir"),
  lambda: os.remove("/data/.mobius-guard-probe"),
  lambda: os.replace("/tmp/.mobius-guard-src", "/data/.mobius-guard-probe"),
  lambda: os.rmdir("/data/.mobius-guard-probe-dir"),
  lambda: os.truncate("/data/.mobius-guard-probe", 0),
  lambda: os.symlink("/tmp", "/data/.mobius-guard-probe-link"),
  lambda: os.link("/tmp/.mobius-guard-src", "/data/.mobius-guard-probe-link"),
  lambda: shutil.rmtree("/data/.mobius-guard-probe-dir"),
])
def test_every_write_shape_on_data_is_denied(recorded, operation):
  with pytest.raises(PermissionError):
    operation()
  assert data_write_guard.take_violations()


def test_swallowed_denial_is_still_recorded_for_the_owning_test(recorded):
  try:
    with open("/data/.mobius-guard-swallowed", "a"):
      pass
  except OSError:
    pass  # a best-effort startup writer hides the failure, as CI would
  assert data_write_guard.take_violations() == [
    "open /data/.mobius-guard-swallowed",
  ]


def test_reads_and_isolated_paths_stay_allowed(tmp_path):
  (tmp_path / "ok.txt").write_text("x")
  data_dir = os.environ["DATA_DIR"]
  with open(os.path.join(data_dir, ".guard-ok"), "w") as handle:
    handle.write("x")
  with open(__file__) as handle:  # the checkout is readable wherever it lives
    handle.read(1)
  assert data_write_guard.take_violations() == []


def test_checkout_under_data_is_allowlisted(monkeypatch):
  monkeypatch.setattr(data_write_guard, "_allowed_roots", ("/data/platform",))
  assert data_write_guard._literal_data_path("/data/platform/backend/x") is None
  assert data_write_guard._literal_data_path("/data/platformx/y") == "/data/platformx/y"
  assert data_write_guard._literal_data_path("/database/y") is None
  assert data_write_guard._literal_data_path("/data/apps/__pycache__/m.pyc") is None
  assert data_write_guard._literal_data_path("/data/apps/x/__pycache__") is None


def test_a_relative_name_under_a_dir_fd_is_not_resolved_against_the_cwd(
  monkeypatch, recorded,
):
  # shutil.rmtree removes entries by name relative to a dir_fd; the working
  # directory says nothing about where they are.
  monkeypatch.setattr(os, "getcwd", lambda: "/data/elsewhere")
  data_write_guard._hook("os.remove", ("entry", 3))
  data_write_guard._hook("os.rmdir", ("sub", 3))
  assert data_write_guard.take_violations() == []
  with pytest.raises(PermissionError):
    data_write_guard._hook("os.remove", ("/data/.mobius-guard-abs", 3))
  with pytest.raises(PermissionError):
    data_write_guard._hook("os.remove", ("entry", None))
