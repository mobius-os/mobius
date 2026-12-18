"""Declare or cancel this chat's durable wait (control library).

Command checks must be silent on an ordinary unmet exit 1. Exit 0 is met; any
other exit or diagnostic output wakes the chat immediately as ``check_failed``.

Agents call this through the Möbius control tools. When a provider cannot
surface those tools, the one command-line fallback for every control is
`python3 /data/platform/backend/scripts/mobius_control_mcp.py call <tool>
--args-json '<json>'` (or `--args-json -` to read the JSON from stdin).
"""

from __future__ import annotations

import http.client
import json
import os
from collections.abc import Mapping
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen


def _settings(env: Mapping[str, str]) -> tuple[str, str, str]:
  base = (env.get("API_BASE_URL") or "").rstrip("/")
  token = env.get("AGENT_TOKEN") or ""
  chat_id = env.get("CHAT_ID") or ""
  missing = [
    name for name, value in (
      ("API_BASE_URL", base),
      ("AGENT_TOKEN", token),
      ("CHAT_ID", chat_id),
    ) if not value
  ]
  if missing:
    raise SystemExit(f"missing environment: {', '.join(missing)}")
  return base, token, chat_id


def _call(
  method: str, path: str, payload: dict | None = None, *, env: Mapping[str, str],
) -> dict:
  base, token, _ = _settings(env)
  request = Request(
    f"{base}{path}",
    data=json.dumps(payload).encode("utf-8") if payload is not None else None,
    method=method,
    headers={
      "Authorization": f"Bearer {token}",
      "Content-Type": "application/json",
    },
  )
  try:
    with urlopen(request, timeout=30) as response:
      raw = response.read()
  except HTTPError as exc:
    raw = exc.read(65536).decode("utf-8", errors="replace")
    failure = SystemExit(f"request failed ({exc.code}): {raw[:500]}")
    # The control server reads the refusal's typed code and facts from these.
    failure.http_status, failure.http_body = exc.code, raw
    raise failure from exc
  except (OSError, http.client.HTTPException) as exc:
    # No complete reply arrived (a timeout, a refused or reset connection, a
    # body cut short). The control server reports this cause as outcome unknown.
    reason = getattr(exc, "reason", exc)
    what = ("no reply within 30 seconds" if isinstance(reason, TimeoutError)
            else f"no complete reply ({reason})")
    raise SystemExit(_maybe_applied(method, path, what)) from exc
  try:
    return json.loads(raw or b"{}")
  except ValueError as exc:
    raise SystemExit(_maybe_applied(method, path, "the reply could not be read")) from exc


def _maybe_applied(method: str, path: str, what: str) -> str:
  # The server may have committed before the reply was lost; never report
  # that as a plain failure the caller would answer with a new request.
  retry = (
    " Retrying an identical declare_wait in the same turn returns the wait"
    " it already declared, with its original deadline and current status."
    if (method, path) == ("POST", "/api/chat-waits") else ""
  )
  return (
    f"{what}; the {method} {path} request may already have taken effect, "
    f"so do not treat it as failed.{retry}"
  )


def declare_wait(
  description: str,
  *,
  command: str | None = None,
  condition_owner: str | None = None,
  delay_secs: int | None = None,
  interval_secs: int | None = None,
  deadline_secs: int | None = None,
  github_checks: dict | None = None,
  env: Mapping[str, str] = os.environ,
) -> dict:
  """Arm one bounded wait through the chat-bound platform API."""
  # Empty values are absent, as the route and core treat them.
  command, delay_secs, github_checks = command or None, delay_secs or None, github_checks or None
  if sum(value is not None for value in (command, delay_secs, github_checks)) != 1:
    raise SystemExit("declare needs exactly one of command, delay_secs, or github_checks")
  if command and not (condition_owner or "").strip():
    raise SystemExit("command waits need --owner")
  if (command or github_checks) and deadline_secs is None:
    raise SystemExit("command and GitHub waits need --deadline")
  return _call("POST", "/api/chat-waits", {
    "description": description,
    "condition_owner": condition_owner,
    "kind": "github_checks" if github_checks else "command" if command else "timer",
    "github_checks": github_checks,
    "command": command,
    "delay_secs": delay_secs,
    "interval_secs": interval_secs,
    "deadline_secs": deadline_secs,
  }, env=env)


def cancel_wait(wait_id: str, *, env: Mapping[str, str] = os.environ) -> dict:
  """Cancel one exact wait through the same chat-bound platform API."""
  return _call("POST", f"/api/chat-waits/{quote(wait_id)}/cancel", env=env)


def wait_for_decision(
  chat_id: str, question_id: str, *, env: Mapping[str, str] = os.environ,
) -> dict:
  """Subscribe to an exact foreign saved card, never poll owner input."""
  return _call("POST", "/api/chat-waits/decision", {
    "chat_id": chat_id, "question_id": question_id,
  }, env=env)
