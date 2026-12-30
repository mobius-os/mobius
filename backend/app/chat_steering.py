"""Provider-neutral admission for messages steered into a live chat turn."""

import logging

from app.runner_registry import RunnerKind, registry


log = logging.getLogger(__name__)


def from_person(rows: list[dict]) -> bool:
  """Whether steered rows are the owner's own act, which the agent reads at once.

  An answer on the requests block is hidden but is theirs, like a message.
  Helpers' results and peer notes wait for the agent's next step.
  """
  return any(not row.get("hidden") or row.get("owner_answers") for row in rows)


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


async def join_running_turn(db, chat) -> frozenset[str]:
  """Hand the owner's waiting answers, and their secrets' outcomes, to the turn
  that runs now: the agent need not end it to learn them, and what it writes
  next goes below them. Returns the cids it has. Caller holds the queue lock.

  Like helpers' results (delegations.steer_results_into_running_parent), a row
  stays queued until the runner takes it at its cut; a turn that ends first
  leaves it to start the next one. Answers lead the queue in the order given
  (`AppendPending.front`), so the first the turn cannot take keeps the later
  ones waiting too. An answer never joins a turn working on another Goal than
  the one it resumes; a turn outside any Goal takes that Goal on.
  """
  from app import chat_authors, questions
  from app.chat import is_chat_running, is_draining
  from app.continuations import runnable_pending
  from app.goals import goal_context
  from app.owner_input_requests import goal_joined_answers_resume
  from app.room_files import steered_into_room
  from app.routes.chats_stream import _input_must_queue, _steer_enabled
  from app.run_state import latest_run
  provider = chat.provider or "claude"
  if (not is_chat_running(chat.id) or is_draining()
      or questions.is_waiting(chat.id) or not has_live_steerable_turn(chat.id, provider)):
    return frozenset()
  run = latest_run(db, chat.id)
  if run is None or run.status != "running" or _input_must_queue(db, chat.id, waits_for_park=False):
    return frozenset()
  joined: set[str] = set()
  taken_on = run.goal_id
  for row in runnable_pending(chat.pending_messages):
    if not row.get("owner_answers"):
      break
    # As for a message: a guest's joins where plain sends do, a shared
    # browser's only the run it started.
    if (chat_authors.is_guest(row) and not _steer_enabled(chat)
        or row.get("_browser_grant_id") not in (None, run.browser_grant_id)):
      break
    joins, goal = goal_joined_answers_resume(db, run, row)
    if not joins or goal is not None and taken_on not in (None, goal.id):
      break
    text = steered_into_room(db, chat.id, [row], chat_authors.for_agent(row))
    if goal is not None:
      text = f"{text}\n\n{goal_context(db, goal)}"
    try:
      # One it already has is accepted again without being sent twice.
      accepted = await steer_into_active_turn(provider, chat.id, text, [dict(row)], [row["cid"]])
    except Exception:
      log.warning("answer could not join the running turn chat=%s", chat.id, exc_info=True)
      accepted = False
    if not accepted:
      break
    joined.add(row["cid"])
    taken_on = goal.id if goal is not None else taken_on
  return frozenset(joined)


async def offer_waiting_answers(chat_id: str) -> None:
  """Offer the running turn the answers that waited until it could take one:
  those given while it was starting, or while it was taking the one before."""
  from app import models
  from app.chat_queue import get_lock
  from app.database import SessionLocal
  try:
    async with get_lock(chat_id):
      with SessionLocal() as db:
        chat = db.get(models.Chat, chat_id)
        if chat is not None and chat.deleted_at is None and chat.pending_messages:
          await join_running_turn(db, chat)
  except Exception:
    # They are still queued, and start the next turn.
    log.warning("waiting answers could not be offered chat=%s", chat_id, exc_info=True)
