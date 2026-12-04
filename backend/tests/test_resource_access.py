"""Unit tests for `app.resource_access.get_active_chat_or_404`.

Three behaviors locked in: 404 on missing, 404 on soft-deleted,
returns row on active. The helper centralizes a query pattern that
five route files used to copy; the tests guard the contract against
silent drift if the soft-delete column ever changes.
"""
from app.chat_writer import create_chat

from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import event

from app import models
from app.deps import Principal
from app.resource_access import (
  get_active_chat_or_404,
  require_active_chat_access,
)


def test_returns_active_chat(db):
  """An active (non-soft-deleted) chat row is returned."""
  chat = create_chat(id="alive", title="hi", messages=[])
  db.add(chat)
  db.commit()
  result = get_active_chat_or_404(db, "alive")
  assert result.id == "alive"


def test_raises_404_on_missing_chat(db):
  """Nonexistent id raises HTTPException(404)."""
  with pytest.raises(HTTPException) as exc:
    get_active_chat_or_404(db, "nope")
  assert exc.value.status_code == 404


def test_raises_404_on_soft_deleted_chat(db):
  """A chat with `deleted_at` set is treated as not found. This is
  the load-bearing behavior — the helper exists to make sure no
  caller forgets the filter."""
  chat = create_chat(
    id="dead", title="gone", messages=[], deleted_at=datetime.now(UTC),
  )
  db.add(chat)
  db.commit()
  with pytest.raises(HTTPException) as exc:
    get_active_chat_or_404(db, "dead")
  assert exc.value.status_code == 404


def test_returns_same_row_callers_can_mutate(db):
  """The returned row is the live SQLAlchemy object — callers can
  mutate it and commit, which several route handlers do."""
  chat = create_chat(id="mut", title="orig", messages=[])
  db.add(chat)
  db.commit()
  result = get_active_chat_or_404(db, "mut")
  result.title = "renamed"
  db.commit()
  refetched = get_active_chat_or_404(db, "mut")
  assert refetched.title == "renamed"


def test_access_only_gate_does_not_select_transcript_json(db):
  """An ownership check never decodes the large chat payload columns."""
  chat = create_chat(
    id="large",
    title="large transcript",
    messages=[{"role": "user", "content": "x" * 100_000}],
    live_assistant={"role": "assistant", "blocks": [{"type": "text"}]},
    pending_messages=[{"role": "user", "content": "queued"}],
  )
  db.add(chat)
  db.commit()
  db.expunge_all()

  statements: list[str] = []

  def capture_select(_conn, _cursor, statement, _params, _context, _many):
    if "FROM chats" in statement:
      statements.append(statement)

  event.listen(db.bind, "before_cursor_execute", capture_select)
  try:
    require_active_chat_access(
      db,
      "large",
      Principal(owner=models.Owner(username="owner"), app_id=None),
    )
  finally:
    event.remove(db.bind, "before_cursor_execute", capture_select)

  assert len(statements) == 1
  selected = statements[0].partition("FROM chats")[0]
  assert "chats.id" in selected
  assert "chats.created_by_app_id" in selected
  assert "chats.messages" not in selected
  assert "chats.live_assistant" not in selected
  assert "chats.pending_messages" not in selected


def test_access_only_gate_preserves_app_chat_ownership(db):
  """The minimal projection keeps the same app-vs-foreign authorization."""
  db.add_all([
    models.App(
      slug="test-resource-access-107",
      source_dir="/tmp/mobius-tests/test-resource-access-107",
      id=7,
      name="owner app",
      description="",
      jsx_source="",
      compiled_path="",
    ),
    create_chat(
      id="app-chat",
      title="owned",
      messages=[],
      created_by_app_id=7,
    ),
  ])
  db.commit()
  db.expunge_all()

  owner = models.Owner(username="owner")
  require_active_chat_access(
    db, "app-chat", Principal(owner=owner, app_id=7, scope="app"),
  )

  with pytest.raises(HTTPException) as exc:
    require_active_chat_access(
      db, "app-chat", Principal(owner=owner, app_id=8, scope="app"),
    )
  assert exc.value.status_code == 403


def _member_chat(db):
  """A project member's own chat (``project_guest_chats``): a project, a
  member, a chat of the project, and the row that marks it theirs."""
  from app.agent_roles import AgentKey

  project = models.Project(
    id="proj-guest", name="Shared", root_path="/tmp/mobius-tests/proj-guest",
  )
  member = models.ProjectMember(
    id="mem-sam", project_id="proj-guest", display_name="Sam", role="editor",
  )
  db.add_all([
    project,
    member,
    create_chat(id="member-chat", title="Sam's chat", messages=[], project_id="proj-guest"),
    models.ProjectGuestChat(chat_id="member-chat", member_id="mem-sam"),
  ])
  db.commit()
  db.expunge_all()
  return AgentKey


def test_a_members_own_agent_run_reaches_their_chat(db):
  """The member chat's own confined project agent run drives the chat, so it
  can save the member's question and approval cards and settle its deletions
  there — the bug was that this run saw its own chat as not found."""
  from app.resource_access import get_active_chat_for_principal

  AgentKey = _member_chat(db)
  owner = models.Owner(username="owner")
  run_key = AgentKey(0, "edit", frozenset({"ask", "web"}), "claude", "member-chat", "run-1", "proj-guest")
  principal = Principal(
    owner=owner, app_id=None, scope="owner",
    chat_id="member-chat", run_id="run-1", app_agent=run_key,
  )
  chat = get_active_chat_for_principal(db, "member-chat", principal)
  assert chat.id == "member-chat"


def test_the_owner_and_foreign_agents_never_reach_a_member_chat(db):
  """To the owner and to any agent bound to another chat, a member's chat is
  not there — the boundary the ``member_session`` gate exists to hold."""
  from app.resource_access import get_active_chat_for_principal

  AgentKey = _member_chat(db)
  owner = models.Owner(username="owner")

  # The owner's own token: a member's chat does not exist for her.
  with pytest.raises(HTTPException) as owner_exc:
    get_active_chat_for_principal(db, "member-chat", Principal(owner=owner, app_id=None))
  assert owner_exc.value.status_code == 404

  # A project agent run bound to a DIFFERENT chat cannot reach this one.
  foreign = AgentKey(0, "edit", frozenset({"ask"}), "claude", "other-chat", "run-2", "proj-guest")
  with pytest.raises(HTTPException) as foreign_exc:
    get_active_chat_for_principal(
      db, "member-chat",
      Principal(owner=owner, app_id=None, chat_id="other-chat", run_id="run-2", app_agent=foreign),
    )
  assert foreign_exc.value.status_code == 404
