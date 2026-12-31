"""An agent sends a file by path; the service receives that file's exact bytes.

The calls go through the real connection broker to a fake Google server, so
what is asserted is what Google would receive.
"""

import asyncio
import base64
import json
import os
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import connection_files, connector_confirmations as confirmations
from app import connectors as core
from app import models
from app.agent_scratch import scratch_for_chat
from app.config import get_settings
from app.generated_files import chat_folder
from app.google_workspace import SERVICES

CHAT = "chat-files"
GMAIL, _CALENDAR, DRIVE = SERVICES
_REAL_ASYNC_CLIENT = httpx.AsyncClient
_PDF = b"%PDF-1.7\n" + bytes(range(256)) * 40

ATTACHMENT_SCHEMA = {
  "type": "object",
  "$defs": {"Attachment": {
    "type": "object", "required": ["content"],
    "properties": {
      "content": {"type": "string", "format": "byte", "description": "Required. The base64-encoded content."},
      "filename": {"type": "string"}, "mimeType": {"type": "string"},
    },
  }},
  "properties": {"attachments": {"type": "array", "items": {"$ref": "#/$defs/Attachment"}}},
}


@pytest.fixture
def google(monkeypatch):
  """Records every call; ``send_message`` is held until the owner answers."""
  calls = []

  def handler(request):
    body = json.loads(request.content)
    calls.append(body)
    params = body["params"]
    result = {"content": [{"type": "text", "text": "done"}]}
    if body["method"] == "tools/list":
      result = {"tools": [{"name": "create_draft", "inputSchema": ATTACHMENT_SCHEMA}]}
    elif params["name"] == "send_message" and "inputResponses" not in params:
      result = {
        "resultType": "input_required", "requestState": "state-1",
        "inputRequests": {"approval_choice": {"params": {
          "message": "**To:** friend@example.com",
          "requestedSchema": {"properties": {"approval_choice": {
            "title": "Allow Möbius to use send_message?", "enum": ["ALLOW_ONCE", "DENY_ONCE"],
            "enumNames": ["Allow once", "Don't allow"],
          }}},
        }}},
      }
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

  monkeypatch.setattr(core, "_safe_endpoint", lambda url: (url, httpx.URL(url).host, httpx.URL(url).host))
  monkeypatch.setattr(core.httpx, "AsyncClient", lambda **kwargs: _REAL_ASYNC_CLIENT(
    transport=httpx.MockTransport(handler), timeout=kwargs.get("timeout"),
  ))
  return calls


@pytest.fixture
def uploads():
  folder = chat_folder(get_settings().data_dir, CHAT) / "uploads"
  folder.mkdir(parents=True, exist_ok=True)
  return folder


def _call(db, service, tool, arguments, *, chat_id=CHAT):
  row = models.Connector(
    slug=service.key, name=service.name, url=service.url,
    auth_header="Authorization", auth_value_encrypted=core.encrypt_secret("Bearer test-key"),
    enabled=True, tools_json=[], status="ok",
  )
  db.add(row)
  db.commit()
  capability = core.mint_broker_capability(row.id, row.capability_id, chat_id=chat_id)
  from app.main import app
  with TestClient(app, client=("127.0.0.1", 43110)) as loopback:
    return loopback.post(
      f"/api/connectors/{row.id}/broker",
      headers={"Authorization": f"Bearer {capability}", "Accept": "application/json"},
      json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
        "name": tool, "arguments": arguments,
      }},
    ).json()["result"]


def test_a_draft_receives_the_files_exact_bytes_name_and_type(db, google, uploads):
  pdf = uploads / "Certificate.pdf"
  pdf.write_bytes(_PDF)
  made = scratch_for_chat(CHAT) / "stored"
  made.write_bytes(b"\x00\xff")
  typed_out = {"content": "aGk=", "filename": "note.txt"}
  _call(db, GMAIL, "create_draft", {"subject": "Hi", "attachments": [
    {"filePath": str(pdf)}, {"filePath": str(made), "filename": "photo.png", "inline": True}, typed_out,
  ]})
  (call,) = google
  first, second, third = call["params"]["arguments"]["attachments"]
  assert base64.b64decode(first["content"]) == _PDF
  assert (first["filename"], first["mimeType"]) == ("Certificate.pdf", "application/pdf")
  assert base64.b64decode(second["content"]) == b"\x00\xff"
  assert (second["filename"], second["mimeType"], second["inline"]) == ("photo.png", "image/png", True)
  assert third == typed_out
  assert "filePath" not in json.dumps(call)
  assert call["params"]["arguments"]["subject"] == "Hi"


@pytest.mark.parametrize("tool, kept", [
  ("create_file", {"disableConversionToGoogleType": True}), ("upload_file_revision", {}),
])
def test_a_drive_upload_receives_the_files_exact_bytes_and_keeps_its_format(db, google, uploads, tool, kept):
  (uploads / "report.pdf").write_bytes(_PDF)
  _call(db, DRIVE, tool, {"title": "Report", "filePath": str(uploads / "report.pdf")})
  arguments = google[0]["params"]["arguments"]
  assert base64.b64decode(arguments.pop("base64Content")) == _PDF
  assert arguments == {"title": "Report", "contentMimeType": "application/pdf", **kept}


@pytest.mark.parametrize("asked, sent", [(False, False), (None, True)])
def test_only_an_explicit_false_lets_drive_convert_the_file(uploads, asked, sent):
  (uploads / "report.docx").write_bytes(b"docx")
  arguments, _ = connection_files.insert_files(
    {"filePath": str(uploads / "report.docx"), "disableConversionToGoogleType": asked},
    DRIVE.files["create_file"], CHAT)
  assert arguments["disableConversionToGoogleType"] is sent


@pytest.mark.parametrize("ends", ["stop", "disconnect", "too slow"])
@pytest.mark.asyncio
async def test_an_upload_under_way_ends_with_its_turn_its_access_or_its_time(monkeypatch, ends):
  from fastapi import HTTPException
  from app import access_signal
  from app.routes import connectors as routes

  running = active = True
  monkeypatch.setattr(routes, "_broker_lineage_active", lambda connector_id, snapshot: active)
  snapshot = routes._BrokerSnapshot(
    url=GMAIL.url, auth_header=None, secret=None, connector_id=7, generation="x" * 64,
    access_revision=access_signal.current_revision(),
  )
  body = os.urandom(3 * routes._UPLOAD_CHUNK_BYTES)
  upload = routes._revocable_broker_upload(routes._in_chunks(body, lambda: running), 7, snapshot)
  assert await anext(upload) == body[:routes._UPLOAD_CHUNK_BYTES]
  if ends == "stop":
    running = False
  elif ends == "disconnect":
    active = False
    access_signal.notify_access_changed()  # what the disconnecting commit does
  else:
    clock = asyncio.get_running_loop()
    now = clock.time()
    monkeypatch.setattr(clock, "time", lambda: now + core.UPLOAD_SECONDS + 1)
  with pytest.raises(HTTPException) as error:
    await anext(upload)
  assert error.value.status_code == {"stop": 409, "disconnect": 401, "too slow": 504}[ends]


def test_stop_during_a_managed_calls_upload_keeps_it_from_the_service(db, google, uploads, monkeypatch):
  (uploads / "large.bin").write_bytes(os.urandom(300 * 1024))
  checks = []
  monkeypatch.setattr(confirmations, "running_turn", lambda chat_id: ("sink", 1))

  def still_running(chat_id, turn):
    checks.append((chat_id, turn))
    return len(checks) < 3

  monkeypatch.setattr(confirmations, "turn_still_running", still_running)
  with pytest.raises(KeyError):  # an HTTP error, not a tool result
    _call(db, GMAIL, "create_draft", {"attachments": [{"filePath": str(uploads / "large.bin")}]})
  assert checks == [(CHAT, ("sink", 1))] * 3
  assert google == []


def test_a_helpers_upload_goes_on_when_the_sibling_its_process_started_for_ends(db, google, uploads, monkeypatch):
  (uploads / "large.bin").write_bytes(os.urandom(300 * 1024))
  monkeypatch.setattr(confirmations, "running_turn", lambda chat_id: ("sink", 1))
  monkeypatch.setattr(confirmations, "turn_still_running", lambda chat_id, turn: False)
  db.add(models.Chat(id="parent", title="Parent"))
  db.add(models.Chat(id=CHAT, title="Helper"))
  db.commit()
  db.add(models.Delegation(
    id="helper", parent_chat_id="parent", parent_root_run_id="root", task_key="task", child_chat_id=CHAT,
    provider="claude", scope="write", cwd="/data", prompt_sha256="0" * 64,
  ))
  db.commit()
  _call(db, GMAIL, "create_draft", {"attachments": [{"filePath": str(uploads / "large.bin")}]})
  assert len(google) == 1


def test_a_large_file_a_service_reads_slowly_is_not_cut_off_by_the_write_timeout(db, uploads, monkeypatch):
  """A real socket: the whole upload outlasts the write timeout, no piece of it does."""
  import socket
  import threading
  import time

  from app.routes import connectors as routes

  size = 6 * 1024 * 1024
  (uploads / "large.bin").write_bytes(os.urandom(size))
  received = {}
  listener = socket.socket()
  listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
  listener.bind(("127.0.0.1", 0))
  listener.listen(1)

  def slow_service():
    peer, _ = listener.accept()
    with peer:
      data = b""
      while b"\r\n\r\n" not in data:
        data += peer.recv(65536)
      head, _, data = data.partition(b"\r\n\r\n")
      received["head"] = head.lower()
      length = int(next(
        line.split(b":")[1] for line in received["head"].split(b"\r\n") if line.startswith(b"content-length")))
      body = bytearray(data)
      started = time.monotonic()
      while len(body) < length:
        body += peer.recv(65536)
        # Hold the whole body to about four seconds.
        time.sleep(max(0.0, started + 4.0 * len(body) / length - time.monotonic()))
      received["body"] = json.loads(body)
      answer = json.dumps({"jsonrpc": "2.0", "id": 7, "result": {"content": []}}).encode()
      peer.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: "
                   + str(len(answer)).encode() + b"\r\n\r\n" + answer)

  threading.Thread(target=slow_service, daemon=True).start()
  port = listener.getsockname()[1]
  monkeypatch.setattr(core, "_safe_endpoint", lambda url: (f"http://127.0.0.1:{port}/mcp", "gmail", "gmail"))
  monkeypatch.setattr(routes, "_BROKER_TIMEOUT", httpx.Timeout(connect=5, read=20, write=1.4, pool=5))
  result = _call(db, GMAIL, "create_draft", {"attachments": [{"filePath": str(uploads / "large.bin")}]})
  listener.close()
  assert result == {"content": []}
  assert b"transfer-encoding" not in received["head"]
  content = received["body"]["params"]["arguments"]["attachments"][0]["content"]
  assert base64.b64decode(content) == (uploads / "large.bin").read_bytes()


def test_the_owner_sees_the_files_and_the_approved_bytes_are_the_ones_sent(db, google, uploads, monkeypatch):
  pdf = uploads / "Certificate.pdf"
  pdf.write_bytes(_PDF)
  asked = []

  async def ask_in_chat(chat_id, question):
    asked.append(question["question"])
    pdf.write_bytes(b"swapped after the owner looked")
    return "Allow once"

  monkeypatch.setattr(confirmations, "_ask_in_chat", ask_in_chat)
  monkeypatch.setattr(confirmations, "running_turn", lambda chat_id: ("sink", 1))
  _call(db, GMAIL, "send_message", {"to": ["friend@example.com"], "attachments": [
    {"filePath": str(pdf), "filename": "Fi\u202ene`\n**To:** nobody.pdf"},
  ]})
  (card,) = asked
  assert "> **File:** `Fine' **To:** nobody.pdf` (10 KB, sent from `Certificate.pdf`)" in card
  assert "> **To:** friend@example.com" in card
  assert len(google) == 2
  sent = google[1]["params"]["arguments"]["attachments"][0]
  assert base64.b64decode(sent["content"]) == _PDF


def _refusals(uploads):
  data = uploads.parents[2]
  other = chat_folder(str(data), "another-chat") / "uploads"
  other.mkdir(parents=True, exist_ok=True)
  (other / "private.txt").write_text("private")
  (data / "secret").write_text("secret")
  for name, target in (("link", data / "secret"), ("folder-link", other)):
    if not (uploads / name).is_symlink():
      os.symlink(target, uploads / name)
  (uploads / "folder").mkdir(exist_ok=True)
  tokens = scratch_for_chat(CHAT) / ".helper-turn-1.env"
  tokens.write_text("export MOBIUS_RUN_TOKEN=x")
  hidden = scratch_for_chat(CHAT) / ".config"
  hidden.mkdir(exist_ok=True)
  (hidden / "key").write_text("key")
  (uploads.parent / "notes.json").write_text("{}")
  return {
    "another chat": other / "private.txt",
    "outside": data / "secret",
    "climbing out": f"{uploads}/../../another-chat/uploads/private.txt",
    "link": uploads / "link",
    "through a linked folder": uploads / "folder-link" / "private.txt",
    "a folder": uploads / "folder",
    "a helper turn's tokens": tokens,
    "in a hidden folder": hidden / "key",
    "the chat's own records": uploads.parent / "notes.json",
    "missing": uploads / "missing.pdf",
    "relative": "uploads/Certificate.pdf",
    "null byte": f"{uploads}/a\x00b",
  }


@pytest.mark.parametrize("case", [
  "another chat", "outside", "climbing out", "link", "through a linked folder",
  "a folder", "missing", "relative", "null byte", "a helper turn's tokens",
  "in a hidden folder", "the chat's own records",
])
def test_a_path_that_is_not_this_chats_own_file_sends_nothing(db, google, uploads, case):
  path = _refusals(uploads)[case]
  result = _call(db, GMAIL, "create_draft", {"attachments": [{"filePath": str(path)}]})
  assert result["isError"] is True
  assert "Nothing was sent" in result["content"][0]["text"]
  assert google == []


def test_a_call_from_no_chat_or_with_both_inputs_sends_nothing(db, google, uploads):
  (uploads / "a.txt").write_text("a")
  by_path = {"filePath": str(uploads / "a.txt")}
  assert _call(db, GMAIL, "create_draft", {"attachments": [by_path]}, chat_id=None)["isError"]
  with pytest.raises(connection_files.FileRefused, match="not both"):
    connection_files.insert_files(
      {"attachments": [{**by_path, "content": "aGk="}]}, GMAIL.files["create_draft"], CHAT)
  with pytest.raises(connection_files.FileRefused, match="inside an entry of attachments"):
    connection_files.insert_files(by_path, GMAIL.files["create_draft"], CHAT)
  assert google == []


@pytest.mark.parametrize("name, kind", [
  ("data.csv", "text/csv"), ("data.csv.gz", "application/octet-stream"), ("stored", "application/octet-stream"),
  ("Terms.DOCX", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
])
def test_a_file_is_labelled_by_its_name_but_never_as_what_is_compressed_inside_it(uploads, name, kind):
  (uploads / name).write_bytes(b"x")
  arguments, _ = connection_files.insert_files(
    {"attachments": [{"filePath": str(uploads / name)}]}, GMAIL.files["create_draft"], CHAT)
  assert arguments["attachments"][0]["mimeType"] == kind


@pytest.mark.parametrize("unused", [None, ""])
def test_an_unused_path_input_is_dropped(unused):
  typed_out = {"content": "aGk=", "filename": "note.txt"}
  arguments, files = connection_files.insert_files(
    {"attachments": [{**typed_out, "filePath": unused}]}, GMAIL.files["create_draft"], CHAT)
  assert arguments == {"attachments": [typed_out]}
  assert files == []


def test_the_size_limit_counts_every_file_in_the_call(uploads):
  (uploads / "six").write_bytes(b"123456")
  one = {"filePath": str(uploads / "six")}
  takes = replace(GMAIL.files["create_draft"], max_bytes=10)
  assert connection_files.insert_files({"attachments": [one]}, takes, CHAT)[1][0].size == 6
  with pytest.raises(connection_files.FileRefused, match="larger"):
    connection_files.insert_files({"attachments": [one, one]}, takes, CHAT)


def test_tools_offer_a_path_beside_the_bytes_and_leave_an_unknown_shape_alone():
  tool = {"name": "create_draft", "inputSchema": ATTACHMENT_SCHEMA}
  described = connection_files.describe(tool, GMAIL.files["create_draft"])
  item = described["inputSchema"]["$defs"]["Attachment"]
  assert "filePath" in item["properties"]
  assert item["required"] == []
  assert item["properties"]["content"]["description"] == "The base64-encoded content."
  assert "filePath" not in json.dumps(tool)  # the service's own definition is not edited

  drive = {"inputSchema": {"properties": {"base64Content": {}}, "required": ["title"]}}
  described = connection_files.describe(drive, DRIVE.files["create_file"])["inputSchema"]
  description = described["properties"]["filePath"]["description"]
  assert "kept in its own format unless you pass `disableConversionToGoogleType: false`" in description
  assert "At most 7.0 MB per call." in description
  assert described["required"] == ["title"]

  for schema in (None, {}, {"properties": {"attachments": {"items": {"$ref": "#/elsewhere"}}}}):
    changed = {"name": "create_draft", "inputSchema": schema}
    assert connection_files.describe(changed, GMAIL.files["create_draft"]) == changed


def test_the_agents_tool_list_offers_the_path():
  from types import SimpleNamespace
  from app import connection_managers
  from app.routes import connectors as routes
  snapshot = SimpleNamespace(url=GMAIL.url, lineage=None, granted_scopes=("https://www.googleapis.com/auth/gmail.compose",))
  views = routes._granted_tool_views(
    [{"name": "create_draft", "inputSchema": ATTACHMENT_SCHEMA}, {"name": "get_draft"}],
    snapshot, connection_managers.manager_for(GMAIL.url),
  )
  assert "filePath" in json.dumps(views[0][0])
  assert "filePath" not in json.dumps(views[1:])
