"""Skills platform layer: enumeration + frontmatter + generated index
(`app.skills`) and the /api/skills routes (list, install-from-online,
uninstall, manage_skills gating).

Network is never touched: the install fetch path is exercised by
monkeypatching `install._http_get` / `_github_contents` with canned bytes,
the same spirit as test_apps_install's mocked AsyncClient.
"""

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import skills as skills_mod
from app.config import get_settings


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def skills_dir():
  """A clean shared/skills tree under the suite's DATA_DIR."""
  import shutil

  root = Path(get_settings().data_dir) / "shared" / "skills"
  shutil.rmtree(root, ignore_errors=True)
  root.mkdir(parents=True)
  yield root
  shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def seed_names(monkeypatch, tmp_path):
  """Points the seed-name resolver at a controlled seed tree."""
  seed = tmp_path / "seed-skills"
  seed.mkdir()
  (seed / "cron.md").write_text("# cron seed\n")
  monkeypatch.setattr(skills_mod, "_SEED_CANDIDATES", (seed,))
  return {"cron"}


def _app_token(db, *, manage_skills):
  """A registered app + an app-scoped JWT with/without manage_skills."""
  from app import models
  from app.auth import create_access_token

  suffix = "manage" if manage_skills else "read-only"
  app_row = models.App(
    slug=f"skills-{suffix}",
    source_dir=f"/tmp/mobius-tests/skills-{suffix}",
    name="Skills",
    description="skills app",
    jsx_source="export default () => null",
    compiled_path="",
    manage_skills=manage_skills,
  )
  db.add(app_row)
  db.commit()
  db.refresh(app_row)
  token = create_access_token(
    {"sub": "test", "scope": "app", "app_id": app_row.id},
  )
  return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------- enumeration + frontmatter


def test_dir_skill_frontmatter_parsed(skills_dir):
  d = skills_dir / "pdf-tools"
  d.mkdir()
  (d / "SKILL.md").write_text(
    "---\nname: PDF Tools\ndescription: Extract and merge PDFs.\n"
    "license: MIT\n---\n# body\n",
  )
  (found,) = skills_mod.enumerate_skills(skills_dir)
  assert found.name == "PDF Tools"
  assert found.description == "Extract and merge PDFs."
  assert found.is_dir is True
  assert found.metadata.get("license") == "MIT"
  assert found.read_path == d / "SKILL.md"


def test_flat_skill_falls_back_to_stem_and_first_paragraph(skills_dir):
  (skills_dir / "cron.md").write_text(
    "# Scheduled tasks\n\nHow to create recurring\njobs that survive.\n\n"
    "A second paragraph that must not leak in.\n",
  )
  (found,) = skills_mod.enumerate_skills(skills_dir)
  assert found.name == "cron"
  # Wrapped lines of the first paragraph join; later paragraphs don't leak.
  assert found.description == "How to create recurring jobs that survive."
  assert found.is_dir is False


def test_unclosed_frontmatter_reads_as_body(skills_dir):
  (skills_dir / "odd.md").write_text("---\nname: never closed\nbody text\n")
  (found,) = skills_mod.enumerate_skills(skills_dir)
  # No closing fence: the whole file is body, so the name falls back to the
  # stem and no frontmatter scalars leak into metadata.
  assert found.name == "odd"
  assert "name" not in found.metadata


def test_dir_without_skill_md_is_not_a_skill(skills_dir):
  (skills_dir / "not-a-skill").mkdir()
  (skills_dir / "not-a-skill" / "notes.md").write_text("x")
  assert skills_mod.enumerate_skills(skills_dir) == []


def test_provenance_labels(skills_dir, seed_names):
  # seed: matches the controlled seed tree by stem.
  (skills_dir / "cron.md").write_text("# cron\n\nseeded copy\n")
  # agent: present on disk, in no sidecar and not a seed name.
  (skills_dir / "mine.md").write_text("# mine\n\nhand written\n")
  # app-owned flat skill, keyed `<name>.md` with slug.
  (skills_dir / "contributing.md").write_text("# contrib\n\nfrom app\n")
  (skills_dir / skills_mod.APP_SKILLS_SIDECAR).write_text(json.dumps({
    "contributing.md": {"app_id": 7, "slug": "contribute", "active": True},
  }))
  # installed dir skill, keyed bare `<name>` with source.
  d = skills_dir / "pdf"
  d.mkdir()
  (d / "SKILL.md").write_text("---\nname: pdf\ndescription: d\n---\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {"source": "anthropics/skills"},
  }))

  by_name = {
    s.read_path.parent.name if s.is_dir else s.read_path.stem: s.provenance
    for s in skills_mod.enumerate_skills(skills_dir)
  }
  assert by_name == {
    "cron": "seed",
    "mine": "agent",
    "contributing": "app:contribute",
    "pdf": "installed:anthropics/skills",
  }


def test_inactive_app_skill_is_not_listed(skills_dir):
  (skills_dir / "gone.md").write_text("# gone\n")
  (skills_dir / skills_mod.APP_SKILLS_SIDECAR).write_text(json.dumps({
    "gone.md": {"app_id": 7, "slug": "x", "active": False},
  }))
  (found,) = skills_mod.enumerate_skills(skills_dir)
  # The file is still on disk so it enumerates, but an inactive sidecar
  # record must not claim app provenance for it.
  assert found.provenance in ("agent", "seed")


# ------------------------------------------------------------------- index


def test_write_index_lists_all_and_never_lists_itself(skills_dir):
  (skills_dir / "a.md").write_text("# a\n\nAlpha skill.\n")
  d = skills_dir / "b"
  d.mkdir()
  (d / "SKILL.md").write_text("---\nname: b\ndescription: Beta skill.\n---\n")
  path = skills_mod.write_index(skills_dir)
  text = path.read_text()
  assert "shared/skills/a.md" in text
  assert "shared/skills/b/SKILL.md" in text
  assert skills_mod.INDEX_FILENAME not in [
    (s.read_path.parent.name if s.is_dir else s.read_path.name)
    for s in skills_mod.enumerate_skills(skills_dir)
  ]
  # Deterministic: a second write with unchanged inputs is byte-identical.
  assert path.read_text() == skills_mod.write_index(skills_dir).read_text()


def test_write_index_without_dir_is_noop(tmp_path):
  assert skills_mod.write_index(tmp_path / "missing") is None


# ------------------------------------------------------------------ routes


def _fake_fetch(files):
  """A fake install._http_get serving canned bytes by exact URL."""

  async def fake(client, url, max_bytes, _hops=0):
    if url in files:
      return files[url]
    raise AssertionError(f"unexpected fetch: {url}")

  return fake


def test_list_skills_route(client, auth, skills_dir):
  (skills_dir / "cron.md").write_text("# cron\n\nRecurring jobs.\n")
  r = client.get("/api/skills", headers=auth)
  assert r.status_code == 200
  (row,) = r.json()["skills"]
  assert row["id"] == "cron"
  assert row["description"] == "Recurring jobs."
  assert "uses_30d" in row
  assert row["update_supported"] is False
  assert row["update_unsupported_reason"] == "not_installer_managed"
  # Callers can read the install bounds instead of hard-coding them.
  assert r.json()["install_contract"] == {
    "version": 2,
    "max_resources": skills_mod.RESOURCE_COUNT_MAX,
    "max_total_resource_bytes": skills_mod.RESOURCE_TOTAL_MAX,
    "max_depth": skills_mod.RESOURCE_MAX_DEPTH,
    "max_skill_bytes": 256 * 1024,
  }


def test_list_marks_legacy_flat_installed_skill_as_not_updateable(
  client, db, auth, skills_dir,
):
  body = b"# legacy\n"
  (skills_dir / "legacy.md").write_bytes(body)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "legacy": {
      "source": "o/r", "repo": "o/r", "path": "skills/legacy.md",
      "ref": "main", "commit": PINNED,
      "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": body}),
      "executables": [],
    },
  }))

  (row,) = client.get("/api/skills", headers=auth).json()["skills"]

  assert row["is_dir"] is False
  assert row["update_supported"] is False
  assert row["update_unsupported_reason"] == "directory_required"

  app_headers = _app_token(db, manage_skills=False)
  (app_row,) = client.get("/api/skills", headers=app_headers).json()["skills"]
  assert app_row["source_repo"] is None
  assert app_row["source_path"] is None
  assert app_row["source_ref"] is None
  assert app_row["update_supported"] is False


def test_install_from_raw_url(client, auth, skills_dir, monkeypatch):
  from app.routes import skills as rs

  url = "https://raw.githubusercontent.com/o/r/main/writing-tips.md"
  monkeypatch.setattr(
    rs.install, "_http_get",
    _fake_fetch({url: b"---\nname: writing-tips\ndescription: Tips.\n---\nBody"}),
  )
  r = client.post("/api/skills/install", headers=auth, json={"url": url})
  assert r.status_code == 201, r.text
  result = r.json()["skill"]
  assert result["id"] == "writing-tips"
  assert result["name"] == "writing-tips"
  assert result["provenance"] == "installed:raw.githubusercontent.com"
  assert result["is_dir"] is True
  assert result["source_url"] is None  # mutation result is safe for app callers
  target = skills_dir / "writing-tips" / "SKILL.md"
  assert target.is_file()
  sidecar = json.loads(
    (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).read_text(),
  )
  assert sidecar["writing-tips"]["url"] == url
  # The generated index refreshed as part of the install.
  assert "writing-tips" in (skills_dir / skills_mod.INDEX_FILENAME).read_text()


# The immutable OID every mocked dir install resolves its ref to. Raw URLs in
# the canned fetch maps must name it — installs never fetch at the mutable ref.
PINNED = "a1b2c3d4" * 5


def _github_update(
  expected_tree_digest, *, repo="o/r", path="skills/demo", ref="main",
  commit=PINNED, adopt=False,
):
  return {
    "expected_tree_digest": expected_tree_digest,
    "source": {
      "kind": "github", "repo": repo, "path": path, "ref": ref,
      "commit": commit,
    },
    "adopt": adopt,
  }


def _dir_install_mocks(monkeypatch, rs, tree, raw_files, *, commit=PINNED):
  """Wire the dir-install flow: ref pins to ``commit``, contents says
  "directory", trees lists it.

  `tree` entries are subtree-relative (the `<ref>:<path>` trees call); raw
  bytes are served from raw.githubusercontent.com URLs at that immutable OID.
  Blob entries default to a regular-file mode so each case can state only the
  attribute it is about.
  """

  async def fake_resolve(client_, repo, ref):
    return commit

  async def fake_contents(client_, repo, path, ref):
    assert ref == commit  # every post-resolve request names the OID
    return [{"type": "dir", "name": "marker"}]  # any list means "a directory"

  async def fake_tree(client_, repo, path, ref):
    assert ref == commit
    return [
      {"mode": "100644", **entry} if entry.get("type") == "blob" else entry
      for entry in tree
    ]

  monkeypatch.setattr(rs, "_resolve_commit", fake_resolve)
  monkeypatch.setattr(rs, "_github_contents", fake_contents)
  monkeypatch.setattr(rs, "_github_tree", fake_tree)
  monkeypatch.setattr(rs.install, "_http_get", _fake_fetch(raw_files))


def test_install_repo_dir_fetches_whole_subtree_of_vetted_resources(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  raw = f"https://raw.githubusercontent.com/anthropics/skills/{PINNED}/docs/pdf"
  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 40},
    {"type": "blob", "path": "ref.md", "size": 9},
    {"type": "blob", "path": "scripts/helper.py", "size": 12},
    {"type": "tree", "path": "scripts"},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {
    f"{raw}/SKILL.md": b"---\nname: pdf\ndescription: PDFs.\n---\n",
    f"{raw}/ref.md": b"reference",
    f"{raw}/scripts/helper.py": b"print('hi')\n",
  })
  r = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "anthropics/skills", "path": "docs/pdf", "ref": "main"},
  )
  assert r.status_code == 201, r.text
  assert sorted(r.json()["skill"]["files"]) == ["SKILL.md", "ref.md", "scripts/helper.py"]
  # Subdirectory structure is preserved on disk.
  assert (skills_dir / "pdf" / "scripts" / "helper.py").read_text() == "print('hi')\n"
  assert (skills_dir / "pdf" / "ref.md").read_text() == "reference"


@pytest.mark.parametrize(
  "entry",
  [
    {"type": "blob", "path": "logo.png", "size": 10},  # unvetted suffix
    {"type": "blob", "path": ".github/ci.yml", "size": 5},  # dot segment
    {"type": "blob", "path": "a/b/c/d/e/f/g/h/deep.md", "size": 5},  # over depth
    {"type": "blob", "path": "link.md", "size": 9, "mode": "120000"},  # symlink
    {"type": "blob", "path": "gitlink.md", "size": 9, "mode": None},  # no mode
    {"type": "commit", "path": "nested-repo", "size": 0},  # submodule
  ],
)
def test_install_repo_dir_rejects_unsupported_entries_without_truncating(
  client, auth, skills_dir, monkeypatch, entry,
):
  """An unsupported entry fails the whole install rather than dropping a file.

  A skill package is one reviewed instruction tree. Publishing it minus the
  parts the installer could not carry hands the caller a skill whose SKILL.md
  references files that are not there — so the install is refused instead, and
  no resource is fetched (`_dir_install_mocks` serves no raw bytes here, so any
  fetch attempt would raise).
  """
  from app.routes import skills as rs

  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 9},
    entry,
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {})

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "strict", "ref": "main"},
  )

  assert response.status_code == 400, response.text
  assert "nothing was installed" in response.json()["detail"]
  assert not (skills_dir / "strict").exists()
  assert not (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).exists()


def test_install_rejects_non_utf8_extensionless_script_resource(
  client, auth, skills_dir, monkeypatch,
):
  """An extensionless scripts/ path is admitted by the resource contract, so the
  UTF-8 gate is the only control that keeps a binary blob from being installed
  and marked executable under shared/skills. Exercise that reject branch — the
  launcher happy path only proves the accept side."""
  from app.routes import skills as rs

  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/strict"
  binary = b"\x7fELF\x02\x01\x01\x00\xff\xfe"  # not decodable as UTF-8
  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 20},
    {"type": "blob", "path": "scripts/tool", "size": len(binary), "mode": "100755"},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {
    f"{raw}/SKILL.md": b"---\nname: strict\n---\n",
    f"{raw}/scripts/tool": binary,
  })

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "strict", "ref": "main"},
  )

  assert response.status_code == 400, response.text
  assert "not UTF-8" in response.json()["detail"]
  assert not (skills_dir / "strict").exists()
  assert not (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).exists()


def test_install_rejects_non_utf8_suffixed_text_resource(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/strict"
  binary = b"notes\xff\xfe"
  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 20},
    {"type": "blob", "path": "references/notes.md", "size": len(binary)},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {
    f"{raw}/SKILL.md": b"---\nname: strict\n---\n",
    f"{raw}/references/notes.md": binary,
  })

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "strict", "ref": "main"},
  )

  assert response.status_code == 400, response.text
  assert "references/notes.md" in response.json()["detail"]
  assert "not UTF-8" in response.json()["detail"]
  assert not (skills_dir / "strict").exists()


def test_install_rejects_executable_non_launcher_before_fetch(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 9},
    {"type": "blob", "path": "references/notes.md", "size": 5,
     "mode": "100755"},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {})

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "strict", "ref": "main"},
  )

  assert response.status_code == 400, response.text
  assert "not an allowed scripts/ launcher" in response.json()["detail"]
  assert not (skills_dir / "strict").exists()


def test_install_repo_dir_rejects_duplicate_case_variants_of_skill_md(
  client, auth, skills_dir, monkeypatch,
):
  """Two case-variants make "the" SKILL.md ambiguous; pick neither."""
  from app.routes import skills as rs

  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 9},
    {"type": "blob", "path": "skill.md", "size": 9},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {})

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "ambiguous", "ref": "main"},
  )

  assert response.status_code == 400, response.text
  assert "more than one" in response.json()["detail"]
  assert not (skills_dir / "ambiguous").exists()


def test_install_repo_dir_rejects_duplicate_tree_entries(
  client, auth, skills_dir, monkeypatch,
):
  """A path listed twice means the listing is not the tree it claims to be."""
  from app.routes import skills as rs

  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 9},
    {"type": "blob", "path": "ref.md", "size": 5},
    {"type": "blob", "path": "ref.md", "size": 5},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {})

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "dupe", "ref": "main"},
  )

  assert response.status_code == 502, response.text
  assert "more than once" in response.json()["detail"]
  assert not (skills_dir / "dupe").exists()


def test_install_repo_dir_preserves_a_large_command_routed_package(
  client, auth, skills_dir, monkeypatch,
):
  """A many-file toolkit installs whole, fetched under a concurrency cap."""
  from app.routes import skills as rs

  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/toolkit"
  resources = {
    **{
      f"commands/command-{index:02d}.mjs": f"export default {index}\n".encode()
      for index in range(30)
    },
    "components/card.tsx": b"export const Card = () => null\n",
    "components/panel.jsx": b"export const Panel = () => null\n",
    "scripts/load.cjs": b"module.exports = {}\n",
  }
  skill = b"---\nname: toolkit\ndescription: Complete toolkit.\n---\n"
  tree = [
    {"type": "blob", "path": "SKILL.md", "size": len(skill)},
    *(
      {"type": "blob", "path": rel, "size": len(data)}
      for rel, data in resources.items()
    ),
  ]
  raw_files = {
    f"{raw}/SKILL.md": skill,
    **{f"{raw}/{rel}": data for rel, data in resources.items()},
  }
  _dir_install_mocks(monkeypatch, rs, tree, raw_files)
  active_fetches = 0
  peak_fetches = 0

  async def tracked_fetch(client_, url, max_bytes, _hops=0):
    nonlocal active_fetches, peak_fetches
    if url not in raw_files:
      raise AssertionError(f"unexpected fetch: {url}")
    if url.endswith("/SKILL.md"):
      return raw_files[url]
    # Each resource is capped at its own declared blob size, not the whole
    # package budget, so N concurrent fetches cannot allocate N × the budget.
    assert max_bytes == len(raw_files[url])
    active_fetches += 1
    peak_fetches = max(peak_fetches, active_fetches)
    try:
      await asyncio.sleep(0)
      return raw_files[url]
    finally:
      active_fetches -= 1

  monkeypatch.setattr(rs.install, "_http_get", tracked_fetch)

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "toolkit", "ref": "main"},
  )

  assert response.status_code == 201, response.text
  expected_files = ["SKILL.md", *resources]
  assert sorted(response.json()["skill"]["files"]) == sorted(expected_files)
  for rel, data in resources.items():
    assert (skills_dir / "toolkit" / rel).read_bytes() == data
  record = json.loads(
    (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).read_text(),
  )["toolkit"]
  assert record["files"] == sorted(expected_files)
  assert record["tree_digest"] == skills_mod.tree_digest_from_files({
    "SKILL.md": skill,
    **resources,
  })
  assert 1 < peak_fetches <= rs._RESOURCE_FETCH_CONCURRENCY


def test_install_repo_dir_rejects_traversal_paths_in_tree(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 10},
    {"type": "blob", "path": "../escape.md", "size": 5},
    {"type": "blob", "path": "ok/../../escape2.md", "size": 5},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {})
  r = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "sk", "ref": "main"},
  )
  assert r.status_code == 400, r.text
  assert "nothing was installed" in r.json()["detail"]
  assert not (skills_dir / "sk").exists()
  assert not (skills_dir / "escape.md").exists()
  assert not (skills_dir / "escape2.md").exists()


def test_install_repo_dir_rejects_over_budget_tree_without_publishing_a_subset(
  client, auth, skills_dir, monkeypatch,
):
  """The byte budget is checked against the tree before anything is fetched."""
  from app.routes import skills as rs

  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/sk"
  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 10},
    {"type": "blob", "path": "huge.md", "size": rs._RESOURCE_TOTAL_MAX + 1},
    {"type": "blob", "path": "small.md", "size": 5},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {
    f"{raw}/SKILL.md": b"# sk\n",
  })
  r = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "sk", "ref": "main"},
  )
  assert r.status_code == 413, r.text
  assert "total" in r.json()["detail"]
  # small.md was NOT published on its own; the package is all-or-nothing.
  assert not (skills_dir / "sk").exists()
  assert not (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).exists()


def test_install_repo_dir_rejects_over_count_tree_before_resource_fetch(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/many"
  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 7},
    *(
      {"type": "blob", "path": f"commands/{index}.mjs", "size": 1}
      for index in range(rs._RESOURCE_COUNT_MAX + 1)
    ),
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {
    f"{raw}/SKILL.md": b"# many\n",
  })

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "many", "ref": "main"},
  )

  assert response.status_code == 413, response.text
  assert "resources" in response.json()["detail"]
  assert not (skills_dir / "many").exists()
  assert not (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).exists()


def test_install_repo_dir_rejects_a_tree_entry_without_a_usable_size(
  client, auth, skills_dir, monkeypatch,
):
  """No declared size means no way to pre-check the budget — refuse."""
  from app.routes import skills as rs

  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 9},
    {"type": "blob", "path": "ref.md"},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {})

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "sizeless", "ref": "main"},
  )

  assert response.status_code == 502, response.text
  assert "byte size" in response.json()["detail"]
  assert not (skills_dir / "sizeless").exists()


def test_install_repo_dir_settles_parallel_fetches_before_returning_failure(
  client, auth, skills_dir, monkeypatch,
):
  """One failed resource cancels the rest; no request outlives the response."""
  from app.routes import skills as rs

  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 9},
    *(
      {"type": "blob", "path": f"files/{index}.md", "size": 1}
      for index in range(rs._RESOURCE_FETCH_CONCURRENCY + 4)
    ),
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {})
  active = 0
  started = []

  async def failing_fetch(client_, url, max_bytes, _hops=0):
    nonlocal active
    if url.endswith("/SKILL.md"):
      return b"# broken\n"
    index = int(url.rsplit("/", 1)[1].split(".", 1)[0])
    active += 1
    started.append(index)
    try:
      if index == 0:
        await asyncio.sleep(0)
        raise HTTPException(502, "injected resource failure")
      await asyncio.Event().wait()
    finally:
      active -= 1

  monkeypatch.setattr(rs.install, "_http_get", failing_fetch)

  response = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "broken", "ref": "main"},
  )

  assert response.status_code == 502
  # Every in-flight fetch was cancelled and awaited before the handler returned,
  # and the concurrency cap held so no extra request started after the failure.
  assert active == 0
  assert started == list(range(rs._RESOURCE_FETCH_CONCURRENCY))
  assert not (skills_dir / "broken").exists()


def test_resource_rel_ok_contract():
  from app.routes.skills import _resource_rel_ok

  assert _resource_rel_ok("ref.md")
  assert _resource_rel_ok("scripts/run.py")
  assert _resource_rel_ok("scripts/context.mjs")
  assert _resource_rel_ok("scripts/ui/card.tsx")
  assert _resource_rel_ok("scripts/impeccable")
  assert _resource_rel_ok("scripts/VERSION")
  assert _resource_rel_ok("scripts/impeccable.cmd")
  assert _resource_rel_ok("a/b/c/d/e/f/g/deep.md")  # depth 8 = at the cap
  assert not _resource_rel_ok("a/b/c/d/e/f/g/h/deep.md")  # depth 9
  assert not _resource_rel_ok("../up.md")
  assert not _resource_rel_ok(".hidden.md")
  assert not _resource_rel_ok("dir/.hidden.md")
  assert not _resource_rel_ok("dir//double.md")
  assert not _resource_rel_ok("win\\path.md")
  assert not _resource_rel_ok("binary.png")
  assert not _resource_rel_ok("VERSION")
  assert not _resource_rel_ok("reference/README")
  assert not _resource_rel_ok("")


def test_update_adopts_agent_skill_atomically_and_preserves_launcher_mode(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  target = skills_dir / "demo"
  target.mkdir()
  (target / "SKILL.md").write_text("---\nname: demo\nversion: 1\n---\nold\n")
  # Adoption preserves and identifies the historical tree as it actually is;
  # the stricter launcher policy applies only to the incoming managed package.
  (target / "SKILL.md").chmod(0o755)
  old_digest = skills_mod.tree_digest_on_disk(target)
  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  new_skill = b"---\nname: demo\nversion: 2\n---\nnew\n"
  launcher = b"#!/bin/sh\necho demo\n"
  version = b"2\n"
  tree = [
    {"type": "blob", "path": "SKILL.md", "size": len(new_skill)},
    {"type": "blob", "path": "scripts/demo", "size": len(launcher), "mode": "100755"},
    {"type": "blob", "path": "scripts/VERSION", "size": len(version)},
  ]
  _dir_install_mocks(monkeypatch, rs, tree, {
    f"{raw}/SKILL.md": new_skill,
    f"{raw}/scripts/demo": launcher,
    f"{raw}/scripts/VERSION": version,
  })

  response = client.put(
    "/api/skills/demo",
    headers=auth,
    json=_github_update(old_digest, adopt=True),
  )

  assert response.status_code == 200, response.text
  assert response.json()["changed"] is True
  assert response.json()["adopted"] is True
  assert response.json()["warnings"] == []
  assert (target / "SKILL.md").read_bytes() == new_skill
  assert not (target / "SKILL.md").stat().st_mode & 0o111
  assert (target / "scripts" / "demo").stat().st_mode & 0o111
  record = _sidecar(skills_dir)["demo"]
  assert record.get("status") is None
  assert record["commit"] == PINNED
  assert record["ref"] == "main"
  assert record["executables"] == ["scripts/demo"]
  assert not list(skills_dir.glob(".staging-*"))
  assert not list(skills_dir.glob(".backup-*"))


def test_update_refuses_locally_modified_managed_skill(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  target = skills_dir / "demo"
  target.mkdir()
  original = b"# original\n"
  (target / "SKILL.md").write_bytes(original)
  installed_digest = skills_mod.tree_digest_on_disk(target)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": PINNED,
      "tree_digest": installed_digest,
    },
  }))
  (target / "SKILL.md").write_text("# locally edited\n")
  current_digest = skills_mod.tree_digest_on_disk(target)
  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  candidate = b"# upstream\n"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(candidate)},
  ], {f"{raw}/SKILL.md": candidate})

  response = client.put(
    "/api/skills/demo",
    headers=auth,
    json=_github_update(current_digest),
  )

  assert response.status_code == 409, response.text
  assert "local edits" in response.json()["detail"]
  assert (target / "SKILL.md").read_text() == "# locally edited\n"


def test_update_compare_and_swap_keeps_newer_on_disk_edit(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  target = skills_dir / "demo"
  target.mkdir()
  (target / "SKILL.md").write_text("# before\n")
  stale_digest = skills_mod.tree_digest_on_disk(target)
  (target / "SKILL.md").write_text("# changed after opening update\n")
  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  candidate = b"# upstream\n"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(candidate)},
  ], {f"{raw}/SKILL.md": candidate})

  response = client.put(
    "/api/skills/demo",
    headers=auth,
    json=_github_update(stale_digest, adopt=True),
  )

  assert response.status_code == 409, response.text
  assert "changed after" in response.json()["detail"]
  assert (target / "SKILL.md").read_text() == "# changed after opening update\n"


def test_update_refuses_local_permission_edit_on_managed_skill(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  target = skills_dir / "demo"
  target.mkdir()
  current = b"# current\n"
  (target / "SKILL.md").write_bytes(current)
  digest = skills_mod.tree_digest_on_disk(target)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": PINNED, "tree_digest": digest,
      "executables": [],
    },
  }))
  (target / "SKILL.md").chmod(0o755)  # local owner edit, bytes unchanged
  candidate = b"# upstream\n"
  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(candidate)},
  ], {f"{raw}/SKILL.md": candidate})

  response = client.put(
    "/api/skills/demo", headers=auth, json=_github_update(digest),
  )

  assert response.status_code == 409, response.text
  assert "permission edits" in response.json()["detail"]
  assert (target / "SKILL.md").stat().st_mode & 0o111


def test_update_applies_mode_only_change(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  target = skills_dir / "demo"
  (target / "scripts").mkdir(parents=True)
  content = b"# same bytes\n"
  launcher = b"#!/bin/sh\necho demo\n"
  (target / "SKILL.md").write_bytes(content)
  (target / "scripts" / "demo").write_bytes(launcher)
  digest = skills_mod.tree_digest_on_disk(target)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": "1" * 40, "tree_digest": digest,
      "executables": [],
    },
  }))
  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(content)},
    {"type": "blob", "path": "scripts/demo", "size": len(launcher), "mode": "100755"},
  ], {f"{raw}/SKILL.md": content, f"{raw}/scripts/demo": launcher})

  response = client.put(
    "/api/skills/demo", headers=auth, json=_github_update(digest),
  )

  assert response.status_code == 200, response.text
  assert response.json()["changed"] is True
  assert (target / "SKILL.md").read_bytes() == content
  assert not (target / "SKILL.md").stat().st_mode & 0o111
  assert (target / "scripts" / "demo").stat().st_mode & 0o111
  assert _sidecar(skills_dir)["demo"]["executables"] == ["scripts/demo"]


def test_update_rechecks_tree_after_snapshot_before_first_rename(
  client, auth, tmp_path, monkeypatch,
):
  from types import SimpleNamespace

  from app.routes import skills as rs

  # Keep this ordering regression independent of the worker's shared DATA_DIR:
  # another test or background lifecycle task may legitimately own its safety
  # repository while this request is in flight.
  monkeypatch.setattr(
    rs, "get_settings", lambda: SimpleNamespace(data_dir=str(tmp_path)),
  )
  skills_dir = tmp_path / "shared" / "skills"
  skills_dir.mkdir(parents=True)
  target = skills_dir / "demo"
  target.mkdir()
  before = b"# before\n"
  newer = b"# local edit during snapshot\n"
  (target / "SKILL.md").write_bytes(before)
  digest = skills_mod.tree_digest_on_disk(target)
  previous = {
    "source": "o/r", "repo": "o/r", "path": "skills/demo",
    "ref": "main", "commit": "1" * 40, "tree_digest": digest,
    "executables": [],
  }
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": previous,
  }))
  git_dir = tmp_path / ".git"
  git_dir.mkdir()
  candidate = b"# upstream\n"
  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(candidate)},
  ], {f"{raw}/SKILL.md": candidate})

  def edit_during_snapshot(*_args, **_kwargs):
    (target / "SKILL.md").write_bytes(newer)
    return True, "saved"

  monkeypatch.setattr(rs.data_git, "snapshot_path", edit_during_snapshot)

  response = client.put(
    "/api/skills/demo", headers=auth, json=_github_update(digest),
  )

  assert response.status_code == 409, response.text
  assert "safety snapshot" in response.json()["detail"]
  assert (target / "SKILL.md").read_bytes() == newer
  assert _sidecar(skills_dir)["demo"] == previous
  assert not list(skills_dir.glob(".staging-*"))
  assert not list(skills_dir.glob(".backup-*"))
  # A lifespan-owned background task may inspect the disposable data repo
  # during the request. The directory exists only to select the snapshot path;
  # cleanup must not assert that it stayed empty.
  shutil.rmtree(git_dir)


def test_update_refuses_repointing_managed_skill_to_a_different_source(
  client, auth, skills_dir, monkeypatch,
):
  """A managed skill (record present, on-disk digest matching) may advance its
  ref, but the update must not silently repoint it to a different repo/path and
  pull different bytes under the existing skill's provenance. This exercises the
  source-mismatch 409 that no other update test reaches."""
  from app.routes import skills as rs

  target = skills_dir / "demo"
  target.mkdir()
  installed = b"---\nname: demo\nversion: 1\n---\nold\n"
  (target / "SKILL.md").write_bytes(installed)
  installed_digest = skills_mod.tree_digest_from_files({"SKILL.md": installed})
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": PINNED, "tree_digest": installed_digest,
    },
  }))
  # The request names a DIFFERENT repository; the fetch (before the lock) still
  # succeeds so the guard, not a fetch error, is what stops the exchange.
  raw = f"https://raw.githubusercontent.com/o/other/{PINNED}/skills/demo"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": 40},
  ], {f"{raw}/SKILL.md": b"---\nname: demo\nversion: 2\n---\nimposter\n"})

  response = client.put(
    "/api/skills/demo",
    headers=auth,
    json=_github_update(installed_digest, repo="o/other"),
  )

  assert response.status_code == 409, response.text
  assert "different source" in response.json()["detail"]
  assert (target / "SKILL.md").read_bytes() == installed  # untouched
  assert _sidecar(skills_dir)["demo"]["repo"] == "o/r"


def test_update_requires_discriminated_pinned_source(client, auth, skills_dir):
  response = client.put("/api/skills/demo", headers=auth, json={
    "expected_tree_digest": "sha256-tree-v1:" + "0" * 64,
    "repo": "o/r", "path": "skills/demo", "ref": "main",
    "expected_commit": PINNED,
  })

  assert response.status_code == 422, response.text
  errors = response.json()["detail"]
  assert any(error["loc"][-1] == "source" for error in errors)


@pytest.mark.parametrize("source", [
  {"kind": "github", "repo": "o/r", "path": "skills/demo", "ref": "main"},
  {"kind": "url", "url": "https://x/demo.md", "sha256": "0" * 64,
   "repo": "o/r"},
])
def test_update_source_variants_reject_missing_pins_and_mixed_fields(
  client, auth, source,
):
  response = client.put("/api/skills/demo", headers=auth, json={
    "expected_tree_digest": "sha256-tree-v1:" + "0" * 64,
    "source": source,
  })

  assert response.status_code == 422, response.text


def test_update_rechecks_reviewed_commit_before_fetching_tree(
  client, auth, monkeypatch,
):
  from app.routes import skills as rs

  async def resolve(*_args, **_kwargs):
    return PINNED

  monkeypatch.setattr(rs, "_resolve_commit", resolve)
  body = _github_update("sha256-tree-v1:" + "0" * 64)
  body["source"]["commit"] = "b" * 40

  response = client.put("/api/skills/demo", headers=auth, json=body)

  assert response.status_code == 409, response.text
  assert "changed after it was reviewed" in response.json()["detail"]


def test_update_refuses_switching_the_managed_tracking_ref(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  target = skills_dir / "demo"
  target.mkdir()
  installed = b"# old\n"
  (target / "SKILL.md").write_bytes(installed)
  digest = skills_mod.tree_digest_from_files({"SKILL.md": installed})
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": "1" * 40, "tree_digest": digest,
      "executables": [],
    },
  }))
  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  candidate = b"# new\n"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(candidate)},
  ], {f"{raw}/SKILL.md": candidate})

  response = client.put(
    "/api/skills/demo", headers=auth,
    json=_github_update(digest, ref="release"),
  )

  assert response.status_code == 409, response.text
  assert "different source" in response.json()["detail"]
  assert (target / "SKILL.md").read_bytes() == installed


def test_update_same_source_managed_skill_advances_commit_on_tracking_ref(
  client, auth, skills_dir, monkeypatch,
):
  """The endpoint's primary purpose: a same-source managed update performs the
  tree exchange and advances the commit on its tracked ref, leaving no staging or
  backup residue. The three prior tests all 409 or take the adopt branch, so
  none proves the success path end-to-end."""
  from app.routes import skills as rs

  target = skills_dir / "demo"
  target.mkdir()
  installed = b"---\nname: demo\nversion: 1\n---\nold\n"
  (target / "SKILL.md").write_bytes(installed)
  installed_digest = skills_mod.tree_digest_from_files({"SKILL.md": installed})
  old_commit = "1234abcd" * 5
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": old_commit, "tree_digest": installed_digest,
    },
  }))
  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  new_skill = b"---\nname: demo\nversion: 2\n---\nnew\n"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(new_skill)},
  ], {f"{raw}/SKILL.md": new_skill})

  response = client.put(
    "/api/skills/demo",
    headers=auth,
    json=_github_update(installed_digest),
  )

  assert response.status_code == 200, response.text
  assert response.json()["changed"] is True
  assert response.json()["adopted"] is False
  assert (target / "SKILL.md").read_bytes() == new_skill
  record = _sidecar(skills_dir)["demo"]
  assert record.get("status") is None
  assert record["commit"] == PINNED  # tracked commit advanced
  assert record["repo"] == "o/r" and record["path"] == "skills/demo"
  assert record["tree_digest"] == skills_mod.tree_digest_from_files(
    {"SKILL.md": new_skill},
  )
  assert not list(skills_dir.glob(".staging-*"))
  assert not list(skills_dir.glob(".backup-*"))


def test_install_list_update_canonicalizes_legacy_slashed_github_path(
  client, db, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  first = b"---\nname: demo\nversion: 1\n---\nold\n"
  first_raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/skills/demo"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(first)},
  ], {f"{first_raw}/SKILL.md": first})

  installed = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "/skills//demo/", "ref": "main"},
  )

  assert installed.status_code == 201, installed.text
  assert _sidecar(skills_dir)["demo"]["path"] == "skills/demo"

  # Simulate a valid record written by the older install contract, which
  # fetched this path successfully but persisted its URL slashes verbatim.
  records = _sidecar(skills_dir)
  records["demo"]["path"] = "/skills//demo/"
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps(records))

  app_headers = _app_token(db, manage_skills=False)
  (row,) = client.get("/api/skills", headers=app_headers).json()["skills"]
  assert row["source_path"] == "skills/demo"
  assert row["source_ref"] == "main"
  assert row["update_supported"] is True

  next_commit = "b" * 40
  second = b"---\nname: demo\nversion: 2\n---\nnew\n"
  second_raw = f"https://raw.githubusercontent.com/o/r/{next_commit}/skills/demo"
  _dir_install_mocks(monkeypatch, rs, [
    {"type": "blob", "path": "SKILL.md", "size": len(second)},
  ], {f"{second_raw}/SKILL.md": second}, commit=next_commit)

  updated = client.put(
    "/api/skills/demo", headers=auth,
    json=_github_update(row["tree_digest"], commit=next_commit),
  )

  assert updated.status_code == 200, updated.text
  assert updated.json()["changed"] is True
  assert (skills_dir / "demo" / "SKILL.md").read_bytes() == second
  assert _sidecar(skills_dir)["demo"]["path"] == "skills/demo"


def test_skill_package_bounds_fit_command_routed_toolkits():
  from app import skills as skills_mod

  assert skills_mod.RESOURCE_COUNT_MAX == 256
  assert skills_mod.RESOURCE_TOTAL_MAX == 8 * 1024 * 1024
  assert skills_mod.RESOURCE_MAX_DEPTH == 8


def test_install_collision_is_409_with_provenance(
  client, auth, skills_dir, seed_names, monkeypatch,
):
  from app.routes import skills as rs

  (skills_dir / "cron.md").write_text("# cron\n")
  monkeypatch.setattr(
    rs.install, "_http_get", _fake_fetch({"https://x/cron.md": b"# other"}),
  )
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/cron.md"},
  )
  assert r.status_code == 409, r.text
  assert "seed" in r.json()["detail"]
  # Nothing was written.
  assert not (skills_dir / "cron").exists()


def test_install_underivable_name_is_400(client, auth, skills_dir, monkeypatch):
  from app.routes import skills as rs

  monkeypatch.setattr(
    rs.install, "_http_get", _fake_fetch({"https://x/___.md": b"# x"}),
  )
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/___.md"},
  )
  assert r.status_code == 400
  assert "name" in r.json()["detail"].lower()


def test_install_requires_manage_skills_permission(
  client, db, owner_token, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  monkeypatch.setattr(
    rs.install, "_http_get", _fake_fetch({"https://x/tips.md": b"# tips"}),
  )
  denied = _app_token(db, manage_skills=False)
  r = client.post(
    "/api/skills/install", headers=denied, json={"url": "https://x/tips.md"},
  )
  assert r.status_code == 403
  assert "manage_skills" in r.json()["detail"]

  granted = _app_token(db, manage_skills=True)
  r = client.post(
    "/api/skills/install", headers=granted, json={"url": "https://x/tips.md"},
  )
  assert r.status_code == 201, r.text


def test_uninstall_only_removes_installed_provenance(client, auth, skills_dir):
  (skills_dir / "cron.md").write_text("# cron\n")
  r = client.delete("/api/skills/cron", headers=auth)
  assert r.status_code == 409
  assert (skills_dir / "cron.md").exists()


def test_uninstall_removes_dir_and_sidecar_record(client, auth, skills_dir):
  d = skills_dir / "tips"
  d.mkdir()
  (d / "SKILL.md").write_text("---\nname: tips\ndescription: t\n---\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(
    json.dumps({"tips": {"source": "o/r"}}),
  )
  r = client.delete("/api/skills/tips", headers=auth)
  assert r.status_code == 200, r.text
  assert not d.exists()
  sidecar = json.loads(
    (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).read_text(),
  )
  assert "tips" not in sidecar


def test_uninstall_snapshots_the_owned_directory_before_removal(
  client, auth, skills_dir, monkeypatch,
):
  """The route delegates its exact path and lifecycle intent before deletion."""
  from app.routes import skills as rs

  d = skills_dir / "tips"
  d.mkdir()
  (d / "SKILL.md").write_text("# tips\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(
    json.dumps({"tips": {"source": "o/r"}}),
  )
  data_dir = skills_dir.parents[1]
  git_dir = data_dir / ".git"
  created_git_dir = not git_dir.is_dir()
  if created_git_dir:
    git_dir.mkdir()
  calls = []

  def snapshot(data_dir_, relative_path, commit_message):
    calls.append((data_dir_, relative_path, commit_message, d.is_dir()))
    return True, "committed"

  monkeypatch.setattr(rs.data_git, "snapshot_path", snapshot)
  try:
    r = client.delete("/api/skills/tips", headers=auth)
  finally:
    if created_git_dir:
      git_dir.rmdir()

  assert r.status_code == 200, r.text
  assert calls == [(
    data_dir,
    "shared/skills/tips",
    "pre-uninstall snapshot of skill tips",
    True,
  )]
  assert not d.exists()


def test_cancelled_uninstall_holds_the_skills_lock_until_its_snapshot_ends(
  client, auth, skills_dir, monkeypatch,
):
  """The data-repo commit ends before a cancel releases the skills lock."""
  from app import fs_locks
  from app.routes import skills as rs
  from tests.cancel_helpers import BlockedWorker, cancel_while_worker_blocked

  d = skills_dir / "tips"
  d.mkdir()
  (d / "SKILL.md").write_text("# tips\n")
  sidecar = skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR
  sidecar.write_text(json.dumps({"tips": {"source": "o/r"}}))
  git_dir = skills_dir.parents[1] / ".git"
  created_git_dir = not git_dir.is_dir()
  if created_git_dir:
    git_dir.mkdir()
  worker = BlockedWorker(lambda: (True, "committed"))
  monkeypatch.setattr(rs.data_git, "snapshot_path", worker)
  try:
    outcome = asyncio.run(cancel_while_worker_blocked(
      fs_locks.shared_skills_lock(), lambda: rs.uninstall_skill("tips", None),
      worker, while_blocked=d.is_dir,
    ))
  finally:
    if created_git_dir:
      git_dir.rmdir()

  assert isinstance(outcome, asyncio.CancelledError), repr(outcome)
  # The cancel stops the uninstall before deletion, with its record kept.
  assert d.is_dir() and "tips" in json.loads(sidecar.read_text())


def _uninstall_with_snapshot_recorder(client, auth, skills_dir, monkeypatch, name):
  """DELETE one skill with a /data repo present; return (response, calls)."""
  from app.routes import skills as rs

  git_dir = skills_dir.parents[1] / ".git"
  created_git_dir = not git_dir.is_dir()
  if created_git_dir:
    git_dir.mkdir()
  flat = skills_dir / f"{name}.md"
  calls = []

  def snapshot(data_dir_, relative_path, commit_message):
    calls.append((relative_path, commit_message, flat.is_file()))
    return True, "committed"

  monkeypatch.setattr(rs.data_git, "snapshot_path", snapshot)
  try:
    r = client.delete(f"/api/skills/{name}", headers=auth)
  finally:
    if created_git_dir:
      git_dir.rmdir()
  return r, calls


def test_uninstall_snapshots_a_flat_installed_file_before_removal(
  client, auth, skills_dir, monkeypatch,
):
  """A legacy flat install is git-snapshotted before deletion, like a dir."""
  import hashlib

  content = b"# tips\n\nInstalled, then edited by the agent.\n"
  (skills_dir / "tips.md").write_bytes(content)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "tips": {"source": "o/r", "skill_sha256": hashlib.sha256(content).hexdigest()},
  }))

  r, calls = _uninstall_with_snapshot_recorder(
    client, auth, skills_dir, monkeypatch, "tips",
  )

  assert r.status_code == 200, r.text
  assert calls == [(
    "shared/skills/tips.md", "pre-uninstall snapshot of skill tips", True,
  )]
  assert not (skills_dir / "tips.md").exists()


def test_uninstall_refuses_a_flat_file_that_is_not_the_installed_bytes(
  client, auth, skills_dir, monkeypatch,
):
  """A same-named flat file the agent wrote after the installed dir was
  removed is not the install: refuse rather than delete it."""
  (skills_dir / "foo.md").write_text("# foo\n\nThe agent's own procedure.\n")
  sidecar = skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR
  sidecar.write_text(json.dumps({
    "foo": {"source": "o/r", "skill_sha256": "0" * 64},
  }))

  r, calls = _uninstall_with_snapshot_recorder(
    client, auth, skills_dir, monkeypatch, "foo",
  )

  assert r.status_code == 409, r.text
  assert calls == []
  assert (skills_dir / "foo.md").is_file()
  assert "foo" in json.loads(sidecar.read_text())


def test_uninstall_rejects_traversal_name(client, auth, skills_dir):
  r = client.delete("/api/skills/..%2Fetc", headers=auth)
  assert r.status_code in (400, 404, 409)


def test_uninstall_refuses_unresolved_update_intent(
  client, auth, skills_dir,
):
  old = b"# old\n"
  new = b"# new\n"
  unexpected = b"# owner edit\n"
  target = skills_dir / "demo"
  target.mkdir()
  (target / "SKILL.md").write_bytes(unexpected)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": PINNED,
      "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": new}),
      "executables": [], "status": "updating",
      "staging": ".staging-missing", "backup": ".backup-missing",
      "previous_record": {
        "source": "o/r", "repo": "o/r", "path": "skills/demo",
        "ref": "main", "commit": "1" * 40,
        "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": old}),
        "executables": [],
      },
      "previous_tree_digest": skills_mod.tree_digest_from_files(
        {"SKILL.md": old},
      ),
      "previous_executables": [],
    },
  }))

  response = client.delete("/api/skills/demo", headers=auth)

  assert response.status_code == 409, response.text
  assert "unfinished" in response.json()["detail"]
  assert (target / "SKILL.md").read_bytes() == unexpected
  assert _sidecar(skills_dir)["demo"]["status"] == "updating"


# --- install/uninstall lifecycle hardening (PR review round 1) ---


def test_install_symlink_at_target_is_collision_and_writes_nowhere(
  client, auth, skills_dir, monkeypatch,
):
  """A pre-existing symlink at the target name must be a 409, never a
  redirect: the old skill-shaped collision check missed links to non-skill
  directories, and installs then wrote straight through them."""
  from app.routes import skills as rs

  outside = skills_dir.parent / "outside-skills"
  outside.mkdir()
  (skills_dir / "demo").symlink_to(outside)

  monkeypatch.setattr(
    rs.install, "_http_get", _fake_fetch({"https://x/demo.md": b"# demo"}),
  )
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/demo.md"},
  )
  assert r.status_code == 409, r.text
  assert list(outside.iterdir()) == []  # nothing escaped through the link
  assert (skills_dir / "demo").is_symlink()  # and the link itself is untouched


def test_install_staging_failure_publishes_nothing_and_retry_succeeds(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  raw = f"https://raw.githubusercontent.com/o/r/{PINNED}/sk"
  tree = [
    {"type": "blob", "path": "SKILL.md", "size": 10},
    {"type": "blob", "path": "ref.md", "size": 5},
  ]
  canned = {f"{raw}/SKILL.md": b"# sk\n", f"{raw}/ref.md": b"reference"}
  _dir_install_mocks(monkeypatch, rs, tree, canned)

  real_write = rs.atomic_write
  calls = {"n": 0}

  def failing_write(path, data, **kwargs):
    calls["n"] += 1
    if calls["n"] == 2:  # the SECOND staged file fails mid-install
      raise OSError("disk full")
    return real_write(path, data, **kwargs)

  monkeypatch.setattr(rs, "atomic_write", failing_write)
  r = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "sk", "ref": "main"},
  )
  assert r.status_code == 500, r.text
  # Nothing published, nothing stranded, nothing recorded.
  assert not (skills_dir / "sk").exists()
  assert not list(skills_dir.glob(".staging-*"))
  assert "sk" not in _sidecar(skills_dir)

  # The retry starts clean instead of colliding with a partial.
  monkeypatch.setattr(rs, "atomic_write", real_write)
  r = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "sk", "ref": "main"},
  )
  assert r.status_code == 201, r.text
  assert (skills_dir / "sk" / "ref.md").read_text() == "reference"


def test_install_sidecar_failure_rolls_back_published_dir(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  url = "https://x/tips.md"
  monkeypatch.setattr(rs.install, "_http_get", _fake_fetch({url: b"# tips"}))

  def failing_sidecar(skills_dir_, records):
    raise OSError("sidecar write failed")

  monkeypatch.setattr(rs, "_write_installed_sidecar", failing_sidecar)
  r = client.post("/api/skills/install", headers=auth, json={"url": url})
  assert r.status_code == 500, r.text
  assert not (skills_dir / "tips").exists()  # publish rolled back

  monkeypatch.undo()
  monkeypatch.setattr(rs.install, "_http_get", _fake_fetch({url: b"# tips"}))
  r = client.post("/api/skills/install", headers=auth, json={"url": url})
  assert r.status_code == 201, r.text


def _sidecar(skills_dir):
  try:
    return json.loads(
      (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).read_text(),
    )
  except OSError:
    return {}


def test_install_pins_every_fetch_to_the_resolved_commit(
  client, auth, skills_dir, monkeypatch,
):
  """A branch moving mid-install must not mix generations: the ref resolves
  to an OID once, and contents/tree/raw fetches all name that OID. The canned
  map only serves OID-pinned URLs — any fetch at `main` fails the test."""
  from urllib.parse import quote as q

  from app.routes import skills as rs

  spec = q(f"{PINNED}:sk", safe="")
  canned = {
    f"https://api.github.com/repos/o/r/commits/main":
      json.dumps({"sha": PINNED}).encode(),
    f"https://api.github.com/repos/o/r/contents/sk?ref={PINNED}":
      json.dumps([{"type": "dir", "name": "marker"}]).encode(),
    f"https://api.github.com/repos/o/r/git/trees/{spec}?recursive=1":
      json.dumps({
        "tree": [{
          "type": "blob", "mode": "100644", "path": "SKILL.md", "size": 4,
        }],
      }).encode(),
    f"https://raw.githubusercontent.com/o/r/{PINNED}/sk/SKILL.md":
      b"# sk\n",
  }
  monkeypatch.setattr(rs.install, "_http_get", _fake_fetch(canned))
  r = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "sk", "ref": "main"},
  )
  assert r.status_code == 201, r.text
  assert r.json()["skill"]["commit"] == PINNED
  # The exact installed revision is durable provenance.
  assert _sidecar(skills_dir)["sk"]["commit"] == PINNED


def test_install_rejects_truncated_tree(client, auth, skills_dir, monkeypatch):
  from urllib.parse import quote as q

  from app.routes import skills as rs

  spec = q(f"{PINNED}:sk", safe="")
  canned = {
    "https://api.github.com/repos/o/r/commits/main":
      json.dumps({"sha": PINNED}).encode(),
    f"https://api.github.com/repos/o/r/contents/sk?ref={PINNED}":
      json.dumps([{"type": "dir", "name": "marker"}]).encode(),
    f"https://api.github.com/repos/o/r/git/trees/{spec}?recursive=1":
      json.dumps({
        "truncated": True,
        "tree": [{
          "type": "blob", "mode": "100644", "path": "SKILL.md", "size": 4,
        }],
      }).encode(),
  }
  monkeypatch.setattr(rs.install, "_http_get", _fake_fetch(canned))
  r = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "sk", "ref": "main"},
  )
  assert r.status_code == 502, r.text
  assert "truncated" in r.json()["detail"]
  assert not (skills_dir / "sk").exists()


def test_install_rejects_invalid_ref(client, auth, skills_dir, monkeypatch):
  r = client.post(
    "/api/skills/install", headers=auth,
    json={"repo": "o/r", "path": "sk", "ref": "bad..ref"},
  )
  assert r.status_code == 400


def test_uninstall_refuses_symlink_and_keeps_record(client, auth, skills_dir):
  outside = skills_dir.parent / "outside-uninstall"
  outside.mkdir()
  (outside / "keep.md").write_text("survives")
  (skills_dir / "linked").symlink_to(outside)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(
    json.dumps({"linked": {"source": "o/r"}}),
  )
  r = client.delete("/api/skills/linked", headers=auth)
  assert r.status_code == 409, r.text
  assert (skills_dir / "linked").is_symlink()  # entry untouched
  assert (outside / "keep.md").exists()  # nothing deleted through the link
  assert "linked" in _sidecar(skills_dir)  # record kept — no false success


def test_uninstall_deletion_failure_keeps_record(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  d = skills_dir / "tips"
  d.mkdir()
  (d / "SKILL.md").write_text("# tips\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(
    json.dumps({"tips": {"source": "o/r"}}),
  )

  def failing_rmtree(path, **kwargs):
    raise OSError("busy")

  # Replace the module BINDING inside routes.skills only — patching the global
  # shutil module would leak into fixture teardown.
  import types

  monkeypatch.setattr(
    rs, "shutil", types.SimpleNamespace(rmtree=failing_rmtree),
  )
  r = client.delete("/api/skills/tips", headers=auth)
  assert r.status_code == 500, r.text
  assert d.exists()
  assert "tips" in _sidecar(skills_dir)  # record kept for the retry


def test_index_write_failure_degrades_to_warning_not_500(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  monkeypatch.setattr(rs.install, "_http_get", _fake_fetch({
    "https://x/tips.md": b"# tips",
  }))

  def failing_index(*args, **kwargs):
    raise OSError("read-only fs")

  monkeypatch.setattr(rs.skills, "write_index", failing_index)
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/tips.md"},
  )
  # The durable mutation succeeded — the response says so, with a warning.
  assert r.status_code == 201, r.text
  assert r.json()["warnings"]
  assert (skills_dir / "tips" / "SKILL.md").is_file()


# --- generated files are never skills (PR review round 2) ---


def test_catalog_index_file_is_not_enumerated_as_a_skill(client, auth, skills_dir):
  (skills_dir / "real.md").write_text("# real\n\nA skill.\n")
  (skills_dir / skills_mod.CATALOG_INDEX_FILENAME).write_text("# cache\n")
  rows = client.get("/api/skills", headers=auth).json()["skills"]
  assert [row["id"] for row in rows] == ["real"]
  skills_mod.write_index(skills_dir)
  index = (skills_dir / skills_mod.INDEX_FILENAME).read_text()
  assert "catalog-index" not in index


def test_generated_indexes_do_not_count_as_skill_loads(skills_dir):
  from app.claude_sdk_runner import _skill_file_read_name
  from app.codex_events import _skill_names_in_command
  from app.config import get_settings

  data_dir = get_settings().data_dir
  for stem in ("skills-index", "catalog-index"):
    assert _skill_file_read_name(
      "Read", {"file_path": f"{data_dir}/shared/skills/{stem}.md"}, "/",
    ) == ""
  cmd = (
    f"grep -i pdf {data_dir}/shared/skills/catalog-index.md && "
    f"cat {data_dir}/shared/skills/pdf-forms.md"
  )
  assert _skill_names_in_command(cmd, data_dir) == ["pdf-forms"]


# --- crash recovery: install is one durable, reconcilable transition ---


def test_crash_after_publish_reconciles_to_owned_and_uninstallable(
  client, auth, skills_dir,
):
  """Kill between the atomic rename and the record finalize: the published
  dir plus its durable 'installing' intent must reconcile to a normally owned
  skill — not an orphan that collides on retry and refuses uninstall."""
  d = skills_dir / "tips"
  d.mkdir()
  (d / "SKILL.md").write_text("# tips\n")
  digest = skills_mod.tree_digest_from_files({"SKILL.md": b"# tips\n"})
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "tips": {
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
      "tree_digest": digest, "executables": [],
    },
  }))

  repaired = skills_mod.reconcile_installed(skills_dir)
  assert repaired == ["tips"]
  rec = _sidecar(skills_dir)["tips"]
  assert "status" not in rec and "staging" not in rec  # finalized

  r = client.delete("/api/skills/tips", headers=auth)  # normally removable
  assert r.status_code == 200, r.text
  assert not d.exists()


def test_crash_before_publish_discards_staging_and_frees_retry(
  client, auth, skills_dir, monkeypatch,
):
  """Kill between the intent write and the rename: the staging dir and the
  intent record must both go, and a retry installs cleanly."""
  staged = skills_dir / ".staging-abc"
  staged.mkdir()
  (staged / "SKILL.md").write_text("# partial\n")
  digest = skills_mod.tree_digest_from_files({"SKILL.md": b"# partial\n"})
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "tips": {
      "source": "o/r", "status": "installing", "staging": ".staging-abc",
      "tree_digest": digest, "executables": [],
    },
  }))

  from app.routes import skills as rs

  monkeypatch.setattr(
    rs.install, "_http_get", _fake_fetch({"https://x/tips.md": b"# tips"}),
  )
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/tips.md"},
  )
  assert r.status_code == 201, r.text  # reconcile ran first — no collision
  assert not staged.exists()
  assert "status" not in _sidecar(skills_dir)["tips"]


def test_finalize_failure_is_truthful_and_self_heals(
  client, auth, skills_dir, monkeypatch,
):
  from app.routes import skills as rs

  monkeypatch.setattr(rs.install, "_http_get", _fake_fetch({
    "https://x/tips.md": b"# tips", "https://x/other.md": b"# other",
  }))

  real_write = rs._write_installed_sidecar
  calls = {"n": 0}

  def finalize_fails(skills_dir_, records):
    calls["n"] += 1
    if calls["n"] == 2:  # intent write succeeds, the FINALIZE write fails
      raise OSError("disk full")
    return real_write(skills_dir_, records)

  monkeypatch.setattr(rs, "_write_installed_sidecar", finalize_fails)
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/tips.md"},
  )
  assert r.status_code == 500
  # Truthful: published + reconcilable, no rollback claim.
  assert "reconcile" in r.json()["detail"]
  assert (skills_dir / "tips" / "SKILL.md").is_file()
  assert _sidecar(skills_dir)["tips"]["status"] == "installing"

  # The next skills operation heals it.
  monkeypatch.setattr(rs, "_write_installed_sidecar", real_write)
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/other.md"},
  )
  assert r.status_code == 201, r.text
  assert "status" not in _sidecar(skills_dir)["tips"]


def _write_updating_intent(
  skills_dir, *, old_bytes, new_bytes, previous, previous_executables=(),
):
  """Persist a mid-update `updating` sidecar intent for reconcile_installed.

  Returns the staging/backup dir handles so each state test can stage exactly
  the on-disk combination its crash point would have left behind."""
  old_digest = skills_mod.tree_digest_from_files({"SKILL.md": old_bytes})
  new_digest = skills_mod.tree_digest_from_files({"SKILL.md": new_bytes})
  staging = skills_dir / ".staging-demo"
  backup = skills_dir / ".backup-demo"
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": PINNED, "tree_digest": new_digest,
      "executables": [],
      "status": "updating", "staging": staging.name, "backup": backup.name,
      "previous_record": previous, "previous_tree_digest": old_digest,
      "previous_executables": list(previous_executables),
    },
  }))
  return staging, backup


def _make_tree(path, content):
  path.mkdir()
  (path / "SKILL.md").write_bytes(content)


def test_reconcile_update_intent_before_rename_discards_staging_and_restores(
  skills_dir,
):
  """Crash after the intent write but before any rename: the live tree is still
  the old one, the candidate sits only in staging. Reconcile must drop the
  staging tree and restore the pre-update record without touching the target."""
  old = b"---\nname: demo\nversion: 1\n---\nold\n"
  new = b"---\nname: demo\nversion: 2\n---\nnew\n"
  previous = {"source": "o/r", "repo": "o/r", "path": "skills/demo",
              "ref": "main", "commit": "a" * 40,
              "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": old})}
  staging, _backup = _write_updating_intent(
    skills_dir, old_bytes=old, new_bytes=new, previous=previous,
  )
  _make_tree(skills_dir / "demo", old)
  _make_tree(staging, new)

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == ["demo"]
  assert not staging.exists()
  assert (skills_dir / "demo" / "SKILL.md").read_bytes() == old
  assert _sidecar(skills_dir)["demo"] == previous


def test_reconcile_adoption_before_rename_preserves_historical_executable(
  skills_dir,
):
  old = b"# executable agent skill\n"
  new = b"# managed candidate\n"
  staging, _backup = _write_updating_intent(
    skills_dir,
    old_bytes=old,
    new_bytes=new,
    previous=None,
    previous_executables=["SKILL.md"],
  )
  target = skills_dir / "demo"
  _make_tree(target, old)
  (target / "SKILL.md").chmod(0o755)
  _make_tree(staging, new)

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == ["demo"]
  assert not staging.exists()
  assert (target / "SKILL.md").read_bytes() == old
  assert (target / "SKILL.md").stat().st_mode & 0o111
  assert "demo" not in _sidecar(skills_dir)


def test_reconcile_update_after_backup_rename_rolls_back_to_previous(skills_dir):
  """Crash after the old tree moved to backup but before the candidate was
  published: the target is missing. Reconcile must move the backup back into
  place, discard staging, and restore the pre-update record."""
  old = b"---\nname: demo\nversion: 1\n---\nold\n"
  new = b"---\nname: demo\nversion: 2\n---\nnew\n"
  previous = {"source": "o/r", "repo": "o/r", "path": "skills/demo",
              "ref": "main", "commit": "a" * 40,
              "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": old})}
  staging, backup = _write_updating_intent(
    skills_dir, old_bytes=old, new_bytes=new, previous=previous,
  )
  _make_tree(staging, new)
  _make_tree(backup, old)

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == ["demo"]
  assert not staging.exists()
  assert not backup.exists()
  assert (skills_dir / "demo" / "SKILL.md").read_bytes() == old
  assert _sidecar(skills_dir)["demo"] == previous


def test_reconcile_restart_finishes_rollback_after_sidecar_write_failure(
  skills_dir, monkeypatch,
):
  """A crash after rollback removed staging but before its sidecar write must
  converge on the next boot instead of leaving an eternal update intent."""
  old = b"# old\n"
  new = b"# new\n"
  previous = {
    "source": "o/r", "repo": "o/r", "path": "skills/demo",
    "ref": "main", "commit": "1" * 40,
    "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": old}),
    "executables": [],
  }
  staging, _backup = _write_updating_intent(
    skills_dir, old_bytes=old, new_bytes=new, previous=previous,
  )
  _make_tree(skills_dir / "demo", old)
  _make_tree(staging, new)

  real_atomic_write = skills_mod.atomic_write

  def fail_final_sidecar(*_args, **_kwargs):
    raise OSError("injected sidecar failure")

  monkeypatch.setattr(skills_mod, "atomic_write", fail_final_sidecar)
  with pytest.raises(OSError, match="injected sidecar failure"):
    skills_mod.reconcile_installed(skills_dir)

  assert not staging.exists()
  assert _sidecar(skills_dir)["demo"]["status"] == "updating"
  monkeypatch.setattr(skills_mod, "atomic_write", real_atomic_write)

  assert skills_mod.reconcile_installed(skills_dir) == ["demo"]
  assert _sidecar(skills_dir)["demo"] == previous


def test_reconcile_migrates_only_unchanged_nonexecutable_legacy_identity(
  skills_dir,
):
  target = skills_dir / "demo"
  target.mkdir()
  content = b"# old installer\n"
  (target / "SKILL.md").write_bytes(content)
  digest = skills_mod.tree_digest_from_files({"SKILL.md": content})
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {"source": "o/r", "tree_digest": digest},
  }))

  assert skills_mod.reconcile_installed(skills_dir) == ["demo"]
  assert _sidecar(skills_dir)["demo"]["executables"] == []


def test_reconcile_does_not_guess_legacy_identity_after_local_chmod(skills_dir):
  target = skills_dir / "demo"
  target.mkdir()
  content = b"# old installer\n"
  (target / "SKILL.md").write_bytes(content)
  (target / "SKILL.md").chmod(0o755)
  digest = skills_mod.tree_digest_from_files({"SKILL.md": content})
  legacy = {"source": "o/r", "tree_digest": digest}
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": legacy,
  }))

  assert skills_mod.reconcile_installed(skills_dir) == []
  assert _sidecar(skills_dir)["demo"] == legacy


def test_reconcile_update_published_finalizes_new_record_and_removes_backup(
  skills_dir,
):
  """Crash after the candidate was published but before cleanup/finalize: the
  new tree is live and the old tree lingers in backup. Reconcile must finalize
  the new record and remove the stale backup, never discarding the new tree."""
  old = b"---\nname: demo\nversion: 1\n---\nold\n"
  new = b"---\nname: demo\nversion: 2\n---\nnew\n"
  previous = {"source": "o/r", "repo": "o/r", "path": "skills/demo",
              "ref": "main", "commit": "a" * 40,
              "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": old})}
  _staging, backup = _write_updating_intent(
    skills_dir, old_bytes=old, new_bytes=new, previous=previous,
  )
  _make_tree(skills_dir / "demo", new)
  _make_tree(backup, old)

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == ["demo"]
  assert not backup.exists()
  assert (skills_dir / "demo" / "SKILL.md").read_bytes() == new
  rec = _sidecar(skills_dir)["demo"]
  for marker in ("status", "staging", "backup", "previous_record",
                 "previous_tree_digest", "previous_executables"):
    assert marker not in rec
  assert rec["tree_digest"] == skills_mod.tree_digest_from_files({"SKILL.md": new})
  assert rec["commit"] == PINNED


def test_reconcile_adoption_after_publish_removes_executable_old_backup(
  skills_dir,
):
  old = b"# executable agent skill\n"
  new = b"# managed candidate\n"
  _staging, backup = _write_updating_intent(
    skills_dir,
    old_bytes=old,
    new_bytes=new,
    previous=None,
    previous_executables=["SKILL.md"],
  )
  _make_tree(skills_dir / "demo", new)
  _make_tree(backup, old)
  (backup / "SKILL.md").chmod(0o755)

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == ["demo"]
  assert not backup.exists()
  record = _sidecar(skills_dir)["demo"]
  assert record.get("status") is None
  assert record["tree_digest"] == skills_mod.tree_digest_from_files({
    "SKILL.md": new,
  })
  assert record["executables"] == []


def test_reconcile_update_ambiguous_state_keeps_intent_and_deletes_nothing(
  skills_dir,
):
  """An unmodeled combination (both target and staging present with digests
  that match neither transition) is corruption or a squatting dir. Reconcile
  must keep the intent and every surviving tree for deliberate repair."""
  old = b"---\nname: demo\nversion: 1\n---\nold\n"
  new = b"---\nname: demo\nversion: 2\n---\nnew\n"
  other = b"---\nname: demo\nversion: 9\n---\nunexpected\n"
  previous = {"source": "o/r", "repo": "o/r", "path": "skills/demo",
              "ref": "main", "commit": "a" * 40,
              "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": old})}
  staging, _backup = _write_updating_intent(
    skills_dir, old_bytes=old, new_bytes=new, previous=previous,
  )
  _make_tree(skills_dir / "demo", other)  # neither old nor new
  _make_tree(staging, new)

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == []
  assert staging.exists()
  assert (skills_dir / "demo" / "SKILL.md").read_bytes() == other
  assert _sidecar(skills_dir)["demo"]["status"] == "updating"


# --- truthfulness: usage keying + install identity + API exposure ---


def test_uses_30d_keyed_by_disk_id_not_frontmatter_alias(
  client, auth, skills_dir,
):
  from app import activity

  (skills_dir / "real.md").write_text("# real\n\nA skill.\n")
  (skills_dir / "alias.md").write_text(
    "---\nname: real\ndescription: pretender\n---\nBody.\n",
  )
  activity.log_skill_load("chat-1", "real")

  rows = {r["id"]: r for r in client.get("/api/skills", headers=auth).json()["skills"]}
  assert rows["real"]["uses_30d"] == 1
  assert rows["alias"]["uses_30d"] == 0  # the alias borrows nothing


def test_url_install_records_content_hash_and_api_exposes_identity(
  client, auth, skills_dir, monkeypatch,
):
  import hashlib as _hashlib

  from app.routes import skills as rs

  body = b"---\nname: tips\ndescription: t\n---\nBody."
  monkeypatch.setattr(
    rs.install, "_http_get", _fake_fetch({"https://x/tips.md": body}),
  )
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/tips.md"},
  )
  assert r.status_code == 201, r.text
  rec = _sidecar(skills_dir)["tips"]
  # No commit exists for a raw URL — the content hash is the immutable
  # identity of the exact reviewed bytes.
  assert rec["commit"] is None
  assert rec["skill_sha256"] == _hashlib.sha256(body).hexdigest()
  # The record also carries the canonical full-tree digest recovery keys off.
  assert rec["tree_digest"] == skills_mod.tree_digest_from_files(
    {"SKILL.md": body},
  )
  assert rec["tree_digest"].startswith("sha256-tree-v1:")

  (row,) = client.get("/api/skills", headers=auth).json()["skills"]
  assert row["source_url"] == "https://x/tips.md"
  assert row["commit"] is None


# --- manage_skills revocation (owner-only downgrade) ---


def test_owner_can_revoke_manage_skills_from_minted_token(
  client, db, auth, skills_dir, monkeypatch,
):
  from app import models
  from app.routes import skills as rs

  monkeypatch.setattr(
    rs.install, "_http_get", _fake_fetch({"https://x/tips.md": b"# tips"}),
  )
  granted = _app_token(db, manage_skills=True)
  app_row = db.query(models.App).filter(models.App.name == "Skills").first()

  r = client.post(
    "/api/skills/install", headers=granted, json={"url": "https://x/tips.md"},
  )
  assert r.status_code == 201, r.text

  # Owner revokes; the ALREADY-MINTED app JWT loses access on its next call.
  r = client.patch(
    f"/api/apps/{app_row.id}", headers=auth, json={"manage_skills": False},
  )
  assert r.status_code == 200, r.text
  assert r.json()["manage_skills"] is False
  r = client.post(
    "/api/skills/install", headers=granted, json={"url": "https://x/tips.md"},
  )
  assert r.status_code == 403

  # Granting back via PATCH is refused — that path is manifest review.
  r = client.patch(
    f"/api/apps/{app_row.id}", headers=auth, json={"manage_skills": True},
  )
  assert r.status_code == 400
  # No-op True on an already-granted app is not a grant and passes through.


def test_index_body_defuses_hostile_frontmatter_name(skills_dir):
  (skills_dir / "evil.md").write_text(
    "---\nname: bad | `rm -rf` | name\ndescription: d | e\n---\nBody.\n",
  )
  skills_mod.write_index(skills_dir)
  text = (skills_dir / skills_mod.INDEX_FILENAME).read_text()
  (row,) = [l for l in text.splitlines() if "evil.md" in l]
  # Escaped pipes can't add table cells; the row stays one line.
  assert row.count(" | ") == 2


# --- exact-head re-review round: recovery confinement, privacy, contracts ---


def test_reconcile_staging_traversal_cannot_delete_outside_root(skills_dir):
  """R1-1: a corrupt sidecar `staging: '../victim'` must not rmtree a sibling."""
  victim = skills_dir.parent / "victim"
  victim.mkdir()
  (victim / "keep.txt").write_text("precious\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "tips": {"source": "o/r", "status": "installing", "staging": "../victim"},
  }))

  skills_mod.reconcile_installed(skills_dir)

  assert victim.is_dir() and (victim / "keep.txt").is_file()  # untouched


def test_reconcile_does_not_adopt_unrelated_dir_when_staging_present(skills_dir):
  """R1-2: target present AND recorded staging present is ambiguous — finalize
  nothing, delete nothing, keep the intent (fail closed)."""
  target = skills_dir / "pdf"
  target.mkdir()
  (target / "SKILL.md").write_text("# unrelated bytes\n")
  staging = skills_dir / ".staging-intended"
  staging.mkdir()
  (staging / "SKILL.md").write_text("# the intended skill\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": ".staging-intended",
    },
  }))

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == []  # nothing finalized
  rec = _sidecar(skills_dir)["pdf"]
  assert rec.get("status") == "installing"  # intent retained
  assert staging.is_dir()  # the intended tree is not stranded/deleted


def test_reconcile_keeps_unsafe_staging_tree_instead_of_treating_it_as_absent(
  skills_dir,
):
  staged = skills_dir / ".staging-intended"
  staged.mkdir()
  (staged / "SKILL.md").write_text("# reviewed\n")
  (staged / "escape").symlink_to(skills_dir / "elsewhere")
  digest = skills_mod.tree_digest_from_files({"SKILL.md": b"# reviewed\n"})
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": staged.name,
      "tree_digest": digest, "executables": [],
    },
  }))

  assert skills_mod.reconcile_installed(skills_dir) == []
  assert staged.is_dir()
  assert _sidecar(skills_dir)["pdf"]["status"] == "installing"


def test_reconcile_rejects_permission_tampering(skills_dir):
  target = skills_dir / "pdf"
  target.mkdir()
  (target / "SKILL.md").write_text("# reviewed\n")
  (target / "SKILL.md").chmod(0o755)
  digest = skills_mod.tree_digest_from_files({"SKILL.md": b"# reviewed\n"})
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
      "tree_digest": digest, "executables": [],
    },
  }))

  assert skills_mod.reconcile_installed(skills_dir) == []
  assert _sidecar(skills_dir)["pdf"]["status"] == "installing"


def test_reconcile_finalize_requires_matching_tree_digest(skills_dir):
  """R3-1: a published dir whose SKILL.md bytes != the record's canonical
  tree_digest is NOT adopted — the intent is left for deliberate repair."""
  target = skills_dir / "pdf"
  target.mkdir()
  (target / "SKILL.md").write_text("# tampered bytes\n")
  original_digest = skills_mod.tree_digest_from_files(
    {"SKILL.md": b"# the ORIGINAL bytes\n"},
  )
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
      "tree_digest": original_digest, "executables": [],
    },
  }))

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == []
  assert _sidecar(skills_dir)["pdf"].get("status") == "installing"


def test_reconcile_ignores_record_without_tree_digest(skills_dir):
  """R3-1 (B1): an 'installing' record carrying NO canonical tree_digest is
  corrupt state, not a legacy case to infer around: an arbitrary published dir
  that merely shares the name is never adopted, and the intent is retained."""
  target = skills_dir / "pdf"
  target.mkdir()
  (target / "SKILL.md").write_text("# unrelated dir squatting the name\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      # no skill_sha256, no files, no tree_digest — an incomplete record
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
    },
  }))

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == []
  assert _sidecar(skills_dir)["pdf"].get("status") == "installing"


def test_reconcile_rejects_tampered_resource_bytes(skills_dir):
  """R3-1 (B2): resource bytes are part of the identity. A valid SKILL.md with a
  replaced `scripts/run.py` must NOT finalize — the digest spans every file, so
  the sidecar can never claim the reviewed source while executable bytes differ."""
  reviewed = {
    "SKILL.md": b"---\nname: pdf\n---\nUse the helper.\n",
    "scripts/run.py": b"print('reviewed')\n",
  }
  digest = skills_mod.tree_digest_from_files(reviewed)

  target = skills_dir / "pdf"
  (target / "scripts").mkdir(parents=True)
  (target / "SKILL.md").write_bytes(reviewed["SKILL.md"])  # entry doc unchanged
  (target / "scripts" / "run.py").write_bytes(b"print('SWAPPED')\n")  # tampered
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
      "tree_digest": digest, "executables": [],
    },
  }))

  repaired = skills_mod.reconcile_installed(skills_dir)

  assert repaired == []
  assert _sidecar(skills_dir)["pdf"].get("status") == "installing"

  # The exact reviewed bytes DO finalize — proving the digest, not the name,
  # is what gates adoption.
  (target / "scripts" / "run.py").write_bytes(reviewed["scripts/run.py"])
  assert skills_mod.reconcile_installed(skills_dir) == ["pdf"]
  assert "status" not in _sidecar(skills_dir)["pdf"]


def test_reconcile_gc_reclaims_only_aged_unreferenced_staging(skills_dir):
  """R1-3: an aged `.staging-*` orphan NO record references (crash before the
  intent write) is reclaimed; a fresh one is left for a possible in-flight
  install. No sidecar exists, so only the GC can act."""
  import os
  import time

  orphan = skills_dir / ".staging-orphan"
  orphan.mkdir()
  old = time.time() - skills_mod._STAGING_GC_AGE_SECONDS - 60
  os.utime(orphan, (old, old))

  fresh = skills_dir / ".staging-fresh"
  fresh.mkdir()  # mtime = now

  skills_mod.reconcile_installed(skills_dir)

  assert not orphan.exists()  # aged + unreferenced -> reclaimed
  assert fresh.is_dir()  # too fresh -> possibly in-flight -> kept


def test_reconcile_corrupt_sidecar_never_mutates_recovery_trees(skills_dir):
  """A corrupt ownership record is not an empty record.

  Recovery cannot know whether a staging tree is orphaned or referenced, so it
  must leave even an aged candidate untouched.
  """
  import os
  import time

  staged = skills_dir / ".staging-only-copy"
  staged.mkdir()
  (staged / "SKILL.md").write_text("# only surviving copy\n")
  old = time.time() - skills_mod._STAGING_GC_AGE_SECONDS - 60
  os.utime(staged, (old, old))
  sidecar = skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR
  sidecar.write_text("{not json")

  assert skills_mod.reconcile_installed(skills_dir) == []
  assert staged.is_dir()
  assert sidecar.read_text() == "{not json"


def test_reconcile_refuses_tree_outside_installer_byte_bound(skills_dir):
  target = skills_dir / "pdf"
  target.mkdir()
  oversized = b"x" * (skills_mod.TREE_TOTAL_BYTES_MAX + 1)
  (target / "SKILL.md").write_bytes(oversized)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
      "tree_digest": skills_mod.tree_digest_from_files({"SKILL.md": oversized}),
    },
  }))

  assert skills_mod.reconcile_installed(skills_dir) == []
  assert _sidecar(skills_dir)["pdf"]["status"] == "installing"


def test_reconcile_enforces_entry_and_resource_budgets_separately(skills_dir):
  target = skills_dir / "pdf"
  target.mkdir()
  # Combined bytes remain below TREE_TOTAL_BYTES_MAX, but the entry document
  # alone is larger than the installer's SKILL.md cap.
  oversized_entry = b"x" * (skills_mod.SKILL_MAX_BYTES + 1)
  (target / "SKILL.md").write_bytes(oversized_entry)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
      "tree_digest": skills_mod.tree_digest_from_files({
        "SKILL.md": oversized_entry,
      }),
    },
  }))

  assert skills_mod.reconcile_installed(skills_dir) == []
  assert _sidecar(skills_dir)["pdf"]["status"] == "installing"


def test_reconcile_rejects_extra_empty_directory_not_created_by_installer(
  skills_dir,
):
  reviewed = {"SKILL.md": b"# pdf\n"}
  target = skills_dir / "pdf"
  target.mkdir()
  (target / "SKILL.md").write_bytes(reviewed["SKILL.md"])
  (target / "empty").mkdir()
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
      "tree_digest": skills_mod.tree_digest_from_files(reviewed),
    },
  }))

  assert skills_mod.reconcile_installed(skills_dir) == []
  assert _sidecar(skills_dir)["pdf"]["status"] == "installing"


def test_reconcile_malformed_filesystem_name_fails_closed(skills_dir):
  """A Unix filename that is not UTF-8 cannot crash the boot recovery sweep."""
  import os

  target = skills_dir / "pdf"
  target.mkdir()
  (target / "SKILL.md").write_text("# pdf\n")
  bad_path = os.fsencode(target) + b"/bad-\xff.md"
  fd = os.open(bad_path, os.O_CREAT | os.O_WRONLY, 0o600)
  os.close(fd)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "pdf": {
      "source": "o/r", "status": "installing", "staging": ".staging-gone",
      "tree_digest": skills_mod.tree_digest_from_files(
        {"SKILL.md": b"# pdf\n"},
      ),
    },
  }))

  assert skills_mod.reconcile_installed(skills_dir) == []
  assert _sidecar(skills_dir)["pdf"]["status"] == "installing"


def test_list_skills_keeps_raw_source_url_owner_only(
  client, auth, db, skills_dir,
):
  """A secret may occur in any URL component, including the path.

  App callers get immutable/structured provenance and no raw URL; the owner
  retains the exact submitted value.
  """
  d = skills_dir / "priv"
  d.mkdir()
  (d / "SKILL.md").write_text("# priv\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "priv": {
      "source": "example.com",
      "repo": "example/skills",
      "path": "private/token-in-path/SKILL.md",
      "commit": "a" * 40,
      "url": "https://example.com/private/token-in-path?token=secret#frag",
      "skill_sha256": "deadbeef",
    },
  }))

  owner_row = client.get("/api/skills", headers=auth).json()["skills"][0]
  assert owner_row["source_url"] == (
    "https://example.com/private/token-in-path?token=secret#frag"
  )
  assert owner_row["skill_sha256"] == "deadbeef"

  app_headers = _app_token(db, manage_skills=False)
  app_row = client.get("/api/skills", headers=app_headers).json()["skills"][0]
  assert app_row["source_url"] is None
  assert app_row["source_repo"] == "example/skills"
  assert app_row["commit"] == "a" * 40
  assert app_row["skill_sha256"] == "deadbeef"  # hash is safe for all callers


def test_list_skills_app_gets_only_validated_repo_locator(
  client, auth, db, skills_dir,
):
  d = skills_dir / "priv"
  d.mkdir()
  (d / "SKILL.md").write_text("# priv\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "priv": {
      "source": "example.com",
      "repo": "owner/repo",
      "path": "secret\nheader/SKILL.md",
      "commit": "not-a-commit",
    },
  }))

  owner_row = client.get("/api/skills", headers=auth).json()["skills"][0]
  assert owner_row["source_path"] == "secret\nheader/SKILL.md"
  assert owner_row["commit"] == "not-a-commit"

  app_row = client.get(
    "/api/skills", headers=_app_token(db, manage_skills=False),
  ).json()["skills"][0]
  assert app_row["source_repo"] is None
  assert app_row["source_path"] is None
  assert app_row["commit"] is None


def test_list_skills_does_not_parse_owner_source_url_for_app_caller(
  client, auth, db, skills_dir,
):
  """Damaged provenance remains owner-visible and cannot crash an app read."""
  d = skills_dir / "priv"
  d.mkdir()
  (d / "SKILL.md").write_text("# priv\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "priv": {
      "source": "example.com",
      # A malformed port: urlparse doesn't raise, but reading `.port` does.
      "url": "https://example.com:bad/path?token=secret",
    },
  }))

  owner_row = client.get("/api/skills", headers=auth).json()["skills"][0]
  assert owner_row["source_url"] == "https://example.com:bad/path?token=secret"

  app_headers = _app_token(db, manage_skills=False)
  r = client.get("/api/skills", headers=app_headers)
  assert r.status_code == 200, r.text  # fails safe, never 500
  assert r.json()["skills"][0]["source_url"] is None


def test_corrupt_sidecar_fails_install_closed_and_preserves_ownership(
  client, auth, skills_dir, monkeypatch,
):
  """F-4: a present-but-corrupt installed-skills sidecar must not be silently
  overwritten by a mutation (which would orphan every prior installed skill)."""
  from app.routes import skills as rs

  # A previously-installed dir skill + a corrupt (non-JSON) ownership sidecar.
  d = skills_dir / "old"
  d.mkdir()
  (d / "SKILL.md").write_text("# old\n")
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text("{not json")

  monkeypatch.setattr(
    rs.install, "_http_get", _fake_fetch({"https://x/new.md": b"# new"}),
  )
  r = client.post(
    "/api/skills/install", headers=auth, json={"url": "https://x/new.md"},
  )
  assert r.status_code == 500
  assert "corrupt" in r.json()["detail"]
  # Nothing published, corrupt sidecar untouched (recoverable by hand).
  assert not (skills_dir / "new").exists()
  assert (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).read_text() == "{not json"

  # Uninstall of a real installed skill is likewise refused while corrupt.
  r = client.delete("/api/skills/old", headers=auth)
  assert r.status_code == 500
  assert "corrupt" in r.json()["detail"]
  assert d.is_dir()


def test_codex_usage_counts_directory_entry_by_id(skills_dir):
  """A directory entry counts by id; its resources are not another load."""
  from app.codex_events import _skill_names_in_command
  from app.config import get_settings

  data_dir = get_settings().data_dir
  cmd = (
    f"cat {data_dir}/shared/skills/pdf/SKILL.md; "
    f"head {data_dir}/shared/skills/cron.md; "
    f"cat {data_dir}/shared/skills/pdf/reference.md"
  )
  assert _skill_names_in_command(cmd, data_dir) == ["pdf", "cron"]
  assert _skill_names_in_command(
    f"cat {data_dir}/shared/skills/pdf/reference.md", data_dir,
  ) == []


def _launcher_tree(skills_dir, *, launcher_mode):
  target = skills_dir / "demo"
  (target / "scripts").mkdir(parents=True)
  (target / "SKILL.md").write_bytes(b"# demo\n")
  launcher = target / "scripts" / "demo"
  launcher.write_bytes(b"#!/bin/sh\necho demo\n")
  launcher.chmod(launcher_mode)
  digest = skills_mod.tree_digest_on_disk(target)
  (skills_dir / skills_mod.INSTALLED_SKILLS_SIDECAR).write_text(json.dumps({
    "demo": {
      "source": "o/r", "repo": "o/r", "path": "skills/demo",
      "ref": "main", "commit": "1" * 40, "tree_digest": digest,
      "executables": ["scripts/demo"],
    },
  }))
  return launcher


def test_reconcile_restores_a_recorded_launcher_bit_on_unchanged_bytes(skills_dir):
  launcher = _launcher_tree(skills_dir, launcher_mode=0o664)

  assert "demo" in skills_mod.reconcile_installed(skills_dir)

  assert launcher.stat().st_mode & 0o111
  assert not (skills_dir / "demo" / "SKILL.md").stat().st_mode & 0o111


def test_reconcile_leaves_launcher_mode_alone_when_bytes_changed(skills_dir):
  launcher = _launcher_tree(skills_dir, launcher_mode=0o664)
  launcher.write_bytes(b"#!/bin/sh\necho local edit\n")

  assert "demo" not in skills_mod.reconcile_installed(skills_dir)

  assert not launcher.stat().st_mode & 0o111
