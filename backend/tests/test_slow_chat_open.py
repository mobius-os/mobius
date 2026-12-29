"""POST /api/debug/slow-chat-open -> one readable chat-log line.

The server's own slow-request records cannot see a chat opening that was slow
in the browser (code downloading after a rebuild, a busy main thread, a queued
request). The shell reports those openings here so the chat log says where the
wait went.
"""
import logging

import pytest
from test_app_fixtures import create_local_app

from app.routes.debug import SlowChatOpen, describe_slow_chat_open


SLOW_OPEN = {
  "chat_id": "0f6c2b1e-5a4d-4c3b-9e8f-7a6b5c4d3e2f",
  "opened_by": "navigation",
  "shown_ms": 10432,
  "view_started_ms": 9800,
  "from_saved_copy": False,
  "chat_request": {"sent_ms": 9810, "wait_ms": 300, "download_ms": 20, "kb": 190},
  "code_files": 230,
  "code_kb": 6900,
  "code_done_ms": 9700,
  "busy_ms": 1200,
  "page_ready_ms": None,
}


def _owner(owner_token):
  return {"Authorization": f"Bearer {owner_token}"}


def test_slow_chat_open_is_written_to_the_chat_log_with_each_part_of_the_wait(
  client, owner_token, caplog,
):
  with caplog.at_level(logging.WARNING, logger="app.routes.debug"):
    response = client.post(
      "/api/debug/slow-chat-open", json=SLOW_OPEN, headers=_owner(owner_token),
    )
  assert response.status_code == 204, response.text
  lines = [r.getMessage() for r in caplog.records if r.name == "app.routes.debug"]
  assert lines == [
    "Slow chat open: chat_id=0f6c2b1e-5a4d-4c3b-9e8f-7a6b5c4d3e2f shown after"
    " 10432ms, opened by navigation; chat view started at 9800ms; chat request"
    " sent at 9810ms, answered after 300ms, downloaded in 20ms (190 KB); 230"
    " code files downloaded (6900 KB, done at 9700ms); browser busy 1200ms;"
    " shown from server"
  ]


def test_opening_in_an_agents_test_browser_is_labelled_as_not_the_owners(
  client, owner_token, db, caplog,
):
  from app import auth as token_auth
  from app import models

  owner = db.query(models.Owner).one()
  agent = token_auth.create_agent_token(
    "screenshot-chat", owner.username, owner.token_epoch,
  )
  with caplog.at_level(logging.WARNING, logger="app.routes.debug"):
    response = client.post(
      "/api/debug/slow-chat-open", json=SLOW_OPEN,
      headers={"Authorization": f"Bearer {agent}"},
    )
  assert response.status_code == 204, response.text
  (line,) = [r.getMessage() for r in caplog.records if r.name == "app.routes.debug"]
  assert line.startswith(
    "Slow chat open: chat_id=0f6c2b1e-5a4d-4c3b-9e8f-7a6b5c4d3e2f shown after"
    " 10432ms, opened by navigation in agent test browser (chat screenshot-chat);"
  )


def test_one_downloaded_code_file_is_singular():
  line = describe_slow_chat_open(SlowChatOpen(
    chat_id="abc", opened_by="navigation", shown_ms=2500, code_files=1, code_kb=2,
  ))
  assert "; 1 code file downloaded (2 KB);" in line


def test_page_load_opening_without_a_request_or_long_task_timing_says_so():
  line = describe_slow_chat_open(SlowChatOpen(
    chat_id="abc", opened_by="page load", shown_ms=4000, page_ready_ms=3100,
    view_started_ms=3500, from_saved_copy=True, busy_ms=None,
  ))
  assert line == (
    "Slow chat open: chat_id=abc shown after 4000ms, opened by page load;"
    " page ready at 3100ms; chat view started at 3500ms; no chat request;"
    " no code downloaded; browser busy unknown; shown from saved copy"
  )


def test_slow_chat_open_needs_the_owner_not_an_app(client, owner_token):
  assert client.post("/api/debug/slow-chat-open", json=SLOW_OPEN).status_code == 401
  app_id = create_local_app(client, _owner(owner_token), name="timing-app")["id"]
  token = client.post(
    "/api/auth/app-token", json={"app_id": app_id}, headers=_owner(owner_token),
  ).json()["token"]
  response = client.post(
    "/api/debug/slow-chat-open", json=SLOW_OPEN,
    headers={"Authorization": f"Bearer {token}"},
  )
  assert response.status_code in (401, 403), response.text


@pytest.mark.parametrize("change", [
  {"chat_id": "../etc/passwd"},
  {"chat_id": "x\nWARNING forged line"},
  {"opened_by": "anything"},
  {"shown_ms": -1},
])
def test_report_that_could_forge_or_garble_a_log_line_is_refused(client, owner_token, change):
  response = client.post(
    "/api/debug/slow-chat-open", json={**SLOW_OPEN, **change}, headers=_owner(owner_token),
  )
  assert response.status_code == 422, response.text
