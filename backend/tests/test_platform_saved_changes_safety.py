"""Return and Restore never lose the owner's work, on real Git checkouts.

Each test reads the working files byte for byte, with their executable bit,
symlinks, deletions, binary and oddly named files, and checks one promise:
a Return followed by a Restore gives back exactly what the owner had; a
failure at any step leaves every change where it was or, past the point of
no return, whole in the saved set, which is never lost; edits made while
either runs are kept; saved sets do not affect each other; and refusals and
Delete change nothing else.
"""

import os
import stat
from contextlib import contextmanager

import pytest

from app import platform_update as pu, platform_version
from .test_platform_channel import published  # noqa: F401 (fixture)
from .test_platform_update import (  # noqa: F401 (fixtures)
  _MAIN_PY, _advance_origin, _checkout_state, _git, _local_commit, clone_env,
)


@pytest.fixture(autouse=True)
def _no_frontend_toolchain(monkeypatch):
  """Frontend sources are part of the work; the build itself is stubbed."""
  monkeypatch.setattr(pu, "_rebuild_frontend", lambda repo, result: None)


# ── Reading the owner's work ──────────────────────────────────────────────

def _files(platform) -> dict:
  """Every file that is not ignored: its bytes and executable bit, or a
  symlink's target. Deleted tracked files are absent."""
  listed = _git(platform, "ls-files", "-z", "-co", "--exclude-standard").stdout.split("\0")
  found = {}
  for rel in sorted(set(filter(None, listed))):
    path = platform / rel
    if path.is_symlink():
      found[rel] = ("link", os.readlink(path))
    elif path.is_file():
      found[rel] = ("file", bool(path.stat().st_mode & stat.S_IXUSR), path.read_bytes())
  return found


def _head(platform) -> str:
  return _git(platform, "rev-parse", "HEAD").stdout.strip()


def _tree(platform, rev="HEAD") -> str:
  return _git(platform, "rev-parse", f"{rev}^{{tree}}").stdout.strip()


def _saved(platform) -> dict:
  return dict(pu._saved_refs(platform))


_BOOKKEEPING = (pu._PRE_UPDATE_REF, pu._CONFLICT_RIGHT_REF, pu._CONFLICT_MERGED_REF)


def _state(platform) -> dict:
  """``_checkout_state`` plus every file's bytes. The updater's undo ref for
  a replaced commit chain and its last parked conflict's inputs are its own
  bookkeeping, not the owner's work."""
  state = _checkout_state(platform)
  state["refs"] = "\n".join(
    line for line in state["refs"].splitlines() if not line.startswith(_BOOKKEEPING)
  )
  state["files"] = _files(platform)
  return state


def _return(platform):
  local = platform_version.version_view(platform)["local"]
  return pu.return_to_release(
    platform, head=local["head_sha"], comparison=local["comparison_sha"], tree=local["tree_sha"],
  )


BINARY = bytes(range(256)) * 8


def _owner_work(platform, tag: str = "") -> None:
  """Commits, then uncommitted edits of every kind on top of them."""
  _local_commit(platform, edits={
    f"backend/app/local{tag}.py": f"LOCAL = {tag!r}\n",
    f"docs/guide{tag}.md": "# Guide\n\nRead me.\n",
  }, msg=f"local work {tag}".strip())
  _local_commit(platform, edits={
    f"frontend/src/widget{tag}.js": "export const widget = 1;\n",
  }, msg=f"frontend work {tag}".strip())
  # Uncommitted: an edit, a deletion, a mode change and new files.
  (platform / "backend/app/foo.py").write_text(f"VALUE = 'edited {tag}'\n")
  (platform / f"docs/guide{tag}.md").unlink()
  os.chmod(platform / "backend/app/providers.py", 0o755)
  new = platform / f"scratch{tag}"
  (new / "deep/er").mkdir(parents=True)
  (new / "deep/er/blob.bin").write_bytes(BINARY)
  (new / "run.sh").write_text("#!/bin/sh\necho hi\n")
  os.chmod(new / "run.sh", 0o755)
  (new / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
  (new / "no-newline.txt").write_bytes(b"no newline at the end")
  (new / "empty.txt").write_bytes(b"")
  (new / "Überblick ünïcode & spaces.txt").write_text("grüße\n", encoding="utf-8")
  os.symlink(f"../backend/app/local{tag}.py", new / "link.py")


def _ignored(platform) -> None:
  (platform / "frontend/dist/kept.txt").write_text("ignored, never touched\n")


# ── Round trips ───────────────────────────────────────────────────────────

def test_return_then_restore_gives_back_every_byte(clone_env, published):
  _origin, platform = clone_env
  installed = _head(platform)
  installed_files = _files(platform)
  _owner_work(platform)
  _ignored(platform)
  work = _files(platform)
  tree = platform_version.version_view(platform)["local"]["tree_sha"]

  name = _return(platform)["saved"]

  assert _head(platform) == installed and _files(platform) == installed_files
  assert (platform / "frontend/dist/kept.txt").read_text() == "ignored, never touched\n"
  assert _tree(platform, _saved(platform)[name]) == tree

  assert pu.restore_saved_changes(name, platform)["state"] == "restored"

  assert _files(platform) == work
  assert _tree(platform) == tree
  assert (platform / "frontend/dist/kept.txt").read_text() == "ignored, never touched\n"
  assert pu.recorded_upstream_sha(platform) == installed
  assert not pu.RECONCILE_PRE_FLAG.exists() and not pu.CONFLICT_FLAG.exists()


def test_many_cycles_each_give_back_exactly_what_was_saved(clone_env, published):
  _origin, platform = clone_env
  installed = _head(platform)
  installed_files = _files(platform)
  kept: dict[str, tuple[str, dict]] = {}  # name -> (commit, files)

  for cycle in range(3):
    # Each cycle builds on the last restore, then adds work of its own.
    _owner_work(platform, tag=str(cycle))
    work = _files(platform)

    name = _return(platform)["saved"]

    assert _head(platform) == installed and _files(platform) == installed_files
    # Earlier sets are untouched by later ones.
    assert {n: c for n, (c, _f) in kept.items()} == {
      n: c for n, c in _saved(platform).items() if n != name
    }
    kept[name] = (_saved(platform)[name], work)
    assert pu.restore_saved_changes(name, platform)["state"] == "restored"
    assert _files(platform) == work

  # Every set still restores to exactly its own bytes from a clean start.
  for name, (commit, work) in kept.items():
    _return(platform)
    pu.delete_saved_changes(pu._saved_refs(platform)[0][0], platform)
    assert _files(platform) == installed_files
    assert pu.restore_saved_changes(name, platform)["state"] == "restored"
    assert _files(platform) == work
    assert _saved(platform)[name] == commit


def test_return_then_update_then_restore_keeps_both(clone_env, published):
  origin, platform = clone_env
  installed = _files(platform)
  _owner_work(platform)
  work = _files(platform)
  name = _return(platform)["saved"]
  newer = _advance_origin(origin, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_C = 3", "LINE_C = 300"),
    "backend/app/upstream.py": "UPSTREAM = 1\n",
  })
  assert pu.reconcile_clone(platform).status == "updated"
  assert _head(platform) == newer
  updated = _files(platform)

  result = pu.restore_saved_changes(name, platform)

  assert result["state"] == "restored"
  now = _files(platform)
  # Every path is the owner's version where they changed it, the update's
  # where it changed it, and as installed elsewhere; deletions stay deleted.
  ours = {path for path in set(work) | set(installed) if work.get(path) != installed.get(path)}
  theirs = {path for path in set(updated) | set(installed) if updated.get(path) != installed.get(path)}
  assert not ours & theirs
  expected = {**installed, **{p: updated.get(p) for p in theirs}, **{p: work.get(p) for p in ours}}
  assert now == {path: entry for path, entry in expected.items() if entry is not None}
  assert not (platform / "docs/guide.md").exists()
  assert pu.recorded_upstream_sha(platform) == newer
  assert _git(platform, "merge-base", "--is-ancestor", newer, "HEAD", check=False).returncode == 0


# ── Failures at every step ────────────────────────────────────────────────

def _raise(*_args, **_kwargs):
  raise RuntimeError("injected")


def _after(name):
  """Run the real step, then fail."""
  real = getattr(pu, name)

  def step(*args, **kwargs):
    real(*args, **kwargs)
    raise RuntimeError("injected after")

  return step


def _fail_saved_ref(monkeypatch):
  real = pu._git

  def git(*args, **kwargs):
    if args[:1] == ("update-ref",) and args[1].startswith(pu._SAVED_PREFIX) and "-d" not in args:
      raise RuntimeError("injected: disk full")
    return real(*args, **kwargs)

  monkeypatch.setattr(pu, "_git", git)


def _saved_tree_differs(monkeypatch):
  real = pu._commit_tree_oid
  monkeypatch.setattr(pu, "_commit_tree_oid", lambda repo, rev: (
    "0" * 40 if str(rev).startswith(pu._SAVED_PREFIX) else real(repo, rev)
  ))


# Before the checkout moves, a failure puts everything back exactly; past it,
# the saved set holds it all and is kept.
RETURN_FAILURES = {
  "journal": (lambda mp: mp.setattr(pu, "_write_reconcile_pre", _raise), "unchanged"),
  "saved ref": (_fail_saved_ref, "unchanged"),
  "saved ref check": (_saved_tree_differs, "unchanged"),
  "local tests": (lambda mp: mp.setattr(pu, "_check_local_tests", _raise), "unchanged"),
  "checkout": (lambda mp: mp.setattr(pu, "_activate_candidate", _raise), "unchanged"),
  "after checkout": (lambda mp: mp.setattr(pu, "_activate_candidate", _after("_activate_candidate")), "saved"),
  "startup check fails": (lambda mp: mp.setattr(pu, "_import_probe", lambda repo: (False, "boom")), "unchanged"),
  "startup check crashes": (lambda mp: mp.setattr(pu, "_import_probe", _raise), "saved"),
  "frontend build": (lambda mp: mp.setattr(pu, "_rebuild_frontend", _raise), "unchanged"),
  "upstream marker": (lambda mp: mp.setattr(pu, "_set_upstream", _raise), "saved"),
  "activation record": (lambda mp: mp.setattr(pu, "_record_update_activation", _raise), "done"),
}


@pytest.mark.parametrize("step", RETURN_FAILURES)
def test_a_return_failing_at_any_step_loses_nothing(clone_env, published, monkeypatch, step):
  _origin, platform = clone_env
  installed = _head(platform)
  _owner_work(platform)
  work = _files(platform)
  tree = platform_version.version_view(platform)["local"]["tree_sha"]
  before = _state(platform)
  inject, outcome = RETURN_FAILURES[step]

  with monkeypatch.context() as mp:
    inject(mp)
    if outcome == "done":
      assert _return(platform)["activation"] is None
    else:
      with pytest.raises(pu.PlatformUpdateError):
        _return(platform)

  if outcome == "unchanged":
    assert _state(platform) == before
    assert _saved(platform) == {}
    return
  # Past the checkout: the work is whole in the one saved set.
  [(name, commit)] = pu._saved_refs(platform)
  assert _tree(platform, commit) == tree
  if pu.RECONCILE_PRE_FLAG.exists():
    # The new checkout was never proven, so the journal stays for the next
    # boot, which puts the work back on disk as well.
    assert _tree(platform, pu._read_reconcile_pre()[0]) == tree
    pu.boot_guard_clean_served_tree(platform)
    assert not pu.RECONCILE_PRE_FLAG.exists()
    assert _files(platform) == work
    assert _saved(platform) == {name: commit}
    return
  assert _head(platform) == installed
  assert pu.restore_saved_changes(name, platform)["state"] == "restored"
  assert _files(platform) == work


RESTORE_FAILURES = {
  "journal": (lambda mp: mp.setattr(pu, "_write_reconcile_pre", _raise), "unchanged"),
  "merge": (lambda mp: mp.setattr(pu, "_final_tree_merge", _raise), "unchanged"),
  "candidate": (lambda mp: mp.setattr(pu, "_merged_candidate", _raise), "unchanged"),
  "local tests": (lambda mp: mp.setattr(pu, "_check_local_tests", _raise), "unchanged"),
  "checkout": (lambda mp: mp.setattr(pu, "_activate_candidate", _raise), "unchanged"),
  "after checkout": (lambda mp: mp.setattr(pu, "_activate_candidate", _after("_activate_candidate")), "landed"),
  "startup check fails": (lambda mp: mp.setattr(pu, "_import_probe", lambda repo: (False, "boom")), "unchanged"),
  "startup check crashes": (lambda mp: mp.setattr(pu, "_import_probe", _raise), "landed"),
  "frontend build": (lambda mp: mp.setattr(pu, "_rebuild_frontend", _raise), "unchanged"),
  "activation record": (lambda mp: mp.setattr(pu, "_record_update_activation", _raise), "done"),
}


@pytest.mark.parametrize("step", RESTORE_FAILURES)
def test_a_restore_failing_at_any_step_loses_nothing(clone_env, published, monkeypatch, step):
  _origin, platform = clone_env
  _owner_work(platform)
  work = _files(platform)
  name = _return(platform)["saved"]
  saved = _saved(platform)
  # Edits made after Return, live while the restore runs.
  (platform / "live.txt").write_text("made after Return\n")
  (platform / "backend/app/main.py").write_text(_MAIN_PY + "# live\n")
  before = _state(platform)
  inject, outcome = RESTORE_FAILURES[step]

  with monkeypatch.context() as mp:
    inject(mp)
    if outcome == "done":
      result = pu.restore_saved_changes(name, platform)
      assert result["state"] == "restored" and result["activation"] is None
    else:
      with pytest.raises(pu.PlatformUpdateError) as raised:
        pu.restore_saved_changes(name, platform)
      if outcome == "unchanged":
        assert str(raised.value) in {"local_changes_checkout_refused", "restore_rolled_back"}
      else:
        assert str(raised.value) == "restore_incomplete"

  # The saved set is never touched, whatever happened.
  assert _saved(platform) == saved
  assert not pu.CONFLICT_FLAG.exists()
  if outcome == "unchanged":
    assert _state(platform) == before
    return
  if pu.RECONCILE_PRE_FLAG.exists():
    # The new checkout was never proven: the next boot puts back what ran.
    pu.boot_guard_clean_served_tree(platform)
    assert not pu.RECONCILE_PRE_FLAG.exists()
    assert _files(platform) == before["files"]
    assert _head(platform) == before["head"].split()[0]
    return
  # It landed before the failure: the saved work is there, and so are the
  # live edits.
  now = _files(platform)
  assert now["live.txt"] == ("file", False, b"made after Return\n")
  assert now["backend/app/main.py"][2] == (_MAIN_PY + "# live\n").encode()
  assert {path: now.get(path) for path in work if path != "backend/app/main.py"} == {
    path: work[path] for path in work if path != "backend/app/main.py"
  }


# ── Edits made while Return or Restore runs ───────────────────────────────

@contextmanager
def _chat_writes_during(monkeypatch, step: str, writes: dict):
  real = getattr(pu, step)

  def during(*args, **kwargs):
    for path, content in writes.items():
      path.write_text(content)
    return real(*args, **kwargs)

  with monkeypatch.context() as mp:
    mp.setattr(pu, step, during)
    yield


@pytest.mark.parametrize("probe_ok", [True, False])
def test_files_a_chat_writes_while_return_runs_are_kept(clone_env, published, monkeypatch, probe_ok):
  _origin, platform = clone_env
  _owner_work(platform)
  work = _files(platform)
  if not probe_ok:
    monkeypatch.setattr(pu, "_import_probe", lambda repo: (False, "boom"))

  # After the checkout moved, during the startup check.
  with _chat_writes_during(monkeypatch, "_import_probe", {
    platform / "chat.txt": "written by a chat\n",
    platform / "backend/app/main.py": _MAIN_PY + "# a chat's edit\n",
  }):
    if probe_ok:
      _return(platform)
    else:
      with pytest.raises(pu.PlatformUpdateError, match="^return_rolled_back$"):
        _return(platform)

  now = _files(platform)
  assert now["chat.txt"] == ("file", False, b"written by a chat\n")
  assert now["backend/app/main.py"][2].endswith(b"# a chat's edit\n")
  if not probe_ok:
    # Rolled back: the owner's work is back too, next to the chat's writes.
    assert {path: now.get(path) for path in work if path != "backend/app/main.py"} == {
      path: work[path] for path in work if path != "backend/app/main.py"
    }
    assert _saved(platform) == {}


def test_files_a_chat_writes_while_restore_runs_are_kept(clone_env, published, monkeypatch):
  _origin, platform = clone_env
  _owner_work(platform)
  work = _files(platform)
  name = _return(platform)["saved"]

  with _chat_writes_during(monkeypatch, "_import_probe", {
    platform / "chat.txt": "written by a chat\n",
    platform / "backend/app/main.py": _MAIN_PY + "# a chat's edit\n",
  }):
    assert pu.restore_saved_changes(name, platform)["state"] == "restored"

  now = _files(platform)
  assert now["chat.txt"] == ("file", False, b"written by a chat\n")
  assert now["backend/app/main.py"][2].endswith(b"# a chat's edit\n")
  assert {path: now.get(path) for path in work if path != "backend/app/main.py"} == {
    path: work[path] for path in work if path != "backend/app/main.py"
  }
  status = _git(platform, "status", "--porcelain").stdout
  assert " M backend/app/main.py" in status and "?? chat.txt" in status


# ── Saved sets are independent ────────────────────────────────────────────

def test_saved_sets_do_not_affect_each_other(clone_env, published):
  _origin, platform = clone_env
  installed_files = _files(platform)
  _local_commit(platform, edits={"a.txt": "A\n"}, msg="change A")
  (platform / "a-draft.txt").write_text("A draft\n")
  first = _return(platform)["saved"]
  _local_commit(platform, edits={"b.txt": "B\n"}, msg="change B")
  (platform / "b-draft.txt").write_text("B draft\n")
  second = _return(platform)["saved"]
  saved = _saved(platform)

  assert pu.restore_saved_changes(second, platform)["state"] == "restored"

  assert {path for path in _files(platform)} - set(installed_files) == {"b.txt", "b-draft.txt"}
  statuses = {listed["name"]: listed["status"] for listed in pu.saved_change_sets(platform)}
  assert statuses == {first: "ready", second: "included"}
  pu.delete_saved_changes(second, platform)
  assert _saved(platform) == {first: saved[first]}

  assert pu.restore_saved_changes(first, platform)["state"] == "restored"

  assert {path for path in _files(platform)} - set(installed_files) == {
    "a.txt", "a-draft.txt", "b.txt", "b-draft.txt",
  }


def test_two_sets_that_overlap_park_and_cancel_back_to_the_first(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={"shared.txt": "first\n"}, msg="first")
  first = _return(platform)["saved"]
  _local_commit(platform, edits={"shared.txt": "second\n"}, msg="second")
  second = _return(platform)["saved"]
  saved = _saved(platform)
  assert pu.restore_saved_changes(first, platform)["state"] == "restored"
  restored = _state(platform)

  result = pu.restore_saved_changes(second, platform)

  assert result["state"] == "conflict" and result["conflict_paths"] == ["shared.txt"]
  assert (platform / "shared.txt").read_text() == "first\n"
  pu.cancel_unfinished_update(platform)
  assert _state(platform) == restored
  assert _saved(platform) == saved


# ── Conflicts: park, cancel, finish ───────────────────────────────────────

def _parked(origin, platform) -> tuple[str, str]:
  _local_commit(platform, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'LOCAL'"),
  })
  (platform / "notes.txt").write_text("saved draft\n")
  name = _return(platform)["saved"]
  _advance_origin(origin, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'UPSTREAM'"),
  })
  assert pu.reconcile_clone(platform).status == "updated"
  served = _head(platform)
  (platform / "live.txt").write_text("live before the restore\n")
  assert pu.restore_saved_changes(name, platform)["state"] == "conflict"
  return name, served


def test_cancelling_a_parked_restore_keeps_edits_made_while_it_waited(clone_env, published):
  origin, platform = clone_env
  name, served = _parked(origin, platform)
  saved = _saved(platform)
  (platform / "while-parked.txt").write_text("a chat kept working\n")
  before = _state(platform)

  pu.cancel_unfinished_update(platform)

  assert _head(platform) == served
  assert _files(platform) == before["files"]
  assert _saved(platform) == saved
  assert not pu.CONFLICT_FLAG.exists()
  # The set restores again later, and parks again until resolved.
  assert pu.restore_saved_changes(name, platform)["state"] == "conflict"


def test_a_finish_that_fails_its_startup_check_changes_nothing(clone_env, published, monkeypatch):
  origin, platform = clone_env
  name, served = _parked(origin, platform)
  saved = _saved(platform)
  flag = pu._read_conflict_flag()
  worktree = pu._parked_worktree(platform, flag["overlay"])
  (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
  _git(worktree, "add", "backend/app/main.py")
  live = _files(platform)

  with monkeypatch.context() as mp:
    mp.setattr(pu, "_import_probe", lambda repo: (False, "boom"))
    assert pu.continue_platform_overlay_update(platform) == "rolled_back"

  assert _head(platform) == served
  assert _files(platform) == live
  assert _saved(platform) == saved
  # Nothing was updated, so no failed update is reported, and nothing waits.
  assert not pu.ROLLED_BACK_FLAG.exists() and not pu.CONFLICT_FLAG.exists()
  assert not pu.RECONCILE_PRE_FLAG.exists()

  # Fixed, it finishes: the saved draft and the answer land, live edits stay.
  assert pu.restore_saved_changes(name, platform)["state"] == "conflict"
  flag = pu._read_conflict_flag()
  worktree = pu._parked_worktree(platform, flag["overlay"])
  (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
  _git(worktree, "add", "backend/app/main.py")
  assert pu.continue_platform_overlay_update(platform) == "updated"
  assert "LINE_A = 'BOTH'" in (platform / "backend/app/main.py").read_text()
  assert (platform / "notes.txt").read_text() == "saved draft\n"
  assert (platform / "live.txt").read_text() == "live before the restore\n"
  assert _saved(platform) == saved


# ── Refusals and Delete change nothing else ───────────────────────────────

def _busy(platform, monkeypatch, name):
  return pu._reconcile_flock()


def _update_parked(platform, monkeypatch, name):
  pu.CONFLICT_FLAG.write_text("a" * 40 + "\n")


def _replacement(platform, monkeypatch, name):
  from app import deployment_control

  monkeypatch.setattr(deployment_control, "host_replacement_open", lambda: True)


def _off_main(platform, monkeypatch, name):
  _git(platform, "checkout", "-q", "-b", "work")


def _gone(platform, monkeypatch, name):
  _git(platform, "update-ref", "-d", f"{pu._SET_ASIDE_PREFIX}/{name}")


@pytest.mark.parametrize(("arrange", "code"), [
  (_busy, "local_changes_busy"),
  (_update_parked, "local_changes_update_in_progress"),
  (_replacement, "local_changes_replacement_in_progress"),
  (_off_main, "platform_source_off_main"),
  (_gone, "saved_changes_missing"),
])
def test_a_refused_restore_changes_nothing(clone_env, published, monkeypatch, arrange, code):
  _origin, platform = clone_env
  _owner_work(platform)
  name = _return(platform)["saved"]
  (platform / "live.txt").write_text("live\n")
  held = arrange(platform, monkeypatch, name)
  before = _state(platform)

  with held or contextmanager(lambda: (yield))():
    with pytest.raises(pu.PlatformUpdateError, match=f"^{code}$"):
      pu.restore_saved_changes(name, platform)

  assert _state(platform) == before


def test_delete_removes_only_that_set(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={"a.txt": "A\n"}, msg="change A")
  first = _return(platform)["saved"]
  _owner_work(platform)
  second = _return(platform)["saved"]
  assert pu.restore_saved_changes(second, platform)["state"] == "restored"
  (platform / "live.txt").write_text("live\n")
  before = _state(platform)
  kept = _saved(platform)[first]

  pu.delete_saved_changes(second, platform)

  after = _state(platform)
  assert after["refs"] == "\n".join(
    line for line in before["refs"].splitlines() if second not in line
  )
  assert {key: value for key, value in after.items() if key != "refs"} == {
    key: value for key, value in before.items() if key != "refs"
  }
  assert _saved(platform) == {first: kept}


@pytest.mark.parametrize("case", ["busy", "missing", "in use"])
def test_a_refused_delete_changes_nothing(clone_env, published, case):
  origin, platform = clone_env
  if case == "in use":
    name, _served = _parked(origin, platform)
  else:
    _owner_work(platform)
    name = _return(platform)["saved"]
  if case == "missing":
    name = name[:-8] + "f" * 8
  before = _state(platform)
  code = {"busy": "local_changes_busy", "missing": "saved_changes_missing", "in use": "saved_changes_in_use"}[case]

  if case == "busy":
    with pu._reconcile_flock():
      with pytest.raises(pu.PlatformUpdateError, match=f"^{code}$"):
        pu.delete_saved_changes(name, platform)
  else:
    with pytest.raises(pu.PlatformUpdateError, match=f"^{code}$"):
      pu.delete_saved_changes(name, platform)

  assert _state(platform) == before


def test_no_saved_set_is_ever_removed_by_updates_or_returns(clone_env, published):
  origin, platform = clone_env
  _owner_work(platform)
  name = _return(platform)["saved"]
  commit = _saved(platform)[name]
  for step in range(3):
    _advance_origin(origin, edits={"backend/app/upstream.py": f"STEP = {step}\n"})
    assert pu.reconcile_clone(platform).status == "updated"
    _local_commit(platform, edits={"backend/app/local.py": f"LOCAL = {step}\n"})
    _return(platform)
  assert _saved(platform)[name] == commit
  assert len(_saved(platform)) == 4
