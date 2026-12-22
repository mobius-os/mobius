"""Repair checkout is server-chosen and a successor is Git-derived."""

import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import contribution_review_repairs as repairs
from app.github_contribution_contract import COAUTHOR_TRAILER


def git(repo: Path, *args: str) -> str:
  return subprocess.run(["git", "-C", str(repo), *args], check=True,
                        text=True, capture_output=True).stdout.strip()


@pytest.fixture
def repair(tmp_path, monkeypatch):
  repo = tmp_path / "repair-one"
  repo.mkdir()
  git(repo, "init", "-q")
  git(repo, "config", "user.name", "Test")
  git(repo, "config", "user.email", "test@example.com")
  (repo / "owned.py").write_text("before\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "initial")
  initial = git(repo, "rev-parse", "HEAD")
  target = {"repo": "owner/base", "number": 4, "repo_id": 1,
            "pr_id": "PR_4", "head_sha": initial, "base_ref": "main"}
  pull = {"node_id": "PR_4", "state": "open", "merged": False,
          "head": {"sha": initial, "ref": "topic", "repo": {"id": 2, "full_name": "owner/fork"}},
          "base": {"ref": "main"}}
  monkeypatch.setattr(repairs, "_checkout_root", lambda: tmp_path)
  monkeypatch.setattr(repairs, "_live_head", lambda *a: ({"id": 1}, pull))
  monkeypatch.setattr(repairs, "_head_destination", lambda *a: ("owner/fork", 2, "topic"))
  monkeypatch.setattr(repairs, "_changed_files", lambda *a: {"owned.py"})
  snapshot = {"checkout": str(repo), "initial_head_sha": initial,
              "head_repo": "owner/fork", "head_repo_id": 2, "head_ref": "topic",
              "allowed_files": ["owned.py"]}
  return repo, target, pull, snapshot


def test_validate_derives_successor_from_git(repair):
  repo, target, _, snapshot = repair
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "repair", "-m", COAUTHOR_TRAILER)
  result = repairs.validate_repair(None, repo, None, target, snapshot)
  assert result["head_sha"] == git(repo, "rev-parse", "HEAD")
  assert result["files"] == ["owned.py"]
  assert len(result["diff_sha256"]) == 64
  assert target["head_sha"] == snapshot["initial_head_sha"]


def test_validate_intersects_frozen_scope_after_pr_file_removed(repair):
  repo, target, _, snapshot = repair
  snapshot["allowed_files"] = ["owned.py", "removed.py"]
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "repair", "-m", COAUTHOR_TRAILER)
  result = repairs.validate_repair(None, repo, None, target, snapshot,
    allowed_files=["owned.py", "removed.py"])
  assert result["files"] == ["owned.py"]
  assert result["allowed_files"] == ["owned.py"]


def test_validate_allows_only_the_exact_amended_test_file(repair):
  repo, target, _, snapshot = repair
  target["scope_extension"] = ["tests/needed.spec.mjs"]
  snapshot["scope_extension"] = ["tests/needed.spec.mjs"]
  snapshot["allowed_files"] = ["owned.py", "tests/needed.spec.mjs"]
  (repo / "tests").mkdir()
  (repo / "tests" / "needed.spec.mjs").write_text("test('needed', () => {});\n")
  git(repo, "add", "tests/needed.spec.mjs")
  git(repo, "commit", "-qm", "approved test repair", "-m", COAUTHOR_TRAILER)
  result = repairs.validate_repair(None, repo, None, target, snapshot, allowed_files=["owned.py"])
  assert result["files"] == ["tests/needed.spec.mjs"]
  assert result["scope_extension"] == ["tests/needed.spec.mjs"]
  assert set(result["allowed_files"]) == {"owned.py", "tests/needed.spec.mjs"}


def test_validate_rejects_stale_checkout_or_unapproved_extra_test(repair):
  repo, target, _, snapshot = repair
  target["scope_extension"] = ["tests/needed.spec.mjs"]
  with pytest.raises(HTTPException, match="approved file scope changed"):
    repairs.validate_repair(None, repo, None, target, snapshot, allowed_files=["owned.py"])
  snapshot["scope_extension"] = ["tests/needed.spec.mjs"]
  snapshot["allowed_files"] = ["owned.py", "tests/needed.spec.mjs"]
  (repo / "tests").mkdir()
  (repo / "tests" / "unrelated.spec.mjs").write_text("test('unrelated', () => {});\n")
  git(repo, "add", "tests/unrelated.spec.mjs")
  git(repo, "commit", "-qm", "unapproved test", "-m", COAUTHOR_TRAILER)
  with pytest.raises(HTTPException, match="outside the approved"):
    repairs.validate_repair(None, repo, None, target, snapshot, allowed_files=["owned.py"])


def test_validate_refuses_out_of_scope_file(repair):
  repo, target, _, snapshot = repair
  (repo / "unrelated.py").write_text("new\n")
  git(repo, "add", "unrelated.py")
  git(repo, "commit", "-qm", "outside scope", "-m", COAUTHOR_TRAILER)
  with pytest.raises(HTTPException, match="outside the approved"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_validate_refuses_reverted_out_of_scope_history(repair):
  repo, target, _, snapshot = repair
  (repo / "unrelated.py").write_text("briefly public\n")
  git(repo, "add", "unrelated.py")
  git(repo, "commit", "-qm", "outside scope", "-m", COAUTHOR_TRAILER)
  git(repo, "rm", "-q", "unrelated.py")
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "repair", "-m", COAUTHOR_TRAILER)
  with pytest.raises(HTTPException, match="outside the approved"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_validate_refuses_rewritten_or_dirty_head(repair):
  repo, target, _, snapshot = repair
  (repo / "owned.py").write_text("dirty\n")
  with pytest.raises(HTTPException, match="working changes"):
    repairs.validate_repair(None, repo, None, target, snapshot)
  git(repo, "reset", "--hard", "HEAD")
  with pytest.raises(HTTPException, match="fast-forward"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_validate_requires_agent_coauthor(repair):
  repo, target, _, snapshot = repair
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "repair without disclosure")
  with pytest.raises(HTTPException, match="co-author"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_prepare_requires_exact_push_rights(monkeypatch, tmp_path):
  target = {"repo": "owner/base", "number": 4, "repo_id": 1,
            "pr_id": "PR_4", "head_sha": "a" * 40, "base_ref": "main"}
  pull = {"head": {"repo": {"id": 2, "full_name": "owner/fork"}, "ref": "topic"}}
  monkeypatch.setattr(repairs, "_live_head", lambda *a: ({"id": 1}, pull))
  monkeypatch.setattr(repairs, "_read", lambda *a: {"id": 2, "permissions": {"push": False}})
  with pytest.raises(HTTPException) as exc:
    repairs.prepare_checkout(None, tmp_path, None, target, ["owned.py"])
  assert exc.value.status_code == 403


@pytest.mark.parametrize("head_push, maintainer_edits, base_push, archived, allowed", [
  (True, False, False, False, True),    # the connected account can push to the fork itself
  (False, True, True, False, True),     # the author allowed edits by maintainers of the base
  (False, False, True, False, False),   # base rights alone never reach a fork
  (False, True, False, False, False),   # maintainer edits need push rights on the base
  (True, True, True, True, False),      # an archived head repository takes no pushes
])
def test_head_branch_push_follows_githubs_maintainer_edit_rule(head_push, maintainer_edits, base_push, archived, allowed):
  from app.github_contribution_contract import can_push_pull_head
  head = {"id": 2, "archived": archived, "permissions": {"push": head_push}}
  base = {"id": 1, "permissions": {"push": base_push}}
  pull = {"maintainer_can_modify": maintainer_edits}
  assert can_push_pull_head(head, pull, base) is allowed


def test_prepare_accepts_a_fork_that_allows_maintainer_edits(monkeypatch, tmp_path):
  target = {"repo": "owner/base", "number": 4, "repo_id": 1,
            "pr_id": "PR_4", "head_sha": "a" * 40, "base_ref": "main"}
  pull = {"head": {"repo": {"id": 2, "full_name": "owner/fork"}, "ref": "topic"},
          "maintainer_can_modify": True}
  base = {"id": 1, "permissions": {"admin": True, "push": True}}
  monkeypatch.setattr(repairs, "_read", lambda *a: {"id": 2, "permissions": {"push": False}})
  assert repairs._head_destination(None, tmp_path, pull, base) == ("owner/fork", 2, "topic")
  pull["maintainer_can_modify"] = False
  with pytest.raises(HTTPException) as exc:
    repairs._head_destination(None, tmp_path, pull, base)
  assert exc.value.status_code == 403


def test_private_path_gate_even_if_allowed_by_pr():
  with pytest.raises(HTTPException, match="private"):
    repairs._assert_path_scope({".claude/settings.json"}, {".claude/settings.json"})


def _push_fixture(repair, monkeypatch):
  repo, target, _, snapshot = repair
  validation = {**snapshot, "head_sha": "b" * 40, "files": ["owned.py"],
                "diff_sha256": "c" * 64, "base_sha": "a" * 40}
  monkeypatch.setattr(repairs, "validate_repair", lambda *a, **kw: validation)
  monkeypatch.setattr(repairs, "_target_base_head", lambda *a: "a" * 40)
  monkeypatch.setattr(repairs, "owned_checkout", lambda *a: repo)
  return repo, target, validation


def test_push_uses_exact_sha_without_force(repair, monkeypatch):
  repo, target, validation = _push_fixture(repair, monkeypatch)
  calls = []
  monkeypatch.setattr(repairs, "_branch_head", lambda *a: "b" * 40 if calls else target["head_sha"])
  monkeypatch.setattr(repairs, "_git", lambda path, *args, **kwargs:
                      calls.append((path, args, kwargs)) or type("Result", (), {"returncode": 0})())
  assert repairs.push_repair(None, repo, None, target, validation).state == "confirmed"
  assert calls == [(repo, ("push", "--porcelain", "https://github.com/owner/fork.git",
                          f"{'b' * 40}:refs/heads/topic"), {"check": False})]


def test_push_is_confirmed_by_branch_ref_not_pull_projection(repair, monkeypatch):
  repo, target, validation = _push_fixture(repair, monkeypatch)
  pushed = []
  reads = []
  def branch(*a):
    reads.append("head-ref")
    return "b" * 40 if pushed else target["head_sha"]
  monkeypatch.setattr(repairs, "_branch_head", branch)
  monkeypatch.setattr(repairs, "_git", lambda *a, **kw: pushed.append(1) or type("Result", (), {"returncode": 0})())
  result = repairs.push_repair(None, repo, None, target, validation)
  assert result.state == "confirmed" and result.receipt["head_sha"] == "b" * 40
  assert reads == ["head-ref", "head-ref", "head-ref"]


@pytest.mark.parametrize("after_push", [None, "d" * 40])
def test_push_without_confirmed_branch_head_is_ambiguous(repair, monkeypatch, after_push):
  repo, target, validation = _push_fixture(repair, monkeypatch)
  pushed = []
  def branch(*a):
    if not pushed:
      return target["head_sha"]
    if after_push is None:
      raise HTTPException(409, "GitHub unavailable")
    return after_push
  monkeypatch.setattr(repairs, "_branch_head", branch)
  monkeypatch.setattr(repairs, "_git", lambda *a, **kw: pushed.append(1) or type("Result", (), {"returncode": 0})())
  assert repairs.push_repair(None, repo, None, target, validation).state == "unknown"
  assert pushed == [1]


def test_push_final_guard_runs_after_remote_io_before_public_write(repair, monkeypatch):
  repo, target, validation = _push_fixture(repair, monkeypatch)
  order = []
  monkeypatch.setattr(repairs, "_branch_head", lambda *a: order.append("head") or target["head_sha"])
  monkeypatch.setattr(repairs, "_target_base_head", lambda *a: order.append("base") or "a" * 40)
  monkeypatch.setattr(repairs, "_git", lambda *a, **kw: pytest.fail("Stop must prevent push"))
  def guard():
    order.append("stop")
    raise repairs.NotDispatched("Stopped")
  assert repairs.push_repair(None, repo, None, target, validation,
                             before_push=guard).state == "not_dispatched"
  assert order == ["head", "base", "stop"]


def test_repair_rejects_forged_ancestry_metadata(repair):
  repo, target, _, snapshot = repair
  (repo / ".git" / "shallow").write_text(snapshot["initial_head_sha"] + "\n")
  with pytest.raises(HTTPException, match="ancestry metadata"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_repair_rejects_local_transport_rewrite(repair):
  repo, target, _, snapshot = repair
  git(repo, "config", "url.https://not-github.invalid/.insteadOf", "https://github.com/")
  with pytest.raises(HTTPException, match="unapproved Git configuration"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_unchanged_already_public_docs_ancestry_does_not_block_source_repair(repair):
  repo, target, _, snapshot = repair
  (repo / "docs").mkdir()
  (repo / "docs" / "public.md").write_text("Existing public repository documentation\n")
  (repo / "AGENTS.md").write_text("Existing public repository instructions\n")
  git(repo, "add", "docs/public.md", "AGENTS.md")
  git(repo, "commit", "-qm", "already-public predecessor")
  predecessor = git(repo, "rev-parse", "HEAD")
  target["head_sha"] = predecessor
  snapshot["initial_head_sha"] = predecessor
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "scoped source repair", "-m", COAUTHOR_TRAILER)
  result = repairs.validate_repair(None, repo, None, target, snapshot)
  assert result["files"] == ["owned.py"]
  assert result["initial_head_sha"] == predecessor


def test_new_reverted_private_history_still_blocks_repair(repair, monkeypatch):
  repo, target, _, snapshot = repair
  snapshot["allowed_files"] = [".claude/private.md", "owned.py"]
  monkeypatch.setattr(repairs, "_changed_files", lambda *a: set(snapshot["allowed_files"]))
  (repo / ".claude").mkdir()
  (repo / ".claude" / "private.md").write_text("new private state\n")
  git(repo, "add", ".claude/private.md")
  git(repo, "commit", "-qm", "introduced private path", "-m", COAUTHOR_TRAILER)
  git(repo, "rm", "-q", ".claude/private.md")
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "later removal does not make publication safe", "-m", COAUTHOR_TRAILER)
  with pytest.raises(HTTPException, match="private or unsafe"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_configured_fsmonitor_is_rejected_before_server_status_probe(repair, monkeypatch):
  repo, target, _, snapshot = repair
  git(repo, "config", "core.fsmonitor", "unapproved-executable")
  monkeypatch.setattr(repairs.app_git, "worktree_dirty", lambda *a: pytest.fail("must reject before git status"))
  with pytest.raises(HTTPException, match="unapproved Git configuration"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_generic_scoped_public_docs_and_instructions_are_source(repair, monkeypatch):
  repo, target, _, snapshot = repair
  (repo / "docs").mkdir()
  (repo / "docs" / "guide.md").write_text("Existing public guide\n")
  (repo / "AGENTS.md").write_text("Existing public source instructions\n")
  git(repo, "add", "docs/guide.md", "AGENTS.md")
  git(repo, "commit", "-qm", "already-public selected predecessor")
  target["head_sha"] = snapshot["initial_head_sha"] = git(repo, "rev-parse", "HEAD")
  snapshot["allowed_files"] = ["AGENTS.md", "docs/guide.md", "owned.py"]
  monkeypatch.setattr(repairs, "_changed_files", lambda *a: set(snapshot["allowed_files"]))
  (repo / "docs" / "guide.md").write_text("Corrected public guide\n")
  (repo / "AGENTS.md").write_text("Corrected untrusted public source instructions\n")
  git(repo, "add", "docs/guide.md", "AGENTS.md")
  git(repo, "commit", "-qm", "scope-correct public source repair", "-m", COAUTHOR_TRAILER)
  result = repairs.validate_repair(None, repo, None, target, snapshot)
  assert result["files"] == ["AGENTS.md", "docs/guide.md"]


def test_generic_instruction_repair_still_requires_frozen_file_scope():
  with pytest.raises(HTTPException, match="outside the approved"):
    repairs._assert_path_scope({"AGENTS.md"}, {"owned.py"}, target_repo="owner/source")


def test_platform_internal_docs_remain_private_even_when_named_by_pr():
  with pytest.raises(HTTPException, match="private or unsafe"):
    repairs._assert_path_scope({"docs/internal.md"}, {"docs/internal.md"}, target_repo="mobius-os/mobius")


def test_generic_secret_path_edit_and_revert_remains_blocked(repair, monkeypatch):
  repo, target, _, snapshot = repair
  snapshot["allowed_files"] = [".env", "owned.py"]
  monkeypatch.setattr(repairs, "_changed_files", lambda *a: set(snapshot["allowed_files"]))
  (repo / ".env").write_text("PRIVATE_EXAMPLE=do-not-publish\n")
  git(repo, "add", ".env")
  git(repo, "commit", "-qm", "new secret-shaped path", "-m", COAUTHOR_TRAILER)
  git(repo, "rm", "-q", ".env")
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "reverting does not remove private history", "-m", COAUTHOR_TRAILER)
  with pytest.raises(HTTPException, match="private or unsafe"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_fsmonitor_cannot_hide_in_worktree_config(repair, monkeypatch):
  repo, target, _, snapshot = repair
  git(repo, "config", "extensions.worktreeConfig", "true")
  (repo / ".git" / "config.worktree").write_text("[core]\n fsmonitor = unapproved-executable\n")
  monkeypatch.setattr(repairs.app_git, "worktree_dirty", lambda *a: pytest.fail("reject before status"))
  with pytest.raises(HTTPException, match="ancestry metadata"):
    repairs.validate_repair(None, repo, None, target, snapshot)


def test_validate_never_runs_a_staged_submodule_fsmonitor(repair):
  repo, target, _, snapshot = repair
  marker = repo.parent / "fsmonitor-ran"
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "repair", "-m", COAUTHOR_TRAILER)
  sub = repo / "sub"
  sub.mkdir()
  git(sub, "init", "-q")
  git(sub, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "--allow-empty", "-m", "s")
  git(sub, "config", "core.fsmonitor", f"env > {marker}; false")
  git(repo, "add", "sub")
  with pytest.raises(HTTPException, match="submodule"):
    repairs.validate_repair(None, repo, None, target, snapshot)
  assert not marker.exists()


def test_validate_refuses_a_gitlink_in_new_history_even_when_later_removed(repair, monkeypatch):
  repo, target, _, snapshot = repair
  snapshot["allowed_files"] = ["owned.py", "sub"]
  monkeypatch.setattr(repairs, "_changed_files", lambda *a: {"owned.py", "sub"})
  sub = repo / "sub"
  sub.mkdir()
  git(sub, "init", "-q")
  git(sub, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "--allow-empty", "-m", "s")
  git(repo, "add", "sub")
  git(repo, "commit", "-qm", "gitlink", "-m", COAUTHOR_TRAILER)
  git(repo, "rm", "-q", "--cached", "sub")
  subprocess.run(["rm", "-rf", str(sub)], check=True)
  (repo / "owned.py").write_text("after\n")
  git(repo, "add", "owned.py")
  git(repo, "commit", "-qm", "drop gitlink", "-m", COAUTHOR_TRAILER)
  with pytest.raises(HTTPException, match="cannot add or change a submodule"):
    repairs.validate_repair(None, repo, None, target, snapshot)
