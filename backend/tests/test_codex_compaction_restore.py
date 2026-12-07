"""Codex restores the open owner requests after compaction through its hook.

The SessionStart(compact) hook is the only in-turn path: the turn trusts it
for its thread, and its call takes the context read fresh at that moment,
once. If the hook is not discovered or its call fails, the next turn's start
carries the list (see OWNER_INPUT_REQUESTS_DESIGN.md, "Keeping the list in
view").
"""

import asyncio
import json
from types import SimpleNamespace

from app import codex_sdk_runner, compaction_context, owner_input_requests as requests
from app.database import SessionLocal
from app.runner_registry import RunnerKind, registry
from tests.test_codex_goal_brief_hook import _metadata
from tests.test_codex_sdk_runner import (
  _FakeBroadcast, _FakeThread, _FakeTurnCompletedNotification, _FakeTurnHandle, _fake_sdk,
)


def _add(chat_id, key, prompt):
  with SessionLocal() as session:
    requests.record_request(session, chat_id=chat_id, run_id=None, goal_id=None,
                         key=key, spec={"prompt": prompt})


def _restored_keys(text):
  body = text.rsplit("<open_owner_requests>", 1)[1].split("</open_owner_requests>", 1)[0]
  return [row["key"] for row in json.loads(body)]


class _Item:
  def __init__(self, item):
    self.item = SimpleNamespace(root=item)


class _Compaction:
  pass


class _CompactingTurn(_FakeTurnHandle):
  """Streams one compaction; Codex then runs the hook before continuing."""

  def __init__(self, run_hook):
    super().__init__(turn_id="turn")
    self._run_hook = run_hook

  async def stream(self):
    yield SimpleNamespace(method="item/completed", payload=_Item(_Compaction()))
    await self._run_hook()
    completed = SimpleNamespace(id="turn", usage=None, error=None)
    yield SimpleNamespace(method="turn/completed",
                          payload=_FakeTurnCompletedNotification(completed))


def test_a_request_added_after_compaction_reaches_the_model_once_through_the_hook(
  chat, monkeypatch,
):
  _add(chat.id, "release-target", "Which environment should the release go to?")
  delivered = []

  async def hook_call():
    # Recorded mid-turn, after the turn-start list: the hook reads it fresh.
    _add(chat.id, "tone", "How formal should the changelog be?")
    # The route's lookup: the live Codex handle for this chat.
    handle = registry.get_handle(chat.id, RunnerKind.CODEX_SDK)
    delivered.append(await handle.context_after_compaction("thread-a"))

  turn = _CompactingTurn(hook_call)
  thread = _FakeThread("thread-a", turn)
  started = {}

  class FakeAsyncCodex:
    def __init__(self, config=None):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def thread_start(self, **kwargs):
      started.update(kwargs)
      return thread

  class Client:
    async def request(self, method, params, response_model):
      return SimpleNamespace(data=[SimpleNamespace(hooks=[
        _metadata(override, key=f"hook-{n}")
        for n, override in enumerate(codex_sdk_runner._codex_platform_hook_overrides())
      ])])

  sdk = {**_fake_sdk(FakeAsyncCodex), "HooksListResponse": object,
         "ContextCompactionThreadItem": _Compaction, "ItemCompletedNotification": _Item}
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)
  monkeypatch.setattr(codex_sdk_runner, "control_client", lambda _: Client())
  refresh = compaction_context.compaction_context_refresh(chat.id, "run", delegated=False)

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="work", session_id=None, base_env={}, cwd="/tmp", chat_id=chat.id,
    bc=_FakeBroadcast(), pending_questions={}, db=None, compaction_refresh=refresh,
  ))

  assert result["error"] is None
  # Every discovered platform hook, the restore hook included, is trusted.
  assert len(started["config"]["hooks.state"]) == len(
    codex_sdk_runner._codex_platform_hook_overrides())
  assert len(delivered) == 1 and _restored_keys(delivered[0]) == ["release-target", "tone"]
  assert turn.steered == []  # The hook is the only in-turn path.
  assert asyncio.run(refresh.take()) == ""  # Nothing is owed twice.
