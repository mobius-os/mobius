"""Git and gh commands the server runs with GitHub credentials in reach.

One locked-down environment (``_git_env``), a runner that gives every command
an empty home (``_run_cmd``), and the private scratch repositories the server
creates for one operation (``_server_scratch``). Contribution actions and
project GitHub sync both run their Git through these.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

from app import github_auth
from app.app_git import REAL_OBJECTS_ENV
from app.config import get_settings
from app.contribution_errors import ContributionSubmitError
from app.github_contribution_contract import SUBMIT_TIMEOUT_SECONDS as _SUBMIT_TIMEOUT


# The only inherited variables any of these commands (or the pre-push
# gate, which runs checkout code) sees: where programs live, locale, time,
# temp space, what https needs to reach GitHub, and the repository gate's own
# MOBIUS_PREPUSH_* switches. Everything else, server
# secrets and Git's own GIT_* settings and traces among it, is left out.
_INHERITED_ENV = frozenset({
  "PATH", "LANG", "LANGUAGE", "TZ", "TMPDIR",
  "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO",
  "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
  "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY",
  "https_proxy", "http_proxy", "no_proxy", "all_proxy",
})
# Command-scope config, exactly like ``-c``: it outranks the checkout's own
# config and reaches nested repositories, so the programs local commands
# would most often start (fsmonitor, hooks, ssh, credential helper) do not
# run. The empty helper drops every helper configured so far.
_INERT_CONFIG = (
  ("core.fsmonitor", "false"), ("submodule.recurse", "false"),
  ("core.hooksPath", "/dev/null"), ("core.sshCommand", "false"),
  # A scratch borrows the checkout's objects; without this, its token-bearing
  # fetch would start Git in the checkout to list the alternate's refs.
  ("core.alternateRefsCommand", "true"),
  ("credential.helper", ""),
)
# The connected GitHub account, with its token, that the owner approved this
# request's writes for (github_auth.connected_account). While set, every
# command that talks to GitHub uses that token, so an account connected
# mid-way is never used for them. None, the default, is a request with no
# approval to hold to: the account connected at each command.
approved_account: ContextVar[tuple[str, str] | None] = ContextVar("approved_account", default=None)
# The one credential source, for commands that talk to GitHub.
_GITHUB_CREDENTIAL_HELPER = ("credential.helper", "!gh auth git-credential")
# Contribution remotes are GitHub over https; other transports can run
# programs, so they are refused.
_ALLOWED_PROTOCOLS = "https"
def _git_env(repo: Path, *, network: bool = False) -> dict:
  """The one environment for every server-run Git and gh command.

  Global and system config are ignored, nothing prompts, only https transport
  is allowed, and the commonest programs a checkout's config can name
  (fsmonitor, hooks, credential helper, askpass, ssh, pager, editor) are
  inert. GitHub credentials are present only for ``network`` commands, and
  those never run in an agent-writable checkout: contribution ``_git`` runs
  them in a server-owned scratch repository and ``_gh`` outside any checkout. A local
  command never carries credentials, though it can still run a program the
  checkout names, such as a filter. ``_run_cmd`` also gives every command an
  empty home.
  """
  env = {
    key: value for key, value in os.environ.items()
    if key in _INHERITED_ENV or key.startswith(("LC_", "MOBIUS_PREPUSH_"))
  }
  config = _INERT_CONFIG + ((_GITHUB_CREDENTIAL_HELPER,) if network else ())
  env.update(
    **REAL_OBJECTS_ENV,
    GIT_CEILING_DIRECTORIES=str(repo.resolve().parent),
    GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
    GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never",
    GIT_ASKPASS="/bin/false", SSH_ASKPASS="/bin/false",
    GIT_PAGER="cat", GIT_EDITOR=":", GH_PROMPT_DISABLED="1",
    GIT_ALLOW_PROTOCOL=_ALLOWED_PROTOCOLS, GIT_CONFIG_COUNT=str(len(config)),
  )
  for index, (name, value) in enumerate(config):
    env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = name, value
  if network:
    account = approved_account.get()
    token = account[1] if account else github_auth.get_token()
    if token:
      env["GH_TOKEN"] = token
    if github_auth.GH_AUTH_DIR.exists():
      env["GH_CONFIG_DIR"] = str(github_auth.GH_AUTH_DIR)
  return env


@contextmanager
def _scratch_home(env: dict) -> Iterator[dict]:
  """``env`` with a fresh, empty home, removed afterwards.

  The service account's home links gh's token store, so a program a command
  starts must not find it there.
  """
  home = tempfile.mkdtemp(prefix="home-", dir=scratch_root())
  try:
    yield {**env, "HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config")}
  finally:
    shutil.rmtree(home, ignore_errors=True)


def _run_cmd(
  argv: list[str], *,
  cwd: Path,
  check: bool = True,
  timeout: int = _SUBMIT_TIMEOUT,
  env: dict | None = None,
  input_text: str | None = None,
) -> subprocess.CompletedProcess:
  with _scratch_home(env or _git_env(cwd)) as run_env:
    proc = subprocess.run(
      argv,
      cwd=str(cwd),
      capture_output=True,
      text=True,
      input=input_text,
      timeout=timeout,
      check=False,
      env=run_env,
    )
  if check and proc.returncode != 0:
    detail = (proc.stderr or proc.stdout or "command failed").strip()
    raise ContributionSubmitError(detail[:600] or "GitHub command failed.")
  return proc


def _scratch_parent() -> Path:
  return Path(get_settings().data_dir) / "run" / "contribution-git"


def sweep_scratch_root() -> None:
  """Discard scratch directories a crashed process left behind.

  Run at startup, before any command here can start.
  """
  shutil.rmtree(_scratch_parent(), ignore_errors=True)


def scratch_root() -> Path:
  """The one private parent of every scratch directory; cleared at startup."""
  root = _scratch_parent()
  root.mkdir(mode=0o700, parents=True, exist_ok=True)
  root.chmod(0o700)
  return root


class ServerRepo(type(Path())):
  """A repository the server created for one operation.

  Contribution ``_git`` runs network commands in it directly; anything else
  is a contribution checkout and gets a scratch repository. It lives under the
  private ``scratch_root``, but code running as the same user could still
  reach it.
  """


@contextmanager
def _server_scratch(*, bare: bool = True) -> Iterator[ServerRepo]:
  """A fresh repository the server creates, removed afterwards."""
  root = ServerRepo(tempfile.mkdtemp(prefix="repo-", dir=scratch_root()))
  try:
    _run_cmd(["git", "init", "-q", *(("--bare",) if bare else ()), str(root)],
             cwd=root, env=_git_env(root))
    yield root
  finally:
    shutil.rmtree(root, ignore_errors=True)
