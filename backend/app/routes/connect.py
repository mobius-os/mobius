"""Pair external machines and dispatch owner-approved commands to them.

A small runner on the target machine dials out to this owner-trusted Möbius
instance and holds an HTTPS event stream open. Each machine authenticates with
a per-host bearer token minted through a one-time pairing code. A
command belongs to the paired host, not to one stream or HTTP caller, so a
reconnect can resume control without repeating work.

Protocol v4 rotates its event stream before common hosting response caps while
keeping command execution alive, and carries literal scripts as structured data.
Wire-incompatible runners are rejected at the transport boundary. Compatible
older releases remain connected and expose an in-place update command.

  POST /api/connect/pair    {code}          -> {host_id, token}   (one-time)
  GET  /api/connect/stream  (host bearer)   -> SSE stream of {exec} commands
  POST /api/connect/state   (host bearer)   -> {request_id, state=started}
  POST /api/connect/output  (host bearer)   -> live output chunks
  POST /api/connect/result  (host bearer)   -> {request_id, stdout, ...}
  POST /api/connect/disconnect (host bearer) -> revoke this runner

Owner/app surface:

  GET    /api/connect/outbound            list people this Möbius joined
  POST   /api/connect/outbound            paste another Connect command
  PATCH  /api/connect/outbound/{id}       turn agent access on or off
  DELETE /api/connect/outbound/{id}       revoke that outbound access here
  POST   /api/connect/hosts               create a host + pairing code
  GET    /api/connect/hosts               list hosts + live status
  PATCH  /api/connect/hosts/{id}          rename a host
  GET    /api/connect/hosts/{id}/pairing  re-show the install command
  POST   /api/connect/hosts/{id}/pairing  replace the code (old link stops)
  DELETE /api/connect/hosts/{id}          remove a host
  POST   /api/connect/hosts/{id}/exec     run a command on that host
  GET    /api/connect/hosts/{id}/commands running + recently finished commands
  GET    /api/connect/hosts/{id}/commands/{request_id}/output
                                             long-poll that command's output
  POST   /api/connect/hosts/{id}/commands/{request_id}/cancel
                                             stop that exact command
  GET    /api/connect/runner              download the runner script

Live sockets and waiting callers are in-process — safe because the backend runs
a single uvicorn worker, the same assumption broadcast.py already relies on.
Active commands are written into the host registry. Full numbered output and
terminal identity have one private per-host ledger. Reconnects and backend
restarts preserve replay and output.

Runners that announce the "parallel" capability run any number of commands at
once, each with its own id, time limit, output, and cancellation. Other
runners stay single-flight: extra work is refused as busy. Nothing ever waits
in a hidden queue. Capabilities, not release numbers, decide this.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import sqlite3
import json
import secrets
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TypeVar

from fastapi import (
  APIRouter,
  Depends,
  HTTPException,
  Request,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from slowapi import Limiter
from sqlalchemy.orm import Session

from app import (
  app_consent, browser_access, connect_outbound, connect_runner, connect_output, models,
)
from app.config import get_settings
from app.database import SessionLocal, get_db
from app.deps import (
  Principal,
  get_connect_manager_before_a_wait,
  get_principal,
  get_owner_or_app_with_connect_manage,
  reject_cross_site,
  require_nondelegated_owner_or_app_control,
)
from app.net_utils import rate_limit_client
from app.settled import run_settled
from app.storage_io import MAX_REQUEST_BODY_BYTES, atomic_write, read_capped_body

log = logging.getLogger(__name__)

router = APIRouter(
  prefix="/api/connect",
  tags=["connect"],
  dependencies=[Depends(reject_cross_site)],
)
_pair_limiter = Limiter(key_func=rate_limit_client)

# A pairing code stays redeemable for a week, since the owner may send the
# command to someone who runs it days later, unless it is used once, replaced
# with a new code, or its host entry is removed first. A paired host's
# credential only reaches the runner endpoints below, so a leaked unused code
# can at worst pair the wrong machine into that visible, removable entry.
_PAIRING_TTL_SECONDS = 7 * 24 * 60 * 60
# SSE heartbeat cadence; also the granularity at which we notice a dropped
# runner connection.
_HEARTBEAT_SECONDS = 15
# Default time limit for a single remote command. Callers may ask for any
# length up to a year: a long command stays visible, streamable, and stoppable
# for its whole life.
_DEFAULT_EXEC_TIMEOUT = 60
_MAX_EXEC_TIMEOUT = 365 * 24 * 60 * 60
# Keep each returned stream bounded so one remote command cannot flood the
# caller's context. Preserve both ends because diagnostics commonly put the
# error at the tail after a large body.
_MAX_EXEC_STREAM = 60_000
_DISCONNECT_ACK_TIMEOUT = 4
_RUNNER_PROTOCOL_VERSION = connect_runner.RUNNER_PROTOCOL_VERSION
_RUNNER_RELEASE = connect_runner.RUNNER_RELEASE
# Railway permits active HTTP responses for 15 minutes. Rotate current-runner
# streams well inside that bound; the host-owned command continues separately.
_STREAM_ROTATION_SECONDS = 10 * 60
_START_ACK_TIMEOUT = 10
_RESULT_GRACE_SECONDS = 15
_RUNNER_CAPABILITIES = frozenset(connect_runner.RUNNER_CAPABILITIES)
# Longest single output long-poll. Stays well inside proxy idle-request cuts.
_MAX_OUTPUT_WAIT_SECONDS = 25
_COMMAND_LABEL_CHARS = 120
_MAX_DESCRIPTION_CHARS = 120


# --------------------------------------------------------------------------- #
# Registry persistence (file-backed JSON under shared storage)
# --------------------------------------------------------------------------- #
def _hosts_dir() -> Path:
  d = Path(get_settings().data_dir) / "shared" / "connect" / "hosts"
  d.mkdir(parents=True, exist_ok=True)
  return d


def _host_path(host_id: str) -> Path:
  # Host ids are minted by _new_id(). Anything else is not a host, and is
  # refused before it can reach the filesystem.
  if not connect_output.HOST_ID_RE.fullmatch(host_id or ""):
    raise HTTPException(status_code=400, detail="Invalid host id.")
  return _hosts_dir() / f"{host_id}.json"


def _load_host(host_id: str) -> dict | None:
  p = _host_path(host_id)
  if not p.exists():
    return None
  try:
    return json.loads(p.read_text("utf-8"))
  except (OSError, ValueError):
    return None


def _save_host(host: dict) -> None:
  p = _host_path(host["id"])
  atomic_write(p, json.dumps(host, indent=2), mode=0o600)


# Held from a record's read to its write, so a save made off the event loop and
# one made on it cannot undo each other.
_host_record_lock = threading.Lock()
# Held while one machine's runner is checked, saved and given its channel: the
# save is awaited, and another runner must not slip in during it.
_stream_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def _update_host(host_id: str, change: Callable[[dict], None]) -> dict | None:
  """Apply ``change`` to one saved host; None when it is no longer paired here."""
  with _host_record_lock:
    host = _load_host(host_id)
    if host is None:
      return None
    change(host)
    _save_host(host)
    return host


def _list_hosts() -> list[dict]:
  out: list[dict] = []
  for p in sorted(_hosts_dir().glob("*.json")):
    # A stray file is not a host; it must not break every host listing.
    if not connect_output.HOST_ID_RE.fullmatch(p.stem):
      continue
    try:
      out.append(json.loads(p.read_text("utf-8")))
    except (OSError, ValueError):
      continue
  return out


def _new_id() -> str:
  return "h_" + secrets.token_hex(8)


# Human-friendly, unambiguous alphabet (no 0/O/1/I), grouped for readability.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _new_code() -> str:
  raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
  return f"{raw[:4]}-{raw[4:]}"


def _normalize_code(raw: str) -> str | None:
  """Return the canonical XXXX-XXXX code, or None if it is not well-formed.

  The result only ever contains characters from `_CODE_ALPHABET` and a single
  hyphen, so it is safe to interpolate into the install shell script below.
  """
  body = (raw or "").strip().upper().replace("-", "")
  if len(body) != 8 or any(ch not in _CODE_ALPHABET for ch in body):
    return None
  return f"{body[:4]}-{body[4:]}"


def _hash(token: str) -> str:
  return sha256(token.encode("utf-8")).hexdigest()


def _now() -> float:
  return time.time()


def _command_fingerprint(
  cmd: str | None,
  cwd: str | None,
  timeout: int,
  *,
  script: str | None = None,
  shell: str | None = None,
) -> str:
  # Plain commands keep their established list shape so a backend restart does
  # not turn a caller retry into a false request-id conflict. Scripts use a
  # tagged shape that cannot collide with a command containing the same text.
  payload_value = (
    [cmd or "", cwd, timeout]
    if script is None
    else {"script": script, "shell": shell, "cwd": cwd, "timeout": timeout}
  )
  payload = json.dumps(
    payload_value, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
  )
  return sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# In-memory live channels (one per connected runner)
# --------------------------------------------------------------------------- #
class _Channel:
  """One replaceable transport for a host-owned command lifecycle."""

  def __init__(self) -> None:
    self.queue: asyncio.Queue[dict] = asyncio.Queue()
    self.control_pending: dict[str, asyncio.Future] = {}
    self.closed = asyncio.Event()

  def close(self) -> None:
    """End this transport; a waiting disconnect learns it went unconfirmed."""
    for fut in self.control_pending.values():
      if not fut.done():
        fut.set_result({
          "exit_code": 1,
          "stderr": (
            "The machine’s connection closed before it confirmed that its "
            "daemon stopped."
          ),
        })
    self.closed.set()


def _command_label(cmd: str | None, script: str | None) -> str | None:
  """A short in-memory description; command text is never persisted."""
  first = None
  multiple = False
  for line in io.StringIO(cmd if cmd is not None else script or ""):
    if not line.strip():
      continue
    if first is None:
      first = line.strip()
    else:
      multiple = True
      break
  if first is None:
    return None
  label = first + (" …" if multiple else "")
  if len(label) > _COMMAND_LABEL_CHARS:
    label = label[:_COMMAND_LABEL_CHARS - 1] + "…"
  return label


class _ActiveCommand:
  """One command owned by a paired host across transport reconnects.

  Everyone waiting on it (the exec caller, a retried caller, output long-polls)
  sleeps on one change notification and then re-reads the command: it
  started, printed output, or finished with `result`.
  """

  def __init__(
    self,
    request_id: str,
    timeout: int,
    *,
    cmd: str | None = None,
    script: str | None = None,
    shell: str | None = None,
    cwd: str | None = None,
    created_at: float | None = None,
    started_at: float | None = None,
    state: str = "dispatching",
    not_after: float | None = None,
    fingerprint: str | None = None,
    browser_grant_id: str | None = None,
    app: str | None = None,
    description: str | None = None,
  ) -> None:
    self.request_id = request_id
    self.timeout = timeout
    self.cmd = cmd
    self.script = script
    self.shell = shell
    self.cwd = cwd
    self.created_at = created_at if created_at is not None else _now()
    self.started_at = started_at
    self.state = state
    self.not_after = not_after
    self.fingerprint = fingerprint or _command_fingerprint(
      cmd, cwd, timeout, script=script, shell=shell,
    )
    # A guest-started command carries its grant so revocation can find and
    # stop it, also after a restart.
    self.browser_grant_id = browser_grant_id
    # The installation id of the app whose service started it (host_allows_app).
    self.app = app
    # The public final result, set once when the command finishes.
    self.result: dict | None = None
    self._changed = asyncio.Event()
    # What the caller said the command is for. Written for the owner to read,
    # so unlike the command's own text it is kept.
    self.description = description
    self.label = description or _command_label(cmd, script)

  def notify(self) -> None:
    self._changed.set()
    self._changed = asyncio.Event()

  async def wait_for_change(self, timeout: float) -> None:
    try:
      await asyncio.wait_for(self._changed.wait(), timeout=max(0.01, timeout))
    except asyncio.TimeoutError:
      pass

  def finish(self, result: dict) -> None:
    if self.result is None:
      self.result = result
    self.notify()

  @classmethod
  def from_record(cls, record: dict) -> _ActiveCommand:
    return cls(
      str(record["id"]),
      max(1, int(record.get("timeout") or _DEFAULT_EXEC_TIMEOUT)),
      cmd=(str(record["cmd"]) if record.get("cmd") is not None else None),
      script=(
        str(record["script"]) if record.get("script") is not None else None
      ),
      shell=(str(record["shell"]) if record.get("shell") is not None else None),
      cwd=record.get("cwd"),
      created_at=float(record.get("created_at") or _now()),
      started_at=(
        float(record["started_at"])
        if record.get("started_at") is not None else None
      ),
      state=str(record.get("state") or "dispatching"),
      not_after=(
        float(record["not_after"])
        if record.get("not_after") is not None else None
      ),
      fingerprint=str(record.get("fingerprint") or ""),
      # Records written before the grant epoch retired also hold
      # browser_grant_epoch/browser_owner_id/browser_owner_token_epoch; unused.
      browser_grant_id=record.get("browser_grant_id"),
      app=record.get("app"),
      description=record.get("description"),
    )

  def record(self) -> dict:
    record = {
      "id": self.request_id,
      "timeout": self.timeout,
      "created_at": self.created_at,
      "started_at": self.started_at,
      "state": self.state,
      "not_after": self.not_after,
      "fingerprint": self.fingerprint,
    }
    if self.browser_grant_id is not None:
      record["browser_grant_id"] = self.browser_grant_id
    if self.app is not None:
      record["app"] = self.app
    if self.description is not None:
      record["description"] = self.description
    # Replay needs the command only during the short pre-start dispatch window.
    # Do not retain command text (which may contain sensitive arguments) for the
    # remainder of a long-running command.
    if self.state == "dispatching":
      if self.script is not None:
        record["script"] = self.script
        record["shell"] = self.shell
      else:
        record["cmd"] = self.cmd
      record["cwd"] = self.cwd
    return record

  def event(self) -> dict:
    event = {
      "type": "exec",
      "request_id": self.request_id,
      "cwd": self.cwd,
      "timeout": self.timeout,
      "not_after": self.not_after,
    }
    if self.script is not None:
      event["script"] = self.script
      event["shell"] = self.shell
    else:
      event["cmd"] = self.cmd
    return event


def _active_public(host_id: str) -> list[dict]:
  return [
    {
      "id": command.request_id,
      "state": command.state,
      "created_at": command.created_at,
      "started_at": command.started_at,
      "timeout": command.timeout,
      "label": command.label,
    }
    for command in sorted(
      _host_commands(host_id).values(), key=lambda item: item.created_at,
    )
  ]


def _ledger_read(operation, *args):
  try:
    return operation(*args)
  except (OSError, sqlite3.Error, ValueError) as exc:
    raise HTTPException(status_code=503, detail="Connect history is unavailable.") from exc


def _host_commands(host_id: str) -> dict[str, _ActiveCommand]:
  """The host's active commands, restored from its record after a restart."""
  commands = _commands.get(host_id)
  if commands is not None:
    return commands
  commands = {}
  host = _load_host(host_id)
  if host is not None:
    for record in host.get("active_commands") or []:
      if (isinstance(record, dict) and record.get("id")
          and _ledger_read(connect_output.finished, host_id, str(record["id"])) is None):
        command = _ActiveCommand.from_record(record)
        commands[command.request_id] = command
  _commands[host_id] = commands
  return commands


def _find_command(host_id: str, request_id: str) -> _ActiveCommand | None:
  return _host_commands(host_id).get(request_id)


def _persist_commands(host_id: str) -> None:
  records = [command.record() for command in _host_commands(host_id).values()]
  _update_host(host_id, lambda host: host.update(active_commands=records))


def _mark_command_started(host_id: str, request_id: str) -> bool:
  command = _find_command(host_id, request_id)
  if command is None:
    return False
  if command.started_at is None:
    command.started_at = _now()
  if command.state != "canceling":
    command.state = "running"
  _persist_commands(host_id)
  command.notify()
  return True


def _finish_command(host_id: str, request_id: str, result: dict) -> bool:
  command = _find_command(host_id, request_id)
  if command is None:
    return False
  public_result = _format_result(request_id, result)
  # The ledger also keeps whose command it was and what it was for; readers take
  # those back out.
  kept = dict(public_result)
  if command.app is not None:
    kept["app"] = command.app
  if command.description is not None:
    kept["description"] = command.description
  finished_at = _now()
  output_seq = result.get("output_seq")
  # The terminal record commits before the registry changes or waiters resolve.
  connect_output.finish(host_id, request_id, command.fingerprint,
                        finished_at, output_seq, kept)
  _host_commands(host_id).pop(request_id, None)
  _persist_commands(host_id)
  command.finish(public_result)
  return True


def _finish_command_as_lost(
  host_id: str,
  request_id: str,
  stderr: str,
) -> bool:
  return _finish_command(host_id, request_id, {
    "stdout": "",
    "stderr": stderr,
    "exit_code": 125,
    "outcome": "lost",
  })


def _app_has_commands(host: dict, install_id: str) -> bool:
  """Whether an app may have unfinished commands on a machine, told without
  the ledger, so one unreadable ledger does not touch unrelated apps."""
  live = _commands.get(host["id"])
  if live is not None:
    return any(command.app == install_id for command in live.values())
  return any(isinstance(record, dict) and record.get("app") == install_id
             for record in host.get("active_commands") or [])


def _cancel_without_ledger(host_id: str, install_id: str) -> list[str]:
  """Save the stop of an app's commands on the machine's record alone, for when
  the ledger that restores them cannot be read. ``_reconcile_runner`` sends it
  again once it can. Returns the commands' ids."""
  canceled: list[str] = []

  def mark(host: dict) -> None:
    for record in host.get("active_commands") or []:
      if isinstance(record, dict) and record.get("id") and record.get("app") == install_id:
        record["state"] = "canceling"
        for text in ("cmd", "script", "shell", "cwd"):  # kept only while dispatching
          record.pop(text, None)
        canceled.append(str(record["id"]))

  try:
    _update_host(host_id, mark)
  except OSError:
    log.exception("Connect could not record the stop of an app's commands on host %s", host_id)
  return canceled


def stop_app_commands(install_id: str | None, host_id: str | None = None) -> None:
  """Ask the owner's machines, or one of them, to stop what an app's service
  still runs there. The owner's answers stay. The access is ending either way,
  so no failure here raises or spares another command. Call it on the event
  loop, which owns live commands."""
  if not install_id:  # the owner's own commands carry no app
    return
  for host in _list_hosts():
    target = host["id"]
    if (host_id is not None and target != host_id) or not _app_has_commands(host, install_id):
      continue
    try:
      commands = [c for c in _host_commands(target).values() if c.app == install_id]
    except Exception:
      log.exception("Connect could not read the commands on host %s", target)
      for request_id in _cancel_without_ledger(target, install_id):
        _send_to_runner(target, {"type": "cancel", "request_id": request_id})
      continue
    for command in commands:
      try:
        _cancel_command(target, command)
      except Exception:
        log.exception(
          "Connect could not record the stop of command %s on host %s",
          command.request_id, target,
        )
        # An unstarted command could not be finished: never send it again.
        command.state = "canceling"
        _cancel_without_ledger(target, install_id)
        _send_to_runner(target, {"type": "cancel", "request_id": command.request_id})


def _disallow_app(host_id: str, install_id: str) -> None:
  def forget(host: dict) -> None:
    host["allowed_apps"] = [entry for entry in host.get("allowed_apps") or []
                            if entry != install_id]

  _update_host(host_id, forget)


def end_app_access(host_id: str, install_id: str) -> None:
  """Stop allowing one app on one machine, and stop what it runs there."""
  # The stop comes first, so a failed save of the answer cannot skip it. Nothing
  # waits in between, so no new command is registered there.
  stop_app_commands(install_id, host_id)
  _disallow_app(host_id, install_id)


def forget_app(install_id: str | None) -> None:
  """End one app's access to every machine: it was deleted or restored, or the
  owner took its access back."""
  # Every machine, not only those that still allow it, so a repeated call
  # finishes a stop that an earlier one could not. First, as in end_app_access.
  stop_app_commands(install_id)
  for host in _list_hosts():
    if install_id in (host.get("allowed_apps") or []):
      _disallow_app(host["id"], install_id)


def _send_to_runner(host_id: str, event: dict) -> None:
  channel = _channels.get(host_id)
  if channel is not None:
    channel.queue.put_nowait(event)


_UNSTARTED_ENDINGS = {
  "canceled": ("command canceled before it started", 130),
  "expired": ("command expired before the runner confirmed it started", 124),
}


def _finish_unstarted(
  host_id: str, command: _ActiveCommand, outcome: str = "canceled",
) -> None:
  stderr, exit_code = _UNSTARTED_ENDINGS[outcome]
  _finish_command(host_id, command.request_id, {
    "stderr": stderr, "exit_code": exit_code, "outcome": outcome,
  })


def _cancel_command(
  host_id: str,
  command: _ActiveCommand,
  unstarted_outcome: str = "canceled",
) -> None:
  """Ask the runner to stop one command.

  A runner confirms a start (POST /state) before it spawns anything, and
  abandons the spawn when that confirmation is refused. A command it has not
  confirmed can therefore never begin later, so it finishes here at once. A
  started command stays `canceling` until the runner reports how it ended.
  """
  if command.started_at is None:
    _finish_unstarted(host_id, command, unstarted_outcome)
  elif command.state != "canceling":
    command.state = "canceling"
    _persist_commands(host_id)
  _send_to_runner(host_id, {"type": "cancel", "request_id": command.request_id})


def browser_grant_pending_commands(grant_id: str) -> list[dict]:
  """Read unfinished attributed commands without sending or requesting a stop."""
  return [
    {"host_id": host["id"], "request_id": command.request_id,
     "state": command.state, "remote_confirmed": False}
    for host in _list_hosts()
    for command in _host_commands(host["id"]).values()
    if command.browser_grant_id == grant_id
  ]


def cancel_browser_grant_commands(grant_id: str) -> list[dict]:
  """Stop only this grant's active commands; return those still unfinished.

  Never a claim that a remote stop succeeded. The canceling state survives
  restart and reconnect; offline commands are not forgotten or replayed.
  """
  if not isinstance(grant_id, str) or not grant_id:
    return []
  pending: list[dict] = []
  for host in _list_hosts():
    host_id = host["id"]
    for command in list(_host_commands(host_id).values()):
      if command.browser_grant_id != grant_id:
        continue
      try:
        _cancel_command(host_id, command)
      except Exception:
        # Revocation already committed. One failed ledger write must not
        # leave the remaining hosts' commands running; report this one as
        # still pending so the owner can retry.
        log.exception(
          "Connect could not record the stop of command %s on host %s",
          command.request_id, host_id,
        )
      if command.result is None:
        pending.append({
          "host_id": host_id,
          "request_id": command.request_id,
          "state": command.state,
          "remote_confirmed": False,
        })
  return pending


_channels: dict[str, _Channel] = {}
_commands: dict[str, dict[str, _ActiveCommand]] = {}
_host_id_by_token_hash: dict[str, str] = {}


def live_activity() -> dict[str, int]:
  """Runner streams held open now, and commands still running on paired machines."""
  return {
    "streams": len(_channels),
    "commands_in_flight": sum(
      command.result is None
      for commands in _commands.values() for command in commands.values()
    ),
  }


def _runner_capabilities(host: dict | None) -> set[str]:
  raw = (host or {}).get("runner_capabilities")
  return set(raw) & _RUNNER_CAPABILITIES if isinstance(raw, list) else set()


def _runs_in_parallel(host: dict | None) -> bool:
  return "parallel" in _runner_capabilities(host)


def _touch(host_id: str) -> None:
  _update_host(host_id, lambda host: host.update(last_seen=_now()))


# --------------------------------------------------------------------------- #
# Host-token auth (runner side) — separate from owner/app JWT auth
# --------------------------------------------------------------------------- #
def _auth_host(request: Request) -> dict:
  header = request.headers.get("authorization", "")
  if not header.lower().startswith("bearer "):
    raise HTTPException(status_code=401, detail="Missing host token.")
  token = header[7:].strip()
  wanted = _hash(token)
  # Live output makes runner requests frequent. Remember which record a token
  # opened, but always re-read and re-compare it so revocation takes effect.
  cached = _host_id_by_token_hash.get(wanted)
  if cached is not None:
    host = _load_host(cached)
    stored = (host or {}).get("token_sha256")
    if stored and secrets.compare_digest(stored, wanted):
      return host
    _host_id_by_token_hash.pop(wanted, None)
  for host in _list_hosts():
    stored = host.get("token_sha256")
    if stored and secrets.compare_digest(stored, wanted):
      _host_id_by_token_hash[wanted] = host["id"]
      return host
  raise HTTPException(status_code=401, detail="Unknown or revoked host token.")


_HostBody = TypeVar("_HostBody", bound=BaseModel)


async def _host_body(request: Request, model: type[_HostBody]) -> _HostBody:
  """A paired computer's report, read only once ``_auth_host`` accepted it.

  Declared as a route parameter, FastAPI would read and parse up to 64 MiB
  for anyone before the route could check the token.
  """
  raw = await read_capped_body(request, MAX_REQUEST_BODY_BYTES)
  try:
    return model.model_validate_json(raw)
  except ValidationError as exc:
    raise RequestValidationError(exc.errors(include_url=False)) from exc


# --------------------------------------------------------------------------- #
# Request bodies
# --------------------------------------------------------------------------- #
class CreateHostBody(BaseModel):
  name: str = Field(default="My machine", max_length=80)

  @field_validator("name")
  @classmethod
  def normalize_name(cls, value: str) -> str:
    return value.strip() or "My machine"


class PairBody(BaseModel):
  code: str = Field(min_length=1, max_length=16)


class ResultBody(BaseModel):
  request_id: str = Field(min_length=1, max_length=64)
  stdout: str = Field(default="", max_length=8 * 1024 * 1024)
  stderr: str = Field(default="", max_length=8 * 1024 * 1024)
  exit_code: int = 0
  outcome: str | None = Field(default=None, max_length=16)
  truncated: bool = False
  output_seq: int | None = Field(default=None, ge=0)
  output_error: str | None = Field(default=None, max_length=1024)


class OutputChunk(BaseModel):
  seq: int = Field(ge=0)
  stream: str = Field(pattern=r"^(stdout|stderr)$")
  text: str = Field(max_length=1024 * 1024)


class OutputBody(BaseModel):
  request_id: str = Field(min_length=1, max_length=64)
  chunks: list[OutputChunk] = Field(max_length=4096)


class ExecBody(BaseModel):
  cmd: str | None = Field(default=None, min_length=1)
  script: str | None = Field(default=None, min_length=1)
  shell: str | None = Field(default=None, min_length=1, max_length=4096)
  cwd: str | None = Field(default=None, max_length=4096)
  # One year is a validity bound, not a working limit: it keeps deadline
  # arithmetic finite on both sides.
  timeout: int = Field(default=_DEFAULT_EXEC_TIMEOUT, ge=1, le=_MAX_EXEC_TIMEOUT)
  request_id: str | None = Field(
    default=None, min_length=16, max_length=64, pattern=r"^[a-f0-9]+$",
  )
  # Return as soon as the machine starts the command; read its output and
  # result from the output endpoint. Otherwise wait for the final result.
  stream: bool = False
  admission_deadline: float | None = None
  # A few plain words for the owner's list in Settings › Devices. Kept with the
  # finished command, whose own text never is.
  description: str | None = Field(default=None, max_length=_MAX_DESCRIPTION_CHARS)

  @field_validator("description")
  @classmethod
  def one_line_description(cls, value: str | None) -> str | None:
    return " ".join((value or "").split()) or None

  @field_validator("admission_deadline")
  @classmethod
  def finite_deadline(cls, value: float | None) -> float | None:
    if value is not None and not math.isfinite(value):
      raise ValueError("admission_deadline must be finite")
    return value

  @model_validator(mode="after")
  def validate_work(self) -> ExecBody:
    if (self.cmd is None) == (self.script is None):
      raise ValueError("Provide exactly one of cmd or script.")
    if self.shell is not None and self.script is None:
      raise ValueError("shell is only valid with script.")
    return self


class CommandStateBody(BaseModel):
  request_id: str = Field(
    min_length=16, max_length=64, pattern=r"^[a-f0-9]+$",
  )
  state: str = Field(min_length=1, max_length=16)


class RenameHostBody(BaseModel):
  name: str = Field(min_length=1, max_length=80)


class CreateOutboundBody(BaseModel):
  label: str = Field(min_length=1, max_length=80)
  command: str = Field(min_length=1, max_length=4096)
  # Also let commands through this connection act as an agent here.
  agent: bool = False

  @field_validator("label")
  @classmethod
  def normalize_label(cls, value: str) -> str:
    label = value.strip()
    if not label:
      raise ValueError("Name who will have access.")
    return label


# --------------------------------------------------------------------------- #
# Owner/app surface
# --------------------------------------------------------------------------- #
@router.get("/outbound")
async def list_outbound_access(
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  # ``agent_access`` tells Connect this platform can grant agent access.
  # Profile files are read under the outbound lock, which pairing also holds;
  # neither the reads nor that wait may block the event loop.
  connections = await asyncio.to_thread(connect_outbound.list_profiles)
  return {"connections": connections, "agent_access": True}


@router.post(
  "/outbound",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def create_outbound_access(
  body: CreateOutboundBody,
  _owner: models.Owner = Depends(get_connect_manager_before_a_wait),
) -> dict:
  try:
    return await connect_outbound.create_profile(
      body.label, body.command, agent=body.agent,
    )
  except connect_outbound.OutboundConnectError as exc:
    raise HTTPException(status_code=400, detail=str(exc)) from exc


class OutboundAgentBody(BaseModel):
  agent: bool


@router.patch(
  "/outbound/{profile_id}",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def set_outbound_agent_access(
  profile_id: str,
  body: OutboundAgentBody,
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  """Turn agent access through one granted connection on or off."""
  try:
    return await connect_outbound.set_agent_access(profile_id, body.agent)
  except LookupError as exc:
    raise HTTPException(status_code=404, detail="No such shared access.") from exc


@router.post(
  "/outbound/{profile_id}/reconnect",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def reconnect_outbound_access(
  profile_id: str,
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  """Restart a granted connection that stopped, with its saved pairing."""
  try:
    return await connect_outbound.reconnect_profile(profile_id)
  except LookupError as exc:
    raise HTTPException(status_code=404, detail="No such shared access.") from exc
  except connect_outbound.OutboundConnectError as exc:
    raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete(
  "/outbound/{profile_id}",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def revoke_outbound_access(
  profile_id: str,
  _owner: models.Owner = Depends(get_connect_manager_before_a_wait),
) -> dict:
  # Access ends here whether or not the other Möbius can be told.
  try:
    notified = await connect_outbound.revoke_profile(profile_id)
  except LookupError as exc:
    raise HTTPException(status_code=404, detail="No such shared access.") from exc
  return {"ok": True, "remote_notified": notified}


def _base_url() -> str:
  return get_settings().frontend_origin.rstrip("/")


def _install_command(base: str, code: str) -> str:
  # One fetch with the code + instance URL baked into the path. No pipe-into-
  # python arguments and no quotes, so nothing gets corrupted when the command
  # is copied and pasted into a terminal. The served script pairs and installs
  # a service that survives reboot (see `install_script`).
  return f"curl -fsSL {base}/api/connect/i/{code} | sh"


def _windows_install_command(base: str, code: str) -> str:
  # PowerShell has no `sh`, and on Windows PowerShell 5.1 `curl` is an alias
  # for Invoke-WebRequest. `irm | iex` works in every supported PowerShell and,
  # like the POSIX form, carries no quotes or arguments of its own.
  return f"irm {base}/api/connect/w/{code} | iex"


def _is_windows_platform(platform: str | None) -> bool:
  # The runner reports `platform.system() platform.release()`, e.g. "Windows 11".
  return bool(platform) and platform.split(" ", 1)[0].casefold() == "windows"


def _disconnect_command(platform: str | None = None) -> str:
  # Like the update command, this runs in the machine's own shell, and
  # PowerShell has neither `python3` nor `~` expansion inside arguments.
  if _is_windows_platform(platform):
    return (
      "& { $r = Join-Path $HOME '.mobius-connect\\runner.py'; "
      "if (Get-Command py -ErrorAction SilentlyContinue) { & py -3 $r --uninstall } "
      "else { & python $r --uninstall } }"
    )
  return "python3 ~/.mobius-connect/runner.py --uninstall"


def _update_command(base: str, platform: str | None = None) -> str:
  # The target can be paired with several Möbius instances. Pin both the
  # download and the install source to the instance whose Connect UI generated
  # this command; otherwise the runner's saved first connection may silently
  # supply a different (older) release. The command runs in the machine's own
  # shell, so a Windows machine gets the PowerShell form.
  if _is_windows_platform(platform):
    # The Connect app runs this through the runner's plain command path,
    # which is cmd.exe on Windows, while the owner may paste it into
    # PowerShell. This one form reads the same in both: nothing in the
    # double-quoted argument is special to either shell.
    url = _powershell_literal(f"{base}/api/connect/windows-update")
    return f"powershell -NoProfile -NonInteractive -Command \"irm '{url}' | iex\""
  return (
    f'curl -fsSL "{base}/api/connect/runner" '
    f'| python3 - --url "{base}" --install'
  )


def _reported_runner_release(value: object) -> int | None:
  try:
    release = int(str(value))
  except (TypeError, ValueError):
    return None
  return release if release >= 0 else None


def _public_host(host: dict) -> dict:
  """Registry view safe to hand to the owner/app (no token hash)."""
  ch = _channels.get(host["id"])
  active = _active_public(host["id"])
  runner_protocol = host.get("runner_protocol")
  runner_release = _reported_runner_release(host.get("runner_release"))
  paired = bool(host.get("token_sha256"))
  managed_by_mobius = host.get("runner_managed") == "mobius"
  runner_update_available = bool(
    paired and (
      int(runner_protocol or 0) != _RUNNER_PROTOCOL_VERSION
      or runner_release is None
      or runner_release < _RUNNER_RELEASE
      or not _RUNNER_CAPABILITIES <= _runner_capabilities(host)
    )
  )
  return {
    "id": host["id"],
    "name": host.get("name") or "Machine",
    "paired": paired,
    "online": ch is not None,
    "busy": bool(active),
    "active_commands": active,
    # Older Connect app releases read one command; they can still stop it.
    "active_command": active[0] if active else None,
    "recent_commands": _ledger_read(connect_output.recent, host["id"]),
    "parallel_commands": _runs_in_parallel(host),
    "runner_protocol": runner_protocol,
    "runner_release": runner_release,
    "runner_update_available": runner_update_available,
    "update_command": (
      _update_command(_base_url(), host.get("platform"))
      if runner_update_available and not managed_by_mobius else None
    ),
    "runner_managed": host.get("runner_managed"),
    "last_seen": host.get("last_seen"),
    "created_at": host.get("created_at"),
    "platform": host.get("platform"),
    "disconnect_command": _disconnect_command(host.get("platform")),
  }


def _forget_host(host_id: str) -> None:
  ch = _channels.pop(host_id, None)
  if ch is not None:
    ch.close()
  # Every waiter still gets an answer; the host's history goes with it.
  for command in (_commands.pop(host_id, None) or {}).values():
    command.finish(_format_result(command.request_id, {
      "stderr": "the machine was removed from Connect",
      "exit_code": 125,
      "outcome": "lost",
    }))
  with _host_record_lock:
    _host_path(host_id).unlink(missing_ok=True)
  connect_output.delete_host(host_id)


async def _ask_runner_to_disconnect(ch: _Channel) -> str:
  request_id = secrets.token_hex(8)
  loop = asyncio.get_running_loop()
  fut: asyncio.Future = loop.create_future()
  ch.control_pending[request_id] = fut
  await ch.queue.put({"type": "disconnect", "request_id": request_id})
  try:
    result = await asyncio.wait_for(
      asyncio.shield(fut), timeout=_DISCONNECT_ACK_TIMEOUT,
    )
  except asyncio.TimeoutError:
    raise HTTPException(
      status_code=504,
      detail=(
        "The machine did not confirm that its daemon stopped. "
        "The saved connection was kept."
      ),
    )
  finally:
    ch.control_pending.pop(request_id, None)
    if not fut.done():
      fut.cancel()
  if int(result.get("exit_code", 1)) != 0:
    raise HTTPException(
      status_code=502,
      detail=result.get("stderr") or "The machine could not stop its daemon.",
    )
  return "acknowledged"


async def _await_command_result(
  host_id: str,
  command: _ActiveCommand,
) -> dict:
  begins_at = command.started_at or command.created_at
  deadline = begins_at + command.timeout + _RESULT_GRACE_SECONDS
  while command.result is None:
    if _now() >= deadline:
      # A command that never confirmed its start expired; nobody canceled it.
      _cancel_command(host_id, command, unstarted_outcome="expired")
      raise HTTPException(
        status_code=504,
        detail="The command timed out and Connect asked the machine to stop it.",
      )
    await command.wait_for_change(deadline - _now())
  return command.result


def _pairing_deadline(host: dict) -> float:
  """When the host's code lapses. A code saved without a time limit counts from
  its host entry, so one that was forgotten lapses too."""
  return float(
    host.get("pairing_expires_at") or (host.get("created_at") or 0) + _PAIRING_TTL_SECONDS
  )


def _pairing_code(host: dict) -> str | None:
  """The host's redeemable code, if any."""
  code = host.get("pairing_code")
  return code if code and _now() < _pairing_deadline(host) else None


def _issue_pairing(host: dict, *, replace: bool = False) -> dict:
  """Show an unpaired host's one-time install command.

  The existing code and its deadline are kept so re-opening the command never
  breaks a link the owner already sent; `replace` mints a new code and the old
  link stops working. A lapsed code is replaced the same way.
  """
  with _host_record_lock:
    # The caller's copy may predate a save made in a worker thread. A new
    # machine has no saved record yet.
    host = _load_host(host["id"]) or host
    code = None if replace else _pairing_code(host)
    if code is None:
      code = host["pairing_code"] = _new_code()
      host["pairing_expires_at"] = _now() + _PAIRING_TTL_SECONDS
      _save_host(host)
  return {
    "id": host["id"],
    "name": host["name"],
    "pairing_code": code,
    "expires_at": _pairing_deadline(host),
    "install_command": _install_command(_base_url(), code),
    "windows_install_command": _windows_install_command(_base_url(), code),
  }


@router.post(
  "/hosts",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def create_host(
  body: CreateHostBody,
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  host = {
    "id": _new_id(),
    "name": body.name,
    "created_at": _now(),
    "token_sha256": None,
    "paired_at": None,
    "last_seen": None,
    "platform": None,
    "runner_protocol": None,
    "runner_release": None,
    "active_commands": [],
  }
  return _issue_pairing(host)


@router.get("/hosts")
async def list_hosts(
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  return {"hosts": [_public_host(h) for h in _list_hosts()]}


@router.patch(
  "/hosts/{host_id}",
  # A name is how agents pick a machine, so renaming is an owner control too.
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def rename_host(
  host_id: str,
  body: RenameHostBody,
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  """Rename a paired machine without requiring it to be online."""
  if _load_host(host_id) is None:
    raise HTTPException(status_code=404, detail="No such host.")
  name = body.name.strip()
  if not name:
    raise HTTPException(status_code=400, detail="A machine name can’t be empty.")
  host = await run_settled(
    _update_host, host_id, lambda saved: saved.update(name=name),
  )
  if host is None:
    raise HTTPException(status_code=404, detail="No such host.")
  return _public_host(host)


@router.get(
  "/hosts/{host_id}/pairing",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def host_pairing(
  host_id: str,
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  """Re-show an unpaired host's install command; a link already sent keeps
  working, so the owner never has to remove + re-add just to copy it."""
  return _issue_pairing(_unpaired_host(host_id))


@router.post(
  "/hosts/{host_id}/pairing",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def replace_host_pairing(
  host_id: str,
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  """Replace an unpaired host's code; the previously shared link stops working."""
  return _issue_pairing(_unpaired_host(host_id), replace=True)


def _unpaired_host(host_id: str) -> dict:
  host = _load_host(host_id)
  if host is None:
    raise HTTPException(status_code=404, detail="No such host.")
  if host.get("token_sha256"):
    raise HTTPException(status_code=409, detail="This machine is already paired.")
  return host


@router.delete(
  "/hosts/{host_id}",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def delete_host(
  host_id: str,
  force: bool = False,
  _owner: models.Owner = Depends(get_connect_manager_before_a_wait),
) -> dict:
  host = _load_host(host_id)
  if host is None:
    raise HTTPException(status_code=404, detail="No such host.")
  ch = _channels.get(host_id)
  daemon = "not-installed"
  if host.get("token_sha256"):
    if ch is None:
      if not force:
        raise HTTPException(
          status_code=409,
          detail=(
            "This machine is offline, so Möbius cannot stop its daemon. "
            f"Run `{_disconnect_command(host.get('platform'))}` on it, then "
            "remove the connection."
          ),
        )
      daemon = "offline-manual"
    else:
      daemon = await _ask_runner_to_disconnect(ch)
  _forget_host(host_id)
  return {"ok": True, "daemon": daemon}


def _connect_error(status: int, detail: str, code: str) -> JSONResponse:
  return JSONResponse(status_code=status, content={"detail": detail, "code": code})


def app_declares_devices(app: models.App) -> bool:
  contract = app.capability_contract if isinstance(app.capability_contract, dict) else {}
  data = contract.get("data")
  return isinstance(data, dict) and data.get("use_devices") is True


def host_allows_app(host: dict, install_id: str | None) -> bool:
  """Whether the owner allowed this installation of an app on this machine."""
  return bool(install_id) and install_id in (host.get("allowed_apps") or [])


@dataclass(frozen=True)
class CommandSender:
  """Who sends a command: ``app`` is the installation id of an app using a
  machine the owner allowed it, or None for whoever manages every machine."""
  app: str | None = None
  app_name: str | None = None
  browser_grant_id: str | None = None

  def describe(self, description: str | None) -> str | None:
    """What the owner reads for a command; one an app started names the app."""
    return ": ".join(part for part in (self.app_name, description) if part) or None

  def owns(self, app: str | None) -> bool:
    """An app reaches only the commands it started itself."""
    return self.app is None or self.app == app


def get_command_sender(
  host_id: str,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> CommandSender:
  """The owner, an app that manages paired machines, or an app's own service on
  a machine the owner allowed for that app (``routes/app_devices``).

  The last is the reviewed service only, never the app's frame, and never when
  a shared-browser guest or a delegated helper invoked it: the owner allowed
  the app for their own use. The owner's agents and the app's own agent may
  invoke it, and get only what the service's routes offer. The app row and the
  machine's record are read on every request, so an update that drops the
  permission, or a withdrawal, takes effect at once. The session is closed
  first: the routes wait on
  another machine and hold no database connection meanwhile."""
  app = db.get(models.App, principal.app_id) if principal.app_id is not None else None
  if app is None or app.connect_manage or not app_declares_devices(app):
    get_owner_or_app_with_connect_manage(principal, db)
    db.close()
    return CommandSender(browser_grant_id=principal.browser_grant_id)
  if not principal.app_is_service or principal.browser is not None or principal.delegation_id:
    raise HTTPException(
      status_code=403,
      detail="Only the app's own service, used by the installation owner, can use a device.",
    )
  host = _load_host(host_id)
  if host is None or not host_allows_app(host, app.install_id):
    raise HTTPException(status_code=403, detail={
      "code": "device_not_allowed",
      "message": f"Allow {app.name} to use this device first.",
    })
  sender = CommandSender(app=app.install_id, app_name=app.name)
  db.close()
  return sender


def _started_response(command: _ActiveCommand) -> dict:
  return {"request_id": command.request_id, "state": command.state}


def _command_grant_active(command: _ActiveCommand) -> bool:
  """Recheck durable guest authority before a recovered exec can be replayed."""
  if command.browser_grant_id is None:
    return True
  with SessionLocal() as db:
    return browser_access.is_live(
      db, browser_access.BrowserLineage(command.browser_grant_id),
      db.query(models.Owner.id).scalar(),
    )


def _app_may_command(host: dict, install_id: str) -> bool:
  """Reread, as a command is registered, all that lets an app's service send it."""
  if not host_allows_app(host, install_id):
    return False
  with SessionLocal() as db:
    app = db.query(models.App).filter(
      models.App.install_id == install_id, models.App.deleted_at.is_(None),
    ).first()
    return app is not None and app_declares_devices(app) and not app_consent.dormant(app)


@router.post("/hosts/{host_id}/exec")
async def exec_on_host(
  host_id: str,
  body: ExecBody,
  sender: CommandSender = Depends(get_command_sender),
) -> dict:
  host = _load_host(host_id)
  if host is None:
    raise HTTPException(status_code=404, detail="No such host.")
  # Ending an app's access saves the change and stops its commands with no wait
  # in between or, if it waits, saves first. That runs on this event loop too, and
  # nothing below waits before the command is registered.
  # So the change either refuses the command here or stops it.
  if sender.app is not None and not _app_may_command(host, sender.app):
    raise HTTPException(status_code=403, detail={
      "code": "device_not_allowed", "message": "This device is no longer allowed.",
    })
  ch = _channels.get(host_id)
  request_id = body.request_id or secrets.token_hex(8)
  fingerprint = _command_fingerprint(
    body.cmd,
    body.cwd,
    body.timeout,
    script=body.script,
    shell=body.shell,
  )
  finished = _ledger_read(connect_output.finished, host_id, request_id)
  if finished is not None:
    if finished["fingerprint"] != fingerprint or not sender.owns(finished["result"].pop("app", None)):
      raise HTTPException(
        status_code=409,
        detail="That request id already belongs to a different command.",
      )
    if body.stream:
      return {"request_id": request_id, "state": "finished"}
    return finished["result"]

  commands = _host_commands(host_id)
  command = commands.get(request_id)
  if command is not None:
    if command.fingerprint != fingerprint or not sender.owns(command.app):
      raise HTTPException(
        status_code=409,
        detail="That request id already belongs to a different command.",
      )
    # A caller can safely retry after losing its own HTTP connection. It joins
    # the one host-owned command instead of dispatching the same work twice.
    if body.stream:
      return _started_response(command)
    return await _await_command_result(host_id, command)
  if body.admission_deadline is not None and _now() >= body.admission_deadline:
    return _connect_error(504, "Command admission expired.", "command_expired")
  if commands and not _runs_in_parallel(host):
    return _connect_error(
      409,
      f"{host.get('name') or 'That machine'} is busy with another command, "
      "and its Connect runner runs one command at a time. Wait for it to "
      "finish, stop it in Settings › Devices, or update the runner to run commands "
      "in parallel.",
      "host_busy",
    )
  if ch is None:
    if host.get("token_sha256") and host.get("runner_protocol") not in (
      None, _RUNNER_PROTOCOL_VERSION,
    ):
      return _connect_error(
        409, "This machine’s Connect runner must be updated before it can run commands.",
        "runner_update_required",
      )
    return _connect_error(
      409, f"{host.get('name') or 'That machine'} is offline right now.",
      "host_offline",
    )
  if (body.cmd is not None and len(body.cmd.encode("utf-8")) > 32_000
      and "command_file" not in _runner_capabilities(host)):
    return _connect_error(
      409, "Update this machine’s Connect runner to run large inline commands, "
      "or use literal script mode.", "runner_update_required",
    )
  timeout = body.timeout
  not_after = _now() + _START_ACK_TIMEOUT
  command = _ActiveCommand(
    request_id,
    timeout,
    cmd=body.cmd,
    script=body.script,
    shell=body.shell,
    cwd=body.cwd,
    not_after=not_after,
    fingerprint=fingerprint,
    browser_grant_id=sender.browser_grant_id,
    app=sender.app,
    description=sender.describe(body.description),
  )
  commands[request_id] = command
  _persist_commands(host_id)
  ch.queue.put_nowait(command.event())
  # HTTP caller lifetime and command lifetime are deliberately independent.
  # `mach` sends an explicit cancel request on Ctrl-C; an edge timeout or
  # backend shutdown must not silently kill remote work.
  while command.started_at is None and command.result is None:
    if _now() >= not_after:
      _cancel_command(host_id, command, unstarted_outcome="expired")
      return _connect_error(
        504, "The machine did not start the command before it expired.",
        "command_expired",
      )
    await command.wait_for_change(not_after - _now())
  if command.result is not None:
    # It ended before it started: canceled, or its machine was removed.
    if body.stream:
      return {"request_id": request_id, "state": "finished"}
    return command.result
  # Execution time belongs to the runner and begins only after its start ack.
  if body.stream:
    return _started_response(command)
  return await _await_command_result(host_id, command)


@router.get("/hosts/{host_id}/commands")
async def list_host_commands(
  host_id: str,
  _owner: models.Owner = Depends(get_owner_or_app_with_connect_manage),
) -> dict:
  host = _load_host(host_id)
  if host is None:
    raise HTTPException(status_code=404, detail="No such host.")
  return {
    "running": _active_public(host_id),
    "recent": _ledger_read(connect_output.recent, host_id),
  }


@router.get("/hosts/{host_id}/commands/{request_id}/output")
async def read_command_output(
  host_id: str,
  request_id: str,
  after: int = 0,
  wait: float = 0,
  sender: CommandSender = Depends(get_command_sender),
) -> dict:
  """Return output chunks from sequence `after`, waiting up to `wait` seconds.

  The response is ready as soon as there is output past `after` or the
  command has finished. A finished command also returns its final result.
  """
  host = _load_host(host_id)
  if host is None:
    raise HTTPException(status_code=404, detail="No such host.")
  after = max(0, after)
  deadline = _now() + max(0.0, min(float(wait), _MAX_OUTPUT_WAIT_SECONDS))
  while True:
    command = _find_command(host_id, request_id)
    entry, page, complete = _ledger_read(
      connect_output.view, host_id, request_id, after,
    )
    owner_app = entry["result"].pop("app", None) if entry is not None else None
    if command is not None:
      owner_app = command.app
    if (command is None and entry is None) or not sender.owns(owner_app):
      raise HTTPException(status_code=404, detail="Connect has no command with that id.")
    if command is None or page["chunks"] or _now() >= deadline:
      result = entry["result"] if entry else None
      return {
        "request_id": request_id,
        "state": command.state if command is not None else "finished",
        **page,
        "result": result,
        "output_seq": entry["output_seq"] if entry else None,
        "output_complete": complete and not (result or {}).get("output_error"),
      }
    await command.wait_for_change(min(_HEARTBEAT_SECONDS, deadline - _now()))


@router.post("/hosts/{host_id}/commands/{request_id}/cancel")
async def cancel_host_command(
  host_id: str,
  request_id: str,
  sender: CommandSender = Depends(get_command_sender),
) -> dict:
  host = _load_host(host_id)
  if host is None:
    raise HTTPException(status_code=404, detail="No such host.")
  command = _find_command(host_id, request_id)
  if command is None or not sender.owns(command.app):
    raise HTTPException(status_code=404, detail="That command is no longer running.")
  _cancel_command(host_id, command)
  state = "finished" if command.result is not None else command.state
  return {"ok": True, "request_id": request_id, "state": state}


def _cap_stream(text: str) -> tuple[str, bool]:
  if len(text) <= _MAX_EXEC_STREAM:
    return text, False
  marker = "\n…[output truncated]…\n"
  kept = _MAX_EXEC_STREAM - len(marker)
  head = (kept + 1) // 2
  tail = kept // 2
  return f"{text[:head]}{marker}{text[-tail:]}", True


def _format_result(request_id: str, result: dict) -> dict:
  stdout, stdout_truncated = _cap_stream(str(result.get("stdout") or ""))
  stderr, stderr_truncated = _cap_stream(str(result.get("stderr") or ""))
  exit_code = int(result.get("exit_code", 0))
  outcome = result.get("outcome") or "completed"
  return {
    "request_id": request_id,
    "stdout": stdout,
    "stderr": stderr,
    "exit_code": exit_code,
    "outcome": outcome,
    "truncated": (
      bool(result.get("truncated")) or stdout_truncated or stderr_truncated
    ),
    "timed_out": outcome in ("timed_out", "expired"),
    "canceled": outcome == "canceled",
    **({"output_error": result["output_error"]}
       if result.get("output_error") else {}),
  }


def _replace_channel(host_id: str, ch: _Channel) -> None:
  old = _channels.get(host_id)
  if old is not None:
    old.close()
  _channels[host_id] = ch


def _runner_result(host_id: str, body: ResultBody) -> None:
  ch = _channels.get(host_id)
  control = ch.control_pending.get(body.request_id) if ch is not None else None
  if control is not None and not control.done():
    control.set_result({
      "stdout": body.stdout,
      "stderr": body.stderr,
      "exit_code": body.exit_code,
    })
    return
  outcome = body.outcome if body.outcome in {
    "completed", "canceled", "timed_out", "expired", "lost",
  } else None
  _finish_command(host_id, body.request_id, {
    "stdout": body.stdout,
    "stderr": body.stderr,
    "exit_code": body.exit_code,
    "outcome": outcome,
    "truncated": body.truncated,
    "output_seq": body.output_seq,
    "output_error": body.output_error,
  })


def _reconcile_runner(host_id: str, hello: dict) -> None:
  """Join a newly connected runner's local state to the host-owned commands."""
  runner_active = {
    str(item) for item in (hello.get("active_request_ids") or []) if item
  }
  pending_ids = {
    str(item) for item in (hello.get("pending_result_ids") or []) if item
  }
  for command in list(_host_commands(host_id).values()):
    if command.request_id in runner_active:
      _mark_command_started(host_id, command.request_id)
      if command.state == "canceling" or not _command_grant_active(command):
        _cancel_command(host_id, command)
      continue
    if command.request_id in pending_ids:
      # The result follows the hello on this connection. Keeping the command
      # here lets that late result resolve a waiting or retried caller once.
      continue
    if command.state == "dispatching" and (
      command.not_after is None or _now() <= command.not_after
    ):
      if _command_grant_active(command):
        _send_to_runner(host_id, command.event())
      else:
        # Its grant was revoked before this runner ever received it.
        _finish_unstarted(host_id, command)
      continue
    # The backend remembered running work that this restarted runner no longer
    # owns. Clear it honestly rather than either duplicating it or blocking.
    _finish_command_as_lost(
      host_id, command.request_id,
      "runner restarted before the command result was reported",
    )
  # Work the runner still runs but Möbius no longer tracks has no caller left.
  for request_id in sorted(runner_active - set(_host_commands(host_id))):
    _send_to_runner(host_id, {"type": "cancel", "request_id": request_id})


# --------------------------------------------------------------------------- #
# Runner surface (host-token authenticated)
# --------------------------------------------------------------------------- #
def _host_awaiting_code(code: str) -> dict | None:
  for host in _list_hosts():
    stored = _pairing_code(host)
    if stored and secrets.compare_digest(stored, code):
      return host
  return None


@router.post("/pair")
@_pair_limiter.limit("10/minute")
async def pair(request: Request, body: PairBody) -> dict:
  code = _normalize_code(body.code)
  if code is None:
    raise HTTPException(status_code=400, detail="Invalid pairing code.")
  with _host_record_lock:
    host = _host_awaiting_code(code)
    if host is None:
      raise HTTPException(status_code=400, detail="Invalid pairing code.")
    token = secrets.token_urlsafe(32)
    host["token_sha256"] = _hash(token)
    host["pairing_code"] = None
    host.pop("pairing_expires_at", None)
    host["paired_at"] = _now()
    _save_host(host)
  return {"host_id": host["id"], "token": token, "name": host["name"]}


class StreamInventory(BaseModel):
  """Reconnect identity travels in the body, not an intermediary-sized URL."""
  active_request_ids: list[str] = Field(default_factory=list)
  pending_result_ids: list[str] = Field(default_factory=list)

  @field_validator("active_request_ids", "pending_result_ids")
  @classmethod
  def valid_ids(cls, value: list[str]) -> list[str]:
    if any(not 1 <= len(item) <= 64 for item in value):
      raise ValueError("Reconnect request ids must contain 1–64 characters")
    return value


def _unsupported_runner() -> HTTPException:
  return HTTPException(
    status_code=426,
    detail="This Connect runner is no longer supported. Update it in Settings › Devices.",
  )


async def _connect_runner(host_id: str, runner: dict, *, incompatible: bool) -> _Channel:
  """Save what a runner reports and give it the machine's channel, or refuse it."""
  async with _stream_locks[host_id]:
    if incompatible and host_id in _channels:
      # A stray old runner sharing the token while a current one is connected
      # must neither describe this machine nor end the current runner's work.
      raise _unsupported_runner()
    await run_settled(_update_host, host_id, lambda saved: saved.update(runner))
    if _load_host(host_id) is None:
      # Removed before or during the save.
      raise HTTPException(status_code=401, detail="Unknown or revoked host token.")
    if incompatible:
      _end_replaced_commands(host_id)
      raise _unsupported_runner()
    ch = _Channel()
    # A reconnecting runner replaces any stale channel.
    _replace_channel(host_id, ch)
  return ch


def _end_replaced_commands(host_id: str) -> None:
  """With no current runner connected, an incompatible one replaced the runner
  of any active command and cannot report or stop it. Finish them now so no
  caller waits on them."""
  for command in list(_host_commands(host_id).values()):
    _finish_command_as_lost(
      host_id, command.request_id,
      "an incompatible Connect runner replaced the one running this command",
    )


@router.get("/stream")
@router.post("/stream")
async def stream(request: Request, inventory: StreamInventory | None = None) -> StreamingResponse:
  host = _auth_host(request)
  host_id = host["id"]
  try:
    protocol_version = int(request.query_params.get("protocol") or 0)
  except ValueError:
    protocol_version = 0
  runner_release = _reported_runner_release(
    request.query_params.get("release"),
  )
  incompatible = protocol_version != _RUNNER_PROTOCOL_VERSION
  # Persist transport compatibility and implementation release independently.
  # A protocol-compatible legacy runner may stay connected while Connect still
  # offers the owner the current implementation.
  runner = {
    "runner_protocol": protocol_version or None,
    "runner_release": runner_release,
    "runner_capabilities": sorted(
      set(request.query_params.getlist("capability")) & _RUNNER_CAPABILITIES
    ),
    # A runner supervised by another Möbius is updated by that Möbius when it
    # relaunches the runner, never by the service install command.
    "runner_managed": (
      "mobius" if request.query_params.get("managed") == "mobius" else None
    ),
    "last_seen": _now(),
  }
  plat = request.query_params.get("platform")
  if plat:
    runner["platform"] = plat[:80]
  ch = await _connect_runner(host_id, runner, incompatible=incompatible)
  # Runners that stream output wait for this before sending any; older runners
  # ignore event types they do not know.
  ch.queue.put_nowait({"type": "hello", "live_output": True})
  # GET remains the published older-runner contract. New runners use POST so
  # concurrent-command recovery cannot exceed a proxy's request-line budget.
  _reconcile_runner(host_id, inventory.model_dump() if inventory else {
    "active_request_ids": request.query_params.getlist("active_request_id"),
    "pending_result_ids": request.query_params.getlist("pending_result_id"),
  })

  async def gen():
    loop = asyncio.get_running_loop()
    rotation_at = loop.time() + _STREAM_ROTATION_SECONDS
    try:
      yield ": connected\n\n"
      while True:
        remaining = rotation_at - loop.time()
        if ch.closed.is_set() or remaining <= 0 or await request.is_disconnected():
          break
        try:
          evt = await asyncio.wait_for(
            ch.queue.get(), timeout=min(_HEARTBEAT_SECONDS, remaining),
          )
        except asyncio.TimeoutError:
          yield ": ping\n\n"
          continue
        if evt.get("type") == "exec":
          command = _find_command(host_id, evt.get("request_id"))
          if command is None or command.state != "dispatching":
            continue
          if not _command_grant_active(command):
            # Its grant was revoked before delivery: never send it.
            _finish_unstarted(host_id, command)
            continue
        yield f"data: {json.dumps(evt)}\n\n"
    finally:
      if _channels.get(host_id) is ch:
        del _channels[host_id]
      ch.close()
      # Not awaited: this also runs while the response is being cancelled.
      loop.run_in_executor(None, _touch, host_id)

  return StreamingResponse(
    gen(),
    media_type="text/event-stream",
    headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
  )


@router.post("/output")
async def command_output(request: Request) -> dict:
  host = _auth_host(request)
  body = await _host_body(request, OutputBody)
  command = _find_command(host["id"], body.request_id)
  if command is None and _ledger_read(connect_output.finished, host["id"], body.request_id) is None:
    raise HTTPException(status_code=409, detail="That command is unknown or no longer active.")
  try:
    next_cursor = connect_output.append(
      host["id"], body.request_id, [chunk.model_dump() for chunk in body.chunks],
    )
  except ValueError as exc:
    raise HTTPException(status_code=409, detail="Conflicting output chunk replay.") from exc
  except (OSError, sqlite3.Error) as exc:
    raise HTTPException(status_code=503, detail="Connect output could not be saved.") from exc
  if command is not None:
    command.notify()
  return {"ok": True, "next": next_cursor}


@router.post("/result")
async def result(request: Request) -> dict:
  host = _auth_host(request)
  body = await _host_body(request, ResultBody)
  try:
    _runner_result(host["id"], body)
  except (OSError, sqlite3.Error) as exc:
    raise HTTPException(status_code=503, detail="Connect result could not be saved.") from exc
  await run_settled(_touch, host["id"])
  return {"ok": True}


@router.post("/state")
async def command_state(body: CommandStateBody, request: Request) -> dict:
  host = _auth_host(request)
  if body.state != "started":
    raise HTTPException(status_code=400, detail="Unknown command state.")
  if not _mark_command_started(host["id"], body.request_id):
    raise HTTPException(status_code=409, detail="That command is no longer active.")
  await run_settled(_touch, host["id"])
  return {"ok": True}


@router.post("/disconnect")
async def runner_disconnect(request: Request) -> dict:
  """Let a locally run --uninstall command revoke its own host token."""
  host = _auth_host(request)
  _forget_host(host["id"])
  return {"ok": True}


# --------------------------------------------------------------------------- #
# The runner script (served for download; pure Python stdlib)
# --------------------------------------------------------------------------- #
_RUNNER_PATH = Path(__file__).resolve().parents[1] / "connect_runner.py"


@router.get("/runner")
async def runner_script() -> PlainTextResponse:
  return PlainTextResponse(
    _RUNNER_PATH.read_text("utf-8"), media_type="text/x-python",
  )


# A POSIX shell bootstrap with the pairing code + instance URL baked in. It
# fetches the Python runner and hands it the same flags the pipe form uses, so
# the single-line install command carries no arguments or quotes of its own.
_INSTALL_SCRIPT_TEMPLATE = """\
#!/bin/sh
# Mobius Connect installer -- pairs this machine and installs the background
# runner. It only makes outbound HTTPS requests and runs commands as you.
set -eu
base="{base}"
code="{code}"
runner="$(mktemp)"
trap 'rm -f "$runner"' EXIT INT TERM
curl -fsSL "$base/api/connect/runner" -o "$runner"
python3 "$runner" --pair "$code" --url "$base" --install
"""


# The Windows twin of the POSIX bootstrap. Pairing (`irm .../w/<code> | iex`)
# runs inside the owner's own PowerShell session, so that script never calls
# `exit`, which would close their window; it keeps its variables in a script
# block. The update script runs in its own `powershell -Command` process and
# exits with the installer's status, so a failed update is reported as one.
def _windows_runner_script(*, purpose: str, setup: str, args: str, finish: str) -> str:
  """One PowerShell script that downloads the runner and runs it with `args`.

  `setup` and `finish` are whole lines (or empty). Values interpolated into
  them must already be PowerShell-safe; see `_powershell_literal`.
  """
  return f"""\
# Mobius Connect for Windows: {purpose}.
# It only makes outbound HTTPS requests and runs commands as you.
& {{
  $ErrorActionPreference = 'Stop'
  $base = '{_powershell_literal(_base_url())}'
{setup}  $status = 1
  $runner = Join-Path ([IO.Path]::GetTempPath()) ('mobius-connect-' + [guid]::NewGuid().ToString('N') + '.py')
  try {{
    Invoke-WebRequest -UseBasicParsing -Uri "$base/api/connect/runner" -OutFile $runner
    if (Get-Command py -ErrorAction SilentlyContinue) {{
      & py -3 $runner {args}
      $status = $LASTEXITCODE
    }} elseif (Get-Command python -ErrorAction SilentlyContinue) {{
      & python $runner {args}
      $status = $LASTEXITCODE
    }} else {{
      Write-Host 'Connect needs Python 3. Install it from https://www.python.org/downloads/ and run this command again.'
    }}
  }} finally {{
    Remove-Item -Force -ErrorAction SilentlyContinue $runner
  }}
{finish}}}
"""


def _powershell_literal(value: str) -> str:
  # Inside a single-quoted PowerShell string only `'` is special.
  return value.replace("'", "''")


@router.get("/w/{code}")
async def windows_install_script(code: str) -> PlainTextResponse:
  """Serve the PowerShell install bootstrap: `irm .../w/<code> | iex`."""
  normalized = _normalize_code(code)
  if normalized is None:
    raise HTTPException(status_code=404, detail="Unknown pairing code.")
  # The normalized code holds only letters, digits and one hyphen.
  script = _windows_runner_script(
    purpose="pairs this machine and installs the background runner",
    setup=f"  $code = '{normalized}'\n",
    args="--pair $code --url $base --install",
    finish="",
  )
  return PlainTextResponse(script, media_type="text/plain")


@router.get("/windows-update")
async def windows_update_script() -> PlainTextResponse:
  """Serve the PowerShell runner update run by a Windows `update_command`."""
  script = _windows_runner_script(
    purpose="updates the background runner",
    setup="",
    args="--url $base --install",
    finish="  exit $status\n",
  )
  return PlainTextResponse(script, media_type="text/plain")


@router.get("/i/{code}")
async def install_script(code: str) -> PlainTextResponse:
  """Serve the single-line install bootstrap: `curl .../i/<code> | sh`.

  Collapsing the fetch, pipe, and flags into one URL removes the quotes and
  arguments that get mangled when the command is copied and pasted. The code is
  normalized to its shell-safe canonical form before it is interpolated; an
  unknown, used or lapsed code still fails clearly at the runner's pairing step.
  """
  normalized = _normalize_code(code)
  if normalized is None:
    raise HTTPException(status_code=404, detail="Unknown pairing code.")
  script = _INSTALL_SCRIPT_TEMPLATE.format(base=_base_url(), code=normalized)
  return PlainTextResponse(script, media_type="text/x-shellscript")
