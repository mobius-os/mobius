"""Read-side facts for owner request calls in live and compact history."""

from __future__ import annotations

import json
import re

from sqlalchemy.orm import Session

from app.models import OwnerInputRequest
from app.tool_summaries import OWNER_INPUT_TOOLS


def _request_args(block: dict) -> dict:
  raw = block.get("input")
  if not isinstance(raw, str):
    return {}
  if raw.lstrip().startswith("{"):
    try:
      return json.loads(raw)
    except (ValueError, RecursionError):
      return {}
  # Old Claude summaries use comma-separated key=value pairs.
  args = {}
  for name, value in re.findall(r"(?:^|, )(op|kind|key)=([a-z0-9._-]+)(?=, |$)", raw):
    args.setdefault(name, value)
  return args


def request_failed(block: dict) -> bool:
  """Whether a finished call to a tool server did not do what was asked."""
  observation = block.get("observation")
  if (block.get("status") == "failed" or block.get("output_exit_code")
      or (isinstance(observation, dict) and observation.get("outcome") == "failed")):
    return True
  # A completed transport can still carry a refusal, including on old rows
  # without a recorded observation. Never search arbitrary prompt text.
  raw = block.get("output")
  if not isinstance(raw, str) or len(raw) > 32768:
    return False
  try:
    result = json.loads(raw)
    if isinstance(result, dict):
      if result.get("isError") is True or result.get("error"):
        return True
      parts = result.get("content")
      if isinstance(parts, list) and parts and isinstance(parts[0], dict):
        result = json.loads(parts[0].get("text", ""))
    return isinstance(result, dict) and bool(result.get("error"))
  except (TypeError, ValueError, RecursionError):
    return False


def request_action(block: dict) -> tuple[str, str, bool] | None:
  """Bound the set of counters, even for malformed or legacy arguments."""
  if block.get("tool") not in OWNER_INPUT_TOOLS:
    return None
  args = _request_args(block)
  op, kind = args.get("op"), args.get("kind")
  if op not in ("add", "update", "resolve", "withdraw", "list"):
    op = "unknown"
  if kind not in ("approval", "secret", "restart", "edit_mode"):
    kind = "question"
  return op, kind, request_failed(block)


def request_key(block: dict) -> str | None:
  """The request key an owner request call names, when its input shows it."""
  key = _request_args(block).get("key")
  return key if isinstance(key, str) else None


def with_resolution_prompts(messages: list[dict], *, db: Session, chat_id: str) -> list[dict]:
  """Pair expanded resolutions with the original prompt, never by key alone.

  Keys may be reused after closing. Match the exact answer, source and reason
  in this chat, dropping ambiguous matches. Compact groups have no raw steps,
  so ordinary collapsed reads need neither the query nor the prompt.
  """
  wanted = {}
  for i, message in enumerate(messages):
    blocks = message.get("blocks")
    if not isinstance(blocks, list):
      continue
    for j, block in enumerate(blocks):
      if (not isinstance(block, dict) or block.get("type") != "tool"
          or block.get("tool") not in OWNER_INPUT_TOOLS):
        continue
      args = _request_args(block)
      if args.get("op") != "resolve" or request_failed(block):
        continue
      fields = [args.get(name) for name in ("key", "source", "answer", "reason")]
      if all(isinstance(value, str) and value.strip() for value in fields):
        wanted[i, j] = tuple(value.strip() for value in fields)
  if not wanted:
    return messages

  prompts = {}
  for row in db.query(OwnerInputRequest).filter(
    OwnerInputRequest.chat_id == chat_id, OwnerInputRequest.status == "answered",
    OwnerInputRequest.answered_by.in_(("agent:found", "agent:owner_message")),
    OwnerInputRequest.key.in_({key[0] for key in wanted.values()}),
  ):
    key = (row.key, row.answered_by.removeprefix("agent:"), (row.answer_json or {}).get("text"),
           (row.outcome_json or {}).get("reason"))
    prompts[key] = None if key in prompts else row.spec_json.get("prompt")

  result = list(messages)
  for (i, j), key in wanted.items():
    if prompt := prompts.get(key):
      if result[i] is messages[i]:
        result[i] = {**messages[i], "blocks": list(messages[i]["blocks"])}
      blocks = result[i]["blocks"]
      blocks[j] = {**blocks[j], "resolution_prompt": prompt}
  return result
