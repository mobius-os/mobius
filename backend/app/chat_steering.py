"""Provider-neutral admission for messages steered into a live chat turn."""

from app.runner_registry import RunnerKind, registry


def from_person(rows: list[dict]) -> bool:
  """Whether steered rows are a person's own message, which the agent reads at once.

  Helpers' results and peer notes are hidden, and wait for the agent's next step.
  """
  return any(not row.get("hidden") for row in rows)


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
