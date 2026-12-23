"""Display limits and read pages for agent-written Goal and peer text.

Agent input to a Goal plan is not capped where it is written: the store keeps
it whole and the paged reads return it whole. The per-turn Goal brief shows
each task text and the next action within these display limits. They equal
the input caps those fields had before they became uncapped, so any plan
valid then is shown exactly as before; a longer text becomes a marked excerpt
naming the paged read. The Goal objective was never capped (an owner's /goal
is not) and is shown whole, as before.
"""

import re

TITLE_CHARS = 160
# A task's note, result and completion condition.
TEXT_CHARS = 1_000
# A Goal's next action and a deferral (hold) reason.
NEXT_ACTION_CHARS = 2_000
# Entries all brief lists share, and dependency ids per task, as a plan held them.
LIST_ITEMS = 64
DEPENDENCY_IDS = 16

# Peer notes and work claims are not capped where they are written. These
# limits apply where Möbius repeats them: a note in a turn's coordination
# block and its send receipt (and the transcript card), a claim tool result, a
# transfer notice and a dependency notice. Each equals the input cap that text
# once had, so anything that fit then is shown exactly as before; a longer text
# becomes a marked excerpt naming its paged full read (read_more with
# message_id, or with work_key, field and digest) and stays whole in storage.
PEER_NOTE_CHARS = 4_000
CLAIM_SUMMARY_CHARS = 500
CLAIM_TEXT_CHARS = 1_000  # a takeover reason or an outcome


# The open owner-request list a top-level turn carries, and an in-turn
# compaction restores, is a summary within these limits; `owner_input` with
# op list returns every row whole. The whole block body (serialized, ASCII)
# fits OPEN_REQUESTS_CONTEXT_CHARS, so the block with its preamble and the
# compaction lead stays under the 10,000 characters Claude Code keeps inline
# from one hook's additionalContext. Long prompts and blocked-work text are
# marked excerpts; if the rows still do not fit, they drop their option
# labels, secret field labels and blocked-work text, then, newest
# first, keep only their identity.
OPEN_REQUESTS_CONTEXT_CHARS = 7_000
OPEN_REQUEST_PROMPT_CHARS = 600
OPEN_REQUEST_WORK_CHARS = 300
OPEN_REQUEST_COMPACT_PROMPT_CHARS = 160


# A change's reply echoes at most this much of one text and this many ids;
# a refusal names this many ids and counts the rest.
REPLY_TEXT_CHARS = 4_000
REPLY_IDS = 50
REFUSAL_IDS = 10


# The whole of one control-tool result, page and footer together, in UTF-8
# bytes. Codex keeps 10,000 tokens of a tool result, counted as 4 bytes each
# (40,000 bytes) including the short wall-time header it adds, and cuts the
# middle out of anything longer; Claude Code keeps about 25k tokens. Bytes,
# not characters, so CJK and other multi-byte text stays within it too.
READ_PAGE_BYTES = 39_000


def text_page(text: str, offset: int = 0, budget: int = READ_PAGE_BYTES) -> dict:
  """One page of ``text`` from character ``offset``, within ``budget`` bytes.

  Pages end on character boundaries; offsets count characters.
  """
  offset = max(int(offset), 0)
  if offset and offset >= len(text):
    raise ValueError(
      f"offset {offset} is past the end of this {len(text)}-character result; "
      "start again from offset 0"
    )
  low, high = 0, min(len(text) - offset, budget)
  while low < high:  # the most characters whose UTF-8 form fits one page
    middle = (low + high + 1) // 2
    if len(text[offset:offset + middle].encode("utf-8", "surrogatepass")) <= budget:
      low = middle
    else:
      high = middle - 1
  end = offset + low
  return {
    "text": text[offset:end], "offset": offset, "total_chars": len(text),
    "next_offset": end if end < len(text) else None,
  }


_EXCERPT_MARKER = re.compile(r"… \[excerpt: \d+ of \d+ characters; [^\]]*\]$")


def without_excerpt_marker(text: str) -> str:
  """An excerpt's head ending in "…", for a reader its marker's read is not for."""
  return _EXCERPT_MARKER.sub("…", text)


def excerpt(text: str, limit: int, read_full: str, *, total: int | None = None) -> str:
  """``text`` whole if it fits ``limit`` characters, else a marked excerpt.

  The excerpt is its head plus a marker naming ``read_full``, together within
  ``limit`` whenever the marker alone fits. ``total`` is the whole text's
  length when ``text`` is already only its head.
  """
  total = len(text) if total is None else total
  if total <= limit:
    return text
  # A shorter head never needs more digits than ``limit``, so reserving the
  # marker as it reads for a ``limit``-long head is enough.
  room = limit - len(f"… [excerpt: {limit} of {total} characters; {read_full}]")
  head = text[:max(room, 0)].rstrip()
  return f"{head}… [excerpt: {len(head)} of {total} characters; {read_full}]"
