"""The provider-free handover a fresh session continues from: transcript first."""
import pytest

from app.chat_continuity import apply_checkpoint
from app.compaction import CompactionError
from app.direct_handover import HANDOVER_MAX_BYTES, build_direct_handover

JOURNAL_TITLE = "--- CHAT JOURNAL ---"
SUMMARY_TITLE = "--- CHAT SUMMARY ---"
RECENT_TITLE = "--- RECENT MESSAGES ---"
JOURNAL_OMITTED = "Older journal entries are omitted here"
MESSAGES_OMITTED = "Earlier messages are omitted here"


def _size(text: str) -> int:
  return len(text.encode("utf-8"))


def _turn(label: str, *, filler: int = 0) -> list[dict]:
  """One owner message and its answer, each carrying ``label`` for searching."""
  return [
    {"role": "user", "content": f"{label} owner message " + "q" * filler},
    {"role": "assistant", "content": f"{label} assistant answer " + "a" * filler},
  ]


def _note(summary: str, journal: str) -> str:
  """A note with a summary and a journal (stored under ``## Digest``)."""
  return f"---\ntype: chat\n---\n## Summary\n{summary}\n\n## Digest\n{journal}\n"


def _entries(count: int, *, each_bytes: int = 4_000) -> str:
  """Journal entries ENTRY-000.., each one paragraph of about ``each_bytes``."""
  return "\n\n".join(
    f"ENTRY-{index:03d} " + "w" * (each_bytes - 10) for index in range(count)
  )


def test_handover_shows_every_message_that_fits_with_the_summary_and_journal():
  """The journal never stands in for a message: a short chat is handed over whole."""
  messages = _turn("EARLIER") + [{"role": "user", "content": "TAIL follow-up"}]
  note = apply_checkpoint(
    None, name="chat", summary="Building feature X.",
    digest="Decision: keep the API stable.",
  )

  handover = build_direct_handover(note, messages)

  assert "Decision: keep the API stable." in handover
  assert "Building feature X." in handover
  assert JOURNAL_TITLE in handover and RECENT_TITLE in handover
  for text in ("EARLIER owner message", "EARLIER assistant answer", "TAIL follow-up"):
    assert text in handover
  assert MESSAGES_OMITTED not in handover
  assert "digest" not in handover.lower()


def test_handover_describes_the_journal_truthfully():
  handover = build_direct_handover(_note("s", "Decision: x."), _turn("ONE"))

  assert "journal" in handover
  assert "not a full record" in handover


def test_handover_ignores_a_legacy_recovery_coverage_line():
  """Older notes keep the retired coverage binding; it must change nothing.

  Even a binding claiming to cover every message hides none of them.
  """
  messages = _turn("COVERED") + [{"role": "user", "content": "TAIL"}]
  legacy = (
    "---\ntype: chat\ndescription: chat\n"
    'recovery_coverage: {"digest_sha256": "x", "message_count": 3, '
    '"messages_sha256": "y"}\n---\n'
    "## Summary\n\nOld summary.\n\n## Digest\n\nOld decision.\n"
  )

  handover = build_direct_handover(legacy, messages)

  assert "COVERED owner message" in handover and "TAIL" in handover
  assert "Old decision." in handover and "Old summary." in handover
  assert "recovery_coverage" not in handover


def test_chat_without_a_note_hands_over_a_small_transcript_whole():
  messages = _turn("FIRST") + _turn("SECOND")

  handover = build_direct_handover("", messages)

  assert RECENT_TITLE in handover
  assert JOURNAL_TITLE not in handover
  assert SUMMARY_TITLE not in handover
  assert MESSAGES_OMITTED not in handover
  for label in ("FIRST", "SECOND"):
    assert f"{label} owner message" in handover
    assert f"{label} assistant answer" in handover
  assert handover.index("FIRST owner message") < handover.index("SECOND owner message")


def test_oversized_journal_keeps_newest_entries_and_the_summary_within_the_budget():
  note = _note("SUMMARY-MARK still current.", _entries(40))

  handover = build_direct_handover(note, [])

  assert _size(handover) <= HANDOVER_MAX_BYTES
  assert "SUMMARY-MARK still current." in handover
  assert "ENTRY-039" in handover
  assert "ENTRY-000" not in handover
  assert JOURNAL_OMITTED in handover
  kept = [i for i in range(40) if f"ENTRY-{i:03d}" in handover]
  assert kept == list(range(kept[0], 40)), "the kept entries must be the newest, unbroken"


def test_long_transcript_and_tiny_journal_keep_the_newest_messages_and_the_journal():
  """The newest messages fill the budget, and a short journal still fits beside them."""
  messages = [
    {"role": "user", "content": f"MSG-{index:04d} " + "y" * 1_000}
    for index in range(2_000)
  ]
  note = _note("SUMMARY-MARK", "JOURNAL-MARK: tags are stored per note.")

  handover = build_direct_handover(note, messages)

  assert _size(handover) <= HANDOVER_MAX_BYTES
  assert "JOURNAL-MARK: tags are stored per note." in handover
  assert "SUMMARY-MARK" in handover
  assert "MSG-1999" in handover
  assert "MSG-0000" not in handover
  assert MESSAGES_OMITTED in handover
  kept = [i for i in range(2_000) if f"MSG-{i:04d}" in handover]
  assert kept == list(range(kept[0], 2_000)), "the kept messages must be the newest, unbroken"
  # Messages, not the note, take the room a tiny journal leaves.
  assert len(kept) > 40


def test_recent_messages_take_priority_over_a_long_journal():
  """A long journal keeps only its reserved share; the messages get the rest."""
  messages = [
    {"role": "user", "content": f"MSG-{index:03d} " + "y" * 1_000}
    for index in range(80)
  ]
  note = _note("SUMMARY-MARK", _entries(40))

  handover = build_direct_handover(note, messages)

  assert _size(handover) <= HANDOVER_MAX_BYTES
  assert "MSG-079" in handover and "MSG-000" not in handover
  assert "SUMMARY-MARK" in handover
  assert "ENTRY-039" in handover and JOURNAL_OMITTED in handover
  shown_messages = sum(f"MSG-{i:03d}" in handover for i in range(80))
  shown_entries = sum(f"ENTRY-{i:03d}" in handover for i in range(40))
  assert shown_messages * 1_000 > shown_entries * 4_000


@pytest.mark.parametrize("unit", ["🙂", "日本語", "é"])
@pytest.mark.parametrize("offset", [0, 1, 2, 3])
def test_multibyte_text_at_a_cut_boundary_stays_valid_and_within_the_budget(unit, offset):
  # A single unbroken paragraph forces a cut inside the text, wherever
  # ``offset`` happens to put the multi-byte characters relative to it.
  huge = "a" * offset + unit * 80_000
  messages = [{"role": "user", "content": huge}]

  from_transcript = build_direct_handover("", messages)
  from_journal = build_direct_handover(_note("s", huge), [])

  for handover in (from_transcript, from_journal):
    assert _size(handover) <= HANDOVER_MAX_BYTES
    assert "�" not in handover
    assert unit in handover


def test_earlier_provider_handovers_are_not_copied_into_the_next_one():
  messages = [
    {"role": "user", "content": "REAL owner request"},
    {"role": "assistant", "content": "REAL answer"},
    {"role": "assistant", "kind": "compaction", "content": "STALE-BRIEFING from an earlier switch"},
    {"role": "user", "content": "REAL follow-up"},
  ]

  handover = build_direct_handover("", messages)

  assert "STALE-BRIEFING" not in handover
  for text in ("REAL owner request", "REAL answer", "REAL follow-up"):
    assert text in handover


@pytest.mark.parametrize(
  "messages",
  [
    [],
    [{"role": "assistant", "kind": "compaction", "content": "only an earlier handover"}],
    [{"role": "user", "content": "   "}],
  ],
  ids=["no-messages", "only-an-earlier-handover", "blank-message"],
)
def test_chat_with_no_content_has_nothing_to_hand_over(messages):
  with pytest.raises(CompactionError, match="Nothing to hand over"):
    build_direct_handover("", messages)


def test_summary_alone_is_not_a_handover_when_the_chat_has_no_journal_or_messages():
  with pytest.raises(CompactionError, match="Nothing to hand over"):
    build_direct_handover(_note("Only a summary.", ""), [])


def test_a_long_final_turn_uses_the_room_a_short_journal_leaves():
  """The note's reserved share is a ceiling on what it takes from messages."""
  note = _note("Short.", "Decision: keep it small.")
  messages = [
    {"role": "user", "content": f"MSG-{index:03d} " + "y" * 1_000}
    for index in range(50)
  ]

  handover = build_direct_handover(note, messages)

  assert "MSG-000" in handover and "MSG-049" in handover
  assert MESSAGES_OMITTED not in handover
  assert _size(handover) <= HANDOVER_MAX_BYTES


def test_a_row_whose_content_is_not_text_is_skipped_instead_of_failing_the_turn():
  messages = [
    {"role": "user", "content": [{"type": "text", "text": "STRUCTURED"}]},
    {"role": "assistant", "content": None},
    {"role": "user", "content": "PLAIN follow-up"},
  ]

  handover = build_direct_handover("", messages)

  assert "PLAIN follow-up" in handover
  assert "STRUCTURED" not in handover


def test_a_paragraph_starting_exactly_at_the_cut_is_kept_whole():
  from app.direct_handover import newest_paragraphs_within

  text = "OLD " + "o" * 96 + "\n\n" + "NEW " + "n" * 96

  kept, cut = newest_paragraphs_within(text, 100)

  assert cut is True
  assert kept == "NEW " + "n" * 96


def test_an_oversized_summary_cannot_crowd_out_the_journal():
  """Each note part keeps its reserved share; a cut part says it was cut."""
  note = _note("s" * 70_000, "JOURNAL-MARK decision")

  handover = build_direct_handover(note, _turn("RECENT"))

  assert "JOURNAL-MARK decision" in handover
  assert "The start of the summary is omitted here" in handover
  assert "RECENT owner message" in handover
  assert _size(handover) <= HANDOVER_MAX_BYTES


def test_a_part_cut_away_entirely_still_says_it_was_left_out():
  from app.direct_handover import _section

  assert _section("CHAT JOURNAL", "", "Older journal entries are omitted here") == (
    "--- CHAT JOURNAL ---\n[Older journal entries are omitted here]"
  )
  assert _section("CHAT JOURNAL", "", False) == ""


def test_an_oversized_opening_request_keeps_its_start_and_says_it_was_cut():
  task = "TASK-START audit the runs. " + "t" * 80_000
  messages = [{"role": "user", "content": task}] + [
    {"role": "assistant", "content": f"STEP-{index:02d} " + "p" * 3_000}
    for index in range(30)
  ]

  handover = build_direct_handover("", messages, keep_opening_request=True)

  assert "USER: TASK-START audit the runs." in handover
  assert "Only the start of the opening request is shown" in handover
  assert "STEP-29" in handover
  assert _size(handover) <= HANDOVER_MAX_BYTES


def test_a_kept_opening_request_is_not_repeated_when_recent_messages_show_it():
  messages = [
    {"role": "user", "content": "TASK: audit the three runs"},
    {"role": "assistant", "content": "LATEST progress"},
  ]

  handover = build_direct_handover("", messages, keep_opening_request=True)

  assert handover.count("TASK: audit the three runs") == 1
  assert "--- OPENING REQUEST ---" not in handover


def test_a_note_that_cannot_be_read_counts_as_no_note(tmp_path):
  from app.chat_continuity import note_path, read_note

  assert read_note(tmp_path, "missing-chat") == ""
  damaged = note_path(tmp_path, "damaged-chat")
  damaged.parent.mkdir(parents=True)
  damaged.write_bytes(b"## Digest\n\xff\xfe not utf-8")
  assert read_note(tmp_path, "damaged-chat") == ""


BRIEFING_TITLE = "--- EARLIER BRIEFING OF THIS CHAT"


def _long_chat_after_compaction(briefing: str, *, row_extra: dict | None = None) -> list[dict]:
  """Old messages, a compaction row, then more messages than the window holds."""
  old = [{"role": "user", "content": f"OLD-{i:03d} " + "o" * 1_000} for i in range(30)]
  row = {"role": "assistant", "kind": "compaction", "content": briefing, **(row_extra or {})}
  new = [{"role": "user", "content": f"NEW-{i:03d} " + "n" * 1_000} for i in range(120)]
  return old + [row] + new


def test_a_compacted_long_chat_keeps_its_earlier_briefing_beside_the_newest_messages():
  """The briefing is the only account of history the recent window leaves out."""
  messages = _long_chat_after_compaction("BRIEFING-MARK: the goal is a notes app.")

  handover = build_direct_handover(_note("SUMMARY-MARK", "JOURNAL-MARK"), messages)

  assert _size(handover) <= HANDOVER_MAX_BYTES
  assert "BRIEFING-MARK: the goal is a notes app." in handover
  assert "NEW-119" in handover and "OLD-000" not in handover
  assert "SUMMARY-MARK" in handover and "JOURNAL-MARK" in handover
  order = [handover.index(t) for t in (JOURNAL_TITLE, BRIEFING_TITLE, RECENT_TITLE)]
  assert order == sorted(order)


def test_no_earlier_briefing_when_every_message_fits():
  messages = [{"role": "assistant", "kind": "compaction", "content": "BRIEFING-MARK"}]
  messages += _turn("AFTER")

  handover = build_direct_handover("", messages)

  assert "BRIEFING-MARK" not in handover and BRIEFING_TITLE not in handover


@pytest.mark.parametrize("kind", ["direct", "recovery"])
def test_a_direct_handover_row_is_never_carried_forward_as_a_briefing(kind):
  """Only a model-written briefing qualifies, so handovers never nest."""
  messages = _long_chat_after_compaction(
    "HANDOVER-COPY of saved state", row_extra={"handover": kind},
  )

  handover = build_direct_handover("", messages)

  assert "HANDOVER-COPY" not in handover and BRIEFING_TITLE not in handover


def test_a_huge_earlier_briefing_keeps_its_start_within_the_budget():
  briefing = "GOAL-MARK first paragraph.\n\n" + "detail " * 20_000 + "\n\nCLOSING-MARK"
  messages = _long_chat_after_compaction(briefing)

  handover = build_direct_handover(_note("s", _entries(10)), messages)

  assert _size(handover) <= HANDOVER_MAX_BYTES
  assert "GOAL-MARK first paragraph." in handover and "CLOSING-MARK" not in handover
  assert "Only the start of this briefing is shown" in handover
  assert "NEW-119" in handover

