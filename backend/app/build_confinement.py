"""Landlock filesystem confinement for provider artifact builds.

A provider script compiles project source that an invited collaborator may
have written, and tools such as Tectonic follow absolute paths. Builds
therefore run under an unprivileged Landlock allowlist: read-only system
folders and inputs, writable build areas, and nothing else of the data volume,
``/proc`` or HOME. Network access is not restricted.

Fails closed: without Landlock ABI 3 (kernel 6.2+, truncation handled) there is
no confinement, so ``available()`` is False and callers must not build.
"""

import ctypes
import os
import struct
import sys
from pathlib import Path

UNAVAILABLE_MESSAGE = (
  "Build isolation is unavailable on this server, so this build did not run."
)
_MIN_ABI = 3
_SYS_CREATE_RULESET, _SYS_ADD_RULE, _SYS_RESTRICT_SELF = 444, 445, 446
_HANDLED = (1 << 15) - 1  # every filesystem right through ABI 3
_READ_ONLY = 1 | 4 | 8  # execute, read file, read directory
_FILE_RIGHTS = 1 | 2 | 4 | (1 << 14)  # execute, write, read, truncate
_SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc")
_DEVICES = ("/dev/null", "/dev/zero", "/dev/urandom", "/dev/random")


def _syscall(*args) -> int:
  libc = ctypes.CDLL(None, use_errno=True)
  libc.syscall.restype = ctypes.c_long
  return libc.syscall(*args)


def available() -> bool:
  """The one fail-closed decision: whether a build can be confined here."""
  try:
    return _syscall(_SYS_CREATE_RULESET, None, 0, 1) >= _MIN_ABI
  except (OSError, AttributeError):
    return False


def confined_command(
  cmd: list[str], *, read_only: list[Path], read_write: list[Path],
) -> list[str]:
  """Prefix ``cmd`` so it execs only after the allowlist is in force."""
  return [
    sys.executable, "-I", str(Path(__file__).resolve()),
    "--ro", *_SYSTEM_DIRS, *map(str, read_only),
    "--rw", *_DEVICES, *map(str, read_write), "--", *cmd,
  ]


def _restrict(read_only: list[str], read_write: list[str]) -> None:
  if not available():
    raise OSError("Landlock is unavailable")
  ruleset = _syscall(_SYS_CREATE_RULESET, struct.pack("Q", _HANDLED), 8, 0)
  if ruleset < 0:
    raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
  for paths, rights in ((read_only, _READ_ONLY), (read_write, _HANDLED)):
    for path in paths:
      try:
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
      except FileNotFoundError:
        continue  # an absent allowance grants nothing
      try:
        allowed = rights if os.path.isdir(path) else rights & _FILE_RIGHTS
        rule = struct.pack("=Qi", allowed, fd)
        if _syscall(_SYS_ADD_RULE, ruleset, 1, rule, 0) != 0:
          raise OSError(ctypes.get_errno(), f"landlock_add_rule {path}")
      finally:
        os.close(fd)
  libc = ctypes.CDLL(None, use_errno=True)
  if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
    raise OSError(ctypes.get_errno(), "no_new_privs")
  if _syscall(_SYS_RESTRICT_SELF, ruleset, 0) != 0:
    raise OSError(ctypes.get_errno(), "landlock_restrict_self")


def main(argv: list[str]) -> None:
  split = argv.index("--")
  options, cmd = argv[:split], argv[split + 1:]
  rw_at = options.index("--rw")
  try:
    _restrict(options[1:rw_at], options[rw_at + 1:])
  except OSError:
    print(UNAVAILABLE_MESSAGE, file=sys.stderr, flush=True)
    sys.exit(126)
  os.execvp(cmd[0], cmd)


if __name__ == "__main__":
  main(sys.argv[1:])
