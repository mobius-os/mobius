"""POST /api/notifications/send: per-sender budgets and source-scoped tags."""

import pytest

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


def _rows(client, auth):
  return client.get("/api/notifications", headers=auth).json()


STEPS = ["Submitted", "In review", "Live"]


def test_running_work_keeps_one_history_row_until_its_result(
  client, auth, db, sent_pushes,
):
  """Each step updates the row and is news again; the result ends the bar."""
  headers = _app_auth(db, _app(db, "progress-app"))

  def send(title, current=None):
    response = client.post("/api/notifications/send", headers=headers, json={
      "title": title, "tag": "review:abc",
      **({"progress": {"steps": STEPS, "current": current}} if current else {}),
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]

  first = send("Submitted", 1)
  client.post("/api/notifications/read-all", headers=auth)
  assert send("In review", 2) == first
  (row,) = _rows(client, auth)
  assert (row["title"], row["read_at"]) == ("In review", None)
  assert row["progress"] == {"steps": STEPS, "current": 2}
  assert client.get("/api/notifications/new-count", headers=auth).json()["count"] == 1

  assert send("Live") == first
  (row,) = _rows(client, auth)
  assert (row["title"], row["progress"]) == ("Live", None)
  assert [push["title"] for push in sent_pushes] == ["Submitted", "In review", "Live"]

  # The work ended: what comes later under the same tag is separate history.
  assert send("Submitted again", 1) != first
  assert len(_rows(client, auth)) == 2


def test_only_the_sender_updates_its_running_notification(client, auth, db):
  """The same tag from another app, or a dismissed row, starts a new one."""
  progress = {"tag": "job", "progress": {"steps": STEPS, "current": 1}}
  mine, other = (_app_auth(db, _app(db, slug)) for slug in ("mine-app", "other-app"))
  for headers in (mine, other):
    client.post("/api/notifications/send", headers=headers, json={"title": "Started", **progress})
  assert len(_rows(client, auth)) == 2
  for row in _rows(client, auth):
    client.delete(f"/api/notifications/{row['id']}", headers=auth)
  client.post("/api/notifications/send", headers=mine, json={"title": "Done", "tag": "job"})
  assert [row["title"] for row in _rows(client, auth)] == ["Done"]


def test_two_chats_with_the_same_tag_keep_their_own_running_rows(client, auth, db):
  """The server names the chat, as notify_owner does, so either can end the row."""
  owner = db.query(models.Owner).one()
  headers = {}
  for chat_id in ("chat-a", "chat-b"):
    db.add(models.Chat(id=chat_id, title=chat_id))
    token = auth_mod.create_agent_token(chat_id, owner.username, owner.token_epoch)
    headers[chat_id] = {"Authorization": f"Bearer {token}"}
  db.commit()

  def send(chat_id, **body):
    response = client.post(
      "/api/notifications/send", headers=headers[chat_id], json={"tag": "build", **body},
    )
    assert response.status_code == 200, response.text

  running = {"steps": STEPS, "current": 1}
  send("chat-a", title="A started", progress=running)
  send("chat-b", title="B started", progress=running)
  send("chat-a", title="A done", source_type="agent", source_id="chat-a")
  assert sorted((row["title"], row["source_id"]) for row in _rows(client, auth)) == [
    ("A done", "chat-a"), ("B started", "chat-b"),
  ]


def test_a_result_survives_the_owner_dismissing_the_row_meanwhile(
  client, auth, db, sent_pushes, monkeypatch,
):
  from sqlalchemy.orm import Session
  from app import app_activity

  headers = _app_auth(db, _app(db, "racing-app"))
  client.post("/api/notifications/send", headers=headers, json={
    "title": "Started", "tag": "job", "progress": {"steps": STEPS, "current": 1},
  })
  mark = app_activity.mark_from_notification

  def dismissed_first(session, **source):
    monkeypatch.setattr(app_activity, "mark_from_notification", mark)
    with Session(db.get_bind()) as other:
      other.query(models.Notification).delete()
      other.commit()
    return mark(session, **source)

  monkeypatch.setattr(app_activity, "mark_from_notification", dismissed_first)
  response = client.post(
    "/api/notifications/send", headers=headers, json={"title": "Done", "tag": "job"},
  )
  (row,) = _rows(client, auth)
  assert (row["title"], row["id"]) == ("Done", response.json()["id"])
  assert [push["title"] for push in sent_pushes] == ["Started", "Done"]


def test_a_tag_without_progress_still_keeps_every_row(client, auth):
  for title in ("First message", "Second message"):
    client.post("/api/notifications/send", headers=auth, json={"title": title, "tag": "dm:a"})
  assert len(_rows(client, auth)) == 2


@pytest.mark.parametrize("body", [
  {"progress": {"steps": STEPS, "current": 1}},
  {"tag": "t", "progress": {"steps": STEPS, "current": 0}},
  {"tag": "t", "progress": {"steps": STEPS, "current": 4}},
  {"tag": "t", "progress": {"steps": ["One"], "current": 1}},
  {"tag": "t", "progress": {"steps": ["a"] * 6, "current": 1}},
  {"tag": "t", "progress": {"steps": ["a", "x" * 25], "current": 1}},
])
def test_progress_that_could_not_be_shown_or_updated_is_rejected(client, auth, body):
  response = client.post("/api/notifications/send", headers=auth, json={"title": "t", **body})
  assert response.status_code == 422
