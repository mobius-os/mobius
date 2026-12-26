"""Tests for the gated, redacted chat-log read API (capability B).

These lock in the two things that matter: the permission gate (owner
always; app needs chat_log_access>=summary) and the server-side
structural redaction (tool/thinking/question/error blocks, attachments,
hidden/pending messages, fs-path augmentation, and secrets never leave
the server).
"""
from app.chat_writer import create_chat

from app import models


def _make_app(db, name, chat_log_access="none"):
  slug = name.lower().replace(" ", "-")
  app = models.App(
    slug=slug,
    source_dir=f"/tmp/mobius-tests/{slug}",
    name=name,
    description="",
    jsx_source="export default () => null",
    chat_log_access=chat_log_access,
  )
  db.add(app)
  db.commit()
  db.refresh(app)
  return app


def _app_token(client, owner_token, app_id):
  r = client.post(
    "/api/auth/app-token", json={"app_id": app_id},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert r.status_code == 200, r.text
  return r.json()["token"]


def _seed_chat(db, chat_id="logchat"):
  """A chat whose transcript exercises every redaction case."""
  chat = create_chat(
    id=chat_id,
    title="My grocery list and stuff",
    messages=[
      {
        "role": "user",
        "content": (
          "Please summarize my notes\n\n"
          "[Files in this session:\n"
          "- notes.txt → /data/chats/x/notes.txt (text/plain, 3 KB)]"
        ),
        "attachments": [{"name": "notes.txt", "path": "/data/x/notes.txt"}],
        "ts": 1,
      },
      {
        "role": "assistant",
        "content": "Done, here is the summary.",
        "blocks": [
          {"type": "text", "content": "Done, here is the summary."},
          {
            "type": "tool",
            "tool": "Bash",
            "input": "cat /data/cli-auth/claude/.credentials.json",
            "output": "accessToken: sk-ant-api03-ABCDEFGHIJKLMNOP",
            "status": "done",
          },
          {
            "type": "thinking",
            "content": "owner jwt is "
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.ZZZZZZZZZZZZ",
          },
          {"type": "error", "message": "failed at /data/secret/path"},
          {"type": "question", "questions": [{"question": "Which one?"}]},
        ],
      },
      {
        "role": "user",
        "content": "hidden answer api_key=TOPSECRET12345",
        "hidden": True,
        "ts": 2,
      },
    ],
    pending_messages=[{"role": "user", "content": "queued and unseen", "ts": 3}],
  )
  db.add(chat)
  db.commit()
  db.refresh(chat)
  return chat


def test_chat_logs_summary_strips_tool_blocks_and_secrets(
  client, owner_token, db,
):
  _seed_chat(db)
  app = _make_app(db, "reader", chat_log_access="summary")
  token = _app_token(client, owner_token, app.id)

  r = client.get(
    "/api/chat-logs/logchat",
    headers={"Authorization": f"Bearer {token}"},
  )
  assert r.status_code == 200, r.text
  body = r.json()
  flat = " ".join(m["text"] for m in body["messages"])

  # Tool block command + output gone.
  assert "cat /data/cli-auth" not in flat
  assert "sk-ant-api03" not in flat
  # Thinking block + the JWT it quoted gone.
  assert "eyJhbGci" not in flat
  # Error + question block content gone.
  assert "/data/secret/path" not in flat
  assert "Which one?" not in flat
  # fs-path augmentation block + attachment path gone.
  assert "/data/chats/x/notes.txt" not in flat
  assert "[Files in this session" not in flat
  # Hidden + pending messages gone.
  assert "TOPSECRET" not in flat
  assert "queued and unseen" not in flat
  # No structural fields leak through — whitelist is {role, text}.
  for m in body["messages"]:
    assert set(m.keys()) == {"role", "text"}, m
  # Legit conversational text survives.
  assert "Please summarize my notes" in flat
  assert "Done, here is the summary." in flat


def test_chat_logs_list_scrubs_title_and_reports_visible_count(
  client, owner_token, db,
):
  _seed_chat(db)
  app = _make_app(db, "reader", chat_log_access="summary")
  token = _app_token(client, owner_token, app.id)

  r = client.get(
    "/api/chat-logs",
    headers={"Authorization": f"Bearer {token}"},
  )
  assert r.status_code == 200, r.text
  items = r.json()["items"]
  assert len(items) == 1
  entry = items[0]
  assert entry["id"] == "logchat"
  # message_count reflects post-redaction visible messages (the user
  # turn + the assistant text turn = 2; hidden + pending excluded).
  assert entry["message_count"] == 2
  # Excerpt is redacted (no fs-path augmentation) + non-empty.
  assert entry["excerpt"]
  assert "[Files in this session" not in entry["excerpt"]


def test_app_without_grant_gets_403(client, owner_token, db):
  _seed_chat(db)
  app = _make_app(db, "nosy")  # chat_log_access defaults to 'none'
  token = _app_token(client, owner_token, app.id)

  r = client.get(
    "/api/chat-logs",
    headers={"Authorization": f"Bearer {token}"},
  )
  assert r.status_code == 403, r.text
  r = client.get(
    "/api/chat-logs/logchat",
    headers={"Authorization": f"Bearer {token}"},
  )
  assert r.status_code == 403, r.text


def test_owner_token_reads_chat_logs_without_a_grant(client, owner_token, db):
  """The permission map governs apps, not the owner — owner always passes."""
  _seed_chat(db)
  r = client.get(
    "/api/chat-logs",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert r.status_code == 200, r.text
  assert r.json()["items"][0]["id"] == "logchat"


def test_revoking_grant_blocks_next_request_without_reissuing_token(
  client, owner_token, db,
):
  """Permission is read from the App row at request time — flipping the
  column to 'none' revokes on the very next call with the SAME token."""
  _seed_chat(db)
  app = _make_app(db, "reader", chat_log_access="summary")
  token = _app_token(client, owner_token, app.id)

  ok = client.get(
    "/api/chat-logs", headers={"Authorization": f"Bearer {token}"},
  )
  assert ok.status_code == 200

  app.chat_log_access = "none"
  db.commit()

  revoked = client.get(
    "/api/chat-logs", headers={"Authorization": f"Bearer {token}"},
  )
  assert revoked.status_code == 403


def test_owner_approval_unblocks_deleted_scope_on_the_existing_app_token(
  client, owner_token, db,
):
  """The explicit grant path and live-row request gate form one contract."""
  from datetime import datetime

  chat = _seed_chat(db, chat_id="approved-deleted")
  chat.deleted_at = datetime.now()
  app = _make_app(db, "approval-reader", chat_log_access="summary")
  token = _app_token(client, owner_token, app.id)
  headers = {"Authorization": f"Bearer {token}"}

  denied = client.get(
    "/api/chat-logs",
    params={"include_deleted": True},
    headers=headers,
  )
  assert denied.status_code == 403

  approved = client.patch(
    f"/api/apps/{app.id}",
    json={"chat_log_access": "summary_with_deleted"},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert approved.status_code == 200, approved.text

  allowed = client.get(
    "/api/chat-logs",
    params={"include_deleted": True},
    headers=headers,
  )
  assert allowed.status_code == 200, allowed.text
  assert "approved-deleted" in {
    item["id"] for item in allowed.json()["items"]
  }


def test_chat_logs_excludes_soft_deleted_chats(client, owner_token, db):
  from datetime import UTC, datetime
  chat = _seed_chat(db, chat_id="goner")
  chat.deleted_at = datetime.now(UTC)
  db.commit()

  app = _make_app(db, "reader", chat_log_access="summary")
  token = _app_token(client, owner_token, app.id)

  lst = client.get(
    "/api/chat-logs", headers={"Authorization": f"Bearer {token}"},
  )
  assert lst.status_code == 200
  assert all(i["id"] != "goner" for i in lst.json()["items"])
  one = client.get(
    "/api/chat-logs/goner", headers={"Authorization": f"Bearer {token}"},
  )
  assert one.status_code == 404


def test_recoverable_deleted_chats_need_explicit_higher_tier(
  client, owner_token, db,
):
  from datetime import UTC, datetime, timedelta

  active = _seed_chat(db, chat_id="active")
  deleted = _seed_chat(db, chat_id="recoverable")
  expired = _seed_chat(db, chat_id="expired")
  active.activity_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2)
  deleted.deleted_at = datetime.now(UTC).replace(tzinfo=None)
  expired.deleted_at = (
    datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  )
  db.commit()

  summary = _make_app(db, "active-only", chat_log_access="summary")
  summary_headers = {
    "Authorization": (
      f"Bearer {_app_token(client, owner_token, summary.id)}"
    ),
  }
  denied = client.get(
    "/api/chat-logs",
    params={"include_deleted": True},
    headers=summary_headers,
  )
  assert denied.status_code == 403
  denied_detail = client.get(
    "/api/chat-logs/recoverable",
    params={"include_deleted": True},
    headers=summary_headers,
  )
  assert denied_detail.status_code == 403

  reader = _make_app(
    db, "lifecycle-reader", chat_log_access="summary_with_deleted",
  )
  headers = {
    "Authorization": f"Bearer {_app_token(client, owner_token, reader.id)}",
  }
  default_list = client.get("/api/chat-logs", headers=headers)
  assert default_list.status_code == 200
  assert "recoverable" not in {
    item["id"] for item in default_list.json()["items"]
  }

  lifecycle_list = client.get(
    "/api/chat-logs",
    params={"include_deleted": True},
    headers=headers,
  )
  assert lifecycle_list.status_code == 200, lifecycle_list.text
  items = {item["id"]: item for item in lifecycle_list.json()["items"]}
  assert {"active", "recoverable"} <= set(items)
  assert "expired" not in items
  assert items["active"]["deleted_at"] is None
  assert items["recoverable"]["deleted_at"] is not None
  # The deletion itself is the durable-consumer recency signal.
  assert items["recoverable"]["recency_at"] == items["recoverable"]["deleted_at"]

  detail = client.get(
    "/api/chat-logs/recoverable",
    params={"include_deleted": True},
    headers=headers,
  )
  assert detail.status_code == 200, detail.text
  assert detail.json()["deleted_at"] is not None
  assert detail.json()["tier"] == "summary"
  assert detail.json()["messages"]

  expired_detail = client.get(
    "/api/chat-logs/expired",
    params={"include_deleted": True},
    headers=headers,
  )
  assert expired_detail.status_code == 404


def test_deleted_chat_keyset_uses_deletion_recency_at_page_boundary(
  client, owner_token, db,
):
  """A newly deleted old chat must not make the next page skip newer work."""
  from datetime import datetime, timedelta

  now = datetime.now()
  deleted = _seed_chat(db, chat_id="deleted-boundary")
  active_mid = _seed_chat(db, chat_id="active-mid")
  active_old = _seed_chat(db, chat_id="active-old")
  deleted.activity_at = now - timedelta(days=6)
  deleted.deleted_at = now
  active_mid.activity_at = now - timedelta(days=1)
  active_old.activity_at = now - timedelta(days=2)
  db.commit()

  reader = _make_app(
    db, "keyset-reader", chat_log_access="summary_with_deleted",
  )
  headers = {
    "Authorization": f"Bearer {_app_token(client, owner_token, reader.id)}",
  }
  first = client.get(
    "/api/chat-logs",
    params={"include_deleted": True, "limit": 1},
    headers=headers,
  )

  assert first.status_code == 200, first.text
  first_body = first.json()
  assert [item["id"] for item in first_body["items"]] == [
    "deleted-boundary",
  ]
  assert first_body["next_before"]["recency_at"] == (
    first_body["items"][0]["deleted_at"]
  )

  second = client.get(
    "/api/chat-logs",
    params={
      "include_deleted": True,
      "limit": 1,
      "before_recency": first_body["next_before"]["recency_at"],
      "before_id": first_body["next_before"]["id"],
    },
    headers=headers,
  )

  assert second.status_code == 200, second.text
  assert [item["id"] for item in second.json()["items"]] == ["active-mid"]


def test_chat_logs_install_validates_chat_log_access_value():
  """install.py rejects an out-of-range chat_log_access tier."""
  from fastapi import HTTPException
  from app.install import _validate_manifest

  good = {
    "id": "x", "name": "X", "version": "1", "description": "d",
    "entry": "index.jsx",
    "permissions": {"chat_log_access": "summary"},
  }
  _validate_manifest(good)  # no raise
  _validate_manifest({
    **good,
    "permissions": {"chat_log_access": "summary_with_deleted"},
  })

  for retired_or_invalid in ("full", "everything"):
    bad = dict(
      good,
      permissions={"chat_log_access": retired_or_invalid},
    )
    try:
      _validate_manifest(bad)
      assert False, "expected HTTPException for bad chat_log_access"
    except HTTPException as exc:
      assert exc.status_code == 400


def test_chat_logs_orders_by_activity_not_updated(client, owner_token, db):
  """Recency follows activity_at, matching the owner's drawer.

  updated_at also moves on non-activity writes (a snapshot backfill
  once bumped it for 312 historical chats), so a row whose updated_at
  is newest but whose activity_at is oldest must still list last.
  """
  from datetime import datetime

  old = _seed_chat(db, chat_id="old-activity")
  new = _seed_chat(db, chat_id="new-activity")
  # The "old" chat was touched by a migration (fresh updated_at) but
  # its real activity predates the "new" chat's.
  old.activity_at = datetime(2026, 1, 1)
  old.updated_at = datetime(2026, 7, 1)
  new.activity_at = datetime(2026, 6, 1)
  new.updated_at = datetime(2026, 2, 1)
  db.commit()

  app = _make_app(db, "orderer", chat_log_access="summary")
  token = _app_token(client, owner_token, app.id)
  lst = client.get(
    "/api/chat-logs", headers={"Authorization": f"Bearer {token}"},
  )
  assert lst.status_code == 200
  ids = [i["id"] for i in lst.json()["items"]]
  assert ids.index("new-activity") < ids.index("old-activity")
  entries = {item["id"]: item for item in lst.json()["items"]}
  assert entries["new-activity"]["recency_at"].startswith("2026-06-01")


def test_chat_logs_keyset_pages_without_offset_drift(
  client, owner_token, db,
):
  from datetime import datetime

  newest = _seed_chat(db, chat_id="newest")
  middle = _seed_chat(db, chat_id="middle")
  oldest = _seed_chat(db, chat_id="oldest")
  newest.activity_at = datetime(2026, 6, 3)
  middle.activity_at = datetime(2026, 6, 2)
  oldest.activity_at = datetime(2026, 6, 1)
  db.commit()
  app = _make_app(db, "pager", chat_log_access="summary")
  token = _app_token(client, owner_token, app.id)
  headers = {"Authorization": f"Bearer {token}"}

  first = client.get("/api/chat-logs?limit=2", headers=headers)
  assert first.status_code == 200, first.text
  assert [item["id"] for item in first.json()["items"]] == [
    "newest", "middle",
  ]
  marker = first.json()["next_before"]
  assert marker == {
    "recency_at": first.json()["items"][-1]["recency_at"],
    "id": "middle",
  }

  # A new head row would shift an offset page. The immutable key from the
  # prior page still lands directly after `middle`, so `oldest` is not skipped.
  inserted = _seed_chat(db, chat_id="inserted-later")
  inserted.activity_at = datetime(2026, 6, 4)
  db.commit()
  second = client.get(
    "/api/chat-logs",
    params={
      "limit": 2,
      "before_recency": marker["recency_at"],
      "before_id": marker["id"],
    },
    headers=headers,
  )
  assert second.status_code == 200, second.text
  assert [item["id"] for item in second.json()["items"]] == ["oldest"]
  assert second.json()["next_before"] is None


def test_chat_logs_list_counts_live_replies_without_a_lazy_load_per_chat(
  client, owner_token, db, monkeypatch,
):
  from sqlalchemy import event

  from app.database import engine

  for index in range(3):
    chat = _seed_chat(db, chat_id=f"live{index}")
    chat.live_assistant = {
      "role": "assistant", "content": "streaming",
      "blocks": [{"type": "text", "content": "streaming"}],
    }
    db.commit()
  statements = []

  def record(_conn, _cursor, statement, *_args):
    statements.append(statement)

  event.listen(engine, "before_cursor_execute", record)
  try:
    r = client.get(
      "/api/chat-logs", headers={"Authorization": f"Bearer {owner_token}"},
    )
  finally:
    event.remove(engine, "before_cursor_execute", record)
  assert r.status_code == 200, r.text
  # Two stored visible messages plus each chat's in-flight reply.
  assert [item["message_count"] for item in r.json()["items"]] == [3, 3, 3]
  live_reads = [s for s in statements if "FROM chat_live_assistants" in s]
  assert len(live_reads) == 1, live_reads


def test_chat_logs_list_pages_by_covering_index_and_loads_only_the_page(
  client, owner_token, db,
):
  """Sorting the list must not fetch every live chat's row.

  SQLite keeps each chat's inline legacy transcript ahead of its later columns,
  so a statement that selects whole chats walks every transcript before the
  page is cut (seconds on a cold page cache). The ordering statement selects
  ids only, answered from the drawer's covering index; the full rows are then
  read for the requested page alone.
  """
  from sqlalchemy import event

  from app import schema_migrations
  from app.database import engine

  # A real install has the drawer's covering index; create_all does not make it.
  schema_migrations._add_chat_archive(engine)
  for index in range(4):
    _seed_chat(db, chat_id=f"paged{index}")
  statements = []

  def record(_conn, _cursor, statement, params, *_args):
    if statement.lstrip().startswith("SELECT") and "FROM chats" in statement:
      statements.append((statement, params))

  event.listen(engine, "before_cursor_execute", record)
  try:
    r = client.get(
      "/api/chat-logs?limit=2", headers={"Authorization": f"Bearer {owner_token}"},
    )
  finally:
    event.remove(engine, "before_cursor_execute", record)

  assert r.status_code == 200, r.text
  assert len(r.json()["items"]) == 2
  assert r.json()["next_cursor"] == 2
  (ordering, params), = [item for item in statements if "ORDER BY" in item[0]]
  assert ordering.startswith("SELECT chats.id AS chats_id \nFROM chats")
  with engine.connect() as conn:
    plan = [row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + ordering, params)]
  assert any("COVERING INDEX ix_chats_drawer_v2" in line for line in plan), plan
  loads = [item for item in statements if item is not (ordering, params) and "chats.id IN" in item[0]]
  assert len(loads) == 1 and len(loads[0][1]) == 2, loads


def test_chat_logs_list_takes_one_snapshot_before_its_first_read(
  client, owner_token, db,
):
  """The id query and the page load must read the same SQLite snapshot.

  Under Python's legacy sqlite3 transaction mode a SELECT starts no
  transaction, so the snapshot is pinned with an explicit BEGIN. It has to
  come before the id query: next_before is built from the loaded rows, and a
  second snapshot could repeat rows on the next keyset page.
  """
  from sqlalchemy import event

  from app.database import engine

  for index in range(3):
    _seed_chat(db, chat_id=f"snap{index}")
  statements = []

  def record(_conn, _cursor, statement, *_args):
    statements.append(statement.lstrip())

  event.listen(engine, "before_cursor_execute", record)
  try:
    r = client.get(
      "/api/chat-logs?limit=2", headers={"Authorization": f"Bearer {owner_token}"},
    )
  finally:
    event.remove(engine, "before_cursor_execute", record)

  assert r.status_code == 200, r.text
  begin = statements.index("BEGIN")
  chat_reads = [
    i for i, s in enumerate(statements) if s.startswith("SELECT") and "FROM chats" in s
  ]
  assert chat_reads and begin < chat_reads[0], statements


# ---------------------------------------------------------------- live state

def _request(db, chat_id, key, spec, *, shown=True, muted=False):
  import uuid

  row = models.OwnerInputRequest(
    id=str(uuid.uuid4()), chat_id=chat_id, key=key, spec_json=spec,
    shown_spec_json=spec if shown else None, blocks_json={}, status="open",
    revision=1, shown_revision=1 if shown else None, muted_revision=1 if muted else None,
  )
  db.add(row)
  db.commit()
  return row.id


_APPROVAL = {
  "kind": "approval", "prompt": "Merge the private roadmap?",
  "context": "Roadmap context sentence", "work_key": "merge:roadmap",
  "fields": [{"options": [{"id": "0", "label": "Merge roadmap now"}]}],
}
_SECRET = {
  "kind": "secret",
  "secure_input": {
    "title": "Paste the payments key", "description": "Payments key description",
    "fields": [{"name": "token", "label": "Payments token label"}],
  },
}


def _reader_auth(client, owner_token, db):
  app = _make_app(db, "live reader", chat_log_access="summary")
  return {"Authorization": f"Bearer {_app_token(client, owner_token, app.id)}"}


def test_chat_logs_carry_live_state_and_request_identities_only(
  client, owner_token, db,
):
  _seed_chat(db, chat_id="asks")
  _seed_chat(db, chat_id="card")
  _seed_chat(db, chat_id="quiet")
  approval = _request(db, "asks", "merge", _APPROVAL)
  secret = _request(db, "asks", "key", _SECRET, muted=True)
  _request(db, "asks", "draft", {"kind": "question", "prompt": "Not shown yet"}, shown=False)
  db.get(models.Chat, "card").pending_question_id = "q-legacy"
  db.commit()
  auth = _reader_auth(client, owner_token, db)

  r = client.get("/api/chat-logs", headers=auth)
  assert r.status_code == 200, r.text
  items = {item["id"]: item for item in r.json()["items"]}
  assert items["asks"]["open_requests"] == [
    {"id": approval, "kind": "approval", "revision": 1},
    {"id": secret, "kind": "secret", "revision": 1, "muted": True},
  ]
  assert items["card"]["open_requests"] == [
    {"id": "q-legacy", "kind": "question_card", "revision": None},
  ]
  assert items["quiet"]["open_requests"] == []
  for item in items.values():
    assert item["running"] is False and item["waiting"] is False

  detail = client.get("/api/chat-logs/asks", headers=auth)
  assert detail.status_code == 200, detail.text
  assert detail.json()["open_requests"] == items["asks"]["open_requests"]
  assert detail.json()["running"] is False and detail.json()["waiting"] is False

  # Identities only: no wording, option, context, binding or secret label.
  for leaked in ("private roadmap", "Roadmap context", "Merge roadmap now",
                 "merge:roadmap", "payments key", "Payments key description",
                 "Payments token label", "Not shown yet"):
    assert leaked not in r.text and leaked not in detail.text, leaked


def test_chat_logs_report_running_and_waiting_as_the_drawer_does(
  client, owner_token, db, monkeypatch,
):
  from app.routes import chats as chats_route

  for chat_id in ("busy", "armed", "idle"):
    _seed_chat(db, chat_id=chat_id)
  real_running = chats_route.is_chat_running
  monkeypatch.setattr(
    chats_route, "is_chat_running", lambda cid: cid == "busy" or real_running(cid),
  )
  monkeypatch.setattr(
    chats_route, "background_helper_chat_ids", lambda _db, _ids=None: {"armed"},
  )
  auth = _reader_auth(client, owner_token, db)

  items = {item["id"]: item for item in client.get("/api/chat-logs", headers=auth).json()["items"]}
  drawer = {
    row["id"]: row for row in client.get(
      "/api/chats?ids=busy&ids=armed&ids=idle",
      headers={"Authorization": f"Bearer {owner_token}"},
    ).json()
  }
  for chat_id in ("busy", "armed", "idle"):
    assert (items[chat_id]["running"], items[chat_id]["waiting"]) == (
      drawer[chat_id]["running"], drawer[chat_id]["waiting"],
    ), chat_id
  assert (items["busy"]["running"], items["armed"]["waiting"]) == (True, True)
  assert (items["idle"]["running"], items["idle"]["waiting"]) == (False, False)


def test_chat_logs_ids_narrow_the_list_to_those_chats(client, owner_token, db):
  for chat_id in ("one", "two", "three"):
    _seed_chat(db, chat_id=chat_id)
  _request(db, "two", "merge", _APPROVAL)
  auth = _reader_auth(client, owner_token, db)

  r = client.get("/api/chat-logs?ids=one&ids=two&ids=gone&ids=one&limit=1", headers=auth)
  assert r.status_code == 200, r.text
  body = r.json()
  # Every named chat in one unpaged answer; an unknown id is simply absent.
  assert sorted(item["id"] for item in body["items"]) == ["one", "two"]
  assert body["next_cursor"] is None and body["next_before"] is None
  two = next(item for item in body["items"] if item["id"] == "two")
  assert [req["kind"] for req in two["open_requests"]] == ["approval"]

  too_many = "&".join(f"ids=c{n}" for n in range(101))
  assert client.get(f"/api/chat-logs?{too_many}", headers=auth).status_code == 422
  assert client.get("/api/chat-logs?ids=one&cursor=1", headers=auth).status_code == 422


def test_chat_logs_live_state_keeps_the_permission_gate(client, owner_token, db):
  _seed_chat(db)
  _request(db, "logchat", "merge", _APPROVAL)
  app = _make_app(db, "no grant")
  auth = {"Authorization": f"Bearer {_app_token(client, owner_token, app.id)}"}

  assert client.get("/api/chat-logs?ids=logchat", headers=auth).status_code == 403
  assert client.get("/api/chat-logs/logchat", headers=auth).status_code == 403


def test_deleted_chats_show_no_live_state_or_open_requests(client, owner_token, db):
  """Deletion leaves an ordinary shown question open; a tombstone must still
  read as asking nothing, since the owner can no longer reach it."""
  _seed_chat(db, chat_id="asked-then-deleted")
  _seed_chat(db, chat_id="still-asking")
  _request(db, "asked-then-deleted", "pick", {"kind": "question", "prompt": "Which one?"})
  kept = _request(db, "still-asking", "pick", {"kind": "question", "prompt": "Which one?"})
  owner = {"Authorization": f"Bearer {owner_token}"}
  assert client.delete("/api/chats/asked-then-deleted", headers=owner).status_code == 204
  reader = _make_app(db, "tombstone reader", chat_log_access="summary_with_deleted")
  auth = {"Authorization": f"Bearer {_app_token(client, owner_token, reader.id)}"}

  listed = client.get("/api/chat-logs", params={"include_deleted": True}, headers=auth)
  assert listed.status_code == 200, listed.text
  items = {item["id"]: item for item in listed.json()["items"]}
  assert items["asked-then-deleted"]["deleted_at"] is not None
  detail = client.get(
    "/api/chat-logs/asked-then-deleted", params={"include_deleted": True}, headers=auth,
  )
  assert detail.status_code == 200, detail.text
  for tombstone in (items["asked-then-deleted"], detail.json()):
    assert (tombstone["running"], tombstone["waiting"], tombstone["open_requests"]) == (
      False, False, [],
    )
  assert [req["id"] for req in items["still-asking"]["open_requests"]] == [kept]


def _wait(db, chat_id, *, status="armed"):
  from datetime import datetime, timedelta

  now = datetime.now()
  row = models.ChatWait(
    id=f"wait-{chat_id}", chat_id=chat_id, description="CI turns green",
    kind="command", command="true", status=status,
    deadline_at=now + timedelta(hours=1), next_check_at=now + timedelta(minutes=5),
    met_at=now if status == "met" else None,
  )
  db.add(row)
  db.commit()
  return row


def test_chat_logs_refresh_reads_a_pages_waits_at_once(
  client, owner_token, db, monkeypatch,
):
  """Refreshing known chats reads their outstanding Waits in one query, however
  many are armed, and never the withdrawal history a Wait chip needs."""
  from sqlalchemy import event

  from app import chat_waits
  from app.chat_handoffs import project_handoff
  from app.database import engine

  chat_ids = [f"armed{index}" for index in range(6)]
  for chat_id in chat_ids:
    _seed_chat(db, chat_id=chat_id)
    _wait(db, chat_id)
  _seed_chat(db, chat_id="fired")
  fired = _wait(db, "fired", status="met")
  auth = _reader_auth(client, owner_token, db)

  def wait_reads(ids):
    statements = []

    def record(_conn, _cursor, statement, *_args):
      statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
      r = client.get("/api/chat-logs", params={"ids": ids}, headers=auth)
    finally:
      event.remove(engine, "before_cursor_execute", record)
    assert r.status_code == 200, r.text
    return r.json()["items"], sum("FROM chat_waits" in s for s in statements)

  def no_withdrawal_read(_db, _row):
    raise AssertionError("a handoff needs no withdrawal outcome")

  monkeypatch.setattr(chat_waits, "wait_withdrawal_outcome", no_withdrawal_read)
  _, one_armed = wait_reads(chat_ids[:1])
  items, whole_page = wait_reads(chat_ids)
  fired_items, _ = wait_reads(["fired"])
  monkeypatch.undo()

  assert whole_page == one_armed, (one_armed, whole_page)
  states = {item["id"]: item["waiting"] for item in [*items, *fired_items]}
  assert all(states[chat_id] for chat_id in chat_ids)
  # The fired Wait classifies exactly as its full serialization would.
  db.refresh(fired)
  assert states["fired"] is (project_handoff(
    owner_input=False, running=False, waits=[chat_waits.serialize_wait(fired, db=db)],
    helper_count=0, park={"kind": "none", "reason": None},
  )["kind"] == "automatic")


def _run(db, chat_id, run_id, *, at=0, **fields):
  from datetime import datetime, timedelta

  db.add(models.ChatRun(
    id=run_id, chat_id=chat_id, provider="claude",
    started_at=datetime(2026, 1, 1) + timedelta(seconds=at), **fields,
  ))


def _park(db, chat_id, *, reason="rate_limit", at=10, **fields):
  from datetime import datetime, timedelta

  _run(db, chat_id, f"park-{chat_id}", at=at, status="parked", park_reason=reason,
       parked_until=datetime.now() + timedelta(hours=1), **fields)


def _helper(db, chat_id, parent_id, **fields):
  import hashlib

  db.add(models.Delegation(
    id=f"delegation-{chat_id}", parent_chat_id=parent_id,
    parent_root_run_id=f"root-{parent_id}", task_key=chat_id, child_chat_id=chat_id,
    provider="claude", cwd="/data",
    prompt_sha256=hashlib.sha256(chat_id.encode()).hexdigest(), **{"scope": "write", **fields},
  ))


def _lifecycle_states(db):
  """Chats in every state that decides a park's or a fired Wait's handoff."""
  from datetime import datetime

  for chat_id in (
    "limit-manual", "limit-auto", "park-question", "goal-open", "goal-stopped",
    "superseded", "busy-fresh", "busy-exhausted", "restart-park", "helper-parent",
    "helper-ok", "helper-cancelled", "helper-app-live", "helper-app-gone",
    "w-plain", "w-question", "w-parked", "w-restart-hold", "w-retired",
    "w-retry-failed", "w-carrier-done", "w-barrier", "w-stopped",
  ):
    db.add(create_chat(id=chat_id, title=chat_id, messages=[]))
  db.commit()
  live_app, gone_app = _make_app(db, "helper owner"), _make_app(db, "gone owner")
  gone_app.deleted_at = datetime.now()
  for chat_id in ("limit-auto", "goal-open", "goal-stopped", "superseded"):
    db.get(models.Chat, chat_id).auto_resume_on_limit = True
  for chat_id in ("park-question", "w-question"):
    db.get(models.Chat, chat_id).pending_question_id = f"q-{chat_id}"
  for chat_id in ("limit-manual", "limit-auto", "park-question", "superseded", "w-parked"):
    _park(db, chat_id)
  for chat_id, status in (("goal-open", "open"), ("goal-stopped", "stopped")):
    db.add(models.ChatGoal(id=f"goal-{chat_id}", chat_id=chat_id, objective="Ship", status=status))
    _park(db, chat_id, goal_id=f"goal-{chat_id}")
  _run(db, "superseded", "fresh-superseded", at=20, status="completed")
  for chat_id, earlier in (("busy-fresh", 1), ("busy-exhausted", 5)):
    for n in range(earlier):
      _run(db, chat_id, f"busy-{chat_id}-{n}", at=n, status="completed",
           park_reason="model_capacity", root_run_id=f"park-{chat_id}")
    _park(db, chat_id, reason="model_capacity", root_run_id=f"park-{chat_id}")
  _park(db, "restart-park", reason="restart", restart_nonce="unapproved")
  _helper(db, "helper-ok", "helper-parent")
  _helper(db, "helper-cancelled", "helper-parent", cancelled_at=datetime.now())
  for chat_id, app in (("helper-app-live", live_app), ("helper-app-gone", gone_app)):
    db.get(models.Chat, chat_id).created_by_app_id = app.id
    _helper(db, chat_id, "helper-parent", app_id=app.id)
  for chat_id in ("helper-ok", "helper-cancelled"):
    _park(db, chat_id)
  for chat_id, app in (("helper-app-live", live_app), ("helper-app-gone", gone_app)):
    _park(db, chat_id, initiated_by_app_id=app.id)
  _run(db, "w-restart-hold", "hold-w-restart-hold", status="interrupted", park_reason="restart",
       end_reason="restart_drain")
  _helper(db, "w-retired", "helper-parent", scope="read")
  _run(db, "w-stopped", "stopped-w-stopped", status="completed")
  _helper(db, "w-stopped", "helper-parent", stop_boundary_run_id="stopped-w-stopped")
  db.add(models.ChatWait(
    id="barrier-w-barrier", chat_id="w-barrier", description="Restart",
    kind="platform_activation", status="armed", action_approved_at=datetime.now(),
    deadline_at=datetime.now(), next_check_at=datetime.now(),
  ))
  db.commit()
  waits = {
    chat_id: _wait(db, chat_id, status="met") for chat_id in (
      "w-plain", "w-question", "w-parked", "w-restart-hold", "w-retired",
      "w-retry-failed", "w-carrier-done", "w-barrier", "w-stopped",
    )
  }
  _run(db, "w-retry-failed", "wait-resume-wait-w-retry-failed", at=30, status="failed")
  _run(db, "w-retry-failed", "wait-resume-wait-w-retry-failed.retry", at=31, status="failed")
  _run(db, "w-carrier-done", "wait-resume-wait-w-carrier-done", at=30, status="completed")
  db.commit()
  return waits


def test_page_lifecycle_facts_classify_exactly_as_per_chat_reads(db, monkeypatch):
  """A page's batched reads classify every park and fired Wait the same way
  as the per-chat reads the scheduler and chat detail use."""
  from app import restart_ledger
  from app.chat import continuation_handoff_for_chat, read_chat_lifecycle_facts
  from app.chat_waits import wait_resume_blocker, wait_resume_carriers

  monkeypatch.setattr(restart_ledger, "authorized_restart_nonce", lambda: "approved")
  waits = _lifecycle_states(db)
  parked = [
    "limit-manual", "limit-auto", "park-question", "goal-open", "goal-stopped",
    "superseded", "busy-fresh", "busy-exhausted", "restart-park",
    "helper-ok", "helper-cancelled", "helper-app-live", "helper-app-gone",
  ]
  facts = read_chat_lifecycle_facts(db, [*parked, *waits])
  carriers = wait_resume_carriers(db, waits.values())

  parks = {chat_id: continuation_handoff_for_chat(db, chat_id) for chat_id in parked}
  for chat_id in parked:
    assert continuation_handoff_for_chat(db, chat_id, facts=facts[chat_id]) == parks[chat_id], chat_id
  blockers = {chat_id: wait_resume_blocker(db, row) for chat_id, row in waits.items()}
  for chat_id, row in waits.items():
    assert wait_resume_blocker(
      db, row, facts=facts[chat_id], carriers=carriers,
    ) == blockers[chat_id], chat_id

  # The states really differ, so agreement is not vacuous.
  assert {chat_id: (park["kind"], park["reason"]) for chat_id, park in parks.items()} == {
    "limit-manual": ("recovery", "manual_resume"),
    "limit-auto": ("automatic", "rate_limit"),
    "park-question": ("owner_input", "question"),
    "goal-open": ("automatic", "rate_limit"),
    "goal-stopped": ("recovery", "goal_held"),
    "superseded": ("none", None),
    "busy-fresh": ("automatic", "model_capacity"),
    "busy-exhausted": ("recovery", "model_retry_exhausted"),
    "restart-park": ("recovery", "restart_manual"),
    "helper-ok": ("automatic", "rate_limit"),
    "helper-cancelled": ("recovery", "delegation_barrier"),
    "helper-app-live": ("automatic", "rate_limit"),
    "helper-app-gone": ("recovery", "delegation_barrier"),
  }
  assert blockers == {
    "w-plain": None, "w-question": "owner_input", "w-parked": "provider_park",
    "w-restart-hold": "manual_resume", "w-retired": True,
    "w-retry-failed": "resume_failed", "w-carrier-done": "manual_resume",
    "w-barrier": "restart", "w-stopped": "helper_stopped",
  }


def test_chat_logs_refresh_reads_fired_waits_and_parks_at_once(client, owner_token, db):
  """Fired Waits and parks cost the app refresh the same lifecycle reads for
  one chat of each kind as for many: their blockers, carriers and park facts
  are read for the page, not per chat."""
  from sqlalchemy import event

  from app.database import engine

  def group(n):
    ids = [f"fired{n}", f"retried{n}", f"limit{n}", f"goal{n}", f"busy{n}", f"helper{n}"]
    for chat_id in ids:
      _seed_chat(db, chat_id=chat_id)
    _wait(db, f"fired{n}", status="met")
    _wait(db, f"retried{n}", status="met")
    _run(db, f"retried{n}", f"wait-resume-wait-retried{n}", at=30, status="failed")
    _park(db, f"limit{n}")
    db.add(models.ChatGoal(id=f"goal-goal{n}", chat_id=f"goal{n}", objective="Ship", status="open"))
    _park(db, f"goal{n}", goal_id=f"goal-goal{n}")
    _run(db, f"busy{n}", f"busy-early{n}", at=1, status="completed",
         park_reason="model_capacity", root_run_id=f"park-busy{n}")
    _park(db, f"busy{n}", reason="model_capacity", root_run_id=f"park-busy{n}")
    _helper(db, f"helper{n}", f"limit{n}")
    _park(db, f"helper{n}")
    db.commit()
    return ids

  pages = [group(n) for n in range(4)]
  auth = _reader_auth(client, owner_token, db)
  lifecycle_tables = (
    "FROM chat_runs", "FROM chat_waits", "FROM delegations", "FROM chat_goals", "FROM apps",
  )

  def lifecycle_reads(ids):
    statements = []

    def record(_conn, _cursor, statement, *_args):
      statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
      r = client.get("/api/chat-logs", params={"ids": ids}, headers=auth)
    finally:
      event.remove(engine, "before_cursor_execute", record)
    assert r.status_code == 200, r.text
    assert len(r.json()["items"]) == len(ids)
    return sum(
      statement.lstrip().startswith("SELECT") and any(t in statement for t in lifecycle_tables)
      for statement in statements
    )

  one = lifecycle_reads(pages[0])
  assert lifecycle_reads([chat_id for page in pages for chat_id in page]) == one


def _dependency_goal(db, chat_id, *, run_status="completed", resolved=False, **run_fields):
  """An open Goal in ``chat_id`` presented by its latest run, waiting on an
  outstanding dependency (a drawer Goal handoff)."""
  from datetime import datetime, timedelta

  goal_id = f"goal-{chat_id}"
  db.add(models.ChatGoal(id=goal_id, chat_id=chat_id, objective="Ship", status="open"))
  if run_status == "parked":
    run_fields.setdefault("parked_until", datetime.now() + timedelta(hours=1))
  _run(db, chat_id, f"goal-run-{chat_id}", at=10, status=run_status, goal_id=goal_id,
       goal_objective="Ship", **run_fields)
  db.add(models.GoalDependency(
    id=f"dep-{chat_id}", waiting_chat_id=chat_id, waiting_goal_id=goal_id,
    created_by_run_id=f"goal-run-{chat_id}", target_kind="owner_card",
    target_key=f"card:source:{chat_id}", target_chat_id="source",
    target_question_id=f"choice-{chat_id}",
    resolved_at=datetime.now() if resolved else None,
    outcome_json={"summary": "Pick one", "source_chat_title": "Source"} if resolved else None,
  ))
  db.commit()
  return goal_id


def _goal_wait(db, chat_id, goal_id, *, status="met"):
  row = _wait(db, chat_id, status=status)
  row.goal_id = goal_id
  db.commit()
  return row


def test_chat_logs_refresh_reads_dependency_goals_waits_and_parks_at_once(
  client, owner_token, db,
):
  """A chat whose Goal waits on a dependency classifies that Goal from the
  page's Wait, park and helper reads too: the lifecycle reads stay the same
  for one such chat of each kind as for many."""
  from sqlalchemy import event

  from app.database import engine

  db.add(create_chat(id="source", title="Source", messages=[]))
  db.commit()

  def group(n):
    ids = [f"dpark{n}", f"dwait{n}", f"dboth{n}"]
    for chat_id in ids:
      _seed_chat(db, chat_id=chat_id)
    for chat_id in ids:
      db.get(models.Chat, chat_id).auto_resume_on_limit = True
    _dependency_goal(db, f"dpark{n}", run_status="parked", park_reason="rate_limit")
    _goal_wait(db, f"dwait{n}", _dependency_goal(db, f"dwait{n}"))
    both = _dependency_goal(db, f"dboth{n}", run_status="parked", park_reason="rate_limit")
    _goal_wait(db, f"dboth{n}", both)
    return ids

  pages = [group(n) for n in range(4)]
  auth = _reader_auth(client, owner_token, db)
  lifecycle_tables = (
    "FROM chat_runs", "FROM chat_waits", "FROM delegations", "FROM chat_goals", "FROM apps",
  )

  def lifecycle_reads(ids):
    statements = []

    def record(_conn, _cursor, statement, *_args):
      statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
      r = client.get("/api/chat-logs", params={"ids": ids}, headers=auth)
    finally:
      event.remove(engine, "before_cursor_execute", record)
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == len(ids)
    assert all(item["waiting"] for item in items), items
    return sum(
      statement.lstrip().startswith("SELECT") and any(t in statement for t in lifecycle_tables)
      for statement in statements
    )

  one = lifecycle_reads(pages[0])
  assert lifecycle_reads([chat_id for page in pages for chat_id in page]) == one


def test_goal_handoffs_from_page_facts_match_their_own_reads(db, monkeypatch):
  """A Goal classified from its page's shared facts gets exactly the handoffs
  its own per-Goal reads give: its Waits (and no other Goal's), park, helpers,
  card and resolved dependencies."""
  from app import restart_ledger
  from app.chat_handoffs import goal_handoffs, read_page_handoff_facts
  from app.chat_waits import outstanding_wait_chat_ids
  from app.goal_plans import goal_handoff_candidate_chat_ids

  monkeypatch.setattr(restart_ledger, "authorized_restart_nonce", lambda: "approved")
  db.add(create_chat(id="source", title="Source", messages=[]))
  chat_ids = [
    "g-plain", "g-limit-auto", "g-limit-manual", "g-busy", "g-wait-fired", "g-wait-armed",
    "g-wait-question", "g-other-goal-wait", "g-resolved", "g-resolved-parked",
    "g-helper", "g-card", "g-not-latest",
  ]
  for chat_id in chat_ids:
    db.add(create_chat(id=chat_id, title=chat_id, messages=[]))
  db.commit()
  for chat_id in ("g-limit-auto", "g-busy", "g-resolved-parked"):
    db.get(models.Chat, chat_id).auto_resume_on_limit = True
  goals = {
    "g-plain": _dependency_goal(db, "g-plain"),
    "g-limit-auto": _dependency_goal(db, "g-limit-auto", run_status="parked",
                                     park_reason="rate_limit"),
    "g-limit-manual": _dependency_goal(db, "g-limit-manual", run_status="parked",
                                       park_reason="rate_limit"),
    "g-busy": _dependency_goal(db, "g-busy", run_status="parked", park_reason="model_capacity"),
    "g-wait-fired": _dependency_goal(db, "g-wait-fired"),
    "g-wait-armed": _dependency_goal(db, "g-wait-armed"),
    "g-wait-question": _dependency_goal(db, "g-wait-question"),
    "g-other-goal-wait": _dependency_goal(db, "g-other-goal-wait"),
    "g-resolved": _dependency_goal(db, "g-resolved", resolved=True),
    "g-resolved-parked": _dependency_goal(db, "g-resolved-parked", resolved=True,
                                          run_status="parked", park_reason="rate_limit"),
    "g-helper": _dependency_goal(db, "g-helper"),
    "g-card": _dependency_goal(db, "g-card"),
    "g-not-latest": _dependency_goal(db, "g-not-latest"),
  }
  _goal_wait(db, "g-wait-fired", goals["g-wait-fired"])
  _goal_wait(db, "g-wait-armed", goals["g-wait-armed"], status="armed")
  _goal_wait(db, "g-wait-question", goals["g-wait-question"])
  db.get(models.Chat, "g-wait-question").pending_question_id = "q-g-wait-question"
  _goal_wait(db, "g-other-goal-wait", "another-goal")
  db.get(models.Chat, "g-card").pending_question_id = "q-g-card"
  _run(db, "g-not-latest", "plain-after", at=20, status="completed")
  db.add(create_chat(id="g-helper-child", title="child", messages=[]))
  _helper(db, "g-helper-child", "g-helper", goal_id=goals["g-helper"],
          startup_prompt="Do the thing", notify_parent_on_complete=True)
  db.commit()

  parked = {
    row[0] for row in db.query(models.ChatRun.chat_id).filter(
      models.ChatRun.status.in_(models.CONTINUATION_RUN_STATUSES),
    )
  }
  page = read_page_handoff_facts(
    db, chat_ids, wait_chat_ids=outstanding_wait_chat_ids(db), park_chat_ids=parked,
    goal_chat_ids=goal_handoff_candidate_chat_ids(db),
  )
  assert all(page.covers(chat_id) for chat_id in chat_ids)
  own = {chat_id: goal_handoffs(db, db.get(models.ChatGoal, goal_id))
         for chat_id, goal_id in goals.items()}
  for chat_id, goal_id in goals.items():
    shared = goal_handoffs(db, db.get(models.ChatGoal, goal_id), page=page)
    assert shared == own[chat_id], chat_id

  # The states really differ, so agreement is not vacuous.
  summary = {chat_id: (
    h.card.kind if h.card else None,
    h.park.kind if h.park else None,
    tuple((w.delivery_pending, w.resume_blocker) for w in h.waits),
    len(h.helpers),
    tuple(d.resume_blocker for d in h.dependencies),
  ) for chat_id, h in own.items()}
  assert summary == {
    "g-plain": (None, None, (), 0, (None,)),
    "g-limit-auto": (None, "automatic", (), 0, (None,)),
    "g-limit-manual": (None, "recovery", (), 0, (None,)),
    "g-busy": (None, "automatic", (), 0, (None,)),
    "g-wait-fired": (None, None, ((True, None),), 0, (None,)),
    "g-wait-armed": (None, None, ((False, None),), 0, (None,)),
    "g-wait-question": ("saved", None, ((True, "owner_input"),), 0, (None,)),
    "g-other-goal-wait": (None, None, (), 0, (None,)),
    "g-resolved": (None, None, (), 0, (None,)),
    "g-resolved-parked": (None, "automatic", (), 0, ("provider_park",)),
    "g-helper": (None, None, (), 1, (None,)),
    "g-card": ("saved", None, (), 0, (None,)),
    "g-not-latest": (None, None, (), 0, (None,)),
  }, summary
