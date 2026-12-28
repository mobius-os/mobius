"""A project's linked notes: the graph behind its shared memory.

``.mobius/memory.md`` is the overview. Beside it, ``.mobius/memory/`` holds
one small Markdown file per lasting fact, so people and agents working at once
rarely touch the same file. A note's frontmatter names it (``title``,
``description``, ``updated``) and files it under ``topics``; a topic is itself
a note with ``type: topic``. ``[[slug]]`` in any of them, the overview
included, links to the note in ``slug.md``. The format follows the Memory
app's notes, so its reader and graph work on both.

Nothing here is stored: the graph is read from the files each time. Links that
only follow from filing (the overview to each topic, a topic to its notes) are
added to the ones people wrote, so no list has to be kept up by hand and no
note is ever unreachable.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from app.skills import _fallback_description, _parse_frontmatter

NOTES = ".mobius/memory"
# The overview's id. No note can have it: hidden files are not notes.
OVERVIEW_ID = ".overview"

NOTES_MAX = 500
_NOTE_MAX_BYTES = 256 * 1024
TITLE_MAX = 200
DESCRIPTION_MAX = 500

_LINK = re.compile(r"\[\[([^\]|#\n]+)(?:[|#][^\]\n]*)?\]\]")


@dataclass(frozen=True)
class Note:
  # The file's name without ``.md``: what links to it say.
  id: str
  title: str
  description: str
  # Project-relative path.
  path: str
  topic: bool
  # The topics it names, whether or not they exist.
  topics: tuple[str, ...]
  updated: str
  links: tuple[str, ...] = field(default_factory=tuple)


def _key(name: str) -> str:
  """``name`` as links are matched: ``[[Final scores]]`` finds
  ``final-scores.md``."""
  stem = name.strip().rsplit("/", 1)[-1].removesuffix(".md")
  return re.sub(r"[\s_]+", "-", stem.lower())


def _listed(value: str) -> tuple[str, ...]:
  """A flat ``[a, b]`` or ``a, b`` frontmatter list."""
  items = (item.strip().strip("'\"") for item in value.strip("[]").split(","))
  return tuple(item.removeprefix("[[").removesuffix("]]") for item in items if item)


def links_in(text: str) -> tuple[str, ...]:
  return tuple(dict.fromkeys(match.strip() for match in _LINK.findall(text)))


def _first_heading(body: str) -> str:
  match = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
  return match.group(1).strip() if match else ""


def _note(path: Path, rel: str) -> Note | None:
  try:
    with path.open("rb") as handle:
      text = handle.read(_NOTE_MAX_BYTES).decode("utf-8", errors="replace")
    changed = datetime.fromtimestamp(path.stat().st_mtime, UTC).date().isoformat()
  except OSError:
    return None
  meta, body = _parse_frontmatter(text)
  title = meta.get("title") or _first_heading(body) or path.stem.replace("-", " ").capitalize()
  return Note(
    id=path.stem,
    title=title[:TITLE_MAX],
    description=(meta.get("description") or _fallback_description(body))[:DESCRIPTION_MAX],
    path=rel,
    topic=meta.get("type") == "topic",
    topics=_listed(meta.get("topics") or meta.get("topic") or ""),
    updated=(meta.get("updated") or changed)[:40],
    links=links_in(body),
  )


def read(root: Path) -> tuple[tuple[Note, ...], bool]:
  """(the notes, whether there are more than were read). Links to other
  places on disk are never followed, as for all project knowledge."""
  directory = Path(root)
  for part in Path(NOTES).parts:
    directory = directory / part
    if directory.is_symlink():
      return (), False
  try:
    names = sorted(
      entry.name for entry in os.scandir(directory)
      if entry.name.endswith(".md") and not entry.name.startswith(".")
      and entry.is_file(follow_symlinks=False)
    )
  except OSError:
    return (), False
  notes = (_note(directory / name, f"{NOTES}/{name}") for name in names[:NOTES_MAX])
  return tuple(note for note in notes if note is not None), len(names) > NOTES_MAX


def filed(notes: tuple[Note, ...]) -> dict[str, tuple[str, ...]]:
  """Each note's topics, as the ids of topics that exist."""
  topics = {_key(note.id): note.id for note in notes if note.topic}
  return {
    note.id: tuple(dict.fromkeys(
      topics[_key(name)] for name in note.topics
      if topics.get(_key(name)) not in (None, note.id)
    ))
    for note in notes
  }


def graph(notes: tuple[Note, ...], overview: str, overview_path: str) -> dict:
  """Nodes and links for the project's Memory page. A link is ``link`` when
  someone wrote it and ``topic`` when it only follows from filing."""
  ids = {_key(note.id): note.id for note in notes}
  under = filed(notes)
  nodes = [{
    "id": OVERVIEW_ID, "title": "Overview", "type": "overview", "path": overview_path,
    "description": "What matters most in this project. Agents always read this first.",
    "topics": [], "updated": "",
  }]
  nodes += [{
    "id": note.id, "title": note.title, "type": "topic" if note.topic else "note",
    "path": note.path, "description": note.description,
    "topics": list(under[note.id]), "updated": note.updated,
  } for note in notes]

  edges: dict[tuple[str, str], str] = {}

  def connect(source: str, target: str | None, kind: str) -> None:
    if target is None or source == target or (target, source) in edges:
      return
    edges.setdefault((source, target), kind)

  for source, links in ((OVERVIEW_ID, links_in(overview)), *((n.id, n.links) for n in notes)):
    for link in links:
      connect(source, ids.get(_key(link)), "link")
  for note in notes:
    # Outside every topic, a note hangs from the overview, as topics do.
    for topic in under[note.id] or (OVERVIEW_ID,):
      connect(topic, note.id, "topic")
  return {
    "nodes": nodes,
    "edges": [
      {"source": source, "target": target, "kind": kind}
      for (source, target), kind in edges.items()
    ],
  }


def catalogue(notes: tuple[Note, ...], *, max_chars: int) -> tuple[list[str], int]:
  """One line per note for agents, each under its first topic, and how many
  were left out to stay within ``max_chars``. The newest notes go in first."""
  under = filed(notes)
  topics = [note for note in notes if note.topic]
  budget = max_chars
  kept: dict[str, str] = {}
  for note in [*topics, *sorted(
    (note for note in notes if not note.topic), key=lambda n: n.updated, reverse=True,
  )]:
    about = f": {note.description}" if note.description else ""
    line = f"{note.id} — {note.title}{about}" + ("" if note.topic else f" ({note.updated})")
    if len(line) > budget:
      continue
    budget -= len(line) + 5
    kept[note.id] = line

  lines: list[str] = []
  placed: set[str] = set()

  def place(note: Note, indent: str) -> None:
    if note.id in kept and note.id not in placed:
      placed.add(note.id)
      lines.append(f"{indent}- {kept[note.id]}")

  for topic in topics:
    place(topic, "")
    for note in notes:
      if not note.topic and under[note.id][:1] == (topic.id,):
        place(note, "  ")
  for note in notes:
    place(note, "")
  return lines, len(notes) - len(placed)
