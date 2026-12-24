"""Shared tool-input summarizer used by SSE event builders.

`claude_events.py` (used by the Claude SDK path) emits `tool_input`
events whose `input` field is a short human-readable summary of the
tool call's arguments. Keeping the summary logic in one place means a
future tool addition or format tweak only needs to land here.
"""

import json
from typing import Any


OWNER_INPUT_TOOLS = ("mobius_control:owner_input", "mcp__mobius_control__owner_input")


def summarize_tool_input(tool: str, inp: dict[str, Any]) -> str:
  """Returns a short human-readable summary of a tool's input."""
  if not isinstance(inp, dict):
    return str(inp)[:200] if inp else ""
  if tool in OWNER_INPUT_TOOLS and inp.get("op") == "resolve":
    # The generic 60-character clips lose the answer and its attribution.
    limits = {"op": 10, "key": 80, "source": 16, "answer": 2000, "reason": 500}
    return json.dumps({k: _clip(inp[k], limit) for k, limit in limits.items()
                       if isinstance(inp.get(k), str)}, ensure_ascii=False)
  helper_tool = _mobius_helper_tool(tool)
  if helper_tool == "spawn_agent":
    return str(inp.get("name") or "")[:120]
  if helper_tool == "list_agents" and inp.get("peers") is True:
    # Peer discovery, not one of this chat's helpers.
    return "peers=true"
  if helper_tool is not None:
    return str(inp.get("helper") or "")[:120]
  if tool == "Bash":
    return inp.get("command", "")
  if tool == "shell":
    return inp.get("cmd", "") or inp.get("command", "")
  if tool in ("Read", "Glob"):
    return inp.get("file_path", "") or inp.get("pattern", "")
  if tool in ("Write", "Edit"):
    return inp.get("file_path", "")
  if tool == "apply_patch":
    patch = inp.get("patch", "")
    if isinstance(patch, str) and patch:
      first_line = patch.splitlines()[0] if patch.splitlines() else patch
      return first_line[:200]
    return ""
  if tool == "Grep":
    return inp.get("pattern", "")
  if tool == "WebSearch":
    return inp.get("query", "")
  if tool == "WebFetch":
    url = inp.get("url", "")
    return url[:80] + ("..." if len(url) > 80 else "")
  if tool == "TodoWrite":
    todos = inp.get("todos", [])
    if isinstance(todos, list) and todos:
      first = todos[0]
      if isinstance(first, dict):
        content = first.get("content", "")
        if content:
          return str(content)
      return f"{len(todos)} todo(s)"
    return "0 todo(s)"
  if tool in ("AskUserQuestion", "request_user_input"):
    questions = inp.get("questions", [])
    if isinstance(questions, list) and questions:
      first = questions[0]
      if isinstance(first, dict):
        return (
          first.get("question", "")
          or first.get("text", "")
          or first.get("header", "")
        )
    return ""
  if tool == "update_plan":
    explanation = inp.get("explanation", "")
    if explanation:
      return str(explanation)
    plan = inp.get("plan", [])
    if isinstance(plan, list):
      return f"{len(plan)} step(s)"
    return ""
  if inp:
    # Each value is clipped visibly so a reader (and the shell's row title)
    # never mistakes a cut value for the whole one.
    return ", ".join(
      f"{k}={_clip(str(v), 60)}" for k, v in inp.items()
    )[:200]
  return ""


def _clip(text: str, limit: int) -> str:
  return text if len(text) <= limit else text[:limit].rstrip() + "…"


_HELPER_TOOLS = frozenset({"spawn_agent", "message_agent", "stop_agent", "list_agents"})


def _mobius_helper_tool(tool: str) -> str | None:
  """The bare Möbius helper tool name, as Claude or Codex reports it."""
  for prefix in ("mcp__mobius_control__", "mobius_control:"):
    if isinstance(tool, str) and tool.startswith(prefix):
      bare = tool[len(prefix):]
      return bare if bare in _HELPER_TOOLS else None
  return None
