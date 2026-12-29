"""What a shared chat's guest is sent.

A guest reads what people and the agent say to each other and nothing of the
owner's own side, the agent's work included (``guest_responses``,
``reply_view``). The first test fills a chat with things that are the owner's
and searches every read a guest can make for them; the next make each new
field or event a decision; the rest follow the live streams, the chat's
pictures and the answers to a guest's own calls.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app import guest_responses, models, transcript_rows
from app.broadcast import create_broadcast
from app.chat_writer import AppendPending, PromotePending, create_chat, get_writer
from app.deps import guest_routes
from app.main import app
from app.routes import chats_stream
from tests.owner_input_fixtures import APPROVAL, QUESTION, no_wake  # noqa: F401
from tests.test_shared_chat_guests import _directory, guest  # noqa: F401

FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "src" / "components" / "ChatView"

# Each is seeded somewhere the owner's own view shows it.
OTHER_TITLES = ("Severance talks", "Clinic results", "Payroll audit")
OTHER_IDS = ("other-branch", "other-peer", "other-goal", "helper-child")
OWNERS_WORDS = ("Publish the release notes", "Carrier for the agent only", "session-of-the-provider",
                "Her rent is due", "diary.md", "The figures are ready", "Checking the draft")
STEPS = [
  {"type": "thinking", "content": "Her rent is due, so keep it cheap.", "thinking_id": "th-1"},
  {"type": "tool", "tool": "Read", "input": "/data/private/diary.md", "output": "Her rent is due on Friday.",
   "tool_use_id": "t1", "status": "done"},
]


@pytest.fixture
def private(chat, db):
  """The shared chat with other chats, an approval, a hidden carrier, a
  provider thread and settings all attached to it."""
  from app import owner_input_requests as requests

  for chat_id, title in zip(OTHER_IDS, (*OTHER_TITLES, "Checking the draft")):
    db.add(create_chat(id=chat_id, title=title, messages=[]))
  db.flush()
  db.add(models.ChatRun(id="run-1", root_run_id="run-1", chat_id=chat.id, status="completed", provider="claude"))
  db.add(models.ChatGoal(id="goal-1", chat_id=chat.id, objective="Finish the draft", status="open"))
  db.flush()
  db.add(models.GoalDependency(
    id="dependency-1", waiting_goal_id="goal-1", waiting_chat_id=chat.id, target_kind="claim_acquisition",
    target_key="claim:x", target_claim_id="x", target_acquisition_id="x", result_disposition="delivered",
    received_run_id="run-1",
    outcome_json={"kind": "completed", "summary": "The figures are ready", "outcome": "Done",
                  "source_chat_id": "other-goal", "source_chat_title": "Payroll audit"},
  ))
  db.add(models.Delegation(
    id="delegation-1", parent_chat_id=chat.id, child_chat_id="helper-child", task_key="checking-the-draft",
    parent_root_run_id="run-1", provider="claude", scope="", cwd="/data", prompt_sha256="0",
  ))
  for note_id, sender, recipient in (
    ("note-in", "other-peer", chat.id), ("note-out", chat.id, "other-peer"), ("note-helper", "helper-child", chat.id),
  ):
    db.add(models.AgentCoordinationMessage(
      id=note_id, room_kind="workspace", room_id="owner", from_chat_id=sender, to_chat_id=recipient,
      kind="note", delivery="next_turn", body="The figures are ready",
    ))
  for key, spec in (("publish", APPROVAL), ("tone", QUESTION)):
    requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None, key=key, spec=dict(spec))
  for row in db.query(models.OwnerInputRequest).filter_by(chat_id=chat.id):
    row.shown_revision = row.revision
  db.commit()
  shown = [requests.asked_entry(entry) for entry in requests.owner_requests(db, chat)]
  approval = next(entry for entry in shown if entry["kind"] == "approval")
  question = next(entry for entry in shown if entry["kind"] == "question")
  chat.branch_origin = {"chat_id": "other-branch", "title": "Severance talks", "through_count": 1}
  chat.session_id = "session-of-the-provider"
  chat.agent_settings_json = {"model": "claude-opus-5-6", "effort": "high"}
  chat.pending_messages = [{
    "role": "user", "hidden": True, "kind": "continuation", "cid": "queued-carrier", "ts": 4,
    "content": "Carrier for the agent only",
  }]
  transcript_rows.replace_all(db, chat, [
    {"role": "user", "content": "Finish the draft", "cid": "m1", "ts": 1},
    {"role": "assistant", "id": "run-1", "ts": 2, "content": "Working on it.",
     "blocks": [*STEPS, {"type": "text", "content": "Working on it."}]},
    {"role": "user", "hidden": True, "kind": "continuation", "continuation_reason": "question_answer", "cid": "m2",
     "ts": 3, "content": "Carrier for the agent only",
     "owner_answers": [{"key": "tone", "text": "Formal", "asked": question},
                       {"key": "publish", "selected": ["Publish"], "asked": approval}],
     "owner_unanswered": [approval]},
  ])
  db.commit()
  return chat


def _reads(chat_id):
  """Every GET a guest's session reaches that ends by itself."""
  for method, path in sorted(guest_routes(app)):
    if method == "GET" and not path.endswith(("/stream", "/events/system")):
      yield re.sub(r"\{(\w+)(:path)?\}", lambda m: chat_id if m[1] == "chat_id" else "x1", path)


def _work_reads(chat_id):
  """The reads the owner's screen opens the agent's work with."""
  chat = f"/api/chats/{chat_id}"
  return (
    f"{chat}/activity", f"{chat}/activity-detail?message_index=1&start=0&end=2", f"{chat}/message-sources?message_index=1",
    f"{chat}/tool-output/t1", f"{chat}/thinking-trace/th-1", f"{chat}/goal-plan",
    f"/api/agent-coordination/chats/{chat_id}", f"/api/agent-coordination/chats/{chat_id}/history",
    f"/api/agent-coordination/chats/{chat_id}/messages/note-in", "/api/chat-waits/dependencies/dependency-1/text",
  )


def test_no_read_of_a_guests_names_the_owners_other_chats_or_approvals(client, auth, private, guest):
  owners, guests = "", ""
  for url in _reads(private.id):
    owners += client.get(url, headers=auth).text
    answer = client.get(url, headers=guest["headers"])
    assert answer.status_code < 500, (url, answer.text)
    for word in (*OTHER_TITLES, *OTHER_IDS, *OWNERS_WORDS, "claude-opus-5-6"):
      assert word not in answer.text, (word, url)
    guests += answer.text
  for url in _work_reads(private.id):
    owners += client.get(url, headers=auth).text
    assert client.get(url, headers=guest["headers"]).status_code in (401, 403), url
  # The seeds are really there, and what belongs to the conversation still is.
  for word in (*OTHER_TITLES, *OTHER_IDS, *OWNERS_WORDS):
    assert word in owners, word
  for word in ("Finish the draft", "Working on it.", QUESTION["prompt"], "Formal"):
    assert word in guests, word


def test_a_guest_reads_that_the_agent_worked_but_not_on_what(client, private, guest):
  rows = client.get(f"/api/chats/{private.id}", headers=guest["headers"]).json()["messages"]
  reply = next(row for row in rows if row["role"] == "assistant")
  assert reply["blocks"] == [{"type": "work"}, {"type": "text", "content": "Working on it."}]


def test_rows_the_platform_wrote_for_the_agent_keep_no_words():
  carrier = {"role": "user", "ts": 1, "content": "Read the summary below.", "blocks": [{"type": "text", "content": "x"}]}
  for row in (
    {**carrier, "kind": "continuation", "continuation_reason": "manual"},
    {**carrier, "kind": "peer_message"},
    {**carrier, "hidden": True},
    {**carrier, "_agent_input": True},
    {**carrier, "role": "assistant", "kind": "compaction"},
    {**carrier, "role": "system"},
  ):
    shown = guest_responses.row(row)
    assert shown["content"] == "" and "blocks" not in shown, row
    assert shown.get("hidden") is True or row.get("kind") == "continuation"
  person = {"role": "user", "ts": 1, "cid": "c", "content": "Hello", "timezone": "Europe/Lisbon", "viewport": {"width": 390}}
  assert guest_responses.row(person) == {"role": "user", "ts": 1, "cid": "c", "content": "Hello"}


def test_a_turn_starting_from_the_queue_brings_a_guest_no_agents_words(chat, db, guest):
  member = db.get(models.ChatShareMember, guest["member"])
  alice = {"role": "guest", "handle": member.handle, "member": member.id}
  for cid, author in (("AGENT-WORDS", None), ("hello", alice)):
    get_writer().submit(AppendPending(chat_id=chat.id, run_token="", author=author, user_msg={
      "role": "user", "content": cid, "ts": 1, "cid": cid, "attachments": [{"name": f"{cid}.pdf"}],
    })).result(timeout=5)
  message = get_writer().submit(PromotePending(chat_id=chat.id, run_token="next")).result(timeout=5)["promoted"]
  assert "AGENT-WORDS" in message["content"]
  shown = guest_responses.Stream().event({"type": "queued_turn_starting", "ts": 1, "message": message})["message"]
  assert shown["content"] == "hello" and shown["attachments"] == [{"name": "hello.pdf"}]
  assert [(row["content"], bool(row.get("hidden"))) for row in shown["_messages"]] == [("", True), ("hello", False)]
  assert "AGENT-WORDS.pdf" not in json.dumps(shown)


def test_every_field_of_a_chat_read_is_decided_for_guests(client, auth, chat, guest):
  decided = guest_responses.CHAT_FIELDS | guest_responses.CHAT_WITHHELD
  assert not guest_responses.CHAT_FIELDS & guest_responses.CHAT_WITHHELD
  seen = set()
  for path in (f"/api/chats/{chat.id}?anchor=none", f"/api/chats/{chat.id}/runtime"):
    owners = set(client.get(path, headers=auth).json())
    assert owners <= decided, f"decide in guest_responses: {sorted(owners - decided)}"
    assert set(client.get(path, headers=guest["headers"]).json()) == owners & guest_responses.CHAT_FIELDS
    seen |= owners
  assert decided == seen


def test_every_stream_event_the_chat_screen_reads_is_decided_for_guests():
  screen = (FRONTEND / "useStreamConnection.js").read_text() + (FRONTEND / "chatSystemEvents.js").read_text()
  read = set(re.findall(r"event\.type [!=]== '(\w+)'", screen)) | set(re.findall(r"^  '(\w+)',$", screen, re.M))
  sent = guest_responses.CONVERSATION_EVENTS | guest_responses.CONTROL_EVENTS.keys()
  kept = guest_responses.WORK_EVENTS | guest_responses.WITHHELD_EVENTS
  assert {"text", "done", "theme_updated"} <= read
  # The one event only a guest is sent.
  assert read - {"work"} <= sent | kept
  assert not sent & kept and not guest_responses.WORK_EVENTS & guest_responses.WITHHELD_EVENTS


# -- The live streams --------------------------------------------------------------------

def _events(client, path, headers):
  res = client.get(path, headers=headers)
  assert res.status_code == 200, res.text
  return [json.loads(line[6:]) for line in res.text.splitlines() if line.startswith("data: ")]


def test_a_guests_stream_carries_the_reply_but_not_what_it_cost(client, auth, private, db, guest):
  from app import owner_input_requests as requests
  live = create_broadcast(private.id)
  for event in (
    {"type": "session_init", "session_id": "session-of-the-provider"},
    {"type": "text", "content": "Here is the draft."},
    {"type": "context_usage", "used": 1200, "limit": 200000},
    {"type": "task_progress", "task_id": "t", "usage": {"total_tokens": 991}, "last_tool_name": "Read"},
    {"type": "app_updated", "appId": "7"},
    {"type": "open_item", "itemKind": "chat", "itemId": "other-peer"},
    {"type": "owner_requests_changed", **requests.owner_projection(db, private)},
    {"type": "queued_turn_starting", "ts": 9, "message": {
      "role": "user", "content": "Carrier for the agent only\nNext", "cid": "n", "_run_token": "token-1", "_messages": [
        {"role": "user", "content": "Carrier for the agent only", "hidden": True, "_command_text": "secret words"},
        {"role": "user", "content": "Next", "cid": "n"}]}},
    {"type": "done", "cost_usd": 0.4321, "run_ended_ts": 5},
  ):
    live.publish(event)
  live.mark_completed()
  path = f"/api/chats/{private.id}/stream"
  owners = _events(client, path, auth)
  guests = _events(client, path, guest["headers"])
  assert {"session_init", "context_usage", "open_item"} <= {event["type"] for event in owners}
  assert [event["type"] for event in guests] == [
    "text", "owner_requests_changed", "queued_turn_starting", "done", "catch_up_done",
  ]
  by_type = {event["type"]: event for event in guests}
  assert by_type["text"]["content"] == "Here is the draft."
  assert [request["key"] for request in by_type["owner_requests_changed"]["requests"]] == ["tone"]
  assert by_type["queued_turn_starting"]["message"] == {
    "role": "user", "content": "Next", "cid": "n", "_messages": [
      {"role": "user", "content": "", "hidden": True}, {"role": "user", "content": "Next", "cid": "n"}],
  }
  assert by_type["done"] == {"type": "done", "run_ended_ts": 5}


def _sent(*events):
  stream = guest_responses.Stream()
  return [shown for event in events if (shown := stream.event(event)) is not None]


def test_a_guests_stream_tells_of_a_run_of_steps_once():
  work = [
    {"type": "thinking", "content": "Her rent is due"},
    {"type": "tool_start", "tool": "Read", "input": "/data/private/diary.md", "tool_use_id": "t1"},
    {"type": "tool_output", "content": "Her rent is due on Friday."},
    {"type": "tool_end"},
    {"type": "tool_start", "tool": "Bash", "input": "cat diary.md", "tool_use_id": "t2"},
  ]
  text = {"type": "text", "content": "Here it is."}
  # Only thinking so far, then more than that; and again after the words.
  assert _sent(*work, text, *work[1:]) == [
    {"type": "work", "minor": True}, {"type": "work"}, text, {"type": "work"},
  ]
  assert _sent({"type": "tool_start", "tool": "AskUserQuestion", "input": "Which?"}) == []


def test_a_guest_who_joins_mid_turn_or_is_steered_gets_no_steps():
  text = {"type": "text", "content": "Here it is."}
  snapshot = {"type": "stream_snapshot", "assistant_message_id": "a", "items": [text, *STEPS]}
  # The steps go on after the snapshot: the guest already knows.
  assert _sent(snapshot, {"type": "tool_start", "tool": "Bash"}) == [
    {"type": "stream_snapshot", "assistant_message_id": "a", "items": [text, {"type": "work"}]},
  ]
  cut = {"type": "steered_into_turn", "messages": [{"role": "user", "content": "Wait", "cid": "c", "ts": 1}],
         "sealed_items": [*STEPS, text], "items": []}
  sealed, after = _sent(cut, {"type": "tool_start", "tool": "Bash"})
  assert sealed["sealed_items"] == [{"type": "work"}, text] and after == {"type": "work"}


# -- The chat's pictures -----------------------------------------------------------------

def test_a_guest_opens_only_pictures_a_reply_shows(client, auth, chat, db, guest):
  from app.config import agent_scratch_root, get_settings
  png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
  media = Path(get_settings().data_dir) / "chats" / chat.id / "media"
  scratch = agent_scratch_root() / chat.id
  shown = ("map.png", "Old town.png", "_route.png", "above-card.png")
  for folder, name in (*((media, name) for name in shown), (media, "looked-at.png"), (scratch, "draft.png")):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(png)
  url = f"/api/chats/{chat.id}"
  transcript_rows.replace_all(db, chat, [
    {"role": "user", "content": f"Show ![x]({url}/media/looked-at.png)", "cid": "m1", "ts": 1},
    {"role": "assistant", "id": "a1", "ts": 2, "content": "", "blocks": [
      {"type": "tool", "tool": "Read", "input": f"{url}/media/looked-at.png", "tool_use_id": "t1", "status": "done"},
      {"type": "text", "content": f"Here: ![map]({url}/media/map.png)"},
      {"type": "text", "content": f"![old]({url}/media/Old%20town.png) ![route]({url}/media/_route.png)"},
      {"type": "question", "question_id": "q1", "questions": [{"question": "Which way?"}],
       "message": f"Two ways: ![ways]({url}/media/above-card.png)"},
    ]},
  ])
  db.commit()

  def opened(headers, path):
    token = client.post(f"{url}/media-token", headers=headers).json()["token"]
    return client.get(f"{url}/{path}", params={"token": token}).status_code

  for name in shown:
    assert opened(auth, f"media/{name}") == opened(guest["headers"], f"media/{name}") == 200, name
  for path in ("media/looked-at.png", "scratch-images/draft.png"):
    assert (opened(auth, path), opened(guest["headers"], path)) == (200, 404), path
  # Nor does typing its name tell them its size.
  asked, _reply = client.get(url, headers=guest["headers"]).json()["messages"]
  assert asked["content"] and not asked["media_dimensions"]


def test_a_picture_named_in_a_row_the_guest_cannot_read_stays_unnamed():
  sizes = {"/api/chats/c/media/looked-at.png": {"width": 4, "height": 3},
           "/api/chats/c/uploads/mine.png": {"width": 2, "height": 1}}
  typed = {"role": "user", "content": "x", "cid": "m1", "media_dimensions": sizes}
  assert guest_responses.row(typed)["media_dimensions"] == {"/api/chats/c/uploads/mine.png": {"width": 2, "height": 1}}
  assert "media_dimensions" not in guest_responses.row({**typed, "kind": "agent_note"})
  reply = {**typed, "role": "assistant"}
  assert guest_responses.row(reply)["media_dimensions"] == sizes


def test_a_guests_system_events_are_only_the_ones_their_screen_uses(chat):
  started = {"type": "chat_run_started", "chatId": chat.id}
  assert guest_responses.system_event({**started, "extra": "x"}) == started
  for kind in ("app_preview_ready", "chat_owner_input_changed", "chat_renamed", "added_later"):
    assert guest_responses.system_event({"type": kind, "chatId": chat.id}) is None


# -- What a guest's own calls answer -----------------------------------------------------

def test_answering_a_question_returns_no_open_approval(client, private, db, guest, no_wake):
  row = db.query(models.OwnerInputRequest).filter_by(key="tone").one()
  res = client.post(f"/api/chats/{private.id}/input-requests/answers", headers=guest["headers"], json={
    "answers": [{"request_id": row.id, "revision": row.revision, "text": "Formal"}],
  })
  assert res.status_code == 202, res.text
  assert "Publish the release notes" not in res.text and "Carrier for the agent only" not in res.text
  assert res.json()["requests"] == []
  recorded = [message for message in client.get(f"/api/chats/{private.id}", headers=guest["headers"]).json()["messages"]
              if message.get("owner_answers")]
  assert recorded and all("owner_unanswered" not in message or not message["owner_unanswered"] for message in recorded)


def test_a_guests_queue_changes_return_rows_as_a_guest_reads_them(client, private, guest, monkeypatch):
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  sent = client.post(f"/api/chats/{private.id}/messages", headers=guest["headers"],
                     json={"content": "One more thing", "cid": "0f8fad5b-d9cb-469f-a165-70867728950e"})
  assert sent.status_code == 202, sent.text
  cid = sent.json()["pending_message"]["cid"]
  path = f"/api/chats/{private.id}/pending/{cid}"
  edited = client.patch(path, headers=guest["headers"], json={"content": "One more thing, please"})
  removed = client.delete(path, headers=guest["headers"])
  for answer in (sent, edited, removed):
    assert answer.status_code in (200, 202), answer.text
    assert "Carrier for the agent only" not in answer.text
  assert [row["content"] for row in edited.json()["pending_messages"]] == ["", "One more thing, please"]
