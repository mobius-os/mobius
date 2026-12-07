from app import transcript_rows
from sqlalchemy.orm import object_session
from app.chat_writer import create_chat
# backend/tests/test_lifecycle.py
from datetime import UTC, datetime, timedelta
from pathlib import Path
import uuid
import pytest

from app import browser_profiles, chat_retention, chat_search, models
from app.chat_retention import purge_expired_chat_tombstones
from app.config import get_settings
from sqlalchemy import event


def test_ttl_is_seven_days(db, chat):
  """Chats deleted fewer than 7 days ago must not be purged."""
  chat_id = chat.id  # capture before any purge
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=6)
  db.commit()

  purge_expired_chat_tombstones(db)

  still_there = db.query(models.Chat).filter(
    models.Chat.id == chat_id
  ).first()
  assert still_there is not None, "Chat deleted 6 days ago must survive"


def test_purge_after_seven_days(db, chat):
  """Chats deleted more than 7 days ago must be hard-deleted."""
  chat_id = chat.id  # capture before purge deletes the row
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  purge_expired_chat_tombstones(db)

  gone = db.query(models.Chat).filter(
    models.Chat.id == chat_id
  ).first()
  assert gone is None, "Chat deleted 8 days ago must be purged"


def test_hard_purge_preserves_completed_workspace_action_receipt(db, chat):
  owner = db.query(models.Owner).first()
  row = models.AgentWorkClaim(
    id="completed-action-receipt",
    owner_id=owner.id,
    work_key="platform:test:completed-action",
    summary="Complete exact action",
    owner_chat_id=chat.id,
    owner_run_id="historical-run",
    completed_at=datetime.now(UTC).replace(tzinfo=None),
    outcome="Done once",
  )
  db.add(row)
  chat_id = chat.id
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  purge_expired_chat_tombstones(db)

  db.expire_all()
  preserved = db.get(models.AgentWorkClaim, "completed-action-receipt")
  assert db.get(models.Chat, chat_id) is None
  assert preserved is not None
  assert preserved.owner_chat_id is None
  assert preserved.outcome == "Done once"


def test_hard_purge_skips_chat_with_nonterminal_run(db, chat):
  """A tombstoned chat that still owns a running/parked/resumable run must not
  be purged — cleanup must never delete transcript/tool-output/session-link
  data linked to an active or resumable turn. The next sweep reclaims it once
  the run is terminal (idempotent)."""
  chat_id = chat.id
  run_id = f"run-{uuid.uuid4().hex}"
  db.add(models.ChatRun(
    id=run_id, root_run_id=run_id, chat_id=chat_id, status="parked",
  ))
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  purge_expired_chat_tombstones(db)
  assert db.get(models.Chat, chat_id) is not None, (
    "a parked (resumable) run must block the hard purge"
  )

  # Once the run reaches a terminal state, the next sweep reclaims the chat.
  db.get(models.ChatRun, run_id).status = "completed"
  db.commit()
  purge_expired_chat_tombstones(db)
  assert db.get(models.Chat, chat_id) is None


def test_hard_purge_removes_durable_waits(db, chat):
  """A deleted chat cannot leave executable wait checks behind."""
  chat_id = chat.id
  db.add(models.ChatWait(
    id="wait-for-purged-chat",
    chat_id=chat_id,
    description="external task finishes",
    kind="command",
    command="false",
    interval_secs=300,
    deadline_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1),
    status="armed",
    next_check_at=datetime.now(UTC).replace(tzinfo=None),
  ))
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  purge_expired_chat_tombstones(db)

  assert db.get(models.Chat, chat_id) is None
  assert db.get(models.ChatWait, "wait-for-purged-chat") is None


def _purge_helper(db, parent_id, child_title, *, cancelled=True):
  """Attach one delegated helper chat under ``parent_id``."""
  child = create_chat(id=str(uuid.uuid4()), title=child_title, messages=[])
  db.add(child)
  db.add(models.Delegation(
    id=f"delegation-{child.id}", parent_chat_id=parent_id,
    parent_root_run_id=f"root-{child.id}", task_key=child_title,
    child_chat_id=child.id, provider="claude", model="claude-opus-4-8",
    effort="high", scope="write", cwd="/data", prompt_sha256="sha",
    cancelled_at=(
      datetime.now(UTC).replace(tzinfo=None) - timedelta(days=9)
      if cancelled else None
    ),
  ))
  db.commit()
  return child.id


def test_hard_purge_reclaims_nested_helper_graph(db, chat):
  """A helper's own helpers go with the expired root, rows and files alike."""
  root_id = chat.id
  helper_id = _purge_helper(db, root_id, "helper")
  nested_id = _purge_helper(db, helper_id, "nested helper")
  data_dir = Path(get_settings().data_dir)
  (data_dir / "chats" / nested_id).mkdir(parents=True)
  (data_dir / "chats" / nested_id / "note.txt").write_text("nested")
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  assert set(purge_expired_chat_tombstones(db)) == {root_id, helper_id, nested_id}
  db.expire_all()
  for chat_id in (root_id, helper_id, nested_id):
    assert db.get(models.Chat, chat_id) is None
  assert db.query(models.Delegation).filter(
    models.Delegation.child_chat_id.in_((helper_id, nested_id)),
  ).count() == 0
  assert not (data_dir / "chats" / nested_id).exists()


def test_hard_purge_waits_for_an_active_nested_helper(db, chat):
  """A nested helper still working keeps its whole graph recoverable."""
  root_id = chat.id
  helper_id = _purge_helper(db, root_id, "helper")
  nested_id = _purge_helper(db, helper_id, "nested helper", cancelled=False)
  run_id = f"run-{uuid.uuid4().hex}"
  db.add(models.ChatRun(
    id=run_id, root_run_id=run_id, chat_id=nested_id, status="parked",
  ))
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  assert purge_expired_chat_tombstones(db) == []
  db.expire_all()
  for chat_id in (root_id, helper_id, nested_id):
    assert db.get(models.Chat, chat_id) is not None


def test_hard_purge_removes_peer_mail_on_both_sides(db, chat):
  """A deleted peer cannot leave dangling incoming or outgoing mail."""
  peer = create_chat(id="retained-peer", title="Peer", messages=[])
  db.add(peer)
  db.flush()
  db.add_all([
    models.AgentCoordinationMessage(
      id="outgoing-peer-note", room_kind="workspace", room_id="1",
      from_chat_id=chat.id, to_chat_id=peer.id, kind="note", body="out",
    ),
    models.AgentCoordinationMessage(
      id="incoming-peer-note", room_kind="workspace", room_id="1",
      from_chat_id=peer.id, to_chat_id=chat.id, kind="note", body="in",
    ),
    models.ChatActivityPosition(
      chat_id=chat.id, event_id="peer:incoming-peer-note", position=None,
    ),
    models.ChatActivityPosition(
      chat_id=peer.id,
      event_id="peer:outgoing-peer-note",
      position={"assistant_message_id": "retained-frontier", "block_index": 0},
    ),
  ])
  chat_id = chat.id
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  purge_expired_chat_tombstones(db)

  assert db.get(models.Chat, chat_id) is None
  assert db.get(models.Chat, peer.id) is not None
  assert db.query(models.AgentCoordinationMessage).count() == 0
  assert db.query(models.ChatActivityPosition).count() == 0


@pytest.mark.converted_chats  # Search finds a converted chat's prose.
def test_hard_purge_removes_derived_search_transcript_without_later_search(
  db, chat,
):
  transcript_rows.replace_all(object_session(chat), chat, [{
    "role": "user",
    "content": "retentioncassowary searchable transcript",
    "ts": 1000,
  }])
  db.commit()
  assert any(
    result["id"] == chat.id
    for result in chat_search.search(db, "retentioncassowary")
  )

  chat_id = chat.id
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()
  purge_expired_chat_tombstones(db)

  from sqlalchemy import text
  for table in ("chat_search_entries", "chat_messages"):
    assert db.execute(
      text(f"SELECT count(*) FROM {table} WHERE chat_id = :chat_id"),
      {"chat_id": chat_id},
    ).scalar_one() == 0


def test_expired_tombstone_purge_does_not_hydrate_transcript_json(
  db, chat,
):
  """The retention sweep selects tombstone ids, not complete Chat entities."""
  chat_id = chat.id
  transcript_rows.replace_all(object_session(chat), chat, [{"role": "user", "content": "large transcript sentinel"}])
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()
  # Remove the fixture entity from this session so an accidental
  # ``query(Chat).all()`` must instantiate it and fire the load event below.
  db.expunge_all()

  hydrated_chat_ids = []

  def on_load(loaded_chat, _context):
    hydrated_chat_ids.append(loaded_chat.id)

  event.listen(models.Chat, "load", on_load)
  try:
    purge_expired_chat_tombstones(db)
  finally:
    event.remove(models.Chat, "load", on_load)

  assert chat_id not in hydrated_chat_ids


def test_expired_tombstone_survives_drawer_reads(client, db, auth, chat):
  """GET /api/chats is projection-only and never performs permanent cleanup."""
  chat_id = chat.id
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  response = client.get("/api/chats", headers=auth)

  assert response.status_code == 200
  db.expire_all()
  assert db.get(models.Chat, chat_id) is not None


def test_new_delete_reclaims_older_expired_tombstones(
  client, db, auth, chat,
):
  """An explicit delete is the runtime lifecycle boundary for old tombstones."""
  expired_id = str(uuid.uuid4())
  db.add(create_chat(
    id=expired_id,
    title="Expired tombstone",
    messages=[],
    deleted_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8),
  ))
  db.commit()

  response = client.delete(f"/api/chats/{chat.id}", headers=auth)

  assert response.status_code == 204
  db.expire_all()
  assert db.get(models.Chat, expired_id) is None
  assert db.get(models.Chat, chat.id).deleted_at is not None


def test_old_empty_chat_survives_drawer_reads(client, db, auth):
  """Age and empty content do not imply owner intent to delete a chat."""
  chat_id = str(uuid.uuid4())
  db.add(create_chat(
    id=chat_id,
    title="Old empty chat",
    messages=[],
    pending_messages=[],
    session_id=None,
    created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=365),
  ))
  db.commit()

  response = client.get("/api/chats", headers=auth)

  assert response.status_code == 200
  assert chat_id in {row["id"] for row in response.json()}
  db.expire_all()
  assert db.get(models.Chat, chat_id) is not None


def test_purge_removes_data_dir(db, chat):
  """Hard delete must remove /data/chats/{id}/ directory."""
  import os
  chat_id = chat.id  # capture before purge
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  data_dir = os.environ["DATA_DIR"]
  chat_dir = Path(data_dir) / "chats" / chat_id
  chat_dir.mkdir(parents=True, exist_ok=True)
  (chat_dir / "uploads").mkdir()
  (chat_dir / "uploads" / "file.txt").write_text("hello")

  purge_expired_chat_tombstones(db)

  assert not chat_dir.exists(), "Chat directory must be deleted with chat"


def test_purge_removes_agent_browser_profile(db, chat):
  """Hard delete must also remove the agent-browser Chromium profile.

  Profiles accumulate at /data/agent-browser-profiles/chat-{id}/
  whenever a chat invokes agent-browser. Previously this path was
  untouched by both delete and 7-day purge, leaking 50-200 MB per
  profile to disk indefinitely (ticket 051).
  """
  import os
  chat_id = chat.id  # capture before purge
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  data_dir = os.environ["DATA_DIR"]
  profile_dir = Path(data_dir) / "agent-browser-profiles" / f"chat-{chat_id}"
  profile_dir.mkdir(parents=True, exist_ok=True)
  (profile_dir / "Cache").mkdir()
  (profile_dir / "Cache" / "blob.bin").write_text("fake-cache")

  purge_expired_chat_tombstones(db)

  assert not profile_dir.exists(), (
    "agent-browser profile dir must be deleted with chat"
  )


def test_purge_removes_memory_note_dir(db, chat):
  """Hard delete must also remove the chat's memory note dir.

  The note (`shared/memory/chats/<id>/index.md`) is derived from the
  chat, so the owner's delete intent covers it — an orphan note would
  otherwise linger as a memory entry pointing at a chat that no
  longer exists.
  """
  import os
  chat_id = chat.id  # capture before purge
  chat.deleted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)
  db.commit()

  data_dir = os.environ["DATA_DIR"]
  note_dir = Path(data_dir) / "shared" / "memory" / "chats" / chat_id
  note_dir.mkdir(parents=True, exist_ok=True)
  (note_dir / "index.md").write_text("---\ntype: chat\n---\n## Summary\nx")

  purge_expired_chat_tombstones(db)

  assert not note_dir.exists(), (
    "memory note dir must be deleted with chat"
  )


def test_old_notifications_survive_chat_drawer_reads(client, db, auth):
  """Listing chats does not silently impose retention on notification history."""
  notif_source = str(uuid.uuid4())  # doesn't need to match a real chat
  owner = db.query(models.Owner).first()
  old = models.Notification(
    id="old-notif",
    owner_id=owner.id,
    source_type="chat",
    source_id=notif_source,
    title="Old",
    body="should be purged",
    sent_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=91),
  )
  recent = models.Notification(
    id="recent-notif",
    owner_id=owner.id,
    source_type="chat",
    source_id=notif_source,
    title="Recent",
    body="should survive",
    sent_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=30),
  )
  db.add(old)
  db.add(recent)
  db.commit()

  client.get("/api/chats", headers=auth)
  db.expire_all()

  assert db.query(models.Notification).filter(
    models.Notification.id == "old-notif"
  ).first() is not None, "Chat listing must preserve old notification history"
  assert db.query(models.Notification).filter(
    models.Notification.id == "recent-notif"
  ).first() is not None, "Notification newer than 90 days must survive"


def test_chat_has_uploads_column(db, chat):
  """Chat.uploads must default to an empty list."""
  assert chat.uploads == []


def test_profile_purge_uses_launch_path_and_preserves_other_profiles():
  chat_id = "retention:profile " + uuid.uuid4().hex
  profile = browser_profiles.chat_browser_profile_path(chat_id)
  other = browser_profiles.chat_browser_profile_path(str(uuid.uuid4()))
  profile.mkdir(parents=True)
  other.mkdir(parents=True)
  (profile / "state").write_text("owned")
  (other / "state").write_text("other")
  try:
    chat_retention._purge_chat_storage(chat_id)
    assert not profile.exists()
    assert (other / "state").read_text() == "other"
  finally:
    # These directories are disposable fixtures, not owner profiles.
    for directory in (profile, other):
      (directory / "state").unlink(missing_ok=True)
      if directory.exists():
        directory.rmdir()
