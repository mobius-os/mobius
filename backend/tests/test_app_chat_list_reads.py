"""``GET /api/app-chats`` stays cheap as an app's chat history grows.

An app such as a review bot owns about a thousand chats and lists them on
every refresh. SQLite stores each chat's legacy transcript inline before the
listed columns, so the list must come from its covering index and never from
the chat rows; a scope narrows it in SQL; and an optional page walk returns
exactly the complete list.
"""
from datetime import datetime, timedelta

from sqlalchemy import event, text

from app import models, schema_migrations
from app.app_chat_scopes import chat_scope, chat_scope_is
from app.chat_writer import create_chat
from test_app_fixtures import create_local_app


def _app_auth(client, owner_token, name):
  app_id = create_local_app(
    client, {"Authorization": f"Bearer {owner_token}"}, name=name,
  )["id"]
  token = client.post(
    "/api/auth/app-token", json={"app_id": app_id},
    headers={"Authorization": f"Bearer {owner_token}"},
  ).json()["token"]
  return app_id, {"Authorization": f"Bearer {token}"}


def _create(client, auth, title, scope=None):
  body = {"title": title}
  if scope is not None:
    body["scope"] = scope
  created = client.post("/api/app-chats", json=body, headers=auth)
  assert created.status_code == 201, created.text
  return created.json()["id"]


def test_app_chat_list_never_reads_a_chat_transcript(client, owner_token, db):
  _, auth = _app_auth(client, owner_token, "transcript-free-lister")
  ids = {_create(client, auth, f"Review {n}") for n in range(3)}
  schema_migrations._add_app_chat_list_covering_index(db.get_bind())

  loaded_chats = []
  chat_selects = []

  def on_load(chat, _context):
    loaded_chats.append(chat.id)

  def capture_sql(_conn, _cursor, statement, parameters, _context, _many):
    if "FROM chats" in statement:
      chat_selects.append((statement, parameters))

  event.listen(models.Chat, "load", on_load)
  event.listen(db.get_bind(), "before_cursor_execute", capture_sql)
  try:
    listed = client.get("/api/app-chats", headers=auth)
  finally:
    event.remove(models.Chat, "load", on_load)
    event.remove(db.get_bind(), "before_cursor_execute", capture_sql)

  assert listed.status_code == 200, listed.text
  assert {row["id"] for row in listed.json()} == ids
  assert loaded_chats == [], "the app chat list must not hydrate Chat rows"
  assert chat_selects, "the list reads chats"
  for statement, _ in chat_selects:
    assert "chats.messages" not in statement, statement
  statement, parameters = chat_selects[0]
  plan = db.connection().exec_driver_sql(
    f"EXPLAIN QUERY PLAN {statement}", parameters,
  ).fetchall()
  assert any("COVERING INDEX ix_chats_app_list" in row[-1] for row in plan), (
    "every listed column must come from ix_chats_app_list; SQLite stores the "
    "transcript inline, so reading a chat row walks its whole history",
    plan,
  )


def test_app_chat_pages_walk_exactly_the_complete_list(client, owner_token, db):
  _, auth = _app_auth(client, owner_token, "paged-lister")
  _, other_auth = _app_auth(client, owner_token, "other-paged-lister")
  ids = [_create(client, auth, f"Chat {n}") for n in range(7)]
  foreign = _create(client, other_auth, "Not yours")
  base = datetime(2026, 10, 1, 12, 0, 0)
  # Two pairs share a sort time, and one chat has only its creation time, so
  # the page boundary must break ties by id and fall back like the full list.
  stamps = [base, base, base + timedelta(minutes=1), None, base - timedelta(hours=1),
            base + timedelta(minutes=1), base + timedelta(days=1)]
  for chat_id, stamp in zip(ids, stamps):
    chat = db.get(models.Chat, chat_id)
    chat.activity_at = stamp
    chat.updated_at = stamp
    if stamp is None:
      chat.created_at = base - timedelta(days=2)
  db.commit()

  complete = client.get("/api/app-chats", headers=auth)
  assert complete.status_code == 200, complete.text
  complete_ids = [row["id"] for row in complete.json()]
  assert sorted(complete_ids) == sorted(ids)
  assert complete_ids[0] == ids[6] and complete_ids[-1] == ids[3]

  for limit in (1, 2, 3, 7, 50):
    walked, before = [], None
    while True:
      query = f"/api/app-chats?limit={limit}" + (f"&before={before}" if before else "")
      page = client.get(query, headers=auth)
      assert page.status_code == 200, page.text
      rows = page.json()
      walked.extend(row["id"] for row in rows)
      if len(rows) < limit:
        break
      before = rows[-1]["id"]
    assert walked == complete_ids, limit

  # A chat deleted after it was read still marks its place.
  first_page = client.get("/api/app-chats?limit=2", headers=auth).json()
  db.get(models.Chat, first_page[-1]["id"]).deleted_at = datetime.now()
  db.commit()
  rest = client.get(f"/api/app-chats?before={first_page[-1]['id']}", headers=auth)
  assert [row["id"] for row in rest.json()] == complete_ids[2:]

  for cursor in ("no-such-chat", foreign):
    refused = client.get(f"/api/app-chats?limit=2&before={cursor}", headers=auth)
    assert refused.status_code == 422, refused.text


def test_app_chat_page_carries_usage_for_its_own_rows(client, owner_token, db):
  _, auth = _app_auth(client, owner_token, "paged-usage-lister")
  older = _create(client, auth, "Older")
  newer = _create(client, auth, "Newer")
  db.get(models.Chat, older).activity_at = datetime(2026, 10, 1)
  db.get(models.Chat, newer).activity_at = datetime(2026, 10, 2)
  for chat_id, tokens in ((older, 500), (newer, 70)):
    db.add(models.ChatRun(
      id=f"run-{chat_id}", chat_id=chat_id, status="completed",
      provider="claude", total_tokens=tokens, usage_json={"provider": "claude"},
    ))
  db.commit()

  complete = {row["id"]: row["usage"] for row in client.get("/api/app-chats", headers=auth).json()}
  first = client.get("/api/app-chats?limit=1", headers=auth).json()
  second = client.get(f"/api/app-chats?limit=1&before={newer}", headers=auth).json()

  assert [row["id"] for row in first] == [newer]
  assert [row["id"] for row in second] == [older]
  assert first[0]["usage"] == complete[newer]
  assert second[0]["usage"] == complete[older]
  assert second[0]["usage"]["totals"]["total_tokens"] == 500


def test_scope_filter_in_sql_selects_what_the_loaded_scope_reader_selects(
  client, owner_token, db,
):
  app_id, auth = _app_auth(client, owner_token, "scope-twin-lister")
  _create(client, auth, "Session A", scope="session:a")
  _create(client, auth, "Session A again", scope="  session:a  ")
  _create(client, auth, "Session B", scope="session:b")
  _create(client, auth, "Unscoped")
  _create(client, auth, "Quoted", scope='say "hi" — ünïcode')
  for chat_id, settings in (
    ("settings-null", None),
    ("settings-other-keys", {"model": "x"}),
    ("settings-numeric-scope", {"chat_scope": 7}),
    ("settings-empty-scope", {"chat_scope": ""}),
  ):
    db.add(create_chat(
      id=chat_id, title=chat_id, created_by_app_id=app_id,
      agent_settings_json=settings,
    ))
  db.add(create_chat(id="settings-malformed", title="m", created_by_app_id=app_id))
  db.commit()
  db.execute(text(
    "UPDATE chats SET agent_settings_json = '{not json' WHERE id = 'settings-malformed'"
  ))
  db.commit()

  def loaded_scope(row_id):
    raw = db.execute(text(
      "SELECT agent_settings_json FROM chats WHERE id = :id"
    ), {"id": row_id}).scalar()
    return chat_scope(type("Row", (), {"agent_settings_json": raw})())

  rows = [
    row_id for (row_id,) in db.execute(text(
      "SELECT id FROM chats WHERE created_by_app_id = :app"
    ), {"app": app_id})
  ]
  for scope in ("session:a", "session:b", 'say "hi" — ünïcode', "7", "x"):
    in_sql = {
      row_id for (row_id,) in db.query(models.Chat.id).filter(
        models.Chat.created_by_app_id == app_id, chat_scope_is(scope),
      )
    }
    assert in_sql == {row_id for row_id in rows if loaded_scope(row_id) == scope}, scope

  listed = client.get("/api/app-chats?scope=session:a", headers=auth)
  assert listed.status_code == 200, listed.text
  assert sorted(row["title"] for row in listed.json()) == ["Session A", "Session A again"]
