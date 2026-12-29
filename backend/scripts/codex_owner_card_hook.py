"""End a turn at its saved card or recorded question before Codex resumes.

A helper's question to its parent (`ask_parent`), the key vault's saved
`request_key` card and the saved shared-project removal card are the
turn-ending results; owner-input requests never end a turn. No transcript is
read here. A bounded receipt supplies only an identity; the run-bound backend validates that this exact turn recorded it. Output remains unchanged, and the ordinary
receipt path still owns receipts not seen by a hook.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import time

# Codex runs the agent's next command once this hook ends, at the latest after
# ``codex_sdk_runner._codex_owner_card_hook_override``'s timeout. The step may
# change the agent's copy only until STEP_UNTIL, and this hook waits a little
# past it for the answer, so a step still running then never meets that command.
STEP_SECS = 10
ANSWER_SECS = 2
STEP_UNTIL = time.monotonic() + STEP_SECS

_BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BACKEND))
sys.path.insert(0, str(_BACKEND / "scripts"))


def _receipts():
  """``app.owner_card_receipts``, loaded by its file. In a project's room
  (``agent_roles.Room``) this script may read ``app`` but not list the folder
  it is in, so ``import app`` finds nothing there."""
  path = _BACKEND / "app" / "owner_card_receipts.py"
  spec = importlib.util.spec_from_file_location("mobius_owner_card_receipts", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


turn_end_receipt_id = _receipts().turn_end_receipt_id


# This hook runs after every Bash and control tool call; import the heavier
# modules only once they are needed.
def _load_turn_identity(thread_id: str) -> None:
  # Only a shared helper host keeps the turn's identity outside its own
  # environment (``app.helper_hosts``); a room is never one.
  if "MOBIUS_THREAD_ENV_LINKS" not in os.environ:
    return
  from codex_goal_brief_hook import _load_turn_identity as load
  load(thread_id)


def _agent_api_call(*args, **kwargs):
  from mobius_control_mcp import _agent_api_call as call
  return call(*args, **kwargs)


def project_changes_context(payload: dict) -> str | None:
  """Which files others changed in this shared project since the agent's
  last step (``agent_workspaces.step_note``), for Codex to add to the
  model's context after this tool call. None when there is nothing to say."""
  if payload.get("hook_event_name") != "PostToolUse" or payload.get("agent_id"):
    return None
  # Only an agent working in its own copy of a shared project has anything
  # to publish (project_agent_access.PROJECT_COPY_ENV).
  if os.environ.get("MOBIUS_PROJECT_COPY") != "1":
    return None
  _load_turn_identity(str(payload.get("session_id") or ""))
  chat_id = os.environ.get("CHAT_ID")
  if not chat_id:
    return None
  answer = _agent_api_call(
    "GET", f"/api/project-agent/{chat_id}/notes?until={STEP_UNTIL!r}",
    timeout=STEP_UNTIL + ANSWER_SECS - time.monotonic(),
  )
  note = answer.get("note") if isinstance(answer, dict) else None
  return note if isinstance(note, str) and note else None


STEP_UNCONFIRMED = (
  "Möbius has not confirmed the step after this command. Your latest changes may not be published yet, and your "
  "copy may not have what others changed. Read a file again before editing it. This is tried again after your next "
  "command."
)


def finish_card_tool(payload: dict) -> None:
  if payload.get("hook_event_name") != "PostToolUse" or payload.get("agent_id"):
    return
  receipt_id = turn_end_receipt_id(payload.get("tool_response"))
  if receipt_id is None:
    return
  # Shared hosts have no run identity: reuse the compaction hook's exact
  # thread-to-turn env binding, never the dispatcher's environment.
  _load_turn_identity(str(payload.get("session_id") or ""))
  chat_id = os.environ.get("CHAT_ID")
  if not chat_id:
    return
  # Awaited inside PostToolUse: unlike a sink-side background interrupt, the
  # tool cannot resume the model while this request is still in flight.
  _agent_api_call("POST", f"/api/chats/{chat_id}/turn-end", {
    "receipt_id": receipt_id,
  })


def main() -> None:
  payload = json.load(sys.stdin)
  try:
    finish_card_tool(payload)
  except Exception as exc:
    # Failure is visible to Codex; the existing completed-receipt interrupt
    # remains available. Never replace the successful card result or claim
    # that an unvalidated receipt stopped a turn.
    print(f"Turn-end hook failed: {exc}", file=sys.stderr)
  try:
    note = project_changes_context(payload)
  except Exception as exc:
    # The step may still be running, or have failed: said, since no note
    # means that it finished with nothing to tell. The tool result stands.
    print(f"Project changes note failed: {exc}", file=sys.stderr)
    note = STEP_UNCONFIRMED
  if note:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": note}}))
  else:
    print("{}")


if __name__ == "__main__":
  main()
