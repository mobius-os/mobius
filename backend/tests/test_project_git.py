"""Project Git projections stay confined, bounded, and useful for diffs."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app import models
from app import project_git


def _git(cwd: Path, *args: str) -> str:
  result = subprocess.run(
    ["git", "-C", str(cwd), *args],
    check=True,
    capture_output=True,
    text=True,
    env={
      **os.environ,
      "GIT_AUTHOR_NAME": "Test",
      "GIT_AUTHOR_EMAIL": "test@example.com",
      "GIT_COMMITTER_NAME": "Test",
      "GIT_COMMITTER_EMAIL": "test@example.com",
    },
  )
  return result.stdout.strip()


@pytest.fixture
def shared_data_root():
  """The test data dir, which a test may turn into the shared /data repo.

  The data dir lives for the whole worker session, so a repository left at
  its root would sit above every later test's files: another route's "no
  repository here" answer would find it instead. Remove it afterwards."""
  data_root = Path(os.environ["DATA_DIR"])
  yield data_root
  shutil.rmtree(data_root / ".git", ignore_errors=True)
  (data_root / "outside.txt").unlink(missing_ok=True)


def _project_root(db, project: dict) -> Path:
  row = db.get(models.Project, project["id"])
  return Path(os.environ["DATA_DIR"]) / row.root_path


def _write_file(
  client, auth: dict, project_id: str, path: str, content: str,
  expected_revision: str | None = None,
) -> str:
  response = client.put(
    f"/api/projects/{project_id}/file?path={path}", headers=auth,
    json={"content": content, "expected_revision": expected_revision},
  )
  assert response.status_code == 200, response.text
  return response.json()["revision"]


def test_project_without_git_reports_ordinary_unavailability(client, auth):
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "No repository", "template_id": "blank"},
  ).json()
  response = client.get(
    f"/api/projects/{project['id']}/git/status", headers=auth,
  )
  assert response.status_code == 200
  assert response.json() == {
    "available": False,
    "branch": None,
    "head": None,
    "repository_scope": None,
    "changes": [],
    "counts": {},
    "truncated": False,
  }


def test_shared_repository_is_scoped_to_project_and_exposes_changed_lines(
  client, auth, db, shared_data_root,
):
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Git project", "template_id": "blank"},
  ).json()
  root = _project_root(db, project)
  data_root = shared_data_root
  main_revision = _write_file(
    client, auth, project["id"], "main.py", "one\ntwo\nthree\n",
  )
  _git(data_root, "init", "-b", "main")
  _git(data_root, "add", "--", root.relative_to(data_root).as_posix())
  _git(data_root, "commit", "-m", "Baseline")
  (data_root / "outside.txt").write_text("not this project")

  _write_file(
    client, auth, project["id"], "main.py", "one\nTWO\nthree\nfour\n",
    main_revision,
  )
  _write_file(client, auth, project["id"], "notes.txt", "new\nnotes\n")
  _write_file(
    client, auth, project["id"], "artifacts/demo/output.txt", "generated",
  )

  status = client.get(
    f"/api/projects/{project['id']}/git/status", headers=auth,
  )
  assert status.status_code == 200, status.text
  body = status.json()
  assert body["available"] is True
  assert body["branch"] == "main"
  assert body["repository_scope"] == "shared"
  assert body["counts"] == {"modified": 1, "untracked": 1}
  assert body["changes"] == [
    {"path": "main.py", "status": "modified", "staged": False, "additions": 2, "deletions": 1, "binary": False},
    {"path": "notes.txt", "status": "untracked", "staged": False, "additions": 2, "deletions": 0, "binary": False},
  ]

  diff = client.get(
    f"/api/projects/{project['id']}/git/diff?path=main.py", headers=auth,
  )
  assert diff.status_code == 200, diff.text
  assert diff.json()["status"] == "modified"
  assert diff.json()["additions"] == 2
  assert diff.json()["deletions"] == 1
  assert diff.json()["changed_lines"] == [2, 4]

  untracked = client.get(
    f"/api/projects/{project['id']}/git/diff?path=notes.txt", headers=auth,
  ).json()
  assert untracked["status"] == "untracked"
  assert untracked["additions"] == 2
  assert untracked["changed_lines"] == [1, 2]


def test_project_owned_repository_takes_precedence(client, auth, db):
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Owned repository", "template_id": "blank"},
  ).json()
  root = _project_root(db, project)
  main_revision = _write_file(
    client, auth, project["id"], "main.py", "original\n",
  )
  _git(root, "init", "-b", "project-main")
  _git(root, "add", "--", "main.py")
  _git(root, "commit", "-m", "Baseline")
  _write_file(
    client, auth, project["id"], "main.py", "changed\n", main_revision,
  )

  body = client.get(
    f"/api/projects/{project['id']}/git/status", headers=auth,
  ).json()
  assert body["repository_scope"] == "project"
  assert body["branch"] == "project-main"
  assert body["changes"] == [
    {"path": "main.py", "status": "modified", "staged": False, "additions": 1, "deletions": 1, "binary": False},
  ]


def test_owner_can_initialize_and_commit_only_a_project_owned_repository(
  client, auth, db,
):
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Versioned project", "template_id": "blank"},
  ).json()
  root = _project_root(db, project)
  main_revision = _write_file(
    client, auth, project["id"], "main.py", "first\n",
  )

  initialized = client.post(
    f"/api/projects/{project['id']}/git/init", headers=auth,
  )
  assert initialized.status_code == 200, initialized.text
  initial = initialized.json()
  assert initial["repository_scope"] == "project"
  assert initial["branch"] == "main"
  assert initial["head"]
  assert initial["changes"] == []

  _write_file(
    client, auth, project["id"], "main.py", "second\n", main_revision,
  )
  committed = client.post(
    f"/api/projects/{project['id']}/git/commit", headers=auth,
    json={"message": "Update the greeting", "expected_head": initial["head"]},
  )
  assert committed.status_code == 200, committed.text
  assert committed.json()["changes"] == []
  assert committed.json()["head"] != initial["head"]
  assert _git(root, "log", "-1", "--pretty=%s") == "Update the greeting"


def test_cancelled_init_holds_the_source_lock_until_git_finishes(
  client, auth, db, monkeypatch,
):
  import asyncio

  from app import fs_locks
  from app.deps import ProjectPrincipal
  from app.routes import projects as routes
  from tests.cancel_helpers import BlockedWorker, cancel_while_worker_blocked

  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Cancelled init", "template_id": "blank"},
  ).json()
  root = _project_root(db, project)
  worker = BlockedWorker(wraps=project_git.initialize_project)
  monkeypatch.setattr(project_git, "initialize_project", worker)
  principal = ProjectPrincipal(owner=db.query(models.Owner).one(), role="owner")

  outcome = asyncio.run(cancel_while_worker_blocked(
    fs_locks.source_dir_lock(str(root)),
    lambda: routes.initialize_project_git(project["id"], principal, db),
    worker,
  ))

  assert isinstance(outcome, asyncio.CancelledError), repr(outcome)
  assert (root / ".git").is_dir()


def test_commit_route_refuses_to_stage_the_shared_data_repository(
  client, auth, db, shared_data_root,
):
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Nested project", "template_id": "blank"},
  ).json()
  root = _project_root(db, project)
  data_root = shared_data_root
  main_revision = _write_file(
    client, auth, project["id"], "main.py", "first\n",
  )
  _git(data_root, "init", "-b", "main")
  _git(data_root, "add", "--", root.relative_to(data_root).as_posix())
  _git(data_root, "commit", "-m", "Baseline")
  _write_file(
    client, auth, project["id"], "main.py", "second\n", main_revision,
  )

  response = client.post(
    f"/api/projects/{project['id']}/git/commit", headers=auth,
    json={"message": "Must not escape"},
  )
  assert response.status_code == 409
  assert "shared repository" in response.json()["detail"]


def test_github_remote_flow_reviews_pushes_and_fast_forward_pulls(
  client, auth, db, tmp_path,
):
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Remote project", "template_id": "blank"},
  ).json()
  root = _project_root(db, project)
  _write_file(client, auth, project["id"], "README.md", "local\n")
  client.post(f"/api/projects/{project['id']}/git/init", headers=auth)

  bare = tmp_path / "remote.git"
  _git(tmp_path, "init", "--bare", str(bare))
  # Keep the stored origin truthful while transparently routing this isolated
  # test to a local bare repository.
  _git(
    root, "config", f"url.file://{bare.as_posix()}.insteadOf",
    "https://github.com/example/shared-project.git",
  )
  assert project_git.connect_github_remote(root, "example/shared-project") == "example/shared-project"
  connected = project_git.project_remote_status(root)
  assert connected["connected"] is True
  assert connected["repository"] == "example/shared-project"
  assert connected["ahead"] == 1
  assert connected["commits"][0]["subject"] == "Start project"

  pushed = project_git.push_project(root, connected["head"])
  assert pushed["ahead"] == 0
  assert pushed["upstream"] == "origin/main"
  _git(bare, "symbolic-ref", "HEAD", "refs/heads/main")

  peer = tmp_path / "peer"
  _git(tmp_path, "clone", str(bare), str(peer))
  _git(peer, "config", "user.name", "Peer")
  _git(peer, "config", "user.email", "peer@example.com")
  (peer / "README.md").write_text("from GitHub\n")
  _git(peer, "add", "README.md")
  _git(peer, "commit", "-m", "Update remotely")
  _git(peer, "push", "origin", "main")

  fetched = project_git.fetch_project(root)
  assert fetched["behind"] == 1
  pulled = project_git.pull_project(root, pushed["head"])
  assert pulled["behind"] == 0
  assert (root / "README.md").read_text() == "from GitHub\n"


@pytest.mark.parametrize("branch", ["main", "heads/main"])
def test_branch_identity_preserves_tracking_when_a_tag_has_the_same_name(tmp_path, branch):
  _git(tmp_path, "init", "-b", branch)
  _git(tmp_path, "commit", "--allow-empty", "-m", "Base")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  _git(tmp_path, "update-ref", "refs/remotes/origin/release", "HEAD")
  _git(tmp_path, "config", f"branch.{branch}.remote", "origin")
  _git(tmp_path, "config", f"branch.{branch}.merge", "refs/heads/release")
  _git(tmp_path, "tag", branch)

  status = project_git.project_remote_status(tmp_path)
  assert status["branch"] == project_git.project_status(tmp_path)["branch"] == branch
  assert status["upstream"] == "origin/release"
  assert status["push_branch"] == "release"


def test_project_push_uses_the_branch_reviewed_in_remote_status(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Remote base")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Reviewed change")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  _git(tmp_path, "update-ref", "refs/remotes/origin/release", "HEAD^")
  _git(tmp_path, "branch", "--set-upstream-to=origin/release", "main")
  commands = []
  monkeypatch.setattr(project_git, "_run_git_write", lambda root, *args, **kw: commands.append(args))
  status = project_git.project_remote_status(tmp_path)
  assert status["upstream"] == "origin/release"
  assert status["push_branch"] == "release"
  assert status["ahead"] == 1

  project_git.push_project(tmp_path, status["head"], status["push_branch"])

  head = _git(tmp_path, "rev-parse", "HEAD")
  pushes = [command for command in commands if command[0] == "push"]
  assert pushes == [("push", "origin", f"{head}:refs/heads/release")]


@pytest.mark.parametrize("separator", ["\u2028", "\v"])
def test_commit_subject_text_separators_are_not_history_records(tmp_path, separator):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  subject = f"One{separator}two\tcontinued"
  _git(tmp_path, "commit", "--allow-empty", "-m", subject)

  status = project_git.project_remote_status(tmp_path)
  assert status["ahead"] == 1
  assert status["commits"] == [{"id": _git(tmp_path, "rev-parse", "--short", "HEAD"), "subject": subject}]


def test_truncated_history_omits_the_partial_commit_record(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  _git(tmp_path, "commit", "--allow-empty", "-m", "x" * 33000)
  _git(tmp_path, "commit", "--allow-empty", "-m", "Complete")

  status = project_git.project_remote_status(tmp_path)
  assert status["ahead"] == 2
  assert [entry["subject"] for entry in status["commits"]] == ["Complete"]


def test_history_subjects_stay_utf8_when_git_log_output_encoding_differs(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Café")
  _git(tmp_path, "config", "i18n.logOutputEncoding", "ISO-8859-1")

  status = project_git.project_remote_status(tmp_path)
  assert [entry["subject"] for entry in status["commits"]] == ["Café"]


def test_project_push_refuses_a_local_upstream_that_looks_like_origin(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Base")
  _git(tmp_path, "branch", "origin/release")
  _git(tmp_path, "branch", "--set-upstream-to=origin/release", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  writes = []
  monkeypatch.setattr(project_git, "_run_git_write", lambda root, *args, **kw: writes.append(args))
  assert project_git.project_remote_status(tmp_path)["push_branch"] is None

  with pytest.raises(project_git.GitProjectError, match="Track a branch on the connected"):
    project_git.push_project(tmp_path)

  assert writes == []


@pytest.mark.parametrize("shadow", ["branch", "tag"])
def test_remote_status_compares_the_tracking_ref_not_a_local_namesake(tmp_path, shadow):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Base")
  _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Unpublished")
  _git(tmp_path, shadow, "origin/main")

  status = project_git.project_remote_status(tmp_path)
  assert status["upstream"] == "origin/main"
  assert status["ahead"] == 1
  assert [entry["subject"] for entry in status["commits"]] == ["Unpublished"]


def test_pull_fast_forwards_to_the_tracking_ref_not_a_local_namesake(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Base")
  _git(tmp_path, "checkout", "-b", "origin/main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Local branch only")
  _git(tmp_path, "checkout", "-b", "incoming", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Remote change")
  _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
  _git(tmp_path, "checkout", "main")
  monkeypatch.setattr(project_git, "_fetch_origin", lambda context: None)

  status = project_git.pull_project(tmp_path)
  assert _git(tmp_path, "rev-parse", "HEAD") == _git(tmp_path, "rev-parse", "incoming")
  assert status["behind"] == 0


def _track_paths_named_like_the_comparison_ranges(root: Path) -> None:
  for name in ("HEAD...refs/remotes/origin/main", "refs/remotes/origin/main..HEAD"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("collision\n")
  _git(root, "add", "-A")


def test_remote_status_counts_outgoing_commits_when_a_path_matches_the_range(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  _track_paths_named_like_the_comparison_ranges(tmp_path)
  _git(tmp_path, "commit", "-m", "Base")
  _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
  _git(tmp_path, "config", "branch.main.remote", "origin")
  _git(tmp_path, "config", "branch.main.merge", "refs/heads/main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Unpublished")

  status = project_git.project_remote_status(tmp_path)
  assert (status["ahead"], status["behind"]) == (1, 0)
  assert [entry["subject"] for entry in status["commits"]] == ["Unpublished"]


def test_pull_fast_forwards_when_a_path_matches_the_range(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  _track_paths_named_like_the_comparison_ranges(tmp_path)
  _git(tmp_path, "commit", "-m", "Base")
  _git(tmp_path, "checkout", "-b", "incoming")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Remote change")
  _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
  _git(tmp_path, "checkout", "main")
  monkeypatch.setattr(project_git, "_fetch_origin", lambda context: None)

  assert project_git.project_remote_status(tmp_path)["behind"] == 1
  status = project_git.pull_project(tmp_path)
  assert _git(tmp_path, "rev-parse", "HEAD") == _git(tmp_path, "rev-parse", "incoming")
  assert status["behind"] == 0


def test_remote_status_without_upstream_counts_commits_beside_a_path_named_head(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
  (tmp_path / "HEAD").write_text("collision\n")
  _git(tmp_path, "add", "HEAD")
  _git(tmp_path, "commit", "-m", "Unpublished")

  status = project_git.project_remote_status(tmp_path)
  assert status["upstream"] is None
  assert status["ahead"] == 1
  assert [entry["subject"] for entry in status["commits"]] == ["Unpublished"]


def _project_with_bare_origin(tmp_path: Path) -> tuple[Path, Path]:
  root = tmp_path / "project"
  bare = tmp_path / "remote.git"
  root.mkdir()
  _git(tmp_path, "init", "--bare", str(bare))
  _git(root, "init", "-b", "main")
  _git(root, "commit", "--allow-empty", "-m", "Remote base")
  _git(root, "remote", "add", "origin", "https://github.com/example/project.git")
  # Keep the stored origin a GitHub URL while routing to the local bare repo.
  _git(root, "config", f"url.file://{bare.as_posix()}.insteadOf",
       "https://github.com/example/project.git")
  _git(root, "push", "origin", "main:refs/heads/release")
  _git(root, "config", "branch.main.remote", "origin")
  _git(root, "config", "branch.main.merge", "refs/heads/release")
  _git(root, "commit", "--allow-empty", "-m", "Reviewed change")
  return root, bare


def _remote_branches(bare: Path) -> dict[str, str]:
  listing = _git(bare, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)", "refs/heads")
  return dict(line.split(" ") for line in listing.splitlines())


def test_project_push_refuses_a_destination_changed_after_the_owner_reviewed_it(tmp_path):
  root, bare = _project_with_bare_origin(tmp_path)
  status = project_git.project_remote_status(root)
  assert status["push_branch"] == "release"
  before = _remote_branches(bare)
  # Something retargets the branch between the confirmation and the click.
  _git(root, "config", "branch.main.merge", "refs/heads/prod")

  with pytest.raises(project_git.GitProjectError, match="changed since this view"):
    project_git.push_project(root, status["head"], status["push_branch"])

  assert _remote_branches(bare) == before


def test_project_push_destination_comes_from_config_before_the_first_fetch(tmp_path):
  root, bare = _project_with_bare_origin(tmp_path)
  # The upstream is configured but its tracking ref was never fetched.
  _git(root, "update-ref", "-d", "refs/remotes/origin/release")
  status = project_git.project_remote_status(root)
  assert status["upstream"] is None
  assert status["push_branch"] == "release"

  pushed = project_git.push_project(root, status["head"], status["push_branch"])

  assert _remote_branches(bare) == {"release": _git(root, "rev-parse", "HEAD")}
  assert pushed["upstream"] == "origin/release"
  assert pushed["ahead"] == 0


def test_project_push_publishes_the_verified_commit_not_a_later_one(tmp_path, monkeypatch):
  root, bare = _project_with_bare_origin(tmp_path)
  status = project_git.project_remote_status(root)
  reviewed = _git(root, "rev-parse", "HEAD")
  write = project_git._run_git_write

  def commit_just_before_push(cwd, *args, **kw):
    if args[0] == "push":
      _git(root, "commit", "--allow-empty", "-m", "Not reviewed")
    return write(cwd, *args, **kw)

  monkeypatch.setattr(project_git, "_run_git_write", commit_just_before_push)
  project_git.push_project(root, status["head"], status["push_branch"])

  assert _remote_branches(bare) == {"release": reviewed}
  assert _git(root, "rev-parse", "HEAD") != reviewed


def test_project_push_route_refuses_a_stale_reviewed_destination(
  client, auth, db, tmp_path, monkeypatch,
):
  from app.routes import projects as project_routes

  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Stale destination", "template_id": "blank"},
  ).json()
  _write_file(client, auth, project["id"], "README.md", "local\n")
  client.post(f"/api/projects/{project['id']}/git/init", headers=auth)
  root = _project_root(db, project)
  bare = tmp_path / "remote.git"
  _git(tmp_path, "init", "--bare", str(bare))
  _git(root, "config", f"url.file://{bare.as_posix()}.insteadOf",
       "https://github.com/example/stale.git")
  project_git.connect_github_remote(root, "example/stale")
  monkeypatch.setattr(project_routes, "_require_project_github_connection", lambda: None)
  status = client.get(f"/api/projects/{project['id']}/git/remote", headers=auth).json()
  assert status["push_branch"] == "main"

  response = client.post(
    f"/api/projects/{project['id']}/git/push", headers=auth,
    json={"confirmed": True, "expected_head": status["head"], "expected_push_branch": "release"},
  )

  assert response.status_code == 409, response.text
  assert "changed since this view" in response.json()["detail"]
  # The repository the owner confirmed is checked the same way.
  response = client.post(
    f"/api/projects/{project['id']}/git/push", headers=auth,
    json={"confirmed": True, "expected_head": status["head"], "expected_push_branch": "main",
          "expected_repository": "example/elsewhere"},
  )
  assert response.status_code == 409, response.text
  assert _git(bare, "for-each-ref", "refs/heads") == ""


def test_project_remote_routes_keep_network_actions_owner_confirmed(
  client, auth, db,
):
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Publish review", "template_id": "blank"},
  ).json()
  _write_file(client, auth, project["id"], "README.md", "review me\n")
  client.post(f"/api/projects/{project['id']}/git/init", headers=auth)
  connect = client.post(
    f"/api/projects/{project['id']}/git/remote", headers=auth,
    json={"repository": "https://github.com/example/review.git"},
  )
  assert connect.status_code == 200, connect.text
  assert connect.json()["repository"] == "example/review"
  # Kept outside the project's folder, where an agent cannot change it.
  db.expire_all()
  assert db.get(models.Project, project["id"]).github_repository == "example/review"

  status = client.get(
    f"/api/projects/{project['id']}/git/remote", headers=auth,
  )
  assert status.status_code == 200
  assert status.json()["github_connected"] is False
  assert client.post(
    f"/api/projects/{project['id']}/git/push", headers=auth,
    json={"confirmed": False, "expected_head": status.json()["head"]},
  ).status_code == 400
  unavailable = client.post(
    f"/api/projects/{project['id']}/git/fetch", headers=auth,
  )
  assert unavailable.status_code == 409
  assert "Connect GitHub" in unavailable.json()["detail"]


def test_applied_source_status_distinguishes_clean_commits_from_deployment(tmp_path):
  root = tmp_path / 'app'
  root.mkdir()
  _git(root, 'init', '-b', 'main')
  (root / 'index.jsx').write_text('accepted')
  _git(root, 'add', '.')
  _git(root, 'commit', '-m', 'Accepted')
  accepted = _git(root, 'rev-parse', 'HEAD')
  def state():
    return project_git.applied_source_status(root, accepted, project_git.project_status(root))['state']
  assert state() == 'current'
  (root / 'index.jsx').write_text('draft')
  assert state() == 'pending'
  _git(root, 'add', '.')
  _git(root, 'commit', '-m', 'Saved locally, not applied')
  assert project_git.project_status(root)['changes'] == []
  assert state() == 'pending'
  (root / 'index.jsx').write_text('accepted')
  assert state() == 'current'
  (root / 'new.js').write_text('new input')
  assert state() == 'pending'
  assert project_git.applied_source_status(root, None, project_git.project_status(root)) == {'state': 'unknown'}
  assert project_git.applied_source_status(root, 'a' * 40, project_git.project_status(root)) == {'state': 'unknown'}


@pytest.mark.parametrize("committed", [False, True])
def test_applied_source_detects_a_move_out_of_visible_source(tmp_path, committed):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "config", "diff.renames", "true")
  (tmp_path / "source.js").write_text("export default 1\n")
  _git(tmp_path, "add", ".")
  _git(tmp_path, "commit", "-m", "Accepted")
  accepted = _git(tmp_path, "rev-parse", "HEAD")
  (tmp_path / "artifacts").mkdir()
  _git(tmp_path, "mv", "source.js", "artifacts/source.js")
  if committed:
    _git(tmp_path, "commit", "-m", "Move out of source")

  status = project_git.project_status(tmp_path)
  assert all(not row["path"].startswith("artifacts/") for row in status["changes"])
  assert project_git.applied_source_status(tmp_path, accepted, status) == {"state": "pending"}


def test_applied_source_still_ignores_moves_within_artifacts(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  (tmp_path / "artifacts").mkdir()
  (tmp_path / "artifacts/a").write_text("output")
  _git(tmp_path, "add", ".")
  _git(tmp_path, "commit", "-m", "Accepted")
  accepted = _git(tmp_path, "rev-parse", "HEAD")
  _git(tmp_path, "mv", "artifacts/a", "artifacts/b")

  status = project_git.project_status(tmp_path)
  assert project_git.applied_source_status(tmp_path, accepted, status) == {"state": "current"}


def _many_long_paths(folder: Path, count: int) -> None:
  # Enough long names to exceed the 512 KiB Git read budget when listed.
  folder.mkdir(parents=True)
  for index in range(count):
    (folder / f"{index:05d}-{'n' * 200}.js").write_text("x\n")


@pytest.mark.parametrize("destination", ["moved", "artifacts/moved"])
def test_applied_source_answers_large_committed_renames(tmp_path, destination):
  _git(tmp_path, "init", "-b", "main")
  _many_long_paths(tmp_path / "src", 1300)
  (tmp_path / "index.js").write_text("export default 1\n")
  _git(tmp_path, "add", ".")
  _git(tmp_path, "commit", "-m", "Accepted")
  accepted = _git(tmp_path, "rev-parse", "HEAD")
  (tmp_path / destination).parent.mkdir(parents=True, exist_ok=True)
  _git(tmp_path, "mv", "src", destination)
  _git(tmp_path, "commit", "-m", "Rename")

  status = project_git.project_status(tmp_path)
  assert status["truncated"] is False and status["changes"] == []
  assert project_git.applied_source_status(tmp_path, accepted, status) == {"state": "pending"}


def test_applied_source_ignores_large_renames_within_artifacts(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  _many_long_paths(tmp_path / "artifacts/old", 1300)
  (tmp_path / "index.js").write_text("export default 1\n")
  _git(tmp_path, "add", ".")
  _git(tmp_path, "commit", "-m", "Accepted")
  accepted = _git(tmp_path, "rev-parse", "HEAD")
  _git(tmp_path, "mv", "artifacts/old", "artifacts/new")
  _git(tmp_path, "commit", "-m", "Rename build output")

  status = project_git.project_status(tmp_path)
  assert project_git.applied_source_status(tmp_path, accepted, status) == {"state": "current"}
  (tmp_path / "index.js").write_text("export default 2\n")
  status = project_git.project_status(tmp_path)
  assert project_git.applied_source_status(tmp_path, accepted, status) == {"state": "pending"}


def test_status_is_not_truncated_by_untracked_root_artifacts(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  (tmp_path / "index.js").write_text("export default 1\n")
  _git(tmp_path, "add", ".")
  _git(tmp_path, "commit", "-m", "Accepted")
  accepted = _git(tmp_path, "rev-parse", "HEAD")
  _many_long_paths(tmp_path / "artifacts", 2600)
  (tmp_path / "index.js").write_text("export default 2\n")

  status = project_git.project_status(tmp_path)
  assert status["truncated"] is False
  assert [row["path"] for row in status["changes"]] == ["index.js"]
  assert project_git.applied_source_status(tmp_path, accepted, status) == {"state": "pending"}


def test_status_still_reports_nested_artifacts_and_any_depth_hidden_dirs(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  (tmp_path / "src/artifacts").mkdir(parents=True)
  (tmp_path / "src/artifacts/a.js").write_text("nested source\n")
  (tmp_path / "artifactsish.js").write_text("not the artifacts folder\n")
  (tmp_path / "src/dist").mkdir()
  (tmp_path / "src/dist/out.js").write_text("output\n")
  (tmp_path / "dist").mkdir()
  (tmp_path / "dist/out.js").write_text("output\n")

  status = project_git.project_status(tmp_path)
  assert [row["path"] for row in status["changes"]] == [
    "artifactsish.js", "dist/out.js", "src/artifacts/a.js", "src/dist/out.js",
  ]
  hidden = project_git.SourceVisibility(hidden_dirs=frozenset({"dist"}))
  status = project_git.project_status(tmp_path, visibility=hidden)
  assert [row["path"] for row in status["changes"]] == ["artifactsish.js", "src/artifacts/a.js"]


def test_nested_artifacts_folders_are_reviewable_source(client, auth, db):
  project = client.post('/api/projects', headers=auth, json={'name': 'Nested', 'template_id': 'blank'}).json()
  root = _project_root(db, project)
  nested = ('src/artifacts/config.js', 'components/artifacts/Card.jsx')
  for relative in (*nested, 'artifacts/site/index.html'):
    (root / relative).parent.mkdir(parents=True, exist_ok=True)
    (root / relative).write_text('v1\n')
  _git(root, 'init', '-b', 'main')
  _git(root, 'add', '-f', '.')
  _git(root, 'commit', '-m', 'Accepted')
  accepted = _git(root, 'rev-parse', 'HEAD')
  for relative in (*nested, 'artifacts/site/index.html'):
    (root / relative).write_text('v2\n')

  status = client.get(f"/api/projects/{project['id']}/git/status", headers=auth).json()
  rows = {row['path']: row['status'] for row in status['changes']}
  assert rows == {relative: 'modified' for relative in nested}
  for relative in nested:
    diff = client.get(f"/api/projects/{project['id']}/git/diff?path={relative}", headers=auth).json()
    assert diff['status'] == 'modified'
    assert (diff['additions'], diff['deletions']) == (1, 1)
  # The single-file diff path must apply the same boundary as the status list.
  root_output = client.get(
    f"/api/projects/{project['id']}/git/diff?path=artifacts/site/index.html", headers=auth,
  ).json()
  assert root_output['status'] == 'clean'
  assert project_git.project_file_diff(root, root / 'artifacts/site/index.html')['status'] == 'clean'

  def state():
    return project_git.applied_source_status(root, accepted, project_git.project_status(root))['state']
  assert state() == 'pending'
  for relative in nested:
    (root / relative).write_text('v1\n')
  # Only the root build-output folder differs now, and it stays out of review.
  assert project_git.project_status(root)['changes'] == []
  assert state() == 'current'


def test_review_commit_and_file_tree_reserve_the_same_root_artifacts_folder(client, auth, db):
  project = client.post('/api/projects', headers=auth, json={'name': 'Agree', 'template_id': 'blank'}).json()
  root = _project_root(db, project)
  _git(root, 'init', '-b', 'main')
  _git(root, 'commit', '--allow-empty', '-m', 'Start')
  head = project_git.project_status(root)['head']
  for relative in ('src/artifacts/config.js', 'artifacts/site/index.html'):
    (root / relative).parent.mkdir(parents=True, exist_ok=True)
    (root / relative).write_text('v1\n')

  reviewed = {row['path'] for row in project_git.project_status(root)['changes']}
  tree = client.get(f"/api/projects/{project['id']}/files?recursive=true", headers=auth).json()
  listed = {entry['path'] for entry in tree['entries']}
  committed = client.post(
    f"/api/projects/{project['id']}/git/commit", headers=auth,
    json={'message': 'Add source', 'expected_head': head},
  )
  assert committed.status_code == 200, committed.text
  staged = set(_git(root, 'show', '--name-only', '--pretty=format:', 'HEAD').split())

  assert 'src/artifacts/config.js' in reviewed & listed & staged
  assert not any(path.startswith('artifacts/') for path in reviewed | listed | staged)


@pytest.mark.parametrize("line", ["Binary files a and b differ", "GIT binary patch"])
def test_binary_markers_in_file_contents_are_not_diff_headers(tmp_path, line):
  _git(tmp_path, "init", "-b", "main")
  source = tmp_path / "guide.txt"
  image = tmp_path / "image.bin"
  source.write_text("before\n")
  image.write_bytes(b"\0old")
  _git(tmp_path, "add", ".")
  _git(tmp_path, "commit", "-m", "Baseline")
  source.write_text(line + "\n")
  image.write_bytes(b"\0new")

  diff = project_git.project_file_diff(tmp_path, source)
  assert not diff["binary"]
  assert diff["changed_lines"] == [1]
  assert project_git.project_file_diff(tmp_path, image)["binary"]


def test_status_line_counts_and_unified_patches_include_new_deleted_and_binary_files(tmp_path):
  root = tmp_path
  _git(root, 'init', '-b', 'main')
  (root / 'old.txt').write_text('old\n')
  (root / 'edit.txt').write_text('before\ncontext\n')
  _git(root, 'add', '.')
  _git(root, 'commit', '-m', 'Baseline')
  (root / 'old.txt').unlink()
  (root / 'edit.txt').write_text('+++literal\ncontext\n')
  (root / 'new.txt').write_text('one\ntwo\n')
  (root / 'image.bin').write_bytes(b'\0binary')
  status = project_git.project_status(root)
  assert status['line_stats'] == {'available': True, 'additions': 3, 'deletions': 2, 'truncated': False}
  assert next(row for row in status['changes'] if row['path'] == 'image.bin')['binary']
  deleted = project_git.project_file_diff(root, root / 'old.txt')
  assert deleted['deletions'] == 1 and '-old' in deleted['patch']
  changed = project_git.project_file_diff(root, root / 'edit.txt')
  assert changed['additions'] == 1 and changed['changed_lines'] == [1]
  assert ' context' in changed['patch']
  new = project_git.project_file_diff(root, root / 'new.txt')
  assert '+one\n+two\n' in new['patch']


@pytest.mark.parametrize("separator", ["\u2028", "\r", "\v"])
def test_git_line_counts_ignore_separators_inside_a_line(tmp_path, separator):
  _git(tmp_path, "init", "-b", "main")
  path = tmp_path / "text.txt"
  path.write_text("before\n")
  _git(tmp_path, "add", ".")
  _git(tmp_path, "commit", "-m", "Baseline")
  content = f"start{separator}+still text\nend\n"
  path.write_text(content)
  new = tmp_path / "new.txt"
  new.write_text(content)

  for target in (path, new):
    diff = project_git.project_file_diff(tmp_path, target)
    assert diff["additions"] == 2
    assert diff["changed_lines"] == [1, 2]
    assert f"+start{separator}+still text\n+end\n" in diff["patch"]
  assert project_git.project_status(tmp_path)["line_stats"]["additions"] == 4


def test_deleted_project_file_has_a_diff_but_unknown_paths_remain_404(client, auth, db):
  project = client.post('/api/projects', headers=auth, json={'name': 'Diffs', 'template_id': 'blank'}).json()
  root = _project_root(db, project)
  (root / 'old.txt').write_text('removed\n')
  _git(root, 'init', '-b', 'main')
  _git(root, 'add', '.')
  _git(root, 'commit', '-m', 'Baseline')
  (root / 'old.txt').unlink()
  response = client.get(f"/api/projects/{project['id']}/git/diff?path=old.txt", headers=auth)
  assert response.status_code == 200
  assert '-removed' in response.json()['patch']
  assert client.get(f"/api/projects/{project['id']}/git/diff?path=missing.txt", headers=auth).status_code == 404


def test_line_stats_are_partial_when_the_change_limit_omits_new_files(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Baseline")
  for name in ("a", "b"):
    (tmp_path / name).write_text("one\ntwo\n")
  monkeypatch.setattr(project_git, "_CHANGE_LIMIT", 1)

  status = project_git.project_status(tmp_path)
  assert status["counts"]["untracked"] == 2
  assert status["line_stats"]["additions"] == 2
  assert status["line_stats"]["truncated"]


def test_line_stats_are_partial_when_status_stops_at_a_record_boundary(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Baseline")
  for name in ("a", "b"):
    (tmp_path / name).write_text("new\n")
  run_git = project_git._run_git

  def bounded(cwd, *args, **kwargs):
    if args[0] == "status":
      kwargs["limit"] = len(b"?? a\0")
    return run_git(cwd, *args, **kwargs)

  monkeypatch.setattr(project_git, "_run_git", bounded)
  status = project_git.project_status(tmp_path)
  assert status["truncated"]
  assert status["line_stats"]["additions"] == 1
  assert status["line_stats"]["truncated"]


def test_new_file_stat_reads_are_bounded_and_report_partial_counts(tmp_path, monkeypatch):
  _git(tmp_path, 'init', '-b', 'main')
  (tmp_path / 'base').write_text('base')
  _git(tmp_path, 'add', '.')
  _git(tmp_path, 'commit', '-m', 'Baseline')
  (tmp_path / 'large').write_text('a\n' * 100)
  monkeypatch.setattr(project_git, '_DIFF_OUTPUT_MAX', 10)
  assert project_git.project_status(tmp_path)['line_stats']['truncated'] is True


def test_numstat_ignores_a_truncated_path_matching_another_file(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  for name in ("notes", "notes.md"):
    (tmp_path / name).write_text("old\n")
  _git(tmp_path, "add", ".")
  _git(tmp_path, "commit", "-m", "Baseline")
  (tmp_path / "notes").write_text("one\n")
  (tmp_path / "notes.md").write_text("two\nthree\n")

  run_git = project_git._run_git

  def bounded(cwd, *args, **kwargs):
    if "--numstat" in args:
      kwargs["limit"] = len(b"1\t1\tnotes\0" b"2\t1\tnotes")
    return run_git(cwd, *args, **kwargs)

  monkeypatch.setattr(project_git, "_run_git", bounded)
  status = project_git.project_status(tmp_path)
  assert status["line_stats"]["truncated"]
  assert status["line_stats"]["additions"] == 1
  changes = {row["path"]: row for row in status["changes"]}
  assert changes["notes"]["additions"] == 1
  assert "additions" not in changes["notes.md"]


def test_project_file_diff_is_independent_of_the_status_summary_limit(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  earlier = tmp_path / "ahead.txt"
  selected = tmp_path / "target.txt"
  earlier.write_text("old earlier\n")
  selected.write_text("old selected\n")
  _git(tmp_path, "add", "--all")
  _git(tmp_path, "commit", "-m", "Before changes")
  earlier.write_text("new earlier\n")
  selected.write_text("new selected\n")
  monkeypatch.setattr(project_git, "_CHANGE_LIMIT", 1)

  status = project_git.project_status(tmp_path)
  assert status["truncated"]
  assert [change["path"] for change in status["changes"]] == ["ahead.txt"]
  diff = project_git.project_file_diff(tmp_path, selected)
  assert diff["status"] == "modified"
  assert diff["changed_lines"] == [1]
  assert "+new selected" in diff["patch"]
  assert "new earlier" not in diff["patch"]


@pytest.mark.parametrize("cut", [1, 2, 3])
def test_untracked_text_stays_text_when_the_read_cuts_a_utf8_character(tmp_path, monkeypatch, cut):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Baseline")
  source = tmp_path / "notes.txt"
  source.write_text("one\n🌿\n")
  monkeypatch.setattr(project_git, "_DIFF_OUTPUT_MAX", 4 + cut)

  diff = project_git.project_file_diff(tmp_path, source)
  assert diff["truncated"] and not diff["binary"]
  assert diff["changed_lines"] == [1] and "+one\n" in diff["patch"]
  stats = project_git.project_status(tmp_path)["line_stats"]
  assert stats["truncated"] and stats["additions"] == 1

  source.write_bytes(b"one\n\xffmore")
  assert project_git.project_file_diff(tmp_path, source)["binary"]
  source.write_bytes(b"one\n\xf0")
  assert project_git.project_file_diff(tmp_path, source)["binary"]


@pytest.mark.parametrize("content", [
  b"one\n\xed\xa0\x80",  # surrogate: no valid character starts with ED A0
  b"one\n\xf0tail",  # lead byte followed by a non-continuation byte
  b"one\n\xf0\x9f",  # the file ends inside the character
  b"one\n\xf0\x9f\x8c",  # the file ends inside the character
  b"one\n\xf5\x80\x80\x80",  # lead byte above U+10FFFF
  b"one\n\x80\x80",  # stray continuation bytes
])
def test_untracked_file_stays_binary_when_an_invalid_sequence_crosses_the_read_limit(
  tmp_path, monkeypatch, content,
):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Baseline")
  source = tmp_path / "notes.txt"
  source.write_bytes(content)
  monkeypatch.setattr(project_git, "_DIFF_OUTPUT_MAX", 5)

  diff = project_git.project_file_diff(tmp_path, source)
  assert diff["binary"] and diff["truncated"]
  row = project_git.project_status(tmp_path)["changes"][0]
  assert row["binary"] and row["additions"] == 0


def test_untracked_text_drops_a_crossing_character_but_keeps_the_byte_limit(tmp_path, monkeypatch):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Baseline")
  source = tmp_path / "notes.txt"
  source.write_bytes("one\n🌿tail\n".encode())
  monkeypatch.setattr(project_git, "_DIFF_OUTPUT_MAX", 5)

  diff = project_git.project_file_diff(tmp_path, source)
  assert not diff["binary"] and diff["truncated"]
  assert "+one\n" in diff["patch"] and "🌿" not in diff["patch"] and "tail" not in diff["patch"]


def test_untracked_symlink_with_a_non_utf8_target_counts_as_binary(tmp_path):
  _git(tmp_path, "init", "-b", "main")
  _git(tmp_path, "commit", "--allow-empty", "-m", "Baseline")
  os.symlink(os.fsdecode(b"missing-\xff"), tmp_path / "link")
  (tmp_path / "sibling.txt").write_text("one\ntwo\n")

  rows = {row["path"]: row for row in project_git.project_status(tmp_path)["changes"]}
  assert rows["link"]["binary"]
  assert rows["sibling.txt"]["additions"] == 2


def _change_rows(db, project_id: str, path: str) -> list[models.ProjectChange]:
  db.expire_all()
  return db.query(models.ProjectChange).filter_by(
    project_id=project_id, path=path,
  ).order_by(models.ProjectChange.id).all()


def _committed_project(client, auth, db, files: dict[str, str]) -> tuple[dict, Path]:
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Discard", "template_id": "blank"},
  ).json()
  for path, content in files.items():
    _write_file(client, auth, project["id"], path, content)
  initialized = client.post(f"/api/projects/{project['id']}/git/init", headers=auth)
  assert initialized.status_code == 200, initialized.text
  return project, _project_root(db, project)


def test_discard_takes_one_file_back_and_keeps_what_it_held(client, auth, db):
  from app import project_versions

  project, root = _committed_project(client, auth, db, {"a.txt": "a\n", "b.txt": "b\n"})
  _write_file(client, auth, project["id"], "a.txt", "a changed\n", project_versions.revision_of(b"a\n"))
  _write_file(client, auth, project["id"], "b.txt", "b changed\n", project_versions.revision_of(b"b\n"))

  response = client.post(
    f"/api/projects/{project['id']}/git/discard", headers=auth,
    json={"paths": ["a.txt", "not-changed.txt"]},
  )

  assert response.status_code == 200, response.text
  body = response.json()
  assert body["changed"] == 1
  assert [row["path"] for row in body["changes"]] == ["b.txt"]
  assert (root / "a.txt").read_text() == "a\n"
  assert (root / "b.txt").read_text() == "b changed\n"
  # Through the project's write path: recorded as the owner's change, and
  # what the file held is kept in its versions.
  row = _change_rows(db, project["id"], "a.txt")[-1]
  assert (row.kind, row.actor_key) == ("file_saved", "owner")
  assert row.revision == project_versions.revision_of(b"a\n")
  assert project_versions.read(project["id"], row.base_revision) == b"a changed\n"
  assert _git(root, "rev-list", "--count", "HEAD") == "1"


def test_discard_all_takes_every_kind_of_change_back_and_leaves_the_rest(client, auth, db):
  from app import project_versions

  project, root = _committed_project(client, auth, db, {
    "keep.txt": "keep\n", "edit.txt": "edit\n", "gone.txt": "gone\n", "run.sh": "echo hi\n",
  })
  (root / "run.sh").chmod(0o755)
  _git(root, "add", "run.sh")
  _git(root, "commit", "-m", "Executable")
  (root / "run.sh").chmod(0o644)
  keep_stat = (root / "keep.txt").stat()
  (root / "edit.txt").write_text("edited\n")
  (root / "gone.txt").unlink()
  (root / "new.txt").write_text("brand new\n")
  (root / "staged.txt").write_text("staged\n")
  _git(root, "add", "staged.txt", "edit.txt")
  listed = [row["path"] for row in client.get(
    f"/api/projects/{project['id']}/git/status", headers=auth,
  ).json()["changes"]]
  # Created after the owner's list was read: Discard all never touches it.
  (root / "unseen.txt").write_text("an agent's work\n")

  response = client.post(
    f"/api/projects/{project['id']}/git/discard", headers=auth, json={"paths": listed},
  )

  assert response.status_code == 200, response.text
  body = response.json()
  assert body["changed"] == 5
  assert body["staging_error"] is None
  assert [row["path"] for row in body["changes"]] == ["unseen.txt"]
  assert (root / "unseen.txt").read_text() == "an agent's work\n"
  assert _git(root, "status", "--porcelain") == "?? unseen.txt"
  assert (root / "edit.txt").read_text() == "edit\n"
  assert (root / "gone.txt").read_text() == "gone\n"
  assert (root / "run.sh").stat().st_mode & 0o111
  assert not (root / "new.txt").exists()
  assert not (root / "staged.txt").exists()
  assert (root / "keep.txt").stat().st_mtime_ns == keep_stat.st_mtime_ns
  assert _change_rows(db, project["id"], "keep.txt")[-1].kind == "file_saved"  # only its first save
  removed = _change_rows(db, project["id"], "new.txt")[-1]
  assert removed.kind == "path_deleted"
  assert project_versions.read(project["id"], removed.base_revision) == b"brand new\n"
  restored = _change_rows(db, project["id"], "gone.txt")[-1]
  assert restored.kind == "file_saved" and restored.base_revision is None
  assert len({row.txn_id for row in (
    _change_rows(db, project["id"], "edit.txt")[-1], removed, restored,
  )}) == 1


def test_discard_needs_the_listed_paths(client, auth, db):
  project, root = _committed_project(client, auth, db, {"a.txt": "a\n"})
  (root / "a.txt").write_text("changed\n")
  discard = f"/api/projects/{project['id']}/git/discard"
  for body in ({}, {"paths": None}, {"paths": []}):
    assert client.post(discard, headers=auth, json=body).status_code == 422
  assert (root / "a.txt").read_text() == "changed\n"


def test_a_landed_discard_is_published_and_reported_when_git_keeps_it_staged(
  client, auth, db, monkeypatch,
):
  from app.routes import projects as project_routes

  project, root = _committed_project(client, auth, db, {"a.txt": "a\n"})
  (root / "a.txt").write_text("staged edit\n")
  _git(root, "add", "a.txt")
  published = []
  monkeypatch.setattr(project_routes, "_publish_project_change", lambda _id, row: published.append(row.path))
  # Another Git process (an agent's add or commit) holding the index.
  (root / ".git" / "index.lock").write_text("")
  try:
    response = client.post(
      f"/api/projects/{project['id']}/git/discard", headers=auth, json={"paths": ["a.txt"]},
    )
  finally:
    (root / ".git" / "index.lock").unlink()

  assert response.status_code == 200, response.text
  body = response.json()
  assert body["changed"] == 1
  assert body["staging_error"].startswith("Changes discarded, but Git's staging area could not be updated")
  assert (root / "a.txt").read_text() == "a\n"
  assert published == ["a.txt"]
  assert _git(root, "status", "--porcelain") == "MM a.txt"  # the edit stays staged

  # Discarding again, with the index free, only unstages it.
  again = client.post(
    f"/api/projects/{project['id']}/git/discard", headers=auth, json={"paths": ["a.txt"]},
  )
  assert again.status_code == 200, again.text
  assert again.json()["staging_error"] is None
  assert _git(root, "status", "--porcelain") == ""
  assert (root / "a.txt").read_text() == "a\n"


def test_discard_refuses_without_a_commit_a_conflict_or_the_owner(client, auth, db):
  from urllib.parse import urlsplit

  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Not yet", "template_id": "blank"},
  ).json()
  root = _project_root(db, project)
  discard = f"/api/projects/{project['id']}/git/discard"
  _write_file(client, auth, project["id"], "a.txt", "a\n")
  _git(root, "init", "-b", "main")
  no_commit = client.post(discard, headers=auth, json={"paths": ["a.txt"]})
  assert no_commit.status_code == 409
  assert "Commit something first" in no_commit.json()["detail"]
  assert (root / "a.txt").read_text() == "a\n"

  _git(root, "add", "a.txt")
  _git(root, "commit", "-m", "Base")
  _git(root, "checkout", "-q", "-b", "other")
  (root / "a.txt").write_text("other\n")
  _git(root, "commit", "-qam", "Other")
  _git(root, "checkout", "-q", "main")
  (root / "a.txt").write_text("main\n")
  _git(root, "commit", "-qam", "Main")
  with pytest.raises(subprocess.CalledProcessError):
    _git(root, "merge", "-q", "other")
  assert _git(root, "status", "--porcelain") == "UU a.txt"
  conflict = client.post(discard, headers=auth, json={"paths": ["a.txt"]})
  assert conflict.status_code == 409
  assert "Finish the merge of a.txt" in conflict.json()["detail"]
  _git(root, "merge", "--abort")

  (root / "a.txt").write_text("changed\n")
  invite = client.post(
    f"/api/projects/{project['id']}/invites", headers=auth,
    json={"invitee_name": "Mo"},
  )
  assert invite.status_code == 200, invite.text
  redeemed = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite.json()["join_url"]).fragment, "display_name": "Mo",
  })
  member = {"Authorization": f"Bearer {redeemed.json()['access_token']}"}
  refused = client.post(discard, headers=member, json={"paths": ["a.txt"]})
  assert refused.status_code in (401, 403)
  assert (root / "a.txt").read_text() == "changed\n"
