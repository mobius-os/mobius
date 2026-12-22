"""The agent-authored chat note at ``shared/memory/chats/<id>/index.md``.

The working agent saves its chat's name, short ``## Summary``, and entries for
its journal, the append-only ``## Digest`` section, as chat-note blocks in its
reply text (``app.silent_chat_note``). This module applies one save to the note
in the format every reader already parses (new-session context, provider
handoff, Memory, Reflection), so there is no second store to keep in sync and
no format version to branch on.

The journal is sparse by design: decisions and findings recorded when they
happened, not a full record. Continuity never depends on it; a fresh session
is rebuilt from the transcript Möbius always keeps (``app.direct_handover``).
"""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from app.chat_notes import (
  extract_chat_summary,
  extract_full_digest,
  extract_section,
  is_section_heading,
)

# Frontmatter written by retired writers (the turn-end publisher, the
# short-lived journal projection, and the retired digest-coverage binding that
# once let the digest stand in for transcript messages). Readers ignore these
# keys; the next save drops them.
_RETIRED_KEYS = frozenset({
  "source_message_count", "source_messages_sha256", "continuity_version", "revision",
  "recovery_coverage",
})


def _as_note_text(value: str) -> str:
  # Readers split lines with str.splitlines(), which also breaks on "\r",
  # U+2028 and similar. Write only "\n" so a heading cannot hide behind them
  # and the saved text is the text readers rebuild. Then
  # demote every line a reader would take as a section heading, using the
  # readers' own test, so agent text cannot add or split a section.
  return "\n".join(
    "#" + line.lstrip() if is_section_heading(line) else line
    for line in value.strip().splitlines()
  )


def note_path(data_dir: str | Path, chat_id: str) -> Path:
  return Path(data_dir) / "shared" / "memory" / "chats" / chat_id / "index.md"


def read_note(data_dir: str | Path, chat_id: str) -> str:
  """Return the chat's note text, or "" when it has none that can be read.

  A missing or damaged note must never fail the turn or switch that only
  wanted its help: the caller continues from the transcript alone.
  """
  try:
    return note_path(data_dir, chat_id).read_text(encoding="utf-8")
  except (OSError, UnicodeDecodeError):
    return ""


def _split_frontmatter(text: str) -> tuple[list[str], str]:
  if text.startswith("---\n"):
    end = text.find("\n---", 3)
    if end != -1:
      return text[4:end].splitlines(), text[end + 4:].lstrip("\n")
  return [], text


def apply_checkpoint(
  note: str | None,
  *,
  name: str,
  summary: str | None = None,
  digest: str | None = None,
  now: datetime | None = None,
) -> str:
  """Return ``note`` with one save applied; other sections are preserved.

  ``summary`` replaces the short chat summary. ``digest`` appends one
  timestamped entry to the journal (the ``## Digest`` section). The name always mirrors the chat's
  committed title, so owner renames are picked up on the next save.
  """
  meta, body = _split_frontmatter(note or "")
  meta = [
    line for line in meta
    if line.partition(":")[0].strip() not in _RETIRED_KEYS | {"description", "type"}
  ]
  old_summary = extract_chat_summary(body)
  full = extract_full_digest(body)
  if full is None and old_summary is None and "\n## " not in f"\n{body}":
    full = body.strip() or None  # A section-less legacy note is history.
  if digest:
    stamp = (now or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC")
    entry = f"### {stamp}\n\n{_as_note_text(digest)}"
    full = f"{full}\n\n{entry}" if full else entry
  current = _as_note_text(summary) if summary is not None else old_summary

  one_line_name = " ".join(name.split())
  parts = ["---", "type: chat", f"description: {one_line_name}", *meta, "---", ""]
  parts += ["## Summary", "", current or "", ""]
  parts += ["## Digest", "", full or "", ""]
  for heading in ("Facts & intent", "Related"):
    kept = extract_section(body, heading)
    if kept:
      parts += [f"## {heading}", "", kept, ""]
  return "\n".join(parts).rstrip() + "\n"


def write_note(path: Path, text: str) -> None:
  """Atomically replace one note."""
  path.parent.mkdir(parents=True, exist_ok=True)
  fd, tmp = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=path.parent)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      handle.write(text)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(tmp, path)
  except BaseException:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise
