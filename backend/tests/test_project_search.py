"""Project search covers every shared file and pages through all matches."""

import json
import os
from urllib.parse import urlsplit

import pytest

from app import project_search


def _write(root, path, content):
  target = root / path
  target.parent.mkdir(parents=True, exist_ok=True)
  if isinstance(content, bytes):
    target.write_bytes(content)
  else:
    target.write_text(content, encoding="utf-8")


def _all_pages(root, query):
  names, lines, cursor, pages = [], [], None, 0
  while True:
    page = project_search.search(root, query, cursor)
    names += page["names"]
    lines += page["lines"]
    pages += 1
    cursor = page["next"]
    if cursor is None:
      return names, lines, pages


def test_every_file_is_searched_and_every_match_is_reachable(tmp_path, monkeypatch):
  monkeypatch.setattr(project_search, "PAGE_SIZE", 7)
  for number in range(450):
    _write(tmp_path, f"notes/{number:03}.md", f"intro\nthe needle {number}\nend\nNEEDLE again\n")

  names, lines, pages = _all_pages(tmp_path, "needle")

  assert names == []
  # Two lines in each of 450 files: nothing is sampled or dropped.
  assert len(lines) == 900
  assert len({(row["path"], row["line"]) for row in lines}) == 900
  assert {row["line"] for row in lines} == {2, 4}
  assert pages == 900 // 7 + 1
  assert lines[0] == {"path": "notes/000.md", "name": "000.md", "line": 2, "text": "the needle 0"}


def test_names_come_first_best_match_first_then_lines(tmp_path, monkeypatch):
  monkeypatch.setattr(project_search, "PAGE_SIZE", 2)
  _write(tmp_path, "docs/old-report.md", "x")
  _write(tmp_path, "report.md", "x")
  _write(tmp_path, "a/report-2024.md", "x")
  _write(tmp_path, "summary.txt", "see the REPORT\n")

  first = project_search.search(tmp_path, "report")
  assert [row["path"] for row in first["names"]] == ["report.md", "a/report-2024.md"]
  assert first["lines"] == []

  second = project_search.search(tmp_path, "report", first["next"])
  assert [row["path"] for row in second["names"]] == ["docs/old-report.md"]
  # The rest of the page is filled from the text inside files.
  assert [(row["path"], row["line"]) for row in second["lines"]] == [("summary.txt", 1)]
  assert second["next"] is None


def test_a_page_cut_inside_one_file_continues_at_the_next_line(tmp_path, monkeypatch):
  monkeypatch.setattr(project_search, "PAGE_SIZE", 3)
  _write(tmp_path, "log.txt", "\n".join("hit" for _ in range(10)))

  _, lines, _ = _all_pages(tmp_path, "hit")

  assert [row["line"] for row in lines] == list(range(1, 11))


def test_a_slow_page_stops_early_and_the_next_one_resumes(tmp_path, monkeypatch):
  monkeypatch.setattr(project_search, "TIME_BUDGET_S", -1)
  for name in ("a.md", "b.md", "c.md"):
    _write(tmp_path, name, "match\n")

  page = project_search.search(tmp_path, "match", "t:0::")
  assert [row["path"] for row in page["lines"]] == ["a.md"]
  assert page["next"] == "t:0::a.md"
  _, lines, _ = _all_pages(tmp_path, "match")
  assert [row["path"] for row in lines] == ["a.md", "b.md", "c.md"]


def test_text_is_found_whatever_the_file_is_named_and_binaries_are_skipped(tmp_path):
  _write(tmp_path, "Makefile", "build: needle\n")
  _write(tmp_path, "analysis.ipynb", '{"cells": ["needle"]}')
  _write(tmp_path, "table.tsv", "a\tneedle\n")
  _write(tmp_path, "photo.png", b"\x89PNG\x00\x00needle")
  _write(tmp_path, "latin.txt", "needle caf\xe9".encode("latin-1"))

  _, lines, _ = _all_pages(tmp_path, "needle")

  assert sorted(row["path"] for row in lines) == ["Makefile", "analysis.ipynb", "table.tsv"]


def test_what_the_project_does_not_share_is_not_searched(tmp_path):
  _write(tmp_path, "kept.md", "needle")
  _write(tmp_path, ".git/config", "needle")
  _write(tmp_path, "node_modules/lib/index.js", "needle")
  _write(tmp_path, "artifacts/site/index.html", "needle")
  _write(tmp_path, "keys/server.pem", "needle")
  (tmp_path / "linked.md").symlink_to(tmp_path / "kept.md")

  names, lines, _ = _all_pages(tmp_path, "needle")

  assert names == []
  assert [row["path"] for row in lines] == ["kept.md"]
  # A folder nested deeper keeps its own name: only the root's artifacts/ is build output.
  _write(tmp_path, "docs/artifacts/notes.md", "needle")
  assert "docs/artifacts/notes.md" in [row["path"] for row in _all_pages(tmp_path, "needle")[1]]


def test_a_hit_far_along_a_long_line_is_shown_around_the_match(tmp_path):
  _write(tmp_path, "wide.csv", "x" * 500 + "needle" + "y" * 500)

  _, lines, _ = _all_pages(tmp_path, "needle")

  text = lines[0]["text"]
  assert "needle" in text and text.startswith("…") and text.endswith("…")
  assert len(text) < 260


def _next_pages(root, query, page):
  rows = []
  while page["next"]:
    page = project_search.search(root, query, page["next"])
    rows += page["names"] + page["lines"]
  return rows


def test_changes_between_pages_never_skip_or_repeat_another_file(tmp_path, monkeypatch):
  monkeypatch.setattr(project_search, "PAGE_SIZE", 100)
  for number in range(101):
    _write(tmp_path, f"plan-{number:03}.md", "x")
  first = project_search.search(tmp_path, "plan")
  assert len(first["names"]) == 100
  # A file already shown goes, and one already passed by is added.
  (tmp_path / "plan-004.md").unlink()
  _write(tmp_path, "plan-000b.md", "x")
  assert [row["path"] for row in _next_pages(tmp_path, "plan", first)] == ["plan-100.md"]

  # The same inside files: a folder shown before is gone, the file the page
  # ended in too.
  monkeypatch.setattr(project_search, "PAGE_SIZE", 2)
  for name in ("a/one.md", "b/two.md", "b/x/three.md", "c.md"):
    _write(tmp_path, name, "needle\n")
  first = project_search.search(tmp_path, "needle")
  assert [row["path"] for row in first["lines"]] == ["a/one.md", "b/two.md"]
  (tmp_path / "a/one.md").unlink()
  (tmp_path / "b/x/three.md").unlink()
  assert [row["path"] for row in _next_pages(tmp_path, "needle", first)] == ["c.md"]


def test_a_file_edited_between_its_pages_is_listed_again_from_its_start_once(tmp_path, monkeypatch):
  monkeypatch.setattr(project_search, "PAGE_SIZE", 3)
  _write(tmp_path, "log.txt", "hit\n" * 8)
  _write(tmp_path, "z.txt", "hit\n")
  first = project_search.search(tmp_path, "hit")
  assert [row["line"] for row in first["lines"]] == [1, 2, 3] and "again" not in first
  # Two lines above push every line down.
  _write(tmp_path, "log.txt", "new\nnew\n" + "hit\n" * 8)
  second = project_search.search(tmp_path, "hit", first["next"])
  assert second["again"] == "log.txt"
  assert [row["line"] for row in second["lines"]] == [3, 4, 5]
  # A file that keeps changing still lets the search get past it.
  _write(tmp_path, "log.txt", "new\nnew\n" + "hit\n" * 9)
  third = project_search.search(tmp_path, "hit", second["next"])
  assert "again" not in third
  assert [row["line"] for row in third["lines"]] == [6, 7, 8]
  assert _next_pages(tmp_path, "hit", third)[-1]["path"] == "z.txt"


@pytest.mark.parametrize("becomes", ["deleted", "binary", "folder", "link", "unshared"])
def test_a_file_gone_between_its_pages_takes_its_lines_back(tmp_path, monkeypatch, becomes):
  monkeypatch.setattr(project_search, "PAGE_SIZE", 3)
  _write(tmp_path, "logs/a.txt", "hit\n" * 8)
  _write(tmp_path, "logs/b.txt", "hit\n")
  first = project_search.search(tmp_path, "hit")
  assert {row["path"] for row in first["lines"]} == {"logs/a.txt"}
  log = tmp_path / "logs/a.txt"
  log.unlink()
  if becomes == "binary":
    log.write_bytes(b"hit \xff\n")
  elif becomes == "folder":
    log.mkdir()
    _write(tmp_path, "logs/a.txt/inner.txt", "hit\n")
  elif becomes == "link":
    log.symlink_to(tmp_path / "logs/b.txt")
  elif becomes == "unshared":
    monkeypatch.setattr(project_search.project_scan, "eligible", lambda path: path != "logs/a.txt")
  second = project_search.search(tmp_path, "hit", first["next"])
  assert second["again"] == "logs/a.txt"
  later = ["logs/a.txt/inner.txt", "logs/b.txt"] if becomes == "folder" else ["logs/b.txt"]
  assert [row["path"] for row in second["lines"]] == later
  # Also when it was the last file, or had been listed again before.
  (tmp_path / "logs/b.txt").unlink()
  if becomes == "deleted":
    last = project_search.search(tmp_path, "hit", "t:3:~:logs/a.txt")
    assert (last["again"], last["lines"], last["next"]) == ("logs/a.txt", [], None)


@pytest.mark.parametrize("swapped", ["listing", "reading"])
def test_a_folder_swapped_for_a_link_meanwhile_leads_nowhere(tmp_path, monkeypatch, swapped):
  root, outside = tmp_path / "project", tmp_path / "outside"
  _write(root, "docs/deep/notes.md", "needle inside\n")
  _write(root, "z.md", "needle last\n")
  _write(outside, "deep/notes.md", "needle outside\n")
  _write(outside, "deep/secret.md", "needle outside\n")

  def swap():
    if not (root / "docs").is_symlink():
      (root / "docs").rename(root / "moved")
      (root / "docs").symlink_to(outside, target_is_directory=True)

  real_children, real_read = project_search._children, project_search._read
  if swapped == "listing":
    monkeypatch.setattr(project_search, "_children", lambda at, parts: (swap() if parts else None, real_children(at, parts))[1])
  else:
    monkeypatch.setattr(project_search, "_read", lambda at, path: (swap(), real_read(at, path))[1])
  before = len(os.listdir("/proc/self/fd"))
  page = project_search.search(root, "needle", "t:0::")
  assert (root / "docs").is_symlink()
  assert [row["text"] for row in page["lines"]] == ["needle last"]
  assert len(os.listdir("/proc/self/fd")) == before, "every folder it opened is closed"


def test_a_binary_file_with_a_long_text_start_is_neither_found_nor_opened_as_text(tmp_path):
  from app import workspace_files
  content = b"needle header\n" * 1000 + b"\0\1\2 needle"
  _write(tmp_path, "model.dat", content)
  _write(tmp_path, "plain.dat", b"needle header\n" * 1000)
  _, lines, _ = _all_pages(tmp_path, "needle header")
  assert {row["path"] for row in lines} == {"plain.dat"}
  assert workspace_files.read_file(tmp_path / "model.dat", "model.dat")[0] is None
  assert workspace_files.read_file(tmp_path / "plain.dat", "plain.dat")[0] is not None


def test_finding_files_is_held_to_the_time_budget_and_never_starts_over(tmp_path, monkeypatch):
  for folder in range(5):
    _write(tmp_path, f"f{folder}/notes.md", "needle\n")
  read = []
  real = project_search._children

  def children(folder, parts):
    read.append("/".join(parts))
    return real(folder, parts)

  monkeypatch.setattr(project_search, "_children", children)
  monkeypatch.setattr(project_search, "TIME_BUDGET_S", -1)
  page = project_search.search(tmp_path, "needle")
  # Out of time while still looking for names: it stops there.
  assert (page["names"], page["lines"], read) == ([], [], [""])
  read.clear()
  page = project_search.search(tmp_path, "needle", "t:0::f3")
  assert [row["path"] for row in page["lines"]] == ["f3/notes.md"]
  assert read == ["", "f3"], "folders before the cursor are not read again"
  _, lines, _ = _all_pages(tmp_path, "needle")
  assert [row["path"] for row in lines] == [f"f{folder}/notes.md" for folder in range(5)]


def test_a_name_that_is_not_text_hides_no_other_match(tmp_path):
  _write(tmp_path, "needle.md", "needle\n")
  with open(os.fsencode(tmp_path) + b"/needle-\xff.md", "wb") as handle:
    handle.write(b"needle\n")
  os.mkdir(os.fsencode(tmp_path) + b"/dir-\xff")
  with open(os.fsencode(tmp_path) + b"/dir-\xff/needle.md", "wb") as handle:
    handle.write(b"needle\n")
  page = project_search.search(tmp_path, "needle")
  assert json.loads(json.dumps(page, ensure_ascii=False).encode("utf-8")) == page
  assert [row["path"] for row in page["names"]] == ["needle.md"]
  assert [row["path"] for row in page["lines"]] == ["needle.md"]


def test_the_shown_part_of_a_line_holds_the_match_past_letters_that_grow_in_lowercase(tmp_path):
  _write(tmp_path, "names.txt", "İ" * 300 + " needle " + "x" * 400)
  [row] = project_search.search(tmp_path, "NEEDLE")["lines"]
  assert "needle" in row["text"]


def test_a_cursor_must_be_one_the_search_hands_out(tmp_path):
  _write(tmp_path, "a.md", "needle")
  for forged in ("t", "t:0:a.md", "x:0::a.md", "t:-1::a.md", "t:x::a.md", "n:0:abc:a.md", "t:0:abc:"):
    with pytest.raises(project_search.BadCursor):
      project_search.search(tmp_path, "needle", forged)
  # A path that leads out of the project only sets where to go on from.
  outside = tmp_path / "in"
  _write(outside, "b.md", "needle")
  page = project_search.search(outside, "needle", "t:0:~:../a.md")
  assert [row["path"] for row in page["lines"]] == ["b.md"]


def _project(client, auth):
  response = client.post(
    "/api/projects", headers=auth, json={"name": "Search", "template_id": "blank"},
  )
  assert response.status_code == 200, response.text
  return response.json()


def test_the_route_serves_members_and_refuses_a_forged_cursor(client, auth):
  project = _project(client, auth)
  base = f"/api/projects/{project['id']}"
  assert client.put(
    f"{base}/file?path=notes/plan.md", headers=auth,
    json={"content": "first\nthe launch plan\n", "expected_revision": None},
  ).status_code == 200
  invite = client.post(
    f"{base}/invites", headers=auth, json={"invitee_name": "Sam"},
  ).json()
  redeemed = client.post(
    "/api/projects/invites/redeem",
    json={"invite": urlsplit(invite["join_url"]).fragment, "display_name": "Sam"},
  ).json()
  guest = {"Authorization": f"Bearer {redeemed['access_token']}"}

  for headers in (auth, guest):
    found = client.get(f"{base}/search", params={"q": "Launch"}, headers=headers)
    assert found.status_code == 200, found.text
    assert found.json()["lines"] == [
      {"path": "notes/plan.md", "name": "plan.md", "line": 2, "text": "the launch plan"},
    ]
    assert found.json()["next"] is None

  assert client.get(f"{base}/search", params={"q": "plan"}).status_code == 401
  # A member's newer Möbius asks this before relying on the search.
  for listing in ("", "nothing-here"):
    assert client.get(f"{base}/files", params={"path": listing}, headers=guest).json()["searchable"] is True
  assert client.get(
    f"{base}/search", params={"q": "plan", "cursor": "t:x:plan.md"}, headers=auth,
  ).status_code == 400
  assert client.get(f"{base}/search", params={"q": ""}, headers=auth).status_code == 422


def test_text_that_is_found_opens_as_text(client, auth, db):
  from app import models
  from app.routes.projects import _project_root
  project = _project(client, auth)
  base = f"/api/projects/{project['id']}"
  root = _project_root(db.get(models.Project, project["id"]))
  files = {"Makefile": "build: needle\n", "analysis.ipynb": '{"cells": ["needle"]}', "table.tsv": "a\tneedle\n", "odd.ts": "needle"}
  for path, content in files.items():
    _write(root, path, content)
  _write(root, "scan.pdf", "%PDF-1.4 needle")
  _write(root, "tool.bin", b"\x7fELF\x00needle")
  found = client.get(f"{base}/search", params={"q": "needle"}, headers=auth).json()
  assert {row["path"] for row in found["lines"]} == set(files)
  for path, content in files.items():
    opened = client.get(f"{base}/file", params={"path": path}, headers=auth)
    assert opened.json()["content"] == content, path
  for path in ("scan.pdf", "tool.bin"):
    assert "json" not in client.get(f"{base}/file", params={"path": path}, headers=auth).headers["content-type"]


def test_a_long_phrase_is_searched_whole(client, auth):
  project = _project(client, auth)
  base = f"/api/projects/{project['id']}"
  phrase = "a very long phrase " * 40
  client.put(f"{base}/file?path=notes.md", headers=auth, json={"content": f"see {phrase}here\n", "expected_revision": None})
  found = client.get(f"{base}/search", params={"q": phrase.strip()}, headers=auth)
  assert [row["path"] for row in found.json()["lines"]] == ["notes.md"]
  assert client.get(f"{base}/search", params={"q": "x" * (project_search.MAX_QUERY + 1)}, headers=auth).status_code == 422
