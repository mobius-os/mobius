"""Focused tests for Contribute's fetch-free aggregate source metadata."""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
from pathlib import Path

import pytest

from app import app_git, source_status
from app.config import get_settings


def _git(repo: Path, *args: str) -> str:
  proc = subprocess.run(
    ["git", "-C", str(repo), *args], capture_output=True, text=True,
    check=True,
  )
  return proc.stdout.strip()


def _commit(repo: Path, message: str, *, allow_empty: bool = False) -> str:
  args = [
    "-c", "user.name=Test", "-c", "user.email=test@example.com",
    "commit", "-q", "-m", message,
  ]
  if allow_empty:
    args.append("--allow-empty")
  _git(repo, *args)
  return _git(repo, "rev-parse", "HEAD")


def _repo(name: str = "demo") -> Path:
  root = Path(get_settings().data_dir) / "apps" / name
  root.mkdir(parents=True, exist_ok=True)
  _git(root, "init", "-q", "-b", "main")
  (root / "index.jsx").write_text("export default 1\n", encoding="utf-8")
  _git(root, "add", "index.jsx")
  _commit(root, "install")
  _git(root, "branch", "upstream")
  return root


def _app(repo: Path, *, app_id: int = 7) -> dict:
  return {
    "id": app_id,
    "name": "Demo",
    "slug": repo.name,
    "version": "1.0.0",
    "manifest_url": (
      "https://raw.githubusercontent.com/mobius-os/app-demo/main/mobius.json"
    ),
    "published_manifest_url": None,
    "source_dir": str(repo),
  }


def test_platform_source_status_ignores_unrelated_environment(
  monkeypatch, tmp_path,
):
  monkeypatch.setenv(
    "MOBIUS_UNUSED_SETTING",
    "ignored",
  )

  result = source_status._project_status(
    repo=tmp_path / "missing-platform",
    kind="platform",
    key="platform",
    name="Möbius",
    slug=None,
    version=None,
    manifest_url=None,
  )

  assert result["base_ref"] == "origin/main"
  assert "release_ref" not in result


def test_status_reads_never_take_the_index_lock(tmp_path):
  """A read must not refresh the index, so it can never strand index.lock."""
  import os

  repo = tmp_path / "repo"
  subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
  (repo / "a.txt").write_text("same\n")
  subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
  subprocess.run(
    ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
     "user.email=fixture@example.invalid", "commit", "-qm", "fixture"],
    check=True,
  )
  # Same bytes, newer stat data: an ordinary status would rewrite the index.
  stamp = (repo / "a.txt").stat().st_mtime + 100
  os.utime(repo / "a.txt", (stamp, stamp))
  index = (repo / ".git" / "index").read_bytes()
  result = source_status._git(repo, "status", "--porcelain")
  assert result.returncode == 0 and result.stdout == ""
  assert (repo / ".git" / "index").read_bytes() == index


def test_local_published_app_uses_distribution_manifest_as_repository_identity():
  repo = _repo("published-demo")
  app = _app(repo)
  app["manifest_url"] = None
  app["published_manifest_url"] = (
    "https://raw.githubusercontent.com/example/published-demo/main/mobius.json"
  )

  result = source_status.build_app_status(app)

  assert result is not None
  assert result["canonical_repo"] == "example/published-demo"


def test_aligned_and_history_only_ahead_keep_tree_magnitude_zero():
  repo = _repo()
  aligned = source_status.build_app_status(_app(repo))
  assert aligned is not None
  assert aligned["state"] == "aligned"
  assert aligned["ahead"] == 0
  assert aligned["behind"] == 0
  assert aligned["tree"]["files"] == 0

  _commit(repo, "watcher bookkeeping", allow_empty=True)
  ahead = source_status.build_app_status(_app(repo))
  assert ahead is not None
  assert ahead["ahead"] == 1
  assert ahead["tree"]["files"] == 0
  assert ahead["state"] == "aligned"
  assert ahead["reconciliation"]["local_only_count"] == 0
  assert ahead["reconciliation"]["new_upstream_count"] == 0


def test_committed_and_working_deltas_are_reported_separately():
  repo = _repo()
  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "local source edit")
  (repo / "index.jsx").write_text("export default 3\n", encoding="utf-8")
  (repo / "staged.js").write_text("export const x = 1\n", encoding="utf-8")
  (repo / "untracked.js").write_text("export const y = 2\n", encoding="utf-8")
  _git(repo, "add", "staged.js")

  result = source_status.build_app_status(_app(repo))
  assert result is not None
  assert result["state"] == "working"
  assert result["tree"]["files"] == 1
  assert result["tree"]["insertions"] == 1
  assert result["tree"]["deletions"] == 1
  assert result["working"]["files"] == 3
  assert result["working"]["staged"] == 1
  assert result["working"]["unstaged"] == 1
  assert result["working"]["untracked"] == 1


def test_project_diff_combines_committed_working_and_untracked_source():
  repo = _repo("diff-preview")
  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "accepted local edit")
  (repo / "index.jsx").write_text("export default 3\n", encoding="utf-8")
  (repo / "new-file.js").write_text("export const newFile = true\n", encoding="utf-8")
  (repo / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
  (repo / "ignored.log").write_text("runtime noise\n", encoding="utf-8")

  project = source_status.build_app_status(_app(repo))
  assert project is not None
  preview = source_status.build_project_diff(
    repo, project, expected_head=project["head_sha"],
    expected_comparison=project["comparison_sha"],
  )

  assert preview["project"] == project["key"]
  assert preview["head_sha"] == project["head_sha"]
  assert preview["diff_truncated"] is False
  assert "diff --git a/index.jsx b/index.jsx" in preview["diff"]
  assert "+export default 3" in preview["diff"]
  assert "diff --git a/new-file.js b/new-file.js" in preview["diff"]
  assert "+export const newFile = true" in preview["diff"]
  assert "diff --git a/.gitignore b/.gitignore" not in preview["diff"]
  assert "diff --git a/ignored.log b/ignored.log" not in preview["diff"]


def test_project_diff_refuses_a_stale_source_map_head():
  repo = _repo("stale-diff-preview")
  project = source_status.build_app_status(_app(repo))
  assert project is not None

  with pytest.raises(RuntimeError, match="source_snapshot_changed"):
    source_status.build_project_diff(
      repo, project, expected_head="0" * 40,
      expected_comparison=project["comparison_sha"],
    )
  with pytest.raises(RuntimeError, match="source_snapshot_changed"):
    source_status.build_project_diff(
      repo, project, expected_head=project["head_sha"],
      expected_comparison="0" * 40,
    )


def test_project_diff_caps_large_source_without_buffering_it(monkeypatch):
  repo = _repo("bounded-diff-preview")
  (repo / "large.js").write_text("x" * 4096, encoding="utf-8")
  project = source_status.build_app_status(_app(repo))
  assert project is not None
  monkeypatch.setattr(source_status, "_DIFF_PREVIEW_BYTES", 256)

  preview = source_status.build_project_diff(
    repo, project, expected_head=project["head_sha"],
    expected_comparison=project["comparison_sha"],
  )

  assert preview["diff_truncated"] is True
  assert len(preview["diff"].encode()) <= 256


def test_typical_project_returns_its_complete_changed_filename_list():
  repo = _repo("many-files")
  for index in range(25):
    (repo / f"change-{index:02}.js").write_text(
      f"export default {index}\n", encoding="utf-8",
    )
  _git(repo, "add", ".")
  _commit(repo, "local source files")

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  assert result["tree"]["files"] == 25
  assert len(result["tree"]["paths"]) == 25
  assert result["tree"]["truncated"] is False


def test_install_managed_app_deltas_do_not_look_like_customization(monkeypatch):
  repo = _repo()
  (repo / ".gitignore").write_text("dist/\n", encoding="utf-8")
  (repo / "runner.sh").write_text("#!/bin/sh\n", encoding="utf-8")
  _git(repo, "add", ".gitignore", "runner.sh")
  _commit(repo, "install: Demo v1.0.0")

  real_git = source_status._git
  log_calls = []

  def counted_git(target, *args, **kwargs):
    if args and args[0] == "log":
      log_calls.append(args)
    return real_git(target, *args, **kwargs)

  monkeypatch.setattr(source_status, "_git", counted_git)

  result = source_status.build_app_status(_app(repo))
  assert result is not None
  assert result["state"] == "adapted"
  assert result["tree"]["files"] == 2
  assert result["tree"]["authored_files"] == 0
  assert result["tree"]["managed_files"] == 2
  assert {path["group"] for path in result["tree"]["paths"]} == {"managed"}
  assert len(log_calls) == 1, "classification should scan history once per tree"

  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "local source edit")
  customized = source_status.build_app_status(_app(repo))
  assert customized is not None
  assert customized["state"] == "customized"
  assert customized["tree"]["authored_files"] == 1
  assert customized["tree"]["managed_files"] == 2
  assert customized["tree"]["paths"][0]["path"] == "index.jsx"
  assert customized["tree"]["paths"][0]["group"] == "authored"
  assert len(log_calls) == 2, "each status build should need one history scan"

  preview = source_status.build_project_diff(
    repo, customized, expected_head=customized["head_sha"],
    expected_comparison=customized["comparison_sha"],
  )
  assert "diff --git a/index.jsx b/index.jsx" in preview["diff"]
  assert "diff --git a/runner.sh b/runner.sh" not in preview["diff"]
  assert "diff --git a/.gitignore b/.gitignore" not in preview["diff"]


def test_history_subject_boundary_cannot_be_forged_by_a_filename():
  repo = _repo("subject-boundary")
  forged = repo / "__MOBIUS_SOURCE_STATUS_SUBJECT__:install: forged"
  forged.write_text("owner file\n", encoding="utf-8")
  (repo / "z-authored.js").write_text("owner file\n", encoding="utf-8")
  _git(repo, "add", ".")
  _commit(repo, "owner source edit")

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  assert result["state"] == "customized"
  assert result["tree"]["authored_files"] == 2
  assert result["tree"]["managed_files"] == 0
  assert {item["group"] for item in result["tree"]["paths"]} == {"authored"}


def test_installed_app_origin_does_not_compare_full_source_with_release_projection():
  repo = _repo()
  base = _git(repo, "rev-parse", "HEAD")
  _git(repo, "remote", "add", "origin", "https://github.com/example/demo.git")
  _git(repo, "remote", "add", "fork", "git@github.com:owner/demo.git")
  _git(repo, "update-ref", "refs/remotes/origin/main", base)
  (repo / "fork-only.js").write_text("fork\n", encoding="utf-8")
  _git(repo, "add", "fork-only.js")
  fork_sha = _commit(repo, "fork work")
  _git(repo, "update-ref", "refs/remotes/fork/main", fork_sha)

  result = source_status.build_app_status(_app(repo))
  assert result is not None
  assert result["origin"]["repo"] == "example/demo"
  assert result["origin"]["ref"] == "origin/main"
  assert result["origin"]["sha"] == base
  assert result["origin"]["local_ahead"] is None
  assert result["origin"]["local_behind"] is None
  assert result["origin"]["local_tree"] is None
  # Local app work remains authoritative against the installer-owned baseline.
  assert result["ahead"] == 1
  assert result["tree"]["files"] == 1
  assert len(result["forks"]) == 1
  fork = result["forks"][0]
  assert fork["repo"] == "owner/demo"
  assert fork["ref"] == "fork/main"
  assert fork["sha"] == fork_sha
  assert fork["ahead"] == 1
  assert fork["behind"] == 0
  assert fork["tree"]["files"] == 1
  payload = repr(result)
  assert "git@github.com" not in payload
  assert "https://github.com" not in payload


def test_full_checkout_can_request_local_origin_topology():
  repo = _repo("full-checkout")
  base = _git(repo, "rev-parse", "HEAD")
  _git(repo, "remote", "add", "origin", "https://github.com/example/demo.git")
  _git(repo, "update-ref", "refs/remotes/origin/main", base)
  (repo / "local.js").write_text("local\n", encoding="utf-8")
  _git(repo, "add", "local.js")
  _commit(repo, "local source edit")

  origin, forks = source_status._remote_topology(
    repo, "example/demo", compare_local=True,
  )

  assert forks == []
  assert origin["local_ahead"] == 1
  assert origin["local_behind"] == 0
  assert origin["local_tree"]["files"] == 1


def test_diverged_counts_and_sanitized_github_identity():
  repo = _repo()
  _git(repo, "checkout", "-q", "upstream")
  (repo / "remote.js").write_text("remote\n", encoding="utf-8")
  _git(repo, "add", "remote.js")
  _commit(repo, "incoming")
  _git(repo, "checkout", "-q", "main")
  (repo / "local.js").write_text("local\n", encoding="utf-8")
  _git(repo, "add", "local.js")
  _commit(repo, "local")
  _git(repo, "remote", "add", "origin", "git@github.com:example/private-demo.git")

  result = source_status.build_app_status(_app(repo))
  assert result is not None
  assert result["state"] == "diverged"
  assert result["behind"] == 1
  assert result["ahead"] == 1
  assert result["reconciliation"]["local_only_paths"] == ["local.js"]
  assert result["reconciliation"]["new_upstream_paths"] == ["remote.js"]
  assert result["reconciliation"]["unresolved_conflict_paths"] == []
  assert result["canonical_repo"] == "example/private-demo"
  payload = repr(result)
  assert str(repo) not in payload
  assert "git@github.com" not in payload


def test_endpoint_equal_sibling_histories_are_semantically_aligned():
  repo = _repo("same-endpoint")
  base = _git(repo, "rev-parse", "HEAD")
  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "local spelling")

  _git(repo, "checkout", "-q", "upstream")
  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "shared spelling")
  _git(repo, "checkout", "-q", "main")

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  assert result["ahead"] == 1
  assert result["behind"] == 1
  assert result["tree"]["files"] == 0
  assert result["reconciliation"]["local_only_count"] == 0
  assert result["reconciliation"]["new_upstream_count"] == 0
  assert result["state"] == "aligned"
  assert _git(repo, "merge-base", "main", "upstream") == base


def test_exact_orphan_origin_tree_suppresses_a_stale_installer_baseline():
  repo = _repo("origin-tree-witness")
  base = _git(repo, "rev-parse", "HEAD")
  _git(repo, "remote", "add", "origin", "https://github.com/example/demo.git")

  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "local projection")

  _git(repo, "checkout", "-q", "--orphan", "shared")
  _git(repo, "rm", "-q", "-r", "--cached", ".")
  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  shared = _commit(repo, "landed source")
  _git(repo, "update-ref", "refs/remotes/origin/main", shared)
  _git(repo, "checkout", "-q", "main")
  _git(repo, "branch", "-D", "shared")

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  assert result["base_ref"] == "upstream"
  assert result["base_sha"] == base
  assert result["origin"]["head_tree_matches_origin"] is True
  assert result["comparison_ref"] == "origin/main"
  assert result["comparison_sha"] == shared
  assert result["tree"]["files"] == 0
  assert result["reconciliation"]["local_only_count"] == 0
  assert result["reconciliation"]["new_upstream_count"] == 0
  assert result["state"] == "aligned"
  merge_base = subprocess.run(
    ["git", "-C", str(repo), "merge-base", "main", "origin/main"],
    capture_output=True,
    check=False,
  )
  assert merge_base.returncode != 0


def test_exact_origin_commit_never_hides_live_working_files():
  repo = _repo("origin-tree-with-working")
  head = _git(repo, "rev-parse", "HEAD")
  _git(repo, "remote", "add", "origin", "https://github.com/example/demo.git")
  _git(repo, "update-ref", "refs/remotes/origin/main", head)
  (repo / "owner-draft.js").write_text("draft\n", encoding="utf-8")

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  assert result["origin"]["head_tree_matches_origin"] is True
  assert result["comparison_ref"] == "origin/main"
  assert result["state"] == "working"
  assert result["working"]["untracked"] == 1


def test_nonmatching_package_tree_keeps_installer_projection_comparison():
  repo = _repo("origin-package-files")
  base = _git(repo, "rev-parse", "HEAD")
  _git(repo, "remote", "add", "origin", "https://github.com/example/demo.git")
  _git(repo, "checkout", "-q", "-b", "full-source", base)
  (repo / "package-only.md").write_text("not installed\n", encoding="utf-8")
  _git(repo, "add", "package-only.md")
  full_source = _commit(repo, "package source")
  _git(repo, "update-ref", "refs/remotes/origin/main", full_source)
  _git(repo, "checkout", "-q", "main")
  (repo / "owner.js").write_text("owner\n", encoding="utf-8")
  _git(repo, "add", "owner.js")
  _commit(repo, "owner source")

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  assert result["origin"]["head_tree_matches_origin"] is False
  assert result["comparison_ref"] == "upstream"
  assert result["tree"]["paths"][0]["path"] == "owner.js"
  assert "package-only.md" not in repr(result["tree"])


def test_disjoint_same_file_edits_are_classified_as_compatible():
  repo = _repo("compatible-overlap")
  (repo / "index.jsx").write_text(
    "first = 1\nkeep_a = 2\nkeep_b = 3\nlast = 4\n",
    encoding="utf-8",
  )
  _git(repo, "add", "index.jsx")
  _commit(repo, "shared multiline base")
  _git(repo, "branch", "-f", "upstream", "HEAD")

  (repo / "index.jsx").write_text(
    "first = 10\nkeep_a = 2\nkeep_b = 3\nlast = 4\n",
    encoding="utf-8",
  )
  _git(repo, "add", "index.jsx")
  _commit(repo, "local first line")

  _git(repo, "checkout", "-q", "upstream")
  (repo / "index.jsx").write_text(
    "first = 1\nkeep_a = 2\nkeep_b = 3\nlast = 40\n",
    encoding="utf-8",
  )
  _git(repo, "add", "index.jsx")
  _commit(repo, "upstream second line")
  _git(repo, "checkout", "-q", "main")

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  receipt = result["reconciliation"]
  assert receipt["local_only_paths"] == []
  assert receipt["new_upstream_paths"] == []
  assert receipt["compatible_paths"] == ["index.jsx"]
  assert receipt["compatible_count"] == 1
  assert receipt["unresolved_conflict_paths"] == []
  assert result["state"] == "diverged"


def test_managed_classification_does_not_depend_on_the_path_preview(monkeypatch):
  repo = _repo("managed-beyond-preview")
  (repo / "authored.js").write_text("owner\n", encoding="utf-8")
  _git(repo, "add", "authored.js")
  _commit(repo, "owner change")
  (repo / "managed.js").write_text("installer\n", encoding="utf-8")
  _git(repo, "add", "managed.js")
  _commit(repo, "install: adapt package")
  monkeypatch.setattr(source_status, "_PATH_PREVIEW", 1)

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  assert result["tree"]["truncated"] is True
  assert result["tree"]["managed_files"] == 1
  assert result["reconciliation"]["local_only_paths"] == ["authored.js"]
  assert result["reconciliation"]["local_only_count"] == 1


def test_reconciliation_degrades_only_for_expected_runtime_failures(
  monkeypatch,
):
  repo = _repo("reconciliation-failures")

  def expected_failure(*_args, **_kwargs):
    raise RuntimeError("git comparison failed")

  monkeypatch.setattr(app_git, "preview_reconciliation", expected_failure)
  assert source_status._reconciliation_summary(
    repo, "main", "upstream",
  )["available"] is False

  def programming_error(*_args, **_kwargs):
    raise AssertionError("classifier invariant broke")

  monkeypatch.setattr(app_git, "preview_reconciliation", programming_error)
  with pytest.raises(AssertionError, match="classifier invariant broke"):
    source_status._reconciliation_summary(repo, "main", "upstream")


def _repo_with_landed_change(name: str = "semantic-source-map") -> Path:
  """Local follow-up work over a reviewed change that a release also carries."""
  repo = _repo(name)
  base = _git(repo, "rev-parse", "upstream")

  (repo / "index.jsx").write_text("export default 'shared'\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  reviewed = _commit(repo, "reviewed contribution")
  reviewed_diff = app_git._canonical_diff(repo, base, reviewed)
  assert reviewed_diff is not None
  digest = hashlib.sha256(reviewed_diff).hexdigest()
  assert app_git.record_pending_equivalent_change(
    repo,
    base_sha=base,
    head_sha=reviewed,
    source_sha=reviewed,
    diff_sha256=digest,
    contribution_id="source-map-shared",
  )

  (repo / "index.jsx").write_text(
    "export default 'local followup'\n", encoding="utf-8",
  )
  _git(repo, "add", "index.jsx")
  _commit(repo, "later local work")

  _git(repo, "checkout", "-q", "upstream")
  (repo / "index.jsx").write_text("export default 'shared'\n", encoding="utf-8")
  (repo / "incoming.js").write_text(
    "export default 'incoming'\n", encoding="utf-8",
  )
  _git(repo, "add", ".")
  upstream = _commit(repo, "squash plus independent upstream")
  _git(repo, "checkout", "-q", "main")
  landed = app_git.mark_equivalent_change_landed(
    repo, digest, upstream_sha=upstream,
  )
  assert landed
  return repo


def test_reviewed_shared_change_is_removed_from_remaining_source_inventory():
  result = source_status.build_app_status(_app(_repo_with_landed_change()))

  assert result is not None
  receipt = result["reconciliation"]
  assert receipt["proven_present"] == ["source-map-shared"]
  assert receipt["local_only_paths"] == ["index.jsx"]
  assert receipt["new_upstream_paths"] == ["incoming.js"]
  assert receipt["unresolved_conflict_paths"] == []
  assert result["state"] == "diverged"


def test_local_only_and_invalid_source_paths_degrade_safely(tmp_path):
  repo = _repo("local-only")
  _git(repo, "branch", "-D", "upstream")
  result = source_status.build_app_status(_app(repo))
  assert result is not None
  assert result["state"] == "local_only"
  assert result["base_sha"] is None

  outside = tmp_path / "outside"
  outside.mkdir()
  assert source_status.build_app_status(_app(outside)) is None

  numeric = Path(get_settings().data_dir) / "apps" / "66"
  numeric.mkdir(parents=True, exist_ok=True)
  assert source_status.build_app_status(_app(numeric)) is None

  target = Path(get_settings().data_dir) / "apps" / "target"
  target.mkdir()
  link = Path(get_settings().data_dir) / "apps" / "linked"
  link.symlink_to(target, target_is_directory=True)
  assert source_status.build_app_status(_app(link)) is None


def test_git_output_with_non_utf8_path_is_safely_sanitized():
  repo = _repo("odd-path")
  raw_name = b"odd-\xff.js"
  raw_path = bytes(repo) + b"/" + raw_name
  with open(raw_path, "wb") as handle:
    handle.write(b"export default 1\n")

  result = source_status.build_app_status(_app(repo))

  assert result is not None
  assert result["working"]["files"] == 1
  assert result["working"]["untracked"] == 1
  assert result["working"]["paths"][0]["path"] == "odd-�.js"


def test_local_changes_since_a_proposal_source_survive_rewritten_history(
  monkeypatch,
):
  repo = _repo("since-demo")
  (repo / "a.js").write_text("a1\n", encoding="utf-8")
  (repo / "b.js").write_text("b1\n", encoding="utf-8")
  _git(repo, "add", "a.js", "b.js")
  proposal_source = _commit(repo, "local work")
  # A platform-style reconcile rebuilds the live branch, so the proposal's
  # source commit is no longer an ancestor of HEAD. Only b.js really moved.
  _git(repo, "checkout", "-q", "-b", "rebuilt", "upstream")
  (repo / "a.js").write_text("a1\n", encoding="utf-8")
  (repo / "b.js").write_text("b2\n", encoding="utf-8")
  _git(repo, "add", "a.js", "b.js")
  _commit(repo, "reconciled")
  assert subprocess.run(
    ["git", "-C", str(repo), "merge-base", "--is-ancestor",
     proposal_source, "HEAD"],
  ).returncode != 0
  # Contribute sends every project's recorded sources to every project, so
  # most are unknown here; those must cost no per-commit processes.
  others = [f"{n:040x}" for n in range(1, 40)]
  real_git = source_status._git
  since_calls = []

  def counted_git(target, *args, **kwargs):
    if args[:1] == ("cat-file",) or args[:2] == ("diff", "--no-renames"):
      since_calls.append(args[:2])
    return real_git(target, *args, **kwargs)

  monkeypatch.setattr(source_status, "_git", counted_git)

  project = source_status.build_app_status(
    _app(repo), since=source_status.source_commits(
      [proposal_source.upper(), proposal_source, "not-a-sha", *others],
    ),
  )

  changed = project["reconciliation"]["local_changed_since"]
  assert changed == {proposal_source: ["b.js"]}
  assert since_calls == [
    ("cat-file", "--batch-check=%(objecttype)"),
    ("diff", "--no-renames"),
  ], "one batch existence check, then one diff per known commit"
  assert set(project["reconciliation"]["local_only_paths"]) == {"a.js", "b.js"}


def test_source_commits_are_distinct_full_ids_and_bounded():
  shas = [f"{n:040x}" for n in range(100)]
  assert source_status.source_commits(shas + shas[:3]) == tuple(shas[:64])
  assert source_status.source_commits(["abc", "", None]) == ()


def test_an_unmoved_repository_is_not_compared_again_but_its_edits_are_read(monkeypatch):
  repo = _repo()
  compared = []
  real = source_status._compare_commits
  monkeypatch.setattr(
    source_status, "_compare_commits",
    lambda target, **kwargs: compared.append(target) or real(target, **kwargs),
  )
  assert source_status.build_app_status(_app(repo))["state"] == "aligned"
  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  edited = source_status.build_app_status(_app(repo))
  assert (edited["state"], edited["working"]["files"]) == ("working", 1)
  _git(repo, "branch", "another-chats-work")
  source_status.build_app_status(_app(repo))
  assert len(compared) == 1


@pytest.mark.parametrize("move", [
  lambda repo: _commit(repo, "local work", allow_empty=True),
  lambda repo: _git(repo, "update-ref", "refs/heads/upstream", _commit(repo, "release", allow_empty=True)),
  lambda repo: _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD"),
  lambda repo: _git(repo, "remote", "add", "origin", "https://github.com/example/other.git"),
  lambda repo: _git(repo, "checkout", "-q", "--detach"),
], ids=["commit", "update source", "fetched ref", "remote", "detached"])
def test_a_kept_comparison_equals_a_fresh_one_after_anything_moves(move):
  repo = _repo()
  source_status.build_app_status(_app(repo))
  move(repo)
  kept = source_status.build_app_status(_app(repo))
  source_status._kept_comparisons.clear()
  assert kept == source_status.build_app_status(_app(repo))


def test_a_comparison_git_could_not_finish_is_asked_again(monkeypatch):
  repo = _repo()
  with monkeypatch.context() as broken:
    broken.setattr(app_git, "endpoint_diff_paths", lambda *args, **kwargs: None)
    assert not source_status.build_app_status(_app(repo))["reconciliation"]["available"]
  assert source_status.build_app_status(_app(repo))["reconciliation"]["available"]


def test_deepening_a_shallow_clone_is_compared_again_although_no_ref_moved(tmp_path):
  repo = _repo()
  _git(repo, "checkout", "-q", "upstream")
  (repo / "index.jsx").write_text("export default 2\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "release")
  _git(repo, "checkout", "-q", "main")
  clone = Path(get_settings().data_dir) / "apps" / "shallow"
  _git(tmp_path, "clone", "-q", "--depth=1", "--no-single-branch", f"file://{repo}", str(clone))
  _git(clone, "branch", "upstream", "origin/upstream")
  # Compare with the update source, not with an origin that has the same files.
  _git(clone, "remote", "rename", "origin", "source")
  app = _app(clone)
  shallow = source_status.build_app_status(app)
  refs = _git(clone, "for-each-ref")
  _git(clone, "fetch", "-q", "--unshallow")
  assert _git(clone, "for-each-ref") == refs
  deepened = source_status.build_app_status(app)
  source_status._kept_comparisons.clear()
  assert deepened == source_status.build_app_status(app)
  assert (shallow["state"], deepened["state"]) == ("conflict", "incoming")


def _conflicting_repo() -> Path:
  repo = _repo()
  (repo / "index.jsx").write_text("export default 'mine'\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "local")
  _git(repo, "checkout", "-q", "upstream")
  (repo / "index.jsx").write_text("export default 'theirs'\n", encoding="utf-8")
  _git(repo, "add", "index.jsx")
  _commit(repo, "release")
  _git(repo, "checkout", "-q", "main")
  _git(repo, "remote", "add", "origin", "https://github.com/example/app.git")
  _git(repo, "update-ref", "refs/remotes/origin/main", "upstream")
  _git(repo, "remote", "add", "fork", "https://github.com/someone/app.git")
  _git(repo, "update-ref", "refs/remotes/fork/main", "main")
  return repo


def _repo_with_resolved_change() -> Path:
  """The owner resolved a reviewed change by hand; a release carries the original."""
  repo = _repo("resolved-by-hand")
  base = _git(repo, "rev-parse", "upstream")

  def write(branch: str, form: str, **extra: str) -> str:
    _git(repo, "checkout", "-q", branch)
    (repo / "index.jsx").write_text(f"export default '{form}'\n", encoding="utf-8")
    for name, text in extra.items():
      (repo / f"{name}.js").write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    return _commit(repo, form)

  _git(repo, "branch", "review")
  reviewed = write("review", "published", shared="reviewed\n")
  source = write("main", "adapted", shared="reviewed\n")
  upstream = write("upstream", "published", shared="reviewed\n", incoming="new\n")
  _git(repo, "checkout", "-q", "main")
  digest = hashlib.sha256(app_git._canonical_diff(repo, base, reviewed)).hexdigest()
  resolution = app_git.preview_source_resolution(
    repo, base_sha=base, head_sha=reviewed, source_sha=source, diff_sha256=digest,
  )
  app_git._write_equivalence_anchor(
    repo, prefix=app_git._EQUIVALENCE_LANDED_PREFIX, base_sha=base,
    head_sha=reviewed, source_sha=source, diff_sha256=digest,
    contribution_id="resolved", upstream_sha=upstream,
    proof_mode="reviewed_source_resolution",
    source_resolution_sha256=resolution.diff_sha256,
    source_resolution_captured_sha=source,
  )
  return repo


@pytest.mark.parametrize("build, breaks", [
  (_conflicting_repo, "cannot start"), (_repo_with_landed_change, "exits early"),
  (_repo_with_resolved_change, "cannot start"),
])
def test_no_answer_with_a_broken_git_step_outlives_one_read(monkeypatch, build, breaks):
  app = _app(build())
  source = (_git(Path(app["source_dir"]), "rev-parse", "HEAD~1"),)
  read = lambda: source_status.build_app_status(app, since=source)
  source_status._kept_comparisons.clear()
  healthy = read()
  assert source_status._kept_comparisons, "a healthy comparison is kept"

  popen, started, broken = subprocess.Popen, [], None

  def start(command, *args, **kwargs):
    started.append(command)
    if len(started) - 1 != broken:
      return popen(command, *args, **kwargs)
    if breaks == "cannot start":
      raise OSError("no process available")
    return popen(["sh", "-c", "exit 128"], *args, **kwargs)

  monkeypatch.setattr(subprocess, "Popen", start)
  source_status._kept_comparisons.clear()
  read()
  steps = len(started)
  assert steps > 20
  for broken in range(steps):
    source_status._kept_comparisons.clear()
    started.clear()
    try:
      read()
    except (OSError, subprocess.SubprocessError):
      pass
    step = started[broken]
    broken_step, broken = broken, None
    assert read() == healthy, f"step {broken_step} stuck: {step}"


@pytest.mark.parametrize("owner, name", [
  (tempfile, "mkdtemp"), (Path, "write_text"),
], ids=["temporary folder", "object list"])
def test_a_proof_that_had_no_room_to_run_is_asked_again(monkeypatch, owner, name):
  app = _app(_repo_with_resolved_change())
  source_status._kept_comparisons.clear()
  with monkeypatch.context() as full_disk:
    def no_space(*_args, **_kwargs):
      raise OSError("No space left on device")
    full_disk.setattr(owner, name, no_space)
    assert source_status.build_app_status(app)["state"] == "conflict"
  healthy = source_status.build_app_status(app)
  assert healthy["state"] == "diverged"
  assert healthy["reconciliation"]["proven_present"] == ["resolved"]


def test_a_merged_change_that_is_not_fetched_yet_does_not_stop_reuse():
  repo = _repo_with_landed_change()
  head = _git(repo, "rev-parse", "HEAD")
  app_git._write_equivalence_anchor(
    repo, prefix=app_git._EQUIVALENCE_LANDED_PREFIX, base_sha=f"{head}~1",
    head_sha=head, source_sha=head, diff_sha256="a" * 64,
    contribution_id="not-fetched", upstream_sha="f" * 40, proof_mode="exact_tree",
  )
  source_status._kept_comparisons.clear()
  source_status.build_app_status(_app(repo))
  assert repo in source_status._kept_comparisons
