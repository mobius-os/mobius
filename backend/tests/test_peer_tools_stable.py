"""An owner chat's tool list does not change with which other agents are live.

The tool list opens the provider's cached prompt: a session whose peer tools
came and went between turns reprocessed its whole conversation uncached.
"""
import pytest

from app import chat as chat_mod
from app import chat_queue, claude_sdk_runner, models, schemas
from app.broadcast import create_broadcast, remove_broadcast
from app.chat_writer import StartTurn, create_chat, get_writer
from app.database import SessionLocal
from app.runner_registry import registry
from tests.test_claude_turn_release_gate import _ClaudeProvider


@pytest.mark.asyncio
async def test_owner_chat_keeps_peer_tools_whether_or_not_a_peer_is_live(monkeypatch):
  chat_id = "peer-tools-stable-chat"
  setup = SessionLocal()
  try:
    setup.add(models.Owner(username="owner", hashed_password="unused", provider="claude"))
    setup.add(create_chat(
      id=chat_id, title="stable tools", messages=[], provider="claude",
      session_id="stable-session",
    ))
    setup.commit()
  finally:
    setup.close()

  offered: list[bool] = []

  async def fake_runner(**kwargs):
    offered.append(kwargs["coordination_enabled"])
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
  monkeypatch.setattr(claude_sdk_runner, "_resumable", lambda *_a, **_k: True)

  async def turn(content: str) -> None:
    run_token = f"rt-{chat_id}-{len(offered)}"
    get_writer().submit(StartTurn(
      chat_id=chat_id, run_token=run_token,
      user_msg={"role": "user", "content": content, "ts": 1, "cid": run_token},
      title_source=content, default_provider="claude",
    )).result(timeout=5)
    await chat_mod._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content=content)],
      chat_id=chat_id, session_id="stable-session", provider_id="claude",
      run_token=run_token,
    )

  create_broadcast(chat_id)
  try:
    assert registry.all_alive_chat_ids() - {chat_id} == set()
    await turn("alone")
    registry.mark_starting("a-live-peer")
    try:
      await turn("with a peer")
    finally:
      registry.discard_starting("a-live-peer")
  finally:
    remove_broadcast(chat_id)

  assert offered == [True, True]


def test_a_confined_room_is_offered_only_its_roles_tools():
  assert chat_mod._coordination_tools_enabled(room_role=None) is True
  assert chat_mod._coordination_tools_enabled(room_role=object()) is False
