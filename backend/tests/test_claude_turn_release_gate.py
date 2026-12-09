"""A chat's next Claude turn waits for its previous process to finish closing.

The runner returns a finished turn before its CLI has exited
(``claude_sdk_runner._release_in_background``); the CLI writes the session
transcript until it exits. The next turn of the same chat resumes that
transcript, so it must not check or open it before the release ends.
"""
import asyncio

import pytest

from app import chat as chat_mod
from app import chat_queue, claude_sdk_runner, models, schemas
from app.broadcast import create_broadcast, remove_broadcast
from app.chat_writer import create_chat
from app.database import SessionLocal
from tests.test_agent_turn_releases_db_connection import _Provider, _start_turn


class _ClaudeProvider(_Provider):
  def measured_run_accounting(self, cost_usd, usage):
    return cost_usd, usage


@pytest.mark.asyncio
async def test_next_turn_of_the_same_chat_resumes_only_after_the_process_exits(monkeypatch):
  chat_id = "release-gate-chat"
  setup = SessionLocal()
  try:
    setup.add(models.Owner(username="owner", hashed_password="unused", provider="claude"))
    setup.add(create_chat(
      id=chat_id, title="release gate", messages=[], provider="claude",
      session_id="flushing-session",
    ))
    setup.commit()
  finally:
    setup.close()

  previous_process_exited = asyncio.Event()
  seen: list[tuple[str, bool]] = []

  async def previous_release():
    await previous_process_exited.wait()

  def resumable(session_id, *_args, **_kwargs):
    seen.append(("resume check", previous_process_exited.is_set()))
    return True

  async def fake_runner(**kwargs):
    seen.append(("runner", previous_process_exited.is_set()))
    return {"session_id": kwargs["session_id"], "cost_usd": 0.0, "error": None}

  async def fake_complete_turn(**kwargs):
    kwargs["db"].close()
    return chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  async def no_metrics(**_kwargs):
    return None

  monkeypatch.setattr(chat_mod, "registered_provider", lambda _id: _ClaudeProvider("Claude Code"))
  monkeypatch.setattr(chat_mod, "_complete_turn", fake_complete_turn)
  monkeypatch.setattr(chat_mod, "_record_run_metrics", no_metrics)
  monkeypatch.setattr(claude_sdk_runner, "run_claude_sdk_turn", fake_runner)
  monkeypatch.setattr(claude_sdk_runner, "_resumable", resumable)

  claude_sdk_runner._release_in_background(
    chat_id, {"flushing-session"}, previous_release(),
  )
  create_broadcast(chat_id)
  try:
    run_token = _start_turn(chat_id, "claude", "next")
    turn = asyncio.create_task(chat_mod._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content="next")],
      chat_id=chat_id, session_id="flushing-session", provider_id="claude",
      run_token=run_token,
    ))
    # Without the gate the turn reaches its resume check and finishes here.
    await asyncio.wait({turn}, timeout=0.5)
    assert not turn.done()
    assert seen == []

    previous_process_exited.set()
    disposition = await asyncio.wait_for(turn, timeout=5)
  finally:
    previous_process_exited.set()
    remove_broadcast(chat_id)

  assert disposition is chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED
  assert seen == [("resume check", True), ("runner", True)]
