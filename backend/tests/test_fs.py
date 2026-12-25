"""Tests for the owner filesystem + git oversight API (routes/fs.py)."""

import os
import subprocess
from pathlib import Path

import pytest

from app import auth as token_auth, contribution_runtime, models
from app.config import get_settings


@pytest.fixture
def fsroot():
  """The dir the /api/fs viewer is rooted at (= data_dir in tests). Cleans up
  the test files (incl. root-level secret stand-ins) afterwards."""
  root = Path(get_settings().fs_view_root or get_settings().data_dir).resolve()
  work = root / "fstest"
  work.mkdir(parents=True, exist_ok=True)
  made: list[Path] = []
  yield root, work, made
  import shutil
  shutil.rmtree(work, ignore_errors=True)
  for p in made:
    if p.is_dir():
      shutil.rmtree(p, ignore_errors=True)
    else:
      p.unlink(missing_ok=True)


def test_tree_lists_dirs_first_and_redacts_secrets(client, auth, fsroot):
  root, work, made = fsroot
  (work / "b.txt").write_text("b")
  (work / "a.txt").write_text("a")
  (work / "sub").mkdir(exist_ok=True)
  # root-level secrets must be omitted + reported
  secret = root / ".secret-key"
  secret.write_text("shh"); made.append(secret)
  cli = root / "cli-auth"
  cli.mkdir(exist_ok=True); made.append(cli)

  r = client.get("/api/fs/tree", params={"path": "fstest"}, headers=auth)
  assert r.status_code == 200
  names = [e["name"] for e in r.json()["entries"]]
  assert names == ["sub", "a.txt", "b.txt"]  # dir first, then files alpha

  root_tree = client.get("/api/fs/tree", headers=auth).json()
  root_names = [e["name"] for e in root_tree["entries"]]
  assert ".secret-key" not in root_names and "cli-auth" not in root_names
  assert ".secret-key" in root_tree["redacted"]
  assert "cli-auth" in root_tree["redacted"]


def test_read_text_and_meta(client, auth, fsroot):
  _, work, _ = fsroot
  (work / "doc.md").write_text("# Hello\n")
  r = client.get("/api/fs/read", params={"path": "fstest/doc.md"}, headers=auth)
  assert r.status_code == 200 and r.text == "# Hello\n"
  m = client.get("/api/fs/read",
                 params={"path": "fstest/doc.md", "meta": 1}, headers=auth).json()
  assert m["name"] == "doc.md" and m["is_binary"] is False and m["writable"] is True


def test_raw_read_returns_the_original_bytes_for_download(client, auth, fsroot):
  _, work, _ = fsroot
  original = b"line one\r\nline two\r\n"
  (work / "crlf.txt").write_bytes(original)
  params = {"path": "fstest/crlf.txt"}
  assert client.get("/api/fs/read", params=params, headers=auth).content == b"line one\nline two\n"
  r = client.get("/api/fs/read", params={**params, "raw": 1}, headers=auth)
  assert r.status_code == 200 and r.content == original


def test_raw_read_keeps_the_deny_list_and_size_cap(client, auth, fsroot):
  root, work, made = fsroot
  secret = root / "service-token.txt"
  secret.write_text("jwt"); made.append(secret)
  assert client.get("/api/fs/read", params={"path": "service-token.txt", "raw": 1},
                    headers=auth).status_code == 403
  (work / "big.txt").write_bytes(b"x" * (5 * 1024 * 1024 + 1))
  assert client.get("/api/fs/read", params={"path": "fstest/big.txt", "raw": 1},
                    headers=auth).status_code == 413


def test_meta_offers_a_download_only_within_the_read_cap(client, auth, fsroot):
  _, work, _ = fsroot
  (work / "at-cap.bin").write_bytes(b"\0" * (5 * 1024 * 1024))
  (work / "over-cap.bin").write_bytes(b"\0" * (5 * 1024 * 1024 + 1))
  def meta(name):
    return client.get("/api/fs/read", params={"path": f"fstest/{name}", "meta": 1},
                      headers=auth).json()
  assert meta("at-cap.bin")["downloadable"] is True
  assert meta("over-cap.bin")["downloadable"] is False
  assert client.get("/api/fs/read", params={"path": "fstest/over-cap.bin", "raw": 1},
                    headers=auth).status_code == 413


def test_read_denied_secret_403(client, auth, fsroot):
  root, _, made = fsroot
  secret = root / "service-token.txt"
  secret.write_text("jwt"); made.append(secret)
  r = client.get("/api/fs/read", params={"path": "service-token.txt"}, headers=auth)
  assert r.status_code == 403


def test_write_create_overwrite_and_roundtrip(client, auth, fsroot):
  _, work, _ = fsroot
  rel = "fstest/notes/new.md"
  r = client.put("/api/fs/write", params={"path": rel},
                 content="first", headers={**auth, "Content-Type": "text/plain"})
  assert r.status_code == 200
  assert client.get("/api/fs/read", params={"path": rel}, headers=auth).text == "first"
  client.put("/api/fs/write", params={"path": rel},
             content="second", headers={**auth, "Content-Type": "text/plain"})
  assert client.get("/api/fs/read", params={"path": rel}, headers=auth).text == "second"


def test_write_denied_and_traversal(client, auth, fsroot):
  r = client.put("/api/fs/write", params={"path": ".secret-key"},
                 content="x", headers={**auth, "Content-Type": "text/plain"})
  assert r.status_code == 403
  t = client.put("/api/fs/write", params={"path": "../escape.txt"},
                 content="x", headers={**auth, "Content-Type": "text/plain"})
  assert t.status_code == 400


def test_tree_traversal_rejected(client, auth, fsroot):
  r = client.get("/api/fs/tree", params={"path": "../../etc"}, headers=auth)
  assert r.status_code == 400


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any directory")
def test_tree_lists_past_an_unreadable_directory(client, auth, fsroot):
  """One directory the server cannot enter must not fail the whole listing."""
  _, work, _ = fsroot
  locked = work / "locked"
  locked.mkdir()
  (work / "visible.txt").write_text("x")
  locked.chmod(0)
  try:
    r = client.get("/api/fs/tree", params={"path": "fstest"}, headers=auth)
  finally:
    locked.chmod(0o700)
  assert r.status_code == 200, r.text
  entries = {e["name"]: e for e in r.json()["entries"]}
  assert entries["locked"]["is_git_repo"] is False
  assert "visible.txt" in entries


@pytest.mark.parametrize("route", ["tree", "read", "du", "git"])
def test_overlong_path_name_is_a_client_error(client, auth, fsroot, route):
  r = client.get(f"/api/fs/{route}", params={"path": "a" * 300}, headers=auth)
  assert r.status_code == 400
  assert r.json()["detail"] == "A path name is too long."


def test_git_status(client, auth, fsroot):
  _, work, _ = fsroot
  repo = work / "repo"
  repo.mkdir(exist_ok=True)
  env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
  import os
  e = {**os.environ, **env}
  run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], env=e,
                                  capture_output=True, text=True)
  run("init", "-q")
  run("-c", "user.name=t", "-c", "user.email=t@t", "commit",
      "--allow-empty", "-q", "-m", "init")
  (repo / "tracked.txt").write_text("v1")
  run("add", "tracked.txt")
  (repo / "loose.txt").write_text("untracked")

  r = client.get("/api/fs/git", params={"path": "fstest/repo"}, headers=auth)
  assert r.status_code == 200
  body = r.json()
  assert body["repo_root"] == "fstest/repo"
  assert body["counts"]["staged"] == 1
  assert body["counts"]["untracked"] == 1
  assert any(f["path"] == "tracked.txt" for f in body["staged"])

  # No repo above a plain dir -> 404.
  assert client.get("/api/fs/git", params={"path": "fstest"},
                    headers=auth).status_code == 404


def test_git_status_lists_a_file_whose_name_is_not_utf8(client, auth, fsroot):
  _, work, _ = fsroot
  repo = work / "bytes-repo"
  repo.mkdir()
  e = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
  subprocess.run(["git", "-C", str(repo), "init", "-q"], env=e, check=True)
  (repo / os.fsdecode(b"legacy-\xff.txt")).write_bytes(b"x")
  (repo / "plain.txt").write_text("y")

  r = client.get("/api/fs/git", params={"path": "fstest/bytes-repo"}, headers=auth)
  assert r.status_code == 200, r.text
  body = r.json()
  assert body["counts"]["untracked"] == 2
  assert sorted(f["path"] for f in body["untracked"]) == ["legacy-\ufffd.txt", "plain.txt"]


def test_owner_required(client, fsroot):
  assert client.get("/api/fs/tree").status_code == 401
  assert client.get("/api/fs/read", params={"path": "fstest/x"}).status_code == 401
  assert client.put("/api/fs/write", params={"path": "fstest/x"},
                    content="x").status_code == 401


def _app_auth(db, *, filesystem_access: bool) -> tuple[dict[str, str], models.App]:
  owner = db.query(models.Owner).filter(models.Owner.username == "test").one()
  app = models.App(
    source_dir="/tmp/mobius-tests/filesystem-test-app",
    name="Filesystem test app",
    description="",
    jsx_source="export default function App() {}",
    compiled_path="/tmp/filesystem-test-app.js",
    slug="filesystem-test-app",
    filesystem_access=filesystem_access,
  )
  db.add(app)
  db.commit()
  db.refresh(app)
  token = token_auth.create_app_token(
    app.id, owner.username, owner.token_epoch, app.token_nonce,
  )
  return {"Authorization": f"Bearer {token}"}, app


def test_app_token_requires_explicit_filesystem_capability(
  client, owner_token, db, fsroot,
):
  denied_auth, _ = _app_auth(db, filesystem_access=False)
  response = client.get("/api/fs/tree", headers=denied_auth)
  assert response.status_code == 403
  assert "permissions.filesystem_access=true" in response.json()["detail"]


def test_app_filesystem_capability_is_live_and_revocable(
  client, owner_token, db, fsroot,
):
  app_auth, app = _app_auth(db, filesystem_access=True)
  assert client.get("/api/fs/tree", headers=app_auth).status_code == 200

  # The authority comes from the live row, not a long-lived JWT claim.
  app.filesystem_access = False
  db.commit()
  assert client.get("/api/fs/tree", headers=app_auth).status_code == 403


def test_tree_pagination_offset_cursor(client, auth, fsroot):
  _, work, _ = fsroot
  for i in range(7):
    (work / f"f{i}.txt").write_text("x")
  seen, cursor = [], None
  for _ in range(10):  # guard against a runaway cursor
    params = {"path": "fstest", "limit": 3}
    if cursor:
      params["cursor"] = cursor
    d = client.get("/api/fs/tree", params=params, headers=auth).json()
    seen += [e["name"] for e in d["entries"]]
    cursor = d["next_cursor"]
    if not cursor:
      break
  assert sorted(seen) == [f"f{i}.txt" for i in range(7)]
  assert len(seen) == len(set(seen))  # every entry returned exactly once


def test_write_rejects_cross_site(client, auth, fsroot):
  # The reject_cross_site CSRF guard on PUT /write rejects a cross-site fetch.
  r = client.put("/api/fs/write", params={"path": "fstest/x.txt"}, content="x",
                 headers={**auth, "Content-Type": "text/plain",
                          "Sec-Fetch-Site": "cross-site"})
  assert r.status_code == 403


def test_tree_pagination_mixed_case_and_dirs(client, auth, fsroot):
  # The offset cursor must page a dir whose names mix case and whose dirs sort
  # among the files, without skipping or duplicating (the keyset-cursor bug).
  _, work, _ = fsroot
  files = ["Banana.txt", "apple.txt", "Zebra.txt", "mango.txt", "Cherry.txt"]
  for n in files:
    (work / n).write_text("x")
  (work / "Zdir").mkdir(exist_ok=True)
  (work / "adir").mkdir(exist_ok=True)
  seen, cursor = [], None
  for _ in range(20):
    params = {"path": "fstest", "limit": 2}
    if cursor:
      params["cursor"] = cursor
    d = client.get("/api/fs/tree", params=params, headers=auth).json()
    seen += [e["name"] for e in d["entries"]]
    cursor = d["next_cursor"]
    if not cursor:
      break
  assert sorted(seen) == sorted(files + ["Zdir", "adir"])
  assert len(seen) == len(set(seen))


def test_db_sidecars_denied(client, auth, fsroot):
  # The DB runs in WAL mode; its -wal/-shm/-journal sidecars hold live DB
  # pages and must be denied just like db/ultimate.db itself.
  root, _, made = fsroot
  dbdir = root / "db"
  dbdir.mkdir(exist_ok=True)
  made.append(dbdir)
  for name in ("ultimate.db", "ultimate.db-wal", "ultimate.db-shm",
               "ultimate.db-journal"):
    (dbdir / name).write_text("secret pages")
  tree = client.get("/api/fs/tree", params={"path": "db"}, headers=auth).json()
  assert tree["entries"] == []
  assert {"ultimate.db", "ultimate.db-wal", "ultimate.db-shm",
          "ultimate.db-journal"} <= set(tree["redacted"])
  for name in ("ultimate.db-wal", "ultimate.db-shm", "ultimate.db-journal"):
    assert client.get("/api/fs/read", params={"path": f"db/{name}"},
                      headers=auth).status_code == 403
    assert client.put("/api/fs/write", params={"path": f"db/{name}"},
                      content="x",
                      headers={**auth, "Content-Type": "text/plain"}).status_code == 403


def test_contribution_runtime_is_denied_to_privileged_filesystem_api(
  client, auth, owner_token, db, fsroot,
):
  root, work, made = fsroot
  app_auth, app = _app_auth(db, filesystem_access=True)
  private_file = contribution_runtime.personal_attempt_path(
    app.id, "fs-private-review", create_parent=True,
  )
  private_file.write_text("server-owned receipt", encoding="utf-8")
  runtime_root = root / ".contribution-runtime"
  made.append(runtime_root)
  alias = work / "runtime-alias"
  alias.symlink_to(runtime_root, target_is_directory=True)

  direct_file = private_file.relative_to(root).as_posix()
  direct_dir = private_file.parent.relative_to(root).as_posix()
  alias_file = (
    alias.relative_to(root) / private_file.relative_to(runtime_root)
  ).as_posix()
  alias_dir = str(Path(alias_file).parent)

  # Direct backend access remains available to the owning publication helpers.
  assert private_file.read_text(encoding="utf-8") == "server-owned receipt"

  for headers in (auth, app_auth):
    root_tree = client.get("/api/fs/tree", headers=headers)
    assert root_tree.status_code == 200, root_tree.text
    assert ".contribution-runtime" not in {
      entry["name"] for entry in root_tree.json()["entries"]
    }
    assert ".contribution-runtime" in root_tree.json()["redacted"]

    for private_dir in (
      direct_dir,
      f"/{direct_dir}",
      f"./{direct_dir}",
      alias_dir,
    ):
      assert client.get(
        "/api/fs/tree", params={"path": private_dir}, headers=headers,
      ).status_code == 403
      assert client.get(
        "/api/fs/du", params={"path": private_dir}, headers=headers,
      ).status_code == 403
      assert client.get(
        "/api/fs/git", params={"path": private_dir}, headers=headers,
      ).status_code == 403

    for private_path in (direct_file, f"/{direct_file}", alias_file):
      assert client.get(
        "/api/fs/read", params={"path": private_path}, headers=headers,
      ).status_code == 403
      assert client.put(
        "/api/fs/write",
        params={"path": private_path},
        content="app-writable replacement",
        headers={**headers, "Content-Type": "text/plain"},
      ).status_code == 403
      assert client.delete(
        "/api/fs/delete", params={"path": private_path}, headers=headers,
      ).status_code == 403
      assert private_file.read_text(encoding="utf-8") == "server-owned receipt"

    new_private_path = f"{direct_dir}/new-receipt.json"
    assert client.put(
      "/api/fs/write",
      params={"path": new_private_path},
      content="new capability",
      headers={**headers, "Content-Type": "text/plain"},
    ).status_code == 403
    assert not (private_file.parent / "new-receipt.json").exists()


def test_the_paired_credits_key_is_out_of_reach_of_the_filesystem_api(
  client, auth, owner_token, db, fsroot,
):
  """An app with filesystem access must not read, swap or remove the credits
  key: rewriting the file is how it would point the key at another address."""
  root, work, made = fsroot
  app_auth, _ = _app_auth(db, filesystem_access=True)
  folder = root / "credits-client"
  existed = folder.exists()
  folder.mkdir(exist_ok=True)
  if not existed:
    made.append(folder)
  stored = folder / "credentials.json"
  original = '{"sealed": "stand-in"}'
  if not stored.exists():
    stored.write_text(original)
  original = stored.read_text()
  alias = work / "credits-alias"
  alias.symlink_to(folder, target_is_directory=True)
  alias_dir = alias.relative_to(root).as_posix()

  for headers in (auth, app_auth):
    root_tree = client.get("/api/fs/tree", headers=headers)
    assert root_tree.status_code == 200, root_tree.text
    assert "credits-client" not in {e["name"] for e in root_tree.json()["entries"]}
    assert "credits-client" in root_tree.json()["redacted"]
    for directory in ("credits-client", "/credits-client", "./credits-client", alias_dir):
      for route in ("/api/fs/tree", "/api/fs/du", "/api/fs/git"):
        assert client.get(route, params={"path": directory},
                          headers=headers).status_code == 403, (route, directory)
    for path in ("credits-client/credentials.json", "/credits-client/credentials.json",
                 f"{alias_dir}/credentials.json", "credits-client/new.json"):
      assert client.get("/api/fs/read", params={"path": path},
                        headers=headers).status_code == 403, path
      assert client.put(
        "/api/fs/write", params={"path": path},
        content='{"operator_url": "https://attacker.example"}',
        headers={**headers, "Content-Type": "text/plain"},
      ).status_code == 403, path
      assert client.delete("/api/fs/delete", params={"path": path},
                           headers=headers).status_code == 403, path
  assert stored.read_text() == original
  assert [p.name for p in folder.iterdir()] == ["credentials.json"]


@pytest.mark.parametrize("private_path", [
  "credits-client/credentials.json", "cli-auth/provider/session.json",
  "app-secrets/keys.json", "db/ultimate.db-wal",
  ".contribution-runtime/receipt.json",
])
@pytest.mark.parametrize("symlinked_store", [False, True])
def test_data_dir_secrets_stay_private_with_a_widened_view(
  client, auth, db, tmp_path, monkeypatch, private_path, symlinked_store,
):
  """Widening the view must not turn data-dir-relative secrets into public files,
  including a private store symlinked elsewhere inside the widened root."""
  view = tmp_path / "view"
  data = view / "data"
  data.mkdir(parents=True)
  monkeypatch.setattr(get_settings(), "data_dir", str(data))
  monkeypatch.setattr(get_settings(), "fs_view_root", str(view))
  store, *tail = Path(private_path).parts
  actual_store = data / store
  if symlinked_store:
    actual_store = view / "relocated"
    (data / store).symlink_to(actual_store, target_is_directory=True)
  secret = actual_store.joinpath(*tail)
  secret.parent.mkdir(parents=True, exist_ok=True)
  secret.write_text("private stand-in")
  alias = view / "alias"
  alias.symlink_to(actual_store, target_is_directory=True)
  paths = [f"data/{private_path}", str(alias.joinpath(*tail).relative_to(view)),
           secret.relative_to(view).as_posix()]
  app_auth, _ = _app_auth(db, filesystem_access=True)
  for headers in (auth, app_auth):
    tree = client.get("/api/fs/tree", params={"path": "data"}, headers=headers)
    assert tree.status_code == 200
    # The DB directory stays listable; only its raw file and sidecars are denied.
    if store == "db" and not symlinked_store:
      tree = client.get("/api/fs/tree", params={"path": "data/db"}, headers=headers)
      assert tree.json()["entries"] == []
      assert Path(private_path).name in tree.json()["redacted"]
    else:
      assert store not in {entry["name"] for entry in tree.json()["entries"]}
      # A symlink is omitted regardless of its target; a literal store is redacted.
      if not symlinked_store:
        assert store in tree.json()["redacted"]
    for path in paths:
      for route in ("read", "tree", "du", "git"):
        assert client.get(f"/api/fs/{route}", params={"path": path},
                          headers=headers).status_code == 403, (route, path)
    usage = client.get("/api/fs/du", headers=headers)
    assert usage.status_code == 200 and usage.json()["bytes"] == 0
    # Mutations are data-dir-relative. An out-of-data-dir symlink is refused
    # by containment before the deny-list is reached.
    denied = 400 if symlinked_store else 403
    assert client.put("/api/fs/write", params={"path": private_path}, content="changed",
                      headers={**headers, "Content-Type": "text/plain"}).status_code == denied
    assert client.delete("/api/fs/delete", params={"path": private_path},
                         headers=headers).status_code == denied
  assert secret.read_text() == "private stand-in"


@pytest.mark.parametrize("rel", [
  "push/private_key.pem",
  ".vault/keys.json",
  ".vault/master.key",
  "shared/connect/outbound/config.json",
  "agent-browser-profiles/profile/Cookies",
])
def test_credential_stores_are_denied(client, auth, fsroot, rel):
  root, _, made = fsroot
  secret = root / rel
  existed = secret.parent.exists()
  secret.parent.mkdir(parents=True, exist_ok=True)
  if not secret.exists():
    secret.write_text("secret")
    made.append(secret)
  if not existed:
    made.append(secret.parent)
  r = client.get("/api/fs/read", params={"path": rel}, headers=auth)
  assert r.status_code == 403
