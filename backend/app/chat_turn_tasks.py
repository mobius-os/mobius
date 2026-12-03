"""Own detached chat-turn Tasks until their coroutine settles.

The broadcast and run marker describe a turn, but neither owns its asyncio
Task. A Task suspended on an otherwise unreferenced Future can be collected;
these three fire-and-forget admission paths must retain the actual Task.
"""

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

log = logging.getLogger(__name__)
_live_turn_tasks: set[asyncio.Task[Any]] = set()


def spawn_chat_turn(coro: Coroutine[Any, Any, Any], *, chat_id: str) -> asyncio.Task[Any]:
  """Schedule one admitted turn; retain and observe its Task until completion.

  The coroutine is owned here either way: if scheduling fails it is closed
  before the error propagates, so no caller needs its own cleanup.
  """
  try:
    task = asyncio.create_task(coro)
  except BaseException:
    coro.close()
    raise
  _live_turn_tasks.add(task)

  def finished(done: asyncio.Task[Any]) -> None:
    _live_turn_tasks.discard(done)
    if done.cancelled():
      return
    error = done.exception()  # Retrieve even when no caller awaits the task.
    if error is not None:
      log.error("chat turn failed chat_id=%s", chat_id, exc_info=error)

  task.add_done_callback(finished)
  return task
