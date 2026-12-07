"""The owner's OK before a shared project's agent removes many files: only a
tap on that exact card of this chat counts, and it is carried out once."""

from __future__ import annotations

import uuid

from app import deletion_cards

CHAT = "chat-1"


def _saved(paths: list[str], selected=None, *, chat=CHAT):
  """A saved removal card in the transcript plus its action kept server-side."""
  question_id = str(uuid.uuid4())
  deletion_cards.remember(question_id, chat, deletion_cards.deletion_action(paths, "d1"))
  block = {"type": "question", "question_id": question_id,
           **deletion_cards.deletion_card_payload(paths)}
  if selected is not None:
    block["selected_options"] = {deletion_cards.QUESTION_ID: selected}
    block["answers"] = {"x": "whatever"}
  return question_id, block


def test_a_removal_card_lists_the_files_and_is_an_ordinary_card():
  paths = [f"f{i}.txt" for i in range(20)]
  card = deletion_cards.deletion_card_payload(paths)
  text = card["questions"][0]["question"]
  assert "20 files" in text and "and 5 more" in text
  assert [o["id"] for o in card["questions"][0]["options"]] == ["remove", "keep"]
  # The Restart card's reserved field would make the card unanswerable.
  assert "platform_action" not in card


def test_only_an_explicit_tap_on_that_exact_card_of_this_chat_counts():
  qid, card = _saved(["a.txt", "b.txt"], ["keep"])
  action, option = deletion_cards.chosen(card, qid, CHAT)
  assert action["type"] == "confirm_deletions" and action["paths"] == ["a.txt", "b.txt"]
  assert option == "keep"
  assert deletion_cards.chosen(card, qid, "another-chat") is None          # not this chat's card
  assert deletion_cards.chosen(card, str(uuid.uuid4()), CHAT) is None      # another card
  _qid, unanswered = _saved(["a.txt"])
  assert deletion_cards.chosen(unanswered, _qid, CHAT) is None
  _qid, typed = _saved(["a.txt"])
  typed["answers"] = {"x": "Remove them"}                                  # typed, not tapped
  assert deletion_cards.chosen(typed, _qid, CHAT) is None
  stranger = {"type": "question", "question_id": "q-none",
              "selected_options": {deletion_cards.QUESTION_ID: ["remove"]}}
  assert deletion_cards.chosen(stranger, "q-none", CHAT) is None           # no kept action


def test_ordinary_agents_are_never_offered_the_removal_tools():
  # Only a shared project's room offers them (project_agent_access.ProjectRoom).
  from app.platform_tools import DELETION_TOOL_NAMES, expected_control_tool_names
  removal = set(DELETION_TOOL_NAMES)
  for top_level in (True, False):
    assert not removal & set(expected_control_tool_names(top_level=top_level))
