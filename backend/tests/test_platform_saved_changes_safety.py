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
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager

import pytest

from app import platform_update as pu, platform_version
from .test_platform_channel import published  # noqa: F401 (fixture)
from .test_platform_update import (  # noqa: F401 (fixtures)
  _MAIN_PY, _advance_origin, _boot_image, _bound_late_conflict, _checkout_state, _git,
  _local_commit, clone_env,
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


def _exact(platform) -> dict:
  """Byte for byte what a refusal leaves: HEAD as written (attached or not),
  every ref, the raw index file, the checkout journal, and every working
  file. Read with no Git command that could refresh the index."""
  git_dir = platform / ".git"
  refs = _git(platform, "for-each-ref", "--format=%(refname) %(objectname)").stdout
  return {
    "HEAD": (git_dir / "HEAD").read_bytes(),
    "refs": "\n".join(line for line in refs.splitlines() if not line.startswith(_BOOKKEEPING)),
    "index": (git_dir / "index").read_bytes(),
    "journal": pu.RECONCILE_PRE_FLAG.read_bytes() if pu.RECONCILE_PRE_FLAG.exists() else None,
    "files": _files(platform),
  }


def _return(platform, view=None):
  local = (view or platform_version.version_view(platform))["local"]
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
  # Staged, as an agent's `git add` leaves it: the file and the index agree.
  (platform / f"backend/app/staged{tag}.py").write_text(f"STAGED = {tag!r}\n")
  _git(platform, "add", f"backend/app/staged{tag}.py")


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
  exact = _exact(platform)
  inject, outcome = RETURN_FAILURES[step]

  with monkeypatch.context() as mp:
    inject(mp)
    if outcome == "done":
      assert _return(platform)["activation"] is None
    else:
      with pytest.raises(pu.PlatformUpdateError):
        _return(platform)

  if outcome == "unchanged":
    # The staged edit is still staged: the index is the very file it was.
    assert _exact(platform) == exact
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
  _git(platform, "add", "live.txt")
  before = _state(platform)
  exact = _exact(platform)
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
    assert _exact(platform) == exact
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


def _parked_copy(platform):
  return pu._parked_worktree(platform, pu._read_conflict_flag()["overlay"])


def _resolve_parked(platform):
  """Stage a resolver's answer to the parked restore; returns its copy."""
  worktree = _parked_copy(platform)
  (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
  _git(worktree, "add", "backend/app/main.py")
  return worktree


def test_cancelling_a_restore_never_deletes_a_copy_its_resolver_may_write(clone_env, published):
  """No scan can show the resolver has stopped writing, so Cancel only
  unparks its copy, and no later park or finish touches it."""
  origin, platform = clone_env
  name, _served = _parked(origin, platform)
  first = _parked_copy(platform)
  before = _all_files(first)

  pu.cancel_unfinished_update(platform)

  assert not pu.CONFLICT_FLAG.exists()
  assert _all_files(first) == before
  # The resolver is still at work after the cancel.
  nested = _make_checkout(first / "experiments", committed=False)
  (first / "late.txt").write_text("written after the cancel\n")

  assert pu.restore_saved_changes(name, platform)["state"] == "conflict"
  second = _resolve_parked(platform)
  assert second != first
  assert pu.continue_platform_overlay_update(platform) == "updated"

  assert not second.exists()
  assert _all_files(first / "experiments") == nested
  assert (first / "late.txt").read_text() == "written after the cancel\n"


def test_a_kept_copy_removed_by_hand_frees_its_folder_again(clone_env, published):
  origin, platform = clone_env
  name, _served = _parked(origin, platform)
  first = _parked_copy(platform)
  pu.cancel_unfinished_update(platform)
  shutil.rmtree(first)

  assert pu.restore_saved_changes(name, platform)["state"] == "conflict"
  assert _resolve_parked(platform) == first
  assert pu.continue_platform_overlay_update(platform) == "updated"
  assert not first.exists()


def test_cancelling_an_update_still_refuses_over_a_checkout_in_its_copy(clone_env, published):
  origin, platform = clone_env
  _local_commit(platform, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'LOCAL'"),
  })
  _advance_origin(origin, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'UPSTREAM'"),
  })
  assert pu.reconcile_clone(platform).status == "conflict"
  worktree = _parked_copy(platform)
  nested = _make_checkout(worktree / "experiments", committed=True)

  with pytest.raises(pu.PlatformUpdateError, match="^resolver_nested_checkout$"):
    pu.cancel_unfinished_update(platform)

  assert _all_files(worktree / "experiments") == nested
  assert pu.CONFLICT_FLAG.exists()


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
  exact = _exact(platform)

  with held or contextmanager(lambda: (yield))():
    with pytest.raises(pu.PlatformUpdateError, match=f"^{code}$"):
      pu.restore_saved_changes(name, platform)

  assert _exact(platform) == exact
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


# ── A second action never takes over an unsettled checkout ────────────────

def test_a_second_action_waits_for_the_boot_recovery_a_return_left(clone_env, published, monkeypatch):
  _origin, platform = clone_env
  _owner_work(platform)
  served = _head(platform)
  work = _files(platform)
  # The checkout moved, then the startup check crashed: only boot can prove
  # which tree is on disk, so Return keeps its journal for it.
  with monkeypatch.context() as mp:
    mp.setattr(pu, "_import_probe", _raise)
    with pytest.raises(pu.PlatformUpdateError, match="^return_incomplete$"):
      _return(platform)
  [(name, commit)] = pu._saved_refs(platform)
  journal = pu.RECONCILE_PRE_FLAG.read_bytes()
  exact = _exact(platform)

  for action in (
    lambda: pu.restore_saved_changes(name, platform),
    lambda: _return(platform),
  ):
    with pytest.raises(pu.PlatformUpdateError, match="^local_changes_recovery_owed$"):
      action()
    assert pu.RECONCILE_PRE_FLAG.read_bytes() == journal
    assert _exact(platform) == exact

  pu.boot_guard_clean_served_tree(platform)

  assert not pu.RECONCILE_PRE_FLAG.exists()
  assert _head(platform) == served and _files(platform) == work
  assert _saved(platform) == {name: commit}


# ── Nothing moves before Return or Restore is validated ───────────────────

def _detached_away_from_main(platform) -> None:
  """HEAD detached on one local commit while main holds another."""
  base = _head(platform)
  _local_commit(platform, edits={"backend/app/on_main.py": "MAIN = 1\n"}, msg="on main")
  _git(platform, "checkout", "-q", "--detach", base)
  (platform / "backend/app/detached.py").write_text("DETACHED = 1\n")
  _git(platform, "add", "backend/app/detached.py")
  _git(platform, "commit", "-q", "-m", "on a detached HEAD")


@pytest.mark.parametrize("stale", [False, True], ids=["fresh", "stale"])
def test_return_from_a_detached_head_never_moves_main(clone_env, published, stale):
  _origin, platform = clone_env
  _detached_away_from_main(platform)
  (platform / "draft.txt").write_text("draft\n")
  view = platform_version.version_view(platform)
  if stale:
    (platform / "late.txt").write_text("written after the owner looked\n")
  exact = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^platform_source_off_main$"):
    _return(platform, view)

  assert _exact(platform) == exact
  assert _saved(platform) == {}


def test_restore_onto_a_detached_head_never_moves_main(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={"saved.txt": "saved\n"}, msg="saved work")
  name = _return(platform)["saved"]
  _detached_away_from_main(platform)
  exact = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^platform_source_off_main$"):
    pu.restore_saved_changes(name, platform)

  assert _exact(platform) == exact


def _staged_draft(platform) -> None:
  """A staged version that is neither committed nor the file on disk."""
  (platform / "notes.txt").write_text("staged draft\n")
  _git(platform, "add", "notes.txt")
  (platform / "notes.txt").write_text("working copy\n")


def test_a_stale_return_leaves_a_staged_draft_in_the_index(clone_env, published):
  _origin, platform = clone_env
  _owner_work(platform)
  _staged_draft(platform)
  view = platform_version.version_view(platform)
  (platform / "late.txt").write_text("written after the owner looked\n")
  exact = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^version_changed$"):
    _return(platform, view)

  assert _exact(platform) == exact
  assert _git(platform, "show", ":notes.txt").stdout == "staged draft\n"


@pytest.mark.parametrize("action", ["return", "restore"])
def test_a_staged_draft_no_saved_set_could_hold_is_refused(clone_env, published, action):
  """Return saves the files on disk, so a staged version that differs from
  them would end up in no saved set: both actions refuse while one exists."""
  _origin, platform = clone_env
  _local_commit(platform, edits={"saved.txt": "saved\n"}, msg="saved work")
  name = _return(platform)["saved"] if action == "restore" else None
  _owner_work(platform)
  _staged_draft(platform)
  exact = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^local_changes_staged_version$"):
    if action == "return":
      _return(platform)
    else:
      pu.restore_saved_changes(name, platform)

  assert _exact(platform) == exact


# ── Return saves exactly what the preview read ────────────────────────────

def _true_tree(platform) -> str:
  """The working files hashed from scratch, trusting no stat cache."""
  with tempfile.TemporaryDirectory() as tmp:
    env = {**os.environ, "GIT_INDEX_FILE": f"{tmp}/index"}
    for args in (("add", "-A", "."), ("write-tree",)):
      done = subprocess.run(["git", "-C", str(platform), *args], env=env, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _rewrite_in_the_index_tick(platform, rel: str, content: str) -> None:
  """Rewrite a tracked file as a fast checkout and a fast writer can: the
  same size, in the very tick the index was written. Git then cannot trust
  the file's recorded timestamp and must read it ("racily clean"). The test
  pins both timestamps to one past second, so no real clock decides it;
  ``checkStat minimal`` stands in for a file system too coarse to tell the
  two writes apart."""
  _git(platform, "config", "core.checkStat", "minimal")
  path = platform / rel
  tick = (time.time_ns() // 10**9 - 60) * 10**9
  path.write_text(content.replace("NEW", "OLD"))
  os.utime(path, ns=(tick, tick))
  _git(platform, "add", rel)
  _git(platform, "commit", "-q", "-m", "the version the index records")
  path.write_text(content)
  os.utime(path, ns=(tick, tick))
  os.utime(platform / ".git/index", ns=(tick, tick))


def test_two_previews_read_the_same_tree_and_it_is_the_files_on_disk(clone_env, published):
  _origin, platform = clone_env
  _owner_work(platform)
  _rewrite_in_the_index_tick(platform, "backend/app/foo.py", "VALUE = 'NEW'\n")

  first = platform_version.version_view(platform)["local"]["tree_sha"]
  second = platform_version.version_view(platform)["local"]["tree_sha"]

  assert first == second == _true_tree(platform)


def test_return_after_a_rewrite_in_the_index_tick_saves_what_the_preview_showed(clone_env, published):
  """The hosted repeated-cycle failure: no write between preview and Return,
  yet the preview's tree was not the one Return captured."""
  _origin, platform = clone_env
  _owner_work(platform)
  _rewrite_in_the_index_tick(platform, "backend/app/foo.py", "VALUE = 'NEW'\n")
  view = platform_version.version_view(platform)

  name = _return(platform, view)["saved"]

  assert _tree(platform, _saved(platform)[name]) == view["local"]["tree_sha"]
  assert _git(platform, "show", f"{_saved(platform)[name]}:backend/app/foo.py").stdout == "VALUE = 'NEW'\n"


def _nested_checkout(platform) -> dict:
  """A nested Git checkout with no commit yet, which Git cannot stage."""
  return _make_checkout(platform / "experiments", committed=False)


def _nested_files(platform) -> dict:
  return _all_files(platform / "experiments")


@pytest.mark.parametrize("action", ["return", "restore", "finish"])
def test_a_nested_checkout_with_no_commit_is_refused_before_anything_moves(clone_env, published, action):
  """Git cannot save a nested checkout with no commit, so Return, Restore
  and Finish restore refuse while one is in the checkout, before any
  capture, ref, index or file changes. The preview names it, and Settings
  shows the same refusal instead of offering Return."""
  origin, platform = clone_env
  if action == "finish":
    _parked(origin, platform)
    worktree = pu._parked_worktree(platform, pu._read_conflict_flag()["overlay"])
    (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
    _git(worktree, "add", "backend/app/main.py")
  else:
    if action == "restore":
      _local_commit(platform, edits={"saved.txt": "saved\n"}, msg="saved work")
      name = _return(platform)["saved"]
    _owner_work(platform)
  nested = _nested_checkout(platform)
  view = platform_version.version_view(platform)
  assert view["local"]["left_out"] == ["experiments/"]
  exact, saved = _exact(platform), _saved(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^local_changes_nested_checkout$"):
    if action == "return":
      _return(platform, view)
    elif action == "restore":
      pu.restore_saved_changes(name, platform)
    else:
      pu.continue_platform_overlay_update(platform)

  assert _exact(platform) == exact
  assert _nested_files(platform) == nested
  assert _saved(platform) == saved
  assert _index_files(platform) == ["index"]
  if action == "finish":
    assert pu.CONFLICT_FLAG.exists()  # still parked, to finish or cancel later
  else:
    assert not pu.RECONCILE_PRE_FLAG.exists()


def _make_checkout(path, committed: bool) -> dict:
  """A Git checkout at ``path``, with or without a commit, and every file in
  it, its own Git directory included."""
  path.mkdir(parents=True)
  _git(path, "init", "-q")
  (path / "idea.txt").write_text("not committed yet\n")
  if committed:
    _git(path, "add", "idea.txt")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "idea")
    (path / "idea.txt").write_text("edited, not committed\n")
  return _all_files(path)


def _all_files(path) -> dict:
  return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("place", ["experiments", "frontend/dist/experiments"], ids=["beside the source", "ignored"])
@pytest.mark.parametrize("committed", [False, True], ids=["no commit", "with a commit"])
def test_a_nested_checkout_in_the_resolver_copy_is_never_removed_with_it(
  clone_env, published, committed, place,
):
  """Removing the resolver's copy whole would delete a checkout made inside
  it while the restore waits, its history and uncommitted files with it,
  and no snapshot holds those. Finish refuses and leaves it all."""
  origin, platform = clone_env
  _parked(origin, platform)
  saved = _saved(platform)
  worktree = _resolve_parked(platform)
  kept = _make_checkout(worktree / place, committed)
  exact = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^resolver_nested_checkout$"):
    pu.continue_platform_overlay_update(platform)

  assert _all_files(worktree / place) == kept
  assert _exact(platform) == exact
  assert _saved(platform) == saved
  assert pu.CONFLICT_FLAG.exists()  # still parked, to finish or cancel later


@pytest.mark.parametrize("committed", [False, True], ids=["no commit", "with a commit"])
def test_an_image_revert_stops_rather_than_remove_a_nested_checkout_in_the_resolver(
  clone_env, tmp_path, committed,
):
  """Boot's revert of an image that failed its startup check removes the
  late-edit resolver's copy. A checkout made inside that copy is never
  removed with it: boot stops, journal kept, until it is moved out."""
  origin, platform = clone_env
  record, resolver = _bound_late_conflict(platform, origin, uncommitted=False)
  kept = _make_checkout(resolver / "experiments", committed)
  _boot_image(record["snapshot"])

  with pytest.raises(pu.BootTransactionError):
    pu.settle_prepared_update_for_this_image(platform)

  assert _all_files(resolver / "experiments") == kept
  assert pu.CONFLICT_FLAG.exists() and pu.RECONCILE_PRE_FLAG.exists()
  # Moved out of the copy, the next boot finishes the revert.
  shutil.move(resolver / "experiments", tmp_path / "experiments")
  assert pu.settle_prepared_update_for_this_image(platform) == "reverted"
  assert not resolver.exists()
  assert _all_files(tmp_path / "experiments") == kept


def test_finishing_a_parked_restore_on_a_detached_head_never_moves_main(clone_env, published):
  origin, platform = clone_env
  _name, _served = _parked(origin, platform)
  worktree = pu._parked_worktree(platform, pu._read_conflict_flag()["overlay"])
  (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
  _git(worktree, "add", "backend/app/main.py")
  _detached_away_from_main(platform)
  before = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="platform_source_off_main"):
    pu.continue_platform_overlay_update(platform)

  assert _exact(platform) == before
  assert pu.CONFLICT_FLAG.exists()  # still parked, to finish or cancel later


def test_finishing_a_parked_restore_waits_for_an_owed_boot_recovery(clone_env, published):
  origin, platform = clone_env
  _name, served = _parked(origin, platform)
  worktree = pu._parked_worktree(platform, pu._read_conflict_flag()["overlay"])
  (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
  _git(worktree, "add", "backend/app/main.py")
  # A transition boot has not settled yet: only boot may read its journal.
  pu._write_reconcile_pre(served)
  journal = pu.RECONCILE_PRE_FLAG.read_bytes()
  before = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="^local_changes_recovery_owed$"):
    pu.continue_platform_overlay_update(platform)

  assert pu.RECONCILE_PRE_FLAG.read_bytes() == journal
  assert _exact(platform) == before
  assert pu.CONFLICT_FLAG.exists()


# ── The restore preview is the restore's own plan ─────────────────────────

def test_the_restore_preview_counts_uncommitted_edits_as_restore_does(clone_env, published):
  _origin, platform = clone_env
  _local_commit(platform, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'SAVED'"),
  }, msg="saved line")
  name = _return(platform)["saved"]
  [clean] = pu.saved_change_sets(platform)
  assert clean["conflict_paths"] == [] and [u["state"] for u in clean["units"]] == ["restore"]

  # An uncommitted edit of the same line, read by the next preview.
  (platform / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'LIVE'"))
  [listed] = pu.saved_change_sets(platform)

  assert listed["conflict_paths"] == ["backend/app/main.py"]
  assert [u["state"] for u in listed["units"]] == ["conflict"]
  result = pu.restore_saved_changes(name, platform)
  assert result["state"] == "conflict"
  assert result["conflict_paths"] == listed["conflict_paths"]
  assert (platform / "backend/app/main.py").read_text() == _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'LIVE'")


# ── Boot recovery finishes whatever Return left ───────────────────────────

def test_boot_stops_rather_than_lose_a_nested_checkout_made_after_a_return_stopped(
  clone_env, published, monkeypatch, tmp_path,
):
  """Return refuses while a nested checkout with no commit is there, but one
  can appear after Return stopped. Boot recovery cannot save it, so it stops,
  journal and saved set kept, and recovers once it is moved out."""
  _origin, platform = clone_env
  _owner_work(platform)
  served = _head(platform)
  work = _files(platform)
  with monkeypatch.context() as mp:
    mp.setattr(pu, "_import_probe", _raise)
    with pytest.raises(pu.PlatformUpdateError, match="^return_incomplete$"):
      _return(platform)
  [(name, commit)] = pu._saved_refs(platform)
  journal = pu.RECONCILE_PRE_FLAG.read_bytes()
  nested = _nested_checkout(platform)

  with pytest.raises(Exception):
    pu.boot_guard_clean_served_tree(platform)

  assert pu.RECONCILE_PRE_FLAG.read_bytes() == journal
  assert _nested_files(platform) == nested
  assert _saved(platform) == {name: commit}
  shutil.move(platform / "experiments", tmp_path / "experiments")
  pu.boot_guard_clean_served_tree(platform)
  assert not pu.RECONCILE_PRE_FLAG.exists()
  assert _head(platform) == served and _files(platform) == work
  assert _saved(platform) == {name: commit}


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_boot_recovers_a_return_that_died_right_after_moving_the_branch(clone_env, published, monkeypatch):
  """A real process death, not an exception: no cleanup runs. Nothing the
  dead Return held may stop the next boot from putting the checkout back."""
  _origin, platform = clone_env
  _owner_work(platform)
  served = _head(platform)
  work = _files(platform)
  real = pu._git

  def git(*args, **kwargs):
    done = real(*args, **kwargs)
    if args[:2] == ("update-ref", "refs/heads/main") and args[3:4] == (served,):
      os._exit(17)  # dies the moment the branch moved
    return done

  view = platform_version.version_view(platform)
  child = os.fork()
  if child == 0:
    try:
      monkeypatch.setattr(pu, "_git", git)
      _return(platform, view)
    finally:
      os._exit(1)
  deadline = time.monotonic() + 120
  while not (ended := os.waitpid(child, os.WNOHANG))[0]:
    if time.monotonic() > deadline:
      os.kill(child, 9)
      os.waitpid(child, 0)
      pytest.fail("the Return process neither died nor finished")
    time.sleep(0.05)
  assert os.waitstatus_to_exitcode(ended[1]) == 17
  assert pu.RECONCILE_PRE_FLAG.exists() and _head(platform) != served

  pu.boot_guard_clean_served_tree(platform)

  assert not pu.RECONCILE_PRE_FLAG.exists()
  assert not (platform / ".git/index.lock").exists()
  assert _head(platform) == served and _files(platform) == work


def test_staging_made_while_return_moves_the_branch_is_kept(clone_env, published, monkeypatch):
  """Git's index lock is not held while the branch moves, so another writer
  can stage then: Return finds the index changed, puts the branch back and
  refuses, and the new staging stays."""
  _origin, platform = clone_env
  _owner_work(platform)
  view = platform_version.version_view(platform)
  before = _exact(platform)
  real = pu._write_reconcile_pre

  def staged_meanwhile(*args, **kwargs):
    real(*args, **kwargs)
    (platform / "late.txt").write_text("staged by another writer\n")
    _git(platform, "add", "late.txt")

  with monkeypatch.context() as mp:
    mp.setattr(pu, "_write_reconcile_pre", staged_meanwhile)
    with pytest.raises(pu.PlatformUpdateError, match="^local_changes_busy$"):
      _return(platform, view)

  after = _exact(platform)
  assert {key: after[key] for key in ("HEAD", "refs", "journal")} == {
    key: before[key] for key in ("HEAD", "refs", "journal")
  }
  assert after["files"] == {**before["files"], "late.txt": ("file", False, b"staged by another writer\n")}
  assert _git(platform, "show", ":late.txt").stdout == "staged by another writer\n"
  assert _git(platform, "show", ":backend/app/staged.py").stdout == "STAGED = ''\n"
  assert _saved(platform) == {}


# ── What the index stages is kept or refused, never flattened ─────────────

@pytest.mark.parametrize("case", [
  "intent to add only", "staged empty file changed on disk",
  "staged empty executable made plain", "staged deletion of a file on disk",
])
def test_only_intent_to_add_is_exempt_from_the_staged_version_check(clone_env, published, case):
  """``git add -N`` stages no version, so Return saves the file. A staged
  empty file is a real version, and so is a staged deletion: when the file
  on disk differs, no saved set could hold it, and Return refuses."""
  _origin, platform = clone_env
  _owner_work(platform)
  (platform / "intended.txt").write_text("only intended\n")
  _git(platform, "add", "-N", "intended.txt")
  tool = platform / "tool.sh"
  if case.startswith("staged empty"):
    tool.write_bytes(b"")
    os.chmod(tool, 0o755)
    _git(platform, "add", "tool.sh")
    if case == "staged empty file changed on disk":
      tool.write_text("#!/bin/sh\necho changed\n")
    else:
      os.chmod(tool, 0o644)
  elif case == "staged deletion of a file on disk":
    _git(platform, "rm", "-q", "--cached", "backend/app/main.py")
  exact = _exact(platform)

  if case == "intent to add only":
    name = _return(platform)["saved"]
    assert _git(platform, "show", f"{_saved(platform)[name]}:intended.txt").stdout == "only intended\n"
    return
  with pytest.raises(pu.PlatformUpdateError, match="^local_changes_staged_version$"):
    _return(platform)
  assert _exact(platform) == exact


# ── A cherry-pick, revert or rebase owns the checkout until it ends ───────

def _cherry_pick_resolved(platform) -> None:
  """A cherry-pick stopped at a conflict, resolved and staged: no unmerged
  entry is left, but Git still owns the checkout (``CHERRY_PICK_HEAD``)."""
  _git(platform, "branch", "side")
  _local_commit(platform, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'MAIN'"),
  }, msg="on main")
  _git(platform, "checkout", "-q", "side")
  _local_commit(platform, edits={
    "backend/app/main.py": _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'SIDE'"),
  }, msg="on side")
  side = _head(platform)
  _git(platform, "checkout", "-q", "main")
  assert _git(platform, "cherry-pick", side, check=False).returncode != 0
  (platform / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
  _git(platform, "add", "backend/app/main.py")
  assert (platform / ".git/CHERRY_PICK_HEAD").exists()


@pytest.mark.parametrize("action", ["return", "restore", "finish"])
def test_a_cherry_pick_in_progress_is_left_alone(clone_env, published, action):
  origin, platform = clone_env
  if action == "finish":
    _parked(origin, platform)
    worktree = pu._parked_worktree(platform, pu._read_conflict_flag()["overlay"])
    (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
    _git(worktree, "add", "backend/app/main.py")
  elif action == "restore":
    _local_commit(platform, edits={"saved.txt": "saved\n"}, msg="saved work")
    name = _return(platform)["saved"]
  _cherry_pick_resolved(platform)
  exact = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="local_changes_unfinished_merge"):
    if action == "return":
      _return(platform)
    elif action == "restore":
      pu.restore_saved_changes(name, platform)
    else:
      pu.continue_platform_overlay_update(platform)

  assert _exact(platform) == exact
  assert _git(platform, "show", ":backend/app/main.py").stdout == _MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'")
  if action == "finish":
    assert pu.CONFLICT_FLAG.exists()  # still parked, to finish or cancel later


# ── Putting the index back puts back its timestamp ────────────────────────

def test_a_return_that_changes_nothing_leaves_the_next_preview_reading_the_disk(clone_env, published, monkeypatch):
  """Git trusts an index entry recorded before the index's own time. The
  index put back after a refusal keeps its old time, so a rewrite made in
  that tick is still read from disk by the next preview."""
  _origin, platform = clone_env
  _owner_work(platform)
  _rewrite_in_the_index_tick(platform, "backend/app/foo.py", "VALUE = 'NEW'\n")
  view = platform_version.version_view(platform)
  assert view["local"]["tree_sha"] == _true_tree(platform)
  exact = _exact(platform)

  with monkeypatch.context() as mp:
    _saved_tree_differs(mp)
    with pytest.raises(pu.PlatformUpdateError, match="^version_changed$"):
      _return(platform, view)

  assert _exact(platform) == exact
  assert platform_version.version_view(platform)["local"]["tree_sha"] == _true_tree(platform)


# ── Finishing a parked restore happens on main only ───────────────────────

def test_finishing_a_parked_restore_on_another_branch_changes_nothing(clone_env, published):
  origin, platform = clone_env
  _parked(origin, platform)
  worktree = pu._parked_worktree(platform, pu._read_conflict_flag()["overlay"])
  (worktree / "backend/app/main.py").write_text(_MAIN_PY.replace("LINE_A = 1", "LINE_A = 'BOTH'"))
  _git(worktree, "add", "backend/app/main.py")
  _git(platform, "checkout", "-q", "-b", "work")
  before = _exact(platform)

  with pytest.raises(pu.PlatformUpdateError, match="platform_source_off_main"):
    pu.continue_platform_overlay_update(platform)

  assert _exact(platform) == before
  assert pu.CONFLICT_FLAG.exists()  # still parked, to finish or cancel later


# ── Boot recovery stops before a forced checkout could remove a checkout ──

@pytest.mark.parametrize("committed", [False, True], ids=["no commit", "with a commit"])
def test_boot_stops_before_removing_a_nested_checkout_where_a_file_returns(
  clone_env, published, monkeypatch, committed,
):
  """The interrupted Return removed the tracked file ``box``; a nested
  checkout then appeared at ``box/nested/``. Putting the previous checkout
  back writes ``box`` over it, and a forced checkout would delete it whole:
  with no commit Git cannot even snapshot it, and with one a snapshot holds
  only the commit, not its history or uncommitted files. Boot stops first,
  journal kept."""
  _origin, platform = clone_env
  _local_commit(platform, edits={"box": "a tracked file\n", "backend/app/boxed.py": "BOX = 1\n"}, msg="box")
  with monkeypatch.context() as mp:
    mp.setattr(pu, "_import_probe", _raise)
    with pytest.raises(pu.PlatformUpdateError, match="^return_incomplete$"):
      _return(platform)
  assert pu.RECONCILE_PRE_FLAG.exists() and not (platform / "box").exists()
  marked = pu._read_reconcile_pre()
  nested = platform / "box/nested"
  nested.mkdir(parents=True)
  _git(nested, "init", "-q")
  (nested / "idea.txt").write_text("not committed yet\n")
  if committed:
    _git(nested, "add", "idea.txt")
    _git(nested, "commit", "-q", "-m", "idea")
    (nested / "idea.txt").write_text("edited, not committed\n")
  kept = {str(p.relative_to(nested)): p.read_bytes() for p in sorted(nested.rglob("*")) if p.is_file()}

  with pytest.raises(Exception):
    pu.boot_guard_clean_served_tree(platform)

  assert pu._read_reconcile_pre() == marked
  assert _head(platform) in marked
  assert {str(p.relative_to(nested)): p.read_bytes() for p in sorted(nested.rglob("*")) if p.is_file()} == kept


# ── A capture that dies at any step is settled by boot ────────────────────

def _index_files(platform) -> list[str]:
  """The index and anything beside it: no lock, no private file left."""
  return sorted(p.name for p in (platform / ".git").iterdir() if p.name.startswith("index"))


def _die_in_child(run, arrange) -> None:
  """Run ``run`` in a forked process that ``arrange`` kills with exit 17 at
  one exact point: a real death, so no cleanup of the dying process runs."""
  child = os.fork()
  if child == 0:
    try:
      arrange()
      run()
    finally:
      os._exit(1)
  deadline = time.monotonic() + 120
  while not (ended := os.waitpid(child, os.WNOHANG))[0]:
    if time.monotonic() > deadline:
      os.kill(child, 9)
      os.waitpid(child, 0)
      pytest.fail("the process neither died nor finished")
    time.sleep(0.05)
  assert os.waitstatus_to_exitcode(ended[1]) == 17


def _die_during(platform, view, arrange) -> None:
  """Return, dying where ``arrange`` says."""
  _die_in_child(lambda: _return(platform, view), arrange)


def _kill_on_git(served, *, before: bool, giving_back: bool = False):
  """Die at the branch move: the capture's (old value ``served``) or the
  give-back's (new value ``served``), before or right after it."""
  real = pu._git

  def git(*args, **kwargs):
    moves = args[:2] == ("update-ref", "refs/heads/main") and (
      args[2:3] == (served,) if giving_back else args[3:4] == (served,)
    )
    if moves and before:
      os._exit(17)
    done = real(*args, **kwargs)
    if moves:
      os._exit(17)
    return done

  return lambda: setattr(pu, "_git", git)


def _kill_on_index_rename(platform, *, nth: int, after: bool):
  """Die at the ``nth`` rename of ``index.lock`` over the index."""
  real, seen = os.replace, []
  index, lock = platform / ".git/index", platform / ".git/index.lock"

  def replace(src, dst, *args, **kwargs):
    if (os.fspath(src), os.fspath(dst)) == (os.fspath(lock), os.fspath(index)):
      seen.append(1)
      if len(seen) == nth and not after:
        os._exit(17)
      real(src, dst, *args, **kwargs)
      if len(seen) == nth:
        os._exit(17)
      return None
    return real(src, dst, *args, **kwargs)

  return lambda: setattr(os, "replace", replace)


def _kill_while_reading(platform):
  from app import source_status

  real = source_status.working_tree_snapshot

  def snapshot(*args, **kwargs):
    if (platform / ".git/index.lock").exists():
      os._exit(17)  # holding the lock capture reads the index under
    return real(*args, **kwargs)

  return lambda: setattr(source_status, "working_tree_snapshot", snapshot)


def _then_fail_saving():
  def fail(*_args, **_kwargs):
    raise pu.PlatformUpdateError("version_changed")

  return lambda: setattr(pu, "_save_carried_changes", fail)


def _both(*steps):
  return lambda: [step() for step in steps]


# Each boundary: where the process dies, and whether boot puts back exactly
# what the owner had (HEAD, every ref, the raw index file and every file).
CAPTURE_DEATHS = {
  "reading the index": lambda p, s: _kill_while_reading(p),
  "before the branch moves": lambda p, s: _kill_on_git(s, before=True),
  "holding the index lock": lambda p, s: _kill_on_index_rename(p, nth=1, after=False),
  "giving back, before the branch moves back": lambda p, s: _both(
    _then_fail_saving(), _kill_on_git(s, before=True, giving_back=True)),
  "giving back, after the branch moved back": lambda p, s: _both(
    _then_fail_saving(), _kill_on_git(s, before=False, giving_back=True)),
  "giving back, holding the index lock": lambda p, s: _both(
    _then_fail_saving(), _kill_on_index_rename(p, nth=2, after=False)),
}


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
@pytest.mark.parametrize("point", CAPTURE_DEATHS)
def test_boot_puts_back_exactly_what_a_capture_that_died_found(clone_env, published, point):
  _origin, platform = clone_env
  _owner_work(platform)
  served = _head(platform)
  view = platform_version.version_view(platform)
  exact = _exact(platform)

  _die_during(platform, view, CAPTURE_DEATHS[point](platform, served))
  pu.boot_guard_clean_served_tree(platform)

  assert _exact(platform) == exact
  assert _index_files(platform) == ["index"]
  # And a later Return works.
  name = _return(platform)["saved"]
  assert _tree(platform, _saved(platform)[name]) == view["local"]["tree_sha"]
  assert _index_files(platform) == ["index"]


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_boot_recovers_a_capture_that_died_right_after_swapping_the_index(clone_env, published):
  """Past the swap the checkout is carried, as when capture returns: boot
  recovers it as any carried checkout."""
  _origin, platform = clone_env
  _owner_work(platform)
  served = _head(platform)
  work = _files(platform)
  view = platform_version.version_view(platform)

  _die_during(platform, view, _kill_on_index_rename(platform, nth=1, after=True))
  assert _head(platform) != served
  pu.boot_guard_clean_served_tree(platform)

  assert not pu.RECONCILE_PRE_FLAG.exists()
  assert not (platform / ".git/index.lock").exists()
  assert _head(platform) == served and _files(platform) == work


FOREIGN_LOCK = b"DIRC another writer's index, not this capture's\n"


FOREIGN_LOCK_CASES = {
  # Undoing a capture that never swapped the index needs no lock.
  "before the swap": (lambda p, s: _kill_on_git(s, before=False), False),
  # A capture that did is recovered by a forced checkout, which needs it.
  "after the swap": (lambda p, s: _kill_on_index_rename(p, nth=1, after=True), True),
  # A give-back still has the owner's index to put back, which needs it.
  "giving back": (lambda p, s: _both(
    _then_fail_saving(), _kill_on_index_rename(p, nth=2, after=False)), True),
}


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
@pytest.mark.parametrize("case", FOREIGN_LOCK_CASES)
def test_boot_never_removes_an_index_lock_it_did_not_create(clone_env, published, case):
  """Another writer's ``index.lock`` is never removed. Where boot needs it,
  boot stops and keeps the journal; where it does not, boot settles."""
  _origin, platform = clone_env
  _owner_work(platform)
  served = _head(platform)
  view = platform_version.version_view(platform)
  exact = _exact(platform)
  kill, stops = FOREIGN_LOCK_CASES[case]

  _die_during(platform, view, kill(platform, served))
  lock = platform / ".git/index.lock"
  lock.unlink(missing_ok=True)  # the dead process's own, if any, then
  lock.write_bytes(FOREIGN_LOCK)  # another writer's

  if stops:
    journal = pu.RECONCILE_PRE_FLAG.read_bytes()
    files, index = _files(platform), (platform / ".git/index").read_bytes()
    head = _head(platform)
    with pytest.raises(pu.BootTransactionError):
      pu.boot_guard_clean_served_tree(platform)
    assert pu.RECONCILE_PRE_FLAG.read_bytes() == journal
    assert (platform / ".git/index").read_bytes() == index and _files(platform) == files
    assert _head(platform) == head
  else:
    pu.boot_guard_clean_served_tree(platform)
    assert _exact(platform) == exact
  assert lock.read_bytes() == FOREIGN_LOCK


# ── Boot's own give-back: compare-and-swap, and safe to die in ──────────────

GIVE_BACK_DEATHS = ("giving back, before the branch moves back", "giving back, after the branch moved back")


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
@pytest.mark.parametrize("point", GIVE_BACK_DEATHS)
def test_boot_that_dies_inside_its_own_give_back_is_settled_by_the_next(clone_env, published, point):
  """A give-back dies before it records the branch move; boot then dies
  holding the index lock it took to put the owner's index back. The next
  boot proves that lock is its own (journaled phase and the lock's bytes),
  removes it and puts back exactly what the owner had."""
  _origin, platform = clone_env
  _owner_work(platform)
  served = _head(platform)
  view = platform_version.version_view(platform)
  exact = _exact(platform)

  _die_during(platform, view, CAPTURE_DEATHS[point](platform, served))
  _die_in_child(
    lambda: pu.boot_guard_clean_served_tree(platform),
    _kill_on_index_rename(platform, nth=1, after=False),
  )
  assert (platform / ".git/index.lock").exists()  # boot died holding it
  pu.boot_guard_clean_served_tree(platform)

  assert _exact(platform) == exact
  assert _index_files(platform) == ["index"]


def _stage_at_boot_s_last_index_read(platform, monkeypatch, rel: str, staged: str, on_disk: str):
  """A Git writer completes a stage right after boot checked the index:
  at boot's next read of the index or its lock, whichever comes first. The
  staged version differs from the file on disk."""
  done = []

  def stage():
    if not done:
      done.append(1)
      (platform / rel).write_text(staged)
      _git(platform, "add", rel)
      (platform / rel).write_text(on_disk)

  for name in ("_index_file", "_take_index_lock"):
    real = getattr(pu, name)
    monkeypatch.setattr(pu, name, lambda *a, _real=real, **k: (stage(), _real(*a, **k))[1])


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_boot_never_puts_an_older_index_over_a_stage_made_while_it_gave_back(
  clone_env, published, monkeypatch,
):
  """Boot's give-back swaps the owner's index in only while the index holds
  exactly the one its journal recorded, checked under Git's lock. A stage
  completed between boot's check and the swap is kept: boot stops, journal
  kept, and the next boot settles around it."""
  _origin, platform = clone_env
  _owner_work(platform)
  served = _head(platform)
  view = platform_version.version_view(platform)
  _die_during(platform, view, CAPTURE_DEATHS["giving back, before the branch moves back"](platform, served))
  files = _files(platform)
  rel = "backend/app/foo.py"
  staged, on_disk = "VALUE = 'staged while boot ran'\n", files[rel][2].decode()

  with monkeypatch.context() as mp:
    _stage_at_boot_s_last_index_read(platform, mp, rel, staged, on_disk)
    with pytest.raises(pu.BootTransactionError):
      pu.boot_guard_clean_served_tree(platform)

  assert pu.RECONCILE_PRE_FLAG.exists()
  assert _git(platform, "show", f":{rel}").stdout == staged
  assert _files(platform) == files
  assert not (platform / ".git/index.lock").exists()
  pu.boot_guard_clean_served_tree(platform)
  assert not pu.RECONCILE_PRE_FLAG.exists()
  assert _head(platform) == served
  assert _git(platform, "show", f":{rel}").stdout == staged
  assert _files(platform) == files
  assert _index_files(platform) == ["index"]
