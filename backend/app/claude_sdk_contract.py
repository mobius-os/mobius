"""Narrow compatibility boundary around Claude SDK private transport state."""

from __future__ import annotations

from typing import Any


def transport_process_pid(client: Any) -> int | None:
  """Return the private CLI child PID when the pinned SDK exposes it."""
  transport = getattr(client, "_transport", None)
  process = getattr(transport, "_process", None)
  pid = getattr(process, "pid", None)
  return pid if isinstance(pid, int) and pid > 1 else None


def client_is_idle(client: Any) -> bool:
  """Whether a connected client's CLI is alive and nothing is left unread.

  A parked warm process (``claude_warm``) is reused only when its CLI process
  is still running, its SDK reader is still reading, and no message arrived
  since the last turn's result: anything unread would otherwise be taken for
  the next turn's output.
  """
  transport = getattr(client, "_transport", None)
  process = getattr(transport, "_process", None)
  query = getattr(client, "_query", None)
  read_task = getattr(query, "_read_task", None)
  receive = getattr(query, "_message_receive", None)
  try:
    return bool(
      process is not None and process.returncode is None
      and query is not None and not query._closed
      and read_task is not None and not read_task.done()
      and receive is not None
      and receive.statistics().current_buffer_used == 0
    )
  except Exception:
    return False
