"""Best-effort eviction of file pages left behind by short-lived tools.

Railway accounts a container's page cache in ``memory.current``.  Large
compiler, browser, and provider executables can therefore remain billable
after their processes have exited.  This module uses POSIX_FADV_DONTNEED on
known tool files; it never deletes or rewrites a file. Source-tree sweeps skip
mapped files; exact tool executables may advise unused pages even when shared.
"""

from __future__ import annotations

import asyncio
import ctypes
import functools
import json
import logging
import mmap
import os
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping
from pathlib import Path


log = logging.getLogger(__name__)

# Below this a file is not worth an open and a syscall.
WORTH_ADVISING_BYTES = 64 * 1024


def cached_file_bytes() -> int | None:
  """Cheap observation, not attribution of concurrent activity to cleanup."""
  try:
    for line in Path('/sys/fs/cgroup/memory.stat').read_text().splitlines():
      name, value = line.split()
      if name == 'file':
        return int(value)
  except (OSError, ValueError):
    pass
  return None


def _mapped_file_identities(proc_root: Path = Path("/proc")) -> set[tuple[int, int, int]]:
  mapped: set[tuple[int, int, int]] = set()
  try:
    processes = list(proc_root.iterdir())
  except OSError:
    return mapped
  for process in processes:
    if not process.name.isdigit():
      continue
    try:
      lines = (process / "maps").read_text(errors="replace").splitlines()
    except OSError:
      continue
    for line in lines:
      fields = line.split(maxsplit=5)
      if len(fields) < 5 or fields[4] == "0":
        continue
      try:
        major, minor = (int(part, 16) for part in fields[3].split(":", 1))
        mapped.add((major, minor, int(fields[4])))
      except (TypeError, ValueError):
        continue
  return mapped


def _files(paths: Iterable[Path]):
  for root in paths:
    try:
      if root.is_symlink():
        continue
      if root.is_file():
        yield root
        continue
      if not root.is_dir():
        continue
    except OSError:
      continue
    for base, _dirs, names in os.walk(root):
      for name in names:
        yield Path(base) / name


def files_at_least(paths: Iterable[str | Path], min_bytes: int) -> list[Path]:
  """Regular files of at least ``min_bytes`` beneath ``paths``, never symlinks.

  Walking is the cost worth sharing between passes: advising a file the walk
  found is one open and one syscall, while finding it touches every directory.
  Entries stay plain strings until one qualifies: a data volume can hold over a
  million, and building a ``Path`` for each cost more than reading them.
  """
  large: list[Path] = []
  pending: list[str] = []

  def visit(path: str, status: os.stat_result) -> None:
    if stat.S_ISDIR(status.st_mode):
      pending.append(path)
    elif stat.S_ISREG(status.st_mode) and status.st_size >= min_bytes:
      large.append(Path(path))

  for root in paths:
    try:
      visit(os.fspath(root), os.lstat(root))
    except OSError:
      continue
  while pending:
    try:
      with os.scandir(pending.pop()) as entries:
        for entry in entries:
          try:
            if entry.is_dir(follow_symlinks=False):
              pending.append(entry.path)
            elif entry.is_file(follow_symlinks=False):
              visit(entry.path, entry.stat(follow_symlinks=False))
          except OSError:
            continue
    except OSError:
      continue
  return large


# A walk of a slow or very large volume that takes longer than this is given up.
_LISTING_TIMEOUT_SECONDS = 15 * 60


def files_at_least_in_child(
  groups: Mapping[str, Iterable[str | Path]], min_bytes: int,
) -> dict[str, list[Path]] | None:
  """``files_at_least`` for each group of roots, walked by one short-lived process.

  A walk of a large volume is a minute of Python work. On a server thread it
  competes for the interpreter lock with every request, so the process that
  answers the owner must not do it. The child runs at the lowest CPU priority
  and exits with its memory. ``None`` when the walk failed.
  """
  request = {
    "min_bytes": min_bytes,
    "groups": {name: [os.fspath(root) for root in roots] for name, roots in groups.items()},
  }
  try:
    listed = subprocess.run(
      [sys.executable, "-I", os.path.abspath(__file__)], input=json.dumps(request),
      capture_output=True, text=True, timeout=_LISTING_TIMEOUT_SECONDS, check=True,
    )
    return {
      name: [Path(path) for path in paths]
      for name, paths in json.loads(listed.stdout).items()
    }
  except (OSError, subprocess.SubprocessError, ValueError) as exc:
    log.warning(
      "listing large files for the cache pass failed: %s", getattr(exc, "stderr", None) or exc,
    )
    return None


def _list_for_parent() -> None:
  """The child's side of ``files_at_least_in_child``: request in, lists out."""
  os.nice(19)
  request = json.load(sys.stdin)
  json.dump({
    name: [os.fspath(path) for path in files_at_least(roots, request["min_bytes"])]
    for name, roots in request["groups"].items()
  }, sys.stdout)


# Only the lowest bit of each byte ``mincore`` fills in is defined: set means resident.
_RESIDENT_BIT = bytes(value & 1 for value in range(256))


def resident_bytes(path: str | Path) -> int | None:
  """Bytes of ``path`` the page cache holds right now, or ``None`` if unknown.

  Asks the kernel with ``mincore`` over a read-only mapping that is never
  touched, so nothing is read or faulted in. The answer is only true for a
  file the caller could write: for anyone else's file the kernel reports every
  page as cached, so use it on the instance's own data (the database), never on
  image files.
  """
  try:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, ctypes.c_long]
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
  except (AttributeError, OSError):
    return None
  try:
    size = os.fstat(fd).st_size
    if not size:
      return 0
    address = libc.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
    if address in (None, ctypes.c_void_p(-1).value):
      return None
    try:
      vector = ctypes.create_string_buffer(-(-size // mmap.PAGESIZE))
      if libc.mincore(address, size, vector) != 0:
        return None
      pages = vector.raw.translate(_RESIDENT_BIT).count(1)
      return min(pages * mmap.PAGESIZE, size)
    finally:
      libc.munmap(address, size)
  except OSError:
    return None
  finally:
    os.close(fd)


def reclaim_file_cache(
  paths: Iterable[str | Path],
  *,
  skip_mapped: bool = True,
) -> dict:
  """Advise Linux to evict clean, dormant pages beneath ``paths``.

  General sweeps skip mapped files to avoid needlessly refaulting a live
  process's code. Tool cleanup opts out, because parallel agents share one
  large executable: Linux keeps the pages a live process has faulted into its
  page table and releases the rest of the same file. Callers that run while an
  agent is still working — a provider exit with sibling agents alive, and the
  periodic pass — therefore do release the parts of a running agent's bundle
  it has not reached yet. Measured on one Railway instance: of a 253 MB agent
  bundle fully in page cache, 122 MB was page-table mapped and kept, and the
  released remainder refaults at roughly 7 GB/s, so the trade is cheap.
  """
  started = time.monotonic()
  before = cached_file_bytes()
  if not hasattr(os, "posix_fadvise") or not hasattr(os, "POSIX_FADV_DONTNEED"):
    return {"files": 0, "advised_file_bytes": 0, "skipped_mapped": 0, "errors": 0,
            "supported": False}
  mapped = _mapped_file_identities() if skip_mapped else set()
  files = bytes_ = skipped = errors = 0
  seen = set()
  for path in _files(Path(value) for value in paths):
    try:
      st = path.stat(follow_symlinks=False)
      if not stat.S_ISREG(st.st_mode) or not st.st_size:
        continue
      identity = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
      if identity in seen:
        continue
      seen.add(identity)
      if identity in mapped:
        skipped += 1
        continue
      fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
      try:
        # A replacement between stat and open must not inherit the old file's
        # mapping verdict. No writes and no retries on a changing source tree.
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
          continue
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
      finally:
        os.close(fd)
      files += 1
      bytes_ += st.st_size
    except OSError:
      errors += 1
  result = {
    "files": files,
    "advised_file_bytes": bytes_,
    "skipped_mapped": skipped,
    "errors": errors,
    "supported": True,
    "duration_ms": round((time.monotonic() - started) * 1000, 2),
    "file_cache_before_bytes": before,
    "file_cache_after_bytes": cached_file_bytes(),
  }
  log.debug('file cache advice: %s', result)
  return result


def reclaim_frontend_tool_cache(frontend_dir: str | Path) -> None:
  """Release what a build read, leaving out files too small to matter.

  ``node_modules`` is tens of thousands of small files. Walking and advising
  them all took the server about two seconds of interpreter time after every
  rebuild, so the few hundred worth advising are listed once per install.
  """
  roots = frontend_tool_paths(frontend_dir)
  try:
    installed_at = (roots[0] / ".package-lock.json").stat().st_mtime_ns
  except OSError:
    installed_at = None
  reclaim_file_cache(_large_tool_files(roots, installed_at))


@functools.lru_cache(maxsize=1)
def _large_tool_files(
  roots: tuple[Path, ...], installed_at: int | None,
) -> tuple[Path, ...]:
  """``installed_at`` only keys the cache: npm rewrites that file on every install."""
  return tuple(files_at_least(roots, WORTH_ADVISING_BYTES))


def frontend_tool_paths(frontend_dir: str | Path) -> tuple[Path, ...]:
  roots = [(Path(frontend_dir) / "node_modules").resolve()]
  node = shutil.which("node")
  if node:
    roots.append(Path(node).resolve())
  return tuple(roots)


def provider_tool_paths(provider: str) -> tuple[Path, ...]:
  """The engine binaries a provider's runs use, by its runtime kind."""
  from app.providers import provider_runtime_kind
  kind = provider_runtime_kind(provider)
  if kind == "claude_sdk":
    cli = shutil.which("claude")
    return (Path(cli).resolve(),) if cli else ()
  if kind == "codex_sdk":
    cli = shutil.which("codex")
    if not cli:
      return ()
    package = Path(cli).resolve().parent.parent
    roots = list(package.glob("node_modules/@openai/codex-*/vendor/*/bin/codex*"))
    node = shutil.which("node")
    if node:
      roots.append(Path(node).resolve())
    return tuple(roots)
  return ()


def browser_tool_paths() -> tuple[Path, ...]:
  roots = [Path("/opt/agent-browser/browsers")]
  cli = shutil.which("agent-browser")
  if cli:
    roots.append(Path(cli).resolve().parent)
  for pattern in (
    "/usr/lib/*/libLLVM.so.*",
    "/usr/lib/*/libgallium-*.so",
  ):
    roots.extend(Path("/").glob(pattern.lstrip("/")))
  return tuple(roots)


def repository_pack_paths(data_dir: str | Path) -> tuple[Path, ...]:
  """Return every managed repository's flat pack directory.

  Git history reads fault whole pack files, so advising the pack directories
  is enough. Walking every checkout instead touched hundreds of thousands of
  small files per pass — seconds of server CPU — and reclaimed no more than
  the packs alone. Deliberately excludes databases, app data, shared files,
  and ``cli-auth``.
  """
  data = Path(data_dir)
  roots = []
  for pattern in ('platform', 'contrib/*', 'worktrees/*', 'apps/*'):
    for checkout in data.glob(pattern):
      if checkout.is_symlink() or checkout.parent.is_symlink():
        continue
      roots.append(checkout / '.git' / 'objects' / 'pack')
  return tuple(roots)


def settled_turn_paths(data_dir: str | Path, chat_id: str) -> tuple[Path, ...]:
  """Return caches a settled turn may leave hot, without walking checkouts."""
  data = Path(data_dir)
  return (
    data / "agent-browser-profiles" / f"chat-{chat_id}",
    *repository_pack_paths(data),
  )


def settled_tool_paths() -> tuple[Path, ...]:
  """Exact reusable tools, rather than walking all of /usr and /opt."""
  paths = [*provider_tool_paths('claude'), *provider_tool_paths('codex'),
           *browser_tool_paths()]
  for name in ('git', 'gh', 'rg'):
    executable = shutil.which(name)
    if executable:
      paths.append(Path(executable).resolve())
  return tuple(paths)


def reclaim_provider_cache_sync(provider: str) -> None:
  """Best-effort post-exit advice for callers already on a worker thread."""
  try:
    reclaim_file_cache(provider_tool_paths(provider), skip_mapped=False)
  except Exception:
    log.debug('provider file cache advice failed', exc_info=True)


async def reclaim_provider_cache(provider: str) -> None:
  """Optional post-exit work must not block the event loop or mask a result."""
  try:
    await asyncio.to_thread(reclaim_provider_cache_sync, provider)
  except Exception:
    log.debug('provider file cache advice failed', exc_info=True)


def reclaim_settled_cache(data_dir: str | Path, chat_id: str) -> None:
  """Called by the existing settled-turn worker; no new scheduler or timer."""
  reclaim_file_cache(settled_tool_paths(), skip_mapped=False)
  reclaim_file_cache(settled_turn_paths(data_dir, chat_id))


def reclaim_background_work_cache(data_dir: str | Path) -> None:
  """Evict tool and git-history pages left by work that ran outside a turn.

  Scheduled app jobs and boot (platform reconcile, update swap, app
  bootstrap) read the same tools and packs a chat turn does, but no turn
  settles after them, so without this their pages stayed billable until the
  host ran short of memory. Callers are those existing boundaries: the app-job
  runner after its child exits, and one pass once boot is ready.
  """
  reclaim_file_cache(settled_tool_paths(), skip_mapped=False)
  reclaim_file_cache(repository_pack_paths(data_dir))


# Below this much file cache the periodic pass has too little to release to be
# worth running; in-use executable pages alone hold roughly half of it. This is
# a billing floor, not a pressure response: Railway meters cached pages as
# memory, so the pass has to run while the cgroup is still far from its limit.
# Gating it on ``assess_memory_pressure`` instead would read "normal" exactly
# when the saving is available, and quietly remove it.
ACCUMULATED_CACHE_FLOOR_BYTES = 256 * 1024 * 1024


def reclaim_accumulated_cache(data_dir: str | Path) -> dict | None:
  """Release tool and git-history pages that a long turn keeps hot.

  The settled-turn, app-job and boot boundaries run only after work ends, so
  one long turn, or several overlapping ones, leaves these pages billable for
  hours. The idle cache sweeper, on the capacity monitor's tick, calls this
  first on every pass; it does nothing while the container's file cache is
  under the floor or unreadable.

  Returns the container's file-cache reading on each side of the pass so the
  caller can report what it achieved, or ``None`` when the floor declined to
  run one. Like every reading here that pair is an observation, not attribution:
  concurrent work moves the same counter, so a pass that races a busy turn can
  show no drop at all.
  """
  cached = cached_file_bytes()
  if cached is None or cached < ACCUMULATED_CACHE_FLOOR_BYTES:
    return None
  reclaim_background_work_cache(data_dir)
  remaining = cached_file_bytes()
  return {
    "file_cache_before_bytes": cached,
    "file_cache_after_bytes": remaining,
    "observed_drop_bytes": (
      max(cached - remaining, 0) if remaining is not None else 0
    ),
  }


if __name__ == "__main__":
  _list_for_parent()
