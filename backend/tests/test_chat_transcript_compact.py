"""Compact chat reads keep the transcript light without changing stored truth."""
from app import transcript_rows
from sqlalchemy.orm import object_session

import asyncio
import json
from pathlib import Path

import pytest

from app import models, questions
from app.chat_transcript import (
  compact_messages_for_detail,
  redundant_interaction_tool_indexes,
)
from app.pending_questions import PendingQuestion
from app.routes.chats import _chat_detail_window
from sqlalchemy import event
from app.memory_recall import EMPTY_RECALL_BINDING


def test_anchor_window_keeps_predecessor_and_stays_bounded_in_a_long_chat():
  messages = [
    {"role": "user" if index % 2 == 0 else "assistant", "ts": 1000 + index}
    for index in range(45)
  ]

  page, offset, found = _chat_detail_window(
    messages,
    limit=20,
    before=None,
    anchor_key="assistant-1011",
  )

  assert found is True
  assert offset == 10
  # One predecessor plus `limit` rows from the saved spot, not the whole tail:
  # the client sees `offset + len(page) < total` and pages newer with `after`.
  assert page == messages[10:31]
  assert page[1] is messages[11]


def test_anchor_window_near_the_end_reaches_the_latest_message():
  messages = [{"role": "user", "ts": 1000 + index} for index in range(45)]

  page, offset, found = _chat_detail_window(
    messages, limit=20, before=None, anchor_key="user-1040",
  )

  assert found is True
  assert offset == 39
  assert page == messages[39:]
  assert offset + len(page) == len(messages)


def test_after_cursor_pages_newer_rows_at_the_requested_offset():
  messages = [{"role": "user", "ts": index} for index in range(45)]

  def window(after):
    page, offset, found = _chat_detail_window(
      messages, limit=20, before=None, after=after, anchor_key=None,
    )
    assert found is None
    return page, offset

  assert window(31) == (messages[31:45], 31)
  assert window(5) == (messages[5:25], 5)
  # Clamped like `before`: a negative cursor starts at the first message and a
  # cursor past the end is an empty page at the end, never a wrapped slice.
  assert window(-3) == (messages[:20], 0)
  assert window(99_999) == ([], 45)


def test_anchor_wins_over_after_and_after_wins_over_before():
  messages = [{"role": "user", "ts": 1000 + index} for index in range(45)]

  _, offset, found = _chat_detail_window(
    messages, limit=5, before=40, after=30, anchor_key="user-1010",
  )
  assert (offset, found) == (9, True)
  page, offset, _ = _chat_detail_window(
    messages, limit=5, before=40, after=30, anchor_key=None,
  )
  assert (page, offset) == (messages[30:35], 30)


def test_anchor_window_accepts_every_durable_row_alias():
  messages = [
    {"role": "assistant", "ts": 900},
    {
      "id": "server-message",
      "cid": "client-message",
      "role": "user",
      "ts": 1000,
    },
    {"role": "assistant", "ts": 1100},
  ]

  for alias in ("server-message", "client-message", "user-1000", "user-1"):
    page, offset, found = _chat_detail_window(
      messages,
      limit=20,
      before=None,
      anchor_key=alias,
    )

    assert found is True, alias
    assert offset == 0, alias
    assert page == messages, alias


def test_missing_anchor_fails_closed_to_the_ordinary_recent_page():
  messages = [{"role": "user", "ts": index} for index in range(45)]

  page, offset, found = _chat_detail_window(
    messages,
    limit=20,
    before=None,
    anchor_key="user-missing",
  )

  assert found is False
  assert offset == 25
  assert page == messages[-20:]


def test_before_cursor_is_clamped_to_the_transcript():
  messages = [{"role": "user", "ts": index} for index in range(4)]

  def window(before):
    page, offset, _ = _chat_detail_window(
      messages, limit=5, before=before, anchor_key=None,
    )
    return page, offset

  # A negative cursor names nothing before the first message; it must not wrap
  # around to Python's from-the-end slicing.
  assert window(-3) == ([], 0)
  assert window(0) == ([], 0)
  assert window(2) == (messages[:2], 0)
  # A cursor past the end is the tail, reported at a real offset.
  assert window(99_999) == (messages, 0)


def test_compacts_multi_step_activity_and_preserves_render_metadata():
  source = {"title": "Reference", "url": "https://example.com/reference"}
  messages = [{
    "role": "assistant",
    "content": "Answer",
    "blocks": [
      {"type": "text", "content": "Before"},
      {"type": "thinking", "thinking_id": "thought-1", "duration_ms": 1200},
      {
        "type": "tool",
        "tool": "WebSearch",
        "tool_use_id": "tool-1",
        "status": "done",
        "input": {"query": "large private input"},
        "output": "large output",
        "sources": [source],
        "subagent": {"helper": {"status": "done"}},
      },
      {
        "type": "tool",
        "tool": "Bash",
        "tool_use_id": "tool-2",
        "status": "done",
        "output": "more output",
        "output_exit_code": 0,
      },
      {"type": "text", "content": "After"},
    ],
  }]

  compact = compact_messages_for_detail(
    messages, message_offset=40, binding=EMPTY_RECALL_BINDING,
  )

  assert compact is not messages
  assert compact[0] is not messages[0]
  assert compact[0]["interaction_tool_projection_version"] == 1
  assert "content" not in compact[0]
  # Renumbered passthrough blocks name their stored index so recorded
  # activity positions resolve in the stored coordinate system.
  assert compact[0]["blocks"][0] == {
    "type": "text", "content": "Before", "raw_index": 0,
  }
  summary = compact[0]["blocks"][1]
  assert summary == {
    "type": "activity",
    "activity_id": "40:1:4",
    "message_index": 40,
    "start": 1,
    "end": 4,
    "tool_count": 2,
    "thinking_count": 1,
    "entries": [
      {
        "item": {
          "type": "thinking",
          "thinking_id": "thought-1",
          "duration_ms": 1200,
        },
        "idx": 1,
      },
      {
        "item": {
          "type": "tool",
          "tool": "WebSearch",
          "status": "done",
          "tool_use_id": "tool-1",
          "subagent": {"helper": {"status": "done"}},
        },
        "idx": 2,
      },
      {
        "item": {
          "type": "tool",
          "tool": "Bash",
          "status": "done",
          "tool_use_id": "tool-2",
          "output_exit_code": 0,
        },
        "idx": 3,
      },
    ],
  }
  assert compact[0]["source_ref"] == {
    "message_index": 40,
    "count": 1,
  }
  assert all("sources" not in block for block in compact[0]["blocks"])
  assert compact[0]["blocks"][2] == {"type": "text", "content": "After", "raw_index": 4}
  assert messages[0]["blocks"][2]["output"] == "large output"
  assert messages[0]["blocks"][2]["sources"] == [source]


_REPLY_MOMENTS = json.loads(
  (Path(__file__).parent / "fixtures" / "reply_moments.json").read_text()
)


@pytest.mark.parametrize("call", _REPLY_MOMENTS["stand_alone"])
def test_a_call_that_stays_beside_folded_work_ends_the_compact_run(call):
  step = {"type": "tool", "tool": "Bash", "input": "ls", "status": "done"}
  moment = {"type": "tool", "status": "done", **call}
  [message] = compact_messages_for_detail(
    [{"role": "assistant", "blocks": [step, step, moment, step, step]}],
    message_offset=0, binding=EMPTY_RECALL_BINDING,
  )
  before, shown, after = message["blocks"]
  assert (before["tool_count"], after["tool_count"]) == (2, 2)
  # The whole call: the shell reads its outcome to decide what it says.
  assert shown == {**moment, "raw_index": 2}


@pytest.mark.parametrize("call", _REPLY_MOMENTS["fold"])
def test_a_call_that_folds_with_the_reply_stays_in_the_compact_run(call):
  step = {"type": "tool", "tool": "Bash", "input": "ls", "status": "done"}
  [message] = compact_messages_for_detail(
    [{"role": "assistant", "blocks": [step, {"type": "tool", "status": "done", **call}, step]}],
    message_offset=0, binding=EMPTY_RECALL_BINDING,
  )
  assert [block["tool_count"] for block in message["blocks"]] == [3]


def test_repeated_activity_metadata_is_bounded_by_variety():
  blocks = [
    {"type": "thinking", "duration_ms": 100},
    *[
      {
        "type": "tool",
        "tool": "Bash",
        "status": "done",
        "output": f"step {index}",
      }
      for index in range(100)
    ],
    {"type": "thinking", "duration_ms": 200},
    {"type": "tool", "tool": "Edit", "status": "done"},
  ]

  compact = compact_messages_for_detail(
    [{"role": "assistant", "blocks": blocks}],
    message_offset=0,
    binding=EMPTY_RECALL_BINDING,
  )
  summary = compact[0]["blocks"][0]

  assert summary["tool_count"] == 101
  assert summary["thinking_count"] == 2, "every thought is a step, though one stands for all"
  assert len(summary["entries"]) == 4
  assert summary["entries"][0]["item"]["duration_ms"] == 300
  assert [
    entry["item"].get("tool")
    for entry in summary["entries"][1:]
  ] == ["Bash", "Bash", "Edit"]


def test_context_compaction_stays_between_separate_activity_runs():
  blocks = [
    {"type": "thinking", "duration_ms": 100},
    {"type": "tool", "tool": "Read", "status": "done"},
    {"type": "context_compaction", "provider": "codex"},
    {"type": "thinking", "duration_ms": 200},
    {"type": "tool", "tool": "Bash", "status": "done"},
  ]

  compact = compact_messages_for_detail(
    [{"role": "assistant", "blocks": blocks}],
    message_offset=7,
    binding=EMPTY_RECALL_BINDING,
  )

  assert [block["type"] for block in compact[0]["blocks"]] == [
    "activity", "context_compaction", "activity",
  ]
  assert compact[0]["blocks"][1] == {**blocks[2], "raw_index": 2}
  assert compact[0]["blocks"][0]["end"] == 2
  assert compact[0]["blocks"][2]["start"] == 3


def test_long_activity_runs_are_split_into_fetchable_ranges():
  blocks = [
    {
      "type": "tool",
      "tool": "Bash",
      "status": "done",
      "output": f"step {index}",
    }
    for index in range(2001)
  ]

  compact = compact_messages_for_detail(
    [{"role": "assistant", "blocks": blocks}],
    message_offset=4,
    binding=EMPTY_RECALL_BINDING,
  )

  assert compact[0]["blocks"] == [
    {
      **compact[0]["blocks"][0],
      "activity_id": "4:0:2000",
      "message_index": 4,
      "start": 0,
      "end": 2000,
      "tool_count": 2000,
    },
    {**blocks[2000], "raw_index": 2000},
  ]
  assert compact[0]["blocks"][0]["type"] == "activity"
  assert compact[0]["blocks"][0]["end"] - compact[0]["blocks"][0]["start"] == 2000


def test_single_activity_and_live_message_remain_self_contained():
  single = {
    "role": "assistant",
    "content": "One step",
    "blocks": [
      {"type": "tool", "tool": "Read", "input": "/tmp/note.txt"},
      {"type": "text", "content": "Done"},
    ],
  }
  live = {
    "role": "assistant",
    "blocks": [
      {"type": "thinking", "content": "working"},
      {"type": "tool", "tool": "Bash", "output": "live"},
    ],
  }
  messages = [single, live]

  compact = compact_messages_for_detail(
    messages,
    message_offset=0,
    live_message=live,
    binding=EMPTY_RECALL_BINDING,
  )

  assert compact is messages
  assert compact[0] is single
  assert compact[1] is live


def test_compact_route_folds_settled_activity_while_live_turn_waits_for_answer(
  client,
  auth,
  db,
  monkeypatch,
):
  created = client.post(
    "/api/chats",
    headers=auth,
    json={"title": "Parked question"},
  )
  assert created.status_code == 200
  chat_id = created.json()["id"]
  chat = db.get(models.Chat, chat_id)
  chat.live_assistant = {
    "role": "assistant",
    "ts": 42,
    "blocks": [
      {"type": "thinking", "content": "settled reasoning"},
      {"type": "tool", "tool": "Bash", "output": "settled output"},
      {"type": "question", "question_id": "question-1", "questions": []},
    ],
  }
  db.commit()
  question_loop = asyncio.new_event_loop()
  pending = PendingQuestion(
    question_id="question-1",
    questions=[],
    future=question_loop.create_future(),
  )
  questions.register(chat_id, pending)
  monkeypatch.setattr("app.routes.chats.is_chat_running", lambda _: True)

  try:
    response = client.get(
      f"/api/chats/{chat_id}?limit=20&compact=1",
      headers=auth,
    )
  finally:
    questions.cancel(chat_id)
    question_loop.close()

  assert response.status_code == 200
  payload = response.json()
  assert payload["running"] is True
  assert payload["pending_question_id"] == "question-1"
  assert payload["messages"][0]["blocks"] == [
    {
      "type": "activity",
      "activity_id": "0:0:2",
      "message_index": 0,
      "start": 0,
      "end": 2,
      "entries": [
        {"item": {"type": "thinking"}, "idx": 0},
        {
          "item": {"type": "tool", "tool": "Bash", "status": "done"},
          "idx": 1,
        },
      ],
      "tool_count": 1,
      "thinking_count": 1,
    },
    {
      "type": "question", "question_id": "question-1", "questions": [],
      "raw_index": 2,
    },
  ]
  assert "settled reasoning" not in response.text
  assert "settled output" not in response.text


def test_inserted_goal_card_does_not_shift_question_twin_matching():
  blocks = [
    {"type": "tool", "tool": "Bash", "tool_use_id": "verify", "raw_index": 0},
    {"type": "goal_history", "summary": {"id": "goal"}, "raw_index": None},
    {"type": "tool", "tool": "request_user_input", "status": "done", "raw_index": 1},
    {"type": "question", "question_id": "q1", "questions": [], "raw_index": 2},
  ]
  projected = compact_messages_for_detail(
    [{"role": "assistant", "blocks": blocks}],
    message_offset=0, binding=EMPTY_RECALL_BINDING,
  )[0]["blocks"]
  assert [b["type"] for b in projected] == ["tool", "goal_history", "question"]
  assert projected[-1]["raw_index"] == 2


def test_image_reads_stay_distinctive_and_question_twins_are_not_rendered():
  messages = [{
    "role": "assistant",
    "content": "Picked",
    "blocks": [
      {"type": "thinking", "duration_ms": 10},
      {"type": "tool", "tool": "Read", "input": "/tmp/photo.webp"},
      {"type": "tool", "tool": "Bash", "output": "one"},
      {"type": "thinking", "duration_ms": 20},
      {"type": "tool", "tool": "request_user_input", "status": "done"},
      {"type": "question", "question_id": "q1", "questions": []},
    ],
  }]

  compact = compact_messages_for_detail(
    messages, message_offset=7, binding=EMPTY_RECALL_BINDING,
  )
  blocks = compact[0]["blocks"]

  assert blocks[0]["type"] == "thinking"
  assert blocks[1] == {**messages[0]["blocks"][1], "raw_index": 1}
  assert blocks[2]["type"] == "activity"
  assert blocks[2]["start"] == 2
  assert blocks[2]["end"] == 4
  assert blocks[3]["type"] == "question"
  # The omitted twin sits at stored index 4; the card keeps its own index.
  assert blocks[3]["raw_index"] == 5
  assert all(
    block.get("tool") != "request_user_input"
    for block in blocks
    if isinstance(block, dict)
  )


def test_native_image_views_survive_compaction_with_their_own_preview_references():
  command = {"type": "tool", "tool": "Bash", "status": "done"}
  views = [{
    "type": "tool", "tool": "ViewImage", "tool_use_id": f"exec-{i}", "status": "done",
    "input": f"/tmp/logo-{i}.png", "viewed_image_sha256": str(i) * 64,
    "viewed_image_media": f"viewed-{str(i) * 64}.png",
  } for i in range(3)]
  messages = [{"role": "assistant", "blocks": [command, command, *views, command, command]}]
  blocks = compact_messages_for_detail(
    messages, message_offset=0, binding=EMPTY_RECALL_BINDING,
  )[0]["blocks"]
  assert blocks[0]["type"] == blocks[-1]["type"] == "activity"
  assert blocks[1:-1] == [{**view, "raw_index": i} for i, view in enumerate(views, 2)]
  assert all("raw_index" not in view for view in views)


def test_image_generation_steps_stay_distinctive_for_their_pictures():
  image_step = {
    "type": "tool", "tool": "ImageGen", "tool_use_id": "ig_1", "status": "done",
    "input": "A red fox in snow", "output": "Image generated.",
  }
  messages = [{
    "role": "assistant",
    "blocks": [
      {"type": "tool", "tool": "Bash", "output": "one"},
      {"type": "tool", "tool": "Bash", "output": "two"},
      image_step,
      {"type": "tool", "tool": "Bash", "output": "three"},
      {"type": "tool", "tool": "Bash", "output": "four"},
      {"type": "generated_files", "files": [{
        "name": "generated-image-1.png", "source_tool_use_id": "ig_1",
      }]},
    ],
  }]

  blocks = compact_messages_for_detail(
    messages, message_offset=0, binding=EMPTY_RECALL_BINDING,
  )[0]["blocks"]

  # The step keeps the id its picture is anchored to and the prompt its alt
  # text comes from, between two folded runs.
  assert [block["type"] for block in blocks] == [
    "activity", "tool", "activity", "generated_files",
  ]
  assert blocks[1] == {**image_step, "raw_index": 2}


def test_skill_reads_stay_distinctive_in_compact_history():
  skill_read = {
    "type": "tool",
    "tool": "Bash",
    "tool_use_id": "cmd-skills",
    "status": "done",
    "skills": ["platform-maintenance", "theming"],
    "input": "cat /data/shared/skills/platform-maintenance.md",
    "output": "skill text",
  }
  messages = [{
    "role": "assistant",
    "blocks": [
      {"type": "thinking", "duration_ms": 10},
      skill_read,
      {"type": "tool", "tool": "Read", "input": "/tmp/note.txt"},
      {"type": "thinking", "duration_ms": 20},
    ],
  }]

  compact = compact_messages_for_detail(
    messages, message_offset=0, binding=EMPTY_RECALL_BINDING,
  )
  blocks = compact[0]["blocks"]

  visible_skill_read = next(
    block for block in blocks
    if isinstance(block, dict) and block.get("tool_use_id") == "cmd-skills"
  )
  assert visible_skill_read == {**skill_read, "raw_index": 1}
  assert all(
    not (
      block.get("type") == "activity"
      and any(
        entry.get("item", {}).get("tool_use_id") == "cmd-skills"
        for entry in block.get("entries", [])
      )
    )
    for block in blocks
    if isinstance(block, dict)
  )


def test_compact_route_defers_activity_detail_until_expansion(client, auth):
  messages = [{
    "role": "assistant",
    "content": "Complete answer",
    "blocks": [
      {"type": "thinking", "content": "private trace", "duration_ms": 500},
      {
        "type": "tool",
        "tool": "Bash",
        "tool_use_id": "tool-full",
        "status": "done",
        "input": "printf hello",
        "output": "hello",
      },
      {"type": "text", "content": "Complete answer"},
    ],
  }]
  created = client.post(
    "/api/chats",
    headers=auth,
    json={"title": "Compact route", "messages": messages},
  )
  assert created.status_code == 200
  chat_id = created.json()["id"]

  compact = client.get(
    f"/api/chats/{chat_id}?limit=20&compact=1",
    headers=auth,
  )
  assert compact.status_code == 200
  summary = compact.json()["messages"][0]["blocks"][0]
  assert summary["type"] == "activity"
  assert "content" not in summary["entries"][0]["item"]
  assert "output" not in summary["entries"][1]["item"]

  detail = client.get(
    f"/api/chats/{chat_id}/activity-detail"
    "?message_index=0&start=0&end=2",
    headers=auth,
  )
  assert detail.status_code == 200
  entries = detail.json()["entries"]
  assert entries[0]["item"]["content"] == "private trace"
  assert entries[1]["item"]["output"] == "hello"


def test_restart_card_owns_its_tool_in_compact_and_expanded_activity(client, auth):
  messages = [{
    "role": "assistant",
    "blocks": [
      {"type": "tool", "tool": "Bash", "tool_use_id": "bash-1"},
      {"type": "tool", "tool": "Bash", "tool_use_id": "bash-2"},
      {"type": "tool", "tool": "Bash", "tool_use_id": "bash-3"},
      {
        "type": "tool", "tool": "mcp__mobius_control__request_restart",
        "tool_use_id": "restart-tool",
      },
      {
        "type": "question", "question_id": "restart-card",
        "questions": [{"id": "restart", "question": "Restart?", "options": []}],
        "platform_action": {"type": "restart", "version": 2},
      },
    ],
  }]
  created = client.post(
    "/api/chats", headers=auth,
    json={"title": "Compact Restart ownership", "messages": messages},
  )
  chat_id = created.json()["id"]

  compact = client.get(
    f"/api/chats/{chat_id}?limit=20&compact=1", headers=auth,
  )
  assert compact.status_code == 200
  activity = compact.json()["messages"][0]["blocks"][0]
  assert activity["type"] == "activity"
  assert activity["tool_count"] == 3
  assert [entry["item"]["tool"] for entry in activity["entries"]] == [
    "Bash", "Bash",
  ]

  detail = client.get(
    f"/api/chats/{chat_id}/activity-detail"
    "?message_index=0&start=0&end=4",
    headers=auth,
  )
  assert detail.status_code == 200
  assert [entry["item"]["tool"] for entry in detail.json()["entries"]] == [
    "Bash", "Bash", "Bash",
  ]


def test_restart_card_keeps_an_earlier_failed_request_visible(client, auth):
  messages = [{
    "role": "assistant",
    "blocks": [
      {
        "type": "tool", "tool": "mcp__mobius_control__request_restart",
        "tool_use_id": "failed-restart", "status": "done",
        "output": "Working tree is dirty", "output_exit_code": 1,
      },
      {
        "type": "tool", "tool": "mcp__mobius_control__request_restart",
        "tool_use_id": "successful-restart", "status": "done",
      },
      {
        "type": "question", "question_id": "restart-card",
        "questions": [{"id": "restart", "question": "Restart?", "options": []}],
        "platform_action": {"type": "restart", "version": 2},
      },
    ],
  }]
  created = client.post(
    "/api/chats", headers=auth,
    json={"title": "Failed Restart evidence", "messages": messages},
  )
  chat_id = created.json()["id"]

  compact = client.get(
    f"/api/chats/{chat_id}?limit=20&compact=1", headers=auth,
  ).json()["messages"][0]["blocks"]
  assert compact[0]["tool"] == "mcp__mobius_control__request_restart"
  assert compact[0]["tool_use_id"] == "failed-restart"

  detail = client.get(
    f"/api/chats/{chat_id}/activity-detail"
    "?message_index=0&start=0&end=2",
    headers=auth,
  )
  assert detail.status_code == 200
  assert [entry["item"]["tool_use_id"] for entry in detail.json()["entries"]] == [
    "failed-restart",
  ]


def test_tool_pairing_never_parses_unrelated_tool_output(monkeypatch):
  from app import chat_transcript

  def unexpected_parse(_output):
    raise AssertionError("unrelated tool output must not be parsed")

  monkeypatch.setattr(chat_transcript, "tool_output_exit_code", unexpected_parse)
  assert chat_transcript.redundant_interaction_tool_indexes([
    {"type": "tool", "tool": "Bash", "output": "large output"},
  ]) == set()


def test_saved_card_owns_its_exact_helper_even_when_helper_finishes_after_card():
  blocks = [
    {
      "type": "question", "question_id": "saved-card",
      "questions": [{"id": "confirm", "question": "Proceed?"}],
    },
    {
      "type": "tool", "tool": "Bash", "status": "done",
      "tool_use_id": "helper", "owner_card_question_id": "saved-card",
    },
  ]
  assert redundant_interaction_tool_indexes(blocks) == {1}


def test_saved_card_does_not_own_a_helper_linked_to_another_card():
  blocks = [
    {"type": "question", "question_id": "saved-card", "questions": []},
    {
      "type": "tool", "tool": "Bash", "status": "done",
      "owner_card_question_id": "different-card",
    },
  ]
  assert redundant_interaction_tool_indexes(blocks) == set()


def test_historical_saved_card_receipt_repairs_the_pre_stamp_helper():
  receipt = {
    "state": "waiting_for_owner", "question_id": "saved-card",
    "next_action": "End this turn now without further text or tools.",
  }
  blocks = [
    {
      "type": "question", "question_id": "saved-card", "questions": [],
      "response_mode": "continuation",
    },
    {
      "type": "tool", "tool": "Bash", "status": "done",
      "output": "Script completed\nOutput:\n" + json.dumps(receipt),
    },
  ]
  assert redundant_interaction_tool_indexes(blocks) == {1}


def test_restart_card_never_owns_a_legacy_parse_only_failure(client, auth):
  messages = [{
    "role": "assistant",
    "blocks": [
      {
        "type": "tool", "tool": "mcp__mobius_control__request_restart",
        "tool_use_id": "failed-restart", "status": "done",
        "output": '{"result":"{\\"exit_code\\":1,\\"stderr\\":\\"failed\\"}"}',
      },
      {
        "type": "question", "question_id": "restart-card",
        "questions": [{"id": "restart", "question": "Restart?", "options": []}],
        "platform_action": {"type": "restart", "version": 2},
      },
    ],
  }]
  created = client.post(
    "/api/chats", headers=auth,
    json={"title": "Only failed Restart", "messages": messages},
  )
  chat_id = created.json()["id"]

  compact = client.get(
    f"/api/chats/{chat_id}?limit=20&compact=1", headers=auth,
  ).json()["messages"][0]["blocks"]
  assert compact[0]["type"] == "tool"
  assert compact[0]["tool_use_id"] == "failed-restart"


def test_compact_route_defers_reference_metadata_until_expansion(client, auth):
  first = {
    "title": "First title",
    "url": "https://example.com/first",
  }
  enriched = {
    "title": "Useful duplicate title",
    "url": "https://example.com/duplicate",
    "snippet": "Context loaded only after expansion.",
  }
  messages = [{
    "role": "assistant",
    "content": "Sourced answer",
    "blocks": [
      {
        "type": "tool",
        "tool": "WebSearch",
        "status": "done",
        "sources": [
          first,
          {
            "title": "https://example.com/duplicate",
            "url": "https://example.com/duplicate",
          },
        ],
      },
      {
        "type": "tool",
        "tool": "WebSearch",
        "status": "done",
        "sources": [enriched, first],
      },
      {"type": "text", "content": "Sourced answer"},
    ],
  }]
  created = client.post(
    "/api/chats",
    headers=auth,
    json={"title": "Lazy references", "messages": messages},
  )
  assert created.status_code == 200
  chat_id = created.json()["id"]

  compact = client.get(
    f"/api/chats/{chat_id}?limit=20&compact=1",
    headers=auth,
  )
  assert compact.status_code == 200
  message = compact.json()["messages"][0]
  assert message["source_ref"] == {"message_index": 0, "count": 2}
  assert all(
    "sources" not in block
    for block in message["blocks"]
    if isinstance(block, dict)
  )
  assert "Context loaded only after expansion." not in compact.text

  sources = client.get(
    f"/api/chats/{chat_id}/message-sources?message_index=0",
    headers=auth,
  )
  assert sources.status_code == 200
  assert sources.json() == {"sources": [first, enriched]}
  assert client.get(
    f"/api/chats/{chat_id}/message-sources?message_index=9",
    headers=auth,
  ).status_code == 404


def test_activity_detail_queries_only_candidate_tool_sidecars(
  client,
  auth,
  db,
):
  messages = [{
    "role": "assistant",
    "blocks": [
      {"type": "thinking", "content": "trace"},
      {
        "type": "tool",
        "tool": "Bash",
        "tool_use_id": "tool-candidate",
        "status": "done",
        "output": "preview",
        "output_truncated": True,
      },
    ],
  }]
  created = client.post(
    "/api/chats",
    headers=auth,
    json={"title": "Scoped sidecars", "messages": messages},
  )
  chat_id = created.json()["id"]
  statements = []
  engine = db.get_bind()

  def capture_sql(_, __, statement, *args):
    statements.append(statement.lower())

  event.listen(engine, "before_cursor_execute", capture_sql)
  try:
    detail = client.get(
      f"/api/chats/{chat_id}/activity-detail"
      "?message_index=0&start=0&end=2",
      headers=auth,
    )
  finally:
    event.remove(engine, "before_cursor_execute", capture_sql)

  assert detail.status_code == 200
  sidecar_select = next(
    statement
    for statement in statements
    if "from tool_outputs" in statement
  )
  assert "tool_outputs.chat_id =" in sidecar_select
  assert "tool_outputs.tool_use_id in (" in sidecar_select


def test_runtime_route_does_not_select_transcript_json(
  client,
  auth,
  db,
  monkeypatch,
):
  created = client.post(
    "/api/chats",
    headers=auth,
    json={"title": "Runtime projection"},
  )
  chat_id = created.json()["id"]
  monkeypatch.setattr("app.routes.chats.is_chat_running", lambda _: True)
  executed = []
  engine = db.get_bind()

  def capture_sql(_, __, statement, parameters, *args):
    executed.append((statement.lower(), tuple(parameters or ())))

  event.listen(engine, "before_cursor_execute", capture_sql)
  try:
    runtime = client.get(f"/api/chats/{chat_id}/runtime", headers=auth)
  finally:
    event.remove(engine, "before_cursor_execute", capture_sql)

  assert runtime.status_code == 200
  # One read of this chat's run rows serves both the runtime fields and the
  # lifecycle key; one wait read settles the key and the other lists the
  # outstanding waits. Only reads naming this chat count, so unrelated reads
  # cannot break this.
  def reads(table):
    return sum(
      f"from {table}" in statement and chat_id in params
      for statement, params in executed
    )

  assert reads("chat_run_updates") == 1
  assert reads("chat_waits") == 2
  statements = [statement for statement, _ in executed]
  body = runtime.json()
  assert isinstance(body.pop("lifecycle_projection_key"), str)
  assert body == {
    "running": True,
    "guest_may_stop": False,
    "compacting": None,
    "run_id": None,
    "run_status": None,
    "runtime_revision": 0,
    "active_assistant_message_id": None,
    "recovery_run_id": None,
    "continuation_wait": None,
    "active_goal_objective": None,
    "goal": None,
    "handoff": {"kind": "working", "reason": None},
    "pending_messages": [],
    "pending_revision": 0,
    "pending_question_id": None,
    "owner_requests": [],
    "owner_block_run_id": None,
    "owner_requests_version": 0,
    "updated_at": created.json()["updated_at"],
    "waits": [],
    "turn_results": None,
    "background_helpers": {"count": 0, "items": []},
  }
  chat_select = next(
    statement
    for statement in statements
    if "from chats" in statement and "chats.pending_messages" in statement
  )
  assert "chats.pending_messages" in chat_select
  assert "chats.pending_revision" in chat_select
  assert "chats.updated_at" in chat_select
  assert "chats.active_assistant_message_id" in chat_select
  assert "chats.messages as" not in chat_select
  assert not any(
    "json_extract(chats.live_assistant" in statement
    for statement in statements
  )


def test_runtime_projection_orders_run_transitions_with_the_lifecycle_cursor(
  client, auth, db, monkeypatch,
):
  chat_id = client.post(
    "/api/chats", headers=auth, json={"title": "Revisioned runtime"},
  ).json()["id"]
  run = models.ChatRun(id="revision-run", chat_id=chat_id, status="running")
  db.add(run)
  db.commit()
  monkeypatch.setattr("app.routes.chats.is_chat_running", lambda _: True)

  running = client.get(f"/api/chats/{chat_id}/runtime", headers=auth).json()
  assert running["run_id"] == "revision-run"
  assert running["run_status"] == "running"
  assert running["runtime_revision"] > 0

  run.status = "completed"
  db.commit()
  monkeypatch.setattr("app.routes.chats.is_chat_running", lambda _: False)
  completed = client.get(f"/api/chats/{chat_id}/runtime", headers=auth).json()

  assert completed["run_id"] == "revision-run"
  assert completed["run_status"] == "completed"
  assert completed["runtime_revision"] > running["runtime_revision"]
  # Wait and Goal cards read this chat's run rows, so a settled run alone must
  # disprove a retained detail page.
  assert completed["lifecycle_projection_key"] != running["lifecycle_projection_key"]


def test_detail_and_runtime_expose_the_durable_assistant_owner(
  client,
  auth,
  db,
  monkeypatch,
):
  created = client.post(
    "/api/chats",
    headers=auth,
    json={"title": "Assistant owner"},
  )
  chat_id = created.json()["id"]
  chat = db.query(models.Chat).filter(models.Chat.id == chat_id).one()
  chat.active_assistant_message_id = "assistant-current"
  db.commit()
  monkeypatch.setattr("app.routes.chats.is_chat_running", lambda _: True)

  detail = client.get(f"/api/chats/{chat_id}", headers=auth)
  runtime = client.get(f"/api/chats/{chat_id}/runtime", headers=auth)

  assert detail.status_code == 200
  assert runtime.status_code == 200
  assert detail.json()["active_assistant_message_id"] == "assistant-current"
  assert runtime.json()["active_assistant_message_id"] == "assistant-current"


def test_parked_question_exposes_its_tail_owner_without_live_json(
  client,
  auth,
  db,
):
  """A restart-safe parked card still owns one assistant row after commit.

  This is the real failure topology: an older answered card, a hidden
  continuation boundary, then the current unanswered card. The lightweight
  runtime must name the final row without reading transcript/live JSON.
  """
  created = client.post(
    "/api/chats",
    headers=auth,
    json={"title": "Parked assistant owner"},
  )
  chat_id = created.json()["id"]
  chat = db.query(models.Chat).filter(models.Chat.id == chat_id).one()
  transcript_rows.replace_all(object_session(chat), chat, [
    {"role": "user", "content": "earlier", "ts": 1},
    {
      "id": "assistant-older",
      "role": "assistant",
      "ts": 2,
      "blocks": [{
        "type": "question",
        "question_id": "question-older",
        "questions": [{"id": "old", "question": "Old choice?"}],
        "answers": {"old": "Done"},
      }],
    },
    {
      "role": "user",
      "kind": "wait_result",
      "hidden": True,
      "content": "checks finished",
      "ts": 3,
    },
    {
      "id": "assistant-current",
      "role": "assistant",
      "ts": 4,
      "blocks": [{
        "type": "question",
        "question_id": "question-current",
        "questions": [{"id": "current", "question": "Current choice?"}],
      }],
    },
  ])
  chat.pending_question_id = "question-current"
  chat.live_assistant = None
  chat.active_assistant_message_id = "assistant-current"
  db.commit()

  detail = client.get(f"/api/chats/{chat_id}", headers=auth)
  runtime = client.get(f"/api/chats/{chat_id}/runtime", headers=auth)

  assert detail.status_code == 200
  assert runtime.status_code == 200
  assert detail.json()["active_assistant_message_id"] == "assistant-current"
  assert runtime.json()["active_assistant_message_id"] == "assistant-current"
  assert runtime.json()["pending_question_id"] == "question-current"


def test_a_routine_app_activity_folds_into_the_compact_run_unless_it_failed():
  capture = {
    "type": "tool", "tool": "mcp__mobius_control__notes_remember",
    "status": "done", "routine": True, "tool_use_id": "save",
    "app_activity": {"status": "succeeded", "app_slug": "notes", "label": "Saved"},
  }

  def project(save):
    blocks = [
      {"type": "tool", "tool": "Bash", "status": "done", "tool_use_id": "a"},
      save,
      {"type": "tool", "tool": "Bash", "status": "done", "tool_use_id": "b"},
    ]
    return compact_messages_for_detail(
      [{"role": "assistant", "blocks": blocks}],
      message_offset=0, binding=EMPTY_RECALL_BINDING,
    )[0]["blocks"]

  # The shell treats a routine call as ordinary activity; history agrees.
  folded = project(capture)
  assert [block["type"] for block in folded] == ["activity"]
  assert folded[0]["tool_count"] == 3
  # A failed routine call keeps its own distinctive beat.
  failed = {**capture, "app_activity": {**capture["app_activity"], "status": "failed"}}
  # (one-step runs stay inline, so the split reads as three separate steps).
  assert [block.get("tool_use_id") for block in project(failed)] == ["a", "save", "b"]
  # So does an app activity that is not routine.
  plain = {key: value for key, value in capture.items() if key != "routine"}
  assert [block.get("tool_use_id") for block in project(plain)] == ["a", "save", "b"]


def test_request_actions_counted_without_leaking_detail_and_expand_by_evidence(client, auth, db):
  from app.tool_summaries import summarize_tool_input

  args = {"op": "resolve", "key": "format", "answer": "Plain text with headings and line breaks, without any formatting codes.",
          "source": "owner_message", "reason": "The owner's message."}
  tool = {"type": "tool", "tool": "mcp__mobius_control__owner_input", "status": "done"}
  resolve = {**tool, "input": json.dumps(args)}
  failed = {**resolve, "observation": {"outcome": "failed"}}
  refused = {**resolve, "output": json.dumps({"content": [{"text": '{"error":{"code":"refused"}}'}]})}
  added = {**tool, "input": "op=add, key=test, kind=approval, prompt=Publish?"}
  rejected = {**resolve, "output": '{"isError":true,"content":[{"text":"Invalid request"}]}'}
  blocks = [failed, refused, resolve, added, added, added, rejected]
  message = {"role": "assistant", "content": "Done", "blocks": blocks}
  assert json.loads(summarize_tool_input(tool["tool"], args)) == args
  created = client.post("/api/chats", headers=auth, json={"title": "Choices", "messages": [message]})
  chat_id = created.json()["id"]

  def record(prompt, reason):
    db.add(models.OwnerInputRequest(
      id=prompt, chat_id=chat_id, key="format", status="answered", answered_by="agent:owner_message",
      answer_json={"text": args["answer"]}, spec_json={"prompt": prompt}, outcome_json={"reason": reason},
    ))
    db.commit()

  record("Wrong prompt", "A different time")
  record("Which format?", args["reason"])
  path = f"/api/chats/{chat_id}"
  compact = client.get(path + "?limit=20&compact=1", headers=auth).json()["messages"][0]["blocks"][0]
  assert compact["tool_count"] == 7
  assert [entry["item"]["request_summary"] for entry in compact["entries"]] == [
    {"op": "resolve", "kind": "question", "count": 3, "failed": True},
    {"op": "resolve", "kind": "question", "count": 1, "failed": False},
    {"op": "add", "kind": "approval", "count": 3, "failed": False},
  ]
  assert all(s not in json.dumps(compact) for s in ["Plain text", "Which format?", "Publish?", "refused"])

  def expanded():
    detail = client.get(path + "/activity-detail?message_index=0&start=0&end=7", headers=auth)
    return [entry["item"].get("resolution_prompt") for entry in detail.json()["entries"]]

  assert expanded() == [None, None, "Which format?", None, None, None, None]
  assert client.get(path, headers=auth).json()["messages"][0]["blocks"][2]["resolution_prompt"] == "Which format?"
  record("Ambiguous", args["reason"])
  assert expanded() == [None] * 7
