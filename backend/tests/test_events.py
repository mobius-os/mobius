"""Tests for event processing (events.py)."""

import copy
from typing import get_args

from app.chat import _ChatEventSink
from app.events import (
  EventType,
  blocks_have_renderable_content,
  build_assistant_message,
  finalize_blocks,
  process_event,
  tool_output_exit_code,
)
from app.tool_sources import MAX_TOOL_SOURCES


def test_text_event_creates_block():
  blocks = []
  changed = process_event({"type": "text", "content": "hello"}, blocks)
  assert changed
  assert blocks == [{"type": "text", "content": "hello"}]


def test_tool_output_exit_code_unwraps_common_nested_envelopes():
  output = '{"result":"{\\"exit_code\\":1,\\"stderr\\":\\"failed\\"}"}'
  assert tool_output_exit_code(output) == 1


def test_text_events_concatenate():
  blocks = []
  process_event({"type": "text", "content": "hello "}, blocks)
  process_event({"type": "text", "content": "world"}, blocks)
  assert len(blocks) == 1
  assert blocks[0]["content"] == "hello world"


def test_text_final_repairs_truncated_stream():
  # A dropped delta left the persisted text truncated ("I "); the authoritative
  # text_final replaces it with the complete text (not append — no doubling).
  blocks = []
  process_event({"type": "text", "content": "I "}, blocks)
  process_event({"type": "text_final", "content": "I am here."}, blocks)
  assert len(blocks) == 1
  assert blocks[0] == {"type": "text", "content": "I am here."}


def test_text_final_idempotent_when_nothing_lost():
  blocks = []
  process_event({"type": "text", "content": "hello world"}, blocks)
  changed = process_event(
    {"type": "text_final", "content": "hello world"}, blocks
  )
  assert changed is False
  assert blocks == [{"type": "text", "content": "hello world"}]


def test_text_final_replaces_only_trailing_text_item():
  # text, tool, text ordering — text_final for the second item replaces the
  # trailing text block, leaving the first text and the tool intact.
  blocks = []
  process_event({"type": "text", "content": "first"}, blocks)
  process_event({"type": "tool_start", "tool": "Bash", "input": "ls"}, blocks)
  process_event({"type": "text", "content": "seco"}, blocks)
  process_event({"type": "text_final", "content": "second"}, blocks)
  assert [b["type"] for b in blocks] == ["text", "tool", "text"]
  assert blocks[0]["content"] == "first"
  assert blocks[2]["content"] == "second"


def test_text_final_materialises_when_all_deltas_lost():
  # Every delta for the item was dropped, so there's no trailing text block —
  # the authoritative text is materialised as a new block rather than lost.
  blocks = []
  process_event({"type": "tool_start", "tool": "Bash", "input": "ls"}, blocks)
  process_event({"type": "tool_end"}, blocks)
  process_event({"type": "text_final", "content": "recovered text"}, blocks)
  assert blocks[-1] == {"type": "text", "content": "recovered text"}


def test_text_final_replaces_pending_boundary():
  # A text_boundary awaiting text, then text_final — the boundary becomes the
  # authoritative text block.
  blocks = [{"type": "text", "content": "a"}, {"type": "text_boundary"}]
  process_event({"type": "text_final", "content": "b"}, blocks)
  assert blocks == [
    {"type": "text", "content": "a"},
    {"type": "text", "content": "b"},
  ]


def test_text_final_empty_is_noop():
  blocks = [{"type": "text", "content": "kept"}]
  changed = process_event({"type": "text_final", "content": ""}, blocks)
  assert changed is False
  assert blocks == [{"type": "text", "content": "kept"}]


def test_distinct_final_only_items_survive_replay_without_deltas_or_boundaries():
  blocks = []
  for identity, content in (("one", "First."), ("two", "Second."), ("one", "First.")):
    process_event({"type": "text_final", "content": content,
                   "text_item_id": identity}, blocks)
  assert blocks == [
    {"type": "text", "content": "First.", "text_item_id": "one"},
    {"type": "text", "content": "Second.", "text_item_id": "two"},
  ]


def test_distinct_final_items_are_not_deduplicated_by_equal_text():
  blocks = []
  for identity in ("one", "two"):
    assert process_event({"type": "text_final", "content": "Same.",
                          "text_item_id": identity}, blocks)
  assert len(blocks) == 2


def test_final_adopts_identity_when_repairing_anonymous_trailing_text():
  for prefix in ("Fin", "Final."):
    blocks = [{"type": "text", "content": prefix}]
    final = {"type": "text_final", "content": "Final.", "text_item_id": "one"}
    assert process_event(final, blocks)
    assert blocks == [{"type": "text", "content": "Final.", "text_item_id": "one"}]
    assert process_event(final, blocks) is False


def test_final_boundary_preserves_identity_for_later_replay():
  blocks = [{"type": "text_boundary"}]
  final = {"type": "text_final", "content": "First.", "text_item_id": "one"}
  assert process_event(final, blocks)
  process_event({"type": "text_final", "content": "Second.", "text_item_id": "two"}, blocks)
  assert process_event(final, blocks) is False
  assert [block["content"] for block in blocks] == ["First.", "Second."]


def test_anonymous_final_keeps_legacy_trailing_repair_and_known_identity():
  blocks = [{"type": "text", "content": "Fin", "text_item_id": "one"}]
  assert process_event({"type": "text_final", "content": "Final."}, blocks)
  assert blocks == [{"type": "text", "content": "Final.", "text_item_id": "one"}]


def test_text_item_continues_before_interleaved_live_question():
  blocks = []
  process_event({
    "type": "text", "content": "Build it",
    "text_item_id": "msg-1",
  }, blocks)
  process_event({
    "type": "question", "question_id": "q-1",
    "questions": [{"question": "Proceed?"}],
  }, blocks)
  process_event({
    "type": "text", "content": " safely",
    "text_item_id": "msg-1",
  }, blocks)
  process_event({
    "type": "text_final", "content": "Build it safely",
    "text_item_id": "msg-1",
  }, blocks)

  assert [block["type"] for block in blocks] == ["text", "question"]
  assert blocks[0]["content"] == "Build it safely"
  assert blocks[-1]["question_id"] == "q-1"
  persisted = build_assistant_message(blocks)
  assert "text_item_id" not in persisted["blocks"][0]


def test_text_final_repairs_legacy_prefix_question_suffix_replay():
  blocks = [
    {"type": "text", "content": "Build it"},
    {"type": "question", "question_id": "q-1", "questions": []},
    {"type": "text", "content": " safely"},
  ]
  process_event({
    "type": "text_final", "content": "Build it safely",
  }, blocks)

  assert blocks == [
    {"type": "text", "content": "Build it safely"},
    {"type": "question", "question_id": "q-1", "questions": []},
  ]


def test_text_final_repairs_prefix_question_with_mismatched_item_identity():
  # Observed with Codex request_user_input: the deltas carried one item id,
  # the question interrupted after a prefix, and the authoritative completion
  # carried a different id. The full text belongs before the still-open card.
  blocks = []
  process_event({
    "type": "text", "content": "Review res",
    "text_item_id": "delta-item",
  }, blocks)
  process_event({
    "type": "question", "question_id": "q-1",
    "questions": [{"question": "Harden it?"}],
  }, blocks)
  process_event({
    "type": "text_final", "content": "Review result",
    "text_item_id": "completed-item",
  }, blocks)

  assert [block["type"] for block in blocks] == ["text", "question"]
  assert blocks[0]["content"] == "Review result"
  assert blocks[-1]["question_id"] == "q-1"


def test_text_final_does_not_rewrite_an_answered_question_boundary():
  blocks = [
    {"type": "text", "content": "Before"},
    {"type": "question", "question_id": "q-1", "questions": [],
     "answers": {"Proceed?": "Yes"}},
  ]
  process_event({"type": "text_final", "content": "Before and after"}, blocks)

  assert [block["type"] for block in blocks] == ["text", "question", "text"]
  assert blocks[0]["content"] == "Before"
  assert blocks[-1]["content"] == "Before and after"


def test_tool_start_creates_block():
  blocks = []
  process_event({"type": "tool_start", "tool": "Bash", "input": "ls"}, blocks)
  assert blocks[0] == {
    "type": "tool", "tool": "Bash", "input": "ls",
    "output": "", "status": "running",
  }


def test_tool_end_marks_done():
  blocks = [{"type": "tool", "tool": "Bash", "input": "ls",
             "output": "", "status": "running"}]
  process_event({"type": "tool_end"}, blocks)
  assert blocks[0]["status"] == "done"


def test_image_view_end_persists_content_binding_only_on_own_tool():
  blocks = [
    {"type": "tool", "tool": "ViewImage", "status": "running", "tool_use_id": "image"},
    {"type": "tool", "tool": "Bash", "status": "running", "tool_use_id": "shell"},
  ]
  digest = "a" * 64
  process_event({
    "type": "tool_end", "tool_use_id": "image", "viewed_image_sha256": digest,
  }, blocks)
  assert blocks[0]["viewed_image_sha256"] == digest
  assert "viewed_image_sha256" not in blocks[1]
  process_event({
    "type": "tool_end", "tool_use_id": "shell", "viewed_image_sha256": digest,
  }, blocks)
  assert "viewed_image_sha256" not in blocks[1]


def test_tool_output_and_end_match_batched_tools_by_id():
  blocks = [
    {"type": "tool", "tool": "WebSearch", "input": "first",
     "output": "", "status": "running", "tool_use_id": "first"},
    {"type": "tool", "tool": "WebSearch", "input": "second",
     "output": "", "status": "running", "tool_use_id": "second"},
  ]

  assert process_event({
    "type": "tool_output", "content": "first result",
    "tool_use_id": "first",
  }, blocks)
  assert process_event({
    "type": "tool_end", "tool_use_id": "first",
  }, blocks)

  assert blocks[0]["output"] == "first result"
  assert blocks[0]["status"] == "done"
  assert blocks[1]["output"] == ""
  assert blocks[1]["status"] == "running"


def test_explicit_unknown_tool_id_never_corrupts_a_batch():
  blocks = [
    {"type": "tool", "tool": "Bash", "output": "", "status": "running",
     "tool_use_id": "a"},
    {"type": "tool", "tool": "Bash", "output": "", "status": "running",
     "tool_use_id": "b"},
  ]

  assert process_event({
    "type": "tool_output", "content": "wrong", "tool_use_id": "missing",
  }, blocks) is False
  assert process_event({
    "type": "tool_end", "tool_use_id": "missing",
  }, blocks) is False
  assert [block["output"] for block in blocks] == ["", ""]
  assert [block["status"] for block in blocks] == ["running", "running"]


def test_skill_loaded_stamps_skill_onto_skill_tool_block():
  """A native Skill tool keeps the exact name and shared read receipt."""
  blocks = [
    {"type": "tool", "tool": "Skill", "input": "humanizer",
     "output": "", "status": "running"},
  ]
  changed = process_event(
    {"type": "skill_loaded", "skill": "humanizer"}, blocks,
  )
  assert changed
  assert blocks[0]["skill"] == "humanizer"
  assert blocks[0]["skills"] == ["humanizer"]


def test_skill_loaded_attaches_to_the_running_read_tool_and_dedupes():
  """Read-based loads survive even though providers rarely use Skill."""
  blocks = [{"type": "tool", "tool": "Read", "input": "skill.md",
             "output": "", "status": "running", "tool_use_id": "read-1"}]
  changed = process_event(
    {"type": "skill_loaded", "skill": "humanizer",
     "tool_use_id": "read-1"}, blocks,
  )
  assert changed
  assert blocks[0]["skills"] == ["humanizer"]

  process_event({"type": "skill_loaded", "skill": "humanizer",
                 "tool_use_id": "read-1"}, blocks)
  process_event({"type": "skill_loaded", "skill": "theming",
                 "tool_use_id": "read-1"}, blocks)
  assert blocks[0]["skills"] == ["humanizer", "theming"]


def test_skill_loaded_targets_its_parallel_read_by_id():
  blocks = [
    {"type": "tool", "tool": "Read", "status": "running",
     "tool_use_id": "read-1"},
    {"type": "tool", "tool": "Read", "status": "running",
     "tool_use_id": "read-2"},
  ]
  process_event({"type": "skill_loaded", "skill": "memory",
                 "tool_use_id": "read-1"}, blocks)
  assert blocks[0]["skills"] == ["memory"]
  assert "skills" not in blocks[1]


def test_skill_loaded_without_an_owning_tool_appends_visible_fallback():
  blocks = []
  changed = process_event(
    {"type": "skill_loaded", "skill": "humanizer"}, blocks,
  )
  assert changed
  assert blocks == [{
    "type": "tool", "tool": "Skill", "skill": "humanizer",
    "skills": ["humanizer"],
    "input": "", "output": "", "status": "done",
  }]


def test_skill_loaded_empty_name_is_noop():
  blocks = [{"type": "tool", "tool": "Skill", "input": "",
             "output": "", "status": "running"}]
  changed = process_event({"type": "skill_loaded", "skill": ""}, blocks)
  assert changed is False
  assert "skill" not in blocks[0]


def test_task_start_enriches_matching_task_block():
  """task_start stamps a running subagent entry on the Task tool block matched
  by tool_use_id, in the frozen {task_id: {description, status, summary}} shape
  (card 247)."""
  blocks = [
    {"type": "tool", "tool": "Task", "input": "review the diff",
     "output": "", "status": "running", "tool_use_id": "toolu_1"},
  ]
  changed = process_event({
    "type": "task_start", "task_id": "task_A", "tool_use_id": "toolu_1",
    "description": "Review the diff for races", "task_type": "general",
  }, blocks)
  assert changed
  helper = blocks[0]["subagent"]["task_A"]
  assert helper["description"] == "Review the diff for races"
  # The kind survives reload so the row knows it has a conversation to open.
  assert helper["task_type"] == "general"
  assert helper["status"] == "running"
  assert helper["summary"] is None
  assert isinstance(helper["startedAt"], int)
  assert helper["startedAt"] > 0


def test_task_done_updates_status_and_summary_on_same_block():
  """task_done flips the entry to its terminal status and lands the summary,
  keeping the description task_start set."""
  blocks = [
    {"type": "tool", "tool": "Task", "input": "review the diff",
     "output": "", "status": "running", "tool_use_id": "toolu_1"},
  ]
  process_event({
    "type": "task_start", "task_id": "task_A", "tool_use_id": "toolu_1",
    "description": "Review the diff for races",
  }, blocks)
  started_at = blocks[0]["subagent"]["task_A"]["startedAt"]
  changed = process_event({
    "type": "task_done", "task_id": "task_A", "tool_use_id": "toolu_1",
    "status": "done", "summary": "Found one race in the queue drain.",
  }, blocks)
  assert changed
  helper = blocks[0]["subagent"]["task_A"]
  assert helper == {
    "description": "Review the diff for races",
    "status": "done",
    "summary": "Found one race in the queue drain.",
    "startedAt": started_at,
  }


def test_task_done_completed_normalized_to_done():
  """The SDK reports success as "completed"; the persisted block stores the
  canonical "done" so a reloaded chat renders the same dot the live reducer
  does (SubagentChips maps anything not running/done to the FAILED dot)."""
  blocks = [
    {"type": "tool", "tool": "Task", "input": "compute",
     "output": "", "status": "running", "tool_use_id": "toolu_c"},
  ]
  process_event({
    "type": "task_start", "task_id": "task_C", "tool_use_id": "toolu_c",
    "description": "Compute 17*23",
  }, blocks)
  process_event({
    "type": "task_done", "task_id": "task_C", "tool_use_id": "toolu_c",
    "status": "completed", "summary": "391",
  }, blocks)
  assert blocks[0]["subagent"]["task_C"]["status"] == "done"


def test_task_start_after_done_does_not_downgrade():
  """A re-delivered task_start (catch-up replay / out-of-order) must not reopen
  an already-terminal helper as running — mirrors the frontend reducer."""
  blocks = [
    {"type": "tool", "tool": "Task", "input": "compute",
     "output": "", "status": "running", "tool_use_id": "toolu_d"},
  ]
  process_event({
    "type": "task_done", "task_id": "task_D", "tool_use_id": "toolu_d",
    "status": "completed", "summary": "done",
  }, blocks)
  process_event({
    "type": "task_start", "task_id": "task_D", "tool_use_id": "toolu_d",
    "description": "late start",
  }, blocks)
  assert blocks[0]["subagent"]["task_D"]["status"] == "done"


def test_task_done_null_tool_use_id_routes_by_task_id():
  """A task stopped via TaskStop reports "killed" as a task_done with
  tool_use_id null; persistence must still flip the helper (found by task_id)
  from running to killed, not leave it running forever."""
  blocks = [
    {"type": "tool", "tool": "Agent", "input": "job",
     "output": "", "status": "running", "tool_use_id": "toolu_k"},
  ]
  process_event({
    "type": "task_start", "task_id": "task_K", "tool_use_id": "toolu_k",
    "description": "long job",
  }, blocks)
  changed = process_event({
    "type": "task_done", "task_id": "task_K", "tool_use_id": None,
    "status": "killed", "summary": None,
  }, blocks)
  assert changed
  assert blocks[0]["subagent"]["task_K"]["status"] == "killed"


def test_task_done_killed_status_persists():
  """A task stopped via TaskStop reports "killed"; the terminal status persists
  verbatim (not normalized to done)."""
  blocks = [
    {"type": "tool", "tool": "Task", "input": "long job",
     "output": "", "status": "running", "tool_use_id": "toolu_9"},
  ]
  process_event({
    "type": "task_start", "task_id": "task_K", "tool_use_id": "toolu_9",
    "description": "Long job",
  }, blocks)
  changed = process_event({
    "type": "task_done", "task_id": "task_K", "tool_use_id": "toolu_9",
    "status": "killed", "summary": None,
  }, blocks)
  assert changed
  assert blocks[0]["subagent"]["task_K"]["status"] == "killed"
  assert blocks[0]["subagent"]["task_K"]["summary"] is None


def test_task_done_without_prior_start_still_records_terminal_entry():
  """task_done arriving with no matching task_start (start dropped) still
  materializes a full frozen-shape entry so the chip is not left half-built."""
  blocks = [
    {"type": "tool", "tool": "Task", "input": "job",
     "output": "", "status": "running", "tool_use_id": "toolu_5"},
  ]
  changed = process_event({
    "type": "task_done", "task_id": "task_B", "tool_use_id": "toolu_5",
    "status": "failed", "summary": "boom",
  }, blocks)
  assert changed
  helper = blocks[0]["subagent"]["task_B"]
  assert helper["description"] == ""
  assert helper["status"] == "failed"
  assert helper["summary"] == "boom"
  assert isinstance(helper["startedAt"], int)


def test_task_event_unknown_tool_use_id_is_noop():
  """No tool block matches the tool_use_id → no enrichment, no phantom block."""
  blocks = [
    {"type": "tool", "tool": "Task", "input": "job",
     "output": "", "status": "running", "tool_use_id": "toolu_1"},
  ]
  changed = process_event({
    "type": "task_start", "task_id": "task_X", "tool_use_id": "toolu_MISSING",
    "description": "orphan",
  }, blocks)
  assert changed is False
  assert "subagent" not in blocks[0]
  assert len(blocks) == 1


def test_task_progress_is_live_only_no_persist():
  """task_progress never persists — it returns False so no transcript save is
  triggered and it stamps nothing on the block."""
  blocks = [
    {"type": "tool", "tool": "Task", "input": "job",
     "output": "", "status": "running", "tool_use_id": "toolu_1"},
  ]
  changed = process_event({
    "type": "task_progress", "task_id": "task_A", "tool_use_id": "toolu_1",
    "last_tool_name": "Read", "usage": {"input_tokens": 10},
  }, blocks)
  assert changed is False
  assert "subagent" not in blocks[0]


def test_tool_output_fills_last_running():
  blocks = [
    {"type": "tool", "tool": "Bash", "input": "ls",
     "output": "", "status": "done"},
    {"type": "tool", "tool": "Read", "input": "file.py",
     "output": "", "status": "running"},
  ]
  process_event({"type": "tool_output", "content": "file contents"}, blocks)
  assert blocks[0]["output"] == ""
  assert blocks[1]["output"] == "file contents"


def test_tool_sources_attach_to_most_recent_websearch_tool():
  blocks = [
    {"type": "tool", "tool": "WebSearch", "input": "old",
     "output": "", "status": "done"},
    {"type": "tool", "tool": "WebSearch", "input": "new",
     "output": "", "status": "running"},
  ]
  sources = [{
    "title": "Example",
    "url": "https://example.com/page",
    "snippet": "Result text",
  }]

  changed = process_event(
    {"type": "tool_sources", "sources": sources}, blocks,
  )

  assert changed
  assert "sources" not in blocks[0]
  assert blocks[1]["sources"] == sources


def test_tool_input_backfill_matches_by_id_across_batched_searches():
  """Codex backfills a WebSearch query at completion, when several searches
  can be in flight. Matching by tool_use_id targets the right block; the
  legacy id-less path keeps the earliest-input-less fallback."""
  blocks = [
    {"type": "tool", "tool": "WebSearch", "input": "", "tool_use_id": "s1"},
    {"type": "tool", "tool": "WebSearch", "input": "", "tool_use_id": "s2"},
  ]
  assert process_event(
    {"type": "tool_input", "input": "query two", "tool_use_id": "s2"}, blocks)
  assert process_event(
    {"type": "tool_input", "input": "query one", "tool_use_id": "s1"}, blocks)
  assert blocks[0]["input"] == "query one"
  assert blocks[1]["input"] == "query two"


def test_tool_input_without_id_uses_earliest_inputless_block():
  """The Claude assistant-event path carries no id and lists tools in
  creation order, so the earliest input-less block wins."""
  blocks = [
    {"type": "tool", "tool": "Bash", "input": "ls"},
    {"type": "tool", "tool": "Read", "input": ""},
  ]
  assert process_event({"type": "tool_input", "input": "path.py"}, blocks)
  assert blocks[0]["input"] == "ls"
  assert blocks[1]["input"] == "path.py"


def test_late_tool_input_id_does_not_adopt_a_completed_legacy_block():
  blocks = [{
    "type": "tool", "tool": "WebSearch", "input": "", "output": "",
    "status": "done",
  }]

  assert process_event({
    "type": "tool_input", "input": "wrong", "tool_use_id": "missing",
  }, blocks) is False
  assert blocks[0]["input"] == ""
  assert "tool_use_id" not in blocks[0]


def test_batched_websearch_keeps_each_search_own_sources():
  """A turn can run several WebSearch calls in ONE batch, so every
  tool_sources event arrives while the LAST search block is trailing.
  Matching by position alone landed them all on that one block, each
  overwriting the previous, and only the final search's sources survived."""
  blocks = [
    {"type": "tool", "tool": "WebSearch", "input": "query A",
     "output": "", "status": "done", "tool_use_id": "toolu_a"},
    {"type": "tool", "tool": "WebSearch", "input": "query B",
     "output": "", "status": "done", "tool_use_id": "toolu_b"},
  ]
  sources_a = [{"title": "A", "url": "https://a.example/1"}]
  sources_b = [{"title": "B", "url": "https://b.example/2"}]

  assert process_event(
    {"type": "tool_sources", "sources": sources_a, "tool_use_id": "toolu_a"},
    blocks,
  )
  assert process_event(
    {"type": "tool_sources", "sources": sources_b, "tool_use_id": "toolu_b"},
    blocks,
  )

  assert blocks[0]["sources"] == sources_a
  assert blocks[1]["sources"] == sources_b


def test_tool_sources_merges_and_dedupes_on_replay():
  """The catch-up burst replays every event from the start of the turn, so
  applying the same event twice must not duplicate a source."""
  blocks = [{"type": "tool", "tool": "WebSearch", "input": "q",
             "output": "", "status": "done", "tool_use_id": "toolu_a"}]
  event = {
    "type": "tool_sources",
    "tool_use_id": "toolu_a",
    "sources": [{"title": "A", "url": "https://a.example/1"}],
  }

  process_event(event, blocks)
  process_event(event, blocks)

  assert blocks[0]["sources"] == [{"title": "A", "url": "https://a.example/1"}]


def test_tool_sources_keep_order_and_enrich_a_weak_duplicate():
  url = "https://a.example/1"
  blocks = [{"type": "tool", "tool": "WebSearch", "input": "q",
             "output": "", "status": "running", "tool_use_id": "toolu_a"}]
  process_event({
    "type": "tool_sources", "tool_use_id": "toolu_a",
    "sources": [{"url": url}],
  }, blocks)
  process_event({
    "type": "tool_sources", "tool_use_id": "toolu_a",
    "sources": [{"title": "A", "url": url, "snippet": "context"}],
  }, blocks)

  assert blocks[0]["sources"] == [{
    "title": "A", "url": url, "snippet": "context",
  }]


def test_tool_sources_are_bounded_on_wire_and_in_persisted_blocks():
  blocks: list[dict] = []
  process_event({
    "type": "tool_start", "tool": "WebSearch", "tool_use_id": "search",
  }, blocks)
  event = {
    "type": "tool_sources", "tool_use_id": "search",
    "sources": [{
      "title": f"Source {i}", "url": f"https://example.com/{i}",
    } for i in range(MAX_TOOL_SOURCES + 50)],
  }

  assert process_event(event, blocks)
  persisted = build_assistant_message(blocks)

  assert len(event["sources"]) == MAX_TOOL_SOURCES
  assert persisted["blocks"][0]["sources"] == event["sources"]


def test_tool_sources_without_id_keeps_last_websearch_fallback():
  """Transcripts recorded before the id was carried must still render."""
  blocks = [
    {"type": "tool", "tool": "WebSearch", "input": "old",
     "output": "", "status": "done"},
    {"type": "tool", "tool": "WebSearch", "input": "new",
     "output": "", "status": "running"},
  ]
  sources = [{"title": "E", "url": "https://example.com/page"}]

  assert process_event({"type": "tool_sources", "sources": sources}, blocks)
  assert "sources" not in blocks[0]
  assert blocks[1]["sources"] == sources


def test_tool_sources_noop_without_matching_block_or_sources():
  blocks = [{"type": "tool", "tool": "Bash", "input": "ls",
             "output": "", "status": "running"}]

  assert process_event({"type": "tool_sources", "sources": []}, blocks) is False
  assert process_event(
    {"type": "tool_sources", "sources": [{"url": "https://e.com"}]},
    blocks,
  ) is False
  assert "sources" not in blocks[0]


def test_tool_sources_id_never_falls_back_to_an_unrelated_tool():
  blocks = [
    {"type": "tool", "tool": "WebSearch", "tool_use_id": "search-1"},
    {"type": "tool", "tool": "Bash", "tool_use_id": "bash-1"},
  ]
  sources = [{"title": "E", "url": "https://example.com"}]

  assert process_event({
    "type": "tool_sources", "sources": sources, "tool_use_id": "bash-1",
  }, blocks) is False

  assert "sources" not in blocks[0]
  assert "sources" not in blocks[1]


def test_build_assistant_message():
  blocks = [
    {"type": "text", "content": "Here is the result:"},
    {"type": "tool", "tool": "Bash", "input": "ls",
     "output": "file.py", "status": "done"},
    {"type": "text", "content": "\nDone."},
  ]
  msg = build_assistant_message(blocks)
  assert msg["role"] == "assistant"
  assert msg["content"] == "Here is the result:\nDone."
  assert msg["blocks"] == blocks


def test_build_assistant_message_separates_distinct_text_blocks():
  blocks = [
    {"type": "text", "content": "I reverted the setting."},
    {"type": "text", "content": "Yes, the app is back."},
  ]
  msg = build_assistant_message(blocks)
  assert msg["content"] == "I reverted the setting.\n\nYes, the app is back."


def test_card_closing_message_is_reply_prose_at_the_card_position():
  """A card's closing message rides on its block and joins the searchable,
  compacted `content` exactly where a text block would; older cards add
  nothing."""
  blocks = [{"type": "text", "content": "Checked the release."}]
  process_event({
    "type": "question", "question_id": "card-1", "response_mode": "continuation",
    "questions": [{"question": "Ship it?"}],
    "message": "The build passed; **one** decision remains.",
  }, blocks)
  process_event({
    "type": "question", "question_id": "card-0",
    "questions": [{"question": "Older card?"}],
  }, blocks)
  assert blocks[1]["message"] == "The build passed; **one** decision remains."
  assert "message" not in blocks[2]
  msg = build_assistant_message(blocks)
  assert msg["content"] == (
    "Checked the release.\n\nThe build passed; **one** decision remains."
  )


def test_text_deltas_are_concatenated_exactly():
  blocks = []
  process_event({"type": "text", "content": "I reverted it."}, blocks)
  process_event({"type": "text", "content": "Yes, it works."}, blocks)
  assert blocks[0]["content"] == "I reverted it.Yes, it works."

  blocks = []
  process_event({"type": "text", "content": "Use `Foo."}, blocks)
  process_event({"type": "text", "content": "Bar`, U.S."}, blocks)
  process_event({"type": "text", "content": "A., or API:GET /v1."}, blocks)
  assert blocks[0]["content"] == "Use `Foo.Bar`, U.S.A., or API:GET /v1."


def test_thinking_events_coalesce_with_duration():
  blocks = []
  process_event({"type": "thinking", "content": "plan ", "ts": 1000}, blocks)
  process_event({"type": "thinking", "content": "then act", "ts": 2450}, blocks)

  assert len(blocks) == 1
  assert blocks[0]["type"] == "thinking"
  assert blocks[0]["content"] == "plan then act"
  assert blocks[0]["duration_ms"] == 1450

  msg = build_assistant_message(blocks)
  assert msg["content"] == ""
  assert msg["blocks"] == [{
    "type": "thinking",
    "content": "plan then act",
    "duration_ms": 1450,
  }]
  assert "_thinking_start_ts" in blocks[0]
  assert "_thinking_start_ts" not in msg["blocks"][0]


def test_thinking_segment_identity_preserves_semantic_paragraphs():
  blocks = []
  process_event({
    "type": "thinking", "content": "**Planning ", "ts": 1000,
    "segment_id": "summary:0",
  }, blocks)
  process_event({
    "type": "thinking", "content": "the fix**", "ts": 1100,
    "segment_id": "summary:0",
  }, blocks)
  process_event({
    "type": "thinking", "content": "**Writing tests**", "ts": 1200,
    "segment_id": "summary:1",
  }, blocks)

  assert blocks[0]["content"] == (
    "**Planning the fix**\n\n**Writing tests**"
  )
  assert blocks[0]["_thinking_segment_id"] == "summary:1"
  persisted = build_assistant_message(blocks)["blocks"][0]
  assert persisted["content"] == blocks[0]["content"]
  assert "_thinking_segment_id" not in persisted


def test_thinking_event_after_tool_starts_fresh_block():
  blocks = []
  process_event({"type": "thinking", "content": "first", "ts": 1000}, blocks)
  process_event({"type": "tool_start", "tool": "Bash", "input": "ls"}, blocks)
  process_event({"type": "thinking", "content": "second", "ts": 2000}, blocks)

  thinking_blocks = [b for b in blocks if b.get("type") == "thinking"]
  assert len(thinking_blocks) == 2
  assert [b["content"] for b in thinking_blocks] == ["first", "second"]
  assert [b["duration_ms"] for b in thinking_blocks] == [0, 0]


def test_context_compaction_is_a_persistent_thinking_boundary():
  blocks = []
  process_event({"type": "thinking", "content": "before", "ts": 1000}, blocks)
  changed = process_event({
    "type": "context_compacted",
    "provider": "codex",
    "trigger": "auto",
  }, blocks)
  process_event({"type": "thinking", "content": "after", "ts": 2000}, blocks)

  assert changed is True
  assert [block["type"] for block in blocks] == [
    "thinking", "context_compaction", "thinking",
  ]
  assert blocks[1] == {
    "type": "context_compaction",
    "provider": "codex",
    "trigger": "auto",
  }
  assert build_assistant_message(blocks)["blocks"][1] == blocks[1]


def test_a_compaction_runs_until_its_end_settles_the_same_block():
  blocks = []
  started = {"type": "context_compacting", "provider": "claude", "trigger": "auto"}
  assert process_event(started, blocks)
  assert blocks == [{
    "type": "context_compaction", "status": "running",
    "provider": "claude", "trigger": "auto",
  }]
  assert process_event({"type": "context_compacted", "provider": "claude"}, blocks)
  settled = {"type": "context_compaction", "provider": "claude", "trigger": "auto"}
  assert blocks == [settled]
  # A later compaction is its own marker; the first stays settled.
  process_event(started, blocks)
  assert blocks == [settled, {**settled, "status": "running"}]


def test_context_compaction_discards_untrusted_display_metadata():
  blocks = []
  process_event({
    "type": "context_compacted",
    "provider": "other",
    "trigger": "surprise",
    "summary": "provider-private text",
  }, blocks)

  assert blocks == [{"type": "context_compaction"}]


def test_thinking_survives_interleaved_bookkeeping():
  # Bookkeeping is transparent to thinking coalescing: a `context_usage` or
  # `done` event between thinking chunks still yields one block. Only a real new
  # content block (text/tool_start/…) splits it; closing on bookkeeping once
  # fragmented one reasoning pass into many "Thought for 1 second" blocks.
  blocks = []
  process_event({"type": "thinking", "content": "a", "ts": 1000}, blocks)
  process_event({"type": "context_usage", "input_tokens": 5}, blocks)
  process_event({"type": "queued_turn_starting"}, blocks)
  process_event({"type": "thinking", "content": "b", "ts": 1600}, blocks)

  thinking_blocks = [b for b in blocks if b.get("type") == "thinking"]
  assert len(thinking_blocks) == 1
  assert thinking_blocks[0]["content"] == "ab"
  assert thinking_blocks[0]["duration_ms"] == 600


def test_thinking_split_by_text_boundary_then_text():
  # The interrupting set is COMPLETE, not over-broad: a real text item between
  # two thinking passes still splits them (thinking, text, thinking).
  blocks = []
  process_event({"type": "thinking", "content": "before", "ts": 1000}, blocks)
  process_event({"type": "text_boundary"}, blocks)
  process_event({"type": "text", "content": "answer"}, blocks)
  process_event({"type": "thinking", "content": "after", "ts": 2000}, blocks)

  assert [b["type"] for b in blocks] == ["thinking", "text", "thinking"]
  assert [b["content"] for b in blocks] == ["before", "answer", "after"]


def test_finalize_blocks_keeps_thinking_and_strips_transients():
  blocks = []
  process_event({"type": "thinking", "content": "a", "ts": 1000}, blocks)
  process_event({"type": "thinking", "content": "b", "ts": 1600}, blocks)

  finalize_blocks(blocks)

  assert blocks == [{
    "type": "thinking",
    "content": "ab",
    "duration_ms": 600,
  }]


def test_finalize_blocks_completes_running_tools():
  blocks = [
    {"type": "tool", "tool": "Bash", "input": "ls",
     "output": "", "status": "running"},
    {"type": "text", "content": "partial"},
  ]
  finalize_blocks(blocks)
  assert blocks[0]["status"] == "done"


def test_finalize_blocks_drops_a_compaction_the_end_of_the_turn_cut_off():
  started = {"type": "context_compacting", "provider": "claude"}
  finished = {"type": "context_compacted", "provider": "claude"}
  pause = {"type": "error", "message": "Paused for a platform update."}
  settled = {"type": "context_compaction", "provider": "claude"}

  cut_off = []
  process_event(started, cut_off)
  assert not blocks_have_renderable_content(cut_off)
  process_event(pause, cut_off)
  finalize_blocks(cut_off)
  assert [block["type"] for block in cut_off] == ["error"]

  completed = []
  process_event(started, completed)
  process_event(finished, completed)
  process_event(pause, completed)
  finalize_blocks(completed)
  assert completed[0] == settled


def test_finalize_blocks_settles_a_compaction_later_work_proves_ended():
  blocks = []
  process_event({"type": "context_compacting", "provider": "claude"}, blocks)
  process_event({"type": "text", "content": "Carrying on."}, blocks)
  finalize_blocks(blocks)
  assert blocks[0] == {"type": "context_compaction", "provider": "claude"}


def test_question_event_creates_block():
  blocks = []
  questions = [
    {"question": "Color?", "header": "Prefs",
     "multiSelect": False, "options": [
       {"label": "Red", "description": "warm"},
       {"label": "Blue", "description": "cool"},
     ]},
  ]
  changed = process_event({"type": "question", "questions": questions}, blocks)
  assert changed
  assert blocks == [{"type": "question", "questions": questions}]


def test_approval_question_preserves_exact_action_identity():
  blocks = []
  questions = [{"question": "Restart?", "options": []}]
  process_event({
    "type": "question",
    "question_id": "approval-1",
    "response_mode": "continuation",
    "action_key": "platform:abc123:restart",
    "questions": questions,
  }, blocks)

  assert blocks == [{
    "type": "question",
    "questions": questions,
    "action_key": "platform:abc123:restart",
    "response_mode": "continuation",
    "question_id": "approval-1",
  }]


def test_question_coalesces_partial_then_full():
  """Partial question followed by full question replaces, not appends."""
  blocks = []
  partial = [{"question": "First?", "options": []}]
  full = [
    {"question": "First?", "options": [{"label": "A"}, {"label": "B"}]},
    {"question": "Second?", "options": [{"label": "X"}, {"label": "Y"}]},
  ]
  process_event({"type": "question", "questions": partial}, blocks)
  assert len(blocks) == 1
  assert len(blocks[0]["questions"]) == 1

  process_event({"type": "question", "questions": full}, blocks)
  assert len(blocks) == 1  # still one block, not two
  assert len(blocks[0]["questions"]) == 2
  assert blocks[0]["questions"][1]["question"] == "Second?"


def test_question_after_text_appends():
  """A brand-new question (no prior question block to match) appends."""
  blocks = [{"type": "text", "content": "hello"}]
  process_event({"type": "question", "questions": [{"question": "Q?"}]}, blocks)
  assert len(blocks) == 2
  assert blocks[0]["type"] == "text"
  assert blocks[1]["type"] == "question"


def test_question_partial_then_full_with_text_between_does_not_duplicate():
  """The user-visible duplicate-card bug: --include-partial-messages
  can deliver two partial events for the same AskUserQuestion call
  with a text token landing between them.  Dedup must match by
  identity (question id), not by 'is the last block a question'.
  """
  blocks = []
  partial = [{"id": "klix_scope", "question": "What change?", "options": []}]
  process_event({"type": "question", "questions": partial}, blocks)
  process_event({"type": "text", "content": "thinking..."}, blocks)
  full = [{
    "id": "klix_scope",
    "question": "What change?",
    "options": [{"label": "Fix"}, {"label": "Skip"}],
  }]
  process_event({"type": "question", "questions": full}, blocks)

  question_blocks = [b for b in blocks if b.get("type") == "question"]
  assert len(question_blocks) == 1, (
    f"expected one question block, got {len(question_blocks)}"
  )
  assert question_blocks[0]["questions"][0]["options"] == [
    {"label": "Fix"}, {"label": "Skip"},
  ]
  # Text block survives the coalesce, in its original position.
  assert any(b.get("type") == "text" for b in blocks)


def test_question_partial_then_full_matches_by_text_when_id_missing():
  """Fallback path: defensive runner that omits the SDK id still
  dedups by the first question's text.
  """
  blocks = []
  partial = [{"question": "Color?", "options": []}]
  process_event({"type": "question", "questions": partial}, blocks)
  process_event({"type": "tool_start", "tool": "Bash", "input": "ls"}, blocks)
  full = [{"question": "Color?", "options": [{"label": "Red"}]}]
  process_event({"type": "question", "questions": full}, blocks)

  question_blocks = [b for b in blocks if b.get("type") == "question"]
  assert len(question_blocks) == 1
  assert question_blocks[0]["questions"][0]["options"] == [{"label": "Red"}]


def test_question_different_ids_append_as_separate_blocks():
  """Two distinct AskUserQuestion calls (different ids) must remain
  separate blocks, even if a text block sits between them.
  """
  blocks = []
  q1 = [{"id": "scope", "question": "What change?", "options": []}]
  process_event({"type": "question", "questions": q1}, blocks)
  process_event({"type": "text", "content": "I see — next: "}, blocks)
  q2 = [{"id": "mode", "question": "Which mode?", "options": []}]
  process_event({"type": "question", "questions": q2}, blocks)

  question_blocks = [b for b in blocks if b.get("type") == "question"]
  assert len(question_blocks) == 2
  assert question_blocks[0]["questions"][0]["id"] == "scope"
  assert question_blocks[1]["questions"][0]["id"] == "mode"


def test_question_block_in_built_message():
  blocks = [
    {"type": "text", "content": "Let me ask:"},
    {"type": "question", "questions": [{"question": "Color?"}]},
  ]
  msg = build_assistant_message(blocks)
  assert msg["content"] == "Let me ask:"
  assert any(b["type"] == "question" for b in msg["blocks"])


def test_question_does_not_affect_tool_blocks():
  """A question event should not interfere with existing tool blocks."""
  blocks = [
    {"type": "tool", "tool": "Bash", "input": "ls",
     "output": "", "status": "running"},
  ]
  process_event(
    {"type": "question", "questions": [{"question": "Color?"}]},
    blocks,
  )
  assert len(blocks) == 2
  assert blocks[0]["status"] == "running"
  assert blocks[1]["type"] == "question"
  # tool_end still marks the running tool as done.
  process_event({"type": "tool_end"}, blocks)
  assert blocks[0]["status"] == "done"


def test_unknown_event_returns_false():
  blocks = []
  changed = process_event({"type": "unknown"}, blocks)
  assert not changed
  assert blocks == []


# --- error events (round-3 hardening) -------------------------------
# Error events must persist into the assistant transcript (so users
# see what went wrong on scroll-back), and consecutive errors must
# coalesce into one block (so a flaky run doesn't stack a wall of
# duplicate errors). The signature here is `process_event(event,
# blocks)` — not `(state, event)` — matching the rest of this file.


def test_process_error_event_appends_block():
  blocks = []
  changed = process_event({"type": "error", "message": "boom"}, blocks)
  assert changed
  assert any(
    b.get("type") == "error" and b.get("message") == "boom"
    for b in blocks
  )


def test_process_error_event_coalesces_duplicates():
  """Repeated error events collapse to one (no stacked blocks)."""
  blocks = [{"type": "text", "content": "partial"}]
  process_event({"type": "error", "message": "first"}, blocks)
  process_event({"type": "error", "message": "second"}, blocks)
  error_blocks = [b for b in blocks if b.get("type") == "error"]
  assert len(error_blocks) == 1
  assert error_blocks[0]["message"] == "second"
  # Text block preserved.
  assert any(b.get("type") == "text" for b in blocks)


def test_process_error_event_carries_whitelisted_extras_on_append():
  """The park/resume extras ride the error event onto the persisted block.

  The whitelist keeps restart/limit notes resumable and preserves the parked
  card before terminal persistence.
  """
  blocks = []
  process_event({
    "type": "error",
    "message": "rate limited",
    "resumable": True,
    "pause": {"kind": "usage_limit", "resets_at": "2026-07-11T01:40:00+00:00"},
  }, blocks)
  err = next(b for b in blocks if b.get("type") == "error")
  assert err["resumable"] is True
  assert err["pause"] == {
    "kind": "usage_limit", "resets_at": "2026-07-11T01:40:00+00:00",
  }


def test_restart_error_stays_before_unanswered_question_without_resume():
  blocks = [
    {"type": "text", "content": "I need one detail."},
    {
      "type": "question",
      "questions": [{"question": "Which color?"}],
    },
  ]
  event = {
    "type": "error",
    "message": "Paused for a platform update.",
    "resumable": True,
    "pause": {"kind": "restart"},
  }

  process_event(event, blocks)
  process_event(event, blocks)

  assert [block["type"] for block in blocks] == [
    "text", "error", "question",
  ]
  marker = blocks[1]
  assert marker["pause"] == {"kind": "restart"}
  assert not marker.get("resumable")


def test_process_error_event_extras_are_whitelist_only():
  """An unexpected event key must NOT leak into the durable transcript."""
  blocks = []
  process_event({
    "type": "error",
    "message": "boom",
    "resumable": True,
    "surprise_key": "nope",
  }, blocks)
  err = next(b for b in blocks if b.get("type") == "error")
  assert err["resumable"] is True
  assert "surprise_key" not in err


def test_process_error_event_coalesce_latest_event_wins():
  """Coalescing is latest-event-wins for the whitelisted extras: a later
  error event REPLACES the block's extras wholesale — keys it omits are
  removed. A park error followed by a different terminal error must degrade
  to a plain error, not keep rendering a stale "resets at …" card for a
  park that never got scheduled (or was superseded)."""
  blocks = []
  process_event({
    "type": "error",
    "message": "rate limited",
    "resumable": True,
    "pause": {"kind": "usage_limit", "resets_at": "2026-07-11T01:40:00+00:00"},
  }, blocks)
  process_event({
    "type": "error", "message": "final text", "resumable": True,
  }, blocks)
  error_blocks = [b for b in blocks if b.get("type") == "error"]
  assert len(error_blocks) == 1
  assert error_blocks[0]["message"] == "final text"
  # The follow-up carried `resumable` and nothing else: pause descriptor gone.
  assert error_blocks[0]["resumable"] is True
  assert "pause" not in error_blocks[0]
  # A fully bare error strips everything whitelisted.
  process_event({"type": "error", "message": "bare"}, blocks)
  assert "resumable" not in error_blocks[0]
  # And a later event can re-establish extras it explicitly carries.
  process_event({
    "type": "error", "message": "again", "pause": {"kind": "rate_limit"},
  }, blocks)
  assert error_blocks[0]["pause"] == {"kind": "rate_limit"}
  assert "resumable" not in error_blocks[0]


def test_immediate_save_types_are_event_types():
  """_IMMEDIATE_SAVE_TYPES stays a subset of the exported vocabulary."""
  assert _ChatEventSink._IMMEDIATE_SAVE_TYPES <= set(get_args(EventType))


def test_both_runners_emit_text_boundary():
  """Both SDK runners must emit `text_boundary` so a stream with multiple
  assistant message items renders as separate paragraphs on EITHER provider.

  This guards the provider-asymmetric half-fix class: `text_boundary` shipped
  for the Codex runner but not the Claude runner for a while, so Claude text
  resuming after an AskUserQuestion glued together as "answer1.answer2". A
  source-level check is intentional — it catches the omission without driving
  each SDK end-to-end.
  """
  from pathlib import Path

  app_dir = Path(__file__).resolve().parents[1] / "app"
  for provider in ("claude", "codex"):
    owners = (
      f"{provider}_sdk_runner.py",
      f"{provider}_events.py",
    )
    src = "\n".join((app_dir / owner).read_text() for owner in owners)
    assert '"text_boundary"' in src, (
      f"{provider} never publishes a text_boundary event — consecutive "
      f"assistant message items will concatenate without a paragraph break "
      f"on this provider. Keep the streaming event vocabulary symmetric "
      f"across providers (see events.process_event)."
    )


def test_text_boundary_reducer_splits_consecutive_text():
  """A text_boundary between two text chunks yields TWO text blocks (so the
  post-AskUserQuestion 'answer1' / 'answer2' no longer glue as 'answer1answer2')."""
  blocks = []
  process_event({"type": "text", "content": "answer1"}, blocks)
  process_event({"type": "text_boundary"}, blocks)
  process_event({"type": "text", "content": "answer2"}, blocks)
  text_blocks = [b for b in blocks if b.get("type") == "text"]
  assert [b["content"] for b in text_blocks] == ["answer1", "answer2"]
  # the marker was consumed (replaced by the second text), not left behind
  assert all(b.get("type") != "text_boundary" for b in blocks)


def test_replacement_boundary_discards_only_the_abandoned_text_item():
  blocks = []
  process_event({
    "type": "text", "content": "settled", "text_item_id": "msg-1",
  }, blocks)
  process_event({"type": "text_boundary"}, blocks)
  process_event({
    "type": "text", "content": "abandoned partial",
    "text_item_id": "msg-2",
  }, blocks)

  changed = process_event({
    "type": "text_boundary", "replace_text_item_id": "msg-2",
  }, blocks)
  process_event({
    "type": "text", "content": "replacement", "text_item_id": "msg-3",
  }, blocks)

  assert changed is True
  assert [
    (block["content"], block.get("text_item_id"))
    for block in blocks if block.get("type") == "text"
  ] == [("settled", "msg-1"), ("replacement", "msg-3")]


def test_text_boundary_on_empty_is_noop():
  """A leading boundary (no prior non-empty text) does nothing — guards the
  first-block case so a turn never opens with a stray marker."""
  blocks = []
  changed = process_event({"type": "text_boundary"}, blocks)
  assert changed is False
  assert blocks == []


def test_text_boundary_marker_never_persists():
  """A DANGLING boundary (marker, no following text) is stripped from both the
  mid-turn snapshot (build_assistant_message) and the finalized blocks
  (finalize_blocks) — it is a live-stream-only signal, never a stored block."""
  blocks = []
  process_event({"type": "text", "content": "x"}, blocks)
  process_event({"type": "text_boundary"}, blocks)
  assert blocks[-1] == {"type": "text_boundary"}  # present mid-stream
  msg = build_assistant_message(blocks)
  assert all(b.get("type") != "text_boundary" for b in msg["blocks"])
  assert msg["content"] == "x"
  finalize_blocks(blocks)
  assert all(b.get("type") != "text_boundary" for b in blocks)


def test_blocks_have_renderable_content_empty_and_whitespace():
  """An empty/whitespace-only pre-steer segment is NOT renderable (card 166)."""
  assert blocks_have_renderable_content([]) is False
  assert blocks_have_renderable_content(None) is False
  assert blocks_have_renderable_content(
    [{"type": "text", "content": ""}]
  ) is False
  assert blocks_have_renderable_content(
    [{"type": "text", "content": "   "}]
  ) is False
  assert blocks_have_renderable_content(
    [{"type": "text", "content": "\n"}]
  ) is False
  # Only the internal boundary marker, no real text.
  assert blocks_have_renderable_content(
    [{"type": "text_boundary"}]
  ) is False


def test_blocks_have_renderable_content_real_token_and_blocks():
  """A single real token, or any non-text block, IS renderable."""
  assert blocks_have_renderable_content(
    [{"type": "text", "content": "I "}]
  ) is True
  assert blocks_have_renderable_content(
    [{"type": "text", "content": "I"}]
  ) is True
  assert blocks_have_renderable_content(
    [{"type": "tool", "tool": "Bash", "status": "running"}]
  ) is True
  # Whitespace text plus a real tool block still counts (the tool is real).
  assert blocks_have_renderable_content(
    [
      {"type": "text", "content": " "},
      {"type": "tool", "tool": "Bash", "status": "done"},
    ]
  ) is True


def test_empty_completed_tool_output_never_erases_streamed_output():
  """Codex may omit aggregatedOutput on the completing event when the output
  already streamed as deltas. An empty completed payload is not evidence the
  output was empty, so it must not erase what streamed."""
  blocks = []
  process_event({
    "type": "tool_start", "tool": "Bash", "input": "card helper",
    "tool_use_id": "t1",
  }, blocks)
  process_event({
    "type": "tool_output", "content": "partial stdout\n",
    "tool_use_id": "t1",
  }, blocks)
  process_event({
    "type": "tool_output", "content": "final stdout\n",
    "tool_use_id": "t1",
  }, blocks)
  process_event({
    "type": "tool_output", "content": "",
    "output_complete": True, "output_exit_code": 0,
    "tool_use_id": "t1",
  }, blocks)
  assert blocks[0]["output"] == "final stdout\n"
  process_event({"type": "tool_end", "tool_use_id": "t1"}, blocks)
  assert blocks[0]["status"] == "done"


def _delta(content, tool_use_id="cmd-1"):
  # The shape codex_sdk_runner publishes for CommandExecutionOutputDelta.
  return {
    "type": "tool_output", "content": content,
    "tool_use_id": tool_use_id, "output_delta": True,
  }


_CHUNKS = ["collected 3 items\n", "test_a PASSED\n", "test_b FAILED\n"]


def test_marked_output_deltas_accumulate_in_live_snapshot_and_saved_message():
  """Codex command output streams as new chunks, not as the text so far. A
  turn stopped before the completed item must keep everything that streamed."""
  from app.broadcast import ChatBroadcast

  sink = _ChatEventSink(ChatBroadcast("delta-chat"), chat_id=None)
  sink.publish({
    "type": "tool_start", "tool": "Bash", "input": "pytest",
    "tool_use_id": "cmd-1",
  })
  for chunk in _CHUNKS:
    sink.publish(_delta(chunk))

  expected = "".join(_CHUNKS)
  assert sink.assistant_blocks[0]["output"] == expected
  snapshot, _stashes = sink._deferred_snapshot(sink.assistant_blocks)
  assert snapshot["blocks"][0]["output"] == expected
  saved = copy.deepcopy(sink.assistant_blocks)
  finalize_blocks(saved)
  assert build_assistant_message(saved)["blocks"][0]["output"] == expected


def test_unmarked_file_change_output_still_replaces():
  blocks = []
  process_event({
    "type": "tool_start", "tool": "Edit", "input": "a.py", "tool_use_id": "fc-1",
  }, blocks)
  for content in ("Proposed: update a.py", "Proposed: update a.py", "Updated a.py"):
    process_event({
      "type": "tool_output", "content": content, "tool_use_id": "fc-1",
    }, blocks)
  assert blocks[0]["output"] == "Updated a.py"


def test_completion_replaces_accumulated_deltas_with_the_full_text():
  blocks = []
  process_event({
    "type": "tool_start", "tool": "Bash", "input": "pytest", "tool_use_id": "cmd-1",
  }, blocks)
  for chunk in _CHUNKS:
    process_event(_delta(chunk), blocks)
  process_event({
    "type": "tool_output", "content": "the complete aggregate",
    "output_complete": True, "output_exit_code": 1, "tool_use_id": "cmd-1",
  }, blocks)
  assert blocks[0]["output"] == "the complete aggregate"


def test_accumulated_delta_output_keeps_a_bounded_tail():
  from app.events import TOOL_OUTPUT_INLINE_THRESHOLD

  blocks = []
  process_event({
    "type": "tool_start", "tool": "Bash", "input": "build", "tool_use_id": "cmd-1",
  }, blocks)
  for index in range(2000):
    process_event(_delta(f"line {index}\n"), blocks)
  output = blocks[0]["output"]
  assert len(output) <= TOOL_OUTPUT_INLINE_THRESHOLD
  assert output.endswith("line 1999\n")


def test_sink_bounds_a_large_delta_without_stashing_it_as_the_full_output():
  """A delta is one piece of the output, so it must not be stashed under the
  tool's id as its full text; the completed item owns that stash."""
  from app.broadcast import ChatBroadcast
  from app.events import TOOL_OUTPUT_INLINE_THRESHOLD

  sink = _ChatEventSink(ChatBroadcast("delta-chat"), chat_id="delta-chat")
  submitted = []
  sink._submit_fire_and_forget = submitted.append
  sink.publish({
    "type": "tool_start", "tool": "Bash", "input": "cat big.log",
    "tool_use_id": "cmd-1",
  })
  sink.publish(_delta("x" * 10_000 + "END\n"))

  block = sink.assistant_blocks[0]
  assert len(block["output"]) <= TOOL_OUTPUT_INLINE_THRESHOLD
  assert block["output"].endswith("END\n")
  assert "output_truncated" not in block
  assert not [cmd for cmd in submitted if type(cmd).__name__ == "StashToolOutput"]
