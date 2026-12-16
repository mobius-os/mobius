"""Owner-configurable retention of complete tool outputs in long-idle chats.

The transcript keeps every large output's bounded excerpt; retention releases
only the complete side-table text of chats idle beyond the owner's window, in
bounded batches, and never touches active, pinned, soft-deleted or running
chats or the complete edit diffs.
"""
import json
import uuid
from datetime import timedelta

from sqlalchemy import update

from app import models
from app.chat_retention import purge_expired_chat_tombstones
from app.chat_writer import ReplaceTranscript, create_chat, get_writer
from app.database import SessionLocal
from app.timeutil import SOFT_DELETE_TTL, now_naive_utc
from app.tool_edit_preview import edit_diff_sidecar_id
from app.tool_output_retention import (
  DEFAULT_RETENTION_DAYS,
  RETENTION_SETTING_KEY,
  configured_retention_days,
  release_idle_chat_tool_outputs,
  sweep_tool_output_retention,
)


WINDOW = 30


def _chat(db, *, idle_days, outputs=("tu_a", "tu_b"), output_age_days=None, **fields):
  chat_id = str(uuid.uuid4())
  db.add(create_chat(id=chat_id, title="t", messages=[]))
  db.commit()
  at = now_naive_utc() - timedelta(days=idle_days)
  db.execute(
    update(models.Chat).where(models.Chat.id == chat_id)
    .values(updated_at=at, activity_at=at, **fields)
  )
  created = now_naive_utc() - timedelta(
    days=idle_days if output_age_days is None else output_age_days,
  )
  for tool_use_id in outputs:
    db.add(models.ToolOutput(
      chat_id=chat_id, tool_use_id=tool_use_id,
      output="full text " * 1000, created_at=created,
    ))
  db.commit()
  return chat_id


def _kept(chat_id):
  with SessionLocal() as db:
    return {
      row[0] for row in db.query(models.ToolOutput.tool_use_id).filter(
        models.ToolOutput.chat_id == chat_id,
      )
    }


def _release(**kwargs):
  kwargs.setdefault("retention_days", WINDOW)
  kwargs.setdefault("pause_secs", 0)
  return release_idle_chat_tool_outputs(SessionLocal, **kwargs)


def test_recent_chat_outputs_are_never_released(db):
  recent = _chat(db, idle_days=WINDOW - 1)

  _release()

  assert _kept(recent) == {"tu_a", "tu_b"}


def test_idle_chat_full_outputs_are_released_but_edit_diffs_are_kept(db):
  edit_diff = edit_diff_sidecar_id("any-chat", "tu_edit")
  idle = _chat(db, idle_days=WINDOW + 5, outputs=("tu_a", "tu_b", edit_diff))

  outcome = _release()

  assert outcome["status"] == "done"
  assert _kept(idle) == {edit_diff}, (
    "complete edit diffs back the chat-changes view and Contribute paths"
  )


def test_a_row_written_inside_the_window_is_kept_even_in_an_idle_chat(db):
  idle = _chat(db, idle_days=WINDOW + 5, output_age_days=1)

  _release()

  assert _kept(idle) == {"tu_a", "tu_b"}


def test_pinned_soft_deleted_and_running_chats_keep_their_outputs(db):
  old = now_naive_utc() - timedelta(days=WINDOW + 5)
  pinned = _chat(db, idle_days=WINDOW + 5, pinned_at=old)
  recoverable = _chat(db, idle_days=WINDOW + 5, deleted_at=now_naive_utc())
  running = _chat(db, idle_days=WINDOW + 5)
  db.add(models.ChatRun(
    id=str(uuid.uuid4()), chat_id=running, status="running",
    provider="claude", started_at=old,
  ))
  db.commit()

  _release()

  assert _kept(pinned) == {"tu_a", "tu_b"}
  assert _kept(recoverable) == {"tu_a", "tu_b"}, (
    "a soft-deleted chat stays fully recoverable until its tombstone expires"
  )
  assert _kept(running) == {"tu_a", "tu_b"}


def test_expired_deleted_chat_tombstone_purges_its_tool_outputs(db):
  expired_at = now_naive_utc() - SOFT_DELETE_TTL - timedelta(hours=1)
  deleted = _chat(db, idle_days=1, deleted_at=expired_at)

  assert deleted in purge_expired_chat_tombstones(db)

  assert _kept(deleted) == set()


def test_release_runs_in_bounded_batches_and_resumes_a_backlog(db):
  _release(max_rows=10_000)  # drain anything older tests left eligible
  idle = _chat(db, idle_days=WINDOW + 5, outputs=[f"tu_{i}" for i in range(7)])

  first = _release(batch_rows=2, max_rows=5)

  assert first == {"status": "backlog", "released": 5, "batches": 3}
  assert len(_kept(idle)) == 2
  second = _release(batch_rows=2, max_rows=5)
  assert second["status"] == "done"
  assert second["released"] == 2
  assert _kept(idle) == set()


def test_keep_forever_setting_releases_nothing(db, tmp_path):
  idle = _chat(db, idle_days=365)
  (tmp_path / "shared").mkdir()
  (tmp_path / "shared" / "agent-settings.json").write_text(
    json.dumps({RETENTION_SETTING_KEY: "forever"}),
  )

  outcome = sweep_tool_output_retention(str(tmp_path))

  assert outcome == {"status": "kept_forever", "released": 0, "batches": 0}
  assert _kept(idle) == {"tu_a", "tu_b"}


def test_an_unreadable_settings_file_releases_nothing(db, tmp_path):
  idle = _chat(db, idle_days=365)
  (tmp_path / "shared").mkdir()
  settings = tmp_path / "shared" / "agent-settings.json"
  for broken in ('{"%s": "forever",}' % RETENTION_SETTING_KEY, "[]"):
    settings.write_text(broken)

    outcome = sweep_tool_output_retention(str(tmp_path))

    assert outcome == {"status": "kept_forever", "released": 0, "batches": 0}
    assert _kept(idle) == {"tu_a", "tu_b"}


def test_a_settings_save_cannot_turn_an_unreadable_forever_into_the_default(
  db, tmp_path,
):
  """The model picker mirror must not replace the file the sweep refused."""
  from app import providers

  idle = _chat(db, idle_days=365)
  (tmp_path / "shared").mkdir()
  settings = tmp_path / "shared" / "agent-settings.json"
  broken = '{"model": "x", "%s": "forever",}' % RETENTION_SETTING_KEY
  settings.write_text(broken)

  saved = providers.update_agent_settings(
    str(tmp_path),
    lambda current: {**current, "provider": "claude", "model": "y"},
  )
  outcome = sweep_tool_output_retention(str(tmp_path))

  assert outcome == {"status": "kept_forever", "released": 0, "batches": 0}
  assert _kept(idle) == {"tu_a", "tu_b"}
  assert saved is False
  assert settings.read_text() == broken


def test_retention_window_defaults_to_thirty_days_and_owner_can_change_it():
  assert configured_retention_days({}) == DEFAULT_RETENTION_DAYS == 30
  assert configured_retention_days({RETENTION_SETTING_KEY: 90}) == 90
  assert configured_retention_days({RETENTION_SETTING_KEY: "forever"}) is None


def test_unrecognised_retention_setting_keeps_every_output():
  for value in ("30d", "30", 0, -1, 2.5, True, None, {}):
    assert configured_retention_days({RETENTION_SETTING_KEY: value}) is None


def test_released_output_reads_as_not_kept_while_the_chat_keeps_its_excerpt(
  client, auth, db,
):
  idle = _chat(db, idle_days=WINDOW + 5, outputs=("tu_big",))
  block = {
    "type": "tool", "tool": "Bash", "input": "long command",
    "output": "bounded excerpt", "status": "complete",
    "tool_use_id": "tu_big", "output_truncated": True,
    "output_full_len": 10000, "output_exit_code": 0,
  }
  get_writer().submit(ReplaceTranscript(
    chat_id=idle, messages=[{"role": "assistant", "blocks": [block]}],
  )).result(timeout=5)
  # The transcript write itself counts as activity; age the chat again.
  old = now_naive_utc() - timedelta(days=WINDOW + 5)
  db.execute(
    update(models.Chat).where(models.Chat.id == idle)
    .values(updated_at=old, activity_at=old)
  )
  db.commit()

  _release()

  assert _kept(idle) == set()
  expand = client.get(f"/api/chats/{idle}/tool-output/tu_big?preview=1", headers=auth)
  assert expand.status_code == 404, "the shell shows its no-longer-kept state on 404"
  detail = client.get(f"/api/chats/{idle}", headers=auth)
  assert detail.status_code == 200
  projected = detail.json()["messages"][0]["blocks"][0]
  assert projected["output"] == "bounded excerpt"
  assert projected["output_truncated"] is True
