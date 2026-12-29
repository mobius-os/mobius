"""A project's shared memory as linked notes: read from its files, always
connected, listed to agents one line each."""

import os
from pathlib import Path

from app import models, project_knowledge, project_notes
from app.config import get_settings
from tests.test_project_knowledge import LOCAL, _member, _project, _read, _root, _write


def _put(root: Path, name: str, body: str = "Because.\n", **meta) -> None:
  path = root / project_notes.NOTES / f"{name}.md"
  path.parent.mkdir(parents=True, exist_ok=True)
  front = "".join(f"{key}: {value}\n" for key, value in meta.items())
  path.write_text(f"---\n{front}---\n\n{body}" if meta else body, encoding="utf-8")


def _edges(root: Path, overview: str = "") -> dict:
  notes, _ = project_notes.read(root)
  found = project_notes.graph(notes, overview, project_knowledge.MEMORY)["edges"]
  return {(edge["source"], edge["target"]): edge["kind"] for edge in found}


def test_written_links_and_filing_connect_every_note(tmp_path):
  _put(tmp_path, "scores", type="topic", title="Scores")
  _put(tmp_path, "final-scores", "See [[How ranges are counted|ranges]].\n", title="Final", topics="[scores]")
  _put(tmp_path, "how-ranges-are-counted", "Back to [[final-scores]] and [[gone]].\n", topics="scores, no-such-topic")
  _put(tmp_path, "loose", "# A loose note\n\nNo frontmatter.\n")
  overview = project_notes.OVERVIEW_ID

  assert _edges(tmp_path, "Start with [[final-scores]].") == {
    (overview, "final-scores"): "link",
    ("final-scores", "how-ranges-are-counted"): "link",
    (overview, "scores"): "topic",
    ("scores", "final-scores"): "topic",
    ("scores", "how-ranges-are-counted"): "topic",
    (overview, "loose"): "topic",
  }
  loose = next(note for note in project_notes.read(tmp_path)[0] if note.id == "loose")
  assert (loose.title, loose.description) == ("A loose note", "No frontmatter.")
  assert len(loose.updated) == len("2026-12-24")


def test_only_regular_files_in_the_folder_are_notes(tmp_path, monkeypatch):
  outside = tmp_path / "secret.md"
  outside.write_text("Private.\n")
  root = tmp_path / "project"
  _put(root, "real")
  _put(root, ".hidden")
  (root / project_notes.NOTES / "leak.md").symlink_to(outside)
  (root / project_notes.NOTES / "folder.md").mkdir()
  notes, more = project_notes.read(root)
  assert [note.id for note in notes] == ["real"] and more is False

  _put(root, "second")
  monkeypatch.setattr(project_notes, "NOTES_MAX", 1)
  notes, more = project_notes.read(root)
  assert len(notes) == 1 and more is True

  linked = tmp_path / "linked"
  (linked / ".mobius").mkdir(parents=True)
  os.symlink(root / project_notes.NOTES, linked / project_notes.NOTES)
  assert project_notes.read(linked) == ((), False)


def test_agents_get_one_line_per_note_and_the_newest_when_space_runs_out(tmp_path):
  _put(tmp_path, "scores", type="topic", title="Scores", description="Results.")
  _put(tmp_path, "old", title="Old", description="x" * 60, topics="[scores]", updated="2026-01-01")
  _put(tmp_path, "new", title="New", description="y" * 60, topics="[scores]", updated="2026-12-01")
  notes, _ = project_notes.read(tmp_path)
  lines, left_out = project_notes.catalogue(notes, max_chars=1_000)
  assert lines[0] == "- scores — Scores: Results." and left_out == 0
  assert lines[1].startswith("  - new — New: y") and lines[1].endswith("(2026-12-01)")
  lines, left_out = project_notes.catalogue(notes, max_chars=130)
  assert left_out == 1 and lines[1].startswith("  - new — New")

  block = project_knowledge.agent_block(
    project_knowledge.read(tmp_path / "data", LOCAL, tmp_path), root=Path("/copy"), for_owner=False,
  )
  assert "- scores — Scores: Results." in block
  assert "/copy/.mobius/memory/<name>.md" in block and "xxxx" in block


def test_notes_are_project_files_everyone_there_can_read_and_edit(client, auth, db):
  pid = _project(client, auth)["id"]
  empty = client.get(f"/api/projects/{pid}/knowledge/notes", headers=auth).json()
  assert [node["type"] for node in empty["nodes"]] == ["overview"] and empty["edges"] == []

  _, member = _member(client, auth, pid)
  _write(client, member, pid, ".mobius/memory/boss.md", "---\ntitle: The boss is Oni-Kage\n---\n\nChosen.\n")
  for headers in (auth, member):
    view = client.get(f"/api/projects/{pid}/knowledge/notes", headers=headers).json()
    assert [node["title"] for node in view["nodes"]] == ["Overview", "The boss is Oni-Kage"]
    assert view["nodes"][1]["path"] == ".mobius/memory/boss.md"
  assert "The boss is Oni-Kage" in project_knowledge.agent_block(
    _read(db, pid), root=_root(db, pid), for_owner=True,
  )


def test_a_compacted_turn_is_pointed_at_the_notes(client, auth, db):
  project = _project(client, auth)
  root = _root(db, project["id"])

  def clause():
    row = db.get(models.Project, project["id"])
    return project_knowledge.reread_clause(
      project_knowledge.read(Path(get_settings().data_dir), row, root), root,
    ) or ""

  assert project_notes.NOTES not in clause()
  _put(root, "prices", title="Prices in KM")
  assert f"notes, one fact per file, are in {root / project_notes.NOTES}" in clause()
