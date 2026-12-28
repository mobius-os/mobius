"""POST /api/notifications/send: per-sender budgets and source-scoped tags."""

from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import auth as auth_mod
from app import models
from app.routes.notifications import limiter as send_limiter


def _app(db, slug):
  app = models.App(
    slug=slug,
    source_dir=f"/tmp/mobius-tests/{slug}",
    name=slug, description="", jsx_source="export default function App(){}",
    compiled_path="/tmp/app.js",
  )
  db.add(app)
  db.commit()
  db.refresh(app)
  return app


def _app_auth(db, app):
  owner = db.query(models.Owner).one()
  token = auth_mod.create_app_token(
    app.id, owner.username, owner.token_epoch, app.token_nonce,
  )
  return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def sent_pushes(db, auth, monkeypatch):
  owner = db.query(models.Owner).one()
  db.add(models.PushSubscription(
    id="sub-send", owner_id=owner.id, endpoint="https://push.example/send",
    p256dh="p256", auth="auth",
  ))
  db.commit()
  sent = []
  monkeypatch.setattr(
    "app.push.send_push", lambda _sub, payload: sent.append(payload) or True,
  )
  return sent


@pytest.fixture
def enforced_send_limit(monkeypatch):
  monkeypatch.setattr(send_limiter, "enabled", True)
  send_limiter.reset()
  yield
  send_limiter.reset()


def test_one_apps_burst_does_not_exhaust_other_senders_budget(
  client, auth, db, enforced_send_limit,
):
  """Every local sender shares one peer address; the budget must not."""
  busy = _app(db, "busy-chat-app")
  quiet = _app(db, "quiet-app")
  busy_auth = _app_auth(db, busy)

  statuses = [
    client.post(
      "/api/notifications/send", headers=busy_auth, json={"title": f"m{i}"},
    ).status_code
    for i in range(61)
  ]
  assert statuses[:60] == [200] * 60
  assert statuses[60] == 429

  assert client.post(
    "/api/notifications/send", headers=_app_auth(db, quiet),
    json={"title": "unaffected app"},
  ).status_code == 200
  assert client.post(
    "/api/notifications/send", headers=auth, json={"title": "unaffected owner"},
  ).status_code == 200


def test_app_tag_is_scoped_to_the_sending_app(client, db, sent_pushes):
  """An app cannot name another source's tag, even by spoofing its source."""
  app = _app(db, "tagging-app")
  response = client.post(
    "/api/notifications/send", headers=_app_auth(db, app),
    json={
      "title": "New message", "tag": "group:abc",
      "source_type": "system", "source_id": "999",
    },
  )
  assert response.status_code == 200, response.text
  assert sent_pushes[-1]["tag"] == f"app:{app.id}:group:abc"


def test_app_can_reuse_its_longest_target_intent_as_its_tag(
  client, db, sent_pushes,
):
  """The tag accepts exactly the shell's app-intent shape (1-128 chars)."""
  app = _app(db, "intent-tag-app")
  intent = "dm:" + "h" * 125
  response = client.post(
    "/api/notifications/send", headers=_app_auth(db, app),
    json={
      "title": "New message", "tag": intent,
      "target": f"/shell/?app={app.id}&intent={intent}",
    },
  )
  assert response.status_code == 200, response.text
  assert sent_pushes[-1]["tag"] == f"app:{app.id}:{intent}"


def test_untagged_push_carries_no_tag(client, auth, sent_pushes):
  assert client.post(
    "/api/notifications/send", headers=auth, json={"title": "Plain"},
  ).status_code == 200
  assert sent_pushes[-1]["tag"] is None


@pytest.mark.parametrize("tag", ["", "has space", "x" * 129, "a/b", "<tag>"])
def test_tag_outside_the_short_safe_charset_is_rejected(client, auth, tag):
  response = client.post(
    "/api/notifications/send", headers=auth, json={"title": "t", "tag": tag},
  )
  assert response.status_code == 422


@pytest.mark.parametrize("overrides", [
  {"title": "x" * 501},
  {"body": "x" * 8001},
  {"icon": "https://tracker.example/pixel.png"},
  {"icon": "//tracker.example/pixel.png"},
  # Browser URL parsing removes these controls, turning /<control>/ into //.
  {"icon": "/\n/tracker.example/pixel.png"},
  {"icon": "/\r/tracker.example/pixel.png"},
  {"icon": "/\t/tracker.example/pixel.png"},
  {"target": "/shell/?app=1&x=" + "x" * 2048},
  {"actions": [{"action": f"a{i}", "title": "Go"} for i in range(5)]},
  {"actions": [{"action": "open", "title": "x" * 201}]},
])
def test_app_notification_fields_are_bounded(client, auth, db, overrides):
  """An app token is untrusted code: it cannot store megabytes per notification
  in the owner's history or make the owner's device fetch an external icon."""
  headers = _app_auth(db, _app(db, "bounded-sender"))
  res = client.post(
    "/api/notifications/send", headers=headers,
    json={"title": "Ping", "body": "hello", **overrides},
  )
  assert res.status_code == 422, res.text
  assert client.get("/api/notifications", headers=auth).json() == []


def test_app_notification_accepts_same_origin_icon_and_readable_text(client, auth, db):
  headers = _app_auth(db, _app(db, "ordinary-sender"))
  res = client.post("/api/notifications/send", headers=headers, json={
    "title": "t" * 500, "body": "b" * 8000, "icon": "/icons/icon-192.png",
  })
  assert res.status_code == 200, res.text
  row = client.get("/api/notifications", headers=auth).json()[0]
  assert row["icon"] == "/icons/icon-192.png"


def _history(db):
  db.expire_all()
  return db.query(models.Notification).all()


def test_a_repeated_idempotency_key_returns_the_first_send(
  client, db, sent_pushes,
):
  """A sender that timed out and retried adds no second row or push."""
  headers = _app_auth(db, _app(db, "retrying-app"))
  send = {"title": "Card due", "idempotency_key": "card-7-due"}
  first = client.post("/api/notifications/send", headers=headers, json=send)
  retry = client.post("/api/notifications/send", headers=headers, json=send)

  assert first.status_code == retry.status_code == 200
  assert retry.json() == first.json()
  assert [row.id for row in _history(db)] == [first.json()["id"]]
  assert len(sent_pushes) == 1


def test_different_idempotency_keys_are_separate_notifications(
  client, db, sent_pushes,
):
  headers = _app_auth(db, _app(db, "two-key-app"))
  ids = {
    client.post(
      "/api/notifications/send", headers=headers,
      json={"title": "Card due", "idempotency_key": key},
    ).json()["id"]
    for key in ("card-7-due", "card-8-due")
  }
  assert len(ids) == len(_history(db)) == len(sent_pushes) == 2


def test_sends_without_a_key_stay_separate_notifications(
  client, auth, db, sent_pushes,
):
  for _ in range(2):
    assert client.post(
      "/api/notifications/send", headers=auth, json={"title": "Same text"},
    ).status_code == 200
  assert len(_history(db)) == len(sent_pushes) == 2


def test_idempotency_keys_are_scoped_to_the_sender(
  client, auth, db, sent_pushes,
):
  """One app cannot suppress another's notification by guessing its key."""
  senders = [
    _app_auth(db, _app(db, "key-app-a")),
    _app_auth(db, _app(db, "key-app-b")),
    auth,
  ]
  ids = {
    client.post(
      "/api/notifications/send", headers=headers,
      json={"title": "Ping", "idempotency_key": "shared-key"},
    ).json()["id"]
    for headers in senders
  }
  assert len(ids) == len(_history(db)) == len(sent_pushes) == 3


@contextmanager
def _before_notification_flush(action):
  """Run ``action`` once, just before a session first flushes a new
  notification, with that pending row."""
  fired = []

  def listener(session, _context, _instances):
    pending = next(
      (row for row in session.new if isinstance(row, models.Notification)), None,
    )
    if pending is not None and not fired:
      fired.append(pending)
      action(pending)

  event.listen(Session, "before_flush", listener)
  try:
    yield fired
  finally:
    event.remove(Session, "before_flush", listener)


@pytest.mark.parametrize("with_activity", [False, True])
def test_a_concurrent_duplicate_loses_to_the_saved_row(
  client, db, sent_pushes, with_activity,
):
  """The primary key, not a prior lookup, decides: a duplicate committed after
  this send checked for one makes this send attach to it without a push,
  whether or not the competing send already marked the app's activity."""
  from app.database import SessionLocal

  app = _app(db, f"racing-app-{with_activity}")
  headers = _app_auth(db, app)
  send = {"title": "Card due", "idempotency_key": "card-9-due"}

  def commit_competing_row(pending):
    with SessionLocal() as other:
      other.add(models.Notification(
        id=pending.id, owner_id=pending.owner_id, source_type="app",
        source_id=pending.source_id, title="Card due",
      ))
      if with_activity:
        other.add(models.AppActivityState(
          app_id=app.id, activity_at=datetime.now(UTC), unseen=True,
        ))
      other.commit()

  with _before_notification_flush(commit_competing_row) as fired:
    response = client.post("/api/notifications/send", headers=headers, json=send)

  assert fired
  assert response.status_code == 200, response.text
  assert [row.id for row in _history(db)] == [response.json()["id"]]
  assert sent_pushes == []


@pytest.mark.parametrize("sender", ["app", "owner"])
def test_a_failed_save_is_reported_so_the_sender_retries(
  client, auth, db, sent_pushes, sender,
):
  """An id with no row would tell a retrying sender to stop."""
  headers = _app_auth(db, _app(db, "locked-app")) if sender == "app" else auth

  def database_is_locked(_pending):
    raise OperationalError("INSERT", {}, Exception("database is locked"))

  with _before_notification_flush(database_is_locked):
    response = client.post(
      "/api/notifications/send", headers=headers,
      json={"title": "Card due", "idempotency_key": "card-10-due"},
    )

  assert response.status_code == 503, response.text
  assert _history(db) == []
  assert sent_pushes == []


def test_a_failure_after_the_save_is_not_reported_as_unsaved(
  client, db, sent_pushes, monkeypatch,
):
  """Only a failed save answers 503: a sender retrying a saved, pushed
  notification without a key would duplicate it."""
  headers = _app_auth(db, _app(db, "stale-sub-app"))

  def stale_endpoint(_sub, payload):
    sent_pushes.append(payload)
    return False

  def cleanup_fails(_session):
    if sent_pushes:
      raise OperationalError("DELETE", {}, Exception("database is locked"))

  monkeypatch.setattr("app.push.send_push", stale_endpoint)
  event.listen(Session, "before_commit", cleanup_fails)
  try:
    with pytest.raises(OperationalError):
      client.post(
        "/api/notifications/send", headers=headers,
        json={"title": "Card due", "idempotency_key": "card-11-due"},
      )
  finally:
    event.remove(Session, "before_commit", cleanup_fails)

  assert len(_history(db)) == len(sent_pushes) == 1


def test_a_reused_app_id_does_not_inherit_the_old_apps_keys(
  client, db, sent_pushes,
):
  """A purged app's notifications stay in history after its id is reused."""
  old = _app(db, "purged-app")
  send = {"title": "Daily", "idempotency_key": "daily"}
  first = client.post("/api/notifications/send", headers=_app_auth(db, old), json=send)
  app_id = old.id
  db.delete(old)
  db.commit()
  new = models.App(
    id=app_id, slug="new-app", source_dir="/tmp/mobius-tests/new-app",
    name="new-app", description="", jsx_source="export default function App(){}",
    compiled_path="/tmp/app.js",
  )
  db.add(new)
  db.commit()
  db.refresh(new)
  second = client.post("/api/notifications/send", headers=_app_auth(db, new), json=send)

  assert first.status_code == second.status_code == 200, second.text
  assert first.json()["id"] != second.json()["id"]
  assert len(_history(db)) == len(sent_pushes) == 2


@pytest.mark.parametrize("key", ["", "has space", "k" * 129, "a/b"])
def test_idempotency_key_outside_the_tag_shape_is_rejected(client, auth, key):
  response = client.post(
    "/api/notifications/send", headers=auth,
    json={"title": "t", "idempotency_key": key},
  )
  assert response.status_code == 422
