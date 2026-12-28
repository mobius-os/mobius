"""Shared helper hosts: many delegated helper turns in one provider process.

A delegated helper keeps its durable Möbius identity — a hidden child chat
with its own transcript, run history, result, and parent wake-up (see
``delegations.py``). This module changes only where that child's turn
executes. Instead of starting a fresh provider process per helper turn, every
helper turn of one parent chat and one setup runs inside one long-lived
provider process (a *host*):

- Codex (and Möbius models, which run on the Codex harness): one app-server;
  each helper is a thread, resumed for its turn with that turn's settings and
  unloaded afterwards.
- Claude: one Claude Code process; each helper is a built-in background agent
  that Möbius launches with exact settings (see ``claude_helper_host``).

A helper in a host costs roughly what the provider's own built-in helper costs
(measured: ~5–14 MB each instead of ~135–260 MB per process).

Per-turn identity. A host's process environment is shared by every helper in
it, so nothing run- or helper-specific may live there. Each helper turn gets:

- non-secret values (chat id, run marker, scratch dir, …) passed per turn, and
- secrets (the helper's access token, …) in a private per-turn env file that
  its shell commands and tool servers load, deleted when the turn ends. Only
  the file's path is ever handed to the provider, which may persist settings in
  its session history.

Claude's shared control server discovers installed-app tools before any child
call supplies an identity. Its host-lifetime catalogue file contains reviewed
metadata only, never a bearer; calls still authenticate as the exact child
against the live backend catalogue (see ``claude_helper_host._host_options``).

Hosts are keyed by (parent chat, provider, working directory,
connected-services plan), so one chat's crash, secrets, or permissions never
reach another chat's helpers. A host shuts down after it has been idle for
``HOST_IDLE_SECONDS``; a dead host is replaced on next use.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import tempfile
import hashlib
import json
import logging
import os
import re
import shlex
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from app.codex_sdk_contract import app_server_exit_code
from app.memory_observability import ProcessExitEvidence, cgroup_oom_kill_count
from app import settled

log = logging.getLogger(__name__)

HOST_IDLE_SECONDS = 90.0
# A host holds the connected-services capabilities minted for its first turn
# (valid 24 h); an idle host older than this is replaced so they never lapse.
HOST_MAX_AGE_SECONDS = 12 * 60 * 60
# Worker threads per Codex host: each concurrently running helper turn holds
# one while waiting on its thread's notifications.
CODEX_HOST_WORKERS = 64
# Marks every host process so a host orphaned by a server crash can be found
# and ended at the next boot. Its value names the owning server incarnation and
# the host key digest (non-secret): see host_marker.
HOST_MARKER_ENV = "MOBIUS_HELPER_HOST"
# Env entries that describe the run rather than the host. They are passed per
# helper turn, never baked into the shared host process.
PER_TURN_ENV = frozenset({
  "AGENT_TOKEN", "CHAT_ID", "MOBIUS_RUN_TOKEN", "MOBIUS_RUN_MARKER",
  "MOBIUS_SUBAGENT_DEPTH", "MOBIUS_DELEGATION_ID", "MOBIUS_SUBAGENT_PROVIDER",
  "MOBIUS_COORDINATION_ENABLED",
  "MOBIUS_AGENT_PROVIDER", "MOBIUS_AGENT_MODEL", "MOBIUS_AGENT_EFFORT",
  "MOBIUS_HELPER_PROVIDERS",
  "TMPDIR", "TMP", "TEMP",
  "AGENT_BROWSER_PROFILE", "AGENT_BROWSER_SESSION", "AGENT_BROWSER_NAMESPACE",
  "AGENT_BROWSER_SOCKET_DIR",
  # Derived from the turn's viewport width (chat.desktop_pointer_browser_env).
  "AGENT_BROWSER_EXECUTABLE_PATH", "MOBIUS_SCREENSHOT_REAL_BROWSER",
})
# Per-turn entries safe to hand to a provider verbatim (it may persist them).
PUBLIC_TURN_ENV = frozenset({
  "CHAT_ID", "MOBIUS_RUN_MARKER", "MOBIUS_SUBAGENT_DEPTH",
  "MOBIUS_DELEGATION_ID", "MOBIUS_SUBAGENT_PROVIDER",
  "MOBIUS_COORDINATION_ENABLED", "TMPDIR", "TMP", "TEMP",
  "MOBIUS_AGENT_PROVIDER", "MOBIUS_AGENT_MODEL", "MOBIUS_AGENT_EFFORT",
  "MOBIUS_HELPER_PROVIDERS",
})
# The control tool server loads a helper turn's identity from this file.
CALLER_ENV_FILE_ENV = "MOBIUS_CALLER_ENV_FILE"
# A shared Claude process's hook stamps each control-tool call with its turn's
# env file under this argument (read by mobius_control_mcp's _CallerEnv).
CALLER_ENV_ARGUMENT = "_mobius_caller_env_file"


# Codex runs hooks with the host's environment and names only the thread, so
# a host's hooks find a helper turn's env file through a link named by its
# thread id in this host-private directory (see TurnEnvFile.link_thread).
THREAD_ENV_LINKS_ENV = "MOBIUS_THREAD_ENV_LINKS"
_THREAD_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,127}")


def host_temp_directory(prefix: str) -> tempfile.TemporaryDirectory:
  """A host-lifetime temporary directory on the data volume.

  Not the container's /tmp: that sits on the system disk, which the storage
  guard does not admit against, so a full system disk failed every new host
  at startup while /data still had room. The data volume is the disk that
  admission and the storage guard watch. Removed when the host closes; one left by a
  crashed server holds only small catalogue files. Nothing sweeps them at
  start, since an old and a new server can briefly run side by side.
  """
  from app.config import get_settings
  root = Path(get_settings().data_dir) / "run" / "helper-hosts" / "tmp"
  root.mkdir(parents=True, exist_ok=True)
  return tempfile.TemporaryDirectory(prefix=prefix, dir=root)


def thread_env_link(directory: str, thread_id: str) -> Path | None:
  """Where a host hook finds ``thread_id``'s turn env file, if well formed."""
  if not directory or not _THREAD_ID.fullmatch(thread_id or ""):
    return None
  return Path(directory) / f"{thread_id}.env"


def hosts_enabled() -> bool:
  """Operational kill switch: MOBIUS_HELPER_HOSTS=0 runs helpers per process."""
  return os.environ.get("MOBIUS_HELPER_HOSTS", "1").strip().lower() not in (
    "0", "off", "false", "no",
  )


def is_per_turn_env(name: str) -> bool:
  return name in PER_TURN_ENV or name.startswith("VIEWPORT_") or name.startswith(
    "MOBIUS_APP_",
  )


def split_env(env: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
  """``(host_env, turn_env)``: what the shared process may hold vs per turn."""
  host: dict[str, str] = {}
  turn: dict[str, str] = {}
  for name, value in env.items():
    (turn if is_per_turn_env(name) else host)[name] = value
  return host, turn


@dataclass(frozen=True)
class HostKey:
  parent_chat_id: str
  provider_id: str
  cwd: str
  setup: str  # digest of the host-level configuration (connectors, overrides)
  # What the process starts with that may change without changing the host's
  # identity, which names its saved session: an idle host is restarted instead.
  launch_config: str | None = field(default=None, compare=False)

  @property
  def digest(self) -> str:
    raw = json.dumps(
      # Preserve the pre-cutover write-host identity across a restart. The
      # literal is historical identity, not a selectable execution mode.
      [self.parent_chat_id, self.provider_id, "write", self.cwd, self.setup],
    ).encode()
    return hashlib.sha256(raw).hexdigest()[:24]


def setup_digest(*parts: Any) -> str:
  return hashlib.sha256(
    json.dumps(parts, sort_keys=True, default=str).encode(),
  ).hexdigest()[:24]


class TurnEnvFile:
  """A helper turn's secret environment in a private file, removed at exit.

  Shell commands load it through ``BASH_ENV``; tool servers through
  ``MOBIUS_CALLER_ENV_FILE``. The file lives in the helper's own scratch
  directory with owner-only permissions.
  """

  def __init__(self, directory: Path, marker: str, values: dict[str, str]):
    directory.mkdir(parents=True, exist_ok=True)
    self.path = directory / f".helper-turn-{marker or 'run'}.env"
    self._links: list[Path] = []
    lines = [
      f"export {name}={shlex.quote(value)}"
      for name, value in sorted(values.items())
      if name.isidentifier()
    ]
    fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
      handle.write("\n".join(lines) + "\n")
    os.chmod(self.path, 0o600)

  def link_thread(self, directory: Path, thread_id: str) -> None:
    """Let this host's hooks resolve ``thread_id`` to this turn's identity.

    The link holds only this file's path; ``remove`` drops it with the file.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    link = thread_env_link(str(directory), thread_id)
    if link is None:
      raise ValueError("unexpected Codex thread id")
    staged = link.with_name(f".{link.name}.{os.getpid()}")
    with contextlib.suppress(FileNotFoundError):
      staged.unlink()
    staged.symlink_to(self.path)
    os.replace(staged, link)
    self._links.append(link)

  def remove(self) -> None:
    for link in self._links:
      # A later turn of the same thread may already own the link.
      with contextlib.suppress(OSError):
        if os.readlink(link) == str(self.path):
          link.unlink()
    with contextlib.suppress(FileNotFoundError):
      self.path.unlink()


def load_env_file(path: str) -> dict[str, str]:
  """Parse a TurnEnvFile (``export NAME=quoted``) without running a shell."""
  values: dict[str, str] = {}
  try:
    text = Path(path).read_text()
  except OSError:
    return values
  for line in text.splitlines():
    line = line.strip()
    if not line.startswith("export "):
      continue
    name, sep, raw = line[len("export "):].partition("=")
    if not sep or not name.isidentifier():
      continue
    parsed = shlex.split(raw) if raw else [""]
    values[name] = parsed[0] if parsed else ""
  return values


class Host:
  """Common lease/idle lifecycle; subclasses own the provider process."""

  def __init__(self, key: HostKey):
    self.key = key
    self._leases = 0
    self._idle_task: asyncio.Task | None = None
    self._closed = False
    self._born = time.monotonic()

  @property
  def expired(self) -> bool:
    return (
      self._leases == 0
      and time.monotonic() - self._born > HOST_MAX_AGE_SECONDS
    )

  @property
  def alive(self) -> bool:
    return not self._closed

  def outdated(self, key: HostKey) -> bool:
    """Idle, and started with another launch setting than ``key`` asks for."""
    return self._leases == 0 and self.key.launch_config != key.launch_config

  async def start(self) -> None:  # pragma: no cover - provider specific
    raise NotImplementedError

  async def close(self) -> None:  # pragma: no cover - provider specific
    self._closed = True

  def _acquire(self) -> None:
    self._leases += 1
    if self._idle_task is not None:
      self._idle_task.cancel()
      self._idle_task = None

  def _release(self, manager: "HostManager") -> None:
    self._leases = max(0, self._leases - 1)
    if self._leases == 0 and not self._closed:
      self._idle_task = asyncio.create_task(manager._close_when_idle(self))


class HostManager:
  """Owns every live host in this server process."""

  def __init__(self) -> None:
    self._hosts: dict[HostKey, Host] = {}
    self._locks: dict[HostKey, asyncio.Lock] = {}

  def _lock(self, key: HostKey) -> asyncio.Lock:
    lock = self._locks.get(key)
    if lock is None:
      lock = self._locks[key] = asyncio.Lock()
    return lock

  @contextlib.asynccontextmanager
  async def lease(
    self, key: HostKey, factory: Callable[[], Host],
  ) -> AsyncIterator[Host]:
    """Hold one live host for the duration of a helper turn."""
    async with self._lock(key):
      host = self._hosts.get(key)
      if (
        host is None or not host.alive or host.expired or host.outdated(key)
      ):
        if host is not None:
          # Settled: the lock must outlive the old host's process group.
          with contextlib.suppress(Exception):
            await settled.settle(host.close(), what="Helper host close")
        await self._close_idle_siblings(key)
        host = factory()
        await host.start()
        self._hosts[key] = host
        log.info("helper host started key=%s provider=%s", key.digest, key.provider_id)
      host._acquire()
    try:
      yield host
    finally:
      host._release(self)

  async def _close_idle_siblings(self, key: HostKey) -> None:
    """A parent's setup changed: release its old idle hosts for the provider.

    A helper's conversation can be open in one host at a time (Codex refuses a
    second writer), so an old host that still holds it must go before a new
    host for the same parent and provider resumes that helper.
    """
    for other_key, other in list(self._hosts.items()):
      if (
        other_key != key
        and other_key.parent_chat_id == key.parent_chat_id
        and other_key.provider_id == key.provider_id
        and other._leases == 0
      ):
        del self._hosts[other_key]
        if other._idle_task is not None:
          other._idle_task.cancel()
        with contextlib.suppress(Exception):
          await settled.settle(other.close(), what="Helper host close")

  async def discard(self, host: Host) -> None:
    """Replace a broken host on next use."""
    async with self._lock(host.key):
      if self._hosts.get(host.key) is host:
        del self._hosts[host.key]
    with contextlib.suppress(Exception):
      await host.close()

  async def _close_when_idle(self, host: Host) -> None:
    try:
      await asyncio.sleep(HOST_IDLE_SECONDS)
    except asyncio.CancelledError:
      return
    async with self._lock(host.key):
      if host._leases or self._hosts.get(host.key) is not host:
        return
      del self._hosts[host.key]
    log.info("helper host idle; closing key=%s", host.key.digest)
    with contextlib.suppress(Exception):
      await host.close()

  async def close_all(self) -> None:
    hosts = list(self._hosts.values())
    self._hosts.clear()
    for host in hosts:
      with contextlib.suppress(Exception):
        await host.close()

  def live_hosts(self) -> list[HostKey]:
    return [key for key, host in self._hosts.items() if host.alive]


MANAGER = HostManager()


def host_marker(digest: str) -> str:
  """Marker value for a host this server starts: ``<pid>:<start ticks>:<digest>``.

  Naming the owning server incarnation lets boot cleanup end only hosts whose
  server is gone, never hosts a still-running server owns (an overlapping
  server during replacement, or a test run on a live instance).
  """
  from app.process_groups import _start_ticks
  own = os.getpid()
  return f"{own}:{_start_ticks(own)}:{digest}"


def _owner_alive(marker: bytes) -> bool:
  from app.process_groups import _start_ticks
  try:
    pid, ticks, _digest = marker.split(b":", 2)
    return _start_ticks(int(pid)) == int(ticks)
  except (OSError, ProcessLookupError, ValueError, IndexError):
    return False


def end_orphaned_hosts() -> int:
  """At boot: end host processes whose owning server is no longer running."""
  from app.process_groups import _signal_same_process, _start_ticks
  ended = 0
  needle = f"{HOST_MARKER_ENV}=".encode()
  own = os.getpid()
  for entry in os.listdir("/proc"):
    if not entry.isdigit() or int(entry) == own:
      continue
    pid = int(entry)
    try:
      with open(f"/proc/{pid}/environ", "rb") as handle:
        marker = next(
          (v[len(needle):] for v in handle.read().split(b"\0") if v.startswith(needle)),
          None,
        )
      if marker is None or _owner_alive(marker):
        continue
      ticks = _start_ticks(pid)
    except (OSError, ProcessLookupError, ValueError, IndexError):
      continue
    if _signal_same_process(pid, ticks, signal.SIGKILL):
      ended += 1
  if ended:
    log.info("ended %d orphaned helper-host process(es)", ended)
  return ended


# --------------------------------------------------------------------- Codex


class CodexHelperHost(Host):
  """One Codex app-server shared by one parent's helper threads."""

  def __init__(self, key: HostKey, *, sdk: dict, config: Any):
    super().__init__(key)
    self._sdk = sdk
    self._config = copy.copy(config)
    self._catalogue_directory = None
    # A custom-provider catalogue can belong to a single turn. This process
    # serves many turns, so retain its own copy until the host is closed.
    for override in getattr(config, "config_overrides", ()):
      if override.startswith("model_catalog_json="):
        source = Path(json.loads(override.split("=", 1)[1]))
        content = source.read_bytes()
        self._catalogue_directory = host_temp_directory("mobius-host-models-")
        destination = Path(self._catalogue_directory.name) / "catalog.json"
        destination.write_bytes(content)
        replacement = f"model_catalog_json={json.dumps(str(destination))}"
        self._config.config_overrides = tuple(
          replacement if value == override else value
          for value in config.config_overrides
        )
        if config.launch_args_override is not None:
          self._config.launch_args_override = tuple(
            replacement if value == override else value
            for value in config.launch_args_override
          )
        break
    self._context: Any = None
    self.client: Any = None
    self.process_group_id: int | None = None
    self._executor: Any = None
    self._exit_evidence: ProcessExitEvidence | None = None

  @property
  def alive(self) -> bool:
    if self._closed or self.client is None:
      return False
    return self.exit_evidence.exit_code is None

  @property
  def exit_evidence(self) -> ProcessExitEvidence:
    """Retain the first death observation for every outstanding lease.

    Close freezes even absent evidence before the SDK can kill or clear _proc.
    A later lease's counter baseline must not reinterpret this host's death.
    """
    if self._exit_evidence is None:
      code = app_server_exit_code(self.client)
      evidence = ProcessExitEvidence(
        code, cgroup_oom_kill_count() if code is not None else None,
      )
      if code is not None:
        self._exit_evidence = evidence
      return evidence
    return self._exit_evidence

  async def start(self) -> None:
    from app.codex_sdk_runner import (
      _codex_process_group_id,
      _enter_codex_context_owned,
      _install_codex_call_executor,
      _install_delegated_approval_handler,
    )
    from app.process_groups import lower_process_group_priority
    self._context = self._sdk["AsyncCodex"](config=self._config)
    # Every live helper turn holds one worker while it waits for its thread's
    # notifications, so a host needs far more than a single turn's three.
    self._executor = _install_codex_call_executor(
      self._context, f"helper-host:{self.key.digest}", CODEX_HOST_WORKERS,
    )
    client, cancel = await _enter_codex_context_owned(self._context)
    self.client = client
    # Captured before the cancel check, so close also ends the process group.
    self.process_group_id = _codex_process_group_id(client)
    if cancel is not None:
      # Settled: a second cancel must not release the lease lock while the
      # process group is still being killed.
      with contextlib.suppress(Exception):
        await settled.settle(self.close(), what="Helper host close")
      raise cancel
    lower_process_group_priority(
      self.process_group_id, logger=log, label="Codex helper host",
    )
    # Helpers deny provider-side escalation; the same fail-closed handler
    # serves every thread because it never depends on which one asked.
    _install_delegated_approval_handler(client, chat_id=self.key.parent_chat_id)

  async def unload_thread(self, thread_id: str | None) -> None:
    """Unload one helper thread after its turn; its tool servers exit."""
    if not thread_id or self.client is None:
      return
    from openai_codex.generated.v2_all import ThreadUnsubscribeResponse
    try:
      await self.client._client.request(
        "thread/unsubscribe", {"threadId": thread_id},
        response_model=ThreadUnsubscribeResponse,
      )
    except Exception:
      log.debug("helper thread unload failed thread=%s", thread_id, exc_info=True)

  async def close(self) -> None:
    self._exit_evidence = self.exit_evidence
    self._closed = True
    context, self._context = self._context, None
    if context is not None:
      with contextlib.suppress(Exception):
        await context.__aexit__(None, None, None)
    if self.process_group_id is not None:
      from app.process_groups import terminate_process_group
      await asyncio.to_thread(
        terminate_process_group, self.process_group_id,
        logger=log, label="Codex helper host",
      )
      self.process_group_id = None
    if self._executor is not None:
      with contextlib.suppress(Exception):
        self._executor.close()
      self._executor = None
    if self._catalogue_directory is not None:
      self._catalogue_directory.cleanup()
      self._catalogue_directory = None


def codex_turn_thread_config(
  base: dict[str, Any] | None,
  *,
  turn_env: dict[str, str],
  env_file: TurnEnvFile,
) -> dict[str, Any]:
  """Thread settings that carry one helper turn's identity.

  Non-secret per-turn values go straight into the shell environment; secrets
  reach commands through ``BASH_ENV`` (Codex runs commands with ``bash -lc``)
  and the Möbius control tool server through its caller env file.
  """
  from app.platform_tools import CONTROL_SERVER_NAME
  config = json.loads(json.dumps(base or {}))
  public = {
    name: value for name, value in turn_env.items() if name in PUBLIC_TURN_ENV
  }
  public["BASH_ENV"] = str(env_file.path)
  config.setdefault("shell_environment_policy", {}).setdefault("set", {}).update(public)
  servers = config.get("mcp_servers") or {}
  control = servers.get(CONTROL_SERVER_NAME)
  if isinstance(control, dict):
    control["env_vars"] = [
      name for name in control.get("env_vars", [])
      if not is_per_turn_env(name)
    ]
    control["env"] = {
      **control.get("env", {}),
      CALLER_ENV_FILE_ENV: str(env_file.path),
      "MOBIUS_RUN_MARKER": turn_env.get("MOBIUS_RUN_MARKER", ""),
    }
  return config
