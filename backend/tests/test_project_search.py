"""Project search covers every shared file and pages through all matches."""

from urllib.parse import urlsplit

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

  page = project_search.search(tmp_path, "match", "t:0:a.md")
  assert [row["path"] for row in page["lines"]] == ["a.md"]
  assert page["next"] == "t:0:b.md"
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
  assert client.get(
    f"{base}/search", params={"q": "plan", "cursor": "t:x:plan.md"}, headers=auth,
  ).status_code == 400
  assert client.get(f"{base}/search", params={"q": ""}, headers=auth).status_code == 422
