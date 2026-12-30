"""Provider-neutral admission for messages steered into a live chat turn."""

import logging

from sqlalchemy.orm import object_session

from app.runner_registry import RunnerKind, registry


log = logging.getLogger(__name__)


def _claude_engine(provider: str) -> bool:
  # App providers on the Messages protocol run on the Claude engine too.
  from app.providers import provider_runtime_kind
  return provider_runtime_kind(provider) == "claude_sdk"


def active_model_for_chat(chat_id: str, provider: str) -> str | None:
  """The live steer target's resolved model, not mutable picker settings."""
  kind = RunnerKind.CLAUDE_SDK if _claude_engine(provider) else RunnerKind.CODEX_SDK
  handle = registry.get_handle(chat_id, kind)
  return getattr(handle, "model", None)


def has_live_steerable_turn(chat_id: str, provider: str) -> bool:
  """Whether the current provider handle can accept an in-band message."""
  if _claude_engine(provider):
    handle = registry.get_handle(chat_id, RunnerKind.CLAUDE_SDK)
    if handle is None:
      return False
    from app import claude_sdk_runner

    return isinstance(handle, claude_sdk_runner.ActiveClaudeClient) and handle.is_steerable
  handle = registry.get_handle(chat_id, RunnerKind.CODEX_SDK)
  if handle is None:
    return False
  from app import codex_sdk_runner

  return (
    isinstance(handle, codex_sdk_runner.ActiveCodexTurn)
    and handle.is_steerable
  )


async def steer_into_active_turn(
  provider: str,
  chat_id: str,
  content: str,
  user_msgs: list[dict] | None = None,
  consume_pending_cids: list[str] | None = None,
) -> bool:
  """Admit a durably reserved message without awaiting provider settlement."""
  if _claude_engine(provider):
    from app import claude_sdk_runner

    return await claude_sdk_runner.steer_into_active_turn(
      chat_id, content, user_msgs, consume_pending_cids,
    )
  from app import codex_sdk_runner

  return await codex_sdk_runner.steer_into_active_turn(
    chat_id, content, user_msgs, consume_pending_cids,
  )


async def join_running_turn(chat, row: dict, content: str | None = None) -> bool:
  """Hand the owner's queued answer to the turn that runs now: the agent need
  not end it to learn that, and what it writes next goes below the answer.
  Caller holds the queue lock.

  Like helpers' results (delegations.steer_results_into_running_parent), the
  row stays queued until the runner takes it at its cut; a turn that ends
  first, or takes none, leaves it to start the next one. It never overtakes
  other work already queued, nor joins a turn working on another Goal than the
  one it resumes; a turn outside any Goal takes that Goal on.
  """
  from app import questions
  from app.chat import is_chat_running, is_draining
  from app.continuations import runnable_pending
  from app.goals import goal_context
  from app.owner_input_requests import goal_joined_answers_resume
  from app.run_state import latest_run
  provider = chat.provider or "claude"
  if ([message.get("cid") for message in runnable_pending(chat.pending_messages)] != [row["cid"]]
      or not is_chat_running(chat.id) or is_draining()
      or questions.is_waiting(chat.id) or not has_live_steerable_turn(chat.id, provider)):
    return False
  db = object_session(chat)
  run = latest_run(db, chat.id)
  if run is None or run.status != "running":
    return False
  joins, goal = goal_joined_answers_resume(db, run, row)
  if not joins:
    return False
  text = row["content"] if content is None else content
  if goal is not None:
    text = f"{text}\n\n{goal_context(db, goal)}"
  try:
    return await steer_into_active_turn(provider, chat.id, text, [row], [row["cid"]])
  except Exception:
    log.warning("answer could not join the running turn chat=%s", chat.id, exc_info=True)
    return False
