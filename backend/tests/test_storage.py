"""Storage API: tests for both envelope and inner-object PUT forms."""

import asyncio
import gc
import hashlib
import json
from pathlib import Path
import subprocess
import tracemalloc

import pytest

from app import models
from app.config import get_settings
from app.routes import storage as storage_routes
from test_app_fixtures import create_local_app, write_local_source


def _make_app(client, owner_token):
  return create_local_app(
    client,
    {"Authorization": f"Bearer {owner_token}"},
    name="store-test",
  )["id"]


def _bundle_path(db, app_id: int) -> Path:
  row = (
    db.query(models.App).populate_existing()
    .filter(models.App.id == app_id).first()
  )
  assert row is not None and row.compiled_path
  return Path(row.compiled_path)


def _set_legacy_source(row: models.App, jsx_source: str) -> None:
  """Keep a pre-commit row reproducible without violating app identity."""
  from app import app_git

  source = Path(row.source_dir) / "index.jsx"
  source.write_text(jsx_source, encoding="utf-8")
  app_git.commit_local(row.source_dir, "test legacy source")
  row.source_commit = None
  row.jsx_source = jsx_source


def test_put_json_inner_object(client, auth, owner_token):
  """PUT body is the inner object; server stringifies + writes."""
  app_id = _make_app(client, owner_token)
  data = {"title": "hi", "items": [1, 2, 3]}

  r = client.put(
    f"/api/storage/apps/{app_id}/notes.json",
    json=data,
    headers=auth,
  )
  assert r.status_code == 204

  r = client.get(f"/api/storage/apps/{app_id}/notes.json", headers=auth)
  assert r.status_code == 200
  assert r.json() == data


def test_put_json_body_stored_as_is(client, auth, owner_token):
  """`.json` paths store the JSON body literally, including dicts
  that happen to be shaped like the legacy envelope. Without this,
  any mini-app whose document shape is `{"content": "..."}` would
  be silently unwrapped on write and the next read would surface a
  raw string where the app expected a dict.
  """
  app_id = _make_app(client, owner_token)
  # A mini-app legitimately storing a single-field doc shaped like
  # the legacy envelope — must round-trip unchanged.
  doc = {"content": "this is my document body, not an envelope"}

  r = client.put(
    f"/api/storage/apps/{app_id}/notes.json",
    json=doc,
    headers=auth,
  )
  assert r.status_code == 204

  r = client.get(f"/api/storage/apps/{app_id}/notes.json", headers=auth)
  assert r.json() == doc


def test_put_text_requires_envelope(client, auth, owner_token):
  """Non-JSON paths must use the {content: "..."} envelope form."""
  app_id = _make_app(client, owner_token)

  r = client.put(
    f"/api/storage/apps/{app_id}/notes.txt",
    json={"content": "plain text body"},
    headers=auth,
  )
  assert r.status_code == 204

  r = client.get(f"/api/storage/apps/{app_id}/notes.txt", headers=auth)
  assert r.text == "plain text body"


def test_put_text_accepts_raw_text_body(client, auth, owner_token):
  """Non-JSON text paths accept raw UTF-8 text without an envelope."""
  app_id = _make_app(client, owner_token)

  r = client.put(
    f"/api/storage/apps/{app_id}/notes.txt",
    content="plain text body",
    headers={**auth, "Content-Type": "text/plain; charset=utf-8"},
  )
  assert r.status_code == 204

  r = client.get(f"/api/storage/apps/{app_id}/notes.txt", headers=auth)
  assert r.text == "plain text body"


def test_put_binary_accepts_raw_bytes(client, auth, owner_token):
  """Binary writes store raw bytes directly."""
  app_id = _make_app(client, owner_token)
  data = b"\x00\x01\x02raw\xff"

  r = client.put(
    f"/api/storage/apps/{app_id}/blob.bin",
    content=data,
    headers={**auth, "Content-Type": "application/octet-stream"},
  )
  assert r.status_code == 204

  r = client.get(f"/api/storage/apps/{app_id}/blob.bin", headers=auth)
  assert r.content == data


def test_put_binary_accepts_fragmented_stream(client, auth, owner_token):
  """The shared body reader keeps streamed storage bytes in order."""
  app_id = _make_app(client, owner_token)
  chunks = [b"\x00a", b"", b"\xff", b"tail"]
  response = client.put(
    f"/api/storage/apps/{app_id}/fragmented.bin",
    content=iter(chunks),
    headers={**auth, "Content-Type": "application/octet-stream"},
  )
  assert response.status_code == 204, response.text
  stored = client.get(
    f"/api/storage/apps/{app_id}/fragmented.bin", headers=auth,
  )
  assert stored.status_code == 200
  assert stored.content == b"".join(chunks)


def test_put_text_rejects_inner_object(client, auth, owner_token):
  """Non-JSON path with inner-object body is a 400 — would be ambiguous
  on read."""
  app_id = _make_app(client, owner_token)

  r = client.put(
    f"/api/storage/apps/{app_id}/notes.txt",
    json={"title": "hi"},
    headers=auth,
  )
  assert r.status_code == 400


def test_put_json_array_body(client, auth, owner_token):
  """Top-level arrays count as inner objects too."""
  app_id = _make_app(client, owner_token)

  r = client.put(
    f"/api/storage/apps/{app_id}/list.json",
    json=[1, 2, 3],
    headers=auth,
  )
  assert r.status_code == 204

  r = client.get(f"/api/storage/apps/{app_id}/list.json", headers=auth)
  assert r.json() == [1, 2, 3]


def test_put_shared_inner_object(client, auth):
  """Shared storage PUT also accepts inner-object form."""
  r = client.put(
    "/api/storage/shared/config.json",
    json={"theme": "dark"},
    headers=auth,
  )
  assert r.status_code == 204

  r = client.get("/api/storage/shared/config.json", headers=auth)
  assert r.json() == {"theme": "dark"}


def test_shared_memory_reads_require_live_declared_contract(
  client, auth, owner_token, db,
):
  app_id = _make_app(client, owner_token)
  token = client.post(
    "/api/auth/app-token",
    json={"app_id": app_id},
    headers={"Authorization": f"Bearer {owner_token}"},
  ).json()["token"]
  app_auth = {"Authorization": f"Bearer {token}"}
  memory = Path(get_settings().data_dir) / "shared" / "memory"
  memory.mkdir(parents=True, exist_ok=True)
  (memory / ".ready").write_text("pointer", encoding="utf-8")

  assert client.get(
    "/api/storage/shared/memory/.ready", headers=app_auth,
  ).status_code == 403
  assert client.get(
    "/api/storage/shared-list/memory", headers=app_auth,
  ).status_code == 403
  # A dot segment names the same directory and must meet the same gate.
  assert client.get(
    "/api/storage/shared/%2E/memory/.ready", headers=app_auth,
  ).status_code == 403
  assert client.get(
    "/api/storage/shared-list/.%2Fmemory", headers=app_auth,
  ).status_code == 403
  # Skills stay app-readable without a contract; only memory is gated by one.
  client.put(
    "/api/storage/shared/skills/cron.md", json={"content": "x"}, headers=auth,
  )
  assert client.get(
    "/api/storage/shared/skills/cron.md", headers=app_auth,
  ).status_code == 200

  app = db.query(models.App).filter(models.App.id == app_id).one()
  app.capability_contract = {"data": {"shared_memory": "read"}}
  db.commit()

  allowed = client.get(
    "/api/storage/shared/memory/.ready", headers=app_auth,
  )
  assert allowed.status_code == 200
  assert allowed.text == "pointer"
  assert client.get(
    "/api/storage/shared-list/memory", headers=app_auth,
  ).status_code == 200


def _memory_git_repo() -> tuple[Path, str]:
  repo = Path(get_settings().data_dir) / "shared" / "memory" / "repository"
  repo.mkdir(parents=True)
  subprocess.run(
    ["git", "init", "-b", "main", str(repo)], check=True, capture_output=True,
  )
  subprocess.run(
    ["git", "-C", str(repo), "config", "user.name", "Memory"], check=True,
  )
  subprocess.run(
    ["git", "-C", str(repo), "config", "user.email", "memory@mobius.local"],
    check=True,
  )
  (repo / "graph.json").write_text('{"version":1}\n', encoding="utf-8")
  (repo / "notes").mkdir()
  (repo / "notes" / "fact.md").write_text("old fact\n", encoding="utf-8")
  subprocess.run(
    ["git", "-C", str(repo), "add", "graph.json", "notes"], check=True,
  )
  subprocess.run(
    ["git", "-C", str(repo), "commit", "-m", "initial"],
    check=True, capture_output=True,
  )
  revision = subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
    capture_output=True, text=True,
  ).stdout.strip()
  return repo, revision


def test_shared_git_read_is_commit_pinned_and_rejects_symlinks(client, auth):
  repo, first = _memory_git_repo()
  # A dirty working tree cannot affect a commit-addressed read.
  (repo / "notes" / "fact.md").write_text(
    "unpublished fact\n", encoding="utf-8",
  )
  response = client.get(
    "/api/storage/shared-git/memory/repository",
    params={"revision": first, "file": "notes/fact.md"},
    headers=auth,
  )
  assert response.status_code == 200, response.text
  assert response.text == "old fact\n"
  assert response.headers["cache-control"].endswith("immutable")

  (repo / "notes" / "link.md").symlink_to("fact.md")
  subprocess.run(["git", "-C", str(repo), "add", "notes"], check=True)
  subprocess.run(
    ["git", "-C", str(repo), "commit", "-m", "link"],
    check=True, capture_output=True,
  )
  second = subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
    capture_output=True, text=True,
  ).stdout.strip()
  blocked = client.get(
    "/api/storage/shared-git/memory/repository",
    params={"revision": second, "file": "notes/link.md"},
    headers=auth,
  )
  assert blocked.status_code == 404
  traversal = client.get(
    "/api/storage/shared-git/memory/repository",
    params={"revision": second, "file": "../.git/config"},
    headers=auth,
  )
  assert traversal.status_code == 400


def test_shared_git_memory_read_requires_live_declared_contract(
  client, owner_token, db,
):
  _repo, revision = _memory_git_repo()
  app_id = _make_app(client, owner_token)
  token = client.post(
    "/api/auth/app-token",
    json={"app_id": app_id},
    headers={"Authorization": f"Bearer {owner_token}"},
  ).json()["token"]
  app_auth = {"Authorization": f"Bearer {token}"}
  url = "/api/storage/shared-git/memory/repository"
  params = {"revision": revision, "file": "graph.json"}

  assert client.get(url, params=params, headers=app_auth).status_code == 403
  app = db.query(models.App).filter(models.App.id == app_id).one()
  app.capability_contract = {"data": {"shared_memory": "read"}}
  db.commit()

  allowed = client.get(url, params=params, headers=app_auth)
  assert allowed.status_code == 200
  assert allowed.json() == {"version": 1}


def test_shared_git_read_caps_buffered_blob(client, auth, monkeypatch):
  repo, revision = _memory_git_repo()
  monkeypatch.setattr(storage_routes, "_GIT_BLOB_READ_MAX", 4)

  response = client.get(
    "/api/storage/shared-git/memory/repository",
    params={"revision": revision, "file": "graph.json"},
    headers=auth,
  )

  assert response.status_code == 413


def test_shared_git_read_requires_full_reachable_commit_and_regular_blob(
  client, auth,
):
  repo, revision = _memory_git_repo()
  url = "/api/storage/shared-git/memory/repository"

  abbreviated = client.get(
    url,
    params={"revision": revision[:12], "file": "graph.json"},
    headers=auth,
  )
  assert abbreviated.status_code == 400

  tree = subprocess.run(
    ["git", "-C", str(repo), "rev-parse", f"{revision}^{{tree}}"],
    check=True, capture_output=True, text=True,
  ).stdout.strip()
  unreachable = subprocess.run(
    ["git", "-C", str(repo), "commit-tree", tree, "-m", "unreachable"],
    check=True, capture_output=True, text=True,
  ).stdout.strip()
  hidden = client.get(
    url,
    params={"revision": unreachable, "file": "graph.json"},
    headers=auth,
  )
  assert hidden.status_code == 404

  subprocess.run(
    [
      "git", "-C", str(repo), "update-index", "--add", "--cacheinfo",
      f"160000,{revision},notes/nested-repository",
    ],
    check=True,
  )
  subprocess.run(
    ["git", "-C", str(repo), "commit", "-m", "gitlink"],
    check=True, capture_output=True,
  )
  gitlink_revision = subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "HEAD"],
    check=True, capture_output=True, text=True,
  ).stdout.strip()
  gitlink = client.get(
    url,
    params={
      "revision": gitlink_revision,
      "file": "notes/nested-repository",
    },
    headers=auth,
  )
  assert gitlink.status_code == 404


def test_put_text_accepts_non_json_content_type(client, auth, owner_token):
  app_id = _make_app(client, owner_token)

  r = client.put(
    f"/api/storage/apps/{app_id}/notes.txt",
    content="raw body",
    headers={**auth, "Content-Type": "text/plain"},
  )
  assert r.status_code == 204


def test_list_returns_entries_with_metadata(client, auth, owner_token):
  """Listing a directory returns deterministic entries + metadata."""
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/reports/2026-06-01.html",
    content="<p>hi</p>",
    headers={**auth, "Content-Type": "text/html"},
  )
  client.put(
    f"/api/storage/apps/{app_id}/reports/2026-06-02.json",
    json={"k": 1},
    headers=auth,
  )

  r = client.get(f"/api/storage/apps-list/{app_id}/reports", headers=auth)
  assert r.status_code == 200
  body = r.json()
  assert body["next_cursor"] is None
  entries = body["entries"]
  # Sorted lexically by name → deterministic order.
  assert [e["name"] for e in entries] == [
    "2026-06-01.html",
    "2026-06-02.json",
  ]
  html = entries[0]
  assert html["path"] == "reports/2026-06-01.html"
  assert html["type"] == "file"
  assert html["size"] == len("<p>hi</p>")
  assert html["mime_type"] == "text/html"
  # ISO-8601 UTC with a trailing Z.
  assert html["modified_at"].endswith("Z")


def test_list_can_include_bounded_json_content(
  client, auth, owner_token, monkeypatch,
):
  """The opt-in batches small JSON reads without changing the default.

  Oversized or invalid files stay metadata-only (the per-file fallback path).
  The aggregate read budget ends the page instead of stripping bodies, so an
  eligible entry past the budget arrives with its content on the next page.
  """
  app_id = _make_app(client, owner_token)
  for name, doc in (
    ("a.json", {"id": "a", "value": "small"}),
    ("b.json", {"id": "b", "value": "small"}),
  ):
    client.put(
      f"/api/storage/apps/{app_id}/records/{name}", json=doc, headers=auth,
    )
  client.put(
    f"/api/storage/apps/{app_id}/records/note.txt",
    content="plain",
    headers={**auth, "Content-Type": "text/plain"},
  )

  default = client.get(
    f"/api/storage/apps-list/{app_id}/records", headers=auth,
  ).json()["entries"]
  assert all("content" not in entry for entry in default)

  # Each JSON record fits the file limit, but only the first one fits the
  # aggregate page budget. Lexical ordering makes the result deterministic.
  first_size = (
    Path(get_settings().data_dir) / "apps" / str(app_id)
    / "records" / "a.json"
  ).stat().st_size
  monkeypatch.setattr(storage_routes, "_LIST_CONTENT_FILE_MAX", first_size + 8)
  monkeypatch.setattr(storage_routes, "_LIST_CONTENT_PAGE_MAX", first_size + 1)
  included = client.get(
    f"/api/storage/apps-list/{app_id}/records?include_content=true",
    headers=auth,
  )
  assert included.status_code == 200
  first = included.json()
  assert [entry["name"] for entry in first["entries"]] == ["a.json"]
  assert first["entries"][0]["content"] == {"id": "a", "value": "small"}
  assert first["next_cursor"]
  rest = client.get(
    f"/api/storage/apps-list/{app_id}/records?include_content=true"
    f"&cursor={first['next_cursor']}",
    headers=auth,
  ).json()
  by_name = {entry["name"]: entry for entry in rest["entries"]}
  assert by_name["b.json"]["content"] == {"id": "b", "value": "small"}
  assert "content" not in by_name["note.txt"]
  assert rest["next_cursor"] is None

  # Malformed candidates consume the same bounded read budget even though
  # they add nothing to the response. Otherwise a page of invalid records
  # could bypass the aggregate I/O ceiling.
  records_dir = (
    Path(get_settings().data_dir) / "apps" / str(app_id) / "records"
  )
  malformed = b"{not-json}"
  (records_dir / "0-invalid.json").write_bytes(malformed)
  monkeypatch.setattr(storage_routes, "_LIST_CONTENT_PAGE_MAX", len(malformed))
  bounded = client.get(
    f"/api/storage/apps-list/{app_id}/records?include_content=true",
    headers=auth,
  )
  assert bounded.status_code == 200
  bounded_page = bounded.json()
  assert [entry["name"] for entry in bounded_page["entries"]] == [
    "0-invalid.json",
  ]
  assert "content" not in bounded_page["entries"][0]
  assert bounded_page["next_cursor"]


def test_list_includes_directories(client, auth, owner_token):
  """Immediate-child directories show up with type 'directory'."""
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/nested/inner.json",
    json={"k": 1},
    headers=auth,
  )

  r = client.get(f"/api/storage/apps-list/{app_id}/", headers=auth)
  assert r.status_code == 200
  entries = r.json()["entries"]
  by_name = {e["name"]: e for e in entries}
  assert by_name["nested"]["type"] == "directory"
  assert by_name["nested"]["path"] == "nested"
  # Directories carry no mime_type.
  assert "mime_type" not in by_name["nested"]


def test_list_root_and_nested(client, auth, owner_token):
  """Root listing and nested listing both work."""
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/top.json", json={"k": 1}, headers=auth,
  )
  client.put(
    f"/api/storage/apps/{app_id}/sub/deep.json", json={"k": 2}, headers=auth,
  )

  root = client.get(f"/api/storage/apps-list/{app_id}/", headers=auth)
  assert root.status_code == 200
  root_names = {e["name"] for e in root.json()["entries"]}
  assert {"top.json", "sub"} <= root_names

  nested = client.get(f"/api/storage/apps-list/{app_id}/sub", headers=auth)
  assert nested.status_code == 200
  assert [e["name"] for e in nested.json()["entries"]] == ["deep.json"]


def test_list_skips_symlinks_and_unsafe_names(client, auth, owner_token):
  """Listings omit symlinks and names the read/PUT whitelist rejects, so
  every listed entry round-trips back through get()/put()."""
  import os
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/safe/ok.json", json={"k": 1}, headers=auth,
  )
  base = os.path.join(os.environ["DATA_DIR"], "apps", str(app_id), "safe")
  # Created on disk directly, bypassing the storage API: a symlink
  # (following it could leak a target outside the tree) and a file whose
  # name _SAFE_RE rejects. Both must be absent from the listing.
  os.symlink("/etc/hostname", os.path.join(base, "link.json"))
  with open(os.path.join(base, "bad name.json"), "w") as f:
    f.write("{}")

  r = client.get(f"/api/storage/apps-list/{app_id}/safe", headers=auth)
  assert r.status_code == 200
  names = {e["name"] for e in r.json()["entries"]}
  assert names == {"ok.json"}


@pytest.mark.parametrize("shared", [False, True])
def test_list_directory_io_failure_is_not_an_empty_snapshot(
  client, auth, owner_token, monkeypatch, shared,
):
  app_id = _make_app(client, owner_token)
  scope = "shared" if shared else f"apps/{app_id}"
  listing = "shared-list" if shared else f"apps-list/{app_id}"
  path = f"/api/storage/{listing}/reports"
  client.put(f"/api/storage/{scope}/reports/doc.json", json={"n": 1}, headers=auth)
  assert client.get(path, headers=auth).json()["entries"][0]["name"] == "doc.json"

  scandir = storage_routes.os.scandir

  def fail_scan(directory):
    if isinstance(directory, Path) and directory.name == "reports":
      raise OSError("directory read failed")
    return scandir(directory)

  monkeypatch.setattr(storage_routes.os, "scandir", fail_scan)
  assert client.get(path, headers=auth).status_code == 503


def test_list_missing_dir_returns_empty(client, auth, owner_token):
  """Listing a not-yet-created directory is empty, NOT a 404."""
  app_id = _make_app(client, owner_token)
  r = client.get(f"/api/storage/apps-list/{app_id}/ghost", headers=auth)
  assert r.status_code == 200
  assert r.json() == {"entries": [], "next_cursor": None}


def test_list_rejects_traversal(client, auth, owner_token):
  """A traversal prefix is rejected by the same containment check.

  The `..` segments are percent-encoded so the HTTP client doesn't
  normalize them away before the request leaves — the server decodes
  them back to literal `..` parts, which `_resolve` rejects with 400.
  """
  app_id = _make_app(client, owner_token)
  r = client.get(
    f"/api/storage/apps-list/{app_id}/%2e%2e/%2e%2e/etc", headers=auth,
  )
  assert r.status_code == 400


def test_list_pagination(client, auth, owner_token):
  """limit + opaque cursor walk the directory in deterministic pages."""
  app_id = _make_app(client, owner_token)
  for i in range(5):
    client.put(
      f"/api/storage/apps/{app_id}/items/{i:02d}.json",
      json={"i": i},
      headers=auth,
    )

  page1 = client.get(
    f"/api/storage/apps-list/{app_id}/items?limit=2", headers=auth,
  ).json()
  assert [e["name"] for e in page1["entries"]] == ["00.json", "01.json"]
  assert page1["next_cursor"] is not None

  page2 = client.get(
    f"/api/storage/apps-list/{app_id}/items?limit=2"
    f"&cursor={page1['next_cursor']}",
    headers=auth,
  ).json()
  assert [e["name"] for e in page2["entries"]] == ["02.json", "03.json"]
  assert page2["next_cursor"] is not None

  page3 = client.get(
    f"/api/storage/apps-list/{app_id}/items?limit=2"
    f"&cursor={page2['next_cursor']}",
    headers=auth,
  ).json()
  assert [e["name"] for e in page3["entries"]] == ["04.json"]
  # Last page is exhausted.
  assert page3["next_cursor"] is None


def test_write_is_atomic_no_temp_leftover(client, auth, owner_token):
  """A successful write leaves the target file and NO stray temp file.

  _atomic_write writes to a temp file then os.replace()s it; a torn read
  is impossible and the temp must not survive (Codex review #3)."""
  import os
  app_id = _make_app(client, owner_token)
  r = client.put(
    f"/api/storage/apps/{app_id}/notes.json", json={"k": 1}, headers=auth,
  )
  assert r.status_code == 204
  app_dir = os.path.join(os.environ["DATA_DIR"], "apps", str(app_id))
  names = os.listdir(app_dir)
  assert "notes.json" in names
  assert not [n for n in names if n.endswith(".tmp")]
  assert client.get(
    f"/api/storage/apps/{app_id}/notes.json", headers=auth
  ).json() == {"k": 1}


@pytest.mark.asyncio
async def test_read_capped_body_rejects_oversize():
  """read_capped_body refuses a body over the cap with 413 (round-8 #3,
  round-9 #4) — bound the host's memory against a runaway write/upload. Pass an
  explicit small cap and call the helper directly (no PUT, no module-global
  monkeypatch) so it's robust to suite import-order quirks."""
  from fastapi import HTTPException
  from starlette.requests import Request
  from app.storage_io import read_capped_body

  async def receive():
    return {"type": "http.request", "body": b"x" * 100, "more_body": False}

  req = Request(
    {"type": "http", "headers": [(b"content-length", b"100")]}, receive
  )
  with pytest.raises(HTTPException) as exc:
    await read_capped_body(req, cap=16)
  assert exc.value.status_code == 413


@pytest.mark.asyncio
async def test_read_capped_body_fresh_single_byte_fragments_use_bounded_memory():
  """Retaining every fresh fragment used ~129 MiB for a 1 MiB upload."""
  from starlette.requests import Request
  from app.storage_io import read_capped_body

  size = 1024 * 1024
  received = 0

  async def receive():
    nonlocal received
    received += 1
    # bytes(bytearray(...)) allocates a fresh source bytes object each time.
    # Measuring inside receive includes that source allocation in the peak.
    return {
      "type": "http.request",
      "body": bytes(bytearray(b"x")) if received <= size else b"",
      "more_body": received <= size,
    }

  assert bytes(bytearray(b"x")) is not bytes(bytearray(b"x"))
  request = Request({"type": "http", "headers": []}, receive)
  gc.collect()
  tracemalloc.start()
  try:
    body = await read_capped_body(request, cap=size)
    _current, peak = tracemalloc.get_traced_memory()
  finally:
    tracemalloc.stop()
  assert body == b"x" * size
  assert received == size + 1
  assert peak < 8 * 1024 * 1024


@pytest.mark.asyncio
async def test_read_capped_body_rejects_declared_oversize_without_receiving():
  from fastapi import HTTPException
  from starlette.requests import Request
  from app.storage_io import read_capped_body

  async def receive():
    pytest.fail("oversize Content-Length must reject before receive")

  request = Request(
    {"type": "http", "headers": [(b"content-length", b"5")]}, receive,
  )
  with pytest.raises(HTTPException) as error:
    await read_capped_body(request, cap=4, too_large="custom limit")
  assert error.value.status_code == 413
  assert error.value.detail == "custom limit"


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [b"bogus", b"1", b"4"])
async def test_read_capped_body_checks_actual_stream_even_with_bad_length(declared):
  from fastapi import HTTPException
  from starlette.requests import Request
  from app.storage_io import read_capped_body

  messages = iter([
    {"type": "http.request", "body": b"ab", "more_body": True},
    {"type": "http.request", "body": b"cde", "more_body": False},
  ])

  async def receive():
    return next(messages)

  request = Request(
    {"type": "http", "headers": [(b"content-length", declared)]},
    receive,
  )
  with pytest.raises(HTTPException) as error:
    await read_capped_body(request, cap=4)
  assert error.value.status_code == 413


@pytest.mark.asyncio
async def test_read_capped_body_accepts_exact_cap_despite_lying_length():
  from starlette.requests import Request
  from app.storage_io import read_capped_body

  messages = iter([
    {"type": "http.request", "body": b"ab", "more_body": True},
    {"type": "http.request", "body": b"cd", "more_body": False},
  ])

  async def receive():
    return next(messages)

  request = Request(
    {"type": "http", "headers": [(b"content-length", b"1")]}, receive,
  )
  assert await read_capped_body(request, cap=4) == b"abcd"


@pytest.mark.asyncio
async def test_read_capped_body_propagates_disconnect_and_cancellation():
  from starlette.requests import ClientDisconnect, Request
  from app.storage_io import read_capped_body

  async def disconnected():
    return {"type": "http.disconnect"}

  request = Request({"type": "http", "headers": []}, disconnected)
  with pytest.raises(ClientDisconnect):
    await read_capped_body(request, cap=4)

  async def cancelled():
    raise asyncio.CancelledError()

  request = Request({"type": "http", "headers": []}, cancelled)
  with pytest.raises(asyncio.CancelledError):
    await read_capped_body(request, cap=4)


@pytest.fixture
def body_copies(monkeypatch):
  """Record read_capped_body's buffer growth and final copy, in order."""
  from app import storage_io

  events = []

  class Buffer(bytearray):
    def extend(self, chunk):
      events.append(("extend", len(self) + len(chunk)))
      super().extend(chunk)

    def __bytes__(self):
      events.append(("copy", len(self)))
      return bytes(memoryview(self))

  monkeypatch.setattr(storage_io, "bytearray", Buffer, raising=False)
  return events


def _streamed_request(chunks, headers=()):
  from starlette.requests import Request

  messages = iter([
    {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
    for index, chunk in enumerate(chunks)
  ])

  async def receive():
    return next(messages)

  return Request({"type": "http", "headers": list(headers)}, receive)


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
  [], [(b"content-length", b"1")], [(b"content-length", b"6")],
  [(b"transfer-encoding", b"chunked")],
], ids=["no-length", "understated", "overstated", "chunked"])
async def test_read_capped_body_admits_received_growth_before_each_buffer_copy(
  body_copies, headers,
):
  from app.storage_io import read_capped_body

  def admit(size):
    body_copies.append(("admit", size))

  request = _streamed_request([b"ab", b"", b"cde"], headers)
  assert await read_capped_body(request, cap=8, admit_growth=admit) == b"abcde"
  # Charged from bytes actually received, never from the length header; the
  # final copy follows a charge that already covers it.
  assert body_copies == [
    ("admit", 2), ("extend", 2), ("admit", 5), ("extend", 5), ("copy", 5),
  ]


@pytest.mark.asyncio
async def test_read_capped_body_refused_growth_buffers_nothing_more(body_copies):
  from fastapi import HTTPException
  from app.storage_io import read_capped_body

  def admit(size):
    if size > 2:
      raise HTTPException(413, "budget")

  request = _streamed_request([b"ab", b"cde"])
  with pytest.raises(HTTPException) as refused:
    await read_capped_body(request, cap=8, admit_growth=admit)
  assert refused.value.detail == "budget"
  assert body_copies == [("extend", 2)]


@pytest.mark.asyncio
async def test_read_capped_body_byte_cap_precedes_growth_admission(body_copies):
  from fastapi import HTTPException
  from app.storage_io import read_capped_body

  admitted = []
  request = _streamed_request([b"ab", b"cde"])
  with pytest.raises(HTTPException) as refused:
    await read_capped_body(request, cap=4, too_large="cap", admit_growth=admitted.append)
  assert refused.value.detail == "cap"
  assert admitted == [2] and body_copies == [("extend", 2)]

  async def never():
    pytest.fail("declared oversize must reject before receive")

  from starlette.requests import Request
  declared = Request({"type": "http", "headers": [(b"content-length", b"5")]}, never)
  with pytest.raises(HTTPException):
    await read_capped_body(declared, cap=4, admit_growth=admitted.append)
  assert admitted == [2]


@pytest.mark.asyncio
async def test_read_capped_body_missing_length_http2_body_is_not_bodyless():
  from starlette.requests import Request
  from app.storage_io import read_capped_body

  sent = []

  async def receive():
    if not sent:
      sent.append(True)
      return {"type": "http.request", "body": b'{"x":1}', "more_body": False}
    return {"type": "http.disconnect"}

  admitted = []
  request = Request({
    "type": "http", "method": "POST", "path": "/echo", "headers": [],
    "query_string": b"", "http_version": "2",
  }, receive)
  assert await read_capped_body(request, 1024, admit_growth=admitted.append) == b'{"x":1}'
  assert admitted == [7]


def test_large_text_read_roundtrips(client, auth, owner_token):
  """A text file above the inline threshold streams back intact via the
  FileResponse path (round-8 #3)."""
  app_id = _make_app(client, owner_token)
  big = "a" * (300 * 1024)   # > _INLINE_READ_MAX (256 KB) -> streamed
  assert client.put(
    f"/api/storage/apps/{app_id}/big.txt",
    json={"content": big}, headers=auth,
  ).status_code == 204
  got = client.get(f"/api/storage/apps/{app_id}/big.txt", headers=auth)
  assert got.status_code == 200
  assert got.text == big


def test_read_directory_path_404(client, auth, owner_token):
  """GET on a directory path 404s cleanly instead of 500 (Codex review #11)."""
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/sub/a.json", json={"k": 1}, headers=auth,
  )
  r = client.get(f"/api/storage/apps/{app_id}/sub", headers=auth)
  assert r.status_code == 404


def test_write_to_directory_path_400(client, auth, owner_token):
  """PUT onto an existing directory is a clean 400, not an opaque 500."""
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/sub/a.json", json={"k": 1}, headers=auth,
  )
  r = client.put(
    f"/api/storage/apps/{app_id}/sub", json={"k": 2}, headers=auth,
  )
  assert r.status_code == 400


def test_symlink_component_rejected(client, auth, owner_token):
  """read/PUT/DELETE through an in-tree symlink are rejected (Codex review #12).

  Listings already omit symlinks; the resolve-based routes now match that
  no-symlink contract, so a DELETE can't remove a link's target."""
  import os
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/real/x.json", json={"k": 1}, headers=auth,
  )
  app_dir = os.path.join(os.environ["DATA_DIR"], "apps", str(app_id))
  os.symlink(os.path.join(app_dir, "real"), os.path.join(app_dir, "link"))
  assert client.get(
    f"/api/storage/apps/{app_id}/link/x.json", headers=auth
  ).status_code == 400
  assert client.put(
    f"/api/storage/apps/{app_id}/link/x.json", json={"k": 2}, headers=auth
  ).status_code == 400
  assert client.delete(
    f"/api/storage/apps/{app_id}/link/x.json", headers=auth
  ).status_code == 400


def test_write_to_nonexistent_app_404(client, auth):
  """Owner cannot create an orphan storage tree for a missing app id.

  _check_cross_app loads the target app first and 404s if absent (Codex
  review #1), so /data/apps/<missing-id> is never created."""
  import os
  r = client.put(
    "/api/storage/apps/999999/x.json", json={"k": 1}, headers=auth,
  )
  assert r.status_code == 404
  assert not os.path.isdir(
    os.path.join(os.environ["DATA_DIR"], "apps", "999999")
  )


def test_shared_list_missing_dir_returns_empty(client, auth):
  """shared-list of a not-yet-created dir is empty, matching apps-list."""
  r = client.get("/api/storage/shared-list/ghost", headers=auth)
  assert r.status_code == 200
  assert r.json() == {"entries": [], "next_cursor": None}


def test_shared_list_paginates_and_skips_symlinks(client, auth):
  """shared-list keyset-paginates and omits symlinks (Codex review #10)."""
  import os
  for i in range(3):
    client.put(
      f"/api/storage/shared/slist/{i:02d}.txt",
      json={"content": str(i)},
      headers=auth,
    )
  shared_dir = os.path.join(os.environ["DATA_DIR"], "shared", "slist")
  os.symlink("/etc/hostname", os.path.join(shared_dir, "evil.txt"))

  page1 = client.get(
    "/api/storage/shared-list/slist?limit=2", headers=auth
  ).json()
  assert [e["name"] for e in page1["entries"]] == ["00.txt", "01.txt"]
  assert page1["next_cursor"] is not None
  page2 = client.get(
    f"/api/storage/shared-list/slist?limit=2&cursor={page1['next_cursor']}",
    headers=auth,
  ).json()
  # The symlink (evil.txt) is dropped, so only the real 02.txt remains.
  assert [e["name"] for e in page2["entries"]] == ["02.txt"]
  assert page2["next_cursor"] is None


def test_numeric_slug_is_prefixed():
  """A purely-numeric name can't become a bare-integer source dir that
  would collide with the numeric-id storage tree (Codex review #4)."""
  from app.app_identity import slugify_for_source_dir
  assert slugify_for_source_dir("123") == "app-123"
  assert not slugify_for_source_dir("42").isdigit()
  # Non-numeric names are untouched.
  assert slugify_for_source_dir("news") == "news"
  assert slugify_for_source_dir("Snake 2") == "snake-2"


def test_apply_app_rejects_unsafe_source_dir(client, owner_token):
  """A caller-supplied source_dir must stay inside an approved source root."""
  import os
  data_dir = os.environ["DATA_DIR"]
  auth = {"Authorization": f"Bearer {owner_token}"}
  with open(os.path.join(data_dir, "service-token.txt"), encoding="utf-8") as f:
    service_auth = {"Authorization": f"Bearer {f.read()}"}
  def apply(path, headers=auth):
    write_local_source(path, name=Path(path).name)
    return client.post(
      "/api/apps/apply", json={"source_dir": path}, headers=headers,
    )

  # Bare-integer dir directly under /data/apps → 400 (storage collision).
  assert apply(os.path.join(data_dir, "apps", "123")).status_code == 400
  # Not an immediate child of /data/apps → 400 (traversal / arbitrary path).
  assert apply(
    os.path.join(data_dir, "apps", "sub", "deep"),
  ).status_code == 400
  assert apply(
    os.path.join(data_dir, "apps", "..", "etc"),
  ).status_code == 400
  # A normal slug dir under /data/apps is accepted.
  assert apply(os.path.join(data_dir, "apps", "fine")).status_code == 200
  # Platform core dirs are legacy-only now; even the service token cannot
  # register new apps there. All editable app source lives under /data/apps.
  core_dir = os.path.join(data_dir, "platform", "core-apps", "memory")
  os.makedirs(core_dir, exist_ok=True)
  assert apply(core_dir).status_code == 400
  assert apply(core_dir, service_auth).status_code == 400
  non_core_dir = os.path.join(data_dir, "platform", "core-apps", "notes")
  os.makedirs(non_core_dir, exist_ok=True)
  assert apply(non_core_dir).status_code == 400
  mismatch_dir = os.path.join(data_dir, "platform", "core-apps", "reflection")
  os.makedirs(mismatch_dir, exist_ok=True)
  assert apply(mismatch_dir).status_code == 400


def test_apply_same_source_dir_updates_the_existing_app(client, auth, owner_token):
  """A source directory has one durable app identity across explicit applies."""
  import os
  data_dir = os.environ["DATA_DIR"]
  d = os.path.join(data_dir, "apps", "dup-src")
  first = create_local_app(
    client, auth, name="dup-a", description="x", source_dir=d,
  )
  write_local_source(d, name="dup-b", description="x")
  second = client.post(
    "/api/apps/apply", json={"source_dir": d}, headers=auth,
  )
  assert second.status_code == 200, second.text
  assert second.json()["mode"] == "updated"
  assert second.json()["app"]["id"] == first["id"]
  assert second.json()["app"]["name"] == "dup-b"


def test_metadata_patch_rejects_source_fields_and_keeps_bundle(
  client, auth, owner_token,
):
  """The metadata endpoint cannot mutate source or its live bundle."""
  import os
  data_dir = os.environ["DATA_DIR"]
  da = os.path.join(data_dir, "apps", "patch-a")
  create_local_app(client, auth, name="pa", description="x", source_dir=da)
  db_dir = os.path.join(data_dir, "apps", "patch-b")
  b = create_local_app(
    client, auth, name="pb", description="x", source_dir=db_dir,
  )["id"]
  from app.database import SessionLocal
  session = SessionLocal()
  try:
    bundle = _bundle_path(session, b)
  finally:
    session.close()
  before = bundle.read_bytes()
  r = client.patch(f"/api/apps/{b}", json={
    "jsx_source": "export default function App(){ return <div>NEW</div> }",
    "source_dir": da,   # both fields are outside the metadata-only schema
  }, headers=auth)
  assert r.status_code == 422
  assert bundle.read_bytes() == before   # bundle untouched


def test_uninstall_skips_numeric_source_dir(client, auth, owner_token, db):
  """Uninstall must NOT rmtree a /data/apps/<number> source_dir — that path is
  another app's STORAGE tree. Defends a legacy row created before source_dir
  validation existed (Codex review #4)."""
  import os
  import app.models as models
  data_dir = os.environ["DATA_DIR"]
  victim = os.path.join(data_dir, "apps", "777")
  os.makedirs(victim, exist_ok=True)
  with open(os.path.join(victim, "keep.json"), "w") as f:
    f.write("{}")
  # Force a legacy-shaped source_dir directly in the DB (the API would now
  # reject it on create/patch).
  app_id = _make_app(client, owner_token)
  row = db.query(models.App).filter(models.App.id == app_id).first()
  row.source_dir = victim
  db.commit()
  assert client.delete(f"/api/apps/{app_id}", headers=auth).status_code == 204
  # The numeric dir (another app's storage) and its contents survive.
  assert os.path.isdir(victim)
  assert os.path.isfile(os.path.join(victim, "keep.json"))


def test_uninstall_skips_nested_source_dir(client, auth, owner_token, db):
  """Uninstall won't remove a nested descendant of another app's tree."""
  import os
  import app.models as models
  data_dir = os.environ["DATA_DIR"]

  # A nested descendant (not an immediate child) must not be removed.
  nested = os.path.join(data_dir, "apps", "keepme", "inner")
  os.makedirs(nested, exist_ok=True)
  open(os.path.join(nested, "x.json"), "w").close()
  a1 = _make_app(client, owner_token)
  db.query(models.App).filter(models.App.id == a1).first().source_dir = nested
  db.commit()
  assert client.delete(f"/api/apps/{a1}", headers=auth).status_code == 204
  assert os.path.isdir(nested)


# Transactional bundle recompile — compile out-of-place, publish an immutable
# content path, then commit the row that selects it.


@pytest.mark.asyncio
async def test_recompile_app_bundle_promotes_after_commit(client, owner_token, db):
  """Commit switches to an existing immutable bundle and consumes staging."""
  import os
  import hashlib
  import app.models as models
  from app.compiler import recompile_app_bundle
  app_id = _make_app(client, owner_token)
  data_dir = os.environ["DATA_DIR"]
  row = db.query(models.App).filter(models.App.id == app_id).first()
  previous = Path(row.compiled_path)
  new_jsx = "export default function App(){ return <div>PROMOTED</div> }"
  _set_legacy_source(row, new_jsx)
  await recompile_app_bundle(db, row, new_jsx)
  current = Path(row.compiled_path)
  assert current != previous
  assert current.is_file()
  assert "PROMOTED" in current.read_text(encoding="utf-8")
  assert not previous.exists()
  assert not Path(data_dir, "compiled", f"app-{app_id}.js.staging").exists()
  digest = hashlib.sha256(current.read_bytes()).hexdigest()
  assert current.name == f"app-{app_id}-{digest}.js"
  assert row.jsx_source == new_jsx


@pytest.mark.asyncio
async def test_recompile_publishes_before_commit_without_replacing_previous(
  client, owner_token, db, monkeypatch,
):
  """At commit, the durable new generation and coherent old one both exist."""
  import app.models as models
  import app.compiler as compiler
  app_id = _make_app(client, owner_token)
  row = db.query(models.App).filter(models.App.id == app_id).first()
  previous = Path(row.compiled_path)
  new_jsx = "export default function App(){ return <div>BOUNDARY</div> }"
  _set_legacy_source(row, new_jsx)
  observed = {}
  real_sync = compiler._sync_published_bundle

  def _record_sync(path):
    real_sync(path)
    observed["synced"] = Path(path)

  monkeypatch.setattr(compiler, "_sync_published_bundle", _record_sync)

  class _InspectCommit:
    def commit(self):
      published = Path(row.compiled_path)
      observed.update({
        "published": published,
        "published_exists": published.is_file(),
        "previous_exists": previous.is_file(),
      })
      assert observed["synced"] == published
      db.commit()

    def rollback(self):
      db.rollback()

  await compiler.recompile_app_bundle(
    _InspectCommit(), row, new_jsx,
  )

  assert observed["published"] != previous
  assert observed["published_exists"] is True
  assert observed["previous_exists"] is True
  assert Path(row.compiled_path) == observed["published"]
  assert Path(row.compiled_path).is_file()
  assert not previous.exists()


@pytest.mark.asyncio
async def test_recompile_app_bundle_commit_failure_keeps_live_bundle(
  client, owner_token, db,
):
  """A commit failure removes the new orphan and preserves the committed path."""
  import os
  import app.models as models
  from app.compiler import recompile_app_bundle
  app_id = _make_app(client, owner_token)
  data_dir = os.environ["DATA_DIR"]
  row = db.query(models.App).filter(models.App.id == app_id).first()
  live = Path(row.compiled_path)
  before = live.read_bytes()

  class _FailCommit:
    def commit(self):
      raise RuntimeError("commit boom")

    def rollback(self):
      db.rollback()

  new_jsx = "export default function App(){ return <div>CHANGED</div> }"
  _set_legacy_source(row, new_jsx)
  with pytest.raises(RuntimeError):
    await recompile_app_bundle(_FailCommit(), row, new_jsx)
  assert Path(row.compiled_path) == live
  assert live.read_bytes() == before
  assert not Path(data_dir, "compiled", f"app-{app_id}.js.staging").exists()
  assert list(Path(data_dir, "compiled").glob(f"app-{app_id}-*.js")) == [live]


@pytest.mark.asyncio
async def test_recompile_app_bundle_bad_jsx_keeps_live_bundle(
  client, owner_token, db,
):
  """A Rolldown failure leaves the committed bundle untouched."""
  import os
  import app.models as models
  from app.compiler import recompile_app_bundle
  app_id = _make_app(client, owner_token)
  row = db.query(models.App).filter(models.App.id == app_id).first()
  live = Path(row.compiled_path)
  before = live.read_bytes()
  # Has `export default` (passes the cheap guard) but the JSX is unclosed, so
  # Rolldown itself fails.
  bad_jsx = "export default function App(){ return <div> }"
  _set_legacy_source(row, bad_jsx)
  with pytest.raises(RuntimeError):
    await recompile_app_bundle(
      db, row, bad_jsx,
    )
  assert Path(row.compiled_path) == live
  assert live.read_bytes() == before


# Startup missing-bundle reconciler — content-addressed writes cannot create a
# new missing-path row, but legacy crash remnants, deletion, and partial volume
# restores still self-heal from committed source instead of 404ing forever.


@pytest.mark.asyncio
async def test_reconcile_missing_bundles_recompiles_missing_file(
  client, owner_token, db,
):
  """A live App whose compiled bundle file is gone is recompiled from its
  stored jsx_source, exactly as a crash-interrupted install would need."""
  import os
  import app.models as models
  from app.compiler import reconcile_missing_bundles
  app_id = _make_app(client, owner_token)
  live = _bundle_path(db, app_id)
  # Simulate a legacy interrupted row or incomplete compiled-volume restore.
  row = db.query(models.App).filter(models.App.id == app_id).first()
  _set_legacy_source(
    row, "export default function App(){ return <div>HEALED</div> }",
  )
  db.commit()
  live.unlink()
  assert not live.exists()

  healed = await reconcile_missing_bundles(db)

  assert app_id in healed
  rebuilt = _bundle_path(db, app_id)
  assert rebuilt.is_file()
  assert "HEALED" in rebuilt.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_reconcile_missing_bundles_recompiles_empty_file(
  client, owner_token, db,
):
  """A zero-byte bundle (a partial/aborted write) is treated as missing and
  recompiled, not served as an empty module."""
  import os
  import app.models as models
  from app.compiler import reconcile_missing_bundles
  app_id = _make_app(client, owner_token)
  live = _bundle_path(db, app_id)
  live.write_bytes(b"")
  assert live.stat().st_size == 0

  await reconcile_missing_bundles(db)

  rebuilt = _bundle_path(db, app_id)
  assert rebuilt.stat().st_size > 0


@pytest.mark.asyncio
async def test_reconcile_missing_bundles_skips_healthy_and_tombstoned(
  client, owner_token, db,
):
  """The sweep recompiles nothing it shouldn't: a healthy app keeps its bundle
  untouched, and a tombstoned (uninstalled) app is not resurrected."""
  import os
  import app.models as models
  from app.compiler import reconcile_missing_bundles
  healthy_id = _make_app(client, owner_token)
  tombstoned_id = _make_app(client, owner_token)
  healthy = _bundle_path(db, healthy_id)
  tombstoned = _bundle_path(db, tombstoned_id)
  before = healthy.read_bytes()
  # Tombstone the second app and delete its bundle — a uninstalled row must not
  # be recompiled back to life.
  row = db.query(models.App).filter(models.App.id == tombstoned_id).first()
  row.deleted_at = __import__("app.timeutil", fromlist=["now_naive_utc"]).now_naive_utc()
  db.commit()
  tombstoned.unlink()

  healed = await reconcile_missing_bundles(db)

  assert healthy_id not in healed
  assert tombstoned_id not in healed
  assert healthy.read_bytes() == before
  assert not tombstoned.exists()


@pytest.mark.asyncio
async def test_reconcile_missing_bundles_isolates_one_apps_failure(
  client, owner_token, db,
):
  """One app whose jsx_source no longer compiles must not block the sweep from
  healing the others — a compile error is logged and skipped, not fatal."""
  import os
  import app.models as models
  from app.compiler import reconcile_missing_bundles
  broken_id = _make_app(client, owner_token)
  good_id = _make_app(client, owner_token)
  broken = _bundle_path(db, broken_id)
  good = _bundle_path(db, good_id)
  broken_row = db.query(models.App).filter(models.App.id == broken_id).first()
  _set_legacy_source(
    broken_row, "export default function App(){ return <div> }",
  )
  good_row = db.query(models.App).filter(models.App.id == good_id).first()
  _set_legacy_source(good_row, good_row.jsx_source)
  db.commit()
  broken.unlink()
  good.unlink()

  healed = await reconcile_missing_bundles(db)

  assert good_id in healed
  assert broken_id not in healed
  assert _bundle_path(db, good_id).stat().st_size > 0
  assert not broken.exists()


# Startup compiler-ABI reconciler — opaque frames can only cold-load offline
# when the installed bundle contains its complete runtime/dependency graph.
# Legacy import-map bundles are rebuilt transactionally from stored source.


@pytest.mark.asyncio
async def test_reconcile_outdated_bundles_recompiles_legacy_bundle(
  client, owner_token, db,
):
  import os
  import app.models as models
  from app.app_compile_contract import COMPILED_RUNTIME_BANNER
  from app.compiler import reconcile_outdated_bundles
  app_id = _make_app(client, owner_token)
  row = db.query(models.App).filter(models.App.id == app_id).first()
  Path(row.compiled_path).unlink()
  legacy = Path(os.environ["DATA_DIR"], "compiled", f"app-{app_id}.js")
  row.compiled_path = str(legacy)
  _set_legacy_source(
    row, "export default function App(){ return <div>ABI_MIGRATED</div> }",
  )
  db.commit()
  # Current ABI but mutable legacy name: this is the old same-ABI crash gap,
  # so path shape alone must force a rebuild from committed source.
  legacy.write_text(
    COMPILED_RUNTIME_BANNER + "\nexport default function Legacy(){}",
    encoding="utf-8",
  )

  migrated = await reconcile_outdated_bundles(db)

  rebuilt_path = _bundle_path(db, app_id)
  rebuilt = rebuilt_path.read_text(encoding="utf-8")
  assert app_id in migrated
  assert rebuilt.startswith(COMPILED_RUNTIME_BANNER)
  assert "ABI_MIGRATED" in rebuilt
  assert rebuilt_path != legacy
  assert not legacy.exists()


@pytest.mark.asyncio
async def test_reconcile_outdated_bundles_recompiles_old_artifact_revision(
  client, owner_token, db,
):
  import app.models as models
  from app.app_compile_contract import COMPILED_RUNTIME_BANNER
  from app.compiler import reconcile_outdated_bundles

  app_id = _make_app(client, owner_token)
  row = db.query(models.App).filter(models.App.id == app_id).first()
  current = Path(row.compiled_path)
  current_bytes = current.read_bytes()
  current_banner = COMPILED_RUNTIME_BANNER.encode("ascii")
  old_banner = b"/* mobius-compiled-runtime-abi:1 */"
  assert current_bytes.startswith(current_banner)
  old_bytes = old_banner + current_bytes[len(current_banner):]
  old_digest = hashlib.sha256(old_bytes).hexdigest()
  old_bundle = current.parent / f"app-{app_id}-{old_digest}.js"
  current.unlink()
  old_bundle.write_bytes(old_bytes)
  row.compiled_path = str(old_bundle)
  _set_legacy_source(
    row,
    "export default function App(){ return <div>REVISION_MIGRATED</div> }",
  )
  db.commit()

  migrated = await reconcile_outdated_bundles(db)

  rebuilt_path = _bundle_path(db, app_id)
  rebuilt = rebuilt_path.read_text(encoding="utf-8")
  assert app_id in migrated
  assert rebuilt.startswith(COMPILED_RUNTIME_BANNER)
  assert "REVISION_MIGRATED" in rebuilt
  assert rebuilt_path != old_bundle
  assert not old_bundle.exists()


@pytest.mark.asyncio
async def test_reconcile_outdated_bundles_skips_current_and_tombstoned(
  client, owner_token, db,
):
  import os
  import app.models as models
  from app.compiler import reconcile_outdated_bundles
  current_id = _make_app(client, owner_token)
  tombstoned_id = _make_app(client, owner_token)
  current = _bundle_path(db, current_id)
  tombstoned = _bundle_path(db, tombstoned_id)
  before = current.read_bytes()
  row = db.query(models.App).filter(models.App.id == tombstoned_id).first()
  row.deleted_at = __import__(
    "app.timeutil", fromlist=["now_naive_utc"],
  ).now_naive_utc()
  db.commit()
  tombstoned.write_text("export default function Legacy(){}", encoding="utf-8")

  migrated = await reconcile_outdated_bundles(db)

  assert current_id not in migrated
  assert tombstoned_id not in migrated
  assert current.read_bytes() == before
  assert tombstoned.read_text(encoding="utf-8") == (
    "export default function Legacy(){}"
  )


@pytest.mark.asyncio
async def test_reconcile_outdated_bundles_isolates_compile_failure(
  client, owner_token, db,
):
  import os
  import app.models as models
  from app.compiler import reconcile_outdated_bundles
  broken_id = _make_app(client, owner_token)
  good_id = _make_app(client, owner_token)
  broken_row = db.query(models.App).filter(models.App.id == broken_id).first()
  good_row = db.query(models.App).filter(models.App.id == good_id).first()
  Path(broken_row.compiled_path).unlink()
  Path(good_row.compiled_path).unlink()
  compiled = Path(os.environ["DATA_DIR"], "compiled")
  broken = compiled / f"app-{broken_id}.js"
  good = compiled / f"app-{good_id}.js"
  broken_row.compiled_path = str(broken)
  good_row.compiled_path = str(good)
  _set_legacy_source(
    broken_row, "export default function App(){ return <div> }",
  )
  _set_legacy_source(
    good_row, "export default function App(){ return <div>ABI_GOOD</div> }",
  )
  db.commit()
  for path in (broken, good):
    path.write_text("export default function Legacy(){}", encoding="utf-8")

  migrated = await reconcile_outdated_bundles(db)

  assert good_id in migrated
  assert broken_id not in migrated
  assert "ABI_GOOD" in _bundle_path(db, good_id).read_text(encoding="utf-8")
  assert broken.read_text(encoding="utf-8") == (
    "export default function Legacy(){}"
  )


def test_reap_orphaned_bundles_keeps_live_and_tombstoned_rows(
  client, owner_token, db,
):
  """Startup cleanup removes crash leftovers, never recoverable app bundles."""
  from app.compiler import publish_public_bundle, reap_orphaned_bundles
  live_id = _make_app(client, owner_token)
  tombstoned_id = _make_app(client, owner_token)
  live = _bundle_path(db, live_id)
  tombstoned = _bundle_path(db, tombstoned_id)
  live_row = db.query(models.App).filter(models.App.id == live_id).first()
  public_live, public_digest = publish_public_bundle(live_id, live)
  live_row.public_bundle_path = str(public_live)
  live_row.public_bundle_digest = public_digest
  row = db.query(models.App).filter(models.App.id == tombstoned_id).first()
  row.deleted_at = __import__(
    "app.timeutil", fromlist=["now_naive_utc"],
  ).now_naive_utc()
  db.commit()
  compiled = live.parent
  orphan_legacy = compiled / "app-999.js"
  orphan_content = compiled / ("app-999-" + "a" * 64 + ".js")
  orphan_public = compiled / ("public-app-999-" + "b" * 64 + ".js")
  unrelated = compiled / "app-helper.js"
  orphan_legacy.write_text("legacy", encoding="utf-8")
  orphan_content.write_text("orphan", encoding="utf-8")
  orphan_public.write_text("orphan public", encoding="utf-8")
  unrelated.write_text("not an app bundle", encoding="utf-8")

  removed = set(reap_orphaned_bundles(db))

  assert live.is_file()
  assert public_live.is_file()
  assert tombstoned.is_file()
  assert str(orphan_legacy) in removed
  assert str(orphan_content) in removed
  assert str(orphan_public) in removed
  assert not orphan_legacy.exists()
  assert not orphan_content.exists()
  assert not orphan_public.exists()
  assert unrelated.is_file()


def test_purge_app_bundles_is_scoped_to_exact_numeric_id(
  client, owner_token, db,
):
  """Hard-delete cleanup removes every generation without matching id prefixes."""
  from app.compiler import publish_public_bundle, purge_app_bundles
  first_id = _make_app(client, owner_token)
  second_id = _make_app(client, owner_token)
  first = _bundle_path(db, first_id)
  second = _bundle_path(db, second_id)
  first_public, _ = publish_public_bundle(first_id, first)
  second_public, _ = publish_public_bundle(second_id, second)
  legacy = first.parent / f"app-{first_id}.js"
  extra = first.parent / f"app-{first_id}-{'b' * 64}.js"
  legacy.write_text("legacy", encoding="utf-8")
  extra.write_text("orphan", encoding="utf-8")

  purge_app_bundles(first_id)

  assert not first.exists()
  assert not legacy.exists()
  assert not extra.exists()
  assert not first_public.exists()
  assert second.is_file()
  assert second_public.is_file()


def test_owned_bundle_path_canonicalizes_equivalent_stored_path(
  client, owner_token, db,
):
  """Equivalent path spellings compare equal and cannot delete the live file."""
  from app.compiler import owned_bundle_path
  app_id = _make_app(client, owner_token)
  current = _bundle_path(db, app_id)
  aliased = current.parent / "unused" / ".." / current.name

  assert owned_bundle_path(app_id, aliased) == current
  assert owned_bundle_path(app_id + 1, aliased) is None


def test_install_publication_reuses_canonical_equivalent_without_cleanup(
  client, owner_token, db,
):
  """An equivalent stored spelling cannot schedule the live file for removal."""
  from app.install import _publish_install_bundle
  app_id = _make_app(client, owner_token)
  row = db.query(models.App).filter(models.App.id == app_id).first()
  current = Path(row.compiled_path)
  row.compiled_path = str(current.parent / "unused" / ".." / current.name)
  staged = current.parent / f"app-{app_id}.js.staging"
  staged.write_bytes(current.read_bytes())
  rollback_actions = []
  commit_actions = []

  published = _publish_install_bundle(
    row, staged, rollback_actions, commit_actions,
  )

  assert published == current
  assert current.is_file()
  assert not staged.exists()
  assert rollback_actions == []
  assert commit_actions == []


def test_publish_staged_bundle_rejects_another_apps_staging_file():
  """A caller cannot publish or consume a staging file owned by another id."""
  from app.compiler import _compiled_dir, publish_staged_bundle
  foreign = _compiled_dir() / "app-42.js.staging"
  foreign.write_text("foreign", encoding="utf-8")

  with pytest.raises(ValueError, match="does not match the app id"):
    publish_staged_bundle(41, foreign)

  assert foreign.read_text(encoding="utf-8") == "foreign"


def test_entry_source_path_honors_safe_manifest_entry_and_blocks_escape(
  tmp_path,
):
  from types import SimpleNamespace
  from app.compiler import _entry_source_path
  source = tmp_path / "custom-entry"
  source.mkdir()
  manifest = source / "mobius.json"
  manifest.write_text('{"entry":"app.jsx"}', encoding="utf-8")
  app = SimpleNamespace(source_dir=str(source))

  assert _entry_source_path(app) == source / "app.jsx"

  manifest.write_text('{"entry":"../escape.jsx"}', encoding="utf-8")
  assert _entry_source_path(app) == source / "index.jsx"


def test_create_app_compiles_relative_source_import(client, owner_token):
  """A real source_dir compile lets index.jsx import sibling modules."""
  import os
  data_dir = os.environ["DATA_DIR"]
  src = os.path.join(data_dir, "apps", "modular-create")
  os.makedirs(src, exist_ok=True)
  with open(os.path.join(src, "Widget.jsx"), "w", encoding="utf-8") as f:
    f.write("export function Widget(){ return <span>MODULAR_WIDGET</span> }")
  jsx = (
    "import { Widget } from './Widget.jsx';\n"
    "export default function App(){ return <Widget /> }"
  )
  headers = {"Authorization": f"Bearer {owner_token}"}
  write_local_source(src, name="modular-create", description="x", jsx_source=jsx)
  r = client.post("/api/apps/apply", json={"source_dir": src}, headers=headers)
  assert r.status_code == 200, r.text
  app_id = r.json()["app"]["id"]
  from app.database import SessionLocal
  session = SessionLocal()
  try:
    live = _bundle_path(session, app_id)
  finally:
    session.close()
  assert "MODULAR_WIDGET" in live.read_text(encoding="utf-8")
  assert open(os.path.join(src, "index.jsx"), encoding="utf-8").read() == jsx


def test_create_app_publishes_content_bundle_without_staging(
  client, owner_token, db,
):
  """Fresh create commits only after its immutable artifact exists."""
  import os
  app_id = _make_app(client, owner_token)
  live = _bundle_path(db, app_id)
  assert live.is_file()
  assert live.name.startswith(f"app-{app_id}-")
  assert not Path(
    os.environ["DATA_DIR"], "compiled", f"app-{app_id}.js.staging",
  ).exists()


# -- move (rename) route -------------------------------------------------


def test_move_renames_file(client, auth, owner_token):
  """A move relocates a file; the source is gone and the dest has the body."""
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/old.json", json={"k": 1}, headers=auth,
  )
  r = client.post(
    f"/api/storage/apps/{app_id}/move",
    json={"from": "old.json", "to": "renamed.json"},
    headers=auth,
  )
  assert r.status_code == 204
  assert client.get(
    f"/api/storage/apps/{app_id}/old.json", headers=auth
  ).status_code == 404
  assert client.get(
    f"/api/storage/apps/{app_id}/renamed.json", headers=auth
  ).json() == {"k": 1}


def test_move_into_new_folder_creates_parents(client, auth, owner_token):
  """Moving into a not-yet-existing folder creates the parent dirs."""
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/note.json", json={"k": 1}, headers=auth,
  )
  r = client.post(
    f"/api/storage/apps/{app_id}/move",
    json={"from": "note.json", "to": "archive/2026/note.json"},
    headers=auth,
  )
  assert r.status_code == 204
  assert client.get(
    f"/api/storage/apps/{app_id}/archive/2026/note.json", headers=auth
  ).json() == {"k": 1}


def test_move_missing_source_404(client, auth, owner_token):
  """A move whose source doesn't exist is a clean 404."""
  app_id = _make_app(client, owner_token)
  r = client.post(
    f"/api/storage/apps/{app_id}/move",
    json={"from": "nope.json", "to": "x.json"},
    headers=auth,
  )
  assert r.status_code == 404


def test_move_existing_destination_409(client, auth, owner_token):
  """A move onto an existing destination is rejected, not a silent clobber."""
  app_id = _make_app(client, owner_token)
  client.put(f"/api/storage/apps/{app_id}/a.json", json={"k": 1}, headers=auth)
  client.put(f"/api/storage/apps/{app_id}/b.json", json={"k": 2}, headers=auth)
  r = client.post(
    f"/api/storage/apps/{app_id}/move",
    json={"from": "a.json", "to": "b.json"},
    headers=auth,
  )
  assert r.status_code == 409
  # Both files survive untouched.
  assert client.get(
    f"/api/storage/apps/{app_id}/a.json", headers=auth
  ).json() == {"k": 1}
  assert client.get(
    f"/api/storage/apps/{app_id}/b.json", headers=auth
  ).json() == {"k": 2}


def test_move_rejects_traversal(client, auth, owner_token):
  """A move whose `to` escapes the app tree via `..` is rejected with 400.

  The destination would resolve outside /data/apps/<id>; `_resolve`'s
  traversal + containment check rejects it before any file is touched, so
  the move can't be used to write into a sibling app or the host fs.
  """
  app_id = _make_app(client, owner_token)
  client.put(f"/api/storage/apps/{app_id}/x.json", json={"k": 1}, headers=auth)
  r = client.post(
    f"/api/storage/apps/{app_id}/move",
    json={"from": "x.json", "to": "../../escape.json"},
    headers=auth,
  )
  assert r.status_code == 400
  # The source is untouched by the rejected move.
  assert client.get(
    f"/api/storage/apps/{app_id}/x.json", headers=auth
  ).json() == {"k": 1}


def test_move_rejects_traversal_in_source(client, auth, owner_token):
  """A move whose `from` escapes the app tree via `..` is rejected with 400."""
  app_id = _make_app(client, owner_token)
  r = client.post(
    f"/api/storage/apps/{app_id}/move",
    json={"from": "../../etc/hostname", "to": "stolen.txt"},
    headers=auth,
  )
  assert r.status_code == 400


def test_move_folder_into_itself_is_rejected_cleanly(client, auth, owner_token):
  """A folder moved beneath itself is a 400 and leaves no stray folders."""
  app_id = _make_app(client, owner_token)
  client.put(f"/api/storage/apps/{app_id}/a/x.json", json={"k": 1}, headers=auth)
  for target in ("a/b", "a/b/c"):
    r = client.post(
      f"/api/storage/apps/{app_id}/move",
      json={"from": "a", "to": target},
      headers=auth,
    )
    assert r.status_code == 400
  listing = client.get(f"/api/storage/apps-list/{app_id}/a", headers=auth).json()
  assert [entry["name"] for entry in listing["entries"]] == ["x.json"]


def test_move_beneath_a_file_is_rejected_cleanly(client, auth, owner_token):
  """A destination whose parent is a file is a 400 and the source stays put."""
  app_id = _make_app(client, owner_token)
  client.put(f"/api/storage/apps/{app_id}/a.json", json={"k": 1}, headers=auth)
  client.put(f"/api/storage/apps/{app_id}/b.json", json={"k": 2}, headers=auth)
  r = client.post(
    f"/api/storage/apps/{app_id}/move",
    json={"from": "b.json", "to": "a.json/nested/b.json"},
    headers=auth,
  )
  assert r.status_code == 400
  assert r.json()["detail"]["code"] == "parent_is_file"
  assert client.get(
    f"/api/storage/apps/{app_id}/b.json", headers=auth
  ).json() == {"k": 2}


def test_write_beneath_a_file_is_rejected_cleanly(client, auth, owner_token):
  """Writing `file.json/child.json` is a 400, not a server error."""
  app_id = _make_app(client, owner_token)
  client.put(f"/api/storage/apps/{app_id}/a.json", json={"k": 1}, headers=auth)
  r = client.put(
    f"/api/storage/apps/{app_id}/a.json/child.json", json={"k": 2}, headers=auth,
  )
  assert r.status_code == 400
  assert r.json()["detail"]["code"] == "parent_is_file"
  assert client.get(
    f"/api/storage/apps/{app_id}/a.json", headers=auth
  ).json() == {"k": 1}


# -- recursive folder delete --------------------------------------------


def test_delete_folder_removes_contents(client, auth, owner_token):
  """Deleting a folder removes it and every file beneath it."""
  app_id = _make_app(client, owner_token)
  client.put(
    f"/api/storage/apps/{app_id}/docs/a.json", json={"k": 1}, headers=auth,
  )
  client.put(
    f"/api/storage/apps/{app_id}/docs/sub/b.json", json={"k": 2}, headers=auth,
  )
  r = client.delete(f"/api/storage/apps/{app_id}/folder/docs", headers=auth)
  assert r.status_code == 204
  # Everything under docs/ is gone.
  assert client.get(
    f"/api/storage/apps/{app_id}/docs/a.json", headers=auth
  ).status_code == 404
  assert client.get(
    f"/api/storage/apps/{app_id}/docs/sub/b.json", headers=auth
  ).status_code == 404
  # The folder itself no longer lists.
  listing = client.get(
    f"/api/storage/apps-list/{app_id}/", headers=auth
  ).json()
  assert all(e["name"] != "docs" for e in listing["entries"])


def test_delete_folder_missing_404(client, auth, owner_token):
  """Deleting a folder that doesn't exist is a clean 404."""
  app_id = _make_app(client, owner_token)
  r = client.delete(f"/api/storage/apps/{app_id}/folder/nope", headers=auth)
  assert r.status_code == 404


def test_delete_folder_rejects_file_path(client, auth, owner_token):
  """The recursive route refuses a FILE path (use the per-file DELETE)."""
  app_id = _make_app(client, owner_token)
  client.put(f"/api/storage/apps/{app_id}/file.json", json={"k": 1}, headers=auth)
  r = client.delete(f"/api/storage/apps/{app_id}/folder/file.json", headers=auth)
  assert r.status_code == 400
  # The file survives the rejected folder-delete.
  assert client.get(
    f"/api/storage/apps/{app_id}/file.json", headers=auth
  ).json() == {"k": 1}


def test_delete_folder_rejects_traversal(client, auth, owner_token):
  """A recursive delete with a `..` path is rejected with 400 — no rmtree
  outside the app's own storage tree.

  The `..` segments are percent-encoded so the HTTP client doesn't
  normalize them away before the request leaves; the server decodes them
  back to literal `..` parts, which `_resolve` rejects.
  """
  app_id = _make_app(client, owner_token)
  r = client.delete(
    f"/api/storage/apps/{app_id}/folder/%2e%2e/%2e%2e/etc", headers=auth,
  )
  assert r.status_code == 400



def test_app_storage_plain_and_versioned_reads_share_one_cas_etag(
  client, auth, owner_token,
):
  app_id = _make_app(client, owner_token)
  assert client.put(
    f"/api/storage/apps/{app_id}/cas.json", json={"v": 1}, headers=auth,
  ).status_code == 204

  plain = client.get(f"/api/storage/apps/{app_id}/cas.json", headers=auth)
  assert plain.status_code == 200
  assert plain.headers.get("etag")
  assert plain.headers.get("cache-control") == "no-store"

  versioned = client.get(
    f"/api/storage/apps/{app_id}/cas.json",
    headers={**auth, "X-Mobius-Version": "1"},
  )
  assert versioned.status_code == 200
  assert versioned.headers.get("etag") == plain.headers.get("etag")
  assert versioned.headers.get("cache-control") == "no-store"


def test_streamed_app_storage_read_cannot_poison_later_cas(
  client, auth, owner_token,
):
  app_id = _make_app(client, owner_token)
  path = f"/api/storage/apps/{app_id}/large-state.json"
  document = {"samples": "a" * (storage_routes._INLINE_READ_MAX + 1)}
  assert client.put(path, json=document, headers=auth).status_code == 204

  # This crosses _INLINE_READ_MAX and therefore uses FileResponse—the exact
  # branch that gave Beat Machine a second, incompatible transport ETag.
  plain = client.get(path, headers=auth)
  versioned = client.get(path, headers={**auth, "X-Mobius-Version": "1"})
  assert plain.status_code == versioned.status_code == 200
  assert plain.headers["etag"] == versioned.headers["etag"]
  assert plain.headers["cache-control"] == "no-store"

  saved = client.put(
    path,
    json={"samples": document["samples"], "saved": True},
    headers={**auth, "If-Match": plain.headers["etag"]},
  )
  assert saved.status_code == 204
  assert client.get(path, headers=auth).json()["saved"] is True


def test_app_storage_if_match_conflict_412_and_unconditional_put_unchanged(client, auth, owner_token):
  app_id = _make_app(client, owner_token)
  path = f"/api/storage/apps/{app_id}/cas-write.json"
  assert client.put(path, json={"v": 1}, headers=auth).status_code == 204
  version = client.get(path, headers={**auth, "X-Mobius-Version": "1"}).headers["etag"]

  ok = client.put(path, json={"v": 2}, headers={**auth, "If-Match": version})
  assert ok.status_code == 204
  assert ok.headers.get("etag")

  stale = client.put(path, json={"v": 3}, headers={**auth, "If-Match": version})
  assert stale.status_code == 412
  assert client.get(path, headers=auth).json() == {"v": 2}

  unconditional = client.put(path, json={"v": 4}, headers=auth)
  assert unconditional.status_code == 204
  assert "etag" not in {k.lower() for k in unconditional.headers.keys()}
  assert client.get(path, headers=auth).json() == {"v": 4}


def test_app_storage_if_match_tolerates_proxy_encoding_suffix(client, auth, owner_token):
  # A transcoding reverse proxy (Caddy `encode`) rewrites the ETag it forwards
  # so the tag stays unique per content-encoding — a strong `"<tok>"` becomes
  # `"<tok>-gzip"`. The client echoes that suffixed tag back in If-Match, so a
  # strong string compare would 412 every CAS write to a resource whose GET got
  # compressed. The server must strip the suffix and still match.
  app_id = _make_app(client, owner_token)
  path = f"/api/storage/apps/{app_id}/proxy-cas.json"
  assert client.put(path, json={"v": 1}, headers=auth).status_code == 204
  version = client.get(path, headers={**auth, "X-Mobius-Version": "1"}).headers["etag"]

  gzip_tag = version[:-1] + '-gzip"'
  ok = client.put(path, json={"v": 2}, headers={**auth, "If-Match": gzip_tag})
  assert ok.status_code == 204
  assert client.get(path, headers=auth).json() == {"v": 2}

  # `If-Match: *` means "any current representation exists" (RFC 9110) — the file
  # is present, so the write proceeds.
  assert client.put(
    path, json={"v": 3}, headers={**auth, "If-Match": "*"}
  ).status_code == 204
  assert client.get(path, headers=auth).json() == {"v": 3}

  # A weak validator never strong-matches (If-Match is a strong comparison), and
  # a genuinely stale tag conflicts — the normalization must not over-match.
  fresh = client.get(path, headers={**auth, "X-Mobius-Version": "1"}).headers["etag"]
  assert client.put(
    path, json={"v": 9}, headers={**auth, "If-Match": "W/" + fresh}
  ).status_code == 412
  assert client.put(
    path, json={"v": 9}, headers={**auth, "If-Match": '"deadbeef-1-gzip"'}
  ).status_code == 412
  assert client.get(path, headers=auth).json() == {"v": 3}


def test_etag_matches_normalizes_proxy_transforms():
  from app.storage_io import etag_matches

  token = '"18be2bdc61e90a77-660"'
  assert etag_matches(token, token)
  assert etag_matches(token, '"18be2bdc61e90a77-660-gzip"')
  assert etag_matches(token, '"18be2bdc61e90a77-660-br"')
  assert etag_matches(token, '  "18be2bdc61e90a77-660-gzip"  ')
  assert etag_matches(token, "*")  # RFC: matches any existing representation
  assert etag_matches(token, f'"stale-0", {token[:-1]}-zstd"')  # comma, 2nd matches
  assert not etag_matches(token, 'W/"18be2bdc61e90a77-660"')  # weak never matches
  assert not etag_matches(token, 'W/"18be2bdc61e90a77-660-gzip"')  # weak + suffix
  assert not etag_matches(token, '"18be2bdc61e90a77-661"')
  assert not etag_matches(token, '"18be2bdc61e90a77-660-lol"')


def test_app_storage_if_none_match_create_if_absent(client, auth, owner_token):
  app_id = _make_app(client, owner_token)
  path = f"/api/storage/apps/{app_id}/created-once.json"

  first = client.put(path, json={"v": 1}, headers={**auth, "If-None-Match": "*"})
  assert first.status_code == 204
  assert first.headers.get("etag")

  second = client.put(path, json={"v": 2}, headers={**auth, "If-None-Match": "*"})
  assert second.status_code == 412
  assert client.get(path, headers=auth).json() == {"v": 1}


def test_app_reads_only_allowlisted_shared_paths(client, auth, owner_token):
  """An app token reads skills and self-reminders, never other shared data.

  Agents write credentials anywhere under /data/shared, so the app gate is an
  allowlist rather than a list of known-secret roots. Owner reads are unchanged.
  """
  app_id = _make_app(client, owner_token)
  token = client.post(
    "/api/auth/app-token",
    json={"app_id": app_id},
    headers={"Authorization": f"Bearer {owner_token}"},
  ).json()["token"]
  app_auth = {"Authorization": f"Bearer {token}"}
  shared = Path(get_settings().data_dir) / "shared"
  for rel in (
    "connect/outbound/config.json",
    "vendor/token",
    "vendor/.env",
    "theme.css",
    "skills/cron.md",
    "self-reminders.jsonl",
  ):
    (shared / rel).parent.mkdir(parents=True, exist_ok=True)
    (shared / rel).write_text("x", encoding="utf-8")
  repo = shared / "vendor" / "repository"
  subprocess.run(
    ["git", "init", "-b", "main", str(repo)], check=True, capture_output=True,
  )
  (repo / "token").write_text("x", encoding="utf-8")
  subprocess.run(["git", "-C", str(repo), "add", "token"], check=True)
  subprocess.run(
    ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
     "commit", "-m", "i"],
    check=True, capture_output=True,
  )
  revision = subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
    capture_output=True, text=True,
  ).stdout.strip()

  denied = (
    "/api/storage/shared/connect/outbound/config.json",
    "/api/storage/shared/%2E/connect/outbound/config.json",
    "/api/storage/shared/vendor/token",
    "/api/storage/shared/vendor/.env",
    "/api/storage/shared/theme.css",
    "/api/storage/shared-list/",
    "/api/storage/shared-list/vendor",
    "/api/storage/shared-list/connect/outbound",
    f"/api/storage/shared-git/vendor/repository?revision={revision}&file=token",
  )
  for path in denied:
    assert client.get(path, headers=app_auth).status_code == 403, path
    assert client.get(path, headers=auth).status_code == 200, path
  for path in (
    "/api/storage/shared/skills/cron.md",
    "/api/storage/shared-list/skills",
    "/api/storage/shared/self-reminders.jsonl",
  ):
    assert client.get(path, headers=app_auth).status_code == 200, path


def test_full_size_content_pages_deliver_every_body_in_few_requests(
  client, auth, owner_token, monkeypatch,
):
  """A large collection listed at the maximum page size loses no content.

  The byte budget splits it into a few budget-sized pages; each eligible
  record carries its body on exactly one page, and non-JSON siblings still
  appear as metadata.
  """
  app_id = _make_app(client, owner_token)
  records_dir = Path(get_settings().data_dir) / "apps" / str(app_id) / "ledger"
  records_dir.mkdir(parents=True)
  for index in range(60):
    (records_dir / f"r{index:03d}.json").write_text(
      json.dumps({"id": index, "pad": "x" * 200}),
    )
    (records_dir / f"r{index:03d}.diff").write_text("diff")
  one = (records_dir / "r000.json").stat().st_size
  monkeypatch.setattr(storage_routes, "_LIST_CONTENT_PAGE_MAX", one * 25)

  seen, pages, cursor = {}, 0, None
  while True:
    query = "limit=500&include_content=true" + (
      f"&cursor={cursor}" if cursor else ""
    )
    body = client.get(
      f"/api/storage/apps-list/{app_id}/ledger?{query}", headers=auth,
    ).json()
    pages += 1
    for entry in body["entries"]:
      assert entry["name"] not in seen
      seen[entry["name"]] = entry
    cursor = body["next_cursor"]
    if not cursor:
      break

  assert pages == 3
  assert len(seen) == 120
  bodies = [e for name, e in seen.items() if name.endswith(".json")]
  assert all("content" in entry for entry in bodies)
  assert sorted(entry["content"]["id"] for entry in bodies) == list(range(60))
  assert all(
    "content" not in entry for name, entry in seen.items()
    if name.endswith(".diff")
  )


def test_overlong_path_name_is_rejected_without_creating_folders(
  client, auth, owner_token,
):
  """A name past the 255-byte filesystem limit is a 400, not a 500."""
  app_id = _make_app(client, owner_token)
  r = client.put(
    f"/api/storage/apps/{app_id}/fresh/{'a' * 300}.json", json={}, headers=auth,
  )
  assert r.status_code == 400
  listing = client.get(f"/api/storage/apps-list/{app_id}/", headers=auth).json()
  assert [entry["name"] for entry in listing["entries"]] == []


@pytest.mark.parametrize("raw", [
  b'{"value":NaN}', b'{"value":Infinity}', b'{"value":-Infinity}',
  b'{"value":1e309}', b'{"value":"\\ud800"}',
])
def test_content_listing_isolates_json_that_cannot_be_emitted_as_utf8(
  client, auth, owner_token, raw,
):
  app_id = _make_app(client, owner_token)
  root = Path(get_settings().data_dir) / "apps" / str(app_id) / "records"
  root.mkdir(parents=True)
  (root / "a-invalid.json").write_bytes(raw)
  (root / "b-healthy.json").write_text('{"value":"healthy"}')
  (root / "c-next.json").write_text('{"value":"next"}')

  url = f"/api/storage/apps-list/{app_id}/records?include_content=true&limit=2"
  response = client.get(url, headers=auth)
  assert response.status_code == 200
  page = response.json()
  assert [entry["name"] for entry in page["entries"]] == [
    "a-invalid.json", "b-healthy.json",
  ]
  assert "content" not in page["entries"][0]
  assert page["entries"][1]["content"] == {"value": "healthy"}
  assert page["next_cursor"]
  remaining = client.get(
    url + "&cursor=" + page["next_cursor"], headers=auth,
  ).json()
  assert remaining["entries"][0]["content"] == {"value": "next"}
  assert remaining["next_cursor"] is None


def test_inline_storage_read_version_belongs_to_returned_bytes(
  client, auth, owner_token, monkeypatch,
):
  app_id = _make_app(client, owner_token)
  url = f"/api/storage/apps/{app_id}/race.json"
  assert client.put(url, json={"value": "original"}, headers=auth).status_code == 204
  target = Path(get_settings().data_dir) / "apps" / str(app_id) / "race.json"
  original_token = storage_routes.file_version_token(target)
  serve = storage_routes._serve_file

  def serve_then_replace(*args, **kwargs):
    response = serve(*args, **kwargs)
    storage_routes.atomic_write(target, '{"value":"concurrent"}')
    return response

  monkeypatch.setattr(storage_routes, "_serve_file", serve_then_replace)
  response = client.get(url, headers=auth)
  assert response.status_code == 200
  assert response.json() == {"value": "original"}
  assert response.headers["etag"] == original_token
  stale_save = client.put(
    url, json={"value": "stale edit"},
    headers={**auth, "If-Match": response.headers["etag"]},
  )
  assert stale_save.status_code == 412
  assert json.loads(target.read_text()) == {"value": "concurrent"}


@pytest.mark.parametrize("range_header", [None, "bytes=0-3", "bytes=0-1,4-5"])
def test_streamed_storage_read_pins_version_through_replacement(
  client, auth, owner_token, monkeypatch, range_header,
):
  from starlette.responses import FileResponse

  app_id = _make_app(client, owner_token)
  url = f"/api/storage/apps/{app_id}/race.bin"
  original = b"original binary data"
  assert client.put(
    url, content=original,
    headers={**auth, "Content-Type": "application/octet-stream"},
  ).status_code == 204
  target = Path(get_settings().data_dir) / "apps" / str(app_id) / "race.bin"
  original_token = storage_routes.file_version_token(target)
  serve = FileResponse.__call__

  async def replace_before_streaming(response, scope, receive, send):
    storage_routes.atomic_write(target, b"concurrent binary data")
    await serve(response, scope, receive, send)

  monkeypatch.setattr(FileResponse, "__call__", replace_before_streaming)
  response = client.get(
    url, headers={**auth, **({"Range": range_header} if range_header else {})},
  )
  assert response.headers["etag"] == original_token
  if range_header is None:
    assert response.status_code == 200
    assert response.content == original
  elif "," not in range_header:
    assert response.status_code == 206
    assert response.content == original[:4]
    assert response.headers["content-range"] == f"bytes 0-3/{len(original)}"
  else:
    assert response.status_code == 206
    assert b"\r\nor\r\n" in response.content
    assert b"\r\nin\r\n" in response.content
  assert int(response.headers["content-length"]) == len(response.content)
  assert target.read_bytes() == b"concurrent binary data"
