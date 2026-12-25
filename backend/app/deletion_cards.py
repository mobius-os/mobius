"""The owner's OK before an agent removes many files from a shared project.

An agent's own copy (``agent_workspaces``) holds back a publish that would
remove many files at once and tells the agent to ask with
``request_deletion_confirmation``: an ordinary card listing the files. Saving
it ends the turn, like every owner card; the owner's tap resumes the chat.
The agent then calls ``settle_deletions`` with the card's id. The server, not
the agent, decides: only a tap on that exact saved card counts (typed text
never does), and the answer is carried out at most once (a private marker is
created exclusively first, so a retry, a lost response or a crash never
settles twice). There is no executor that acts by itself on an answer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from app.config import get_settings

if TYPE_CHECKING:
  from app.agent_workspaces import Workspace

QUESTION_ID = "remove-files"
REMOVE_OPTION_ID = "remove"
KEEP_OPTION_ID = "keep"


def deletion_action(paths: list[str], digest: str) -> dict:
  return {"type": "confirm_deletions", "paths": paths, "digest": digest}


def deletion_card_payload(paths: list[str], earlier: int = 0) -> dict:
  """The card for ``paths``; ``earlier`` files this chat's agent already
  removed (each step too few to ask about) count toward the question."""
  shown = "\n".join(paths[:15]) + (f"\n…and {len(paths) - 15} more" if len(paths) > 15 else "")
  intro = (
    f"Your agent has removed {earlier} files from the shared project in this chat, and its changes "
    f"would now remove {len(paths)} more:" if earlier else
    f"Your agent's changes would remove {len(paths)} files from the shared project at once:"
  )
  return {
    # Marks the saved card as this platform card, so its receipt ends the turn.
    "deletion_confirmation": True,
    "questions": [{
      "id": QUESTION_ID,
      "header": "Remove files",
      "question": (
        f"{intro}\n\n"
        f"{shown}\n\nRemoved files stay restorable from the project's history either way."
      ),
      "options": [
        {"id": REMOVE_OPTION_ID, "label": "Remove them",
         "description": "The removal goes through with your agent's next change."},
        {"id": KEEP_OPTION_ID, "label": "Keep them",
         "description": "They stay in the project and come back in your agent's copy."},
      ],
    }],
  }


def _folder() -> Path:
  return Path(get_settings().data_dir) / "deletion-cards"


def _action_file(question_id: str) -> Path:
  return _folder() / f"{question_id}.action.json"


def remember(question_id: str, chat_id: str, action: dict) -> None:
  """Keep the exact action of a saved card, server-only (outside every agent
  room). An identical retry rewrites the same."""
  from app import storage_io
  _folder().mkdir(mode=0o700, parents=True, exist_ok=True)
  storage_io.atomic_write(_action_file(question_id), json.dumps({**action, "chat_id": chat_id}), mode=0o600)


def chosen(card: dict | None, question_id: str, chat_id: str) -> tuple[dict, str] | None:
  """(the card's kept action, the option the owner tapped), or None when the
  card is not a removal card of this chat or was not answered by a tap
  (typed text never counts)."""
  if not isinstance(card, dict) or card.get("question_id") != question_id:
    return None
  try:
    action = json.loads(_action_file(question_id).read_text())
  except (OSError, ValueError):
    return None
  if not isinstance(action, dict) or action.get("chat_id") != chat_id:
    return None
  selected = (card.get("selected_options") or {}).get(QUESTION_ID)
  if not isinstance(selected, list) or len(selected) != 1:
    return None
  return action, selected[0]


def _marker(question_id: str) -> Path:
  return _folder() / f"{question_id}.json"


class AlreadySettled(Exception):
  def __init__(self, record: dict):
    super().__init__("This card was already carried out.")
    self.record = record


def _claim(question_id: str) -> int:
  path = _marker(question_id)
  path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  try:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
  except FileExistsError:
    try:
      record = json.loads(path.read_text() or "{}")
    except (OSError, ValueError):
      record = {}
    raise AlreadySettled(record) from None


async def settle_deletions(question_id: str, workspace: Workspace, action: dict, option: str) -> dict:
  """Carry out the owner's answer to a held-deletions card, once. Remove
  them: the next publish removes exactly those files. Keep them: they come
  back in the agent's workspace."""
  from app import agent_workspaces
  paths = [path for path in action.get("paths") or [] if isinstance(path, str)]

  def settle() -> dict:
    fd = _claim(question_id)
    try:
      if option == REMOVE_OPTION_ID:
        agent_workspaces.confirm_deletions(workspace, paths)
        record = {"state": "confirmed", "count": len(paths),
                  "next": "They are removed with your next change (or at the end of this step)."}
      else:
        record = {"state": "kept", "restored": agent_workspaces.restore_held_deletions(workspace, paths)}
      os.write(fd, json.dumps(record).encode())
    finally:
      os.close(fd)
    return record

  # Under the workspace's lock, so no publish already under way can clear
  # the new confirmation or scan a file while it is being restored.
  from app import settled
  async with workspace.lock:
    record = await settled.run_settled(settle)
  if record["state"] == "confirmed":
    # The owner's settled decision, not an agent's half-done step: it builds.
    await agent_workspaces.step(workspace, take_in=False, builds=True, unheard=True)
  return record
