"""The frozen loader admits only valid served privileged source."""

import importlib.util
import os
from pathlib import Path

import pytest


LAUNCHER_PATH = (
  Path(__file__).parents[1] / "runtime" / "served_runtime_launcher.py"
)
SPEC = importlib.util.spec_from_file_location(
  "mobius_served_runtime_launcher", LAUNCHER_PATH,
)
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)


@pytest.fixture(autouse=True)
def _default_sudo_on(monkeypatch):
  """Tests state the kill switch explicitly; never inherit the container's."""
  monkeypatch.delenv("MOBIUS_AGENT_SUDO", raising=False)


def _served_tree(tmp_path, monkeypatch, source: str | None):
  platform = tmp_path / "platform"
  runtime = platform / "backend" / "runtime"
  runtime.mkdir(parents=True)
  if source is not None:
    (runtime / "identity_broker.py").write_text(source, encoding="utf-8")
  monkeypatch.setattr(launcher, "PLATFORM_DIR", platform)
  # A test that does not explicitly configure an image epoch must not inherit
  # the container's real /app/runtime marker.  Keep its image side empty so the
  # launcher's documented absent-proof behavior is what the fixture exercises.
  image = tmp_path / "default-image-runtime"
  image.mkdir()
  monkeypatch.setenv("MOBIUS_PROTECTED_RUNTIME_DIR", str(image))
  return runtime / "identity_broker.py"


def _image_tree(tmp_path, monkeypatch, source: str | None):
  """Point the launcher at an image runtime copy with the given broker source."""
  image = tmp_path / "image-runtime"
  image.mkdir()
  if source is not None:
    (image / "identity_broker.py").write_text(source, encoding="utf-8")
  monkeypatch.setenv("MOBIUS_PROTECTED_RUNTIME_DIR", str(image))
  return image


def _epoch_source(epoch: object) -> str:
  return f"BROKER_ROUTE_EPOCH = {epoch}\nVALUE = 'served'\n"


def test_check_accepts_a_valid_served_module(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 0


def test_missing_served_module_is_refused(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, None)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_symlinked_served_module_is_refused(tmp_path, monkeypatch):
  target = _served_tree(tmp_path, monkeypatch, None)
  outside = tmp_path / "outside.py"
  outside.write_text("VALUE = 'outside'\n", encoding="utf-8")
  target.symlink_to(outside)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_group_writable_served_module_is_refused(tmp_path, monkeypatch):
  target = _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  target.chmod(0o664)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_uncompilable_served_module_is_refused(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, "def broken(:\n")

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_an_unlisted_module_is_refused():
  assert launcher.main(["launcher.py", "restart_ledger"]) == 2
  assert launcher.main(["launcher.py", "--check", "restart_ledger"]) == 2
  assert launcher.main(["launcher.py"]) == 2


def test_served_epoch_behind_image_is_refused(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, _epoch_source(1))
  _image_tree(tmp_path, monkeypatch, _epoch_source(2))

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_served_epoch_equal_to_image_is_allowed(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, _epoch_source(2))
  _image_tree(tmp_path, monkeypatch, _epoch_source(2))

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 0


def test_served_epoch_ahead_of_image_is_allowed(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, _epoch_source(3))
  _image_tree(tmp_path, monkeypatch, _epoch_source(2))

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 0


def test_served_missing_marker_with_image_marker_is_refused(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  _image_tree(tmp_path, monkeypatch, _epoch_source(2))

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_non_numeric_served_marker_with_image_marker_is_refused(
  tmp_path, monkeypatch
):
  _served_tree(tmp_path, monkeypatch, _epoch_source("'two'"))
  _image_tree(tmp_path, monkeypatch, _epoch_source(2))

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_image_without_marker_fails_open(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  _image_tree(tmp_path, monkeypatch, "VALUE = 'image'\n")

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 0


def test_unreadable_image_copy_fails_open(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  # No image identity_broker.py at the configured directory: cannot prove behind.
  _image_tree(tmp_path, monkeypatch, None)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 0


def test_exec_uses_the_same_validated_served_path(tmp_path, monkeypatch):
  target = _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  invoked = {}

  def execv(executable, argv):
    invoked.update(executable=executable, argv=argv)
    raise OSError("stop after capture")

  monkeypatch.setattr(launcher.os, "execv", execv)

  assert launcher.main(["launcher.py", "identity_broker"]) == 1
  assert invoked["argv"][-1] == str(target)


# --- MOBIUS_AGENT_SUDO=0: root must not run agent-writable code -------------
#
# The loader is frozen and root-owned, but /data/platform belongs to the agent
# user. With the operator kill switch on, root runs the image's broker instead.

def _capture_exec(monkeypatch):
  invoked = {}

  def execv(executable, argv):
    invoked.update(executable=executable, argv=argv)
    raise OSError("stop after capture")

  monkeypatch.setattr(launcher.os, "execv", execv)
  return invoked


def _trust_owner(monkeypatch, trusted: bool = True):
  """Pretend root is this test's uid (or, with trusted=False, somebody else)."""
  uid = os.getuid()
  monkeypatch.setattr(
    launcher, "ROOT_UID", uid if trusted else uid + 1, raising=False,
  )


def test_sudo_off_starts_the_image_broker_not_the_served_one(
  tmp_path, monkeypatch
):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  image = _image_tree(tmp_path, monkeypatch, "VALUE = 'image'\n")
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")
  _trust_owner(monkeypatch)
  invoked = _capture_exec(monkeypatch)

  assert launcher.main(["launcher.py", "identity_broker"]) == 1
  assert invoked["argv"][-1] == str(image / "identity_broker.py")


def test_sudo_on_still_starts_the_served_broker(tmp_path, monkeypatch):
  target = _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  _image_tree(tmp_path, monkeypatch, "VALUE = 'image'\n")
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "1")
  _trust_owner(monkeypatch, trusted=False)
  invoked = _capture_exec(monkeypatch)

  assert launcher.main(["launcher.py", "identity_broker"]) == 1
  assert invoked["argv"][-1] == str(target)


def test_sudo_off_refuses_an_image_copy_root_does_not_own(
  tmp_path, monkeypatch
):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  _image_tree(tmp_path, monkeypatch, "VALUE = 'image'\n")
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")
  _trust_owner(monkeypatch, trusted=False)
  invoked = _capture_exec(monkeypatch)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1
  assert launcher.main(["launcher.py", "identity_broker"]) == 1
  assert invoked == {}


def test_sudo_off_refuses_a_group_writable_image_copy(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  image = _image_tree(tmp_path, monkeypatch, "VALUE = 'image'\n")
  (image / "identity_broker.py").chmod(0o664)
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")
  _trust_owner(monkeypatch)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_sudo_off_refuses_a_writable_image_directory(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  image = _image_tree(tmp_path, monkeypatch, "VALUE = 'image'\n")
  image.chmod(0o777)
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")
  _trust_owner(monkeypatch)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_sudo_off_refuses_a_missing_or_symlinked_image_copy(
  tmp_path, monkeypatch
):
  _served_tree(tmp_path, monkeypatch, "VALUE = 'served'\n")
  image = _image_tree(tmp_path, monkeypatch, None)
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")
  _trust_owner(monkeypatch)
  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1

  elsewhere = tmp_path / "elsewhere.py"
  elsewhere.write_text("VALUE = 'x'\n", encoding="utf-8")
  (image / "identity_broker.py").symlink_to(elsewhere)
  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_sudo_off_refuses_a_served_platform_ahead_of_the_image_broker(
  tmp_path, monkeypatch
):
  # The served backend may need routes only the newer served broker has; the
  # image broker cannot provide them, so the whole boot uses the baked platform.
  _served_tree(tmp_path, monkeypatch, _epoch_source(3))
  _image_tree(tmp_path, monkeypatch, _epoch_source(2))
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")
  _trust_owner(monkeypatch)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 1


def test_sudo_off_accepts_matching_epochs(tmp_path, monkeypatch):
  _served_tree(tmp_path, monkeypatch, _epoch_source(2))
  _image_tree(tmp_path, monkeypatch, _epoch_source(2))
  monkeypatch.setenv("MOBIUS_AGENT_SUDO", "0")
  _trust_owner(monkeypatch)

  assert launcher.main(["launcher.py", "--check", "identity_broker"]) == 0


@pytest.mark.parametrize("value", [None, "", "0", "1", "00", " 0", "true"])
def test_activation_and_provenance_read_the_kill_switch_like_the_launcher(
  monkeypatch, value,
):
  """The updater's answers (activation level, served-module provenance) must
  follow the same source choice as boot. The frozen launcher cannot import app
  code, so this pins the app's copy of the one-line switch reading to it."""
  from app import platform_activation

  monkeypatch.delenv("MOBIUS_AGENT_SUDO", raising=False)
  if value is not None:
    monkeypatch.setenv("MOBIUS_AGENT_SUDO", value)

  assert platform_activation.agent_root_disabled() == launcher.agent_root_disabled()
