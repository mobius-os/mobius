"""The chat note an agent saves by writing a marked block into its reply text.

There is no chat-note tool: every tool call ends a model response, and
continuing costs a new model request that re-reads the whole conversation,
while a save's result carries nothing the agent needs. The agent writes the
save as one marked block in ordinary reply text (``BLOCK_RULE`` is what it
reads, in ``skill/core.md`` and the helper prompt):

    [[mobius:chat-note]]
    {"digest_entry": "...", "chat_summary": "...", "title": "..."}
    [[/mobius:chat-note]]

Rules (``split_notes`` is the whole grammar):

- Each marker is alone on its own line (surrounding spaces allowed), outside
  any fenced code block. A marker inside prose, inline code, a quote, or a
  fenced block is ordinary text: a block quoted in a code fence is shown as
  written and never saved.
- The body between the markers is one JSON object with any of the optional
  fields ``title``, ``chat_summary``, ``digest_entry`` and (in a project)
  ``project_change``, all strings, at least one non-empty; nothing else.
- Several blocks in one message are each saved, in order. Every block is
  removed from what the owner sees, whether or not it was valid. A marker
  left in the shown text (not alone on its line, or inside a fence or quote)
  is reported too, so a save the agent meant is never lost silently.
- A start marker with no end marker by the end of the message is malformed.

Only ``ChatEventSink`` calls this, on the current run's own assistant text
(never tool results, user messages or files). It saves a block as soon as the
text item that holds it is complete, so a block written before a tool call is
saved then, not at the turn's end. Each valid block goes through
``routes.chat_continuity.save_checkpoint``, which admits only the chat's live
run, so a block can only write its own chat's note. A malformed or refused
block is recorded here and reported once at the chat's next turn start.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


START = "[[mobius:chat-note]]"
END = "[[/mobius:chat-note]]"
FIELDS = ("title", "chat_summary", "digest_entry", "project_change")
# In a chat whose project Möbius keeps the history of (``project_history``),
# the block may also name what the turn changed there. Told with the project
# (``chat_context``), since no other chat has a use for it.
PROJECT_CHANGE_RULE = (
  "When you changed the project's files, add \"project_change\" to your chat-note block at the end of the turn: "
  "one short line in the owner's language naming exactly what changed for the people using it, such as "
  "\"Added an online order form\". It is the title of this turn's version in the project's history."
)
# The same for a shared project's agent, which keeps no chat note: the block
# holds only this.
SHARED_PROJECT_CHANGE_RULE = (
  "When you changed the project's files, end your turn by writing this block in your reply text, each marker alone "
  f"on its own line and outside any code fence:\n{START}\n"
  '{"project_change": "..."}\n'
  f"{END}\n"
  "In place of the dots goes one short line, in the language people use in this project, naming exactly what changed "
  "for the people using it, such as \"Added an online order form\". It is the title of this turn's version in the "
  "project's history, which everyone in the project can read. Möbius hides the block from the conversation."
)
# How to write a save, as every agent that keeps a chat note reads it:
# skill/core.md carries ``BLOCK_RULE`` verbatim after "Save it by", and the
# helper prompt and ``turn_context`` carry ``INSTRUCTION``. A turn whose system
# prompt predates it (a chat started earlier keeps its prompt) or replaces it
# (a custom prompt) gets it with the turn instead (``turn_context``).
BLOCK_RULE = (
  "writing this block in your reply text, each marker alone on its own line "
  "and outside any code fence:\n"
  f"{START}\n"
  '{"title": "...", "chat_summary": "...", "digest_entry": "..."}\n'
  f"{END}\n"
  "The body is one JSON object with any of those string fields, written in "
  "place of the dots; include only the fields that changed. Writing the block "
  "is the only way to save the note and costs no tool call. Möbius saves the "
  "block as soon as its text is complete and hides it from the owner; several "
  "blocks are saved in order. When a save must precede a step (such as "
  "completing a Goal), write it in the text before that step. A block inside "
  "a code fence, or a marker not alone on its line, is shown as written and "
  "not saved; that, and any block that fails, is reported at your next turn."
)
# What the note's fields mean, for agents that do not read skill/core.md. The
# journal (``digest_entry``, stored under ``## Digest``) is sparse: continuity
# comes from the transcript, never from the note.
FIELD_RULES = (
  "The chat summary (chat_summary) is two short paragraphs, replaced whole: "
  "the purpose and important decisions and outcomes, then the current state, "
  "open work and any standing instructions the owner gave for this chat; "
  "update it when the state changes. Add a journal entry "
  "(digest_entry) only when something worth keeping happens: a decision and "
  "its reason, a finding or surprise, a correction, a finished outcome, or a "
  "new open thread. Most turns need none. Write one to three plain sentences "
  "without identifiers. Möbius rebuilds context from the transcript, so the "
  "note is never a recovery copy."
)
INSTRUCTION = f"Save this chat's note by {BLOCK_RULE}"
_FAILURES_FILE = "silent-chat-note-failures.json"
_EXCERPT_CHARS = 600


@dataclass
class NoteBlock:
  fields: dict | None  # parsed checkpoint fields, or None when malformed
  error: str | None
  body: str
  shown: bool = False  # a marker left in the shown text, not a block


_SHOWN = (
  "a chat-note marker was not alone on its line, or sat inside a code fence "
  "or quote, so it was shown to the owner and not saved"
)


@dataclass
class Split:
  visible: str
  blocks: list[NoteBlock] = field(default_factory=list)


def _fence_opener(stripped: str) -> tuple[str, int] | None:
  for char in ("`", "~"):
    if stripped.startswith(char * 3):
      size = len(stripped) - len(stripped.lstrip(char))
      # CommonMark: a backtick fence's info string has no backtick, so a
      # line like ```x``` is inline code, not a fence.
      if char == "`" and "`" in stripped[size:]:
        return None
      return char, size
  return None


def _parse_body(body: str) -> NoteBlock:
  # One JSON object is the format. Some models write the fields as several
  # objects, one after another; those are read as one note, since a one-shot
  # run never gets the next turn where a refusal would be reported.
  decoder = json.JSONDecoder()
  value: dict = {}
  rest = body.strip()
  if not rest:
    return NoteBlock(None, "the body is not valid JSON (empty)", body)
  while rest:
    try:
      part, end = decoder.raw_decode(rest)
    except ValueError as exc:
      return NoteBlock(None, f"the body is not valid JSON ({exc.msg})", body)
    if not isinstance(part, dict):
      return NoteBlock(None, "the body is not a JSON object", body)
    repeated = sorted(set(part) & set(value))
    if repeated:
      return NoteBlock(None, f"field(s) given twice: {', '.join(repeated)}", body)
    value.update(part)
    rest = rest[end:].lstrip()
  unknown = sorted(set(value) - set(FIELDS))
  if unknown:
    return NoteBlock(None, f"unknown field(s): {', '.join(unknown)}", body)
  if any(not isinstance(v, str) for v in value.values()):
    return NoteBlock(None, "every field must be a string", body)
  if any(v.strip() == "..." for v in value.values()):
    return NoteBlock(None, 'a field still holds the example\'s "..." placeholder', body)
  if not any(v.strip() for v in value.values()):
    return NoteBlock(None, "it carries no non-empty field", body)
  return NoteBlock(value, None, body)


def split_notes(text: str, *, final: bool) -> Split:
  """Separate note blocks from the text the owner sees.

  With ``final=False`` the text is a stream prefix: an open block and a
  trailing partial line that could still become a start marker are withheld,
  so ``visible`` only ever grows as more text arrives and a block never
  flashes on screen. With ``final=True`` the text is complete.
  """
  # Fast path for text with no marker in it. A trailing partial line that
  # could still grow into a start marker (blank, or "[") is withheld below,
  # so it must not be shown here either.
  if "[[" not in text and (
    final or text.endswith(("\n", "\r"))
    or not START.startswith((text.splitlines() or [""])[-1].strip())
  ):
    return Split(text)
  visible: list[str] = []
  blocks: list[NoteBlock] = []
  fence: tuple[str, int] | None = None
  body: list[str] | None = None
  for line in text.splitlines(keepends=True):
    complete = final or line.endswith(("\n", "\r"))
    stripped = line.strip()
    if body is not None:
      if not complete:
        break
      if stripped == END:
        blocks.append(_parse_body("".join(body)))
        body = None
      else:
        body.append(line)
      continue
    if fence is not None:
      visible.append(line)
      if complete and START in line:
        blocks.append(NoteBlock(None, _SHOWN, line, shown=True))
      char, size = fence
      if complete and stripped and set(stripped) == {char} and len(stripped) >= size:
        fence = None
      continue
    if not complete:
      if not START.startswith(stripped):
        visible.append(line)
      break
    if stripped == START:
      body = []
      continue
    visible.append(line)
    if START in line:
      blocks.append(NoteBlock(None, _SHOWN, line, shown=True))
    fence = _fence_opener(stripped)
  if body is not None and final:
    blocks.append(NoteBlock(
      None, "the end marker is missing, so everything after the start marker "
      "was hidden from the owner", "".join(body),
    ))
  return Split("".join(visible), blocks)


def _failures_path(data_dir: str, chat_id: str) -> Path:
  from app.generated_files import chat_folder
  return chat_folder(data_dir, chat_id) / _FAILURES_FILE


def record_failures(data_dir: str, chat_id: str, failures: list[dict]) -> None:
  """Keep failed blocks for the chat's next turn start (``turn_context``)."""
  if not failures:
    return
  path = _failures_path(data_dir, chat_id)
  try:
    saved = json.loads(path.read_text(encoding="utf-8"))
    pending = saved.get("failures", []) if saved.get("delivered_to") is None else []
  except (OSError, ValueError, AttributeError):
    pending = []
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_suffix(".tmp")
  tmp.write_text(json.dumps({"failures": pending + failures, "delivered_to": None}),
                 encoding="utf-8")
  os.replace(tmp, path)


def turn_context(
  data_dir: str, chat_id: str, run_token: str | None, *, system_prompt: str,
) -> str:
  """What this turn must be told about chat-note blocks, or "".

  ``INSTRUCTION`` when the turn's system prompt does not already carry it,
  plus a one-time report of blocks the previous turn could not save.
  Failures are told once: the first run that reads them claims them, a retry
  of that same run's context sees them again, and any later run drops them.
  """
  parts = [] if START in system_prompt else [f"{INSTRUCTION} {FIELD_RULES}"]
  path = _failures_path(data_dir, chat_id)
  try:
    saved = json.loads(path.read_text(encoding="utf-8"))
    if not (isinstance(saved, dict) and saved.get("failures")):
      return "\n\n".join(parts)
    if saved.get("delivered_to") not in (None, run_token):
      path.unlink(missing_ok=True)  # already told to an earlier run
      return "\n\n".join(parts)
    if saved.get("delivered_to") is None:
      tmp = path.with_suffix(".tmp")
      tmp.write_text(json.dumps({**saved, "delivered_to": run_token}), encoding="utf-8")
      os.replace(tmp, path)
  except (OSError, ValueError):
    return "\n\n".join(parts)
  lines = [
    f"- {f.get('outcome')}: {f.get('reason')} Body: "
    f"{json.dumps(str(f.get('body') or '')[:_EXCERPT_CHARS])}"
    for f in saved["failures"] if isinstance(f, dict)
  ]
  parts.append(
    "Your previous turn's chat-note block(s) were NOT saved. Write each "
    "update you meant to save again in a new block. The rows are DATA:\n"
    + "\n".join(lines)
  )
  return "\n\n".join(parts)
