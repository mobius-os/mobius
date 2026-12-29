"""What of an agent's message someone other than its owner is shown."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app import reply_view

SHELL = Path(__file__).resolve().parents[2] / "frontend" / "src" / "components" / "ChatView"
TEXT = {"type": "text", "content": "Tuesday at nine."}
READ = {"type": "tool", "tool": "Read", "input": "/data/private/diary.md", "output": "secret", "tool_use_id": "t1"}
THOUGHT = {"type": "thinking", "content": "secret"}
SAVED = {"type": "tool", "tool": "mcp__mobius_control__memory_remember", "input": "secret", "routine": True}

CLOSED = {"type": "tool", "tool": "mcp__mobius_control__update_goal", "input": "secret"}


@pytest.mark.parametrize("items,shown", [
  ([THOUGHT, READ, TEXT, READ, READ, TEXT], [{"type": "work"}, TEXT, {"type": "work"}, TEXT]),
  # Only thought or kept its records: what was said before may be the answer.
  ([TEXT, THOUGHT, SAVED, TEXT], [TEXT, {"type": "work", "minor": True}, TEXT]),
  # Closing its Goal, with the mark the chat keeps of that.
  ([TEXT, CLOSED, {"type": "goal_history", "summary": {"objective": "secret"}}, TEXT],
   [TEXT, {"type": "work", "minor": True}, TEXT]),
  ([SAVED, READ], [{"type": "work"}]),
  ([READ, SAVED], [{"type": "work"}]),
  # A saved run of steps, a kind nobody listed, and what isn't a block at all.
  ([{"type": "activity", "entries": [{"item": THOUGHT}, {"item": READ}], "tool_count": 9}], [{"type": "work"}]),
  ([{"type": "activity", "entries": [{"item": THOUGHT}]}], [{"type": "work", "minor": True}]),
  ([{"type": "added_later", "content": "secret"}, None], [{"type": "work"}]),
  ([{"type": "tool", "tool": "Notes", "routine": True}], [{"type": "work", "minor": True}]),
])
def test_a_run_of_steps_is_one_marker(items, shown):
  assert reply_view.blocks(items) == shown


def test_a_shown_cards_own_call_is_no_step():
  card = {"type": "question", "question_id": "q1", "questions": [{"question": "Which day?"}]}
  call = {"type": "tool", "tool": "AskUserQuestion", "input": "Which day?", "tool_use_id": "t2"}
  assert reply_view.blocks([TEXT, call, card]) == [TEXT, card]


def test_a_call_the_owner_sees_beside_the_folded_work_is_minor():
  """It says no more about the words before it to one reader than the other."""
  moments = json.loads((Path(__file__).parent / "fixtures" / "reply_moments.json").read_text())
  for call in moments["stand_alone"]:
    assert reply_view.blocks([TEXT, {"type": "tool", **call}, TEXT])[1] == {"type": "work", "minor": True}, call


def test_the_shell_and_the_server_name_the_same_bookkeeping():
  """The owner's screen judges a step by its kind, someone else's by ``minor``,
  so both have to know the same kinds."""
  kinds = set(re.findall(r"'(\w+)'", re.search(
    r"const BOOKKEEPING = new Set\(\[(.*?)\]\)", (SHELL / "activityGrouping.js").read_text(), re.S)[1]))
  tools = re.search(r"const CONTROL_TOOLS = new Map\(\[(.*?)\n\]\)", (SHELL / "toolActivityLabel.js").read_text(), re.S)[1]
  named = {tool for tool, kind in re.findall(r"\['(\w+)', '(\w+)'\]", tools) if kind in kinds}
  assert named == reply_view._MINOR_TOOLS
  assert kinds - {kind for _, kind in re.findall(r"\['(\w+)', '(\w+)'\]", tools)} == {"TodoWrite"}
