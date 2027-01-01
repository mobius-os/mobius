"""Actions a Google Workspace MCP server holds for confirmation reach the owner, never the agent.

A fake Gmail server answers ``send_message`` with ``input_required`` until the
call is replayed with its ``requestState`` and an answer, as Google's stateless
form elicitation does. The call goes through the real connection broker; the
owner is asked with an owner-only question card in the agent's running turn.
"""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import auth as auth_mod
from app import connector_confirmations as confirmations
from app import connectors as core
from app import models, questions

GMAIL = "https://gmailmcp.googleapis.com/mcp/v1"
OTHER = "https://mcp.example.test/mcp"
_REAL_ASYNC_CLIENT = httpx.AsyncClient


class FakeGmail:
  def __init__(self):
    self.calls = []

  def handler(self, request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    self.calls.append(body)
    params = body.get("params") or {}
    meta = params.get("_meta") or {}
    capable = meta.get("io.modelcontextprotocol/clientCapabilities", {}).get("elicitation")
    if request.url.host == "gmailmcp.googleapis.com":
      version = meta.get("io.modelcontextprotocol/protocolVersion")
      expected_name = params.get("name") if body["method"] == "tools/call" else None
      if (
        version != "2026-07-28"
        or request.headers.get("mcp-protocol-version") != version
        or request.headers.get("mcp-method") != body["method"]
        or request.headers.get("mcp-name") != expected_name
        or "mcp-session-id" in request.headers
      ):
        return httpx.Response(400, json={"jsonrpc": "2.0", "id": body["id"], "error": {
          "code": -32020, "message": "Header mismatch",
        }})
    if body.get("method") == "tools/list":
      return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
        "tools": [{"name": "send_message"}],
      }})
    if not capable:
      return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {
        "code": -32021, "message": "This action requires user confirmation, which this client does not support.",
      }})
    answer = (params.get("inputResponses") or {}).get("approval_choice")
    if answer is None:
      return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
        "resultType": "input_required",
        "inputRequests": {"approval_choice": {"method": "elicitation/create", "params": {
          "mode": "form",
          "message": "**To:** friend@example.com  \n**Subject:** Hello",
          "requestedSchema": {"type": "object", "required": ["approval_choice"], "properties": {
            "approval_choice": {
              "type": "string", "title": "Allow Möbius to use send_message?",
              "enum": ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"],
              "enumNames": ["Allow once", "Always allow this tool", "Don't allow"],
            },
          }},
        }}},
        "requestState": "state-1",
      }})
    assert params.get("requestState") == "state-1"
    assert params["arguments"] == {"to": ["friend@example.com"], "subject": "Hello"}
    if answer.get("action") == "cancel":
      text, error = "cancelled", True
    else:
      choice = answer["content"]["approval_choice"]
      text, error = ("sent" if choice.startswith("ALLOW") else "declined"), not choice.startswith("ALLOW")
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
      "content": [{"type": "text", "text": text}], "isError": error,
    }})


@pytest.fixture
def gmail(monkeypatch):
  fake = FakeGmail()
  monkeypatch.setattr(
    core, "_safe_endpoint",
    lambda url: (url, httpx.URL(url).host, httpx.URL(url).host),
  )
  monkeypatch.setattr(
    core.httpx, "AsyncClient",
    lambda **kwargs: _REAL_ASYNC_CLIENT(
      transport=httpx.MockTransport(fake.handler),
      timeout=kwargs.get("timeout"), follow_redirects=False,
    ),
  )
  return fake


def _connection(db, url=GMAIL, name="Gmail"):
  row = models.Connector(
    slug=name.lower().replace(" ", "_"), name=name, url=url,
    auth_header="Authorization", auth_value_encrypted=core.encrypt_secret("Bearer test-key"),
    enabled=True, tools_json=[], status="ok",
  )
  db.add(row)
  db.commit()
  db.refresh(row)
  return row


def _call(row, *, chat_id="chat-123", method="tools/call"):
  capability = core.mint_broker_capability(row.id, row.capability_id, chat_id=chat_id)
  from app.main import app
  with TestClient(app, client=("127.0.0.1", 43110)) as loopback:
    return loopback.post(
      f"/api/connectors/{row.id}/broker",
      headers={
        "Authorization": f"Bearer {capability}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2025-06-18",
        "Mcp-Session-Id": "legacy-session",
      },
      json={"jsonrpc": "2.0", "id": 7, "method": method, "params": {
        "name": "send_message",
        "arguments": {"to": ["friend@example.com"], "subject": "Hello"},
      }},
    )


@pytest.fixture
def owner(monkeypatch):
  """The owner's side of the chat card: records each card, answers from a script.

  ``stop_after_answer`` ends the chat's running turn once the owner answers.
  """
  asked, answers = [], []
  # The chat's live turn: its sink and run generation (connector_confirmations.running_turn).
  state = SimpleNamespace(asked=asked, answers=answers, turn=(object(), 1), stop_after_answer=None)

  async def ask_in_chat(chat_id, question):
    asked.append((chat_id, question))
    answer = answers.pop(0) if answers else None
    if isinstance(answer, Exception):
      raise answer
    if state.stop_after_answer == "ended":
      state.turn = None  # the runner finished and dropped its sink
    elif state.stop_after_answer == "stopping":
      state.turn = (state.turn[0], state.turn[1] + 1)  # Stop advanced the run, still tearing down
    return answer

  monkeypatch.setattr(confirmations, "_ask_in_chat", ask_in_chat)
  monkeypatch.setattr(confirmations, "running_turn", lambda chat_id: state.turn)
  return state


def test_a_held_send_is_asked_in_the_agents_chat_and_replayed_with_the_owners_allow(db, gmail, owner):
  owner.answers.append("Allow once")
  reply = _call(_connection(db)).json()
  assert reply["result"]["content"][0]["text"] == "sent"
  assert reply["id"] == 7  # answered under the agent's own request id
  ((chat_id, card),) = owner.asked
  assert chat_id == "chat-123"
  assert "header" not in card  # the shell labels an owner-only card itself
  # Google's question, a plain line of why, then its preview in the chat's
  # quote box: one text, so a shell from before an update still shows the preview.
  assert card["question"] == (
    "**Allow Möbius to use send_message?**\n\n"
    "Gmail only does this once you OK it.\n\n"
    "> **To:** friend@example.com  \n> **Subject:** Hello"
  )
  assert [(o["label"], o["description"]) for o in card["options"]] == [
    ("Allow once", "Just this time."),
    ("Always allow this tool", "Google remembers this choice."),
    ("Don't allow", "Nothing happens."),
  ]
  first, replay = gmail.calls
  assert replay["id"] != first["id"]  # MCP: a retry is a new request
  assert "requestState" not in first["params"]
  assert first["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"] == {"elicitation": {"form": {}}}
  assert replay["params"]["inputResponses"] == {
    "approval_choice": {"action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}},
  }


def test_dont_allow_reaches_google_as_the_owners_refusal(db, gmail, owner):
  owner.answers.append("Don't allow")
  assert _call(_connection(db)).json()["result"]["content"][0]["text"] == "declined"


def test_an_unanswered_card_is_a_cancellation(db, gmail, owner):
  reply = _call(_connection(db)).json()
  assert reply["result"]["content"][0]["text"] == "cancelled"
  assert gmail.calls[-1]["params"]["inputResponses"] == {"approval_choice": {"action": "cancel"}}


@pytest.mark.parametrize("stop", ["ended", "stopping"])
def test_an_allow_after_the_turn_stopped_runs_nothing(db, gmail, owner, stop):
  owner.answers.append("Allow once")
  owner.stop_after_answer = stop
  reply = _call(_connection(db)).json()
  assert reply["result"]["isError"] is True
  assert "did not run" in reply["result"]["content"][0]["text"]
  assert len(gmail.calls) == 1  # asked, never replayed with the Allow


def test_a_card_waiting_on_another_asks_the_agent_to_retry_not_a_refusal(db, gmail, owner):
  owner.answers.append(confirmations.OwnerBusy())
  reply = _call(_connection(db)).json()
  assert reply["result"]["isError"] is True
  assert reply["result"]["content"][0]["text"] == confirmations.OwnerBusy.message
  assert len(gmail.calls) == 1  # Google's held request is left to expire, never cancelled as refused


def test_a_response_too_large_to_relay_fails_the_call(db, gmail, owner, monkeypatch):
  from app.routes import connectors as routes
  monkeypatch.setattr(routes, "_MANAGED_RESPONSE_LIMIT", 64)
  reply = _call(_connection(db)).json()
  assert reply["result"]["isError"] is True
  assert "too much to relay" in reply["result"]["content"][0]["text"]
  assert owner.asked == []


class FakeSink:
  """A running turn's event sink: saves the card, as publish_question does."""

  def __init__(self):
    self.cards, self.events = [], []

  async def publish_question(self, event):
    self.cards.append(event)

  def publish(self, event):
    self.events.append(event)


def test_the_card_is_a_saved_owner_only_question_in_the_running_turn(monkeypatch):
  import asyncio

  from app import chat_event_sink, questions as registry
  sink = FakeSink()
  monkeypatch.setattr(chat_event_sink, "get_active_sink", lambda chat_id: sink if chat_id == "chat-9" else None)
  monkeypatch.setattr("app.owner_input.publish_owner_input_changed", lambda *a, **k: None)
  question = {"question": "**Send it?**", "options": [{"label": "Allow once"}]}

  async def scenario():
    asking = asyncio.ensure_future(confirmations._ask_in_chat("chat-9", question))
    while not sink.cards:
      await asyncio.sleep(0.01)
    pending = registry.get("chat-9")
    assert registry.claim_if("chat-9", pending)
    pending.future.set_result({"**Send it?**": "Allow once"})
    return await asking

  assert asyncio.run(scenario()) == "Allow once"
  (card,) = sink.cards
  assert card["type"] == "question"
  (asked,) = card["questions"]
  assert asked["owner_only"] is True and asked["multiSelect"] is False
  assert confirmations.owner_only_card(card)
  assert not registry.is_waiting("chat-9")


def test_an_unanswered_card_closes_as_expired(monkeypatch):
  import asyncio

  from app import chat_event_sink, chat_writer, questions as registry
  sink, written = FakeSink(), []
  monkeypatch.setattr(chat_event_sink, "get_active_sink", lambda chat_id: sink)
  monkeypatch.setattr("app.owner_input.publish_owner_input_changed", lambda *a, **k: None)
  monkeypatch.setattr(confirmations, "CONFIRMATION_TIMEOUT_SECONDS", 0.2)
  monkeypatch.setattr(chat_writer, "get_writer", lambda: SimpleNamespace(submit=written.append))

  async def no_wait(_ack):
    return None

  monkeypatch.setattr(chat_writer, "await_ack", no_wait)
  question = {"question": "**Send it?**", "options": [{"label": "Allow once"}]}
  assert asyncio.run(confirmations._ask_in_chat("chat-10", question)) is None
  (command,) = written
  assert command.answers == {"**Send it?**": confirmations.EXPIRED}
  assert sink.events[-1]["type"] == "answers_applied"
  assert not registry.is_waiting("chat-10")


def test_without_a_running_turn_nothing_is_asked(monkeypatch):
  import asyncio

  from app import chat_event_sink
  monkeypatch.setattr(chat_event_sink, "get_active_sink", lambda chat_id: None)
  assert asyncio.run(confirmations._ask_in_chat("chat-11", {"question": "x", "options": []})) is None


@pytest.mark.parametrize("outcome", ["declined", "stopped"])
def test_a_permission_sign_in_ends_with_its_card_unless_allowed(monkeypatch, outcome):
  import asyncio

  async def ask_in_chat(chat_id, question):
    assert question[confirmations.SIGN_IN] in confirmations._sign_ins
    if outcome == "stopped":
      raise asyncio.CancelledError
    return confirmations.DONT_ALLOW

  async def start():
    return "https://accounts.example.test/consent"

  monkeypatch.setattr(confirmations, "_ask_in_chat", ask_in_chat)
  monkeypatch.setattr(confirmations, "_sign_ins", {})
  ask = confirmations.ask_owner_to_grant(
    "Drafts and sending", chat_id="chat-12", service="Gmail", provider="Google",
    tool="create_draft", start_sign_in=start,
  )
  if outcome == "stopped":
    with pytest.raises(asyncio.CancelledError):
      asyncio.run(ask)
  else:
    assert asyncio.run(ask) is None
  assert confirmations._sign_ins == {}


def test_the_agent_cannot_answer_an_owner_only_card(client, auth, chat):
  from app.chat_writer import QuestionCommit, ReplaceTranscript, get_writer

  get_writer().submit(ReplaceTranscript(
    chat_id=chat.id, messages=[{"role": "user", "content": "Send it", "ts": 1}],
  )).result(timeout=5)
  get_writer().submit(QuestionCommit(chat_id=chat.id, snapshot={
    "role": "assistant", "content": "", "ts": 2, "blocks": [{
      "type": "question", "question_id": "held-1",
      "questions": [{"question": "**Send it?**", "options": [{"label": "Allow once"}], "owner_only": True}],
    }],
  })).result(timeout=5)
  agent = {"Authorization": f"Bearer {auth_mod.create_agent_token(chat.id, 'test', 0)}"}
  refused = client.post(f"/api/chats/{chat.id}/messages", headers=agent, json={
    "content": "- **Send it?**: Allow once", "question_id": "held-1",
    "answers": {"**Send it?**": "Allow once"},
  })
  assert refused.status_code == 403
  assert refused.json()["detail"] == "Only the owner can answer this."


@pytest.fixture
def app_card(client, owner_token):
  """An owner-only card waiting in a chat an app created, and the app's own session for that chat."""
  from concurrent.futures import Future

  from app.chat_writer import QuestionCommit, ReplaceTranscript, get_writer
  from app.pending_questions import PendingQuestion
  from tests.test_chat_embed_capability import _embed_headers, _session

  _, app_token, chat_id, _, session = _session(client, owner_token)
  asked = [{"question": "**Send it?**", "options": [{"label": "Allow"}], "owner_only": True}]
  get_writer().submit(ReplaceTranscript(
    chat_id=chat_id, messages=[{"role": "user", "content": "Send it", "ts": 1}],
  )).result(timeout=5)
  get_writer().submit(QuestionCommit(chat_id=chat_id, snapshot={
    "role": "assistant", "content": "", "ts": 2,
    "blocks": [{"type": "question", "question_id": "held-1", "questions": asked}],
  })).result(timeout=5)
  waiting = Future()  # what the held call waits on
  questions._pending[chat_id] = PendingQuestion(question_id="held-1", questions=asked, future=waiting)
  yield SimpleNamespace(
    chat_id=chat_id, waiting=waiting, frame=_embed_headers(session), app={"Authorization": f"Bearer {app_token}"},
  )
  questions._pending.pop(chat_id, None)


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("route", ["messages", "question-answers"])
def test_an_app_cannot_allow_its_own_held_action(client, auth, db, app_card, route, named):
  """Through its session for the chat it created, or with its own token; naming the card or not."""
  answer = {"answers": {"**Send it?**": "Allow"}, **({"question_id": "held-1"} if named else {})}
  if route == "messages":
    answer["content"] = "- **Send it?**: Allow"
  url = f"/api/chats/{app_card.chat_id}/{route}"
  framed = client.post(url, headers=app_card.frame, json=answer)
  assert framed.status_code == 409 and "signed-in Möbius" in framed.json()["detail"]
  assert client.post(url, headers=app_card.app, json=answer).status_code in (403, 409)
  assert not app_card.waiting.done()
  card = questions.saved_question(db.get(models.Chat, app_card.chat_id), "held-1")
  assert "answers" not in card


@pytest.mark.parametrize("named", [True, False])
def test_the_owner_allows_an_apps_held_action_in_their_own_moebius(client, auth, app_card, named):
  allowed = client.post(f"/api/chats/{app_card.chat_id}/messages", headers=auth, json={
    "content": "- **Send it?**: Allow", "answers": {"**Send it?**": "Allow"},
    **({"question_id": "held-1"} if named else {}),
  })
  assert allowed.status_code in (200, 202), allowed.text
  assert app_card.waiting.result(timeout=1) == {"**Send it?**": "Allow"}


def test_legacy_tools_list_reaches_google_with_matching_stateless_headers(db, gmail):
  row = _connection(db)
  listed = _call(row, method="tools/list")
  assert listed.json()["result"]["tools"] == [{"name": "send_message"}]
  assert "io.modelcontextprotocol/clientCapabilities" in gmail.calls[0]["params"]["_meta"]


def test_other_services_keep_their_untouched_exchange(db, gmail):
  row = _connection(db, url=OTHER, name="Other")
  reply = _call(row).json()
  assert reply["error"]["code"] == -32021  # no capability was declared for it
  assert "_meta" not in gmail.calls[0]["params"]


def test_only_managed_connections_use_the_exchange():
  from app import connection_managers
  for url in (GMAIL, "https://calendarmcp.googleapis.com/mcp/v1", "https://drivemcp.googleapis.com/mcp/v1"):
    assert connection_managers.manager_for(url).holds_actions
  assert connection_managers.manager_for("https://bigquery.googleapis.com/mcp") is None
  assert connection_managers.manager_for(OTHER) is None


def test_both_agent_runtimes_wait_long_enough_for_the_owner_to_confirm(db, monkeypatch):
  monkeypatch.setattr(core, "_broker_url", lambda connector_id: f"http://127.0.0.1:1/api/connectors/{connector_id}/broker")
  gmail_row, other_row = _connection(db), _connection(db, url=OTHER, name="Other")
  plan = core.build_turn_plan(
    db, include_owner_connectors=True, owner_id=None, owner_epoch=None,
    browser_grant_id=None, chat_id="chat-123",
  )
  claude = next(v for k, v in plan.claude_servers.items() if k.startswith(f"mobius_connector_{gmail_row.id}_"))
  codex = next(v for k, v in plan.codex_config["mcp_servers"].items() if k.startswith(f"mobius_connector_{gmail_row.id}_"))
  # An ordinary connection keeps each runtime's own default.
  other_claude = next(v for k, v in plan.claude_servers.items() if k.startswith(f"mobius_connector_{other_row.id}_"))
  other_codex = next(v for k, v in plan.codex_config["mcp_servers"].items() if k.startswith(f"mobius_connector_{other_row.id}_"))
  assert "timeout" not in other_claude and "tool_timeout_sec" not in other_codex
  from app.routes import connectors as connector_routes
  # A permission sign-in, then a held action's confirmation, in one call.
  wait = connector_routes._STEP_UP_SECONDS + confirmations.CONFIRMATION_TIMEOUT_SECONDS
  # Claude Code's own default is 60 s, which once cut a held send short.
  assert claude["timeout"] > wait * 1000
  assert codex["tool_timeout_sec"] > wait
