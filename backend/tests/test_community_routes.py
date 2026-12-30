from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from PIL import Image

from app import community_publish, github_app_source, models
from app.deps import Principal
from app.routes import community

# The owner's own session publishes without a grant (store_owner_grants); these tests call the route directly.
OWNER_HANDS = Principal(owner=SimpleNamespace(id=1, token_epoch=0), app_id=None, scope="owner")


def _publish_as_owner(*args, **kwargs):
  return community.publish_local_app_to_github(*args, principal=OWNER_HANDS, **kwargs)


def _png() -> bytes:
  output = io.BytesIO()
  Image.new("RGB", (8, 8), (40, 90, 180)).save(output, format="PNG")
  return output.getvalue()


@pytest.fixture(autouse=True)
def _clean_publication_journal():
  shutil.rmtree(community_publish._journal_root(), ignore_errors=True)
  yield
  shutil.rmtree(community_publish._journal_root(), ignore_errors=True)


def _local_app(db):
  app = models.App(
    id=42,
    slug="pocket-list",
    name="Pocket List",
    description="A small shared list.",
    jsx_source="export default function App() { return null }",
    compiled_path="/tmp/pocket-list.js",
    source_dir="/data/apps/pocket-list",
  )
  db.add(app)
  db.commit()
  return app


@pytest.mark.asyncio
async def test_store_inherits_only_sanitized_local_github_identity(monkeypatch):
  monkeypatch.setattr(community.github_auth, "read_state", lambda: {
    "token": "must-never-cross-the-route",
    "login": "octo-owner",
    "scopes": ["repo", "workflow"],
    "device_code": "also-private",
  })

  assert await community.community_github_status(None) == {
    "connected": True,
    "login": "octo-owner",
    "capabilities": {"store_confirm": True},
  }


@pytest.mark.asyncio
async def test_store_github_identity_is_empty_when_contribute_is_disconnected(monkeypatch):
  monkeypatch.setattr(community.github_auth, "read_state", lambda: None)

  assert await community.community_github_status(None) == {
    "connected": False,
    "login": "",
    "capabilities": {"store_confirm": True},
  }


def test_store_github_surface_requires_both_app_grants(
  client, db, owner_token, monkeypatch,
):
  from test_app_fixtures import mint_app_token

  app = models.App(
    name="Store-shaped caller",
    description="",
    jsx_source="export default function App() { return null }",
    source_dir="/tmp/store-shaped-caller",
    slug="store-shaped-caller",
    manifest_url="https://example.test/store-shaped-caller/mobius.json",
    cross_app_access="none",
    share_with_apps="none",
    offline_capable=False,
    manage_apps=True,
    github_access=False,
  )
  db.add(app)
  db.commit()
  token = mint_app_token(app.id)
  headers = {"Authorization": f"Bearer {token}"}

  missing_github = client.get("/api/community/github-status", headers=headers)
  assert missing_github.status_code == 403
  assert "github_access" in missing_github.json()["detail"]

  app.github_access = True
  app.manage_apps = False
  db.commit()
  missing_store = client.get("/api/community/github-status", headers=headers)
  assert missing_store.status_code == 403
  assert "manage_apps" in missing_store.json()["detail"]

  app.manage_apps = True
  db.commit()
  monkeypatch.setattr(community.github_auth, "read_state", lambda: {
    "token": "private", "login": "octo-owner",
  })
  ready = client.get("/api/community/github-status", headers=headers)
  assert ready.status_code == 200
  assert ready.json() == {"connected": True, "login": "octo-owner", "capabilities": {"store_confirm": True}}


@pytest.mark.asyncio
async def test_local_publication_preview_is_bound_to_the_accepted_listing(
  monkeypatch,
):
  app = SimpleNamespace(
    id=42,
    slug="pocket-list",
    name="Pocket List",
    source_dir="/data/apps/pocket-list",
    updated_at="2026-08-27 12:00:00",
    icon_png=None,
    icon_override_png=None,
  )

  class Query:
    def filter(self, *_):
      return self

    def first(self):
      return app

  class DB:
    def query(self, *_):
      return Query()

  @asynccontextmanager
  async def source_lock(_):
    yield

  listing = {
    "tagline": "Small and exact.",
    "description": "The accepted listing.",
    "icon": "icon.png",
    "hero": None,
    "screenshots": [{
      "src": "static/store/screen.png",
      "alt": "Pocket List's main screen.",
    }],
  }
  files = [{"path": "mobius.json", "content_base64": "e30="}]
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(
    community, "read_public_snapshot", lambda _: ("a" * 40, files, []),
  )
  review = {
    "ready": True,
    "checklist": [
      {"id": item, "done": True, "code": "", "message": ""}
      for item in ("details", "icon", "tagline", "description", "screenshots", "hero")
    ],
    "listing": listing,
    "draft": {**listing, "hero": ""},
    "license_options": [{"spdx": "MIT", "name": "MIT License"}],
  }
  monkeypatch.setattr(
    community, "store_listing_review", lambda value, problems, **_: review,
  )

  preview = await community.preview_local_app_publication(42, DB(), None)

  assert preview["accepted_commit"] == "a" * 40
  assert preview["repository_name"] == "pocket-list"
  accepted_base = (
    "/api/community/publications/github/preview/assets/42/"
    + "a" * 40
    + "/"
  )
  assert preview["icon_url"] == accepted_base + "icon.png"
  assert preview["asset_root"] == accepted_base
  assert preview["ready"] is True
  assert preview["listing"] is listing
  assert preview["license_options"] is review["license_options"]


@pytest.mark.asyncio
async def test_publication_preview_asset_serves_commit_bound_bytes(monkeypatch):
  app = SimpleNamespace(id=42, source_dir="/data/apps/pocket-list")

  class Query:
    def filter(self, *_):
      return self

    def first(self):
      return app

  class DB:
    def query(self, *_):
      return Query()

  @asynccontextmanager
  async def source_lock(_):
    yield

  seen = {}

  # JPEG bytes behind a .png name: the type follows the bytes, not the name.
  jpeg = io.BytesIO()
  Image.new("RGB", (8, 8), (1, 2, 3)).save(jpeg, format="JPEG")

  def exact_asset(value, commit, path):
    seen.update(app=value, commit=commit, path=path)
    return jpeg.getvalue()

  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(community, "read_public_store_asset_bytes", exact_asset)
  response = await community.preview_local_app_publication_asset(
    42, "a" * 40, "static/store/screen.png", DB(),
  )

  assert response.body == jpeg.getvalue()
  assert response.media_type == "image/jpeg"
  assert response.headers["cache-control"] == "private, max-age=31536000, immutable"
  assert seen == {
    "app": app,
    "commit": "a" * 40,
    "path": "static/store/screen.png",
  }


@pytest.mark.asyncio
async def test_publication_lifecycle_reads_through_identity_broker(db, monkeypatch):
  captured = {}

  async def fake_request(method, path, **kwargs):
    captured.update(method=method, path=path, **kwargs)
    return {"items": []}, 200, {}

  monkeypatch.setattr(community, "_broker_result", fake_request)
  response = await community.list_community_publications(100, 0, db, None)

  assert response.status_code == 200
  assert captured == {
    "method": "GET",
    "path": "/v1/community/publications",
    "params": {"limit": 100, "offset": 0},
  }


def test_app_listing_forwards_only_known_registry_rankings(monkeypatch):
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from app.deps import get_owner_or_app_with_manage_apps

  forwarded = []

  async def fake_request(method, path, **kwargs):
    forwarded.append((method, path, kwargs["params"]))
    return {"items": [], "sort": kwargs["params"]["sort"] or "updated"}

  monkeypatch.setattr(community, "_request", fake_request)
  app = FastAPI()
  app.include_router(community.router)
  app.dependency_overrides[get_owner_or_app_with_manage_apps] = lambda: SimpleNamespace()
  client = TestClient(app)

  assert client.get("/api/community/apps?sort=trending&limit=12").status_code == 200
  assert client.get("/api/community/apps").status_code == 200
  assert client.get("/api/community/apps?sort=updated").status_code == 200
  assert client.get("/api/community/apps?sort=rating").status_code == 422
  assert client.get("/api/community/apps?category=productivity").status_code == 200
  assert client.get("/api/community/apps?category=Not%20A%20Slug").status_code == 422
  assert forwarded == [
    ("GET", "/v1/community/apps",
     {"q": "", "limit": 12, "offset": 0, "sort": "trending", "category": None}),
    ("GET", "/v1/community/apps",
     {"q": "", "limit": 50, "offset": 0, "sort": None, "category": None}),
    ("GET", "/v1/community/apps",
     {"q": "", "limit": 50, "offset": 0, "sort": None, "category": None}),
    ("GET", "/v1/community/apps",
     {"q": "", "limit": 50, "offset": 0, "sort": None, "category": "productivity"}),
  ]


@pytest.mark.asyncio
async def test_review_routes_forward_account_review_payload_and_list(
  monkeypatch,
):
  calls = []

  async def fake_request(method, path, **kwargs):
    calls.append((method, path, kwargs))
    return SimpleNamespace(status_code=200)

  monkeypatch.setattr(community, "_request", fake_request)
  owner = SimpleNamespace()
  review = community.ReviewIn(stars=5, review_text="Clear and useful.")

  await community.set_community_review(
    "app_12345678", review, owner, "review:1234567890abcdef",
  )
  await community.list_community_reviews(
    "app_12345678", owner,
  )

  assert calls == [
    (
      "PUT",
      "/v1/community/apps/app_12345678/review",
      {
        "body": {"stars": 5, "review_text": "Clear and useful."},
        "idempotency_key": "review:1234567890abcdef",
      },
    ),
    (
      "GET",
      "/v1/community/apps/app_12345678/reviews",
      {},
    ),
  ]


def _commit(repo, message):
  subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
  subprocess.run(
    ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
     "commit", "-qm", message], check=True, capture_output=True,
  )
  return subprocess.run(
    ["git", "-C", str(repo), "rev-parse", "HEAD", "HEAD^{tree}"],
    check=True, capture_output=True, text=True,
  ).stdout.split()


@pytest.mark.asyncio
async def test_publications_carry_the_accepted_tree_not_unaccepted_edits(
  db, monkeypatch, tmp_path,
):
  repo = tmp_path / "pocket-list"
  repo.mkdir()
  subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
  (repo / "index.jsx").write_text("one")
  accepted, accepted_tree = _commit(repo, "accepted")
  # A later commit and an unsaved edit are drafts: publishing would send
  # neither, so neither may count as something new to publish.
  (repo / "index.jsx").write_text("two")
  _commit(repo, "draft")
  (repo / "index.jsx").write_text("three")
  app = _local_app(db)
  app.source_dir = str(repo)
  app.source_commit = accepted
  db.commit()

  def row(local_app_id, status="live"):
    return {"local_app_id": local_app_id, "status": status}

  async def remote(*_args, **_kwargs):
    return {"items": rows}, 200, {}

  monkeypatch.setattr(community, "_broker_result", remote)

  async def trees():
    response = await community.list_community_publications(100, 0, db, None)
    return [
      item.get("accepted_tree_sha") for item in json.loads(response.body)["items"]
    ]

  rows = [
    row("app:42:pocket-list"),
    row("app:7:not-installed"),
    row("not-a-local-app"),
  ]
  assert await trees() == [accepted_tree, None, None]
  # A first version that waits for review or was turned down was sent too.
  rows = [row("app:42:pocket-list", status="in_review")]
  assert await trees() == [accepted_tree]
  rows = [row("app:42:pocket-list", status="rejected")]
  assert await trees() == [accepted_tree]
  # The id now belongs to another app, or the Store holds no version.
  rows = [row("app:42:older-app")]
  assert await trees() == [None]
  # Both listed at once: the installed app keeps its field in either order.
  rows = [row("app:42:pocket-list"), row("app:42:older-app")]
  assert await trees() == [accepted_tree, None]
  rows.reverse()
  assert await trees() == [None, accepted_tree]
  for status in ("withdrawn", "failed", "listing_pending"):
    rows = [row("app:42:pocket-list", status=status)]
    assert await trees() == [None], status
  # An unreadable app never costs the owner the whole list.
  rows = [row("app:42:pocket-list")]

  def refused(*_args, **_kwargs):
    raise PermissionError("not allowed")

  with monkeypatch.context() as patch:
    patch.setattr(community_publish.app_git, "is_repo", refused)
    assert await trees() == [None]
  with monkeypatch.context() as patch:
    patch.setattr(community_publish.subprocess, "run", refused)
    assert await trees() == [None]
  shutil.rmtree(repo / ".git")
  assert await trees() == [None]


@pytest.mark.asyncio
async def test_editorial_routes_forward_bounded_hosted_feed_contract(monkeypatch):
  calls = []

  async def fake_request(method, path, **kwargs):
    calls.append((method, path, kwargs))
    return SimpleNamespace(status_code=200)

  monkeypatch.setattr(community, "_request", fake_request)
  owner = SimpleNamespace()
  await community.get_editorial_spotlight(owner)
  await community.upload_editorial_asset(
    community.EditorialAssetIn(
      mime_type="image/png", data_base64="iVBORw0KGgo=",
    ),
    owner,
    "editorial:asset:12345678",
  )
  await community.publish_editorial_spotlight(
    community.EditorialSpotlightIn(items=[
      community.EditorialSpotlightItemIn(
        app_id="voice", artwork_asset="a" * 64 + ".png",
      ),
      community.EditorialSpotlightItemIn(app_id="maps"),
    ]),
    owner,
    "editorial:feed:12345678",
  )

  assert calls == [
    ("GET", "/v1/community/editorial/spotlight", {}),
    (
      "POST", "/v1/community/editorial/assets",
      {
        "body": {"mime_type": "image/png", "data_base64": "iVBORw0KGgo="},
        "idempotency_key": "editorial:asset:12345678",
      },
    ),
    (
      "PUT", "/v1/community/editorial/spotlight",
      {
        "body": {"items": [
          {"app_id": "voice", "artwork_asset": "a" * 64 + ".png"},
          {"app_id": "maps", "artwork_asset": None},
        ]},
        "idempotency_key": "editorial:feed:12345678",
      },
    ),
  ]


@pytest.mark.asyncio
async def test_authoritative_live_state_reconciles_only_an_older_local_journal(
  db, monkeypatch,
):
  journal = community_publish.new_publication_journal(
    local_app_id="app:42:pocket-list",
    accepted_commit="a" * 40,
    repository_name="pocket-list",
    repository="octo-owner/pocket-list",
    source_commit_sha="c" * 40,
  )
  journal.updated_at = "2026-08-29T12:00:02+00:00"
  community_publish.write_publication_journal(journal)

  remote = {
    "id": "pub_public_1234",
    "local_app_id": "app:42:pocket-list",
    "status": "live",
    "repository": "octo-owner/pocket-list",
    "repository_url": "https://github.com/octo-owner/pocket-list",
    "commit_sha": "d" * 40,
    "updated_at": "2026-08-29T12:00:01+00:00",
  }

  async def older_remote(*_args, **_kwargs):
    return {"items": [remote]}, 200, {}

  monkeypatch.setattr(community, "_broker_result", older_remote)
  pending = await community.list_community_publications(100, 0, db, None)
  assert json.loads(pending.body)["items"][0]["status"] == "listing_pending"
  saved = community_publish.read_publication_journal("app:42:pocket-list")
  assert saved is not None

  saved.admission_commit_sha = "d" * 40
  community_publish.write_publication_journal(saved)
  live = await community.list_community_publications(100, 0, db, None)
  assert json.loads(live.body)["items"][0]["status"] == "live"
  assert community_publish.read_publication_journal("app:42:pocket-list") is None


def test_local_admission_key_binds_the_exact_public_source_intent():
  coordinates = {
    "issuer": "https://www.mobius.you",
    "subject": "user_owner",
    "local_app_id": "app:42:pocket-list",
    "accepted_commit": "a" * 40,
    "repository": "octo-owner/pocket-list",
    "source_commit_sha": "c" * 40,
    "manifest_path": "mobius.json",
    "public_identity": "github",
  }

  original = community._local_admission_key(**coordinates)

  assert community._local_admission_key(**coordinates) == original
  assert community._local_admission_key(
    **{**coordinates, "repository": "octo-owner/another-list"},
  ) != original
  assert community._local_admission_key(
    **{**coordinates, "source_commit_sha": "d" * 40},
  ) != original


@pytest.mark.asyncio
async def test_publish_uses_local_github_token_and_sends_only_public_proof(monkeypatch):
  captured = {}
  github_calls = []

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_):
      return None

  async def fake_github(client, method, path, *, body=None, allow_not_found=False):
    github_calls.append((method, path, body))
    if path == "/user":
      return {"id": 77, "login": "octo-owner"}, 200
    if path == "/repos/octo-owner/pocket-list":
      return {
        "full_name": "octo-owner/pocket-list",
        "private": False,
        "owner": {"id": 77},
      }, 200
    if path.endswith("/git/commits/" + "a" * 40) and method == "GET":
      return {"tree": {"sha": "b" * 40}}, 200
    if "/git/ref/heads/" in path:
      return None, 404
    if path.endswith("/git/commits") and method == "POST":
      return {"sha": "c" * 40}, 201
    if path.endswith("/git/refs") and method == "POST":
      return {"ref": body["ref"]}, 201
    raise AssertionError((method, path, body, allow_not_found))

  async def fake_broker(method, path, **kwargs):
    if path == "/v1/community/publications":
      # A first listing: no previous release to continue.
      return {"items": [], "next_offset": None}, 200, {}
    assert (method, path) == ("GET", "/identity")
    return {
      "issuer": "https://www.mobius.you",
      "subject": "user_owner",
    }, 200, {}

  async def fake_request(method, path, **kwargs):
    captured.update(method=method, path=path, **kwargs)
    return SimpleNamespace(status_code=201)

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(github_app_source.httpx, "AsyncClient", lambda **kwargs: Client())
  monkeypatch.setattr(github_app_source, "github_json", fake_github)
  monkeypatch.setattr(community, "_request", fake_request)

  response = await community._publish_existing_github_revision(
    community.ExistingGitHubRevisionIn(
      repository="octo-owner/pocket-list",
      commit_sha="a" * 40,
      manifest_path="mobius.json",
      public_identity="github",
    ),
    "store:publish:0000000000000001",
    local_app_id="app:42:pocket-list",
  )

  assert response.status_code == 201
  assert captured["body"]["github"]["commit_sha"] == "c" * 40
  assert captured["body"]["ownership_proof"] == {
    "kind": "github_commit_v1",
    "parent_sha": "a" * 40,
  }
  assert captured["body"]["local_app_id"] == "app:42:pocket-list"
  commit_body = next(body for method, path, body in github_calls if method == "POST" and path.endswith("/git/commits"))
  assert "[mobius-store-proof:" in commit_body["message"]
  assert "local-only-token" not in repr(captured)


@pytest.mark.asyncio
async def test_local_publish_rejects_an_incomplete_listing_before_github_writes(
  monkeypatch, db,
):
  _local_app(db)
  source_called = False

  @asynccontextmanager
  async def source_lock(_):
    yield

  async def fake_broker(method, path, **kwargs):
    assert (method, path) == ("GET", "/identity")
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  async def unexpected_source(**_kwargs):
    nonlocal source_called
    source_called = True
    raise AssertionError("GitHub publication must not start")

  manifest = {
    "id": "pocket-list",
    "name": "Pocket List",
    "description": "A small shared list.",
    "version": "1.0.0",
    "entry": "index.jsx",
    "icon": "icon.png",
  }
  files = [
    {
      "path": "mobius.json",
      "content_base64": base64.b64encode(json.dumps(manifest).encode()).decode(),
    },
    {"path": "icon.png", "content_base64": base64.b64encode(_png()).decode()},
  ]
  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(
    community, "build_public_snapshot", lambda _: ("a" * 40, files),
  )
  monkeypatch.setattr(community, "_publish_local_source", unexpected_source)

  with pytest.raises(HTTPException) as raised:
    await _publish_as_owner(
      community.PublishLocalGitHubAppIn(
        app_id=42,
        repository_name="pocket-list",
        confirm_source_public=True,
      ),
      db,
      None,
      "store:publish-local:incomplete-0001",
    )

  assert raised.value.status_code == 400
  assert raised.value.detail["code"] == "listing_incomplete"
  assert source_called is False


def _ready_listing_files(license: str, **fields) -> list[dict[str, str]]:
  manifest = {
    "id": "pocket-list",
    "name": "Pocket List",
    "description": "A small shared list.",
    "version": "1.0.0",
    "entry": "index.jsx",
    "icon": "icon.png",
    "license": license,
    "store": {
      "tagline": "Small and exact.",
      "description": "A calm list for the things that matter.",
      "category": "productivity",
      "screenshots": [{"src": "static/store/screen.png", "alt": "Three items."}],
    },
    **fields,
  }
  return [
    {"path": path, "mode": "100644", "content_base64": base64.b64encode(content).decode()}
    for path, content in (
      ("mobius.json", json.dumps(manifest).encode()),
      ("index.jsx", b"export default function App() { return null }"),
      ("icon.png", _png()),
      ("static/store/screen.png", _png()),
      ("LICENSE", b"License text"),
    )
  ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("license", "publications", "passes"),
  [
    # Updating an app the Store lists keeps its other free license; the Host
    # checks it is the license the listed revision declares.
    ("BSD-3-Clause", [{"local_app_id": "app:42:pocket-list", "revision_id": "rev_1"}], True),
    # A first listing needs a license the Store offers.
    ("BSD-3-Clause", [], False),
    ("BSD-3-Clause", [{"local_app_id": "app:7:other", "revision_id": "rev_1"}], False),
    ("BSD-3-Clause", [{"local_app_id": "app:42:pocket-list", "revision_id": None}], False),
    # An offered license never asks whether the app is listed.
    ("MIT", None, True),
    ("Proprietary", None, False),
  ],
)
async def test_local_publish_keeps_another_free_license_only_for_a_listed_app(
  monkeypatch, db, license, publications, passes,
):
  _local_app(db)
  asked = []

  @asynccontextmanager
  async def source_lock(_):
    yield

  async def fake_broker(method, path, **kwargs):
    asked.append(path)
    if path == "/identity":
      return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}
    assert (method, path) == ("GET", "/v1/community/publications")
    assert publications is not None
    if kwargs["params"]["offset"] == 0:
      # Earlier pages are followed to the end.
      return {"items": [{"local_app_id": "app:1:first"}], "next_offset": 100}, 200, {}
    return {"items": publications, "next_offset": None}, 200, {}

  class SourceStarted(Exception):
    pass

  async def source_started(**_kwargs):
    raise SourceStarted

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(
    community, "build_public_snapshot",
    lambda _: ("a" * 40, _ready_listing_files(license)),
  )
  monkeypatch.setattr(community, "_publish_local_source", source_started)
  publish = _publish_as_owner(
    community.PublishLocalGitHubAppIn(
      app_id=42, repository_name="pocket-list", confirm_source_public=True,
    ),
    db,
    None,
    "store:publish-local:license-0001",
  )

  if passes:
    with pytest.raises(SourceStarted):
      await publish
  else:
    with pytest.raises(HTTPException) as raised:
      await publish
    assert raised.value.status_code == 400
    assert raised.value.detail["code"] == "listing_incomplete"
  assert asked[0] == "/identity"
  assert len(asked) == (1 if publications is None else 3)


_NO_PAYOUTS = {"allowed": False, "code": "payouts_required", "message": "Set up payouts first."}
_CAN_BE_PAID = {"allowed": True}


class _SourceStarted(Exception):
  """The publish reached its first GitHub write."""


def _payments_app(
  monkeypatch, answers: list, permissions=None, *, main=None, stop=True, events=None,
  name="pocket-list",
):
  """Publish an app with payments; each payout check takes the next answer.

  An answer of None is a check that failed. ``main`` is what GitHub already
  has: None for no repository, "" for one without commits, else the message of
  its latest commit, in the repository ``name``. The first write raises
  ``_SourceStarted`` unless ``stop`` is false.
  ``events`` collects the payout checks and GitHub calls in order.
  Returns the Host's admission replies to queue (an exception is raised, else
  returned).
  """
  host: list = []
  events = [] if events is None else events

  async def fake_broker(method, path, **_kwargs):
    if path == "/identity":
      return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}
    if path == "/v1/community/apps":
      return {"items": [], "categories": [{"id": "productivity"}]}, 200, {}
    assert (method, path) == ("GET", "/v1/community/payments")
    events.append("payout check")
    answer = answers.pop(0)
    if answer is None:
      raise community.CommunityBrokerError(502, "central identity request failed")
    return answer, 200, {}

  @asynccontextmanager
  async def no_lock(_):
    yield

  @asynccontextmanager
  async def github_client(_token, **_kwargs):
    yield object()

  async def fake_github(_client, method, path, **_kwargs):
    events.append("read" if method == "GET" else "write")
    repo = {"full_name": f"octo-owner/{name}", "private": False, "owner": {"id": 77}}
    if method != "GET":
      if stop:
        raise _SourceStarted
      return repo if path == "/user/repos" else {
        "sha": "c" * 40, "commit": {"sha": "d" * 40},
      }, 201
    if path == "/user":
      return {"id": 77, "login": "octo-owner"}, 200
    if path == f"/repos/octo-owner/{name}":
      return (None, 404) if main is None else (repo, 200)
    if path.endswith("/git/ref/heads/main"):
      return ({"object": {"sha": "c" * 40}}, 200) if main else (None, 404)
    assert path.endswith("/commits/" + "c" * 40)
    return {"commit": {"message": main}}, 200

  async def fake_prepare(body, key, *, local_app_id="", approved=None):
    return {"github": {"commit_sha": "f" * 40}, "local_app_id": local_app_id}, key

  async def fake_host(*_args, **_kwargs):
    reply = host.pop(0)
    if isinstance(reply, Exception):
      raise reply
    return reply

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", no_lock)
  monkeypatch.setattr(
    community, "build_public_snapshot",
    lambda _: ("a" * 40, _ready_listing_files(
      "MIT", permissions=permissions or {"take_payments": True},
    )),
  )
  monkeypatch.setattr(community.github_app_source, "github_api_client", github_client)
  monkeypatch.setattr(community.github_app_source, "github_json", fake_github)
  monkeypatch.setattr(community, "_prepare_existing_github_revision", fake_prepare)
  monkeypatch.setattr(community, "_request", fake_host)
  return host


def _publish_payments_app(db, key: str, name: str = "pocket-list"):
  return _publish_as_owner(
    community.PublishLocalGitHubAppIn(
      app_id=42, repository_name=name, confirm_source_public=True,
    ),
    db,
    None,
    f"store:publish-local:payments-{key}",
  )


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("permissions", "answer", "status", "code"),
  [
    # Free to install, but people can pay inside it.
    ({"take_payments": True}, _NO_PAYOUTS, 400, "payouts_required"),
    ({"spend_credits": ["maker/prompts"]}, _NO_PAYOUTS, 400, "payouts_required"),
    ({"check_credits_charges": ["prompts"]}, _NO_PAYOUTS, 400, "payouts_required"),
    # No answer is not a yes: the source must not become public on a guess.
    ({"take_payments": True}, None, 503, "payments_unchecked"),
    ({"take_payments": True}, {}, 503, "payments_unchecked"),
    ({"take_payments": True}, _CAN_BE_PAID, None, None),
    # An app without payments never asks.
    ({"take_payments": False, "spend_credits": []}, "unasked", None, None),
  ],
)
async def test_an_app_with_payments_goes_public_only_for_a_creator_who_can_be_paid(
  monkeypatch, db, permissions, answer, status, code,
):
  _local_app(db)
  _payments_app(monkeypatch, [] if answer == "unasked" else [answer], permissions)

  if status is None:
    with pytest.raises(_SourceStarted):
      await _publish_payments_app(db, "0001")
    return
  with pytest.raises(HTTPException) as raised:
    await _publish_payments_app(db, "0001")
  assert raised.value.status_code == status
  assert raised.value.detail["code"] == code
  assert community.read_publication_journal("app:42:pocket-list") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("answer", "refused"),
  [
    ({"categories": [{"id": "action"}, {"id": "puzzle"}]}, True),
    ({"categories": [{"id": "action"}, {"id": "productivity"}]}, False),
    # A Store that sends no list, or doesn't answer, still decides by itself.
    ({"items": []}, False),
    (None, False),
  ],
)
async def test_an_app_in_a_category_the_store_does_not_have_stays_off_github(
  monkeypatch, db, answer, refused,
):
  _local_app(db)
  _payments_app(monkeypatch, [], {"take_payments": False})
  payments_broker = community.community_broker.request

  async def fake_broker(method, path, **kwargs):
    if path != "/v1/community/apps":
      return await payments_broker(method, path, **kwargs)
    if answer is None:
      raise community.CommunityBrokerError(502, "central identity request failed")
    return answer, 200, {}

  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  if not refused:
    with pytest.raises(_SourceStarted):
      await _publish_payments_app(db, "0001")
    return
  with pytest.raises(HTTPException) as raised:
    await _publish_payments_app(db, "0001")
  assert (raised.value.status_code, raised.value.detail["code"]) == (400, "listing_incomplete")
  assert "Choose one of: action, puzzle." in raised.value.detail["message"]
  assert community.read_publication_journal("app:42:pocket-list") is None


@pytest.mark.asyncio
async def test_a_publish_that_waited_its_turn_uses_the_payout_answer_of_that_moment(
  monkeypatch, db,
):
  _local_app(db)
  answers = [_CAN_BE_PAID]
  _payments_app(monkeypatch, answers)
  async with community._publication_lock("app:42:pocket-list"):
    queued = asyncio.create_task(_publish_payments_app(db, "0001"))
    for _ in range(200):
      await asyncio.sleep(0.005)
      if community._publication_lock("app:42:pocket-list")._waiters:
        break
    else:
      raise AssertionError("the publish never waited for the lock")
    answers[:] = [_NO_PAYOUTS]
  with pytest.raises(HTTPException) as raised:
    await queued
  assert raised.value.detail["code"] == "payouts_required"


_MANAGED = github_app_source.repository_marker(
  issuer="https://www.mobius.you", subject="user_owner",
  repository="octo-owner/pocket-list", local_app_id="app:42:pocket-list",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("main", [None, "", f"Previous release\n\n{_MANAGED}"])
async def test_the_payout_check_is_the_last_thing_before_the_first_github_write(
  monkeypatch, db, main,
):
  _local_app(db)
  events: list = []
  host = _payments_app(monkeypatch, [_CAN_BE_PAID], main=main, stop=False, events=events)
  host[:] = [SimpleNamespace(status_code=201, headers={})]
  await _publish_payments_app(db, "0001")
  first_write = events.index("write")
  assert events[first_write - 1] == "payout check"
  assert events.count("payout check") == 1
  assert "read" not in events[first_write:]

  _payments_app(monkeypatch, [_NO_PAYOUTS], main=main, events=(refused := []))
  community_publish._journal_path("app:42:pocket-list").unlink()
  with pytest.raises(HTTPException) as raised:
    await _publish_payments_app(db, "0002")
  assert raised.value.detail["code"] == "payouts_required"
  assert "write" not in refused


@pytest.mark.asyncio
async def test_a_version_github_already_has_is_recovered_without_a_payout_check(
  monkeypatch, db,
):
  """GitHub took the push, but its answer was lost before the journal was saved."""
  _local_app(db)
  release = github_app_source.release_marker(
    repository_marker=_MANAGED, accepted_commit="a" * 40,
  )
  events: list = []
  host = _payments_app(
    monkeypatch, [], main=f"Publish\n\n{_MANAGED}\n{release}", events=events,
  )
  host[:] = [HTTPException(
    409, {"code": "payouts_required", "message": "Set up payouts first."},
  )]

  with pytest.raises(HTTPException) as raised:
    await _publish_payments_app(db, "0001")

  assert set(events) == {"read"}
  # The Store's own answer, about source it knows is public.
  assert raised.value.detail["publication"]["status"] == "listing_pending"
  journal = community.read_publication_journal("app:42:pocket-list")
  assert journal.source_commit_sha == "c" * 40


def _preview_payments_app(monkeypatch, db, accepted_commit: str = "a" * 40):
  monkeypatch.setattr(
    community, "read_public_snapshot",
    lambda _: (
      accepted_commit, _ready_listing_files("MIT", permissions={"take_payments": True}), [],
    ),
  )
  monkeypatch.setattr(
    community.store_listing_source, "note_what_saving_fixes", lambda *_: None,
  )
  return community.preview_local_app_publication(42, db, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["pocket-list", "chosen-by-hand"])
async def test_a_publish_whose_reply_was_lost_can_be_finished_while_payouts_are_unknown(
  monkeypatch, db, name,
):
  """Nothing here remembers the send, only GitHub, under whatever name was chosen."""
  app = _local_app(db)
  local_app_id = community._local_app_id(app)
  managed = github_app_source.repository_marker(
    issuer="https://www.mobius.you", subject="user_owner",
    repository=f"octo-owner/{name}", local_app_id=local_app_id,
  )
  release = github_app_source.release_marker(
    repository_marker=managed, accepted_commit="a" * 40,
  )
  events: list = []
  host = _payments_app(
    monkeypatch, [None], main=f"Publish\n\n{managed}\n{release}", events=events, name=name,
  )
  preview = await _preview_payments_app(monkeypatch, db)
  assert preview["ready"] is True and preview["listing"]
  assert preview["checklist"][0]["code"] == "payments_unchecked"
  assert preview["checklist"][0]["done"] is False

  events.clear()
  host[:] = [SimpleNamespace(status_code=201, headers={})]
  assert (await _publish_payments_app(db, "0002", name)).status_code == 201
  assert set(events) == {"read"}


def _find_payments_app(db, name: str = "pocket-list"):
  return community.find_published_source(
    community.FindPublishedSourceIn(app_id=42, repository_name=name), db, None,
  )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["pocket-list", "chosen-by-hand"])
async def test_a_publish_whose_reply_was_lost_can_be_found_after_a_payout_refusal(
  monkeypatch, db, name,
):
  app = _local_app(db)
  managed = github_app_source.repository_marker(
    issuer="https://www.mobius.you", subject="user_owner",
    repository=f"octo-owner/{name}", local_app_id=community._local_app_id(app),
  )
  release = github_app_source.release_marker(
    repository_marker=managed, accepted_commit="a" * 40,
  )
  events: list = []
  # The only payout question is the first preview's: finding it asks nothing,
  # and any call to the Store would find no reply.
  _payments_app(
    monkeypatch, [_NO_PAYOUTS], main=f"Publish\n\n{managed}\n{release}", events=events, name=name,
  )
  assert (await _preview_payments_app(monkeypatch, db))["ready"] is False

  events.clear()
  for _ in range(2):
    answer = await _find_payments_app(db, name)
    assert answer["found"] is True
    assert answer["publication"]["status"] == "listing_pending"
    assert answer["publication"]["repository_url"] == f"https://github.com/octo-owner/{name}"
    assert answer["publication"]["commit_sha"] == "c" * 40
  assert set(events) == {"read"}
  # The listing opens again, so its owner can finish it once the Store allows it.
  assert (await _preview_payments_app(monkeypatch, db))["ready"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("main", [
  None, "", f"Previous release\n\n{_MANAGED}", "Someone else's code",
])
async def test_looking_for_a_revision_github_does_not_have_changes_nothing(
  monkeypatch, db, main,
):
  _local_app(db)
  monkeypatch.setattr(github_app_source, "accepted_history_contains", lambda *_: False)
  events: list = []
  _payments_app(monkeypatch, [], main=main, events=events)
  assert await _find_payments_app(db) == {"found": False}
  assert set(events) == {"read"}
  assert community.read_publication_journal("app:42:pocket-list") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [_NO_PAYOUTS, None])
async def test_a_listing_on_offer_with_payouts_unknown_still_writes_nothing_without_a_yes(
  monkeypatch, db, answer,
):
  _local_app(db)
  events: list = []
  _payments_app(monkeypatch, [None, answer], events=events)
  assert (await _preview_payments_app(monkeypatch, db))["ready"] is True
  with pytest.raises(HTTPException) as raised:
    await _publish_payments_app(db, "0001")
  assert raised.value.detail["code"] == (
    "payments_unchecked" if answer is None else "payouts_required"
  )
  assert "write" not in events
  assert community.read_publication_journal("app:42:pocket-list") is None


@pytest.mark.asyncio
async def test_a_payout_check_never_hides_source_that_is_already_public(monkeypatch, db):
  _local_app(db)
  # Only the first publish may ask: a second question would find no answer.
  host = _payments_app(
    monkeypatch, [_CAN_BE_PAID], stop=False,
  )
  refused = HTTPException(409, {"code": "payouts_required", "message": "Set up payouts first."})
  host[:] = [refused, refused, SimpleNamespace(status_code=201, headers={})]

  for key in ("0001", "0002"):
    with pytest.raises(HTTPException) as raised:
      await _publish_payments_app(db, key)
    assert raised.value.detail["code"] == "payouts_required"
    assert raised.value.detail["retryable"] is True
    assert raised.value.detail["publication"]["status"] == "listing_pending"
    assert raised.value.detail["publication"]["repository_url"] == (
      "https://github.com/octo-owner/pocket-list"
    )
  assert (await _publish_payments_app(db, "0003")).status_code == 201
  saved = await _publish_payments_app(db, "0004")
  assert saved.status_code == 200
  assert json.loads(saved.body)["status"] == "live"


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("answer", "public_commit", "code"),
  [
    (_NO_PAYOUTS, None, "payouts_required"),
    (_CAN_BE_PAID, None, None),
    # Unknown shows as unknown; publishing asks again before anything is public.
    (None, None, "payments_unchecked"),
    # This very version is public already: opening it waits for no answer.
    ("unasked", "a" * 40, None),
    (_NO_PAYOUTS, "b" * 40, "payouts_required"),
  ],
)
async def test_publication_preview_says_why_an_app_with_payments_cannot_be_listed(
  monkeypatch, db, answer, public_commit, code,
):
  _local_app(db)
  _payments_app(monkeypatch, [] if answer == "unasked" else [answer])
  if public_commit is not None:
    community_publish.write_publication_journal(community.new_publication_journal(
      local_app_id="app:42:pocket-list", accepted_commit=public_commit,
      repository_name="pocket-list", repository="octo-owner/pocket-list",
      source_commit_sha="c" * 40,
    ))

  preview = await _preview_payments_app(monkeypatch, db)

  assert preview["ready"] is (code != "payouts_required")
  payments = [item for item in preview["checklist"] if item["id"] == "payments"]
  assert [(item["code"], item["done"], item["automatic"]) for item in payments] == (
    [] if code is None else [(code, False, True)]
  )


def test_a_payout_refusal_keeps_the_same_version_publishable():
  for code in ("creator_market_disabled", "payouts_required", "payouts_unavailable"):
    assert community._retryable_admission(409, code)


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("broker", "listed"),
  [("listed", True), ("unlisted", False), ("unavailable", False)],
)
async def test_publication_preview_asks_whether_a_listed_license_is_kept(
  monkeypatch, broker, listed,
):
  app = SimpleNamespace(id=42, slug="pocket-list", name="Pocket List",
                        source_dir="/data/apps/pocket-list")

  class Query:
    def filter(self, *_):
      return self

    def first(self):
      return app

  class DB:
    def query(self, *_):
      return Query()

  @asynccontextmanager
  async def source_lock(_):
    yield

  async def fake_broker(method, path, **kwargs):
    if broker == "unavailable":
      raise community.CommunityBrokerError(503, "The Store is unavailable.")
    items = [{"local_app_id": "app:42:pocket-list", "revision_id": "rev_1"}]
    return {"items": items if broker == "listed" else [], "next_offset": None}, 200, {}

  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(
    community, "read_public_snapshot",
    lambda _: ("a" * 40, _ready_listing_files("BSD-3-Clause"), []),
  )
  monkeypatch.setattr(
    community.store_listing_source, "note_what_saving_fixes", lambda *_: None,
  )

  preview = await community.preview_local_app_publication(42, DB(), None)

  assert preview["ready"] is listed
  license_item = next(item for item in preview["checklist"] if item["id"] == "license")
  assert license_item["done"] is listed
  assert preview["draft"]["license"] == ""
  assert preview["draft"]["declared_license"] == "BSD-3-Clause"


@pytest.mark.asyncio
@pytest.mark.parametrize("repository_preexists_empty", [False, True])
async def test_local_app_publish_creates_or_resumes_empty_github_source_then_lists_exact_commit(
  monkeypatch, db, repository_preexists_empty,
):
  github_calls = []
  listed = {}
  source_locked = False
  _local_app(db)

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_):
      return None

  @asynccontextmanager
  async def source_lock(_):
    nonlocal source_locked
    source_locked = True
    try:
      yield
    finally:
      source_locked = False

  async def fake_broker(method, path, **kwargs):
    if path == "/v1/community/apps":
      return {"items": []}, 200, {}
    assert (method, path) == ("GET", "/identity")
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  async def fake_github(client, method, path, *, body=None, allow_not_found=False):
    assert source_locked is False
    github_calls.append((method, path, body))
    if path == "/user":
      return {"id": 77, "login": "octo-owner"}, 200
    if path == "/repos/octo-owner/pocket-list":
      if repository_preexists_empty:
        return {
          "full_name": "octo-owner/pocket-list",
          "private": False,
          "owner": {"id": 77},
        }, 200
      return None, 404
    if path == "/user/repos":
      assert repository_preexists_empty is False
      return {
        "full_name": "octo-owner/pocket-list",
        "private": False,
        "owner": {"id": 77},
      }, 201
    if path.endswith("/git/ref/heads/main"):
      if repository_preexists_empty:
        raise community.HTTPException(409, "Git Repository is empty.")
      raise AssertionError("a newly-created empty repository has no ref to inspect")
    if path.endswith("/contents/mobius.json"):
      assert method == "PUT"
      assert body["content"] == "e30="
      assert "[mobius-store-repository:" in body["message"]
      return {"commit": {"sha": "d" * 40}}, 201
    if path.endswith("/git/blobs"):
      return {"sha": format(len(github_calls), "040x")}, 201
    if path.endswith("/git/trees"):
      return {"sha": "b" * 40}, 201
    if path.endswith("/git/commits"):
      return {"sha": "c" * 40}, 201
    if method == "PATCH" and path.endswith("/git/refs/heads/main"):
      return {"object": {"sha": body["sha"]}}, 200
    raise AssertionError((method, path, body, allow_not_found))

  async def fake_prepare(body, key, *, local_app_id="", approved=None):
    listed.update(body=body, key=key, local_app_id=local_app_id)
    return {
      "github": {
        "repository": body.repository,
        "commit_sha": "f" * 40,
        "manifest_path": body.manifest_path,
      },
      "local_app_id": local_app_id,
    }, key

  async def fake_host(*_args, **_kwargs):
    return SimpleNamespace(status_code=201, headers={})

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(
    community,
    "build_public_snapshot",
    lambda _: (
      "a" * 40,
      [{
        "path": "mobius.json",
        "mode": "100644",
        "content_base64": "e30=",
      }],
    ),
  )
  monkeypatch.setattr(community, "public_store_listing", lambda _files, **_: {"category": "news"})
  monkeypatch.setattr(github_app_source.httpx, "AsyncClient", lambda **kwargs: Client())
  monkeypatch.setattr(github_app_source, "github_json", fake_github)
  monkeypatch.setattr(community, "_prepare_existing_github_revision", fake_prepare)
  monkeypatch.setattr(community, "_request", fake_host)

  response = await _publish_as_owner(
    community.PublishLocalGitHubAppIn(
      app_id=42,
      repository_name="pocket-list",
      confirm_source_public=True,
      public_identity="github",
    ),
    db,
    "owner",
    "store:publish-local:000000000001",
  )

  assert response.status_code == 201
  assert any(path.endswith("/git/ref/heads/main") for _, path, _ in github_calls) is repository_preexists_empty
  assert listed["body"].repository == "octo-owner/pocket-list"
  assert listed["body"].commit_sha == "c" * 40
  assert listed["key"].startswith("store:publish-local:")
  assert listed["local_app_id"] == "app:42:pocket-list"
  source_commit = next(
    body for method, path, body in github_calls
    if method == "POST" and path.endswith("/git/commits")
  )
  assert "[mobius-store-repository:" in source_commit["message"]
  assert "[mobius-store-source:" in source_commit["message"]
  assert source_commit["parents"] == ["d" * 40]
  assert "local-only-token" not in repr(listed)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer_arrives, app_status", [
  (True, "live"), (False, "live"), (False, "in_review"),
])
async def test_a_version_that_waits_for_review_is_shown_as_the_store_reports_it(
  monkeypatch, db, answer_arrives, app_status,
):
  _local_app(db)
  sent = {}
  registry = {
    "id": "pub_public_1234", "local_app_id": "app:42:pocket-list",
    "status": app_status, "repository": "octo-owner/pocket-list",
    "commit_sha": "e" * 40, "updated_at": "2026-08-29T12:00:00+00:00",
    "review": {"status": "in_review", "commit_sha": "f" * 40, "version": "1.1.0", "note": ""},
  }

  async def fake_identity(*_args, **_kwargs):
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  async def fake_source(**_kwargs):
    return "octo-owner/pocket-list", "c" * 40

  async def fake_prepare(_body, key, *, local_app_id="", approved=None):
    return {"github": {"commit_sha": "f" * 40}, "local_app_id": local_app_id}, key

  async def fake_host(_method, _path, *, body, **_kwargs):
    sent.update(body)
    if not answer_arrives:
      raise HTTPException(503, {"code": "community_unavailable", "message": "No answer."})
    return JSONResponse({"id": "app_12345678", "status": "in_review"}, 202)

  async def fake_publications(*_args, **_kwargs):
    return {"items": [registry]}, 200, {}

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_identity)
  monkeypatch.setattr(
    community, "build_public_snapshot", lambda _: ("a" * 40, [{"path": "mobius.json"}]),
  )
  monkeypatch.setattr(community, "public_store_listing", lambda _files, **_: {})
  monkeypatch.setattr(community, "_publish_local_source", fake_source)
  monkeypatch.setattr(community, "_prepare_existing_github_revision", fake_prepare)
  monkeypatch.setattr(community, "_request", fake_host)
  monkeypatch.setattr(community, "_broker_result", fake_publications)

  publishing = _publish_as_owner(
    community.PublishLocalGitHubAppIn(
      app_id=42, repository_name="pocket-list", confirm_source_public=True,
    ),
    db, None, "store:publish-local:waiting-0001",
  )
  if answer_arrives:
    answer = await publishing
    assert (answer.status_code, json.loads(answer.body)["status"]) == (202, "in_review")
  else:
    with pytest.raises(HTTPException):
      await publishing
  assert sent["accepts_review"] is True
  # Whatever the review decides, the next read shows it.
  for registry["review"] in (
    registry["review"],
    {"status": "rejected", "commit_sha": "f" * 40, "version": "1.1.0", "note": "It does not start."},
    None,
  ):
    listed = await community.list_community_publications(100, 0, db, None)
    assert json.loads(listed.body)["items"] == [registry]


@pytest.mark.asyncio
async def test_retryable_host_failure_survives_reload_and_resumes_without_republishing(
  monkeypatch, db,
):
  _local_app(db)
  source_calls = []
  host_calls = []

  async def fake_broker(method, path, **kwargs):
    assert (method, path) == ("GET", "/identity")
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  async def fake_source(**kwargs):
    source_calls.append(kwargs)
    return "octo-owner/pocket-list", "c" * 40

  async def fake_prepare(body, key, *, local_app_id="", approved=None):
    assert local_app_id == "app:42:pocket-list"
    return {
      "github": {
        "repository": body.repository,
        "commit_sha": "f" * 40,
        "manifest_path": body.manifest_path,
      },
      "public_identity": "github",
      "ownership_proof": {"kind": "github_commit_v1", "parent_sha": body.commit_sha},
      "local_app_id": local_app_id,
    }, key

  async def fake_host(method, path, *, body, idempotency_key):
    assert (method, path) == ("POST", "/v1/community/apps")
    row = community_publish.read_publication_journal("app:42:pocket-list")
    assert row is not None
    assert row.state == "listing_pending"
    assert row.accepted_commit == "a" * 40
    assert row.repository == "octo-owner/pocket-list"
    assert row.source_commit_sha == "c" * 40
    assert row.admission_commit_sha == "f" * 40
    host_calls.append((body, idempotency_key))
    if len(host_calls) == 1:
      raise HTTPException(
        503,
        {"code": "community_unavailable", "message": "Host maintenance is in progress."},
        headers={"Retry-After": "15"},
      )
    return SimpleNamespace(status_code=201, headers={})

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(
    community, "build_public_snapshot",
    lambda _: ("a" * 40, [{"path": "mobius.json"}]),
  )
  monkeypatch.setattr(community, "public_store_listing", lambda _files, **_: {})
  monkeypatch.setattr(community, "_publish_local_source", fake_source)
  monkeypatch.setattr(community, "_prepare_existing_github_revision", fake_prepare)
  monkeypatch.setattr(community, "_request", fake_host)
  request = community.PublishLocalGitHubAppIn(
    app_id=42,
    repository_name="pocket-list",
    confirm_source_public=True,
  )

  with pytest.raises(HTTPException) as raised:
    await _publish_as_owner(
      request, db, None, "store:publish-local:retryable-0001",
    )

  assert raised.value.status_code == 503
  assert raised.value.headers == {"Retry-After": "15"}
  assert raised.value.detail["code"] == "community_unavailable"
  assert raised.value.detail["message"] == "Host maintenance is in progress."
  assert raised.value.detail["retryable"] is True
  assert raised.value.detail["publication"]["status"] == "listing_pending"

  row = community_publish.read_publication_journal("app:42:pocket-list")
  assert row is not None
  assert row.state == "listing_pending"
  assert row.admission_code == "community_unavailable"
  assert row.admission_retryable is True

  async def unavailable_registry(*_args, **_kwargs):
    raise HTTPException(
      503,
      {"code": "community_unavailable", "message": "Host is still unavailable."},
    )

  monkeypatch.setattr(community, "_broker_result", unavailable_registry)
  publication_state = await community.list_community_publications(100, 0, db, None)
  payload = json.loads(publication_state.body)
  assert payload["items"][0]["status"] == "listing_pending"
  assert payload["items"][0]["repository_url"] == "https://github.com/octo-owner/pocket-list"
  assert payload["items"][0]["admission"] == {
    "code": "community_unavailable",
    "message": "Host maintenance is in progress.",
    "status_code": 503,
    "retryable": True,
  }
  assert payload["registry_unavailable"]["code"] == "community_unavailable"

  response = await _publish_as_owner(
    request, db, None, "store:publish-local:retryable-0002",
  )

  assert response.status_code == 201
  assert len(source_calls) == 1
  assert len(host_calls) == 2
  assert host_calls[0][1] == host_calls[1][1]
  assert host_calls[1][0]["ownership_proof"]["parent_sha"] == "c" * 40
  live = community_publish.read_publication_journal("app:42:pocket-list")
  assert live is not None
  assert live.state == "live"
  assert live.admission_code == ""


@pytest.mark.asyncio
async def test_permanent_host_failure_preserves_actionable_outcome(monkeypatch, db):
  _local_app(db)
  source_calls = 0
  host_calls = 0

  async def fake_broker(method, path, **kwargs):
    assert (method, path) == ("GET", "/identity")
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  async def fake_source(**_kwargs):
    nonlocal source_calls
    source_calls += 1
    return "octo-owner/pocket-list", "c" * 40

  async def fake_prepare(body, key, *, local_app_id="", approved=None):
    return {
      "github": {
        "repository": body.repository,
        "commit_sha": "f" * 40,
        "manifest_path": body.manifest_path,
      },
      "local_app_id": local_app_id,
    }, key

  async def reject_manifest(*_args, **_kwargs):
    nonlocal host_calls
    host_calls += 1
    raise HTTPException(
      422,
      {"code": "manifest_rejected", "message": "The Store category is invalid."},
    )

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(
    community, "build_public_snapshot",
    lambda _: ("a" * 40, [{"path": "mobius.json"}]),
  )
  monkeypatch.setattr(community, "public_store_listing", lambda _files, **_: {})
  monkeypatch.setattr(community, "_publish_local_source", fake_source)
  monkeypatch.setattr(community, "_prepare_existing_github_revision", fake_prepare)
  monkeypatch.setattr(community, "_request", reject_manifest)

  with pytest.raises(HTTPException) as raised:
    await _publish_as_owner(
      community.PublishLocalGitHubAppIn(
        app_id=42,
        repository_name="pocket-list",
        confirm_source_public=True,
      ),
      db,
      None,
      "store:publish-local:permanent-0001",
    )

  assert raised.value.status_code == 422
  assert raised.value.detail["code"] == "manifest_rejected"
  assert raised.value.detail["message"] == "The Store category is invalid."
  assert raised.value.detail["retryable"] is False
  row = community_publish.read_publication_journal("app:42:pocket-list")
  assert row is not None
  assert row.state == "failed"
  assert row.admission_status_code == 422
  assert row.admission_retryable is False

  with pytest.raises(HTTPException) as repeated:
    await _publish_as_owner(
      community.PublishLocalGitHubAppIn(
        app_id=42,
        repository_name="pocket-list",
        confirm_source_public=True,
      ),
      db,
      None,
      "store:publish-local:permanent-0002",
    )
  assert repeated.value.status_code == 422
  assert repeated.value.detail["code"] == "manifest_rejected"
  assert repeated.value.detail["retryable"] is False
  assert source_calls == 1
  assert host_calls == 1


@pytest.mark.asyncio
async def test_local_app_publish_reuses_identical_managed_main_without_new_write(
  monkeypatch, db,
):
  github_calls = []
  _local_app(db)
  repository_marker = github_app_source.repository_marker(
    issuer="https://www.mobius.you",
    subject="user_owner",
    repository="octo-owner/pocket-list",
    local_app_id="app:42:pocket-list",
  )
  release_marker = github_app_source.release_marker(
    repository_marker=repository_marker,
    accepted_commit="a" * 40,
  )

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_):
      return None

  @asynccontextmanager
  async def source_lock(_):
    yield

  async def fake_broker(method, path, **kwargs):
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  async def fake_github(client, method, path, *, body=None, allow_not_found=False):
    github_calls.append((method, path, body))
    if path == "/user":
      return {"id": 77, "login": "octo-owner"}, 200
    if path == "/repos/octo-owner/pocket-list":
      return {
        "full_name": "octo-owner/pocket-list",
        "private": False,
        "owner": {"id": 77},
      }, 200
    if path.endswith("/git/ref/heads/main"):
      return {"object": {"sha": "c" * 40}}, 200
    if path.endswith("/commits/" + "c" * 40):
      return {
        "commit": {"message": f"Managed\n\n{repository_marker}\n{release_marker}"},
      }, 200
    raise AssertionError((method, path, body, allow_not_found))

  async def fake_prepare(body, key, *, local_app_id="", approved=None):
    assert body.commit_sha == "c" * 40
    assert local_app_id == "app:42:pocket-list"
    return {
      "github": {
        "repository": body.repository,
        "commit_sha": "f" * 40,
        "manifest_path": body.manifest_path,
      },
      "local_app_id": local_app_id,
    }, key

  async def fake_host(*_args, **_kwargs):
    return SimpleNamespace(status_code=201, headers={})

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(
    community, "build_public_snapshot",
    lambda _: ("a" * 40, [{"path": "mobius.json", "mode": "100644", "content_base64": "e30="}]),
  )
  monkeypatch.setattr(community, "public_store_listing", lambda _files, **_: {"category": "news"})
  monkeypatch.setattr(github_app_source.httpx, "AsyncClient", lambda **kwargs: Client())
  monkeypatch.setattr(github_app_source, "github_json", fake_github)
  monkeypatch.setattr(community, "_prepare_existing_github_revision", fake_prepare)
  monkeypatch.setattr(community, "_request", fake_host)

  await _publish_as_owner(
    community.PublishLocalGitHubAppIn(
      app_id=42,
      repository_name="pocket-list",
      confirm_source_public=True,
    ),
    db,
    "owner",
    "store:publish-local:000000000002",
  )

  assert not any(method != "GET" for method, _, _ in github_calls)


@pytest.mark.asyncio
async def test_local_app_update_only_fast_forwards_its_managed_main(
  monkeypatch, db,
):
  github_calls = []
  _local_app(db)
  repository_marker = github_app_source.repository_marker(
    issuer="https://www.mobius.you",
    subject="user_owner",
    repository="octo-owner/pocket-list",
    local_app_id="app:42:pocket-list",
  )

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_):
      return None

  @asynccontextmanager
  async def source_lock(_):
    yield

  async def fake_broker(method, path, **kwargs):
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  async def fake_github(client, method, path, *, body=None, allow_not_found=False):
    github_calls.append((method, path, body))
    if path == "/user":
      return {"id": 77, "login": "octo-owner"}, 200
    if path == "/repos/octo-owner/pocket-list":
      return {
        "full_name": "octo-owner/pocket-list",
        "private": False,
        "owner": {"id": 77},
      }, 200
    if path.endswith("/git/ref/heads/main"):
      return {"object": {"sha": "d" * 40}}, 200
    if path.endswith("/commits/" + "d" * 40):
      return {"commit": {"message": f"Previous release\n\n{repository_marker}"}}, 200
    if path.endswith("/git/blobs"):
      return {"sha": "1" * 40}, 201
    if path.endswith("/git/trees"):
      return {"sha": "b" * 40}, 201
    if path.endswith("/git/commits"):
      return {"sha": "e" * 40}, 201
    if method == "PATCH" and path.endswith("/git/refs/heads/main"):
      return {"object": {"sha": body["sha"]}}, 200
    raise AssertionError((method, path, body, allow_not_found))

  async def fake_prepare(body, key, *, local_app_id="", approved=None):
    assert body.commit_sha == "e" * 40
    assert local_app_id == "app:42:pocket-list"
    return {
      "github": {
        "repository": body.repository,
        "commit_sha": "f" * 40,
        "manifest_path": body.manifest_path,
      },
      "local_app_id": local_app_id,
    }, key

  async def fake_host(*_args, **_kwargs):
    return SimpleNamespace(status_code=201, headers={})

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(
    community, "build_public_snapshot",
    lambda _: ("a" * 40, [{"path": "mobius.json", "mode": "100644", "content_base64": "e30="}]),
  )
  monkeypatch.setattr(community, "public_store_listing", lambda _files, **_: {"category": "news"})
  monkeypatch.setattr(github_app_source.httpx, "AsyncClient", lambda **kwargs: Client())
  monkeypatch.setattr(github_app_source, "github_json", fake_github)
  monkeypatch.setattr(community, "_prepare_existing_github_revision", fake_prepare)
  monkeypatch.setattr(community, "_request", fake_host)

  await _publish_as_owner(
    community.PublishLocalGitHubAppIn(
      app_id=42,
      repository_name="pocket-list",
      confirm_source_public=True,
    ),
    db,
    "owner",
    "store:publish-local:000000000003",
  )

  source_commit = next(
    body for method, path, body in github_calls
    if method == "POST" and path.endswith("/git/commits")
  )
  update_ref = next(
    body for method, path, body in github_calls
    if method == "PATCH" and path.endswith("/git/refs/heads/main")
  )
  assert source_commit["parents"] == ["d" * 40]
  assert update_ref == {"sha": "e" * 40, "force": False}


def _existing_repository_github(github_calls):
  async def fake_github(client, method, path, *, body=None, allow_not_found=False):
    github_calls.append((method, path, body))
    if path == "/user":
      return {"id": 77, "login": "octo-owner"}, 200
    if path == "/repos/octo-owner/pocket-list":
      return {
        "full_name": "octo-owner/pocket-list",
        "private": False,
        "owner": {"id": 77},
      }, 200
    if path.endswith("/git/ref/heads/main"):
      return {"object": {"sha": "d" * 40}}, 200
    if path.endswith("/commits/" + "d" * 40):
      return {"commit": {"message": "Hand-made commit"}}, 200
    if path.endswith("/git/blobs"):
      return {"sha": "1" * 40}, 201
    if path.endswith("/git/trees"):
      return {"sha": "b" * 40}, 201
    if path.endswith("/git/commits"):
      return {"sha": "e" * 40}, 201
    if method == "PATCH" and path.endswith("/git/refs/heads/main"):
      return {"object": {"sha": body["sha"]}}, 200
    raise AssertionError((method, path, body, allow_not_found))
  return fake_github


def _patch_existing_repository_publication(monkeypatch, github_calls, *, in_history):
  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_):
      return None

  @asynccontextmanager
  async def source_lock(_):
    yield

  async def fake_broker(method, path, **kwargs):
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  async def fake_prepare(body, key, *, local_app_id="", approved=None):
    return {
      "github": {
        "repository": body.repository,
        "commit_sha": "f" * 40,
        "manifest_path": body.manifest_path,
      },
      "local_app_id": local_app_id,
    }, key

  async def fake_host(*_args, **_kwargs):
    return SimpleNamespace(status_code=201, headers={})

  history_checks = []

  def fake_history(app, accepted_commit, commit):
    history_checks.append((app.id, accepted_commit, commit))
    return in_history

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(community.fs_locks, "source_dir_lock", source_lock)
  monkeypatch.setattr(
    community, "build_public_snapshot",
    lambda _: ("a" * 40, [{"path": "mobius.json", "mode": "100644", "content_base64": "e30="}]),
  )
  monkeypatch.setattr(community, "public_store_listing", lambda _files, **_: {"category": "news"})
  monkeypatch.setattr(github_app_source.httpx, "AsyncClient", lambda **kwargs: Client())
  monkeypatch.setattr(
    github_app_source, "github_json",
    _existing_repository_github(github_calls),
  )
  monkeypatch.setattr(community, "_prepare_existing_github_revision", fake_prepare)
  monkeypatch.setattr(community, "_request", fake_host)
  monkeypatch.setattr(github_app_source, "accepted_history_contains", fake_history)
  return history_checks


@pytest.mark.asyncio
async def test_existing_repository_from_the_apps_own_history_is_continued(
  monkeypatch, db,
):
  github_calls = []
  _local_app(db)
  history_checks = _patch_existing_repository_publication(
    monkeypatch, github_calls, in_history=True,
  )

  await _publish_as_owner(
    community.PublishLocalGitHubAppIn(
      app_id=42, repository_name="pocket-list", confirm_source_public=True,
    ),
    db,
    "owner",
    "store:publish-local:000000000004",
  )

  assert history_checks == [(42, "a" * 40, "d" * 40)]
  source_commit = next(
    body for method, path, body in github_calls
    if method == "POST" and path.endswith("/git/commits")
  )
  update_ref = next(
    body for method, path, body in github_calls
    if method == "PATCH" and path.endswith("/git/refs/heads/main")
  )
  assert source_commit["parents"] == ["d" * 40]
  assert (
    github_app_source.repository_marker(
      issuer="https://www.mobius.you",
      subject="user_owner",
      repository="octo-owner/pocket-list",
      local_app_id="app:42:pocket-list",
    ) in source_commit["message"]
  )
  assert update_ref == {"sha": "e" * 40, "force": False}


@pytest.mark.asyncio
async def test_existing_repository_outside_the_apps_history_is_refused(
  monkeypatch, db,
):
  github_calls = []
  _local_app(db)
  _patch_existing_repository_publication(
    monkeypatch, github_calls, in_history=False,
  )

  with pytest.raises(HTTPException) as caught:
    await _publish_as_owner(
      community.PublishLocalGitHubAppIn(
        app_id=42, repository_name="pocket-list", confirm_source_public=True,
      ),
      db,
      "owner",
      "store:publish-local:000000000005",
    )

  assert caught.value.status_code == 409
  assert "not part of this app's history" in str(caught.value.detail)
  assert not any(method != "GET" for method, _, _ in github_calls)


def test_accepted_history_contains_only_ancestors_of_the_accepted_revision(tmp_path):
  import subprocess

  repo = tmp_path / "app"
  repo.mkdir()

  def git(*args):
    return subprocess.run(
      ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
      env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    ).stdout.strip()

  git("init", "-q", "-b", "main")
  (repo / "a.txt").write_text("one")
  git("add", "a.txt")
  git("commit", "-qm", "one")
  first = git("rev-parse", "HEAD")
  (repo / "a.txt").write_text("two")
  git("commit", "-qam", "two")
  accepted = git("rev-parse", "HEAD")
  git("checkout", "-q", "--orphan", "other")
  (repo / "a.txt").write_text("unrelated")
  git("commit", "-qam", "unrelated")
  unrelated = git("rev-parse", "HEAD")
  git("checkout", "-q", "main")

  app = SimpleNamespace(source_dir=str(repo))
  assert community_publish.accepted_history_contains(app, accepted, first)
  assert community_publish.accepted_history_contains(app, accepted, accepted)
  assert not community_publish.accepted_history_contains(app, first, accepted)
  assert not community_publish.accepted_history_contains(app, accepted, unrelated)
  assert not community_publish.accepted_history_contains(app, accepted, "0" * 40)


@pytest.mark.asyncio
async def test_install_receipt_keeps_exact_revision_available(monkeypatch):
  captured = {}

  async def fake_request(method, path, **kwargs):
    captured.update(method=method, path=path, **kwargs)
    return SimpleNamespace(status_code=201)

  monkeypatch.setattr(community, "_request", fake_request)
  response = await community.record_community_install(
    "app_public_1234",
    "rev_public_1234",
    community.InstallReceiptIn(local_app_id="app:42:shared-notes"),
    None,
    "store:install:0000000000000001",
  )

  assert response.status_code == 201
  assert captured == {
    "method": "POST",
    "path": (
      "/v1/community/apps/app_public_1234/revisions/"
      "rev_public_1234/installs"
    ),
    "body": {"local_app_id": "app:42:shared-notes"},
    "idempotency_key": "store:install:0000000000000001",
  }


def test_existing_github_revisions_must_use_the_root_manifest():
  """A subdirectory manifest could be listed but never installed or updated
  from Git, so publication refuses it."""
  from pydantic import ValidationError

  body = {"repository": "octo-owner/pocket-list", "commit_sha": "a" * 40}
  assert community.ExistingGitHubRevisionIn(**body).manifest_path == "mobius.json"
  with pytest.raises(ValidationError):
    community.ExistingGitHubRevisionIn(
      **body, manifest_path="apps/pocket-list/mobius.json",
    )


# A listing's previous release: proof commit PROOF on its own branch, whose
# single parent SOURCE holds the same tree. NEW is the commit being published.
_PREVIOUS_PROOF = "1" * 40
_PREVIOUS_SOURCE = "2" * 40
_NEW_SOURCE = "a" * 40


def _history_publish_fakes(
  monkeypatch, *, compare_status, publications=None, existing_proof=None,
):
  """Fake broker and GitHub around one republish of an existing listing.

  ``compare_status`` is GitHub's compare verdict from the previous source to
  the new commit; None models unrelated histories (GitHub answers 404).
  """
  github_calls = []
  captured = {}

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_):
      return None

  async def fake_github(client, method, path, *, body=None, allow_not_found=False):
    github_calls.append((method, path, body))
    if path == "/user":
      return {"id": 77, "login": "octo-owner"}, 200
    if path == "/repos/octo-owner/pocket-list":
      return {
        "full_name": "octo-owner/pocket-list", "private": False,
        "owner": {"id": 77},
      }, 200
    if method == "GET" and path.endswith("/git/commits/" + _NEW_SOURCE):
      return {"tree": {"sha": "b" * 40}}, 200
    if method == "GET" and path.endswith("/git/commits/" + _PREVIOUS_PROOF):
      return {
        "tree": {"sha": "9" * 40}, "parents": [{"sha": _PREVIOUS_SOURCE}],
      }, 200
    if method == "GET" and path.endswith("/git/commits/" + _PREVIOUS_SOURCE):
      return {"tree": {"sha": "9" * 40}, "parents": []}, 200
    if "/compare/" in path:
      assert allow_not_found
      assert f"/compare/{_PREVIOUS_SOURCE}...{_NEW_SOURCE}" in path
      if compare_status is None:
        return None, 404
      return {"status": compare_status}, 200
    if "/git/ref/heads/" in path:
      if existing_proof is None:
        return None, 404
      return {"object": {"sha": "e" * 40}}, 200
    if method == "GET" and path.endswith("/commits/" + "e" * 40):
      return {
        "commit": {"message": existing_proof},
        "parents": [{"sha": _NEW_SOURCE}],
      }, 200
    if path.endswith("/git/commits") and method == "POST":
      return {"sha": "c" * 40}, 201
    if path.endswith("/git/refs") and method == "POST":
      return {"ref": body["ref"]}, 201
    raise AssertionError((method, path, body, allow_not_found))

  async def fake_broker(method, path, **kwargs):
    if path == "/identity":
      return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}
    assert (method, path) == ("GET", "/v1/community/publications")
    if isinstance(publications, Exception):
      raise publications
    return {
      "items": publications if publications is not None else [{
        "local_app_id": "app:42:pocket-list",
        "status": "live",
        "repository": "Octo-Owner/Pocket-List",
        "commit_sha": _PREVIOUS_PROOF,
        "revision_id": "rev_1",
      }],
      "next_offset": None,
    }, 200, {}

  async def fake_request(method, path, **kwargs):
    captured.update(method=method, path=path, **kwargs)
    return SimpleNamespace(status_code=201)

  monkeypatch.setattr(community.github_auth, "get_token", lambda: "local-only-token")
  monkeypatch.setattr(community.community_broker, "request", fake_broker)
  monkeypatch.setattr(github_app_source.httpx, "AsyncClient", lambda **kwargs: Client())
  monkeypatch.setattr(github_app_source, "github_json", fake_github)
  monkeypatch.setattr(community, "_request", fake_request)
  return github_calls, captured


def _republish(reason=None):
  return community._publish_existing_github_revision(
    community.ExistingGitHubRevisionIn(
      repository="octo-owner/pocket-list",
      commit_sha=_NEW_SOURCE,
      public_identity="github",
      history_restart_reason=reason,
    ),
    "store:publish:0000000000000002",
  )


def _proof_writes(github_calls):
  commits = [body for method, path, body in github_calls
             if method == "POST" and path.endswith("/git/commits")]
  refs = [body for method, path, body in github_calls
          if method == "POST" and path.endswith("/git/refs")]
  return commits, refs


@pytest.mark.asyncio
async def test_republish_refuses_an_undeclared_history_restart(monkeypatch):
  """A release that does not descend from the listing's previous one would
  break every existing install's update, so it is never published silently."""
  github_calls, captured = _history_publish_fakes(monkeypatch, compare_status=None)

  with pytest.raises(HTTPException) as raised:
    await _republish()

  assert raised.value.status_code == 409
  assert raised.value.detail["code"] == "release_history_restarted"
  assert raised.value.detail["retryable"] is False
  assert "history restart" in raised.value.detail["message"]
  assert _proof_writes(github_calls) == ([], [])
  assert captured == {}


@pytest.mark.asyncio
async def test_republish_refuses_a_release_behind_the_previous_one(monkeypatch):
  github_calls, _ = _history_publish_fakes(monkeypatch, compare_status="behind")

  with pytest.raises(HTTPException) as raised:
    await _republish()

  assert raised.value.detail["code"] == "release_history_restarted"
  assert _proof_writes(github_calls) == ([], [])


@pytest.mark.asyncio
async def test_declared_history_restart_marks_its_own_release_proof(monkeypatch):
  github_calls, captured = _history_publish_fakes(monkeypatch, compare_status=None)

  response = await _republish("Removed private data\nfrom old commits")

  assert response.status_code == 201
  (commit,), (ref,) = _proof_writes(github_calls)
  lines = commit["message"].splitlines()
  marker = lines.index("[mobius-store-history-restart]")
  # The publisher's reason is one line: it can never forge further lines.
  assert lines[marker + 1] == "Reason: Removed private data from old commits"
  assert "[mobius-store-proof:" in commit["message"]
  assert commit["parents"] == [_NEW_SOURCE]
  assert ref["ref"].startswith("refs/heads/mobius-release-")
  assert ref["ref"].endswith("-restart")
  assert captured["body"]["ownership_proof"]["parent_sha"] == _NEW_SOURCE


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "Not a restart"])
async def test_continuing_release_is_published_unmarked(monkeypatch, reason):
  """Continuity is checked from the previous proof's parent; a declared
  reason is ignored when the history did not actually restart."""
  github_calls, captured = _history_publish_fakes(monkeypatch, compare_status="ahead")

  response = await _republish(reason)

  assert response.status_code == 201
  (commit,), (ref,) = _proof_writes(github_calls)
  assert "[mobius-store-history-restart]" not in commit["message"]
  assert not ref["ref"].endswith("-restart")
  assert captured["body"]["github"]["commit_sha"] == "c" * 40


@pytest.mark.asyncio
async def test_first_listing_needs_no_history_check(monkeypatch):
  github_calls, _ = _history_publish_fakes(
    monkeypatch, compare_status=None,
    publications=[{
      "status": "live", "repository": "octo-owner/another-app",
      "commit_sha": _PREVIOUS_PROOF,
    }],
  )

  response = await _republish()

  assert response.status_code == 201
  assert not any("/compare/" in path for _, path, _ in github_calls)


@pytest.mark.asyncio
async def test_unreadable_previous_release_fails_closed_and_retryable(monkeypatch):
  github_calls, _ = _history_publish_fakes(
    monkeypatch, compare_status="ahead",
    publications=community.CommunityBrokerError(503, "down"),
  )

  with pytest.raises(HTTPException) as raised:
    await _republish()

  assert raised.value.status_code == 503
  assert raised.value.detail["code"] == "release_history_unavailable"
  assert raised.value.detail["retryable"] is True
  assert _proof_writes(github_calls) == ([], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(("existing", "reused"), [
  ("[mobius-store-history-restart]\nReason: first reason", True),
  ("", False),
])
async def test_restart_proof_branch_is_reused_only_when_it_declares_one(
  monkeypatch, existing, reused,
):
  """A retried declared restart reuses its own proof (keeping the reason it
  was first declared with); a plain proof never stands in for one."""
  marker = community._release_proof_marker(
    issuer="https://www.mobius.you", subject="user_owner",
    repository="octo-owner/pocket-list", parent_sha=_NEW_SOURCE,
    manifest_path="mobius.json",
  )
  github_calls, captured = _history_publish_fakes(
    monkeypatch, compare_status=None,
    existing_proof=f"Möbius App Store release proof\n\n{marker}\n\n{existing}",
  )

  if reused:
    response = await _republish("second reason")
    assert response.status_code == 201
    assert captured["body"]["github"]["commit_sha"] == "e" * 40
  else:
    with pytest.raises(HTTPException) as raised:
      await _republish("second reason")
    assert raised.value.status_code == 409
  assert _proof_writes(github_calls) == ([], [])


def test_history_restart_reason_is_trimmed_and_bounded():
  body = community.ExistingGitHubRevisionIn(
    repository="octo-owner/pocket-list", commit_sha=_NEW_SOURCE,
    history_restart_reason="  Removed a leaked key  ",
  )
  assert body.history_restart_reason == "Removed a leaked key"
  for invalid in ("   ", "x" * 501):
    with pytest.raises(ValueError):
      community.ExistingGitHubRevisionIn(
        repository="octo-owner/pocket-list", commit_sha=_NEW_SOURCE,
        history_restart_reason=invalid,
      )


@pytest.mark.asyncio
async def test_publication_pages_that_do_not_advance_fail_closed(monkeypatch):
  github_calls, _ = _history_publish_fakes(monkeypatch, compare_status="ahead")

  async def stuck_broker(method, path, **kwargs):
    if path == "/identity":
      return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}
    return {"items": [], "next_offset": kwargs["params"]["offset"]}, 200, {}

  monkeypatch.setattr(community.community_broker, "request", stuck_broker)

  with pytest.raises(HTTPException) as raised:
    await _republish()

  assert raised.value.status_code == 503
  assert raised.value.detail["code"] == "release_history_unavailable"
  assert _proof_writes(github_calls) == ([], [])


@pytest.mark.asyncio
async def test_github_failing_the_continuity_check_is_retryable(monkeypatch):
  github_calls, _ = _history_publish_fakes(monkeypatch, compare_status="ahead")
  answer = github_app_source.github_json

  async def compare_fails(client, method, path, **kwargs):
    if "/compare/" in path:
      raise HTTPException(502, "Server Error")
    return await answer(client, method, path, **kwargs)

  monkeypatch.setattr(github_app_source, "github_json", compare_fails)

  with pytest.raises(HTTPException) as raised:
    await _republish()

  assert raised.value.status_code == 503
  assert raised.value.detail["code"] == "release_history_unavailable"
  assert raised.value.detail["retryable"] is True
  assert _proof_writes(github_calls) == ([], [])


@pytest.mark.asyncio
async def test_retried_restart_already_live_reuses_its_restart_proof(monkeypatch):
  """The first attempt went live but its answer was lost: the live release is
  now that restart proof, which the same commit continues. The retry keeps the
  restart form, so it names the same proof commit again."""
  restart_proof = "e" * 40
  marker = community._release_proof_marker(
    issuer="https://www.mobius.you", subject="user_owner",
    repository="octo-owner/pocket-list", parent_sha=_NEW_SOURCE,
    manifest_path="mobius.json",
  )
  github_calls, captured = _history_publish_fakes(
    monkeypatch, compare_status=None,
    publications=[{
      "status": "live", "repository": "octo-owner/pocket-list",
      "commit_sha": restart_proof,
    }],
    existing_proof=(
      f"Möbius App Store release proof\n\n{marker}\n\n"
      "[mobius-store-history-restart]\nReason: first reason"
    ),
  )
  answer = github_app_source.github_json

  async def with_live_restart_proof(client, method, path, **kwargs):
    if method == "GET" and path.endswith("/git/commits/" + restart_proof):
      return {"tree": {"sha": "b" * 40}, "parents": [{"sha": _NEW_SOURCE}]}, 200
    return await answer(client, method, path, **kwargs)

  monkeypatch.setattr(github_app_source, "github_json", with_live_restart_proof)

  response = await _republish("first reason")

  assert response.status_code == 201
  assert captured["body"]["github"]["commit_sha"] == restart_proof
  assert _proof_writes(github_calls) == ([], [])
  assert any(path.endswith("-restart") for _, path, _ in github_calls)
