"""A second Stop while the first is still finishing keeps the stopped reply.

Stop bumps the chat's generation and hands the dying turn its final save by
recording the generation it stopped. A repeated Stop (pressed again, or from a
second device) used to bump again and overwrite that record with a generation
no turn runs as, so the stopped turn treated itself as superseded and skipped
saving its reply.
"""
import asyncio
import json
import os
import pathlib
import time
from datetime import UTC, datetime

import pytest

from app import auth as auth_mod
from app import chat as chat_mod
from app import models
from app.broadcast import create_broadcast
from app.chat_writer import Barrier, create_chat, get_writer
from app.database import SessionLocal
from app.runner_registry import RunnerKind, registry
from app import transcript_rows


class _DrainingHandle:
  """An SDK handle whose provider has not finished stopping yet."""

  def __init__(self, chat_id: str, *, stops: bool):
    self.chat_id = chat_id
    self.kind = RunnerKind.CLAUDE_SDK
    self._stops = stops

  async def stop(self, timeout: float = 2.0) -> bool:
    del timeout
    return self._stops


def _seed(chat_id: str, run_token: str) -> None:
  with SessionLocal() as db:
    if db.query(models.Owner).first() is None:
      db.add(models.Owner(
        username="o", hashed_password=auth_mod.hash_password("x"),
        provider="claude",
      ))
    db.add(create_chat(
      id=chat_id, title="t",
      messages=[{"role": "user", "content": "hi", "ts": 1}],
      pending_messages=[], session_id="sess", provider="claude",
      agent_settings_json={"model": "claude-sonnet-4-6"},
    ))
    db.add(models.ChatRun(
      id=run_token, chat_id=chat_id, status="running", provider="claude",
      started_at=datetime.now(UTC),
    ))
    db.commit()
  creds = (
    pathlib.Path(os.environ["DATA_DIR"]) / "cli-auth" / "claude"
    / ".credentials.json"
  )
  creds.parent.mkdir(parents=True, exist_ok=True)
  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "test-token",
      "expiresAt": int(time.time() * 1000) + 3_600_000,
    },
  }), encoding="utf-8")


@pytest.mark.parametrize("first_stop_settles_handle", [False, True])
def test_repeated_stop_keeps_the_stopped_turns_reply(
  monkeypatch, first_stop_settles_handle,
):
  cid, token = "repeat-stop", "rt-repeat-stop"
  _seed(cid, token)
  gen = registry.bump_generation(cid)
  outcomes = []

  async def fake_runner(*, bc, **kwargs):
    handle = _DrainingHandle(cid, stops=first_stop_settles_handle)
    registry.register(handle)
    bc.publish({"type": "text", "text_item_id": "reply", "content": "partial"})
    outcomes.append((await chat_mod.stop_chat_for(cid)).stopped)
    outcomes.append((await chat_mod.stop_chat_for(cid)).stopped)
    registry.unregister(cid, handle.kind)
    return {"session_id": "sess", "cost_usd": 0.0}

  import app.claude_sdk_runner as csr
  monkeypatch.setattr(csr, "run_claude_sdk_turn", fake_runner)

  create_broadcast(cid)
  asyncio.run(chat_mod.run_chat(
    [chat_mod.schemas.ChatMessage(role="user", content="hi")],
    chat_id=cid, session_id="sess", provider_id="claude",
    run_gen=gen, run_token=token,
  ))
  get_writer().submit(Barrier()).result(timeout=5)

  assert outcomes == [first_stop_settles_handle] * 2
  with SessionLocal() as db:
    chat = db.get(models.Chat, cid)
    history = list(transcript_rows.history(chat))
    run = db.get(models.ChatRun, token)
    assert run.status == "stopped"
  assert history[-1]["role"] == "assistant"
  assert "partial" in json.dumps(history[-1])
  assert cid not in chat_mod._clear_after_terminal_generation



@pytest.mark.parametrize("successor_phase", ["starting", "running", "finishing"])
def test_stop_after_a_newer_turn_claimed_the_chat_fences_that_turn(
  successor_phase,
):
  """The earlier Stop's turn may still be saving when a fresh send claims the
  now-idle chat. A Stop then addresses the newer turn, whether it is still
  starting, running, or already past its provider: it must bump past it, not
  mistake it for a repeated Stop of the earlier turn."""
  cid = "repeat-stop-successor"
  create_broadcast(cid)
  registry.register(_DrainingHandle(cid, stops=True))
  gen = chat_mod.current_run_generation(cid)
  assert asyncio.run(chat_mod.stop_chat_for(cid)).stopped is True
  assert chat_mod._clear_after_terminal_generation[cid] == gen

  successor = _DrainingHandle(cid, stops=False)
  assert registry.mark_starting(cid) is True
  if successor_phase != "starting":
    create_broadcast(cid)
    registry.register(successor)
  if successor_phase == "finishing":
    registry.unregister(cid, successor.kind)
  asyncio.run(chat_mod.stop_chat_for(cid))

  assert chat_mod.current_run_generation(cid) == gen + 2
  if successor_phase == "running":
    assert chat_mod._clear_after_terminal_generation[cid] == gen + 1
  registry.unregister(cid, successor.kind)
  registry.discard_starting(cid)
