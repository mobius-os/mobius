"""Promote the current agent turn into a platform-owned Goal (control library).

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


def _settings(env: Mapping[str, str]) -> tuple[str, str, str, str]:
  base = (env.get("API_BASE_URL") or "").rstrip("/")
  token = env.get("AGENT_TOKEN") or ""
  chat_id = env.get("CHAT_ID") or ""
  run_id = env.get("MOBIUS_RUN_TOKEN") or ""
  missing = [
    name for name, value in (
      ("API_BASE_URL", base),
      ("AGENT_TOKEN", token),
      ("CHAT_ID", chat_id),
      ("MOBIUS_RUN_TOKEN", run_id),
    ) if not value
  ]
  if missing:
    raise SystemExit(f"missing environment: {', '.join(missing)}")
  return base, token, chat_id, run_id


# The backend may have committed before its reply was lost.
MAYBE_PROMOTED = (
  "It may already have taken effect: an identical promote_goal from this turn "
  "returns the Goal it promoted instead of starting another."
)


def promote_goal(
  objective: str, tasks: list[dict] | None = None, *,
  env: Mapping[str, str] = os.environ,
) -> dict:
  objective = objective.strip()
  if not objective:
    raise SystemExit("goal promotion failed: objective is empty")

  base, token, chat_id, run_id = _settings(env)
  request = Request(
    f"{base}/api/chats/{quote(chat_id)}/goal",
    data=json.dumps({"objective": objective, **({"tasks": tasks} if tasks is not None else {})}).encode("utf-8"),
    method="POST",
    headers={
      "Authorization": f"Bearer {token}",
      "Content-Type": "application/json",
    },
  )
  try:
    with urlopen(request, timeout=30) as response:
      raw = response.read()
  except HTTPError as exc:
    raw = exc.read().decode("utf-8", errors="replace")
    try:
      detail = json.loads(raw).get("detail", raw)
    except json.JSONDecodeError:
      detail = raw
    failure = SystemExit(f"goal promotion failed ({exc.code}): {detail}")
    # The control server reads the refusal's typed code and facts from these.
    failure.http_status, failure.http_body = exc.code, raw
    raise failure from exc
  except (OSError, http.client.HTTPException) as exc:
    # No complete reply arrived (a timeout, a refused or reset connection, a
    # body cut short). The control server reports this cause as outcome unknown.
    reason = getattr(exc, "reason", None) or exc
    raise SystemExit(f"goal promotion outcome unknown: {reason}. {MAYBE_PROMOTED}") from exc
  try:
    payload = json.loads(raw) if raw else {}
  except ValueError as exc:
    raise SystemExit(f"goal promotion outcome unknown: the reply could not be read. {MAYBE_PROMOTED}") from exc

  if (
    not isinstance(payload, dict)
    or payload.get("objective") != objective
    or payload.get("state") not in {"promoted", "active"}
    or not isinstance(payload.get("goal_id"), str)
    or not payload["goal_id"]
    or not isinstance(payload.get("root_run_id"), str)
    or payload.get("run_id") != run_id
  ):
    raise SystemExit("goal promotion failed: activation was not verified")
  return payload


# Name the exact next call: told only to "publish its Goal plan", agents once
# invented plan tools. update_goal is the real one.
PLAN_NEXT_ACTION = (
  "If this outcome has multiple verifiable stages or branches, publish its "
  "plan now with update_goal tasks (or pass tasks to promote_goal next time); "
  "the same tool advances and completes it. The Goal record does not execute "
  "a prose checklist."
)
