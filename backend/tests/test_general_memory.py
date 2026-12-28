"""The owner can keep general memory (the memory app and other chats'
summaries) out of one project; agents there, and their helpers, go without."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import app_git, app_tools, auth as auth_mod, general_memory, models, project_knowledge
from app.app_capabilities import contract_from_manifest
from app.chat_context import _build_app_context, recent_chat_summary_order
from app.chat_writer import create_chat
from app.config import get_settings
from app.system_prompts import compose_system_prompt, prompt_for_chat
from tests.test_app_tools import _agent_auth, _run
from tests.test_project_knowledge import _member, _project, _root

TOOL = {
  "name": "search", "description": "Search.",
  "input_schema": {"type": "object", "properties": {}},
}


def _app(db, slug, *, shared_memory=None, fragment):
  source = Path(get_settings().data_dir) / "apps" / slug
  source.mkdir(parents=True)
  (source / "core.md").write_text(fragment, encoding="utf-8")
  app_git.ensure_repo(source)
  app_git.commit_local(source, "apply")
  manifest = {"tools": [TOOL], "service": {"id": slug, "entry": "service.py"}}
  if shared_memory:
    manifest["permissions"] = {"shared_memory": shared_memory}
  row = models.App(
    name=slug.title(), slug=slug, description="", jsx_source="", source_dir=str(source),
    system_prompt_file="core.md",
    source_commit=app_git.head_sha(source, app_git.LOCAL_BRANCH),
    capability_contract=contract_from_manifest(manifest),
  )
  db.add(row)
  db.commit()
  return row


def _turn(client, auth, project_id, enabled):
  response = client.put(
    f"/api/projects/{project_id}/knowledge/general-memory",
    headers=auth, json={"enabled": enabled},
  )
  assert response.status_code == 200, response.text
  return response.json()["general_memory"]


def _chat(db, chat_id, project_id=None):
  row = create_chat(id=chat_id, title=chat_id, messages=[], project_id=project_id)
  db.add(row)
  db.commit()
  return row


@pytest.fixture
def service_calls(monkeypatch):
  calls = []

  async def invoke(app, owner, request, **_kwargs):
    calls.append(app.slug)
    return 200, {"ok": True}, {}, None
  monkeypatch.setattr(app_tools.app_services, "invoke_service", invoke)
  return calls


def test_it_is_on_until_the_owner_turns_it_off_and_the_choice_is_theirs_alone(
  client, auth, db, chat,
):
  pid = _project(client, auth)["id"]
  view = client.get(f"/api/projects/{pid}/knowledge", headers=auth).json()
  assert view["general_memory"] == {"enabled": True, "locked": False}
  assert _turn(client, auth, pid, False) == {"enabled": False, "locked": False}

  # An agent told to work without general memory cannot turn it back on.
  db.add(models.ChatRun(id="live-run", chat_id=chat.id, status="running"))
  db.commit()
  refused = client.put(
    f"/api/projects/{pid}/knowledge/general-memory",
    headers=_agent_auth(db, chat.id, "live-run"), json={"enabled": True},
  )
  assert refused.status_code == 403
  assert general_memory.chosen(pid) is False

  # Members neither see nor set it, and sharing keeps it off for good.
  _, member = _member(client, auth, pid)
  assert "general_memory" not in client.get(
    f"/api/projects/{pid}/knowledge", headers=member,
  ).json()
  assert client.put(
    f"/api/projects/{pid}/knowledge/general-memory", headers=member, json={"enabled": True},
  ).status_code in (401, 403)
  assert _turn(client, auth, pid, True) == {"enabled": True, "locked": True}


def test_the_choice_survives_the_review_of_an_outside_project(client, auth, db):
  pid = _project(client, auth)["id"]
  _turn(client, auth, pid, False)
  project_knowledge.mark_reviewed(Path(get_settings().data_dir), pid)
  assert general_memory.chosen(pid) is False


def test_the_memory_apps_tools_refuse_a_project_without_it_and_its_helpers(
  client, auth, db, service_calls,
):
  _app(db, "memory", shared_memory="write", fragment="SEARCH MEMORY")
  _app(db, "reflection", fragment="LOG FRICTION")
  pid = _project(client, auth)["id"]
  _chat(db, "in-project", pid)
  _chat(db, "elsewhere")
  _chat(db, "helper")
  for chat_id in ("in-project", "elsewhere", "helper"):
    _run(db, chat_id=chat_id, run_id=f"run-{chat_id}")
  db.add(models.Delegation(
    id="d1", parent_chat_id="in-project", parent_root_run_id="run-in-project",
    task_key="help", child_chat_id="helper", provider="claude", scope="write",
    cwd="/data", prompt_sha256="0" * 64,
  ))
  db.commit()

  def call(chat_id, name):
    response = client.post(
      "/api/agent/app-tools/call", headers=_agent_auth(db, chat_id, f"run-{chat_id}"),
      json={"name": name, "arguments": {}},
    )
    assert response.status_code == 200, response.text
    return response.json()

  assert call("in-project", "memory_search")["is_error"] is False
  _turn(client, auth, pid, False)
  service_calls.clear()
  for chat_id in ("in-project", "helper"):
    refused = call(chat_id, "memory_search")
    assert refused == {"result": general_memory.REFUSAL, "is_error": True}
  assert service_calls == []
  assert call("in-project", "reflection_search")["is_error"] is False
  assert call("elsewhere", "memory_search")["is_error"] is False
  assert service_calls == ["reflection", "memory"]


def test_a_new_chat_there_starts_without_the_memory_apps_instructions(client, auth, db):
  _app(db, "memory", shared_memory="write", fragment="SEARCH MEMORY")
  _app(db, "reflection", fragment="LOG FRICTION")
  pid = _project(client, auth)["id"]
  inside, outside = _chat(db, "in-project", pid), _chat(db, "elsewhere")
  assert prompt_for_chat(inside, "BASE", db, persist=False) == compose_system_prompt("BASE", db)

  _turn(client, auth, pid, False)
  prompt = prompt_for_chat(inside, "BASE", db, persist=True)
  assert "SEARCH MEMORY" not in prompt and "LOG FRICTION" in prompt
  assert "SEARCH MEMORY" in prompt_for_chat(outside, "BASE", db, persist=False)


def test_turning_it_on_reaches_a_chat_that_started_without_it(client, auth, db):
  _app(db, "memory", shared_memory="write", fragment="SEARCH MEMORY")
  _app(db, "reflection", fragment="LOG FRICTION")
  pid = _project(client, auth)["id"]
  _turn(client, auth, pid, False)
  stays, leaves = _chat(db, "stays", pid), _chat(db, "leaves", pid)
  before = prompt_for_chat(stays, "BASE", db, persist=True)
  prompt_for_chat(leaves, "BASE", db, persist=True)
  # The started prompt is kept as it was until the switch is on for the chat.
  assert prompt_for_chat(stays, "NEWER BASE", db, persist=True) == before

  leaves.project_id = None
  db.commit()
  whole = compose_system_prompt("BASE", db)
  assert prompt_for_chat(leaves, "NEWER BASE", db, persist=True) == whole
  assert prompt_for_chat(stays, "NEWER BASE", db, persist=True) == before

  _turn(client, auth, pid, True)
  assert prompt_for_chat(stays, "NEWER BASE", db, persist=False) == whole
  assert prompt_for_chat(stays, "NEWER BASE", db, persist=True) == whole
  # From here it is an ordinary started prompt: off again changes nothing.
  kept = stays.system_prompt_snapshot_id
  _turn(client, auth, pid, False)
  assert prompt_for_chat(stays, "NEWER BASE", db, persist=True) == whole
  assert stays.system_prompt_snapshot_id == kept


def test_a_chat_started_without_it_goes_on_when_the_memory_app_is_gone(client, auth, db):
  app = _app(db, "memory", shared_memory="write", fragment="SEARCH MEMORY")
  pid = _project(client, auth)["id"]
  _turn(client, auth, pid, False)
  row = _chat(db, "in-project", pid)
  before = prompt_for_chat(row, "BASE", db, persist=True)
  db.delete(app)
  db.commit()
  _turn(client, auth, pid, True)
  assert prompt_for_chat(row, "BASE", db, persist=True) == before


def test_a_choice_that_cannot_be_read_counts_as_off(client, auth, db):
  data = Path(get_settings().data_dir)
  pid = _project(client, auth)["id"]
  _turn(client, auth, pid, False)
  state = project_knowledge.state_dir(data, pid) / "state.json"
  for damaged in ("{not json", "[]"):
    state.write_text(damaged)
    assert general_memory.chosen(pid) is False
  # Saving something else does not turn it back on; the owner can.
  project_knowledge.mark_reviewed(data, pid)
  assert general_memory.chosen(pid) is False
  assert _turn(client, auth, pid, True) == {"enabled": True, "locked": False}


def test_a_review_at_the_same_moment_does_not_undo_the_choice(tmp_path, monkeypatch):
  # Both read the file before either writes, unless one waits for the other.
  meet = threading.Barrier(2)
  load = project_knowledge.load_state

  def slow_load(*args):
    state = load(*args)
    try:
      meet.wait(timeout=0.3)
    except threading.BrokenBarrierError:
      pass
    return state
  monkeypatch.setattr(project_knowledge, "load_state", slow_load)
  with ThreadPoolExecutor(2) as pool:
    for done in [
      pool.submit(project_knowledge.set_general_memory, tmp_path, "p", False),
      pool.submit(project_knowledge.mark_reviewed, tmp_path, "p"),
    ]:
      done.result()
  assert load(tmp_path, "p") == {"general_memory": False, "imported_reviewed": True}


def test_a_projects_chats_are_not_summarized_elsewhere_without_it(client, auth, db):
  pid = _project(client, auth)["id"]
  other = _project(client, auth, name="Other")["id"]
  _chat(db, "in-project", pid)
  _chat(db, "in-other", other)
  _chat(db, "elsewhere")
  for parent, child in (("in-project", "helper"), ("helper", "helpers-helper"), ("elsewhere", "other-helper")):
    _chat(db, child)
    db.add(models.Delegation(
      id=f"d-{child}", parent_chat_id=parent, parent_root_run_id="run",
      task_key=child, child_chat_id=child, provider="claude", scope="write",
      cwd="/data", prompt_sha256="0" * 64,
    ))
  db.commit()
  work = {"in-project", "helper", "helpers-helper"}
  rest = {"in-other", "elsewhere", "other-helper"}

  def summarized():
    return set(recent_chat_summary_order(db)) & (work | rest)

  assert summarized() == work | rest
  _turn(client, auth, pid, False)
  assert summarized() == rest
  _turn(client, auth, pid, True)
  assert summarized() == work | rest
  # A shared project is always without it.
  _member(client, auth, pid)
  assert summarized() == rest


def test_only_the_projects_own_chats_are_summarized_there(client, auth, db):
  pid = _project(client, auth)["id"]
  inside = _chat(db, "in-project", pid)
  _chat(db, "sibling", pid)
  _chat(db, "elsewhere")

  def summarized():
    return set(recent_chat_summary_order(
      db, project_id=general_memory.withheld_project(db, inside),
    ))

  assert {"in-project", "sibling", "elsewhere"} <= summarized()
  _turn(client, auth, pid, False)
  assert summarized() == {"in-project", "sibling"}


def test_every_turn_says_so_because_older_chats_keep_their_prompt(client, auth, db):
  pid = _project(client, auth)["id"]
  _chat(db, "in-project", pid)

  def block():
    return _build_app_context(db, "in-project", get_settings().data_dir)[0]

  assert "General memory is off" not in block()
  assert "belong in personal Memory" in block()
  _turn(client, auth, pid, False)
  assert "General memory is off" in block()
  assert "in a later message without it, general memory is on again" in block()
  assert "belong in personal Memory" not in block()
  # Also while an outside project's own knowledge is still withheld.
  project = db.get(models.Project, pid)
  project.project_type = "github:repository"
  db.commit()
  (_root(db, pid) / "AGENTS.md").write_text("Rules.\n")
  assert "withheld until the owner" in block() and "General memory is off" in block()


def test_a_compacted_turn_there_is_still_told_so(client, auth, db):
  from app.chat_context import project_reminder
  pid = _project(client, auth)["id"]
  _chat(db, "in-project", pid)

  def told():
    reads, _naming = project_reminder(db, "in-project", get_settings().data_dir)
    return any("general memory is off" in read for read in reads)

  assert not told()
  _turn(client, auth, pid, False)
  assert told()
