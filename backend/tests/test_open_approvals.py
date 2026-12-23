"""The owner's one list of the approvals open in every chat.

It offers what each chat itself shows and nothing it hides: only approvals,
only once shown, never one set aside, in a deleted chat, behind a barring card
or in a project member's own chat, and only to the owner.
"""
from datetime import datetime

from app import models, owner_input_requests as requests
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import isolated_restart_source, no_wake  # noqa: F401

PATH = "/api/chats/input-requests/approvals"


def _ask(db, chat_id, key, *, kind="approval", shown=True, prompt=None):
  spec = {"kind": kind, "prompt": prompt or f"Approve {key}?"}
  if kind == "approval":
    spec |= {"options": [{"label": "Approve"}, {"label": "Not now"}],
             "work_key": f"github:acme/notes:pr:7:{key}"}
  row = models.OwnerInputRequest(
    id=f"r-{chat_id}-{key}", chat_id=chat_id, key=key, revision=1, status="open",
    shown_revision=1 if shown else None, spec_json=requests.normalize_spec(spec), blocks_json={})
  db.add(row)
  db.commit()
  return row


def _chat(db, chat_id, **fields):
  chat = models.Chat(id=chat_id, title=f"Chat {chat_id}", **fields)
  db.add(chat)
  db.commit()
  return chat


def _member_chat(db):
  project = models.Project(id="shared", name="Shared", root_path="/tmp/mobius-tests/shared")
  member = models.ProjectMember(id="member", project_id=project.id, display_name="Sam", role="editor")
  db.add_all([project, member])
  db.flush()
  chat = _chat(db, "member-chat", project_id=project.id)
  db.add(models.ProjectGuestChat(chat_id=chat.id, member_id=member.id))
  return chat.id


def _listed(client, auth):
  response = client.get(PATH, headers=auth)
  assert response.status_code == 200, response.text
  return {chat["chat_id"]: [entry["key"] for entry in chat["requests"]] for chat in response.json()}


def test_the_list_holds_every_chat_s_shown_approvals_and_nothing_else(client, auth, db, chat):
  _ask(db, chat.id, "first")
  _ask(db, chat.id, "question", kind="question")
  _ask(db, chat.id, "unshown", shown=False)
  _ask(db, _chat(db, "other").id, "second")
  aside = _ask(db, "other", "aside")
  aside.muted_revision = aside.revision
  _ask(db, _chat(db, "gone", deleted_at=datetime(2026, 1, 1)).id, "deleted")
  _ask(db, _chat(db, "barred", pending_question_id="card").id, "hidden")
  _ask(db, _member_chat(db), "private")

  assert _listed(client, auth) == {chat.id: ["first"], "other": ["second"]}
  entry = client.get(PATH, headers=auth).json()[1]
  assert entry["title"] == "Chat other"
  assert entry["requests"] == [item for item in requests.owner_requests(db, db.get(models.Chat, "other"))
                               if item["key"] == "second"]
  assert entry["requests"][0]["links"] == [{"label": "acme/notes#7", "url": "https://github.com/acme/notes/pull/7"}]


def test_an_answer_given_from_the_list_settles_it_in_its_own_chat(client, auth, db, chat, no_wake):  # noqa: F811
  row = _ask(db, chat.id, "ship")
  response = client.post(f"/api/chats/{chat.id}/input-requests/answers", headers=auth, json={
    "answers": [{"request_id": row.id, "revision": 1, "selected": ["0"]}], "cid": "from-the-list"})
  assert response.status_code == 202, response.text
  assert response.json()["requests"] == []
  assert _listed(client, auth) == {}


def test_only_the_owner_reads_the_list(client, db, chat):
  assert client.get(PATH).status_code == 401
  agent = inputs.start_run(db, chat.id, f"list-{chat.id}")
  assert client.get(PATH, headers=agent).status_code == 403


def test_a_shared_browser_guest_is_refused(client, auth, db, chat, monkeypatch):
  _ask(db, chat.id, "ship")
  monkeypatch.setattr("app.deps.acts_for_guest", lambda principal: True)
  assert client.get(PATH, headers=auth).status_code == 403
