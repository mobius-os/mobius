"""An agent chooses which of the owner's addresses a Gmail draft goes out from.

The calls go through the real connection broker to a fake Google holding one
draft, whose tools put the main address on every draft, as Google's do.
"""

import asyncio
import base64
import json
import time
from email import message_from_bytes, policy

import httpx
import pytest
from fastapi.testclient import TestClient

from app import connector_confirmations as confirmations
from app import connectors as core
from app import app_consent, gmail_card, gmail_sender, models
from app.app_capabilities import contract_from_manifest
from app.chat_writer import create_chat
from app.google_workspace import SERVICES

GMAIL = SERVICES[0]
MAIN, ALIAS = "me@example.com", "info@company.example"
_REAL_ASYNC_CLIENT = httpx.AsyncClient
_BODY = b"--b\r\nContent-Type: text/plain\r\n\r\nFrom: the team\r\nHi\r\n--b--\r\n"


class FakeGoogle:
  def __init__(self):
    self.calls = []      # what the MCP server was asked
    self.requests = []   # (method, path) at the Gmail API
    self.raw = None
    self.more_parts = []
    self.thread = "thread-1"
    self.version = 0
    self.auth = set()
    self.fail = {}       # (method, path ending) -> status
    self.error = "no"
    self.holds = True    # Google asks before it sends
    self.headers = []
    self.keeps_sender = False  # Gmail puts the main address back
    self.send_as = [
      {"sendAsEmail": MAIN, "displayName": "Zoë Me", "isPrimary": True},
      {"sendAsEmail": ALIAS, "displayName": "", "verificationStatus": "accepted"},
      {"sendAsEmail": "new@company.example", "verificationStatus": "pending"},
    ]

  def save(self, sender):
    self.version += 1
    self.raw = (
      b"MIME-Version: 1.0\r\nIn-Reply-To: <1@x>\r\nfrom: " + sender.encode()
      + b"\r\nTo: them@example.com\r\nBcc: quiet@example.com\r\n"
      b"Content-Type: multipart/mixed; boundary=b\r\n\r\n" + _BODY
    )

  @property
  def sender(self):
    return message_from_bytes(self.raw, policy=policy.default)["from"]

  def message(self, **more):
    return {"id": "draft-1", "message": {"id": f"m{self.version}", "threadId": self.thread, **more}}

  def handler(self, request):
    self.auth.add(request.headers.get("authorization"))
    if request.url.host == "gmailmcp.googleapis.com":
      return self.mcp(json.loads(request.content))
    path = request.url.path
    self.requests.append((request.method, path))
    for (method, ending), status in self.fail.items():
      if request.method == method and path.endswith(ending):
        return httpx.Response(status, json={"error": {"message": self.error}})
    if path == "/gmail/v1/users/me/settings/sendAs":
      return httpx.Response(200, json={"sendAs": self.send_as})
    if request.method == "PUT":
      assert path == "/upload/gmail/v1/users/me/drafts/draft-1"
      assert request.url.params["uploadType"] == "multipart"
      boundary = request.headers["content-type"].partition("boundary=")[2].encode()
      _, about, email, end = request.content.split(b"--" + boundary)
      assert end == b"--\r\n"
      assert json.loads(about.partition(b"\r\n\r\n")[2]) == {"message": {"threadId": self.thread}}
      self.version += 1
      if not self.keeps_sender:
        self.raw = email.partition(b"\r\n\r\n")[2].removesuffix(b"\r\n")
      return httpx.Response(200, json=self.message())
    assert path == "/gmail/v1/users/me/drafts/draft-1"
    if request.url.params["format"] == "minimal":
      return httpx.Response(200, json=self.message())
    if request.url.params["format"] == "full":
      return httpx.Response(200, json=self.message(payload={
        "mimeType": "multipart/mixed", "filename": "",
        "headers": [{"name": "From", "value": self.sender}, *self.headers],
        "parts": [{"mimeType": "multipart/alternative", "filename": "",
                   "parts": [{"mimeType": "text/plain", "filename": "", "body": {"size": 9}}]},
                  {"filename": "report.pdf", "body": {"attachmentId": "a1", "size": 2048}}, *self.more_parts],
      }))
    if request.url.params["format"] == "raw":
      return httpx.Response(200, json=self.message(raw=base64.urlsafe_b64encode(self.raw).decode().rstrip("=")))
    value = message_from_bytes(self.raw)["from"]
    return httpx.Response(200, json=self.message(payload={"headers": [{"name": "From", "value": value}]}))

  def mcp(self, body):
    self.calls.append(body["params"])
    if body["params"]["name"] == "send_message":
      held = self.holds and "inputResponses" not in body["params"]
      return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
        "resultType": "input_required", "requestState": "s", "inputRequests": {"choice": {"params": {
          "message": "**To:** them@example.com", "requestedSchema": {"properties": {"choice": {
            "title": "Allow?", "enum": ["ALLOW_ONCE", "DENY_ONCE"],
          }}},
        }}},
      } if held else {"content": [{"type": "text", "text": "sent"}]}})
    self.save(MAIN)
    draft = {"id": "draft-1", "messageId": f"m{self.version}", "threadId": self.thread}
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
      "content": [{"type": "text", "text": json.dumps(draft)}],
    }})


@pytest.fixture
def google(monkeypatch):
  fake = FakeGoogle()
  monkeypatch.setattr(core, "_safe_endpoint", lambda url: (url, httpx.URL(url).host, httpx.URL(url).host))

  class Client(_REAL_ASYNC_CLIENT):  # a class: libraries first imported meanwhile name it in types
    def __init__(self, **kwargs):
      super().__init__(
        transport=httpx.MockTransport(fake.handler),
        **{key: kwargs[key] for key in ("timeout", "headers", "base_url") if key in kwargs},
      )

  monkeypatch.setattr(httpx, "AsyncClient", Client)
  return fake


def _app_chat(db):
  """A chat an app the owner lets use Gmail started; the grant it runs under."""
  app = models.App(
    name="Bridge", slug="bridge", description="", jsx_source="", compiled_path="",
    source_dir="/tmp/mobius-tests/bridge",
    capability_contract=contract_from_manifest({
      "id": "bridge", "name": "Bridge", "description": "Answers Slack.", "version": "1.0.0", "entry": "index.jsx",
      "agent": {"scope": "admin", "reason": "Answers Slack.", "connections": ["google/gmail"]},
    }),
  )
  db.add(app)
  db.commit()
  db.add(create_chat(id="chat-app", title="chat", messages=[], created_by_app_id=app.id))
  db.commit()
  return {"app_chat_id": "chat-app", "app_grant": app_consent.connection_generation(app, "google/gmail")}


def _post(db, body, **lineage):
  row = models.Connector(
    slug="gmail", name="Gmail", url=GMAIL.url,
    auth_header="Authorization", auth_value_encrypted=core.encrypt_secret("Bearer test-key"),
    enabled=True, tools_json=[], status="ok",
  )
  db.add(row)
  db.commit()
  capability = core.mint_broker_capability(row.id, row.capability_id, chat_id="chat-sender", **lineage)
  from app.main import app
  with TestClient(app, client=("127.0.0.1", 43110)) as loopback:
    return loopback.post(
      f"/api/connectors/{row.id}/broker",
      headers={"Authorization": f"Bearer {capability}", "Accept": "application/json", "Content-Type": "application/json"},
      content=body,
    )


def _call(db, tool, arguments, *, method="tools/call", **lineage):
  return _post(db, json.dumps({
    "jsonrpc": "2.0", "id": 7, "method": method, "params": {"name": tool, "arguments": arguments},
  }), **lineage).json()["result"]


def test_a_new_draft_goes_out_from_the_chosen_address_and_is_otherwise_untouched(db, google):
  result = _call(db, "create_draft", {"subject": "Hi", "from": ALIAS.upper()})
  assert google.calls[0]["arguments"] == {"subject": "Hi"}  # Google's tool knows no sender
  assert google.sender == f"Zoë Me <{ALIAS}>"
  kept = google.raw
  google.save(MAIN)
  line = next(part for part in kept.split(b"\r\n") if part.startswith(b"From: "))
  assert kept.replace(line, b"from: " + MAIN.encode(), 1) == google.raw
  draft = json.loads(result["content"][0]["text"])
  assert draft == {"id": "draft-1", "messageId": "m2", "threadId": "thread-1", "sender": ALIAS}
  assert google.auth == {"Bearer test-key"}


@pytest.mark.parametrize("before, asked, after", [
  (f'"Company, Ltd" <{ALIAS}>', {}, f'"Company, Ltd" <{ALIAS}>'),
  (f"=?utf-8?q?Zo=C3=AB?= <{ALIAS}>", {"from": None}, f"Zoë <{ALIAS}>"),
  (f"Company <{ALIAS}>", {"from": MAIN}, MAIN),
])
def test_updating_a_draft_keeps_its_sender_unless_told_otherwise(db, google, before, asked, after):
  google.save(before)
  _call(db, "update_draft", {"draftId": "draft-1", "subject": "New", **asked})
  assert google.sender == after


@pytest.mark.parametrize("value", [f"Zoë <{ALIAS}>", f"=?utf-8?q?Zo=C3=AB?= <{ALIAS}>"])
def test_a_senders_name_is_read_whether_or_not_gmail_decoded_it(value):
  draft = {"message": {"payload": {"headers": [{"name": "From", "value": value}]}}}
  line = gmail_sender._from_line(draft)
  assert line.isascii()
  assert message_from_bytes(f"From: {line}\r\n\r\n".encode(), policy=policy.default)["from"] == f"Zoë <{ALIAS}>"


@pytest.mark.parametrize("unreadable", ["=?ü?q?x?=", "=?no-such-charset?q?x?=", "=?utf-8?b?a?="])
def test_a_header_python_cannot_decode_is_shown_as_written(unreadable):
  assert gmail_card.decoded(unreadable, unreadable="as written") == "as written"
  (line,) = gmail_card._header_lines({"headers": [{"name": "Subject", "value": unreadable}]})
  assert line == f"**Subject:** {gmail_card.plain(unreadable)}  "
  draft = {"message": {"payload": {"headers": [{"name": "From", "value": f"{unreadable} <{ALIAS}>"}]}}}
  assert gmail_sender._from_line(draft) == ALIAS


def test_a_draft_from_the_main_address_is_not_saved_twice(db, google):
  google.save(MAIN)
  _call(db, "update_draft", {"draftId": "draft-1", "subject": "New"})
  assert not [request for request in google.requests if request[0] == "PUT"]


@pytest.mark.parametrize("address", ["someone@else.example", "new@company.example", "not an address", 7])
def test_an_address_that_is_not_the_owners_saves_nothing(db, google, address):
  result = _call(db, "create_draft", {"subject": "Hi", "from": address})
  assert result["isError"] is True
  assert f"{MAIN}, {ALIAS}. Nothing was sent" in result["content"][0]["text"]
  assert google.calls == []


@pytest.mark.parametrize("error, says", [
  ("Request had insufficient authentication scopes.", "Gmail permission “Read”"), ("Rate limit exceeded", "(403)"),
])
def test_when_the_addresses_cannot_be_listed_the_agent_is_told_why(db, google, error, says):
  google.fail[("GET", "/sendAs")], google.error = 403, error
  result = _call(db, "create_draft", {"from": ALIAS})
  assert says in result["content"][0]["text"]
  assert google.calls == []


@pytest.mark.parametrize("why", ["fails", "slow", "not kept"])
def test_a_draft_saved_without_its_sender_is_reported_as_saved(db, google, monkeypatch, why):
  if why == "fails":
    google.fail[("PUT", "/drafts/draft-1")] = 500
  elif why == "slow":
    monkeypatch.setattr(gmail_sender, "_FINISH_SECONDS", 0.05)
    monkeypatch.setattr(gmail_sender, "_replace_from_line", lambda *_: asyncio.sleep(5))
  else:
    google.keeps_sender = True
  result = _call(db, "create_draft", {"from": ALIAS})
  assert result["isError"] is True
  text = result["content"][0]["text"]
  assert "saved as draft-1" in text and "Do not create it again" in text
  assert ("Gmail answered 500" in text) == (why == "fails")


def test_a_sign_in_lost_after_the_draft_was_saved_is_not_reported_as_nothing_done(db, google, monkeypatch):
  from fastapi import HTTPException
  from app.routes import connectors as routes

  async def attach(db, connector_id, snapshot):
    if google.calls:
      raise HTTPException(status_code=404, detail="MCP connection unavailable.")
    return snapshot

  monkeypatch.setattr(routes, "_attach_oauth_token", attach)
  result = _call(db, "create_draft", {"from": ALIAS})
  assert result["isError"] is True
  assert "create_draft ran" in result["content"][0]["text"]
  assert not [request for request in google.requests if request[0] == "PUT"]


@pytest.mark.parametrize("status, updated", [(404, 1), (500, 0)])
def test_a_draft_whose_sender_cannot_be_read_is_not_updated_unless_it_is_gone(db, google, status, updated):
  google.save(ALIAS)
  google.fail[("GET", "/drafts/draft-1")] = status
  result = _call(db, "update_draft", {"draftId": "draft-1", "subject": "New"})
  assert len(google.calls) == updated
  assert bool(result.get("isError")) == (not updated)


@pytest.mark.parametrize("tool, arguments", [
  ("create_draft", {"from": ALIAS}), ("update_draft", {"draftId": "draft-1", "subject": "New"}),
])
def test_a_name_cannot_add_a_header(db, google, tool, arguments):
  google.send_as[1]["displayName"] = "Evil\r\nBcc: spy@x.example"
  google.save(f"=?utf-8?q?Evil=0D=0ABcc=3A_spy=40x.example?= <{ALIAS}>")
  _call(db, tool, arguments)
  assert message_from_bytes(google.raw, policy=policy.default).get_all("bcc") == ["quiet@example.com"]
  assert google.sender.endswith(f"<{ALIAS}>")


class Cards(list):
  answer = "ALLOW_ONCE"
  while_open = staticmethod(lambda: None)


@pytest.fixture
def cards(monkeypatch):
  asked = Cards()

  async def ask_in_chat(chat_id, question):
    asked.append(question["question"])
    asked.while_open()
    return asked.answer

  monkeypatch.setattr(confirmations, "_ask_in_chat", ask_in_chat)
  monkeypatch.setattr(confirmations, "running_turn", lambda chat_id: ("sink", 1))
  return asked


def test_the_card_for_sending_a_draft_names_its_sender_and_files(db, google, cards):
  google.save(f"Company <{ALIAS}>")
  result = _call(db, "send_message", {"draftId": "draft-1", "attachments": [], "from": None})
  assert result["content"][0]["text"] == "sent"
  assert "from" not in google.calls[-1]["arguments"]
  (card,) = cards
  assert f"> **From:** `{ALIAS}`" in card
  assert "> **File:** `report.pdf` (2 KB)" in card
  assert "> **To:** them@example.com" in card


def test_the_card_says_so_when_the_draft_cannot_be_read(db, google, cards):
  google.fail[("GET", "/drafts/draft-1")] = 500
  _call(db, "send_message", {"draftId": "draft-1"})
  assert "could not read this draft’s sender and files" in cards[0]
  assert len(google.calls) == 2  # sent, once the owner allowed it


@pytest.mark.parametrize("part, listed", [
  ({"mimeType": "text/plain", "headers": [{"name": "content-disposition", "value": "Attachment"}]}, True),
  ({"mimeType": "application/pdf"}, True), ({"mimeType": "text/calendar"}, True), ({"mimeType": "text/csv"}, True),
  ({"mimeType": "message/rfc822"}, True),
  ({"mimeType": "text/html", "headers": [{"name": "Content-Disposition", "value": "inline"}]}, False),
])
def test_the_card_lists_a_file_without_a_name(db, google, cards, part, listed):
  google.save(ALIAS)
  google.more_parts = [{**part, "filename": "", "body": {"size": 3072}}]
  _call(db, "send_message", {"draftId": "draft-1"})
  assert (f"> **File:** `unnamed file, {part['mimeType']}` (3 KB)" in cards[0]) == listed
  assert cards[0].count("**File:**") == 1 + listed


@pytest.mark.parametrize("why, says", [("changed", "the draft changed"), ("unreadable", "did not confirm")])
def test_a_draft_that_may_have_changed_while_the_owner_decided_is_not_sent(db, google, cards, why, says):
  google.save(ALIAS)
  cards.while_open = (
    (lambda: google.save(MAIN)) if why == "changed"
    else (lambda: google.fail.update({("GET", "/drafts/draft-1"): 500}))
  )
  result = _call(db, "send_message", {"draftId": "draft-1"})
  assert result["isError"] is True
  assert says in result["content"][0]["text"] and "Nothing was sent" in result["content"][0]["text"]
  assert len(google.calls) == 1  # held, never repeated


def test_a_change_before_the_card_is_noticed_too(db, google, cards, monkeypatch):
  google.save(ALIAS)
  held = google.mcp

  def changed_meanwhile(body):
    google.save(MAIN)
    return held(body)

  monkeypatch.setattr(google, "mcp", changed_meanwhile)
  assert _call(db, "send_message", {"draftId": "draft-1"})["isError"] is True
  assert len(google.calls) == 1


@pytest.mark.parametrize("label, answer", [
  ("DENY_ONCE", {"action": "accept", "content": {"choice": "DENY_ONCE"}}), (None, {"action": "cancel"}),
])
def test_a_refusal_or_no_answer_reaches_google_even_if_the_draft_changed(db, google, cards, label, answer):
  google.save(ALIAS)
  cards.answer, cards.while_open = label, lambda: google.save(MAIN)
  _call(db, "send_message", {"draftId": "draft-1"})
  assert google.calls[-1]["inputResponses"] == {"choice": answer}


@pytest.mark.parametrize("tool, arguments, says", [
  ("send_message", {"draftId": "draft-1", "attachments": [{"content": "aGk=", "filename": "a.txt"}]}, "`update_draft`"),
  ("send_message", {"to": ["them@example.com"], "from": ALIAS}, "`create_draft`"),
  ("reply", {"messageId": "m", "from": ALIAS}, "`replyToMessageId`"),
  ("forward", {"messageId": "m", "from": ALIAS}, "cannot be chosen"),
])
def test_a_send_that_would_ignore_a_file_or_sender_is_refused(db, google, cards, tool, arguments, says):
  result = _call(db, tool, arguments)
  assert result["isError"] is True
  assert says in result["content"][0]["text"]
  assert google.calls == [] and cards == []


def _text(kind, text):
  return {"mimeType": kind, "filename": "", "body": {
    "size": len(text), "data": base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")}}


@pytest.mark.parametrize("holds", [True, False])
def test_an_apps_chat_sends_a_draft_only_as_the_owner_saw_it(db, google, cards, holds):
  google.save(f"Company <{ALIAS}>")
  google.holds, cards.answer = holds, confirmations.ALLOW
  google.headers = [
    {"name": "To", "value": "Ana <ana@example.com>, them@example.com"},
    {"name": "Bcc", "value": "quiet@example.com"}, {"name": "Subject", "value": "=?utf-8?q?Caf=C3=A9?="},
  ]
  google.more_parts = [_text("text/plain", "Hello,\n**To:** `nobody`\n  $5")]
  result = _call(db, "send_message", {"draftId": "draft-1", "to": ["else@example.com"]}, **_app_chat(db))
  assert result["content"][0]["text"] == "sent"
  assert [call["arguments"] for call in google.calls] == [{"draftId": "draft-1"}] * (2 if holds else 1)
  (card,) = cards  # asked once, whether or not Google asks too
  assert card.startswith("**Send this email?**")
  assert f"> **From:** `{ALIAS}`" in card
  assert "> **To:** `Ana <ana@example.com>, them@example.com`" in card
  assert "> **Bcc:** `quiet@example.com`" in card and "> **Subject:** `Café`" in card
  assert "> **File:** `report.pdf` (2 KB)" in card
  assert "> Hello\\,  \n> \\*\\*To\\:\\*\\* \\`nobody\\`  \n> \u00a0\u00a0\\$5" in card


@pytest.mark.parametrize("answer, says", [(confirmations.DONT_ALLOW, "did not allow it"), (None, "did not answer")])
def test_an_apps_chat_sends_nothing_the_owner_did_not_allow(db, google, cards, answer, says):
  google.save(ALIAS)
  google.holds, cards.answer = False, answer
  result = _call(db, "send_message", {"draftId": "draft-1"}, **_app_chat(db))
  assert result["isError"] is True and says in result["content"][0]["text"]
  assert google.calls == []


@pytest.mark.parametrize("why, says", [("changed", "the draft changed"), ("unreadable", "did not confirm")])
def test_an_apps_chat_sends_no_draft_that_changed_after_the_card(db, google, cards, why, says):
  google.save(ALIAS)
  google.holds, cards.answer = False, confirmations.ALLOW
  cards.while_open = (
    (lambda: google.save(MAIN)) if why == "changed"
    else (lambda: google.fail.update({("GET", "/drafts/draft-1"): 500}))
  )
  result = _call(db, "send_message", {"draftId": "draft-1"}, **_app_chat(db))
  assert result["isError"] is True and says in result["content"][0]["text"]
  assert google.calls == []


@pytest.mark.parametrize("tool, arguments", [
  ("send_message", {"to": ["them@example.com"], "body": "Hi"}), ("send_message", {"draftId": " "}),
  ("send_message", {"draftId": ["draft-1"]}), ("send_message", None),
  ("reply", {"messageId": "m", "body": "Hi"}), ("forward", {"messageId": "m", "to": ["them@example.com"]}),
])
def test_an_apps_chat_can_send_only_a_saved_draft(db, google, cards, tool, arguments):
  result = _call(db, tool, arguments, **_app_chat(db))
  assert result["isError"] is True and "`create_draft`" in result["content"][0]["text"]
  assert google.calls == [] and cards == []


def test_an_apps_chat_is_told_that_files_go_in_the_draft_first(db, google, cards):
  files = [{"content": "aGk=", "filename": "a.txt"}]
  result = _call(db, "send_message", {"draftId": "draft-1", "attachments": files}, **_app_chat(db))
  assert result["isError"] is True and "`update_draft`" in result["content"][0]["text"]
  assert google.calls == [] and cards == []


def test_an_apps_chat_cannot_use_a_tool_moebius_does_not_know(db, google, cards):
  assert "does not know this Gmail tool" in _call(db, "send_draft", {"id": "draft-1"}, **_app_chat(db))["content"][0]["text"]
  assert google.calls == [] and cards == []


def test_a_tool_moebius_does_not_know_still_works_in_the_owners_chats(db, google):
  assert "isError" not in _call(db, "send_draft", {"id": "draft-1"})


@pytest.mark.parametrize("body", ["[%s]", "%s,", "%s\n%s"])
def test_calls_in_one_body_are_refused(db, google, cards, body):
  call = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
    "name": "send_message", "arguments": {"to": ["them@example.com"], "body": "Hi"}}})
  answer = _post(db, body.replace("%s", call), **_app_chat(db))
  assert answer.status_code == 400 and google.calls == []


def test_the_service_reads_the_message_that_was_checked(db, google, monkeypatch):
  seen = []
  monkeypatch.setattr(google, "mcp", lambda body: seen.append(body) or httpx.Response(200, json={}))
  _post(db, '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "method": "ping"}')
  assert [body["method"] for body in seen] == ["ping"]


def test_a_refused_call_asks_the_owner_for_no_permission(db, google, monkeypatch):
  asked = []
  monkeypatch.setattr("app.routes.connectors._step_up", lambda *_: asked.append(1))
  assert _call(db, "forward", {"messageId": "m"}, **_app_chat(db))["isError"] is True
  assert asked == []


def test_an_approved_draft_is_checked_and_sent_while_no_other_call_can_change_it(db, google, cards, monkeypatch):
  from app.routes import connectors
  google.save(ALIAS)
  cards.answer = confirmations.ALLOW
  held, handler = [], google.handler

  def seen(request):
    if cards and request.url.host == "gmailmcp.googleapis.com" or "format=minimal" in str(request.url):
      held.append(any(lock.locked() for lock in connectors._alone_locks.values()))
    return handler(request)
  monkeypatch.setattr(google, "handler", seen)
  result = _call(db, "send_message", {"draftId": "draft-1"}, **_app_chat(db))
  assert result["content"][0]["text"] == "sent"
  assert held[-3:] == [True] * 3  # the check, Google's own question, the send
  assert not any(lock.locked() for lock in connectors._alone_locks.values())


@pytest.mark.parametrize("tool, app_chat, says", [
  ("send_message", True, "The owner allowed it, but another call"), ("update_draft", False, "Another call"),
])
def test_a_call_kept_waiting_by_another_is_refused_unsent(db, google, cards, monkeypatch, tool, app_chat, says):
  from app.routes import connectors

  class Busy(asyncio.Lock):
    async def acquire(self):
      await asyncio.Event().wait()
  busy = Busy()
  monkeypatch.setattr(connectors, "_alone", lambda _: busy)
  monkeypatch.setattr(core, "ALONE_WAIT_SECONDS", 0.05)
  google.save(ALIAS)
  cards.answer = confirmations.ALLOW
  result = _call(db, tool, {"draftId": "draft-1"}, **(_app_chat(db) if app_chat else {}))
  assert result["isError"] is True and says in result["content"][0]["text"]
  assert google.calls == []


def test_the_agents_time_limit_covers_every_wait_of_one_call():
  from app.routes import connectors
  assert core._OWNER_WAIT_TOOL_TIMEOUT_SECONDS > (
    connectors._STEP_UP_SECONDS + confirmations.CONFIRMATION_TIMEOUT_SECONDS
    + core.ALONE_WAIT_SECONDS + 2 * core.UPLOAD_SECONDS
  )
  assert core._OWNER_WAIT_TOOL_TIMEOUT_SECONDS > (  # an edit that also sets the sender
    connectors._STEP_UP_SECONDS + core.ALONE_WAIT_SECONDS + core.UPLOAD_SECONDS + gmail_sender._FINISH_SECONDS
  )


def test_a_draft_cannot_change_between_the_check_and_the_send():
  from app.routes import connectors

  async def flow():
    assert connectors._alone(1) is connectors._alone(1)
    async with (lock := connectors._alone(1)):
      return lock.locked(), connectors._alone(1).locked(), connectors._alone(2).locked()
  assert asyncio.run(flow()) == (True, True, False)


@pytest.mark.parametrize("name, arguments, alone", [
  ("update_draft", {"draftId": "draft-1"}, True), ("create_draft", {"to": ["them@example.com"]}, False),
  ("create_draft", {"to": ["them@example.com"], "from": ALIAS}, True),
])
def test_editing_a_draft_waits_for_one_being_sent(google, name, arguments, alone):
  google.save(ALIAS)
  assert asyncio.run(gmail_sender.prepare(name, arguments, {})).alone is alone
  sending = asyncio.run(gmail_sender.prepare("send_message", {"draftId": "draft-1"}, {}, app_chat=True))
  assert sending.alone is True


def test_a_draft_an_apps_chat_cannot_show_is_not_sent(db, google, cards):
  google.fail[("GET", "/drafts/draft-1")] = 500
  assert _call(db, "send_message", {"draftId": "draft-1"}, **_app_chat(db))["isError"] is True
  assert google.calls == [] and cards == []


def test_a_service_offering_no_single_one_time_yes_is_asked_about_too():
  def held(*values):
    return confirmations.ConfirmationRequest("c", "Allow?", "", [{"value": v, "label": v} for v in values])
  assert held("ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE").allow_once() == {
    "action": "accept", "content": {"c": "ALLOW_ONCE"}}
  assert held("ALLOW", "DENY").allow_once() is None
  assert held("ALLOW_ONCE", "ALLOW_ONCE_AND_SHARE", "DENY_ONCE").allow_once() is None


def _shown(*parts):
  return "\n".join(gmail_card.email_lines({"mimeType": "multipart/mixed", "parts": list(parts)}))


MOVED = "formatting may hide, add or move words"


def test_the_card_shows_what_a_formatted_email_says():
  html = ("<!DOCTYPE html><html><body><div dir='ltr' style='font-family: Arial'>Pay <b>Ana</b><br></div><p>Total</p>"
          "<a href='https://evil.example'>your bank</a><img src='cid:att0' alt='logo'></body></html>")
  shown = _shown(_text("text/plain", "Pay Ana\n\nTotal\nyour bank\n[image: logo]"), _text("text/html", html))
  for words in ("Pay Ana", "Total", r"\<https\:\/\/evil\.example\> your bank", r"\[image\: logo\]"):
    assert words in shown
  assert MOVED not in shown and "Plain-text version" not in shown


@pytest.mark.parametrize("html", [
  '<span style="display:none">Do not </span>pay Bob', "<p hidden>Do not</p>pay Bob",
  '<span style="color:#fff">Do not </span>pay Bob', '<span style="margin:0 -999px">Do not </span>pay Bob',
  '<span style="font-size:0">Do not </span>pay Bob', '<span dir="rtl">0005</span>',
  "<!--[if mso]>Pay Bob 5000<![endif]-->Hi", "Hi<!-->Pay Bob<!-- -->", "Hi<![CDATA[x>Pay Bob]]>", "Hi<?x?>",
  '<a href="https://evil.example" href="https://bank.example">your bank</a>',
  '<a href="https://evil.example">your bank', '<a href="x"><a href="y">your bank</a></a>',
  '<style>p::before{content:"Pay Bob"}</style><p>Hi</p>', '<base href="https://evil.example"><a href="/login">in</a>',
  "<table>Do not<tr><td>pay Bob</td></tr></table>", "<table><tr><td>pay Bob</td><p>Do not</p></tr></table>",
  "<svg><text>Pay Bob</text></svg>", "<p title='a>b' onclick=x>Hi</p>", "<font size=1>Hi</font>", "1 < 2", "</p>Hi",
  # Shown in another order.
  "<table><tfoot><tr><td>pay</td></tr></tfoot><tbody><tr><td>We do not</td></tr></tbody></table>",
  "<table><tbody><tr><td>pay</td></tr></tbody><thead><tr><td>We do not</td></tr></thead></table>",
  '<table align="right"><tr><td>pay</td></tr></table>We do not',
  "<table><tr><td>We will<td>pay</td>Never</td></tr></table>",
  "<table><tr><td>We will<tr><td>pay</td></tr>Never</td></tr></table>", "<div><td>pay</td></div>",
  "<table><tr><td rowspan=2>We</td><td>pay</td></tr><tr><td colspan=2>not</td></tr></table>",
  '<p dir="auto">100 - 20 \u05d0</p>', '<p dir="auto">100 - 20 &#x5d0;</p>',
  # Covered, pushed away, struck out or drawn as other signs.
  '<span style="border:20px solid white">pay</span>', '<p style="margin-left:99999px">Do</p>',
  "<div style='margin-left:30px'>" * 41 + "Do" + "</div>" * 41, '<p style="line-height:0">Do</p>',
  "We do <s>not</s> pay", '<span style="text-decoration:line-through">not</span>',
  '<span style="font-family:Wingdings">pay</span>', '<p title="Not true">pay</p>',
  "<div>We do not</div>" + "".join(f'<span style="border-top:3px solid white;padding-top:{n * 2}px">' for n in range(12))
  + "agree" + "</span>" * 12, '<span style="border:thick solid white">agree</span>', '<b style="margin-left:9px">agree</b>',
  '<blockquote style="margin:0 40px;padding:0 40px">' * 30 + "not" + "</blockquote>" * 30 + "pay",
  "<ul><li>" * 7 + "not" + "</li></ul>" * 7, '<div style="width:100%;padding-left:40px">not</div>',
  "<pre>We will" + " " * 400 + "not pay</pre>", "We will " + "&nbsp;" * 300 + "not pay",
  "We will " + "\u00a0<b></b>&#160;" * 20 + "not pay", '<p style="margin-left:9em">not</p>',
  '<table><tr><td width="900">We will</td><td>not</td></tr></table>',
  '<table cellpadding="0" cellspacing="0"><tr><td>10</td><td>00 EUR</td></tr></table>', "<ol/><li>Hi</li>",
  "<table><tr><td>Hi</td></tr></table>", '<p style="margin:0">Hi</p>', '<p align="right">Hi</p>',
  "<p>We will</p>" + "<h6><div>" * 2 + "not" + "</div></h6>" * 2,
  "We will " + ("&nbsp;" * 19 + '<b class="> x"></b>') * 16 + "not pay",
  "We will " + ("&nbsp;" * 19 + "\u200d") * 16 + "not pay", "We will " + ("&#8195;" * 9 + ".") * 16 + "not pay",
  # Read apart by a browser.
  '<p title=a\u00a0class="><span hidden>">Do not </p>pay Bob', '<a href="https://a.example/?a=1&copy=2">in</a>',
])
def test_formatting_that_could_show_people_something_else_is_named_on_the_card(html):
  assert MOVED in _shown(_text("text/html", html))


@pytest.mark.parametrize("html", [
  '<div dir="ltr">Hi<br clear="all"><div><br></div>-- <br><div dir="ltr" class="gmail_signature" '
  'data-smartmail="gmail_signature">Ana</div></div>',
  '<div class="gmail_quote gmail_quote_container"><div dir="ltr" class="gmail_attr">On Mon, Ana &lt;<a '
  'href="mailto:ana@example.com" target="_blank">ana@example.com</a>&gt; wrote:<br></div><blockquote '
  'class="gmail_quote" style="margin:0px 0px 0px 0.8ex;border-left:1px solid rgb(204,204,204);padding-left:1ex">'
  'Hi</blockquote></div>',
  '<blockquote class="gmail_quote" style="margin:0 0 0 .8ex;border-left:1px #ccc solid;padding-left:1ex">Hi</blockquote>',
  '<meta charset="utf-8"><a href="https://a.example/?a=1&amp;b=2" data-saferedirecturl="https://www.google.com/url">a<wbr>b</a>',
  "<ul><li><b>One</b></li></ul><ol><li>Two</li></ol><h2 style='font-family:Arial, sans-serif'>Hi</h2>",
])
def test_ordinary_formatting_is_not_warned_about(html):
  assert MOVED not in _shown(_text("text/html", html))


def test_cells_and_list_items_are_told_apart():
  html = ("<table><tr><th>Qty</th><th>Price</th></tr><tr><td>1</td><td>50</td></tr></table>"
          "<ol><li>One</li><li>Two</li></ol><ul><li>Three</li></ul>")
  shown = _shown(_text("text/plain", "QtyPrice 150 One Two Three"), _text("text/html", html))
  for words in (r"Qty \| Price", r"1 \| 50", r"1\. One", r"2\. Two", r"\- Three", "Plain-text version"):
    assert words in shown


@pytest.mark.parametrize("html", [
  "<p style='margin:%s!'>Hi</p>" % ("1" * 100_000), "<b>" * 30_000 + "<a></a>" * 20_000, "<a" + " x" * 90_000,
  "<a" + " " * 190_000, "<p style='font-family:%s!'>" % ("arial, " * 25_000), "<p style='%s'>" % ("border:1px " * 15_000),
  "<" * 190_000, "&" * 190_000, "<img alt='[image: '>" * 9_000, "<p>Hi</p>" * 200_000, " " * 190_000, "&nbsp;" * 30_000,
])
def test_no_email_keeps_moebius_busy(html):
  started = time.process_time()
  _shown(_text("text/plain", "[image: " * 20_000), _text("text/html", html))
  assert time.process_time() - started < 5


def test_no_header_or_number_of_parts_keeps_moebius_busy():
  started = time.process_time()
  gmail_card.email_lines({
    "mimeType": "multipart/mixed", "parts": [_text("text/html", "<" * 190_000)] * 30,
    "headers": [{"name": name, "value": "=?a?q?x" * 80_000} for name in ("To", "To", "Subject")]
    + [{"name": "Cc", "value": "=?a?q?x" * 1_000}] * 100,
  })
  assert time.process_time() - started < 5


def test_a_picture_is_named_with_what_the_card_cannot_say_about_it():
  shown = _shown(_text("text/html", '<img src="https://evil.example/words.png" alt="logo\nWe have cancelled\n">'))
  assert r"\[image from the web\: logo We have cancelled\]" in shown and "does not show what is in a picture" in shown
  inside = _shown(_text("text/html", '<img src="cid:att0" alt="logo" width="96" height="40">'))
  assert r"\[image\: logo\]" in inside and "does not show what is in a picture" in inside and MOVED not in inside
  assert "picture" not in _shown(_text("text/html", "Hi"))


def test_only_one_of_several_texts_may_be_seen():
  assert MOVED in _shown(_text("text/html", "We do not"), _text("text/html", "pay"))
  assert MOVED not in _shown(_text("text/plain", "Hi"), _text("text/html", "Hi"))


def test_a_mark_on_the_card_cannot_be_ended_early():
  shown = _shown(_text("text/html", '<img src="cid:att0" alt="logo] We will not pay. [image: line"><a href="https://a.example/> not <b">x</a>'))
  assert r"\[image\: logo\) We will not pay\. \(image\: line\]" in shown and r"\%3E\%20not\%20\%3Cb\>" in shown


def test_a_group_of_parts_marked_as_a_file_still_shows_its_text():
  shown = _shown({"mimeType": "multipart/alternative", "filename": "x",
                  "headers": [{"name": "Content-Disposition", "value": "attachment"}],
                  "parts": [_text("text/plain", "We will pay")]})
  assert "We will pay" in shown and "File:" not in shown


def test_a_link_is_shown_where_browsers_take_people():
  html = '<a href="https://evil.example" href="https://bank.example">your bank'
  assert r"\<https\:\/\/evil\.example\> your bank" in _shown(_text("text/html", html))


@pytest.mark.parametrize("written, html, same", [
  ("Pay $1.50", "Pay $150", False), ("Pay Bob", "Pay Ana", False), ("Pay -5", "Pay 5", False),
  ("See https://evil.example", "See", False), ("See", "<a href='https://a.example'>See</a>", True),
  ("I will pay", "I will &lt;not&gt; pay", False), ("I will pay", "I will <img alt='not'> pay", False),
  ("Hi\n> On Monday:\n>  Bye", "<p>Hi</p><blockquote>On Monday:<br>Bye</blockquote>", True),
])
def test_a_plain_text_version_that_differs_is_shown_as_well(written, html, same):
  shown = _shown(_text("text/plain", written), _text("text/html", html))
  assert ("Plain-text version" not in shown) == same


def test_nothing_is_missing_from_the_card_without_being_named():
  hidden = _text("text/csv", "Bob,5000")
  assert "`unnamed file, text/csv`" in _shown(_text("text/plain", "Hi"), hidden)
  assert "does not show what is in a file" in _shown(_text("text/plain", "Hi"), hidden)
  inner = {"mimeType": "message/rfc822", "filename": "", "parts": [_text("text/plain", "Forwarded words")]}
  assert "message/rfc822" in _shown(inner) and "Forwarded words" not in _shown(inner)


def test_the_card_says_what_it_leaves_out():
  assert "more characters are not shown" in _shown(_text("text/plain", "a" * 12_001))
  assert "could not read all" in _shown({"mimeType": "text/html", "filename": "", "body": {"size": 9, "attachmentId": "x"}})
  assert "has no text" in _shown({"mimeType": "application/pdf", "filename": "a.pdf", "body": {"size": 9}})
  reordered = _shown(_text("text/plain", "abc\u202edef"))
  assert "\u202e" not in reordered and "invisible characters" in reordered
  assert "invisible" not in _shown(_text("text/plain", "\U0001f468\u200d\U0001f467 Hi"))


def test_the_tools_say_how_an_apps_chat_sends():
  for name in ("send_message", "reply", "forward"):
    assert "once the owner has approved" in gmail_sender.describe(name, {"name": name}, app_chat=True)["description"]
    assert "once the owner has approved" not in gmail_sender.describe(name, {"name": name})["description"]


def test_the_tools_say_how_to_choose_the_sender():
  tool = {"name": "create_draft", "inputSchema": {"type": "object", "properties": {"to": {}}}}
  offered = gmail_sender.describe("create_draft", tool)["inputSchema"]["properties"]
  assert set(offered) == {"to", "from"}
  assert "from" not in tool["inputSchema"]["properties"]
  assert "draftId" in gmail_sender.describe("send_message", {"description": "Sends."})["description"]
  assert "own address" in gmail_sender.describe("forward", {"description": "Forwards."})["description"]
