"""Runner lifecycle registry shared across chat backends."""

from __future__ import annotations

from enum import Enum
import threading
from typing import Protocol, runtime_checkable


class RunnerKind(str, Enum):
  """Concrete runner categories tracked per chat."""

  COMPACTION = "compaction"
  SUBPROCESS = "subprocess"
  CLAUDE_SDK = "claude_sdk"
  CODEX_SDK = "codex_sdk"


@runtime_checkable
class RunnerHandle(Protocol):
  """Protocol implemented by concrete runtime stop handles.

  A handle whose ``stop`` ends its work for good (a helper-host agent that
  can never be resumed once stopped) also offers
  ``async suspend(timeout) -> bool``. A planned restart uses it to end the
  turn and leave that work resumable.
  """

  chat_id: str
  kind: RunnerKind

  async def stop(self, timeout: float = 2.0) -> bool:
    """Stops the underlying runner.

    Implementations re-raise `asyncio.CancelledError`, and otherwise
    log and return False on failure or timeout.
    """

  async def force_stop(self, timeout: float = 5.0) -> bool:
    """Hard-stops only this handle's verified private runtime identity."""


class RunnerRegistry:
  """Single source of truth for per-chat runner state."""

  def __init__(self) -> None:
    self._starting: set[str] = set()
    self._handles: dict[tuple[str, RunnerKind], RunnerHandle] = {}
    self._generation: dict[str, int] = {}
    # The drain gate and a new runner reservation share this lock. A send that
    # passed the route's early drain check must still fail its final reservation
    # once a restart closes admission.
    self._admission_lock = threading.Lock()
    self._admission_closed = False
    # Short-lived maintenance owners use distinct leases. Releasing one lease
    # must never reopen a concurrent restart drain or another maintenance
    # boundary.
    self._admission_leases: set[object] = set()
    # Chats soft-deleted while a run was in flight. `current_generation`
    # returns +inf for these so a run holding any finite pre-delete run_gen
    # computes `we_own_gen=False` and skips finalize onto the dead row — the
    # delete-ABA guard. The FINITE counter is preserved (not popped), so
    # recovery resumes at a generation strictly newer than every pre-delete
    # run. Distinct from `forget`, which is normal turn-end cleanup.
    self._deleted: set[str] = set()

  def mark_starting(self, chat_id: str) -> bool:
    """Reserves a spawn slot for a chat if it is currently idle."""
    with self._admission_lock:
      if (
        self._admission_closed
        or self._admission_leases
        or chat_id in self._starting
      ):
        return False
      if any(cid == chat_id for cid, _ in self._handles):
        return False
      self._starting.add(chat_id)
      return True

  def admission_open(self) -> bool:
    """Whether new runs may start (no restart drain or maintenance owner)."""
    with self._admission_lock:
      return not (self._admission_closed or self._admission_leases)

  def close_admission(self) -> None:
    """Prevent future runner reservations until explicitly reopened."""
    with self._admission_lock:
      self._admission_closed = True

  def acquire_idle_admission_lease(self) -> object | None:
    """Close admission for one owner only when the registry is fully idle."""
    with self._admission_lock:
      if self._admission_closed or self._starting or self._handles:
        return None
      lease = object()
      self._admission_leases.add(lease)
      return lease

  def release_admission_lease(self, lease: object) -> None:
    """Release exactly one maintenance owner's admission closure."""
    with self._admission_lock:
      self._admission_leases.discard(lease)

  def discard_starting(self, chat_id: str) -> None:
    """Clears a chat's starting reservation."""
    with self._admission_lock:
      self._starting.discard(chat_id)

  def register(
    self,
    handle: RunnerHandle,
    *,
    run_generation: int | None = None,
  ) -> bool:
    """Registers or replaces the handle for one `(chat_id, kind)`.

    A runner that awaits between admission and registration passes the
    ``run_generation`` it was admitted for. A Stop or delete in that gap
    already bumped the generation and found no handle to stop, so the stale
    runner is refused here (returns False) and must not send its prompt.
    """
    with self._admission_lock:
      if (
        run_generation is not None
        and self.current_generation(handle.chat_id) != run_generation
      ):
        return False
      self._handles[(handle.chat_id, handle.kind)] = handle
      self._starting.discard(handle.chat_id)
      return True

  def unregister(self, chat_id: str, kind: RunnerKind) -> None:
    """Drops one registered handle, if present."""
    with self._admission_lock:
      self._handles.pop((chat_id, kind), None)

  def is_alive(self, chat_id: str) -> bool:
    """Returns True when the chat is starting or has any handle."""
    if chat_id in self._starting:
      return True
    return any(cid == chat_id for cid, _ in self._handles)

  def get_handle(
    self,
    chat_id: str,
    kind: RunnerKind,
  ) -> RunnerHandle | None:
    """Returns the registered handle for one `(chat_id, kind)`."""
    return self._handles.get((chat_id, kind))

  def get_handles(
    self,
    chat_id: str,
    kind: RunnerKind | None = None,
  ) -> list[RunnerHandle]:
    """Returns all handles for a chat, optionally filtered by kind."""
    return [
      handle
      for (cid, handle_kind), handle in self._handles.items()
      if cid == chat_id and (kind is None or handle_kind == kind)
    ]

  def all_alive_chat_ids(self) -> set[str]:
    """Returns the union of starting and registered chat ids.

    Taken under the admission lock, which every writer of ``_starting`` and
    ``_handles`` holds, so a worker thread can read it safely."""
    with self._admission_lock:
      return set(self._starting) | {cid for cid, _ in self._handles}

  def starting_chat_ids(self) -> set[str]:
    """Returns a snapshot of chat ids reserved in the starting set."""
    return set(self._starting)

  def handles_by_kind(self, kind: RunnerKind) -> list[RunnerHandle]:
    """Returns all registered handles for a runner kind."""
    return [
      handle
      for (_, handle_kind), handle in self._handles.items()
      if handle_kind == kind
    ]

  def bump_generation(self, chat_id: str) -> int:
    """Increments and returns the per-chat generation counter."""
    next_generation = self._generation.get(chat_id, 0) + 1
    self._generation[chat_id] = next_generation
    return next_generation

  def current_generation(self, chat_id: str) -> int | float:
    """Returns the current generation for a chat.

    +inf while the chat is soft-deleted (see `mark_deleted`): no finite
    run_gen a live run holds can equal it, so every such run reads
    `we_own_gen=False` and bows out instead of finalizing onto the dead row.
    """
    if chat_id in self._deleted:
      return float("inf")
    return self._generation.get(chat_id, 0)

  def mark_deleted(self, chat_id: str) -> None:
    """Marks a chat soft-deleted: kills its in-flight run + denies ownership.

    Drops handles + the starting reservation (the run is being torn down) and
    flags the chat deleted so `current_generation` returns +inf. PRESERVES the
    finite generation counter so `recover_generation` can resume strictly
    newer. Unlike `forget`, this is delete-time cleanup, not turn-end.
    """
    self._deleted.add(chat_id)
    with self._admission_lock:
      for kind in RunnerKind:
        self._handles.pop((chat_id, kind), None)
      self._starting.discard(chat_id)

  def recover_generation(self, chat_id: str) -> int:
    """Converges a recovered chat to one finite post-delete generation.

    The first call after ``mark_deleted`` bumps the preserved finite counter so
    no pre-delete run can reclaim the chat. A lost-response retry may call this
    again after the database transaction committed; that retry must not bump a
    live successor out of ownership, so an already-recovered registry is a
    no-op.
    """
    if chat_id not in self._deleted:
      return self._generation.get(chat_id, 0)
    self._deleted.discard(chat_id)
    return self.bump_generation(chat_id)

  def forget(self, chat_id: str) -> None:
    """Drops ALL registry state for a chat (normal turn-end cleanup)."""
    self._generation.pop(chat_id, None)
    self._deleted.discard(chat_id)
    with self._admission_lock:
      for kind in RunnerKind:
        self._handles.pop((chat_id, kind), None)
      self._starting.discard(chat_id)

  def forget_if_current(self, chat_id: str, run_gen: int | None) -> bool:
    """Forgets a chat only while `run_gen` is still the live generation.

    A late terminal cleanup (e.g. the setup-error path) must not reset the
    counter a successor already advanced: a Stop bumps the generation and a
    fresh run claims the starting slot at the new value, so an unconditional
    `forget` here would strand the successor's fresh marker `running`. This
    no-ops (returns False) when a newer run owns the chat. It also no-ops for a
    soft-deleted chat — `mark_deleted` preserves the finite counter on purpose
    and owns that lifecycle, so the raw `_generation` value is compared (not
    `current_generation`, which reports +inf while deleted). `run_gen is None`
    (a legacy/test caller with no generation identity) forgets unconditionally.
    """
    if chat_id in self._deleted:
      return False
    if run_gen is not None and self._generation.get(chat_id, 0) != run_gen:
      return False
    self.forget(chat_id)
    return True

  def reset_for_tests(self) -> None:
    """Clears all registry state between tests."""
    with self._admission_lock:
      self._starting.clear()
      self._handles.clear()
      self._generation.clear()
      self._deleted.clear()
      self._admission_closed = False


registry = RunnerRegistry()
