"""A Claude turn starts an expired model-catalog refresh when it is admitted.

The runner and the helper host check the selected model's effort support
right before the CLI starts, against a catalog no older than its TTL
(``providers.model_supports_effort``). With an expired catalog that check
waits on a remote model-list request; starting it at admission overlaps it
with the turn's prompt, connector and memory setup.
"""
import asyncio
import time

import pytest

from app import chat as chat_mod
from app import chat_queue, claude_sdk_runner, models, providers, schemas, system_prompts
from app.broadcast import create_broadcast, remove_broadcast
from app.chat_writer import create_chat
from app.database import SessionLocal
from tests.test_agent_turn_releases_db_connection import _Provider, _start_turn


class _ClaudeProvider(_Provider):
  def measured_run_accounting(self, cost_usd, usage):
    return cost_usd, usage


async def _run_claude_turn(monkeypatch, chat_id: str, agent_settings: dict | None):
  setup = SessionLocal()
  try:
    setup.add(models.Owner(username="owner", hashed_password="unused", provider="claude"))
    setup.add(create_chat(
      id=chat_id, title="prefetch", messages=[], provider="claude",
      session_id="existing-session", agent_settings_json=agent_settings,
    ))
    setup.commit()
  finally:
    setup.close()

  monkeypatch.setattr(providers, "_model_registry_cache", {
    "claude": (time.monotonic() - 10_000, [{"id": "claude-opus-5-5"}]),
  })
  monkeypatch.setattr(providers, "_model_refresh_tasks", {})
  seen: list[str] = []
  release = asyncio.Event()

  async def slow_claude_models(_data_dir):
    seen.append("model list requested")
    await release.wait()
    return [{"id": "claude-opus-5-5"}]

  real_prompt_for_chat = system_prompts.prompt_for_chat

  def prompt_for_chat(*args, **kwargs):
    seen.append("system prompt")
    return real_prompt_for_chat(*args, **kwargs)

  async def fake_runner(**kwargs):
    seen.append("runner")
    release.set()
    return {"session_id": kwargs["session_id"], "cost_usd": 0.0, "error": None}

  async def fake_complete_turn(**kwargs):
    kwargs["db"].close()
    return chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  async def no_metrics(**_kwargs):
    return None

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", slow_claude_models)
  monkeypatch.setattr(system_prompts, "prompt_for_chat", prompt_for_chat)
  monkeypatch.setattr(chat_mod, "registered_provider", lambda _id: _ClaudeProvider("Claude Code"))
  monkeypatch.setattr(chat_mod, "_complete_turn", fake_complete_turn)
  monkeypatch.setattr(chat_mod, "_record_run_metrics", no_metrics)
  monkeypatch.setattr(claude_sdk_runner, "run_claude_sdk_turn", fake_runner)
  monkeypatch.setattr(claude_sdk_runner, "_resumable", lambda *_a, **_k: True)

  create_broadcast(chat_id)
  try:
    run_token = _start_turn(chat_id, "claude", "hello")
    disposition = await asyncio.wait_for(chat_mod._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content="hello")],
      chat_id=chat_id, session_id="existing-session", provider_id="claude",
      run_token=run_token,
    ), timeout=10)
    refresh = providers._model_refresh_tasks.get("claude")
    if refresh is not None:
      await asyncio.wait_for(refresh, timeout=1)
  finally:
    release.set()
    remove_broadcast(chat_id)
  assert disposition is chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED
  return seen


@pytest.mark.asyncio
async def test_claude_turn_starts_the_expired_catalog_refresh_before_its_setup(monkeypatch):
  seen = await _run_claude_turn(
    monkeypatch, "prefetch-chat", {"model": "claude-opus-5-5", "effort": "high"},
  )
  assert seen == ["model list requested", "system prompt", "runner"]
  assert [row["id"] for row in providers._model_registry_cache["claude"][1]] == [
    "claude-opus-5-5",
  ]
  assert providers._model_refresh_tasks == {}


@pytest.mark.asyncio
async def test_claude_turn_without_a_model_starts_no_refresh(monkeypatch):
  """The effort check returns at once without a model, so nothing is fetched."""
  seen = await _run_claude_turn(monkeypatch, "prefetch-no-model-chat", None)
  assert seen == ["system prompt", "runner"]
