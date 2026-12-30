"""Contracts for durable delegated tasks and restrictive child policy."""
from sqlalchemy import event
from sqlalchemy.orm import object_session
from app import transcript_rows
from app.chat_writer import create_chat

from tests.goal_fixtures import goal_run as make_goal_run, persist_goal_fixture

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from datetime import UTC, datetime, timedelta
import threading

import pytest

from app import auth, models
from app.database import engine
from app.chat_writer import (
  AppendPending, Barrier, FinishRun, PromotePending, ResolvePark, StartTurn,
  await_ack, get_writer,
)
from app.codex_sdk_runner import _codex_config_overrides
from app.delegations import (
  RunPolicy,
  DelegationIntent,
  create_or_attach_delegation,
  delegation_source_work_id,
  delegation_source_work_filter,
  activity_continuation_delivery_source_work_id,
  own_helper_statuses,
  background_helper_chat_ids,
  delegation_execution_token,
  derived_status,
  ensure_delegation_started,
  interrupt_legacy_read_helpers,
  limit_resume_delegation,
  mark_cancelled,
  parent_root_run_id,
  helper_titles,
  policy_for_chat,
  serialize_background_helpers,
)
from app import chat_writer
from app.chat_titles import apply_generated_title
from test_app_fixtures import create_local_app


def _parent_with_run(client, owner_token, db):
  auth = {"Authorization": f"Bearer {owner_token}"}
  response = client.post("/api/chats", json={"title": "Parent"}, headers=auth)
  assert response.status_code == 200, response.text
  chat_id = response.json()["id"]
  db.add(make_goal_run(db,
    id="parent-physical",
    root_run_id="parent-root",
    chat_id=chat_id,
    status="running",
    provider="codex",
  ))
  db.commit()
  return chat_id


def test_legacy_read_cutover_is_durable_and_preserves_transcripts(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, owner_auth, name="Subagents")["id"]
  parent_id = _parent_with_run(client, owner_token, db)
  states = (
    (None, None), ("running", None),
    ("parked", "restart"), ("resume_pending", "restart"),
    ("parked", "usage_limit"), ("parked", "storage"),
    ("parked", "model_capacity"), ("parked_notified", "usage_limit"),
    ("completed", None),
  )
  for index, (status, park_reason) in enumerate(states):
    child_id = f"legacy-child-{index}"
    db.add(create_chat(
      id=child_id, title="Legacy task", provider="codex",
      created_by_app_id=app_id, auto_resume_on_restart=True,
      messages=[{"role": "user", "content": f"inspect {index}"}],
    ))
    db.add(models.Delegation(
      id=f"legacy-{index}", app_id=app_id, parent_chat_id=parent_id,
      parent_root_run_id="parent-root", task_key=f"legacy-{index}",
      child_chat_id=child_id, provider="codex", scope="read", cwd="/data",
      startup_prompt=f"inspect {index}",
      prompt_sha256=hashlib.sha256(f"inspect {index}".encode()).hexdigest(),
      notify_parent_on_complete=True,
    ))
    if status is not None:
      db.add(make_goal_run(db,
        id=f"legacy-run-{index}", root_run_id=f"legacy-run-{index}",
        chat_id=child_id, status=status, provider="codex",
        park_reason=park_reason,
      ))
  db.commit()

  count, parks = interrupt_legacy_read_helpers(db)
  assert count == 8
  assert set(parks) == {
    ("legacy-child-2", "legacy-run-2"),
    ("legacy-child-3", "legacy-run-3"),
    ("legacy-child-4", "legacy-run-4"),
    ("legacy-child-5", "legacy-run-5"),
    ("legacy-child-6", "legacy-run-6"),
  }
  for chat_id, run_token in parks:
    asyncio.run(await_ack(get_writer().submit(ResolvePark(
      chat_id=chat_id, run_token=run_token,
    ))))
  from app.chat import reconcile_startup_chats
  reconciled = reconcile_startup_chats(db)
  assert "legacy-child-1" not in reconciled.manual
  db.expire_all()
  for index, (status, _park_reason) in enumerate(states):
    row = db.get(models.Delegation, f"legacy-{index}")
    child = db.get(models.Chat, f"legacy-child-{index}")
    assert row.scope == "read" and row.startup_prompt == f"inspect {index}"
    assert list(transcript_rows.history(child))[0] == {"role": "user", "content": f"inspect {index}"}
    if status != "running":
      assert len(list(transcript_rows.history(child))) == 1
    if status == "completed":
      assert row.interrupted_at is None
      assert derived_status(db, row)[0] == "completed"
    else:
      assert row.interrupted_at is not None
      assert child.auto_resume_on_restart is False
      assert derived_status(db, row)[0] == "interrupted"
      assert len(db.query(models.ChatRun).filter_by(chat_id=child.id).all()) == (
        0 if status is None else 1
      )
      if status in {"parked", "resume_pending"}:
        expected = "interrupted" if _park_reason == "restart" else "parked_notified"
        assert db.get(models.ChatRun, f"legacy-run-{index}").status == expected
      if status == "running":
        assert db.get(models.ChatRun, f"legacy-run-{index}").status == "interrupted"
        blocks = list(transcript_rows.history(child))[-1].get("blocks") or []
        assert any("single-mode cutover" in block.get("message", "") for block in blocks)
        assert not any(block.get("resumable") for block in blocks)
      with pytest.raises(RuntimeError, match="cannot resume"):
        policy_for_chat(db, child.id)
  assert interrupt_legacy_read_helpers(db) == (0, [])


def test_child_policy_allows_only_explicit_owner_approved_protected_access():
  policy = RunPolicy(
    delegation_id="protected-access",
    app_id=1,
    provider="codex",
    model=None,
    effort=None,
    cwd="/data/cli-auth",
  ).system_prompt

  assert "/data/cli-auth and /data/.secret-key as protected by default" in policy
  assert "exact owner-approved operation" in policy
  assert "return the missing approval to the parent" in policy
  assert "minimize the paths and bytes inspected" in policy
  assert "Never read or write /data/cli-auth" not in policy
  assert "You may edit only within the requested working tree" in policy


def test_delegation_inherits_owner_tools_with_run_bound_delegation_identity(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, owner_auth, name="Read policy")['id']
  db.add_all([
    create_chat(id="parent", title="Parent", messages=[]),
    create_chat(id="read-child", title="Child", messages=[], created_by_app_id=app_id),
  ])
  db.add(models.Delegation(
    id="read-policy", app_id=app_id, parent_chat_id="parent",
    parent_root_run_id="parent-root", task_key="read", child_chat_id="read-child",
    provider="codex", model=None, effort=None, scope="write", cwd="/data/platform",
    prompt_sha256=hashlib.sha256(b"read").hexdigest(),
  ))
  db.add(make_goal_run(db,
    id="physical-child-run", root_run_id="physical-child-run",
    chat_id="read-child", status="running", provider="codex",
  ))
  db.commit()
  base = dict(
    delegation_id="read-policy",
    app_id=app_id,
    provider="codex",
    model=None,
    effort=None,
    cwd="/data/platform",
  )

  token = delegation_execution_token(
    db, RunPolicy(**base), run_id="physical-child-run",
  )
  claims = auth.decode_access_token(token)
  assert claims is not None
  assert claims.get("scope") is None
  assert claims["agent_chat"] == "read-child"
  assert claims["agent_run"] == "physical-child-run"
  assert claims["delegation_id"] == "read-policy"
  assert claims["delegation_chat"] == "read-child"

  response = client.get(
    "/api/connect/hosts",
    headers={"Authorization": f"Bearer {token}"},
  )
  assert response.status_code == 200, response.text


def test_limit_resume_identity_requires_the_exact_active_delegation_run(
  client, owner_token, db,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, owner_auth, name="Resume policy")['id']
  db.add_all([
    create_chat(id="resume-parent", title="Parent", messages=[]),
    create_chat(
      id="resume-child", title="Child", messages=[],
      created_by_app_id=app_id,
    ),
  ])
  db.add(models.Delegation(
    id="resume-delegation", app_id=app_id,
    parent_chat_id="resume-parent", parent_root_run_id="resume-root",
    task_key="resume", child_chat_id="resume-child", provider="claude",
    model="claude-opus-4-8", effort="low", scope="write", cwd="/data",
    prompt_sha256=hashlib.sha256(b"resume").hexdigest(),
  ))
  db.add(make_goal_run(db,
    id="resume-park", root_run_id="resume-park", chat_id="resume-child",
    status="parked", provider="claude", initiated_by_app_id=app_id,
  ))
  db.commit()

  assert limit_resume_delegation(
    db, child_chat_id="resume-child", run_token="resume-park",
    initiated_by_app_id=app_id,
  ).app_id == app_id
  db.get(models.ChatRun, "resume-park").status = "parked_notified"
  db.commit()
  assert limit_resume_delegation(
    db, child_chat_id="resume-child", run_token="resume-park",
    initiated_by_app_id=app_id,
  ).app_id == app_id
  assert limit_resume_delegation(
    db, child_chat_id="resume-child", run_token="resume-park",
    initiated_by_app_id=app_id + 1,
  ) is None

  delegation = db.get(models.Delegation, "resume-delegation")
  delegation.cancelled_at = datetime.now(UTC).replace(tzinfo=None)
  db.commit()
  assert limit_resume_delegation(
    db, child_chat_id="resume-child", run_token="resume-park",
    initiated_by_app_id=app_id,
  ) is None
  delegation.cancelled_at = None
  db.commit()

  app = db.get(models.App, app_id)
  app.deleted_at = datetime.now(UTC).replace(tzinfo=None)
  db.commit()
  assert limit_resume_delegation(
    db, child_chat_id="resume-child", run_token="resume-park",
    initiated_by_app_id=app_id,
  ) is None
  app.deleted_at = None
  db.commit()

  db.add(make_goal_run(db,
    id="resume-newer", root_run_id="resume-newer", chat_id="resume-child",
    status="running", provider="claude", initiated_by_app_id=app_id,
  ))
  db.commit()
  assert limit_resume_delegation(
    db, child_chat_id="resume-child", run_token="resume-park",
    initiated_by_app_id=app_id,
  ) is None


def test_explicit_retry_uses_the_exact_owned_limit_park(
  client, owner_token, db, monkeypatch,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, owner_auth, name="Retry paused helper")['id']
  db.add_all([
    create_chat(id="retry-parent", title="Parent", messages=[]),
    create_chat(
      id="retry-child", title="Child", messages=[],
      created_by_app_id=app_id,
    ),
  ])
  row = models.Delegation(
    id="retry-delegation", app_id=app_id,
    parent_chat_id="retry-parent", parent_root_run_id="retry-root",
    task_key="retry", child_chat_id="retry-child", provider="claude",
    model="claude-opus-4-8", effort="low", scope="write", cwd="/data",
    prompt_sha256=hashlib.sha256(b"retry").hexdigest(),
  )
  db.add(row)
  db.add(make_goal_run(db,
    id="retry-park", root_run_id="retry-park", chat_id="retry-child",
    status="parked_notified", provider="claude", initiated_by_app_id=app_id,
    park_reason="usage_limit",
    parked_until=(
      datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=4)
    ),
  ))
  db.commit()
  resumed = []

  async def _resume(chat_id, park_token=None, **kwargs):
    resumed.append((chat_id, park_token, kwargs))
    return True

  monkeypatch.setattr("app.chat._auto_resume_chat", _resume)
  # Ordinary idempotent attachment is observational: it must not spend a
  # provider retry merely because the helper reconnected to poll status.
  assert asyncio.run(ensure_delegation_started(db, row)) is False
  assert resumed == []

  foreign_app_id = create_local_app(
    client, owner_auth, name="Unrelated retry caller",
  )['id']
  foreign_token = client.post(
    "/api/auth/app-token", json={"app_id": foreign_app_id},
    headers=owner_auth,
  ).json()["token"]
  foreign = client.post(
    "/api/delegations/retry-delegation/retry",
    json={"run_token": "retry-park"},
    headers={"Authorization": f"Bearer {foreign_token}"},
  )
  assert foreign.status_code == 404
  assert resumed == []

  wrong = client.post(
    "/api/delegations/retry-delegation/retry",
    json={"run_token": "wrong-park"}, headers=owner_auth,
  )
  assert wrong.status_code == 200, wrong.text
  assert wrong.json()["retry_started"] is False
  assert wrong.json()["status"] == "paused"

  retried = client.post(
    "/api/delegations/retry-delegation/retry",
    json={"run_token": "retry-park"}, headers=owner_auth,
  )
  assert retried.status_code == 200, retried.text
  assert retried.json()["retry_started"] is True, retried.text
  assert retried.json()["status"] == "resuming"
  assert resumed == [("retry-child", "retry-park", {})]
  assert db.get(models.ChatRun, "retry-park").status == "resume_pending"

  replay = client.post(
    "/api/delegations/retry-delegation/retry",
    json={"run_token": "retry-park"}, headers=owner_auth,
  )
  assert replay.status_code == 200, replay.text
  assert replay.json()["retry_started"] is False
  assert resumed == [("retry-child", "retry-park", {})]

  old = db.get(models.ChatRun, "retry-park")
  old.status = "completed"
  db.add(make_goal_run(db,
    id="retry-new-park", root_run_id="retry-new-park",
    chat_id="retry-child", status="parked", provider="claude",
    initiated_by_app_id=app_id, park_reason="usage_limit",
    started_at=(
      datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=1)
    ),
    parked_until=(
      datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=5)
    ),
  ))
  db.commit()
  stale_replay = client.post(
    "/api/delegations/retry-delegation/retry",
    json={"run_token": "retry-park"}, headers=owner_auth,
  )
  assert stale_replay.status_code == 200, stale_replay.text
  assert stale_replay.json()["retry_started"] is False
  assert stale_replay.json()["physical_run_id"] == "retry-new-park"
  assert resumed == [("retry-child", "retry-park", {})]


def test_submit_is_idempotent_per_parent_root_and_task_key(
  client, owner_token, db, monkeypatch,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, auth, name="Subagents")['id']
  parent_chat_id = _parent_with_run(client, owner_token, db)
  starts = []

  async def fake_start(**kwargs):
    starts.append(kwargs)
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  body = {
    "app_id": app_id,
    "parent_chat_id": parent_chat_id,
    "task_key": "audit-restart",
    "prompt": "Audit restart recovery.",
    "provider": "codex",
    "scope": "write",
    "cwd": "/data/platform",
  }

  first = client.post("/api/delegations", json=body, headers=auth)
  assert first.status_code == 201, first.text
  assert first.json()["attached"] is False
  assert first.json()["observation_mode"] == "parent_wake"
  assert "max_budget_usd" not in first.json()
  assert first.json()["parent_root_run_id"] == "parent-root"
  assert first.json()["status"] == "starting"

  second = client.post("/api/delegations", json=body, headers=auth)
  assert second.status_code == 201, second.text
  assert second.json()["attached"] is True
  assert second.json()["id"] == first.json()["id"]
  # With no real StartTurn in this isolated test, attachment safely re-enters
  # the same child claim rather than creating another control/chat row.
  assert len(starts) == 2
  assert db.query(models.Delegation).count() == 1

  omitted_cwd = dict(body)
  omitted_cwd.pop("cwd")
  legacy_default_attach = client.post(
    "/api/delegations", json=omitted_cwd, headers=auth,
  )
  assert legacy_default_attach.status_code == 201, legacy_default_attach.text
  assert legacy_default_attach.json()["attached"] is True
  assert legacy_default_attach.json()["cwd"] == "/data/platform"

  explicit_cwd_conflict = client.post(
    "/api/delegations", json={**body, "cwd": "/data"}, headers=auth,
  )
  assert explicit_cwd_conflict.status_code == 409

  conflict = client.post(
    "/api/delegations",
    json={**body, "prompt": "Different work."},
    headers=auth,
  )
  assert conflict.status_code == 409

  blocking_attach = client.post(
    "/api/delegations",
    json={**body, "notify_parent_on_complete": False},
    headers=auth,
  )
  assert blocking_attach.status_code == 201, blocking_attach.text
  assert blocking_attach.json()["attached"] is True
  assert blocking_attach.json()["observation_mode"] == "inline"
  db.expire_all()
  inline_owner = db.query(models.Delegation).filter_by(
    task_key="audit-restart",
  ).one()
  assert inline_owner.notify_parent_on_complete is False

  background_task = {
    **body,
    "task_key": "observer-upgrade",
    "notify_parent_on_complete": False,
  }
  blocking_first = client.post(
    "/api/delegations", json=background_task, headers=auth,
  )
  assert blocking_first.status_code == 201, blocking_first.text
  assert blocking_first.json()["observation_mode"] == "inline"
  db.expire_all()
  observation_only = db.query(models.Delegation).filter_by(
    task_key="observer-upgrade",
  ).one()
  assert observation_only.notify_parent_on_complete is False
  background_later = client.post(
    "/api/delegations",
    json={**background_task, "notify_parent_on_complete": True},
    headers=auth,
  )
  assert background_later.status_code == 201, background_later.text
  assert background_later.json()["attached"] is True
  assert background_later.json()["observation_mode"] == "inline"
  db.expire_all()
  retained_inline_owner = db.query(models.Delegation).filter_by(
    task_key="observer-upgrade",
  ).one()
  assert retained_inline_owner.notify_parent_on_complete is False


def test_single_mode_submit_accepts_old_write_but_never_upgrades_old_read(
  client, owner_token, db, monkeypatch,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, auth, name="Subagents")["id"]
  parent_id = _parent_with_run(client, owner_token, db)
  starts = []

  async def fake_start(**kwargs):
    starts.append(kwargs)
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  body = {
    "app_id": app_id, "parent_chat_id": parent_id,
    "task_key": "inspect", "prompt": "Inspect the task.",
    "provider": "codex",
  }
  created = client.post("/api/delegations", json=body, headers=auth)
  assert created.status_code == 201, created.text
  assert created.json()["scope"] == "write"
  attached = client.post("/api/delegations", json={
    **body, "scope": "write",
  }, headers=auth)
  assert attached.status_code == 201 and attached.json()["attached"]
  rejected = client.post("/api/delegations", json={
    **body, "scope": "read",
  }, headers=auth)
  assert rejected.status_code == 422
  assert len(starts) == 2

  row = db.get(models.Delegation, created.json()["id"])
  from app.app_services import request_actor
  from app.deps import Principal
  actor = Principal(
    owner=db.query(models.Owner).one(), app_id=None,
    delegation_id=row.id,
  )
  assert request_actor(db, actor)["access"] == "write"
  row.scope = "read"
  row.interrupted_at = datetime.now(UTC).replace(tzinfo=None)
  db.commit()
  assert request_actor(db, actor)["access"] == "read"
  legacy_attach = client.post("/api/delegations", json=body, headers=auth)
  assert legacy_attach.status_code == 201, legacy_attach.text
  assert legacy_attach.json()["id"] == row.id
  assert legacy_attach.json()["status"] == "interrupted"
  assert len(starts) == 2


def test_physical_root_is_the_delegation_parent(db, chat):
  db.add(make_goal_run(db,
    id="goal-physical", root_run_id="logical-before-restart",
    chat_id=chat.id, status="running", provider="codex",
    goal_objective="Ship", goal_id="stable-goal",
  ))
  db.commit()
  assert parent_root_run_id(db, chat.id, require_active=True) == "logical-before-restart"


def test_goal_submit_reattaches_across_attempts_with_omitted_cwd(
  client, owner_token, db, monkeypatch,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  parent_id = _parent_with_run(client, owner_token, db)
  first_run = db.get(models.ChatRun, "parent-physical")
  first_run.goal_id = "goal-cwd"
  db.commit()

  async def fake_start(**kwargs):
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  body = {
    "parent_chat_id": parent_id, "task_key": "same-goal-task",
    "prompt": "Do the work.", "provider": "codex", "cwd": "/data/platform",
  }
  first = client.post("/api/delegations", json=body, headers=auth)
  assert first.status_code == 201, first.text
  first_run.status = "completed"
  db.add(make_goal_run(db, id="goal-attempt-2", root_run_id="goal-attempt-2",
    chat_id=parent_id, status="running", provider="codex", goal_id="goal-cwd",
    started_at=datetime(2026, 1, 2)))
  db.commit()

  retry = client.post("/api/delegations", json={
    key: value for key, value in body.items() if key != "cwd"
  }, headers=auth)
  assert retry.status_code == 201, retry.text
  assert retry.json()["attached"] is True
  assert retry.json()["id"] == first.json()["id"]
  assert retry.json()["cwd"] == "/data/platform"
  assert db.query(models.Delegation).count() == 1


def test_submit_records_the_plan_task_and_refuses_an_unknown_one(
  client, owner_token, db, monkeypatch,
):
  """A submitted plan_task reaches the row; a bad one is refused, not dropped."""
  auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, auth, name="Subagents")['id']
  parent_chat_id = _parent_with_run(client, owner_token, db)

  async def fake_start(**kwargs):
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  body = {
    "app_id": app_id, "parent_chat_id": parent_chat_id,
    "task_key": "review-round-two", "prompt": "Review round two.",
    "provider": "codex", "scope": "write",
  }
  refused = client.post(
    "/api/delegations", json={**body, "plan_task": "r2"}, headers=auth,
  )
  assert refused.status_code == 422, refused.text
  assert "no active Goal plan" in refused.json()["detail"]

  created = client.post("/api/delegations", json=body, headers=auth)
  assert created.status_code == 201, created.text
  db.expire_all()
  row = db.get(models.Delegation, created.json()["id"])
  assert row.goal_task_id is None


def test_app_token_can_only_submit_bounded_work_under_its_own_child(
  client, owner_token, db, monkeypatch,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, owner_auth, name="Subagents")['id']
  app_token = client.post(
    "/api/auth/app-token", json={"app_id": app_id}, headers=owner_auth,
  ).json()["token"]
  app_auth = {"Authorization": f"Bearer {app_token}"}
  parent_chat_id = _parent_with_run(client, owner_token, db)

  async def fake_start(**_kwargs):
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  body = {
    "app_id": app_id,
    "parent_chat_id": parent_chat_id,
    "task_key": "bounded-review",
    "prompt": "Review only.",
    "provider": "claude",
    "scope": "write",
    "cwd": "/data",
  }
  created = client.post("/api/delegations", json=body, headers=owner_auth)
  assert created.status_code == 201, created.text

  listing = client.get("/api/delegations", headers=app_auth)
  assert listing.status_code == 200, listing.text
  assert [row["id"] for row in listing.json()["items"]] == [created.json()["id"]]

  rejected = client.post("/api/delegations", json=body, headers=app_auth)
  assert rejected.status_code == 403

  child_id = created.json()["child_chat_id"]
  db.add(make_goal_run(db,
    id="child-parent-run", root_run_id="child-parent-run",
    chat_id=child_id, status="running", provider="claude",
  ))
  db.commit()
  child_policy = policy_for_chat(db, child_id)
  assert child_policy is not None and child_policy.depth == 1
  child_auth = {
    "Authorization": f"Bearer {delegation_execution_token(db, child_policy, run_id='child-parent-run')}"
  }
  async def fake_models(_data_dir):
    return {
      "claude": [{"id": "claude-sonnet-4-6", "label": "Sonnet"}],
      "codex": [{"id": "gpt-5.6-sol", "label": "Sol"}],
    }
  monkeypatch.setattr(
    "app.routes.delegations.providers.list_models", fake_models,
  )
  capabilities = client.get(
    "/api/delegations/capabilities", headers=child_auth,
  )
  assert capabilities.status_code == 200, capabilities.text
  assert capabilities.json()["helpers"] == {}
  assert capabilities.json()["models"]["codex"][0]["id"] == "gpt-5.6-sol"
  nested = client.post("/api/delegations", json={
    **body,
    "parent_chat_id": child_id,
    "task_key": "nested-check",
    "prompt": "Check one bounded detail.",
  }, headers=child_auth)
  assert nested.status_code == 201, nested.text
  nested_policy = policy_for_chat(db, nested.json()["child_chat_id"])
  assert nested_policy is not None and nested_policy.depth == 2
  sibling = client.post("/api/delegations", json={
    **body,
    "parent_chat_id": child_id,
    "task_key": "nested-edit",
    "prompt": "Make one bounded edit.",
    "scope": "write",
  }, headers=child_auth)
  assert sibling.status_code == 201, sibling.text

  # Ownership may continue through as many useful local levels as the work
  # needs. Every bearer still owns only its direct children.
  nested_parent = nested.json()["child_chat_id"]
  for depth in (3, 4):
    db.add(make_goal_run(db,
      id=f"depth-{depth}-parent-run",
      root_run_id=f"depth-{depth}-parent-run",
      chat_id=nested_parent,
      status="running",
      provider="claude",
    ))
    db.commit()
    nested_parent_policy = policy_for_chat(db, nested_parent)
    assert nested_parent_policy is not None
    nested_auth = {
      "Authorization": (
        f"Bearer {delegation_execution_token(db, nested_parent_policy, run_id=f'depth-{depth}-parent-run')}"
      )
    }
    deeper = client.post("/api/delegations", json={
      **body,
      "parent_chat_id": nested_parent,
      "task_key": f"depth-{depth}",
      "prompt": f"Check depth {depth}.",
    }, headers=nested_auth)
    assert deeper.status_code == 201, deeper.text
    nested_parent = deeper.json()["child_chat_id"]

  db.add(make_goal_run(db,
    id="depth-5-parent-run",
    root_run_id="depth-5-parent-run",
    chat_id=nested_parent,
    status="running",
    provider="claude",
  ))
  db.commit()
  fifth_parent_policy = policy_for_chat(db, nested_parent)
  assert fifth_parent_policy is not None and fifth_parent_policy.depth == 4
  fifth_parent_auth = {
    "Authorization": (
      f"Bearer {delegation_execution_token(db, fifth_parent_policy, run_id='depth-5-parent-run')}"
    )
  }
  fifth = client.post("/api/delegations", json={
    **body,
    "parent_chat_id": nested_parent,
    "task_key": "depth-5",
    "prompt": "Continue one more bounded level.",
  }, headers=fifth_parent_auth)
  assert fifth.status_code == 201, fifth.text
  fifth_policy = policy_for_chat(db, fifth.json()["child_chat_id"])
  assert fifth_policy is not None and fifth_policy.depth == 5


def test_delegation_listing_exposes_run_usage_without_loading_result(
  client, owner_token, db, monkeypatch,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, owner_auth, name="Subagents")['id']
  app_token = client.post(
    "/api/auth/app-token", json={"app_id": app_id}, headers=owner_auth,
  ).json()["token"]
  parent_chat_id = _parent_with_run(client, owner_token, db)

  async def fake_start(**_kwargs):
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  created = client.post("/api/delegations", json={
    "app_id": app_id,
    "parent_chat_id": parent_chat_id,
    "task_key": "usage-visible",
    "prompt": "Review only.",
    "provider": "codex",
    "scope": "write",
  }, headers=owner_auth).json()
  db.add(make_goal_run(db,
    id="usage-run", root_run_id="usage-run",
    chat_id=created["child_chat_id"], status="completed", provider="codex",
    input_tokens=1200, output_tokens=300, cache_read_input_tokens=800,
    reasoning_output_tokens=75, total_tokens=1575, cost_usd=0.42,
  ))
  db.commit()

  listing = client.get(
    "/api/delegations", headers={"Authorization": f"Bearer {app_token}"},
  )
  assert listing.status_code == 200, listing.text
  row = listing.json()["items"][0]
  assert row["result"] == ""
  assert row["usage"] == {
    "input_tokens": 1200,
    "output_tokens": 300,
    "cache_read_input_tokens": 800,
    "cache_creation_input_tokens": None,
    "reasoning_output_tokens": 75,
    "total_tokens": 1575,
    "cost_usd": 0.42,
  }


def test_delegation_listing_reads_a_fixed_number_of_queries_for_any_page_size(
  client, owner_token, db, monkeypatch,
):
  """The polled helper list batches runs, parent titles, and lifecycle repair
  instead of three queries per row, and still matches the single-row view."""
  from sqlalchemy import event

  from app.database import engine
  from app.delegations import serialize_delegation

  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  parent_chat_id = _parent_with_run(client, owner_token, db)

  async def fake_start(**_kwargs):
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  created = []
  for index, status in enumerate(("completed", "running", None)):
    response = client.post("/api/delegations", json={
      "parent_chat_id": parent_chat_id,
      "task_key": f"batched-{index}",
      "prompt": "Review only.",
      "provider": "codex",
      "scope": "write",
    }, headers=owner_auth)
    assert response.status_code == 201, response.text
    created.append(response.json())
    if status is not None:
      db.add(make_goal_run(db,
        id=f"batched-run-{index}", root_run_id=f"batched-run-{index}",
        chat_id=response.json()["child_chat_id"], status=status,
        provider="codex", total_tokens=10 * (index + 1),
      ))
  db.commit()

  def selects_for(limit):
    statements = []

    def capture(_conn, _cursor, statement, *_args):
      if statement.lstrip().upper().startswith("SELECT"):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
      response = client.get(
        f"/api/delegations?parent_chat_id={parent_chat_id}&limit={limit}",
        headers=owner_auth,
      )
    finally:
      event.remove(engine, "before_cursor_execute", capture)
    assert response.status_code == 200, response.text
    return response.json()["items"], len(statements)

  selects_for(3)  # first read records the lifecycle facts it repairs
  one, one_selects = selects_for(1)
  items, three_selects = selects_for(3)
  assert len(one) == 1 and len(items) == 3
  assert three_selects == one_selects

  db.expire_all()
  rows = {
    row.id: row for row in db.query(models.Delegation).filter(
      models.Delegation.parent_chat_id == parent_chat_id,
    )
  }
  assert {item["id"] for item in items} == {row["id"] for row in created}
  for item in items:
    assert item == serialize_delegation(
      db, rows[item["id"]], include_result=False,
    )
  assert {item["status"] for item in items} == {"completed", "running", "starting"}
  assert all(item["parent_chat_title"] == "Parent" for item in items)


def test_helper_activity_grant_lets_an_app_observe_every_helper_read_only(
  client, owner_token, db, monkeypatch,
):
  owner_auth = {"Authorization": f"Bearer {owner_token}"}
  observer_id = create_local_app(client, owner_auth, name="Observer")["id"]
  other_id = create_local_app(client, owner_auth, name="Other")["id"]
  observer_auth = {"Authorization": "Bearer " + client.post(
    "/api/auth/app-token", json={"app_id": observer_id}, headers=owner_auth,
  ).json()["token"]}
  parent_chat_id = _parent_with_run(client, owner_token, db)

  async def fake_start(**_kwargs):
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  others = client.post("/api/delegations", json={
    "app_id": other_id, "parent_chat_id": parent_chat_id,
    "task_key": "other-app-helper", "prompt": "Review only.", "provider": "codex",
  }, headers=owner_auth)
  assert others.status_code == 201, others.text
  helper_id = others.json()["id"]

  def visible():
    listing = client.get("/api/delegations", headers=observer_auth)
    assert listing.status_code == 200, listing.text
    return [item["id"] for item in listing.json()["items"]]

  assert visible() == []
  assert client.get(f"/api/delegations/{helper_id}", headers=observer_auth).status_code == 404

  observer = db.query(models.App).filter(models.App.id == observer_id).one()
  reviewed = dict(observer.capability_contract or {})
  observer.capability_contract = {
    **reviewed, "data": {**(reviewed.get("data") or {}), "helper_activity_read": True},
  }
  db.commit()

  assert visible() == [helper_id]
  detail = client.get(f"/api/delegations/{helper_id}", headers=observer_auth)
  assert detail.status_code == 200, detail.text
  assert detail.json()["task_key"] == "other-app-helper"
  # Observing grants no history and no control over another app's helper.
  assert client.get(
    f"/api/delegations/{helper_id}?include_history=true", headers=observer_auth,
  ).status_code == 403
  assert client.post(
    f"/api/delegations/{helper_id}/cancel", json={}, headers=observer_auth,
  ).status_code == 404

  observer.capability_contract = reviewed
  db.commit()
  assert visible() == []


def _run_sessionless_write_helper(
  db, monkeypatch, *, history, earlier_runs, continuation,
  continuation_control=None,
):
  """Run one turn of a write helper that has history but no provider session.

  ``earlier_runs`` maps each earlier run id to whether it crossed provider
  entry, or to ``(admitted, root_run_id)``. ``continuation`` is the prompt
  text, or a callable building it from ``(db, child_chat)``.
  ``continuation_control`` is the writer-committed ``continuation_json`` of
  the current run; ``None`` models an unrelated follow-up with no durable
  continuation identity. Returns the prompts the provider received and the
  final history row.
  """
  from app import chat as chat_mod, schemas
  from app.broadcast import create_broadcast

  task = history[0]["content"]
  app = models.App(
    slug="test-fresh-helper",
    source_dir="/tmp/mobius-tests/test-fresh-helper",
    name="Subagents", description="", jsx_source="",
  )
  db.add(app)
  db.flush()
  parent = create_chat(id="parent", title="Parent", messages=[])
  child = create_chat(
    id="child", title="Child", provider="claude",
    created_by_app_id=app.id, session_id=None, messages=history,
  )
  db.add_all((parent, child))
  db.flush()
  db.add(models.Delegation(
    id="delegation", app_id=app.id, parent_chat_id=parent.id,
    parent_root_run_id="parent-root", task_key="fresh",
    child_chat_id=child.id, provider="claude", model=None, effort=None,
    scope="write", cwd="/data",
    prompt_sha256=hashlib.sha256(task.encode()).hexdigest(),
  ))
  for run_id, spec in earlier_runs.items():
    admitted, root = spec if isinstance(spec, tuple) else (spec, run_id)
    db.add(make_goal_run(db,
      id=run_id, root_run_id=root, chat_id=child.id,
      status="interrupted", end_reason="recovered", provider="claude",
      provider_execution_admitted=admitted,
    ))
    if admitted is None:
      # An upgraded pre-ledger row is NULL; the insert default would hide it.
      db.flush()
      db.query(models.ChatRun).filter(models.ChatRun.id == run_id).update(
        {models.ChatRun.provider_execution_admitted: None},
      )
  run_token = "fresh-helper"
  fresh = make_goal_run(db,
    id=run_token, root_run_id=run_token, chat_id=child.id,
    status="running", provider="claude", provider_execution_admitted=False,
  )
  if continuation_control is not None:
    fresh.continuation_json = continuation_control
  db.add(fresh)
  db.commit()
  monkeypatch.setattr("app.providers.ClaudeProvider.check_auth", lambda *a: None)
  monkeypatch.setattr(
    "app.providers.ClaudeProvider.ensure_auth", lambda *a: asyncio.sleep(0),
  )
  prompts = []

  async def runner(**kwargs):
    prompts.append(kwargs["user_message"])
    return {"session_id": "helper-session", "cost_usd": 0.0, "error": None}

  monkeypatch.setattr("app.claude_helper_host.run_claude_host_turn", runner)
  monkeypatch.setattr("app.claude_sdk_runner.run_claude_sdk_turn", runner)
  create_broadcast(child.id)
  if callable(continuation):
    continuation = continuation(db, child)

  asyncio.run(chat_mod._run_chat_impl(
    messages=[
      *(schemas.ChatMessage(role=row["role"], content=row.get("content") or "")
        for row in history),
      schemas.ChatMessage(role="user", content=continuation),
    ],
    chat_id=child.id, session_id=None, provider_id="claude",
    run_token=run_token, run_gen=chat_mod.current_run_generation(child.id),
  ))

  db.expire_all()
  final = list(transcript_rows.history(db.get(models.Chat, child.id)))[-1]
  return prompts, final


_MEMORY_HOLD_BLOCK = {
  "type": "error", "resumable": True,
  "message": "This background turn is waiting for memory headroom.",
  "pause": {"kind": "memory", "check_at": "2026-11-30T18:58:38+00:00"},
}


def test_helper_without_resumable_session_needs_parent_review(
  client, owner_token, db, monkeypatch,
):
  """A helper whose first turn ended before any session was recorded (a
  restart, a failed start) resumes in a fresh provider session. That session
  must not replay prior trusted work without parent review."""
  prompts, final = _run_sessionless_write_helper(
    db, monkeypatch,
    history=[
      {"role": "user", "content": "TASK_SENTINEL: audit the three Reflection runs"},
      {"role": "assistant", "content": "PARTIAL_WORK_SENTINEL"},
    ],
    earlier_runs={},
    continuation="Resume the interrupted owner work after the planned server restart.",
  )

  assert prompts == []
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" in str(final)


def _memory_continuation(superseded_run_id):
  """The provider prompt the memory continuation builds for a held run."""
  from app.continuations import continuation_protocol_source, undelivered_input

  def build(db, child):
    return continuation_protocol_source(
      reason="memory", control_id="cid-memory", run_token="fresh-helper",
      undelivered=undelivered_input(
        db, child, db.get(models.ChatRun, superseded_run_id),
      ),
    )["content"]
  return build


def _memory_control(superseded_run_id, *, reason="memory"):
  """The writer-committed ``continuation_json`` binding the current run to the
  held run it resumes. This is the durable continuation identity a plain
  follow-up never has."""
  from app.continuations import continuation_control_envelope

  return continuation_control_envelope(
    reason=reason, control_id="cid-memory",
    supersedes_run_token=superseded_run_id,
  )


def test_write_helper_held_for_memory_before_its_first_turn_starts_when_memory_clears(
  client, owner_token, db, monkeypatch,
):
  """Admission deferred the helper's only turn before any provider ran, so it
  did no work; its memory continuation must start it with its task, not ask
  for review."""
  task = "TASK_SENTINEL: prepare the bounded change"
  prompts, final = _run_sessionless_write_helper(
    db, monkeypatch,
    history=[
      {"role": "user", "content": task},
      {"id": "rt-held", "role": "assistant", "content": "",
       "blocks": [_MEMORY_HOLD_BLOCK]},
    ],
    earlier_runs={"rt-held": False},
    continuation=_memory_continuation("rt-held"),
    continuation_control=_memory_control("rt-held"),
  )

  assert len(prompts) == 1 and task in prompts[0]
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" not in str(final)


def test_write_helper_follow_up_without_continuation_identity_needs_parent_review(
  client, owner_token, db, monkeypatch,
):
  """The held-helper carve-out must bind to the held run's own resource-park
  continuation. An unrelated follow-up (an owner send or a parent
  ``message_agent``) opens an ordinary run with no continuation control, so it
  would reach a fresh provider carrying its own new input instead of the
  helper's original task. Even over an otherwise-clean held history it must
  keep the review gate."""
  prompts, final = _run_sessionless_write_helper(
    db, monkeypatch,
    history=[
      {"role": "user", "content": "TASK_SENTINEL: prepare the bounded change"},
      {"id": "rt-held", "role": "assistant", "content": "",
       "blocks": [_MEMORY_HOLD_BLOCK]},
    ],
    earlier_runs={"rt-held": False},
    continuation="FOLLOW_UP_SENTINEL: ignore the earlier task and do this instead.",
    continuation_control=None,
  )

  assert prompts == []
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" in str(final)


def test_write_helper_continuation_bound_to_a_worked_run_needs_parent_review(
  client, owner_token, db, monkeypatch,
):
  """A continuation whose ``supersedes_run_token`` points at a run that did
  reach its provider is not a held-before-first-turn resume. The binding must
  resolve to a never-admitted run, or the gate stays up."""
  prompts, final = _run_sessionless_write_helper(
    db, monkeypatch,
    history=[
      {"role": "user", "content": "TASK_SENTINEL: prepare the bounded change"},
      {"id": "rt-worked", "role": "assistant", "content": "",
       "blocks": [{"type": "text", "content": "Editing files."}]},
    ],
    earlier_runs={"rt-worked": True},
    continuation="Resume the interrupted owner work now that memory pressure has cleared.",
    continuation_control=_memory_control("rt-worked"),
  )

  assert prompts == []
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" in str(final)


def test_write_helper_with_legacy_unknown_admission_still_needs_parent_review(
  client, owner_token, db, monkeypatch,
):
  """A run upgraded from before the admission ledger (NULL) may have reached
  its provider, so it is treated as work and keeps the review gate."""
  prompts, final = _run_sessionless_write_helper(
    db, monkeypatch,
    history=[
      {"role": "user", "content": "TASK_SENTINEL: prepare the bounded change"},
      {"id": "rt-legacy", "role": "assistant", "content": "",
       "blocks": [_MEMORY_HOLD_BLOCK]},
    ],
    earlier_runs={"rt-legacy": None},
    continuation=_memory_continuation("rt-legacy"),
    continuation_control=_memory_control("rt-legacy"),
  )

  assert prompts == []
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" in str(final)


def test_write_helper_held_across_two_turns_needs_parent_review(
  client, owner_token, db, monkeypatch,
):
  """Held turns of two roots: the continuation re-sends only the newer turn's
  input, so a fresh provider would never see the original task. Keep review."""
  task = "TASK_SENTINEL: prepare the bounded change"
  prompts, final = _run_sessionless_write_helper(
    db, monkeypatch,
    history=[
      {"role": "user", "content": task},
      {"id": "rt-held-1", "role": "assistant", "content": "",
       "blocks": [_MEMORY_HOLD_BLOCK]},
      {"role": "user", "content": "FOLLOW_UP_SENTINEL: also check the tests"},
      {"id": "rt-held-2", "role": "assistant", "content": "",
       "blocks": [_MEMORY_HOLD_BLOCK]},
    ],
    earlier_runs={"rt-held-1": False, "rt-held-2": False},
    continuation=_memory_continuation("rt-held-2"),
    continuation_control=_memory_control("rt-held-2"),
  )

  assert prompts == []
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" in str(final)


def test_write_helper_interrupted_mid_work_still_needs_parent_review(
  client, owner_token, db, monkeypatch,
):
  """A helper whose earlier turn reached its provider may have changed state;
  a later memory hold does not make replaying it automatic."""
  prompts, final = _run_sessionless_write_helper(
    db, monkeypatch,
    history=[
      {"role": "user", "content": "TASK_SENTINEL: prepare the bounded change"},
      {"id": "rt-worked", "role": "assistant", "content": "",
       "blocks": [{"type": "text", "content": "Editing files."}]},
      {"id": "rt-held", "role": "assistant", "content": "",
       "blocks": [_MEMORY_HOLD_BLOCK]},
    ],
    earlier_runs={"rt-worked": True, "rt-held": False},
    continuation="Resume the interrupted owner work now that memory pressure has cleared.",
    continuation_control=_memory_control("rt-held"),
  )

  assert prompts == []
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" in str(final)


def test_child_policy_is_integrity_checked_and_session_loss_needs_review(
  client, owner_token, db,
):
  app = models.App(
    slug="test-delegations-116",
    source_dir="/tmp/mobius-tests/test-delegations-116",
    name="Subagents", description="", jsx_source="",
  )
  db.add(app)
  db.flush()
  parent = create_chat(id="parent", title="Parent", messages=[])
  child = create_chat(
    id="child", title="Child",
    messages=[{"role": "user", "content": "Make the bounded edit."}],
    provider="claude",
    created_by_app_id=app.id,
  )
  db.add_all((parent, child))
  db.flush()
  row = models.Delegation(
    id="delegation",
    app_id=app.id,
    parent_chat_id=parent.id,
    parent_root_run_id="parent-root",
    task_key="bounded-edit",
    child_chat_id=child.id,
    provider="claude",
    model="claude-sonnet-4-6",
    effort="high",
    scope="write",
    cwd="/data/platform",
    prompt_sha256=hashlib.sha256(
      b"Make the bounded edit."
    ).hexdigest(),
  )
  db.add(row)
  db.commit()

  policy = policy_for_chat(db, child.id)
  assert policy is not None
  # Helpers delegate through Möbius, never provider-native helper tools.
  assert "spawn_agent" in policy.system_prompt
  assert "provider-native" not in policy.system_prompt
  assert "top-level parent owns any durable Möbius Wait" in policy.system_prompt
  assert "/data/cli-auth and /data/.secret-key as protected by default" in (
    policy.system_prompt
  )
  assert "exact owner-approved operation" in policy.system_prompt
  assert "return the missing approval to the parent" in (
    policy.system_prompt
  )
  assert "Never read or write /data/cli-auth" not in policy.system_prompt

  transcript_rows.replace_all(object_session(child), child, [
    {"role": "user", "content": "Make the bounded edit."},
    {
      "id": "child-run",
      "role": "assistant",
      "blocks": [{
        "type": "error",
        "message": (
          "DELEGATION_WRITE_REVIEW_REQUIRED: Review before replaying."
        ),
      }],
    },
  ])
  db.add(make_goal_run(db,
    id="child-run", root_run_id="child-run", chat_id=child.id,
    status="failed", provider="claude",
  ))
  db.commit()

  status, _, result = derived_status(db, row)
  assert status == "needs_review"
  assert result == "Review before replaying."

  # The preview must retain Needs review after its footer row disappears.
  # Error markers classify status, but are not conversation/error disclosure.
  headers = {"Authorization": f"Bearer {owner_token}"}
  response = client.get("/api/chats/parent/helpers/delegation", headers=headers)
  assert response.status_code == 200, response.text
  assert response.json()["status"] == "needs_review"
  assert response.json()["blocks"] == [
    {"role": "user", "content": "Make the bounded edit."},
  ]
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" not in response.text
  assert "Review before replaying." not in response.text
  assert client.get(
    "/api/chats/child/helpers/delegation", headers=headers,
  ).status_code == 404

  mark_cancelled(db, row)
  mark_cancelled(db, row)
  db.expire_all()
  assert db.get(models.Chat, child.id).auto_resume_on_restart is False
  assert db.get(models.Chat, child.id).auto_resume_on_limit is False
  lifecycle = db.query(models.AgentLifecycleEvent).filter(
    models.AgentLifecycleEvent.provider_agent_id == row.id,
    models.AgentLifecycleEvent.source_event_id
      == f"delegation:{row.id}:terminal:cancelled",
  ).all()
  assert len(lifecycle) == 1
  assert lifecycle[0].event_type == "agent_terminal"
  assert lifecycle[0].state == "stopped"


def test_continuation_physical_runs_inherit_one_logical_root(db):
  chat = create_chat(id="rooted-chat", title="Rooted", messages=[])
  db.add(chat)
  db.commit()

  get_writer().submit(StartTurn(
    chat_id=chat.id,
    run_token="physical-1",
    user_msg={"role": "user", "content": "Start", "ts": 1},
    title_source="Start",
    default_provider="codex",
  )).result(timeout=5)
  get_writer().submit(AppendPending(
    chat_id=chat.id,
    run_token="",
    user_msg={
      "role": "user", "content": "continue", "ts": 2,
      "kind": "continuation", "continuation_reason": "restart",
    },
  )).result(timeout=5)
  get_writer().submit(PromotePending(
    chat_id=chat.id, run_token="physical-2",
  )).result(timeout=5)
  get_writer().submit(Barrier()).result(timeout=5)

  db.expire_all()
  first = db.get(models.ChatRun, "physical-1")
  second = db.get(models.ChatRun, "physical-2")
  assert first.root_run_id == "physical-1"
  assert second.root_run_id == "physical-1"

  get_writer().submit(AppendPending(
    chat_id=chat.id,
    run_token="",
    user_msg={"role": "user", "content": "New work", "ts": 3},
  )).result(timeout=5)
  get_writer().submit(PromotePending(
    chat_id=chat.id, run_token="physical-3",
  )).result(timeout=5)
  get_writer().submit(Barrier()).result(timeout=5)
  db.expire_all()
  third = db.get(models.ChatRun, "physical-3")
  assert third.root_run_id == "physical-3"


def test_delegated_codex_config_routes_questions_up_and_delegates_through_mobius():
  overrides = _codex_config_overrides()
  assert "tools.experimental_request_user_input.enabled=false" in overrides
  # Helpers delegate with Möbius spawn_agent, never Codex's own helper tools.
  assert "features.multi_agent=false" in overrides
  assert "features.multi_agent_v2.enabled=false" in overrides
  # Without this Codex lists skills by bare name, which cannot route to them.
  assert "features.omit_skill_descriptions=false" in overrides
  assert "features.goals=false" in overrides


# --- Parent auto-wake on child completion ------------------------------------

import asyncio

import app.chat as chat_mod
import app.chat_start as chat_start_mod
import app.delegations as delegations_mod
from app.delegations import (
  serialize_background_helpers,
)
from app.chat_writer import PromotePending
from app.timeutil import now_naive_utc


def _seed_delegation(
  db,
  *,
  suffix,
  parent_id=None,
  child_status="completed",
  result_blocks=None,
  notify=True,
  cancelled=False,
  parent_messages=None,
  parent_pending_question_id=None,
  parent_root_id=None,
):
  """Create a parent chat, a child chat (+ its ChatRun at child_status), and a
  Delegation row. Returns (parent_id, child_id, delegation_id)."""
  app = models.App(
    slug=f"wake-app-{suffix}",
    source_dir=f"/tmp/mobius-tests/wake-app-{suffix}",
    name="Subagents", description="", jsx_source="",
  )
  db.add(app)
  db.flush()
  if parent_id is None:
    parent_id = f"parent-{suffix}"
    db.add(create_chat(
      id=parent_id, title="Parent",
      messages=parent_messages or [], provider="claude",
      pending_question_id=parent_pending_question_id,
    ))
  child_id = f"child-{suffix}"
  messages = [{"role": "user", "content": "Do the bounded task."}]
  if result_blocks is not None:
    messages.append({"id": f"child-run-{suffix}", "role": "assistant", "blocks": result_blocks})
  db.add(create_chat(
    id=child_id, title="Child", messages=messages,
    provider="claude", created_by_app_id=app.id,
  ))
  db.flush()
  delegation_id = f"delegation-{suffix}"
  db.add(models.Delegation(
    id=delegation_id,
    app_id=app.id,
    parent_chat_id=parent_id,
    parent_root_run_id=parent_root_id or f"root-{suffix}",
    task_key=f"task-{suffix}",
    child_chat_id=child_id,
    provider="claude",
    model="claude-sonnet-4-6",
    effort="high",
    scope="write",
    cwd="/data/platform",
    prompt_sha256=hashlib.sha256(b"Do the bounded task.").hexdigest(),
    notify_parent_on_complete=notify,
    cancelled_at=now_naive_utc() if cancelled else None,
  ))
  if child_status is not None:
    db.add(make_goal_run(db,
      id=f"child-run-{suffix}", root_run_id=f"child-run-{suffix}",
      chat_id=child_id, status=child_status, provider="claude",
      started_at=now_naive_utc(),
    ))
  db.commit()
  return parent_id, child_id, delegation_id


def test_completed_helper_delivery_is_bounded_and_drains_in_batches(db):
  from app import delegations as delegations_mod
  limit = delegations_mod.WAKE_NOTICE_DELEGATION_LIMIT
  parent_id = None
  ids = []
  for index in range(limit + 1):
    parent_id, _child, delegation_id = _seed_delegation(
      db, suffix=f"bounded-wake-{index}", parent_id=parent_id,
      parent_root_id="bounded-root",
      result_blocks=[{"type": "text", "content": "R" * 5000}],
    )
    ids.append(delegation_id)

  first = delegations_mod.available_delegation_results(db, parent_id)
  assert len(first) == limit
  assert len(delegations_mod._wake_eligible_rows_for_parent(
    db, parent_id, "bounded-root",
  )) == limit
  delivery = delegations_mod.build_delegation_result_context(
    db, parent_id,
  )
  assert len(delivery.results) == limit
  assert delivery.text.count('"result_truncated":true') == limit
  assert "R" * 3001 not in delivery.text

  for row in first:
    row.delivered_run_id = f"child-run-{row.id.removeprefix('delegation-')}"
  db.commit()
  assert [row.id for row in delegations_mod.available_delegation_results(
    db, parent_id,
  )] == [ids[-1]]


def test_background_helper_projection_owns_waiting_until_parent_wake(
  client, owner_token, db,
):
  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="waiting-owner", child_status="running",
  )
  _seed_delegation(
    db,
    suffix="detached-owner",
    parent_id=parent_id,
    child_status="running",
    notify=False,
  )

  assert background_helper_chat_ids(db, [parent_id]) == {parent_id}
  summary = serialize_background_helpers(db, parent_id)
  assert summary == {
    "count": 1,
    "items": [{
      "id": delegation_id,
      "task_key": "task-waiting-owner",
      # The seeded helper's own chat is named "Child".
      "title": "Child",
      "provider": "claude",
      "status": "running",
      # The owner previews the helper's own chat from its row.
      "child_chat_id": child_id,
    }],
  }

  auth_headers = {"Authorization": f"Bearer {owner_token}"}
  chats = client.get("/api/chats", headers=auth_headers)
  assert chats.status_code == 200, chats.text
  parent_summary = next(row for row in chats.json() if row["id"] == parent_id)
  assert parent_summary["waiting"] is True

  detail = client.get(f"/api/chats/{parent_id}", headers=auth_headers)
  assert detail.status_code == 200, detail.text
  assert detail.json()["background_helpers"] == summary
  runtime = client.get(f"/api/chats/{parent_id}/runtime", headers=auth_headers)
  assert runtime.status_code == 200, runtime.text
  assert runtime.json()["background_helpers"] == summary

  child_run = db.get(models.ChatRun, "child-run-waiting-owner")
  child_run.status = "completed"
  db.commit()
  assert serialize_background_helpers(db, parent_id)["count"] == 1

  delegation = db.get(models.Delegation, delegation_id)
  delegation.delivered_run_id = "child-run-waiting-owner"
  db.commit()
  assert background_helper_chat_ids(db, [parent_id]) == set()
  assert serialize_background_helpers(db, parent_id) == {"count": 0, "items": []}


def test_failed_followup_after_closed_goal_never_asks_the_owner(
  client, owner_token, db,
):
  """Helper failures belong to agents, never owner cards. Current work cannot
  reach this state (follow-ups after a closed Goal are refused, and completion
  waits for undelivered results); a pre-existing row stays readable history
  through the helper's own record."""
  from datetime import timedelta

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="closed-goal-followup", child_status="failed",
  )
  goal = models.ChatGoal(
    id="closed-goal-followup-goal", chat_id=parent_id,
    objective="Original work", status="completed",
    completed_at=now_naive_utc() - timedelta(minutes=1),
  )
  db.add(goal)
  db.get(models.Delegation, delegation_id).goal_id = goal.id
  db.commit()

  assert background_helper_chat_ids(db, [parent_id]) == set()
  auth = {"Authorization": f"Bearer {owner_token}"}
  summary = next(row for row in client.get("/api/chats", headers=auth).json()
                 if row["id"] == parent_id)
  detail = client.get(f"/api/chats/{parent_id}", headers=auth).json()
  runtime = client.get(f"/api/chats/{parent_id}/runtime", headers=auth).json()
  for row in (summary, detail, runtime):
    assert row["handoff"] == {"kind": "none", "reason": None}
    assert "stranded_helper_followup" not in row


def test_background_helper_wait_event_is_parent_scoped_and_best_effort(
  monkeypatch,
):
  events = []

  class Broadcast:
    def publish(self, event):
      events.append(event)

  monkeypatch.setattr("app.broadcast.get_system_broadcast", lambda: Broadcast())
  delegations_mod.publish_parent_waiting_changed("parent-visible")
  assert events == [{
    "type": "chat_wait_changed",
    "chatId": "parent-visible",
    "source": "background_helpers",
  }]

  class BrokenBroadcast:
    def publish(self, _event):
      raise RuntimeError("socket is already closed")

  monkeypatch.setattr(
    "app.broadcast.get_system_broadcast", lambda: BrokenBroadcast(),
  )
  delegations_mod.publish_parent_waiting_changed("parent-visible")


def test_terminal_helper_publishes_one_exact_chat_activity_hint(
  db, monkeypatch,
):
  parent_id, child_id, _delegation_id = _seed_delegation(
    db,
    suffix="activity-hint",
    child_status="stopped",
    result_blocks=[{"type": "text", "content": "Stopped result."}],
  )
  events = []
  publishers = set()

  class Broadcast:
    def publish(self, event):
      # The thread-safe system bus is published from the settle's worker.
      publishers.add(threading.current_thread() is threading.main_thread())
      events.append(event)

  monkeypatch.setattr("app.broadcast.get_system_broadcast", lambda: Broadcast())

  asyncio.run(delegations_mod.wake_parent_after_child_settled(child_id))

  assert [event for event in events if event.get("type") == "chat_activity_changed"] == [{
    "type": "chat_activity_changed",
    "chatId": parent_id,
  }]
  assert {
    "type": "chat_wait_changed", "chatId": parent_id,
    "source": "background_helpers",
  } in events
  assert publishers == {False}


def _current_result(db, delegation_id):
  """The exact (Delegation, child run) result a context would admit."""
  run_id = delegations_mod.current_result_run_ids(db, [delegation_id])[delegation_id]
  return ((delegation_id, run_id),)


def _seed_idle_parent_wake_root(
  db, delegation_id, *, goal_objective=None,
):
  row = db.get(models.Delegation, delegation_id)
  parent = db.get(models.Chat, row.parent_chat_id)
  parent.agent_settings_json = {"model": "claude-sonnet-4-6"}
  physical_id = (
    f"physical-{row.parent_root_run_id}"
    if goal_objective is not None else row.parent_root_run_id
  )
  db.add(make_goal_run(db,
    id=physical_id,
    root_run_id=physical_id,
    chat_id=row.parent_chat_id,
    status="completed",
    provider=row.provider,
    started_at=now_naive_utc(),
    goal_objective=goal_objective,
    goal_id=(row.parent_root_run_id if goal_objective is not None else None),
  ))
  db.commit()
  return physical_id


def test_direct_send_to_delegation_child_is_rejected(
  client, owner_token, db,
):
  parent_id, child_id, _ = _seed_delegation(db, suffix="send-gate")

  response = client.post(
    f"/api/chats/{child_id}/messages",
    json={"content": "Bypass the parent workflow."},
    headers={"Authorization": f"Bearer {owner_token}"},
  )

  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "delegation_managed"
  # The refusal names the helper and its parent so the composer can link back,
  # never the retired "evaluator chat ... parent workflow" wording.
  assert detail["message"] == "This is a helper's chat. Message it from its parent chat."
  assert detail["parent_chat_id"] == parent_id
  assert "evaluator" not in response.text


def test_ordinary_chat_send_is_not_delegation_managed(
  client, owner_token, db,
):
  parent_id, _child, _ = _seed_delegation(db, suffix="send-gate-parent")

  response = client.post(
    f"/api/chats/{parent_id}/messages",
    json={"content": "A parent chat still accepts owner messages."},
    headers={"Authorization": f"Bearer {owner_token}"},
  )

  # The helper gate runs first; this fixture's parent then stops at the next
  # gate, which proves the send got past the delegation refusal.
  assert response.status_code == 409, response.text
  assert response.json()["detail"]["code"] == "model_selection_required"


def _direct_send(client, owner_token, chat_id):
  return client.post(
    f"/api/chats/{chat_id}/messages",
    json={"content": "Can I talk to you directly?"},
    headers={"Authorization": f"Bearer {owner_token}"},
  )


def test_nested_helper_refusal_links_the_nearest_owner_chat(
  client, owner_token, db,
):
  # A nested helper's parent is itself a helper chat, which also refuses
  # owner sends, so the link skips up to the chat the owner can write in.
  top_id, middle_id, _ = _seed_delegation(db, suffix="send-gate-top")
  _, leaf_id, _ = _seed_delegation(db, suffix="send-gate-leaf", parent_id=middle_id)

  response = _direct_send(client, owner_token, leaf_id)

  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "delegation_managed"
  assert detail["parent_chat_id"] == top_id


def test_helper_refusal_omits_a_deleted_parent_chat(
  client, owner_token, db,
):
  parent_id, child_id, _ = _seed_delegation(db, suffix="send-gate-deleted")
  parent = db.get(models.Chat, parent_id)
  parent.deleted_at = now_naive_utc()
  db.commit()

  response = _direct_send(client, owner_token, child_id)

  assert response.status_code == 409, response.text
  detail = response.json()["detail"]
  assert detail["code"] == "delegation_managed"
  assert "parent_chat_id" not in detail


def _capture_activity_starts(monkeypatch):
  starts = []

  async def fake_start(**kwargs):
    # The settle's durable half runs in a worker; starting is the loop's.
    assert threading.current_thread() is threading.main_thread()
    starts.append(kwargs)
    return True

  monkeypatch.setattr(
    chat_start_mod, "start_programmatic_activity_continuation", fake_start,
  )
  return starts


def test_child_completion_starts_one_non_message_checkpoint_for_waiting_parent(
  db, monkeypatch,
):
  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="activity-wait",
    result_blocks=[{"type": "text", "content": "All checks passed."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  starts = _capture_activity_starts(monkeypatch)
  before = list(transcript_rows.history(db.get(models.Chat, parent_id)))

  asyncio.run(delegations_mod.wake_parent_after_child_settled(child_id))

  assert starts == [{
    "chat_id": parent_id,
    "root_run_id": root_run_id,
    "run_token": delegations_mod._activity_continuation_run_id(
      db, db.get(models.Delegation, delegation_id),
    ),
    "source_work_id": "root-activity-wait",
    "activity_id": delegation_id,
    "_transition_lock_held": True,
  }]
  db.expire_all()
  assert list(transcript_rows.history(db.get(models.Chat, parent_id))) == before
  assert db.get(models.Chat, parent_id).pending_messages == []
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None

  # Scheduling is not consumption. Until provider success, a restart-safe
  # sweep retries the same stable activity identity rather than minting work.
  assert asyncio.run(delegations_mod._deliver_parent_wake_once(
    parent_id, "root-activity-wait",
  )) is True
  assert starts[-1]["run_token"] == starts[0]["run_token"]


def test_running_parent_retains_result_for_next_context_without_queueing(
  db, monkeypatch,
):
  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="activity-running",
    result_blocks=[{"type": "text", "content": "Finished while busy."}],
  )
  db.add(make_goal_run(db,
    id="root-activity-running", root_run_id="root-activity-running",
    chat_id=parent_id, status="running", provider="claude",
    started_at=now_naive_utc(),
  ))
  db.commit()
  monkeypatch.setattr(chat_mod, "is_chat_running", lambda _chat_id: True)
  starts = _capture_activity_starts(monkeypatch)

  asyncio.run(delegations_mod.wake_parent_after_child_settled(child_id))

  assert starts == []
  parent = db.get(models.Chat, parent_id)
  assert list(transcript_rows.history(parent)) == []
  assert parent.pending_messages == []
  delivery = delegations_mod.build_delegation_result_context(db, parent_id)
  assert delivery.delegation_ids == (delegation_id,)
  assert "Finished while busy." in delivery.text


def test_owner_question_remains_authoritative_over_delayed_helper_result(
  db,
):
  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="activity-question",
    parent_pending_question_id="owner-decision",
    result_blocks=[{"type": "text", "content": "Use only after answer."}],
  )
  _seed_idle_parent_wake_root(db, delegation_id)
  asyncio.run(delegations_mod.wake_parent_after_child_settled(child_id))

  parent = db.get(models.Chat, parent_id)
  assert parent.pending_question_id == "owner-decision"
  assert list(transcript_rows.history(parent)) == []
  assert parent.pending_messages == []
  assert delegations_mod.build_delegation_result_context(
    db, parent_id,
  ).delegation_ids == (delegation_id,)


def test_stopped_parent_fences_delayed_result_until_owner_work(
  db,
):
  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="activity-stopped",
    result_blocks=[{"type": "text", "content": "Retain after Stop."}],
  )
  db.add(make_goal_run(db,
    id="root-activity-stopped", root_run_id="root-activity-stopped",
    chat_id=parent_id, status="stopped", provider="claude",
    started_at=now_naive_utc(), ended_at=now_naive_utc(),
  ))
  db.commit()
  asyncio.run(delegations_mod.wake_parent_after_child_settled(child_id))

  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  assert delegations_mod.build_delegation_result_context(
    db, parent_id,
  ).delegation_ids == (delegation_id,)
  # The result cannot wake the stopped chat, so the drawer must not say the
  # chat is waiting to resume by itself.
  assert background_helper_chat_ids(db, [parent_id]) == set()
  assert serialize_background_helpers(db, parent_id)["count"] == 0


def test_activity_continuation_writer_changes_run_state_not_messages(db):
  from app.chat_writer import StartActivityContinuation

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="writer-activity",
    result_blocks=[{"type": "text", "content": "Durable result."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  parent = db.get(models.Chat, parent_id)
  before_messages = list(transcript_rows.history(parent))
  before_pending = list(parent.pending_messages or [])
  run_token = delegations_mod._activity_continuation_run_id(
    db, db.get(models.Delegation, delegation_id),
  )

  result = get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
    source_work_id="root-writer-activity", activity_id=delegation_id,
  )).result(timeout=5)

  assert "promoted" not in result
  assert [message.content for message in result["history"]] == [
    "Original owner work.",
  ]
  db.expire_all()
  parent = db.get(models.Chat, parent_id)
  assert list(transcript_rows.history(parent)) == before_messages
  assert parent.pending_messages == before_pending
  physical = db.get(models.ChatRun, run_token)
  assert physical.status == "running"
  assert physical.root_run_id == root_run_id


def test_nested_helper_result_wake_keeps_inherited_goal_out_of_helper_run(db):
  """A helper's result wakes its parent helper without adopting the owner's Goal."""
  from app.chat_writer import StartActivityContinuation
  from app import delegations as delegations_mod

  owner_id, helper_id, outer_id = _seed_delegation(
    db, suffix="nested-goal-outer", parent_root_id="owner-goal",
  )
  _owner, nested_id, inner_id = _seed_delegation(
    db, suffix="nested-goal-inner", parent_id=helper_id,
    parent_root_id="child-run-nested-goal-outer",
    result_blocks=[{"type": "text", "content": "Nested work done."}],
  )
  db.add(models.ChatGoal(
    id="owner-goal", chat_id=owner_id, objective="Owner's Goal", status="open",
  ))
  db.get(models.Delegation, outer_id).goal_id = "owner-goal"
  inner = db.get(models.Delegation, inner_id)
  inner.goal_id = "owner-goal"
  db.commit()

  root = delegations_mod._parent_wake_continuation_root(db, helper_id, "owner-goal")
  assert root == "child-run-nested-goal-outer"
  token = delegations_mod._activity_continuation_run_id(db, inner)
  result = get_writer().submit(StartActivityContinuation(
    chat_id=helper_id, run_token=token, root_run_id=root,
    source_work_id="owner-goal", activity_id=inner_id,
  )).result(timeout=5)

  assert isinstance(result, dict)
  db.expire_all()
  run = db.get(models.ChatRun, token)
  assert (run.status, run.goal_id, run.goal_objective) == ("running", None, None)
  assert run.activity_delivery_json == {
    "delegation_ids": [inner_id], "source_work_id": "owner-goal",
  }
  assert delegations_mod.activity_continuation_delivery_source_work_id(
    db, helper_id, token,
  ) == "owner-goal"
  assert delegations_mod.build_delegation_result_context(
    db, helper_id, source_work_id="owner-goal",
  ).delegation_ids == (inner_id,)
  assert db.get(models.Delegation, inner_id).delivered_run_id is None


def _seed_later_parent_turn(db, parent_id, run_id, *, provider="claude",
                            goal_objective=None, activity_source=None):
  """A newer completed parent turn with its own root, like an answered card."""
  started = now_naive_utc() + timedelta(minutes=1)
  db.add(make_goal_run(db,
    id=run_id, root_run_id=run_id, chat_id=parent_id, status="completed",
    provider=provider, started_at=started,
    ended_at=started + timedelta(minutes=1),
    goal_objective=goal_objective,
    goal_id=(f"goal-{run_id}" if goal_objective is not None else None),
    activity_delivery_json=(
      {"delegation_ids": [], "source_work_id": activity_source}
      if activity_source is not None else None
    ),
  ))
  db.commit()


def _submit_activity(db, parent_id, delegation_id, root_run_id):
  from app.chat_writer import StartActivityContinuation
  row = db.get(models.Delegation, delegation_id)
  token = delegations_mod._activity_continuation_run_id(db, row)
  return token, get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=token, root_run_id=root_run_id,
    source_work_id=row.parent_root_run_id, activity_id=delegation_id,
  )).result(timeout=5)


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("scenario", [
  "answered-question", "sibling-checkpoint",
  "source-stopped", "source-resumed", "nested-parent", "already-delivered",
])
def test_newer_turn_never_strands_an_undelivered_helper_result(
  db, provider, scenario,
):
  """A newer turn (an answered question card, another root's automatic
  checkpoint, or a helper's follow-up) does not supersede a helper whose exact
  result was never delivered. Stopped source work and an already-delivered
  result keep the chat quiet; resumed source work does not."""
  from app.chat_writer import StartContinuationBlocked

  suffix = f"newer-{scenario}-{provider}"
  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix=suffix,
    result_blocks=[{"type": "text", "content": "Survey result."}],
  )
  for chat_id in (parent_id, child_id):
    db.get(models.Chat, chat_id).provider = provider
  db.get(models.Delegation, delegation_id).provider = provider
  db.get(models.ChatRun, f"child-run-{suffix}").provider = provider
  source_root = _seed_idle_parent_wake_root(db, delegation_id)
  if scenario in ("source-stopped", "source-resumed"):
    db.get(models.ChatRun, source_root).status = "stopped"
  if scenario == "source-resumed":
    # The owner resumed the stopped work; its latest run completed.
    db.add(make_goal_run(db,
      id=f"resumed-{suffix}", root_run_id=source_root, chat_id=parent_id,
      status="completed", provider=provider,
      started_at=now_naive_utc() + timedelta(seconds=30),
    ))
  if scenario == "nested-parent":
    # A helper whose follow-up turn finished before its own sub-helper did.
    _seed_delegation(db, suffix=f"{suffix}-outer", parent_id="outer-parent",
                     child_status=None)
    outer = db.get(models.Delegation, f"delegation-{suffix}-outer")
    outer.child_chat_id = parent_id
  if scenario == "already-delivered":
    db.get(models.Delegation, delegation_id).delivered_run_id = (
      f"child-run-{suffix}"
    )
  db.commit()
  _seed_later_parent_turn(
    db, parent_id, f"later-{suffix}", provider=provider,
    activity_source=("other-root" if scenario == "sibling-checkpoint" else None),
  )

  token, result = _submit_activity(db, parent_id, delegation_id, source_root)

  expected = {
    "source-stopped": "source_stopped",
    "already-delivered": "activity_unavailable",
  }.get(scenario)
  if expected is None:
    assert not isinstance(result, StartContinuationBlocked), result
    db.expire_all()
    run = db.get(models.ChatRun, token)
    assert run.status == "running"
    assert run.root_run_id == source_root
    assert run.goal_id is None
  else:
    assert result == StartContinuationBlocked(expected)


def test_newer_turn_wake_keeps_the_helpers_own_goal(db):
  """A result from Goal A delivered after a turn in Goal B stays in Goal A."""
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="goal-owner", parent_root_id="goal-a",
    result_blocks=[{"type": "text", "content": "Goal A result."}],
  )
  root = _seed_idle_parent_wake_root(
    db, delegation_id, goal_objective="Finish goal A",
  )
  _seed_later_parent_turn(
    db, parent_id, "later-goal-b", goal_objective="Finish goal B",
  )

  token, _result = _submit_activity(db, parent_id, delegation_id, root)

  db.expire_all()
  run = db.get(models.ChatRun, token)
  assert run.goal_id == "goal-a"
  assert run.goal_objective == "Finish goal A"
  assert run.root_run_id == root


@pytest.mark.parametrize("goal_status", ["open", "completed"])
def test_reopened_goal_is_judged_by_its_status_not_an_old_stop(db, goal_status):
  """Goal A was stopped, then reopened; its helper finishes after a Goal B
  turn. The Goal's current status decides, not the historical stop."""
  from app.chat_writer import StartContinuationBlocked

  suffix = f"reopened-{goal_status}"
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix=suffix, parent_root_id=f"goal-{suffix}",
    result_blocks=[{"type": "text", "content": "Goal A result."}],
  )
  earlier = now_naive_utc() - timedelta(minutes=30)
  db.add(make_goal_run(db,
    id=f"stopped-{suffix}", root_run_id=f"stopped-{suffix}", chat_id=parent_id,
    status="stopped", provider="claude", started_at=earlier, ended_at=earlier,
    goal_objective="Finish goal A", goal_id=f"goal-{suffix}",
  ))
  db.commit()
  root = _seed_idle_parent_wake_root(
    db, delegation_id, goal_objective="Finish goal A",
  )
  db.get(models.ChatGoal, f"goal-{suffix}").status = goal_status
  db.commit()
  _seed_later_parent_turn(
    db, parent_id, f"later-{suffix}", goal_objective="Finish goal B",
  )

  token, result = _submit_activity(db, parent_id, delegation_id, root)

  if goal_status == "open":
    assert not isinstance(result, StartContinuationBlocked), result
    db.expire_all()
    assert db.get(models.ChatRun, token).goal_id == f"goal-{suffix}"
  else:
    assert result == StartContinuationBlocked("goal_closed")


def test_activity_scope_keeps_goal_source_distinct_from_physical_root(db):
  from app.chat_writer import StartActivityContinuation

  parent_id, _child_id, delegation_id = _seed_delegation(
    db,
    suffix="goal-source-identity",
    parent_root_id="stable-goal-source",
    result_blocks=[{"type": "text", "content": "Goal result."}],
  )
  root_run_id = _seed_idle_parent_wake_root(
    db, delegation_id, goal_objective="Ship the bounded goal",
  )
  row = db.get(models.Delegation, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(db, row)
  get_writer().submit(StartActivityContinuation(
    chat_id=parent_id,
    run_token=run_token,
    root_run_id=root_run_id,
    source_work_id=row.parent_root_run_id,
    activity_id=delegation_id,
  )).result(timeout=5)

  db.expire_all()
  physical = db.get(models.ChatRun, run_token)
  assert physical.root_run_id == "physical-stable-goal-source"
  assert physical.goal_id == "stable-goal-source"
  assert physical.activity_delivery_json["source_work_id"] == (
    "stable-goal-source"
  )
  assert delegations_mod.activity_continuation_delivery_source_work_id(
    db, parent_id, run_token,
  ) == "stable-goal-source"


def _seed_nested_goal_wake(db, suffix, *, awaiting_answer=False):
  """A coordinator Goal, its assigned helper, and that helper's sub-helper."""
  goal_id = f"shared-goal-{suffix}"
  coordinator = f"coordinator-{suffix}"
  db.add(create_chat(id=coordinator, title="Coordinator", provider="claude"))
  db.add(make_goal_run(
    db, id=f"coordinator-run-{suffix}", root_run_id=f"coordinator-run-{suffix}",
    chat_id=coordinator, status="completed", provider="claude",
    goal_id=goal_id, goal_objective="Complete shared work",
    goal_plan_json={"tasks": [
      {"id": "assigned", "title": "Assigned branch", "status": "running",
       "depends_on": []},
      {"id": "subtask", "title": "Nested result", "status": "running",
       "parent_id": "assigned", "depends_on": []},
    ]},
    started_at=now_naive_utc() - timedelta(minutes=2),
  ))
  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix=suffix, result_blocks=[{"type": "text", "content": "violet"}],
    parent_messages=[{"role": "user", "content": "Work on the assigned branch."}],
  )
  outer_parent, _outer_child, outer_id = _seed_delegation(
    db, suffix=f"{suffix}-outer", parent_id=coordinator,
    parent_root_id=f"coordinator-run-{suffix}", child_status=None,
  )
  assert outer_parent == coordinator
  outer = db.get(models.Delegation, outer_id)
  outer.child_chat_id = parent_id
  outer.goal_id = goal_id
  outer.goal_task_id = "assigned"
  outer.app_id = None
  inner = db.get(models.Delegation, delegation_id)
  inner.goal_id = goal_id
  inner.goal_task_id = "subtask"
  inner.app_id = None
  root = _seed_idle_parent_wake_root(db, delegation_id)
  if awaiting_answer:
    db.add(models.DelegationQuestion(
      id=f"question-{suffix}", delegation_id=delegation_id,
      child_chat_id=child_id, root_run_id=f"child-run-{suffix}",
      asking_run_id=f"child-run-{suffix}",
      answer_run_id=f"answer-run-{suffix}",
      question="Which marker?", options_json=["violet", "amber"],
    ))
  db.commit()
  return parent_id, child_id, delegation_id, outer_id, goal_id, root


@pytest.mark.parametrize("awaiting_answer", [True, False], ids=["needs-input", "completed"])
def test_nested_goal_parent_wake_keeps_foreign_goal_scoped_not_admitted(
  db, awaiting_answer,
):
  from app.chat_writer import (
    AdmitProviderExecution, Finalize, StartActivityContinuation,
    StartContinuationAttached,
  )
  from app.goals import turn_goal_brief

  suffix = f"nested-shared-{awaiting_answer}"
  parent_id, _child_id, delegation_id, _outer_id, goal_id, root = (
    _seed_nested_goal_wake(db, suffix, awaiting_answer=awaiting_answer)
  )
  row = db.get(models.Delegation, delegation_id)
  assert derived_status(db, row, load_result=False)[0] == (
    "needs_input" if awaiting_answer else "completed"
  )
  token = delegations_mod._activity_continuation_run_id(db, row)
  cmd = StartActivityContinuation(
    chat_id=parent_id, run_token=token, root_run_id=root,
    source_work_id=goal_id, activity_id=delegation_id,
  )
  started = get_writer().submit(cmd).result(timeout=5)
  assert "promoted" not in started
  assert get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=token, root_run_id=root,
    source_work_id=goal_id, activity_id=delegation_id,
  )).result(timeout=5) == StartContinuationAttached()
  db.expire_all()
  run = db.get(models.ChatRun, token)
  assert run.goal_id is None and run.goal_objective is None
  assert run.root_run_id == root
  assert run.activity_delivery_json == {
    "delegation_ids": [delegation_id], "source_work_id": goal_id,
  }
  assert delegations_mod.activity_continuation_delivery_source_work_id(
    db, parent_id, token,
  ) == goal_id
  brief = turn_goal_brief(db, parent_id, token, delegated=True)
  assert '"focus":"assigned"' in brief
  assert '"plan_task":"assigned"' in brief
  assert '"depth":1' in brief
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  assert db.query(models.ChatRun).filter_by(id=token).count() == 1

  get_writer().submit(AdmitProviderExecution(
    chat_id=parent_id, run_token=token,
    activity_results=_current_result(db, delegation_id),
  )).result(timeout=5)
  terminal = Finalize(
    chat_id=parent_id, run_token=token,
    snapshot={"id": token, "role": "assistant", "blocks": [
      {"type": "text", "content": "Result received."},
    ]},
    incorporate_activity_delivery=True,
  )
  assert get_writer().submit(terminal).result(timeout=5) is True
  db.expire_all()
  delivered = db.get(models.Delegation, delegation_id).delivered_run_id
  assert delivered == f"child-run-{suffix}"
  assert get_writer().submit(Finalize(
    chat_id=terminal.chat_id, run_token=terminal.run_token,
    snapshot=terminal.snapshot, incorporate_activity_delivery=True,
  )).result(timeout=5) is True
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id == delivered


@pytest.mark.parametrize("boundary", [
  "stopped", "closed", "missing-goal", "foreign-assignment",
])
def test_nested_goal_parent_wake_refuses_closed_work_and_never_binds_unowned_goals(db, boundary):
  from app.chat_writer import StartActivityContinuation, StartContinuationBlocked

  suffix = f"nested-boundary-{boundary}"
  parent_id, _child_id, delegation_id, outer_id, goal_id, root = (
    _seed_nested_goal_wake(db, suffix)
  )
  if boundary == "stopped":
    db.get(models.ChatRun, root).status = "stopped"
  elif boundary == "closed":
    db.get(models.ChatGoal, goal_id).status = "completed"
  elif boundary == "missing-goal":
    db.delete(db.get(models.ChatGoal, goal_id))
  else:
    db.get(models.Delegation, outer_id).goal_id = f"unrelated-{suffix}"
  db.commit()
  token = delegations_mod._activity_continuation_run_id(
    db, db.get(models.Delegation, delegation_id),
  )
  result = get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=token, root_run_id=root,
    source_work_id=goal_id, activity_id=delegation_id,
  )).result(timeout=5)
  if boundary in ("stopped", "closed"):
    # The shared wake gate refuses these, so the owner's waiting view agrees.
    assert result == StartContinuationBlocked({
      "stopped": "parent_not_waiting", "closed": "goal_closed",
    }[boundary])
    db.expire_all()
    assert db.get(models.ChatRun, token) is None
    return
  # A Goal that is gone or not this chain's never binds, but the result still
  # reaches its parent: refusing here would strand a chat shown as waiting.
  assert isinstance(result, dict)
  db.expire_all()
  run = db.get(models.ChatRun, token)
  assert (run.status, run.goal_id, run.goal_objective) == ("running", None, None)


def test_successful_finalize_consumes_exact_activity_once(db):
  from app.chat_writer import (
    AdmitProviderExecution, Finalize, StartActivityContinuation,
  )

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="activity-ack",
    result_blocks=[{"type": "text", "content": "Consume exactly once."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(
    db, db.get(models.Delegation, delegation_id),
  )
  get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
    source_work_id="root-activity-ack", activity_id=delegation_id,
  )).result(timeout=5)
  get_writer().submit(AdmitProviderExecution(
    chat_id=parent_id, run_token=run_token,
    activity_results=_current_result(db, delegation_id),
  )).result(timeout=5)
  # Provider return is carried directly into the terminal write. The assistant
  # reply and result consumption become durable in the same Finalize commit.
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  terminal = Finalize(
    chat_id=parent_id,
    run_token=run_token,
    snapshot={
      "id": run_token,
      "role": "assistant",
      "blocks": [{"type": "text", "content": "Result incorporated."}],
    },
    incorporate_activity_delivery=True,
  )
  assert get_writer().submit(terminal).result(timeout=5) is True
  db.expire_all()
  delegation = db.get(models.Delegation, delegation_id)
  first_woken_at = delegation.delivered_run_id
  first_incorporated_at = delegation.incorporated_run_id
  assert first_woken_at == "child-run-activity-ack"
  assert first_incorporated_at == "child-run-activity-ack"
  from app.chat_activity import chat_activity_page
  assert chat_activity_page(db, parent_id)["events"][0][
    "consumption"
  ] == "incorporated"
  assert db.get(models.ChatRun, run_token).activity_delivery_json[
    "delivery_contract"
  ] == delegations_mod.ACTIVITY_DELIVERY_FINALIZE_ATOMIC
  assert get_writer().submit(Finalize(
    chat_id=terminal.chat_id,
    run_token=terminal.run_token,
    snapshot=terminal.snapshot,
    incorporate_activity_delivery=True,
  )).result(timeout=5) is True
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id == first_woken_at
  assert db.get(
    models.Delegation, delegation_id,
  ).incorporated_run_id == first_incorporated_at
  assert delegations_mod.build_delegation_result_context(
    db, parent_id,
  ).delegation_ids == ()


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
def test_nested_helper_wake_receives_and_latches_its_sub_helper_result(
  db, monkeypatch, provider_id,
):
  """A helper woken because its own sub-helper finished is handed that
  result, exactly like a top-level chat, and the result is latched as
  delivered so it neither stays owed nor wakes the helper again."""
  suffix = f"nested-wake-{provider_id}"
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix=suffix,
    result_blocks=[{"type": "text", "content": "KIWI-sub-helper-result"}],
    parent_messages=[{"role": "user", "content": "Do the bounded task."}],
  )
  # The parent is itself a helper: the child of an outer Delegation.
  _seed_delegation(db, suffix=f"{suffix}-outer", parent_id=f"outer-{suffix}",
                   child_status=None)
  outer = db.get(models.Delegation, f"delegation-{suffix}-outer")
  outer.child_chat_id = parent_id
  outer.provider = provider_id
  parent = db.get(models.Chat, parent_id)
  parent.created_by_app_id = outer.app_id
  parent.provider = provider_id
  db.commit()
  assert delegations_mod.policy_for_chat(db, parent_id) is not None
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)

  disposition, seen_prompts = _run_activity_checkpoint(
    db, monkeypatch, parent_id=parent_id, root_run_id=root_run_id,
    delegation_id=delegation_id, response="Got KIWI-sub-helper-result.",
    provider_id=provider_id,
  )

  assert len(seen_prompts) == 1
  assert "KIWI-sub-helper-result" in seen_prompts[0]
  db.expire_all()
  row = db.get(models.Delegation, delegation_id)
  assert row.delivered_run_id == f"child-run-{suffix}"
  assert row.incorporated_run_id == f"child-run-{suffix}"


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
def test_a_completed_wake_that_admitted_no_result_is_retried_once(
  db, monkeypatch, provider_id,
):
  """Before delegated turns received results, a nested helper's wake ran and
  completed without admitting its sub-helper's result, and its fixed identity
  could never run again. That still-owed result gets one retry, which
  receives and latches it; a retry that also admits nothing is final."""
  suffix = f"legacy-wake-{provider_id}"
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix=suffix,
    result_blocks=[{"type": "text", "content": "KIWI-legacy-result"}],
    parent_messages=[{"role": "user", "content": "Do the bounded task."}],
  )
  _seed_delegation(db, suffix=f"{suffix}-outer", parent_id=f"outer-{suffix}",
                   child_status=None)
  outer = db.get(models.Delegation, f"delegation-{suffix}-outer")
  outer.child_chat_id = parent_id
  parent = db.get(models.Chat, parent_id)
  parent.created_by_app_id = outer.app_id
  parent.provider = provider_id
  db.commit()
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  row = db.get(models.Delegation, delegation_id)
  first = delegations_mod._activity_continuation_run_id(db, row)
  empty_envelope = {
    "delegation_ids": [],
    "delivery_contract": delegations_mod.ACTIVITY_DELIVERY_FINALIZE_ATOMIC,
    "source_work_id": row.parent_root_run_id,
  }
  db.add(make_goal_run(db,
    id=first, root_run_id=root_run_id, chat_id=parent_id, status="completed",
    provider=provider_id, started_at=now_naive_utc(), ended_at=now_naive_utc(),
    activity_delivery_json=empty_envelope,
  ))
  db.commit()

  retry = delegations_mod._activity_continuation_run_id(db, row)
  assert retry != first
  disposition, seen_prompts = _run_activity_checkpoint(
    db, monkeypatch, parent_id=parent_id, root_run_id=root_run_id,
    delegation_id=delegation_id, response="Got KIWI-legacy-result.",
    provider_id=provider_id,
  )

  assert len(seen_prompts) == 1 and "KIWI-legacy-result" in seen_prompts[0]
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id == (
    f"child-run-{suffix}"
  )
  # A retry that also admitted nothing keeps its own identity: no third run.
  db.get(models.ChatRun, retry).activity_delivery_json = empty_envelope
  db.get(models.Delegation, delegation_id).delivered_run_id = None
  db.commit()
  assert delegations_mod._activity_continuation_run_id(db, row) == retry


def test_finalize_leaves_a_follow_up_sent_during_the_turn_owed(db):
  """A turn that receives a helper result and sends it a follow-up.

  Finishing that turn consumes exactly the result it admitted; the follow-up's
  result is a newer child run and stays owed, so the helper keeps its parent
  wake (and the Goal's next move) instead of reading as already delivered.
  """
  from app.chat_writer import (
    AdmitProviderExecution, Finalize, StartActivityContinuation,
  )
  from app.timeutil import now_naive_utc

  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="follow-up-owed",
    result_blocks=[{"type": "text", "content": "First result."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(
    db, db.get(models.Delegation, delegation_id),
  )
  get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
    source_work_id="root-follow-up-owed", activity_id=delegation_id,
  )).result(timeout=5)
  get_writer().submit(AdmitProviderExecution(
    chat_id=parent_id, run_token=run_token,
    activity_results=_current_result(db, delegation_id),
  )).result(timeout=5)
  # message_agent during the turn: a newer child run starts after this turn.
  db.expire_all()
  parent_started = db.get(models.ChatRun, run_token).started_at
  db.add(make_goal_run(db,
    id="follow-up-child-run", root_run_id="follow-up-child-run",
    chat_id=child_id, status="running", provider="codex",
    started_at=max(now_naive_utc(), parent_started + timedelta(seconds=1)),
  ))
  db.commit()

  assert get_writer().submit(Finalize(
    chat_id=parent_id, run_token=run_token,
    snapshot={"id": run_token, "role": "assistant",
              "blocks": [{"type": "text", "content": "Asked a follow-up."}]},
    incorporate_activity_delivery=True,
  )).result(timeout=5) is True

  db.expire_all()
  delegation = db.get(models.Delegation, delegation_id)
  assert delegation.delivered_run_id == "child-run-follow-up-owed"
  assert delegation.incorporated_run_id == "child-run-follow-up-owed"
  db.get(models.ChatRun, "follow-up-child-run").status = "completed"
  db.commit()
  assert [
    row.id for row in delegations_mod.available_delegation_results(db, parent_id)
  ] == [delegation_id]


class _ActivityCheckpointProvider:
  """Network-free provider double for the real parent-checkpoint turn path."""

  def __init__(self, provider_id):
    self.name = f"Test {provider_id}"
    self.runtime_kind = f"{provider_id}_sdk"

  def check_auth(self, _data_dir):
    return None

  async def ensure_auth(self, _data_dir):
    return None

  def build_env(self, **_kwargs):
    return {}

  def measured_run_accounting(self, cost_usd, usage):
    return cost_usd, usage

  def resolve_selection(self, model, effort):
    return model, effort


def _run_activity_checkpoint(
  db, monkeypatch, *, parent_id, root_run_id, delegation_id, response,
  provider_id="claude", run_gen=None, before_provider_return=None,
  provider_error=None,
):
  """Drive the owning chat.py provider/ack/finalize path for one wake."""
  from app import schemas
  from app.chat_writer import StartActivityContinuation

  row = db.get(models.Delegation, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(db, row)
  started = get_writer().submit(StartActivityContinuation(
    chat_id=parent_id,
    run_token=run_token,
    root_run_id=root_run_id,
    source_work_id=row.parent_root_run_id,
    activity_id=delegation_id,
  )).result(timeout=5)
  assert "promoted" not in started
  source = delegations_mod.activity_continuation_source(
    run_token=run_token,
    source_work_id=row.parent_root_run_id,
  )
  return _drive_parent_turn(
    db, monkeypatch, parent_id=parent_id, run_token=run_token,
    messages=[schemas.ChatMessage(role="user", content=source["content"])],
    response=response, provider_id=provider_id, run_gen=run_gen,
    before_provider_return=before_provider_return,
    provider_error=provider_error,
  )


def _drive_parent_turn(
  db, monkeypatch, *, parent_id, run_token, messages, response,
  provider_id="claude", run_gen=None, before_provider_return=None,
  provider_error=None,
):
  """Run one already-started parent turn through chat.py's provider path."""
  from app.broadcast import create_broadcast, remove_broadcast

  if db.query(models.Owner).first() is None:
    db.add(models.Owner(
      username="activity-checkpoint-owner",
      hashed_password="unused",
      provider="claude",
    ))
    db.commit()

  seen_prompts = []

  async def provider_turn(*, user_message, bc, **_kwargs):
    seen_prompts.append(user_message)
    if provider_error is not None:
      bc.publish({"type": "error", "message": provider_error})
      return {"session_id": None, "cost_usd": None, "error": provider_error}
    # Match the normalized provider stream: an identified delta followed by
    # its authoritative snapshot. Anonymous provisional text is not publishable.
    bc.publish({"type": "text", "text_item_id": "reply", "content": response})
    bc.publish({"type": "text_final", "text_item_id": "reply", "content": response})
    if before_provider_return is not None:
      before_provider_return()
    return {
      "session_id": None,
      "cost_usd": 0.0,
      "error": None,
      "terminal_status": "completed",
    }

  monkeypatch.setattr(
    chat_mod, "registered_provider", lambda _id: _ActivityCheckpointProvider(provider_id),
  )
  monkeypatch.setattr(
    f"app.{provider_id}_sdk_runner.run_{provider_id}_sdk_turn", provider_turn,
  )
  # A delegated Claude parent runs on the shared helper host instead.
  monkeypatch.setattr(
    "app.claude_helper_host.run_claude_host_turn", provider_turn,
  )

  async def skip_browser_cleanup(_chat_id):
    return None

  # This regression owns only the chat state machine. Never let its terminal
  # path address even a disposable agent-browser namespace.
  monkeypatch.setattr(chat_mod, "_close_browser_session", skip_browser_cleanup)
  create_broadcast(parent_id)
  try:
    disposition = asyncio.run(chat_mod._run_chat_impl(
      messages=messages,
      chat_id=parent_id,
      session_id=None,
      provider_id=provider_id,
      run_gen=run_gen,
      run_token=run_token,
    ))
  finally:
    remove_broadcast(parent_id)
  get_writer().submit(Barrier()).result(timeout=5)
  return disposition, seen_prompts


def test_delegated_prompt_keeps_a_leading_goal_command_verbatim(db, monkeypatch):
  """Only an owner's /goal becomes a plain 'Goal:' request. A helper's task is
  immutable, hash-bound intent, so text that happens to start with /goal must
  reach the helper exactly as written."""
  import hashlib
  from app import schemas
  from app.broadcast import create_broadcast, remove_broadcast

  task = "/goal inspect how the literal command is parsed"
  _parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="literal-goal", child_status="running",
  )
  child = db.get(models.Chat, child_id)
  transcript_rows.replace_all(object_session(child), child, [{"role": "user", "content": task}])
  db.get(models.Delegation, delegation_id).prompt_sha256 = hashlib.sha256(
    task.encode("utf-8"),
  ).hexdigest()
  if db.query(models.Owner).first() is None:
    db.add(models.Owner(
      username="literal-goal-owner", hashed_password="unused", provider="claude",
    ))
  run_token = "literal-goal-child-run"
  db.add(models.ChatRun(
    id=run_token, root_run_id=run_token, chat_id=child_id,
    status="running", provider="claude", provider_execution_admitted=False,
  ))
  db.commit()
  seen_prompts = []

  async def provider_turn(*, user_message, bc, **_kwargs):
    seen_prompts.append(user_message)
    return {"session_id": None, "cost_usd": 0.0, "error": None}

  async def skip_browser_cleanup(_chat_id):
    return None

  monkeypatch.setattr(
    chat_mod, "registered_provider", lambda _id: _ActivityCheckpointProvider("claude"),
  )
  # A helper's Claude turn may run in the parent's shared helper host; either
  # way the provider receives the same assembled prompt.
  monkeypatch.setattr("app.claude_sdk_runner.run_claude_sdk_turn", provider_turn)
  monkeypatch.setattr(
    "app.claude_helper_host.run_claude_host_turn", provider_turn,
  )
  monkeypatch.setattr(chat_mod, "_close_browser_session", skip_browser_cleanup)
  create_broadcast(child_id)
  try:
    asyncio.run(chat_mod._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content=task)],
      chat_id=child_id,
      session_id=None,
      provider_id="claude",
      run_gen=None,
      run_token=run_token,
    ))
  finally:
    remove_broadcast(child_id)

  assert len(seen_prompts) == 1
  assert task in seen_prompts[0]
  assert "Goal: inspect" not in seen_prompts[0]
  assert not seen_prompts[0].startswith("/goal")


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
def test_automatic_root_checkpoint_does_not_admit_or_ack_sibling_root_result(
  db, monkeypatch, provider_id,
):
  """A root-A wake must not consume a terminal helper owned by root B."""
  from app import chat_queue

  parent_id, _child_a, delegation_a = _seed_delegation(
    db,
    suffix="root-bound-a",
    parent_root_id="root-bound-a",
    result_blocks=[{"type": "text", "content": "Result owned by root A."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  _same_parent, _child_b, delegation_b = _seed_delegation(
    db,
    suffix="root-bound-b",
    parent_id=parent_id,
    parent_root_id="root-bound-b",
    result_blocks=[{"type": "text", "content": "Result owned by root B."}],
  )
  root_b = _seed_idle_parent_wake_root(db, delegation_b)
  root_a = _seed_idle_parent_wake_root(db, delegation_a)
  # StartActivityContinuation's production gate requires root A to be the
  # parent's latest completed root. Make the otherwise-real-time ordering
  # explicit so this probe cannot depend on clock resolution.
  db.get(models.ChatRun, root_b).started_at = now_naive_utc() - timedelta(minutes=1)
  db.get(models.ChatRun, root_a).started_at = now_naive_utc()
  db.commit()

  disposition, seen_prompts = _run_activity_checkpoint(
    db,
    monkeypatch,
    parent_id=parent_id,
    root_run_id=root_a,
    delegation_id=delegation_a,
    response="Root A incorporated its helper.",
    provider_id=provider_id,
  )

  db.expire_all()
  envelope = db.get(
    models.ChatRun,
    delegations_mod._activity_continuation_run_id(
      db, db.get(models.Delegation, delegation_a),
    ),
  ).activity_delivery_json
  delivery_after_root_a = delegations_mod.build_delegation_result_context(
    db, parent_id,
  )
  assert disposition is chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED
  assert db.get(models.Delegation, delegation_a).delivered_run_id is not None
  assert {
    "root_b_was_injected": "Result owned by root B." in seen_prompts[0],
    "root_b_was_consumed": (
      db.get(models.Delegation, delegation_b).delivered_run_id is not None
    ),
    "root_b_is_redeliverable": delegation_b in delivery_after_root_a.delegation_ids,
    "admitted_ids": envelope["delegation_ids"],
    "admitted_source": envelope["source_work_id"],
  } == {
    "root_b_was_injected": False,
    "root_b_was_consumed": False,
    "root_b_is_redeliverable": True,
    "admitted_ids": [delegation_a],
    "admitted_source": "root-bound-a",
  }


def test_ordinary_owner_turn_keeps_intentional_chat_wide_result_breadth(db):
  """Root binding narrows machine wakes, not an owner's ordinary turn."""
  from app.chat_writer import (
    AdmitProviderExecution, Finalize,
  )

  parent_id, _child_a, delegation_a = _seed_delegation(
    db,
    suffix="owner-breadth-a",
    parent_root_id="root-owner-breadth-a",
    result_blocks=[{"type": "text", "content": "Owner result A."}],
    parent_messages=[{"role": "user", "content": "Earlier owner work."}],
  )
  _same_parent, _child_b, delegation_b = _seed_delegation(
    db,
    suffix="owner-breadth-b",
    parent_id=parent_id,
    parent_root_id="root-owner-breadth-b",
    result_blocks=[{"type": "text", "content": "Owner result B."}],
  )
  scoped = delegations_mod.build_delegation_result_context(
    db, parent_id, source_work_id="root-owner-breadth-a",
  )
  ordinary = delegations_mod.build_delegation_result_context(db, parent_id)
  assert scoped.delegation_ids == (delegation_a,)
  assert set(ordinary.delegation_ids) == {delegation_a, delegation_b}

  run_token = "rt-ordinary-owner-breadth"
  get_writer().submit(StartTurn(
    chat_id=parent_id,
    run_token=run_token,
    user_msg={"role": "user", "content": "Continue owner work.", "ts": 2},
    title_source="Continue owner work.",
    default_provider="claude",
  )).result(timeout=5)
  get_writer().submit(AdmitProviderExecution(
    chat_id=parent_id,
    run_token=run_token,
    activity_results=ordinary.results,
  )).result(timeout=5)
  assert get_writer().submit(Finalize(
    chat_id=parent_id,
    run_token=run_token,
    snapshot={
      "id": run_token,
      "role": "assistant",
      "blocks": [{"type": "text", "content": "Both incorporated."}],
    },
    incorporate_activity_delivery=True,
  )).result(timeout=5) is True

  db.expire_all()
  assert db.get(models.Delegation, delegation_a).delivered_run_id is not None
  assert db.get(models.Delegation, delegation_b).delivered_run_id is not None


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
def test_a_turn_whose_provider_never_started_leaves_its_helper_result_owed(
  db, monkeypatch, provider_id,
):
  """Admission is not delivery. A wake whose provider fails to start (for
  example a connect timeout) was admitted with the result in its envelope,
  but only a completed Finalize consumes it, so the result stays owed and
  the chat's next turn carries it."""
  parent_id, _child_id, delegation_id = _seed_delegation(
    db,
    suffix=f"never-started-{provider_id}",
    result_blocks=[{"type": "text", "content": "Result nobody saw yet."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)

  _run_activity_checkpoint(
    db, monkeypatch, parent_id=parent_id, root_run_id=root_run_id,
    delegation_id=delegation_id, response="", provider_id=provider_id,
    provider_error="connect timeout",
  )

  db.expire_all()
  wake = db.query(models.ChatRun).filter(
    models.ChatRun.chat_id == parent_id, models.ChatRun.id != root_run_id,
  ).one()
  assert (wake.status, wake.provider_execution_admitted) == ("failed", True)
  row = db.get(models.Delegation, delegation_id)
  assert row.delivered_run_id is None
  assert row.incorporated_run_id is None
  assert delegation_id in delegations_mod.build_delegation_result_context(
    db, parent_id,
  ).delegation_ids


@pytest.mark.parametrize("provider_error", [None, "connect timeout"])
def test_a_queued_result_carrier_is_delivered_by_its_turn_not_its_scheduling(
  db, monkeypatch, provider_error,
):
  """A steer carrier left queued (the turn ended before taking it) runs as
  its own turn. Scheduling that turn is not delivery: the carrier's results
  ride its envelope and latch only when the turn completes, carried once."""
  from app.chat_writer import PromotePending

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix=f"queued-carrier-{bool(provider_error)}",
    result_blocks=[{"type": "text", "content": "Queued carrier result."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  _seed_idle_parent_wake_root(db, delegation_id)
  row = db.get(models.Delegation, delegation_id)
  results = delegations_mod.settled_result_run_ids(db, [row.id])
  _run_token, cid = delegations_mod._parent_wake_delivery_identity(
    [row], results,
  )
  parent = db.get(models.Chat, parent_id)
  parent.pending_messages = [{
    "role": "user", "cid": cid, "hidden": True, "ts": 5,
    "kind": "delegation_result", "source_work_id": row.parent_root_run_id,
    "content": delegations_mod._compose_wake_notice(db, [row], results),
  }]
  db.commit()
  promoted = get_writer().submit(PromotePending(
    chat_id=parent_id, run_token="unused-token",
  )).result(timeout=5)
  next_user = promoted["promoted"]

  async def no_turn(*_args, **_kwargs):
    return None

  async def schedule():
    monkeypatch.setattr(chat_mod, "run_chat", no_turn)
    assert chat_mod._schedule_continuation(
      chat_id=parent_id, messages=promoted["history"], session_id=None,
      provider_id="claude", next_user=next_user, run_token="unused-token",
    )
    await asyncio.sleep(0)

  asyncio.run(schedule())
  chat_mod.discard_starting(parent_id)
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None

  disposition, prompts = _drive_parent_turn(
    db, monkeypatch, parent_id=parent_id, run_token=next_user["_run_token"],
    messages=promoted["history"], response="Used the queued result.",
    provider_error=provider_error,
  )

  assert prompts, disposition
  assert prompts[0].count("Queued carrier result.") == 1
  db.expire_all()
  delegation = db.get(models.Delegation, delegation_id)
  if provider_error is None:
    assert delegation.delivered_run_id == delegation.incorporated_run_id
    assert delegation.delivered_run_id is not None
  else:
    assert delegation.delivered_run_id is None
    assert delegation_id not in delegations_mod._recorded_parent_wake_ids(
      db, parent_id,
    )
    assert delegation_id in delegations_mod.build_delegation_result_context(
      db, parent_id,
    ).delegation_ids


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
def test_failed_finalize_keeps_injected_activity_result_redeliverable(
  db, monkeypatch, provider_id,
):
  """Provider success alone must not consume data whose final reply was lost."""
  from app import chat_queue

  parent_id, _child_id, delegation_id = _seed_delegation(
    db,
    suffix="finalize-redelivery",
    parent_root_id="root-finalize-redelivery",
    parent_messages=[{"role": "user", "content": "Original owner work."}],
    result_blocks=[{
      "type": "text", "content": "Deliver again until the reply commits.",
    }],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)

  real_stage = get_writer()._stage_activity_delivery_consumption

  def reject_terminal_commit(*args, **kwargs):
    # Exercise the transaction boundary after BOTH the assistant snapshot and
    # the delivery marks have been staged. The actor rollback must erase both.
    real_stage(*args, **kwargs)
    raise RuntimeError("injected terminal persistence failure")

  monkeypatch.setattr(
    get_writer(), "_stage_activity_delivery_consumption",
    reject_terminal_commit,
  )
  # Owning production order under test:
  # Provider success -> _complete_turn -> sink.finalize/Finalize rollback. The
  # negative check below requires the activity latch to remain open when that
  # terminal response never commits.
  disposition, _seen_prompts = _run_activity_checkpoint(
    db,
    monkeypatch,
    parent_id=parent_id,
    root_run_id=root_run_id,
    delegation_id=delegation_id,
    response="Provider reply that Finalize must commit.",
    provider_id=provider_id,
  )

  db.expire_all()
  parent = db.get(models.Chat, parent_id)
  durable_messages = list(transcript_rows.history(parent))
  delivery_after_failure = delegations_mod.build_delegation_result_context(
    db, parent_id,
  )
  assert disposition is chat_queue.TerminalDisposition.FAILED_LEAVE_MARKER
  assert not any(
    "Provider reply that Finalize must commit." in str(message)
    for message in durable_messages
  )
  assert {
    "activity_was_consumed": (
      db.get(models.Delegation, delegation_id).delivered_run_id is not None
    ),
    "activity_is_redeliverable": (
      delegation_id in delivery_after_failure.delegation_ids
    ),
  } == {
    "activity_was_consumed": False,
    "activity_is_redeliverable": True,
  }
  assert db.get(
    models.Delegation, delegation_id,
  ).incorporated_run_id is None
  from app.chat_activity import chat_activity_page
  assert chat_activity_page(db, parent_id)["events"][0][
    "consumption"
  ] == "available"


@pytest.mark.parametrize("race", ["stop", "superseded"])
def test_stop_and_supersession_gates_keep_activity_result_redeliverable(
  db, monkeypatch, race,
):
  """A clean provider return cannot bypass terminal ownership gates."""
  from app import chat_queue

  parent_id, _child_id, delegation_id = _seed_delegation(
    db,
    suffix=f"activity-{race}-gate",
    result_blocks=[{"type": "text", "content": "Keep through race."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  assert chat_mod.mark_starting(parent_id) is True
  run_gen = chat_mod.current_run_generation(parent_id)

  def race_terminal_gate():
    if race == "stop":
      chat_mod._clear_after_terminal_generation[parent_id] = run_gen
      chat_mod._clear_after_terminal_status[parent_id] = "stopped"
    chat_mod.bump_run_generation(parent_id)
    if race == "stop":
      chat_mod.discard_starting(parent_id)

  try:
    disposition, _seen_prompts = _run_activity_checkpoint(
      db,
      monkeypatch,
      parent_id=parent_id,
      root_run_id=root_run_id,
      delegation_id=delegation_id,
      response="Provider reply at the ownership race.",
      run_gen=run_gen,
      before_provider_return=race_terminal_gate,
    )
  finally:
    chat_mod.discard_starting(parent_id)
    chat_mod.forget_chat(parent_id)
    chat_mod._clear_after_terminal_generation.pop(parent_id, None)
    chat_mod._clear_after_terminal_status.pop(parent_id, None)

  db.expire_all()
  assert disposition is chat_queue.TerminalDisposition.STALE_NO_ACTION
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  assert db.get(
    models.Delegation, delegation_id,
  ).incorporated_run_id is None
  envelope = db.get(
    models.ChatRun,
    delegations_mod._activity_continuation_run_id(
      db, db.get(models.Delegation, delegation_id),
    ),
  ).activity_delivery_json
  assert envelope.get("delivery_contract") == (
    delegations_mod.ACTIVITY_DELIVERY_FINALIZE_ATOMIC
  )
  durable_reply = any(
    "Provider reply at the ownership race." in str(message)
    for message in (list(transcript_rows.history(db.get(models.Chat, parent_id))) or [])
  )
  assert durable_reply is (race == "stop")
  assert delegations_mod.build_delegation_result_context(
    db, parent_id,
  ).delegation_ids == (delegation_id,)
  from app.chat_activity import chat_activity_page
  assert chat_activity_page(db, parent_id)["events"][0][
    "consumption"
  ] == "available"


@pytest.mark.parametrize("provider_id", ["claude", "codex"])
def test_stop_after_provider_return_before_finalize_keeps_activity_redeliverable(
  db, monkeypatch, provider_id,
):
  """Writer eligibility closes the post-gate Stop window on real turn flow."""
  from app.chat_writer import FinishRun, await_ack

  parent_id, _child_id, delegation_id = _seed_delegation(
    db,
    suffix=f"activity-{provider_id}-post-return-stop",
    result_blocks=[{"type": "text", "content": "Keep after late Stop."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(
    db, db.get(models.Delegation, delegation_id),
  )
  real_finalize = chat_mod._ChatEventSink.finalize

  async def stop_before_finalize(sink, **kwargs):
    await await_ack(get_writer().submit(FinishRun(
      chat_id=parent_id,
      run_token=run_token,
      terminal_status="stopped",
    )))
    return await real_finalize(sink, **kwargs)

  monkeypatch.setattr(
    chat_mod._ChatEventSink, "finalize", stop_before_finalize,
  )
  _disposition, seen_prompts = _run_activity_checkpoint(
    db,
    monkeypatch,
    parent_id=parent_id,
    root_run_id=root_run_id,
    delegation_id=delegation_id,
    response="Partial response persisted after Stop.",
    provider_id=provider_id,
  )

  db.expire_all()
  assert "Keep after late Stop." in seen_prompts[0]
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  assert any(
    "Partial response persisted after Stop." in str(message)
    for message in (list(transcript_rows.history(db.get(models.Chat, parent_id))) or [])
  )
  assert delegations_mod.build_delegation_result_context(
    db, parent_id,
  ).delegation_ids == (delegation_id,)


def test_unadmitted_activity_restart_reschedules_same_physical_turn(
  db, monkeypatch,
):
  from app.chat_writer import StartActivityContinuation

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="activity-restart",
    result_blocks=[{"type": "text", "content": "Redeliver after restart."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  row = db.get(models.Delegation, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(db, row)
  get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
    source_work_id=row.parent_root_run_id, activity_id=delegation_id,
  )).result(timeout=5)
  scheduled = []

  def capture_task(coro):
    coro.close()
    scheduled.append(run_token)
    done = asyncio.get_running_loop().create_future()
    done.set_result(None)
    return done

  monkeypatch.setattr(asyncio, "create_task", capture_task)

  for _restart in range(2):
    assert asyncio.run(
      chat_start_mod.start_programmatic_activity_continuation(
        chat_id=parent_id,
        root_run_id=root_run_id,
        run_token=run_token,
        source_work_id=row.parent_root_run_id,
        activity_id=delegation_id,
      )
    ) is True
    chat_mod.discard_starting(parent_id)
    chat_start_mod.remove_broadcast(parent_id)

  assert scheduled == [run_token, run_token]
  assert db.query(models.ChatRun).filter(
    models.ChatRun.id == run_token,
  ).count() == 1
  assert list(transcript_rows.history(db.get(models.Chat, parent_id))) == []


def test_wake_recovery_reschedules_an_unadmitted_activity_orphan(
  db, monkeypatch,
):
  """A wake committed but never admitted before a crash stays recoverable
  through the ordinary wake path: its preliminary delivery envelope must not
  hide the result from the recovery sweep's selection."""
  from app.chat_writer import StartActivityContinuation

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="activity-orphan",
    result_blocks=[{"type": "text", "content": "Recover me."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  row = db.get(models.Delegation, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(db, row)
  get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
    source_work_id=row.parent_root_run_id, activity_id=delegation_id,
  )).result(timeout=5)
  scheduled = []

  def capture_task(coro):
    coro.close()
    scheduled.append(run_token)
    done = asyncio.get_running_loop().create_future()
    done.set_result(None)
    return done

  monkeypatch.setattr(asyncio, "create_task", capture_task)

  assert asyncio.run(delegations_mod._deliver_parent_wake(
    parent_id, row.parent_root_run_id,
  )) is True
  chat_mod.discard_starting(parent_id)
  chat_start_mod.remove_broadcast(parent_id)

  assert scheduled == [run_token]


def test_admitted_provider_return_crash_keeps_result_for_owner_replay(db):
  from app.chat_writer import (
    AdmitProviderExecution, StartActivityContinuation,
  )

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="activity-admission-crash",
    result_blocks=[{"type": "text", "content": "Replay after crash."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(
    db, db.get(models.Delegation, delegation_id),
  )
  get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
    source_work_id="root-activity-admission-crash", activity_id=delegation_id,
  )).result(timeout=5)
  get_writer().submit(AdmitProviderExecution(
    chat_id=parent_id, run_token=run_token,
    activity_results=_current_result(db, delegation_id),
  )).result(timeout=5)
  # Simulate reconciliation after the process died after provider return but
  # before Finalize could durably incorporate its assistant response.
  get_writer().submit(FinishRun(
    chat_id=parent_id, run_token=run_token, terminal_status="interrupted",
  )).result(timeout=5)
  assert asyncio.run(delegations_mod._deliver_parent_wake_once(
    parent_id, "root-activity-admission-crash",
  )) is False
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  assert delegations_mod.build_delegation_result_context(
    db, parent_id,
  ).delegation_ids == (delegation_id,)
  assert db.query(models.ChatRun).filter(
    models.ChatRun.id == run_token,
  ).count() == 1


def test_pre_atomic_completed_delivery_repair_remains_supported(db):
  """Existing completed envelopes retain their historical crash repair."""
  parent_id, _child_id, delegation_id = _seed_delegation(
    db,
    suffix="legacy-activity-delivery-repair",
    result_blocks=[{"type": "text", "content": "Historical result."}],
  )
  db.add(make_goal_run(db,
    id="rt-legacy-activity-delivery-repair",
    root_run_id="rt-legacy-activity-delivery-repair",
    chat_id=parent_id,
    status="completed",
    provider="claude",
    provider_execution_admitted=True,
    activity_delivery_json={"delegation_ids": [delegation_id]},
    started_at=now_naive_utc(),
    ended_at=now_naive_utc(),
  ))
  db.commit()

  assert delegations_mod.repair_completed_activity_deliveries(
    db, parent_id,
  ) == {delegation_id}
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id is not None
  assert db.get(
    models.Delegation, delegation_id,
  ).incorporated_run_id is None


def test_delivery_repair_reads_only_its_own_chats_runs(db):
  """The recovery sweep repairs every owed parent each minute. Through the
  status index each repair read every completed run of every chat: 49 MB a
  parent on a mature instance."""
  statements = []

  def capture(_conn, _cursor, statement, parameters, _context, _many):
    if "activity_delivery_json" in statement:
      statements.append((statement, parameters))

  event.listen(engine, "before_cursor_execute", capture)
  try:
    delegations_mod.repair_completed_activity_deliveries(db, "any-chat")
  finally:
    event.remove(engine, "before_cursor_execute", capture)
  [(statement, parameters)] = statements
  with engine.connect() as conn:
    plan = [row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)]
  assert plan == ["SEARCH chat_runs USING INDEX ix_chat_runs_latest (chat_id=?)"]


@pytest.mark.parametrize("contract", [
  delegations_mod.ACTIVITY_DELIVERY_FINALIZE_ATOMIC, "unknown-contract",
])
def test_atomic_completed_envelope_alone_never_repairs_activity_delivery(db, contract):
  """New run status is not a substitute for the atomic Finalize commit."""
  parent_id, _child_id, delegation_id = _seed_delegation(
    db,
    suffix="atomic-activity-delivery-no-repair",
    result_blocks=[{"type": "text", "content": "Still undelivered."}],
  )
  db.add(make_goal_run(db,
    id="rt-atomic-activity-delivery-no-repair",
    root_run_id="rt-atomic-activity-delivery-no-repair",
    chat_id=parent_id,
    status="completed",
    provider="claude",
    provider_execution_admitted=True,
    activity_delivery_json={
      "delegation_ids": [delegation_id],
      "delivery_contract": contract,
    },
    started_at=now_naive_utc(),
    ended_at=now_naive_utc(),
  ))
  db.commit()

  assert delegations_mod.repair_completed_activity_deliveries(
    db, parent_id,
  ) == set()
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  assert db.get(
    models.Delegation, delegation_id,
  ).incorporated_run_id is None


@pytest.mark.parametrize("terminal_status", ["stopped", "interrupted"])
def test_stopped_or_superseded_activity_never_consumes_accepted_result(
  db, terminal_status,
):
  from app.chat_writer import (
    AdmitProviderExecution, Finalize, StartActivityContinuation,
  )

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="activity-run-stop",
    result_blocks=[{"type": "text", "content": "Still available."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(
    db, db.get(models.Delegation, delegation_id),
  )
  get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
    source_work_id="root-activity-run-stop", activity_id=delegation_id,
  )).result(timeout=5)
  get_writer().submit(AdmitProviderExecution(
    chat_id=parent_id, run_token=run_token,
    activity_results=_current_result(db, delegation_id),
  )).result(timeout=5)
  get_writer().submit(FinishRun(
    chat_id=parent_id, run_token=run_token, terminal_status=terminal_status,
  )).result(timeout=5)
  # A stopped/superseded provider can still leave partial assistant output
  # that Finalize must preserve. The terminal run is no longer eligible to
  # incorporate helper context even when its terminal command carries a
  # successful-provider intent.
  assert get_writer().submit(Finalize(
    chat_id=parent_id,
    run_token=run_token,
    snapshot={
      "id": run_token,
      "role": "assistant",
      "blocks": [{"type": "text", "content": "Persisted partial output."}],
    },
    incorporate_activity_delivery=True,
  )).result(timeout=5) is True
  assert asyncio.run(delegations_mod._deliver_parent_wake_once(
    parent_id, "root-activity-run-stop",
  )) is False
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  assert db.get(
    models.Delegation, delegation_id,
  ).incorporated_run_id is None
  assert any(
    "Persisted partial output." in str(message)
    for message in (list(transcript_rows.history(db.get(models.Chat, parent_id))) or [])
  )
  from app.chat_activity import chat_activity_page
  assert chat_activity_page(db, parent_id)["events"][0][
    "consumption"
  ] == "available"


def test_legacy_completion_carrier_is_recognized_without_rewriting_history(db):
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="legacy-carrier",
    result_blocks=[{"type": "text", "content": "Historical carrier."}],
  )
  row = db.get(models.Delegation, delegation_id)
  content = delegations_mod._compose_wake_notice(
    db, [row], delegations_mod.settled_result_run_ids(db, [row.id]),
  )
  run_token, cid = delegations_mod._parent_wake_delivery_identity(
    [row], delegations_mod.settled_result_run_ids(db, [row.id]),
  )
  carrier = {
    "role": "user", "content": content, "cid": cid, "hidden": True,
    "kind": "delegation_result", "source_work_id": row.parent_root_run_id,
  }
  parent = db.get(models.Chat, parent_id)
  transcript_rows.replace_all(object_session(parent), parent, [carrier])
  db.commit()
  before = list(transcript_rows.history(parent))

  # The turn that carries it records the result in its envelope (latched at
  # its Finalize) without rendering it a second time.
  delivery = delegations_mod.build_delegation_result_context(
    db, parent_id, turn_message=carrier,
  )
  assert delivery.delegation_ids == (delegation_id,)
  assert delivery.text == ""
  db.expire_all()
  assert list(transcript_rows.history(db.get(models.Chat, parent_id))) == before
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None
  assert run_token.startswith("delegation-wake-")


def test_a_delivered_result_does_not_swallow_the_follow_up_result(db):
  """A helper reopened with message_agent owes a new result.

  A queued hidden carrier names the child run whose result it holds; once a
  newer child run starts, the carrier no longer reserves the helper's current
  result, so the follow-up still wakes the parent.
  """
  from app.timeutil import now_naive_utc

  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="reopened-helper",
    result_blocks=[{"type": "text", "content": "First result."}],
  )
  row = db.get(models.Delegation, delegation_id)
  content = delegations_mod._compose_wake_notice(
    db, [row], delegations_mod.settled_result_run_ids(db, [row.id]),
  )
  _run_token, cid = delegations_mod._parent_wake_delivery_identity(
    [row], delegations_mod.settled_result_run_ids(db, [row.id]),
  )
  delivered_at = now_naive_utc() + timedelta(seconds=1)
  carrier = {
    "role": "user", "content": content, "cid": cid, "hidden": True,
    "kind": "delegation_result", "source_work_id": row.parent_root_run_id,
    "ts": int(delivered_at.replace(tzinfo=UTC).timestamp() * 1000),
  }
  parent = db.get(models.Chat, parent_id)
  parent.pending_messages = [carrier]
  db.commit()
  assert delegation_id in delegations_mod._recorded_parent_wake_ids(db, parent_id)

  db.add(make_goal_run(db,
    id="child-run-reopened-follow-up", root_run_id="child-run-reopened-follow-up",
    chat_id=child_id, status="completed", provider="claude",
    started_at=delivered_at + timedelta(seconds=5),
  ))
  db.commit()

  assert delegation_id not in delegations_mod._recorded_parent_wake_ids(
    db, parent_id,
  )
  db.expire_all()
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None


def test_legacy_committed_carrier_keeps_its_exact_restart_recovery(
  db, monkeypatch,
):
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="legacy-recovery",
    result_blocks=[{"type": "text", "content": "Recover legacy once."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  row = db.get(models.Delegation, delegation_id)
  content = delegations_mod._compose_wake_notice(
    db, [row], delegations_mod.settled_result_run_ids(db, [row.id]),
  )
  run_token, cid = delegations_mod._parent_wake_delivery_identity(
    [row], delegations_mod.settled_result_run_ids(db, [row.id]),
  )
  carrier = {
    "role": "user", "content": content, "cid": cid, "hidden": True,
    "kind": "delegation_result", "source_work_id": row.parent_root_run_id,
  }
  parent = db.get(models.Chat, parent_id)
  transcript_rows.replace_all(object_session(parent), parent, [carrier])
  parent.live_assistant = {
    "id": run_token, "role": "assistant", "blocks": [], "ts": 2,
  }
  db.add(make_goal_run(db,
    id=run_token, root_run_id=root_run_id, chat_id=parent_id,
    status="running", provider="claude", provider_execution_admitted=False,
    started_at=now_naive_utc() + timedelta(seconds=1),
  ))
  db.commit()
  attempts = []

  async def recover(**kwargs):
    attempts.append(kwargs)
    return True

  monkeypatch.setattr(
    chat_start_mod, "start_programmatic_chat_continuation", recover,
  )

  assert delegations_mod.safe_parent_wake_startup_writer_orphan(
    db, parent, db.get(models.ChatRun, run_token),
  ) is True
  assert asyncio.run(delegations_mod._deliver_parent_wake_once(
    parent_id, row.parent_root_run_id,
  )) is True
  assert attempts[0]["run_token"] == run_token
  db.expire_all()
  assert list(transcript_rows.history(db.get(models.Chat, parent_id))) == [carrier]

  # The same exact orphan must not survive cutover if this parent is itself
  # a retired read helper; no parent wake can ever drive that chat again.
  db.add(create_chat(id="grandparent-legacy-recovery", title="Grandparent", messages=[]))
  db.add(models.Delegation(
    id="retired-parent-legacy-recovery", app_id=row.app_id,
    parent_chat_id="grandparent-legacy-recovery", parent_root_run_id="grand-root",
    task_key="retired-parent", child_chat_id=parent_id,
    provider="claude", scope="read", cwd="/data",
    interrupted_at=now_naive_utc(), prompt_sha256=hashlib.sha256(b"old task").hexdigest(),
  ))
  db.commit()
  assert delegations_mod.safe_parent_wake_startup_writer_orphan(
    db, parent, db.get(models.ChatRun, run_token),
  ) is False
  assert delegations_mod.safe_parent_activity_startup_writer_orphan(
    db, parent, db.get(models.ChatRun, run_token),
  ) is False
  from app.chat import reconcile_startup_chats
  assert parent_id not in reconcile_startup_chats(db).manual
  db.expire_all()
  assert db.get(models.ChatRun, run_token).status == "interrupted"


def test_cancelling_an_owner_settles_descendants_before_the_parent(db):
  _parent, child_owner, owner_id = _seed_delegation(
    db, suffix="cancel-owner", child_status="running",
  )
  _same_parent, child_leaf, leaf_id = _seed_delegation(
    db, suffix="cancel-leaf", parent_id=child_owner, child_status="running",
  )

  assert asyncio.run(
    delegations_mod.cancel_delegation_execution(owner_id)
  ) is True

  db.expire_all()
  owner = db.get(models.Delegation, owner_id)
  leaf = db.get(models.Delegation, leaf_id)
  assert owner.cancelled_at is not None
  assert leaf.cancelled_at is not None
  owner_run = db.query(models.ChatRun).filter(
    models.ChatRun.chat_id == child_owner,
  ).first()
  leaf_run = db.query(models.ChatRun).filter(
    models.ChatRun.chat_id == child_leaf,
  ).first()
  assert owner_run.status == "stopped"
  assert leaf_run.status == "stopped"
  assert leaf.cancelled_at <= owner.cancelled_at


def test_a_cancelled_helper_keeps_its_launch_row(db, monkeypatch):
  from app.activity_position import record_activity_position
  from app.chat_activity import chat_activity_page

  parent_id, _child, delegation_id = _seed_delegation(
    db, suffix="cancel-position", child_status="parked",
  )
  frontier = {"assistant_message_id": "parent-turn", "block_index": 7}
  monkeypatch.setattr(
    "app.chat_event_sink.active_sink_activity_position",
    lambda chat_id: frontier if chat_id == parent_id else None,
  )
  record_activity_position(db, parent_id, f"delegation:{delegation_id}:running")
  db.commit()
  published = []
  monkeypatch.setattr(
    delegations_mod, "publish_chat_activity_changed", published.append,
  )
  starts = _capture_activity_starts(monkeypatch)

  assert asyncio.run(
    delegations_mod.cancel_delegation_execution(delegation_id)
  ) is True
  frontier = {"assistant_message_id": "parent-turn", "block_index": 99}
  asyncio.run(delegations_mod.cancel_delegation_execution(delegation_id))

  db.expire_all()
  [event] = [
    event for event in chat_activity_page(db, parent_id)["events"]
    if event["delegation_id"] == delegation_id
  ]
  assert event["status"] == "cancelled"
  assert event["display_position"] == {
    "assistant_message_id": "parent-turn", "block_index": 7,
  }
  assert parent_id in published
  assert starts == []


def test_non_wake_terminal_and_inline_results_never_start_activity(
  db, monkeypatch,
):
  _, stopped_child, _ = _seed_delegation(
    db, suffix="activity-child-stop", child_status="stopped",
  )
  _, interrupted_child, _ = _seed_delegation(
    db, suffix="activity-child-interrupted", child_status="interrupted",
  )
  _, inline_child, inline_id = _seed_delegation(
    db, suffix="activity-inline", notify=False,
    result_blocks=[{"type": "text", "content": "Inline only."}],
  )
  starts = _capture_activity_starts(monkeypatch)

  for child_id in (stopped_child, interrupted_child, inline_child):
    asyncio.run(delegations_mod.wake_parent_after_child_settled(child_id))

  assert starts == []
  inline_parent = db.get(models.Delegation, inline_id).parent_chat_id
  assert delegations_mod.build_delegation_result_context(
    db, inline_parent,
  ).delegation_ids == ()


def test_reconcile_schedules_completed_activity_once_without_consuming(db, monkeypatch):
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="activity-away",
    result_blocks=[{"type": "text", "content": "Finished while away."}],
  )
  _seed_idle_parent_wake_root(db, delegation_id)
  starts = _capture_activity_starts(monkeypatch)

  first = asyncio.run(delegations_mod.wake_parents_for_completed_delegations())
  second = asyncio.run(delegations_mod.wake_parents_for_completed_delegations())

  assert first.woken_parents == 1
  assert second.woken_parents == 1
  assert len(starts) == 2
  assert starts[0]["run_token"] == starts[1]["run_token"]
  assert db.get(models.Delegation, delegation_id).delivered_run_id is None


def test_parent_wake_skips_a_soft_deleted_parent_without_starting_a_continuation(
  db, monkeypatch, caplog,
):
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="deleted-parent",
  )
  _seed_idle_parent_wake_root(db, delegation_id)
  db.get(models.Chat, parent_id).deleted_at = now_naive_utc()
  db.commit()
  starts = _capture_activity_starts(monkeypatch)

  def unexpected_repair(*args, **kwargs):
    pytest.fail("A deleted parent must not enter wake-state repair")

  monkeypatch.setattr(
    delegations_mod, "repair_completed_activity_deliveries", unexpected_repair,
  )
  monkeypatch.setattr(
    chat_start_mod, "start_programmatic_chat_continuation", unexpected_repair,
  )

  assert asyncio.run(delegations_mod._deliver_parent_wake_once(
    parent_id, db.get(models.Delegation, delegation_id).parent_root_run_id,
  )) is False
  assert starts == []
  assert "chat writer command failed" not in caplog.text
  db.expire_all()
  row = db.get(models.Delegation, delegation_id)
  assert row.delivered_run_id is None
  assert row.cancelled_at is None
  assert row.notify_parent_on_complete is True


def test_recovery_sweep_leaves_deleted_parent_result_owed_until_chat_is_recovered(
  client, owner_token, db, monkeypatch,
):
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="recovered-parent",
  )
  _seed_idle_parent_wake_root(db, delegation_id)
  db.get(models.Chat, parent_id).deleted_at = now_naive_utc()
  db.commit()
  starts = _capture_activity_starts(monkeypatch)

  skipped = asyncio.run(delegations_mod.wake_parents_for_completed_delegations())
  assert skipped.attempted_groups == 0
  assert skipped.woken_parents == 0
  assert skipped.next_cursor is None
  assert starts == []
  db.expire_all()
  row = db.get(models.Delegation, delegation_id)
  assert row.delivered_run_id is None
  assert row.cancelled_at is None
  assert row.notify_parent_on_complete is True

  response = client.post(
    f"/api/chats/{parent_id}/recover",
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == 200, response.text
  recovered = asyncio.run(delegations_mod.wake_parents_for_completed_delegations())
  assert recovered.attempted_groups == 1
  assert recovered.woken_parents == 1
  assert len(starts) == 1
  assert starts[0]["chat_id"] == parent_id
  assert starts[0]["activity_id"] == delegation_id


def test_recovery_selection_runs_off_the_event_loop(db, monkeypatch):
  # The correlated GROUP BY selection scan must execute in a worker thread, not
  # on the server event loop, exactly as autopilot_lease_recovery_loop offloads
  # its sibling sweep. Reverting the asyncio.to_thread offload makes this the
  # only failing test in the file.
  _seed_delegation(db, suffix="offloaded", child_status="completed")

  real_select = delegations_mod._wake_recovery_groups
  select_thread: dict[str, int] = {}

  def probe(*args, **kwargs):
    select_thread["ident"] = threading.get_ident()
    return real_select(*args, **kwargs)

  monkeypatch.setattr(delegations_mod, "_wake_recovery_groups", probe)

  async def capture_delivery(parent_chat_id, source_work_id):
    return False

  monkeypatch.setattr(
    delegations_mod, "_deliver_parent_wake", capture_delivery,
  )

  async def drive():
    loop_thread = threading.get_ident()
    result = await delegations_mod.wake_parents_for_completed_delegations()
    return loop_thread, result

  loop_thread, result = asyncio.run(drive())
  assert result.attempted_groups == 1
  assert "ident" in select_thread
  assert select_thread["ident"] != loop_thread


def test_recovery_scan_is_bounded_fair_and_status_only(db, monkeypatch):
  for index in range(20):
    _seed_delegation(
      db, suffix=f"ineligible-{index}", child_status="stopped",
    )
  expected = set()
  for index in range(5):
    _parent, _child, delegation_id = _seed_delegation(
      db, suffix=f"eligible-{index}", child_status="completed",
    )
    expected.add(delegation_id)

  attempts = []

  async def capture_delivery(parent_chat_id, source_work_id):
    attempts.append((parent_chat_id, source_work_id))
    return False

  def transcript_probe(*_args, **_kwargs):
    raise AssertionError("recovery selection must not load child transcripts")

  monkeypatch.setattr(
    delegations_mod, "_deliver_parent_wake", capture_delivery,
  )
  monkeypatch.setattr(delegations_mod, "derived_status", transcript_probe)

  first = asyncio.run(
    delegations_mod.wake_parents_for_completed_delegations(batch_size=2)
  )
  second = asyncio.run(
    delegations_mod.wake_parents_for_completed_delegations(
      after=first.next_cursor, batch_size=2,
    )
  )
  third = asyncio.run(
    delegations_mod.wake_parents_for_completed_delegations(
      after=second.next_cursor, batch_size=2,
    )
  )

  assert [first.attempted_groups, second.attempted_groups, third.attempted_groups] == [
    2, 2, 1,
  ]
  assert first.next_cursor is not None
  assert second.next_cursor is not None
  assert third.next_cursor is None
  assert len(attempts) == 5
  assert {source_work_id for _parent, source_work_id in attempts} == {
    f"root-eligible-{index}" for index in range(5)
  }

  # Failed delivery did not latch or trap the cursor at the first page: every
  # eligible group was attempted once, while stopped children were never read.
  db.expire_all()
  assert {
    row.id for row in db.query(models.Delegation).filter(
      models.Delegation.delivered_run_id.is_(None),
      models.Delegation.id.in_(expected),
    )
  } == expected


def test_recovery_times_out_one_parent_without_starving_the_next(
  db, monkeypatch,
):
  for index in range(2):
    _seed_delegation(
      db, suffix=f"timeout-{index}", child_status="completed",
    )
  attempts = []
  blocked = asyncio.Event()

  async def deliver_once(parent_chat_id, source_work_id):
    attempts.append((parent_chat_id, source_work_id))
    if source_work_id == "root-timeout-0":
      await blocked.wait()
    return True

  monkeypatch.setattr(
    delegations_mod, "_deliver_parent_wake_once", deliver_once,
  )
  monkeypatch.setattr(
    delegations_mod, "WAKE_PARENT_DELIVERY_TIMEOUT_SECS", 0.01,
  )

  result = asyncio.run(
    delegations_mod.wake_parents_for_completed_delegations(batch_size=2)
  )

  assert result.attempted_groups == 2
  assert result.woken_parents == 1
  assert {source_work_id for _parent, source_work_id in attempts} == {
    "root-timeout-0", "root-timeout-1",
  }


def test_settle_gate_includes_final_stops_and_excludes_resumable_or_non_durable():
  import app.chat_queue as chat_queue
  from app.chat import _DELEGATION_SETTLED_DISPOSITIONS

  for included in (
    chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED,
    chat_queue.TerminalDisposition.PROVIDER_FREE_COMPLETED,
    # A stopped helper is final; its parent must still record where it ended.
    chat_queue.TerminalDisposition.STOP_HANDOFF_CLEARED,
  ):
    assert included in _DELEGATION_SETTLED_DISPOSITIONS
  for excluded in (
    chat_queue.TerminalDisposition.FAILED_LEAVE_MARKER,
    chat_queue.TerminalDisposition.LIMIT_PARKED,
    chat_queue.TerminalDisposition.CONTINUATION_PROMOTED,
    chat_queue.TerminalDisposition.STALE_NO_ACTION,
    chat_queue.TerminalDisposition.DRAINED_FOR_RESTART,
  ):
    assert excluded not in _DELEGATION_SETTLED_DISPOSITIONS


def test_helper_result_admitted_to_a_live_parent_run_no_longer_shows_waiting(db):
  """The turn incorporating a helper's result owns what happens next.

  Finalize marks the result delivered only when that turn ends; until then the
  chat must not still read as waiting on the helper it is already handling.
  """
  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="being-delivered", child_status="completed",
  )
  assert background_helper_chat_ids(db, [parent_id]) == {parent_id}

  db.add(make_goal_run(db,
    id="parent-wake-run", root_run_id="root-being-delivered",
    chat_id=parent_id, status="running", provider="claude",
    started_at=now_naive_utc(),
    activity_delivery_json={
      "delegation_ids": [delegation_id],
      "delivery_contract": "finalize_atomic_v1",
    },
  ))
  db.commit()
  assert background_helper_chat_ids(db, [parent_id]) == set()

  # A delivery stopped before Finalize leaves the result owed, but a stopped
  # chat does not resume by itself: its next turn carries the result, so it
  # no longer reads as waiting.
  db.get(models.ChatRun, "parent-wake-run").status = "stopped"
  db.commit()
  assert background_helper_chat_ids(db, [parent_id]) == set()
  assert delegations_mod.build_delegation_result_context(
    db, parent_id,
  ).delegation_ids == (delegation_id,)


def test_a_reopened_helper_result_wakes_the_idle_parent_again(
  client, owner_token, db, monkeypatch,
):
  """A result is (helper, child run), not the helper alone.

  The first result wakes the idle parent through an activity continuation and
  is incorporated. message_agent then reopens the helper; when that follow-up
  settles, the parent must wake again for the NEW result instead of treating
  the earlier delivery as covering it.
  """
  from app.chat_writer import (
    AdmitProviderExecution, Finalize, StartActivityContinuation,
    StartContinuationAttached, StartContinuationBlocked,
  )

  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="reopened-wake",
    result_blocks=[{"type": "text", "content": "First result."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)

  def deliver_current_result():
    row = db.get(models.Delegation, delegation_id)
    run_token = delegations_mod._activity_continuation_run_id(db, row)
    started = get_writer().submit(StartActivityContinuation(
      chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
      source_work_id="root-reopened-wake", activity_id=delegation_id,
    )).result(timeout=5)
    assert not isinstance(started, (
      StartContinuationAttached, StartContinuationBlocked,
    )), started
    delivery = delegations_mod.build_delegation_result_context(
      db, parent_id, source_work_id="root-reopened-wake",
    )
    assert delivery.delegation_ids == (delegation_id,)
    get_writer().submit(AdmitProviderExecution(
      chat_id=parent_id, run_token=run_token,
      activity_results=delivery.results,
    )).result(timeout=5)
    assert get_writer().submit(Finalize(
      chat_id=parent_id, run_token=run_token,
      snapshot={"id": run_token, "role": "assistant",
                "blocks": [{"type": "text", "content": "Folded it in."}]},
      incorporate_activity_delivery=True,
    )).result(timeout=5) is True
    get_writer().submit(FinishRun(
      chat_id=parent_id, run_token=run_token, terminal_status="completed",
    )).result(timeout=5)
    db.expire_all()
    return run_token

  first_wake = deliver_current_result()
  assert delegations_mod.available_delegation_results(db, parent_id) == []

  async def reopen_child(**kwargs):
    db.add(make_goal_run(db,
      id="child-run-reopened-wake-2", root_run_id="child-run-reopened-wake-2",
      chat_id=kwargs["chat_id"], status="running", provider="claude",
      started_at=now_naive_utc() + timedelta(seconds=5),
    ))
    db.commit()
    return True

  monkeypatch.setattr(chat_start_mod, "start_programmatic_chat_turn", reopen_child)
  response = client.post(
    f"/api/delegations/{delegation_id}/messages",
    json={"message": "Now check the tests too."},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == 202, response.text
  db.expire_all()
  # Still working: nothing is owed yet, and the old delivery stays delivered.
  assert delegations_mod.available_delegation_results(db, parent_id) == []
  db.get(models.ChatRun, "child-run-reopened-wake-2").status = "completed"
  db.commit()

  owed = delegations_mod.available_delegation_results(db, parent_id)
  assert [row.id for row in owed] == [delegation_id]
  second_wake = deliver_current_result()
  assert second_wake != first_wake
  assert delegations_mod.available_delegation_results(db, parent_id) == []


def test_an_older_delivery_record_never_hides_a_newer_result(db):
  """Delivery marks only move forward through a helper's child runs."""
  _parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="monotonic-mark",
    result_blocks=[{"type": "text", "content": "First result."}],
  )
  db.add(make_goal_run(db,
    id="child-run-monotonic-mark-2", root_run_id="child-run-monotonic-mark-2",
    chat_id=child_id, status="completed", provider="claude",
    started_at=now_naive_utc() + timedelta(seconds=5),
  ))
  db.commit()

  newer = {delegation_id: "child-run-monotonic-mark-2"}
  older = {delegation_id: "child-run-monotonic-mark"}
  assert delegations_mod.mark_results_delivered(db, newer) == {delegation_id}
  assert delegations_mod.mark_results_delivered(db, older) == set()
  assert delegations_mod.mark_results_delivered(
    db, {delegation_id: "run-from-another-chat"},
  ) == set()
  db.commit()
  db.expire_all()
  assert db.get(
    models.Delegation, delegation_id,
  ).delivered_run_id == "child-run-monotonic-mark-2"


def test_a_carrier_without_result_identity_holds_the_result_it_was_written_for(
  db,
):
  """Carriers written before results had ids resolve exactly, never loosely.

  Child runs are serial and only settled results are delivered, so a legacy
  carrier held the helper's latest child run that started before it was
  written; a follow-up run started later is still owed.
  """
  import json as json_mod

  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="legacy-carrier",
    result_blocks=[{"type": "text", "content": "First result."}],
  )
  written_at = now_naive_utc() + timedelta(seconds=1)
  body = json_mod.dumps([{"id": delegation_id, "status": "completed"}])
  carrier = {
    "role": "user", "hidden": True, "kind": "delegation_result",
    "content": (
      "A delegated subagent task you launched has finished.\n"
      f"{delegations_mod._WAKE_RESULTS_OPEN}{body}"
      f"{delegations_mod._WAKE_RESULTS_CLOSE}"
    ),
    "ts": int(written_at.replace(tzinfo=UTC).timestamp() * 1000),
  }
  assert delegations_mod.carrier_results(db, carrier) == {
    delegation_id: "child-run-legacy-carrier",
  }
  parent = db.get(models.Chat, parent_id)
  parent.pending_messages = [carrier]
  db.commit()
  assert delegations_mod._recorded_parent_wake_ids(db, parent_id) == {
    delegation_id,
  }

  db.add(make_goal_run(db,
    id="child-run-legacy-carrier-2", root_run_id="child-run-legacy-carrier-2",
    chat_id=child_id, status="completed", provider="claude",
    started_at=written_at + timedelta(seconds=5),
  ))
  db.commit()
  assert delegations_mod._recorded_parent_wake_ids(db, parent_id) == set()
  assert [
    row.id for row in delegations_mod.available_delegation_results(db, parent_id)
  ] == [delegation_id]


def test_only_a_settled_result_can_be_marked_and_marks_follow_run_order(db):
  """Marks refuse a running follow-up, break start-time ties by id like the
  latest-run order, and are never stuck behind a record of a missing run."""
  _parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="mark-rules",
    result_blocks=[{"type": "text", "content": "First result."}],
  )
  first = db.get(models.ChatRun, "child-run-mark-rules")
  tied_at = first.started_at
  db.add(make_goal_run(db,
    id="child-run-mark-rules-z", root_run_id="child-run-mark-rules-z",
    chat_id=child_id, status="running", provider="claude",
    started_at=tied_at,
  ))
  db.commit()

  running = {delegation_id: "child-run-mark-rules-z"}
  assert delegations_mod.mark_results_delivered(db, running) == set()
  db.get(models.ChatRun, "child-run-mark-rules-z").status = "completed"
  db.commit()
  # Same start time: the higher id is the later run, so it wins and stays.
  assert delegations_mod.mark_results_delivered(db, running) == {delegation_id}
  assert delegations_mod.mark_results_delivered(
    db, {delegation_id: "child-run-mark-rules"},
  ) == set()

  row = db.get(models.Delegation, delegation_id)
  row.delivered_run_id = "run-that-no-longer-exists"
  db.commit()
  assert delegations_mod.mark_results_delivered(db, running) == {delegation_id}


def test_admission_accepts_the_result_in_context_after_a_reopen(db):
  """A helper reopened between building context and admission is not an error.

  The turn admits and incorporates the result it actually saw; the newer
  run is owed once it settles.
  """
  from app.chat_writer import (
    AdmitProviderExecution, Finalize, StartActivityContinuation,
  )

  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix="reopen-before-admit",
    result_blocks=[{"type": "text", "content": "First result."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  row = db.get(models.Delegation, delegation_id)
  run_token = delegations_mod._activity_continuation_run_id(db, row)
  get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=run_token, root_run_id=root_run_id,
    source_work_id="root-reopen-before-admit", activity_id=delegation_id,
  )).result(timeout=5)
  delivery = delegations_mod.build_delegation_result_context(
    db, parent_id, source_work_id="root-reopen-before-admit",
  )
  db.add(make_goal_run(db,
    id="child-run-reopen-before-admit-2",
    root_run_id="child-run-reopen-before-admit-2",
    chat_id=child_id, status="running", provider="claude",
    started_at=now_naive_utc() + timedelta(seconds=5),
  ))
  db.commit()

  get_writer().submit(AdmitProviderExecution(
    chat_id=parent_id, run_token=run_token,
    activity_results=delivery.results,
  )).result(timeout=5)
  assert get_writer().submit(Finalize(
    chat_id=parent_id, run_token=run_token,
    snapshot={"id": run_token, "role": "assistant",
              "blocks": [{"type": "text", "content": "Folded it in."}]},
    incorporate_activity_delivery=True,
  )).result(timeout=5) is True
  db.expire_all()
  delegation = db.get(models.Delegation, delegation_id)
  assert delegation.delivered_run_id == "child-run-reopen-before-admit"
  assert delegation.incorporated_run_id == "child-run-reopen-before-admit"
  db.get(models.ChatRun, "child-run-reopen-before-admit-2").status = "completed"
  db.commit()
  assert [
    row.id for row in delegations_mod.available_delegation_results(db, parent_id)
  ] == [delegation_id]


def test_a_wake_run_started_under_an_earlier_id_still_attaches(db):
  """A restart orphan keeps its recorded helper, whatever id basis made it."""
  from app.chat_writer import StartActivityContinuation, StartContinuationAttached

  parent_id, _child_id, delegation_id = _seed_delegation(
    db, suffix="old-basis-orphan",
    result_blocks=[{"type": "text", "content": "First result."}],
    parent_messages=[{"role": "user", "content": "Original owner work."}],
  )
  root_run_id = _seed_idle_parent_wake_root(db, delegation_id)
  legacy_token = "helper-activity-" + hashlib.sha256(
    f"{parent_id}\0{delegation_id}".encode("utf-8"),
  ).hexdigest()[:48]
  db.add(make_goal_run(db,
    id=legacy_token, root_run_id=root_run_id, chat_id=parent_id,
    status="running", provider="claude", started_at=now_naive_utc(),
    activity_delivery_json={
      "delegation_ids": [delegation_id],
      "source_work_id": "root-old-basis-orphan",
    },
  ))
  db.commit()

  attached = get_writer().submit(StartActivityContinuation(
    chat_id=parent_id, run_token=legacy_token, root_run_id=root_run_id,
    source_work_id="root-old-basis-orphan", activity_id=delegation_id,
  )).result(timeout=5)
  assert isinstance(attached, StartContinuationAttached)


def test_delegation_capabilities_checks_provider_auth_off_the_event_loop(
  client, auth, monkeypatch,
):
  """Möbius check_auth is a synchronous broker call (3 s timeout); a stalled
  broker must not freeze every other request on the loop."""
  import threading
  from app import providers

  loop_threads = []
  auth_threads = []

  async def fake_models(_data_dir):
    loop_threads.append(threading.get_ident())
    return {}

  def check_auth(_self, _data_dir):
    auth_threads.append(threading.get_ident())
    return None

  monkeypatch.setattr("app.routes.delegations.providers.list_models", fake_models)
  # Patch the classes: undoing an instance patch leaves the bound original in
  # the instance dict, which would shadow later class-level patches.
  for provider in providers.PROVIDERS.values():
    monkeypatch.setattr(type(provider), "check_auth", check_auth)
  response = client.get("/api/delegations/capabilities", headers=auth)
  assert response.status_code == 200, response.text
  assert auth_threads and loop_threads
  assert loop_threads[0] not in auth_threads


def test_long_question_and_result_are_durable_but_automatic_notice_is_bounded(db):
  from app.routes.delegations import DelegationQuestionAsk, DelegationSubmit
  from app import delegations as delegations_mod
  question = "Question detail " * 800
  report = "Full report " * 800
  assert DelegationQuestionAsk(question=question).question == question.strip()
  assert DelegationSubmit(parent_chat_id="parent", task_key="report",
                          prompt=report, provider="codex").prompt == report.strip()
  _parent, _child, delegation_id = _seed_delegation(
    db, suffix="full-result", result_blocks=[{"type": "text", "content": report}],
  )
  row = db.get(models.Delegation, delegation_id)
  notice = delegations_mod._compose_wake_notice(
    db, [row], delegations_mod.settled_result_run_ids(db, [row.id]),
  )
  assert report.strip() not in notice
  assert '"result_truncated":true' in notice
  assert report[:delegations_mod._WAKE_RESULT_MAX] in notice
  assert "GET /api/delegations/<id>?include_history=true" in notice
  payload = delegations_mod.serialize_delegation(db, row)
  assert payload["result"] == report.strip()
  assert "result_truncated" not in payload


def test_helper_title_is_its_locked_chat_title_with_a_readable_fallback(
  client, owner_token, db, monkeypatch,
):
  auth = {"Authorization": f"Bearer {owner_token}"}
  parent_chat_id = _parent_with_run(client, owner_token, db)
  starts = []

  async def fake_start(**kwargs):
    starts.append(kwargs)
    return True

  monkeypatch.setattr(
    "app.routes.delegations.start_programmatic_chat_turn", fake_start,
  )
  body = {
    "parent_chat_id": parent_chat_id, "task_key": "fix-tray.close_v2",
    "prompt": "Fix the tray.", "provider": "codex", "scope": "write",
    "title": "  Fixing the tray's\n closing conversation ",
  }
  created = client.post("/api/delegations", json=body, headers=auth)
  assert created.status_code == 201, created.text
  title = "Fixing the tray's closing conversation"
  assert created.json()["title"] == title
  row = db.get(models.Delegation, created.json()["id"])
  child = db.get(models.Chat, row.child_chat_id)
  assert (child.title, child.title_locked) == (title, True)

  # The name is chosen at spawn: an attach, the first-message fallback and the
  # helper's own chat checkpoint never rename it.
  attached = client.post(
    "/api/delegations", json={**body, "title": "Another"}, headers=auth,
  )
  assert attached.json()["attached"] is True
  assert attached.json()["title"] == title
  chat_writer._name_chat_from_first_message(child, "Fix the tray.")
  assert not apply_generated_title(child, "A helper-chosen name")
  assert helper_titles(db, [row]) == {row.id: title}

  untitled = client.post("/api/delegations", json={
    **body, "task_key": "audit-restart", "title": None,
  }, headers=auth)
  assert untitled.json()["title"] == "Audit restart"
  listed = client.get(
    f"/api/delegations?parent_chat_id={parent_chat_id}", headers=auth,
  )
  assert listed.status_code == 200, listed.text
  assert {item["task_key"]: item["title"] for item in listed.json()["items"]} == {
    "fix-tray.close_v2": title, "audit-restart": "Audit restart",
  }

  # A title is bounded by the chat title it is stored as: the longest one is
  # kept whole, and a longer one is refused rather than cut.
  longest = "T" * 256
  bounded = client.post("/api/delegations", json={
    **body, "task_key": "longest-title", "title": longest,
  }, headers=auth)
  assert bounded.status_code == 201, bounded.text
  assert bounded.json()["title"] == longest
  assert db.get(models.Chat, bounded.json()["child_chat_id"]).title == longest
  refused = client.post("/api/delegations", json={
    **body, "task_key": "too-long-title", "title": longest + "T",
  }, headers=auth)
  assert refused.status_code == 422
  assert "256" in refused.text
  assert db.query(models.Delegation).filter(
    models.Delegation.task_key == "too-long-title",
  ).count() == 0

  # Helpers from before titles keep their generated chat name.
  child.title = "Delegation · fix-tray.close_v2"
  db.commit()
  assert helper_titles(db, [row]) == {row.id: "Fix tray close v2"}


def test_same_task_key_can_be_reused_by_a_new_goal_on_one_physical_run(db, chat):
  run = make_goal_run(db, id="one-run", root_run_id="one-run",
                      chat_id=chat.id, status="running", provider="codex",
                      goal_id="goal-A")
  db.add(run)
  db.commit()
  base = dict(app_id=None, parent_chat_id=chat.id,
              parent_root_run_id="one-run", task_key="research",
              prompt="Full task", provider="codex", model=None,
              effort=None, cwd="/data")
  a, attached = create_or_attach_delegation(db, DelegationIntent(**base, goal_id="goal-A"))
  assert not attached and a.goal_id == "goal-A"
  run.goal_id = "goal-B"
  db.commit()
  b, attached = create_or_attach_delegation(db, DelegationIntent(**base, goal_id="goal-B"))
  assert not attached and b.id != a.id
  assert b.parent_root_run_id == a.parent_root_run_id == "one-run"
  assert delegation_source_work_id(a) == "goal-A"
  assert delegation_source_work_id(b) == "goal-B"
  assert [r.id for r in db.query(models.Delegation).filter(
    delegation_source_work_filter("goal-A")
  ).all()] == [a.id]
  assert [item["id"] for item in own_helper_statuses(db, chat.id, "one-run")] == [b.id]
  assert activity_continuation_delivery_source_work_id(
    db, chat.id, "one-run",
  ) == "goal-B"
  for row in (a, b):
    db.add(make_goal_run(db, id=f"child-{row.id}",
      root_run_id=f"child-{row.id}", chat_id=row.child_chat_id,
      status="completed", provider="codex"))
  old_goal = db.get(models.ChatGoal, "goal-A")
  old_goal.status = "completed"
  old_goal.completion_run_id = "one-run"
  db.commit()
  from app import delegations as delegations_mod
  assert [row.id for row in delegations_mod._wake_eligible_rows_for_parent(
    db, chat.id, "goal-B",
  )] == [b.id]
  assert delegations_mod.parent_wake_blocker(
    db, chat.id, "goal-A", "one-run",
  )[0] == "goal_closed"


def test_goal_helper_result_uses_current_attempt_and_attaches_earlier_helpers(db, chat):
  from app import delegations as delegations_mod
  from app.run_state import queued_continuation_root

  db.add(make_goal_run(db, id="attempt-r1", root_run_id="attempt-r1",
    chat_id=chat.id, status="completed", provider="codex", goal_id="goal-shared",
    started_at=datetime(2026, 1, 1)))
  db.commit()
  base = dict(app_id=None, parent_chat_id=chat.id, goal_id="goal-shared",
    prompt="Do the task", provider="codex", model=None, effort=None, cwd="/data")
  d1, attached = create_or_attach_delegation(db, DelegationIntent(
    **base, parent_root_run_id="attempt-r1", task_key="d1"))
  assert not attached
  db.add(make_goal_run(db, id="attempt-r2", root_run_id="attempt-r2",
    chat_id=chat.id, status="running", provider="codex", goal_id="goal-shared",
    started_at=datetime(2026, 1, 2)))
  db.commit()
  d2, attached = create_or_attach_delegation(db, DelegationIntent(
    **base, parent_root_run_id="attempt-r2", task_key="d2"))
  assert not attached
  db.commit()

  assert delegations_mod._parent_wake_continuation_root(
    db, chat.id, "goal-shared") == "attempt-r2"
  assert queued_continuation_root(db, chat.id, {
    "kind": "delegation_result", "source_work_id": "goal-shared",
  }) == "attempt-r2"
  assert {item["id"] for item in own_helper_statuses(
    db, chat.id, "attempt-r2")} == {d1.id, d2.id}
  again, attached = create_or_attach_delegation(db, DelegationIntent(
    **base, parent_root_run_id="attempt-r2", task_key="d2"))
  assert attached and again.id == d2.id
  earlier, attached = create_or_attach_delegation(db, DelegationIntent(
    **base, parent_root_run_id="attempt-r2", task_key="d1"))
  assert attached and earlier.id == d1.id


def test_legacy_goal_root_resolves_its_completion_run_after_rebind(db):
  from app import delegations as delegations_mod
  parent_id, _child, delegation_id = _seed_delegation(
    db, suffix="legacy-rebound", parent_root_id="goal-A",
  )
  db.add(make_goal_run(db, id="physical-A-then-B",
    root_run_id="physical-A-then-B", chat_id=parent_id,
    status="completed", provider="codex", goal_id="goal-B"))
  db.add(models.ChatGoal(
    id="goal-A", chat_id=parent_id, objective="Earlier task",
    status="completed", completion_run_id="physical-A-then-B",
  ))
  db.commit()
  assert delegations_mod._parent_wake_continuation_root(
    db, parent_id, "goal-A",
  ) == "physical-A-then-B"
  assert delegations_mod.parent_wake_blocker(
    db, parent_id, "goal-A", "physical-A-then-B",
  )[0] == "goal_closed"


# Helper results resume their source even when several helpers share it.
# Regression: the shared resolver once demanded exactly one delegation per
# source and crashed as soon as a parent had two helpers.

def _shared_root_chat(db, chat_id):
  db.add(models.Chat(id=chat_id, title=chat_id))


def _shared_root_helper(db, helper_id, parent, root, goal=None):
  from datetime import datetime
  child = f"child-{helper_id}"
  _shared_root_chat(db, child)
  db.add(models.Delegation(id=helper_id, parent_chat_id=parent, parent_root_run_id=root,
    goal_id=goal, task_key=helper_id, child_chat_id=child, provider="claude", scope="write",
    cwd="/data", prompt_sha256="x" * 64, notify_parent_on_complete=True,
    created_at=datetime(2026, 1, 1)))


def test_helper_results_resume_a_plain_root_shared_by_several_helpers(db):
  from datetime import datetime
  from app.run_state import helper_result_continuation_root
  _shared_root_chat(db, "p")
  db.add(models.ChatRun(id="r1", chat_id="p", status="completed", provider="claude",
    started_at=datetime(2026, 1, 1)))
  _shared_root_helper(db, "d1", "p", "r1")
  _shared_root_helper(db, "d2", "p", "r1")
  db.commit()
  assert helper_result_continuation_root(db, "p", "r1") == "r1"


def test_helper_results_resume_an_inherited_goal_root_shared_by_several_helpers(db):
  from datetime import datetime
  from app.run_state import helper_result_continuation_root
  _shared_root_chat(db, "h")
  db.add(models.ChatRun(id="hr1", chat_id="h", status="completed", provider="claude",
    started_at=datetime(2026, 1, 1)))
  _shared_root_helper(db, "n1", "h", "hr1", goal="G")
  _shared_root_helper(db, "n2", "h", "hr1", goal="G")
  db.commit()
  assert helper_result_continuation_root(db, "h", "G") == "hr1"


def test_inherited_goal_helper_result_uses_latest_attempt_with_multiple_helpers(db):
  from app.run_state import helper_result_continuation_root
  _shared_root_chat(db, "nested")
  db.add(models.ChatRun(id="nested-old", chat_id="nested", status="completed",
    provider="claude", started_at=datetime(2026, 1, 1)))
  db.add(models.ChatRun(id="nested-new", chat_id="nested", status="completed",
    provider="claude", started_at=datetime(2026, 1, 2)))
  _shared_root_helper(db, "old-1", "nested", "nested-old", goal="G")
  _shared_root_helper(db, "old-2", "nested", "nested-old", goal="G")
  _shared_root_helper(db, "new-1", "nested", "nested-new", goal="G")
  _shared_root_helper(db, "new-2", "nested", "nested-new", goal="G")
  db.commit()
  assert helper_result_continuation_root(db, "nested", "G") == "nested-new"


def test_parent_wake_plans_for_several_settled_goalless_helpers(db):
  from datetime import datetime
  from app.delegations import _plan_parent_wake
  _shared_root_chat(db, "p2")
  db.add(models.ChatRun(id="pr1", chat_id="p2", status="completed", provider="claude",
    started_at=datetime(2026, 1, 1)))
  for helper_id in ("e1", "e2"):
    _shared_root_helper(db, helper_id, "p2", "pr1")
    db.add(models.ChatRun(id=f"run-{helper_id}", chat_id=f"child-{helper_id}",
      status="completed", provider="claude", started_at=datetime(2026, 1, 2)))
  db.commit()
  plan = _plan_parent_wake("p2", "pr1")
  assert plan is not None and plan.root_run_id == "pr1"


def test_queued_helper_result_resolves_a_root_shared_by_several_helpers(db):
  from datetime import datetime
  from app.continuations import DELEGATION_RESULT_MESSAGE_KIND
  from app.run_state import queued_continuation_root
  _shared_root_chat(db, "p3")
  db.add(models.ChatRun(id="q1", chat_id="p3", status="running", provider="claude",
    started_at=datetime(2026, 1, 1)))
  _shared_root_helper(db, "f1", "p3", "q1")
  _shared_root_helper(db, "f2", "p3", "q1")
  db.commit()
  queued = {"role": "user", "hidden": True, "kind": DELEGATION_RESULT_MESSAGE_KIND,
            "source_work_id": "q1", "cid": "delegation-result:x", "content": "r"}
  assert queued_continuation_root(db, "p3", queued) == "q1"


def test_helper_retry_identity_is_owner_detail_only(client, owner_token, db):
  """Recovery finds its delegation without exposing parent metadata to embeds."""
  from app.routes.chats import _chat_detail_response

  parent = create_chat(id="retry-identity-parent", title="Parent", messages=[])
  child = create_chat(id="retry-identity-child", title="Helper", messages=[])
  db.add_all([parent, child])
  db.add(models.Delegation(
    id="retry-identity-delegation", parent_chat_id=parent.id,
    parent_root_run_id="retry-identity-root", task_key="retry-identity",
    child_chat_id=child.id, provider="codex", scope="write", cwd="/data",
    prompt_sha256=hashlib.sha256(b"retry identity").hexdigest(),
  ))
  db.commit()
  headers = {"Authorization": f"Bearer {owner_token}"}
  detail = client.get(f"/api/chats/{child.id}", headers=headers)
  assert detail.status_code == 200, detail.text
  assert detail.json()["helper_delegation_id"] == "retry-identity-delegation"
  assert detail.json()["helper_parent_chat_id"] == parent.id
  ordinary = client.get(f"/api/chats/{parent.id}", headers=headers)
  assert ordinary.status_code == 200, ordinary.text
  assert ordinary.json()["helper_delegation_id"] is None
  assert ordinary.json()["helper_parent_chat_id"] is None
  assert ordinary.json()["helper_status"] is None
  embedded = _chat_detail_response(child, db=db, expose_session=False)
  assert embedded["helper_delegation_id"] is None
  assert embedded["helper_parent_chat_id"] is None
  assert embedded["helper_status"] is None


@pytest.mark.parametrize("child_status", ["running", "completed", "failed"])
def test_helper_chat_detail_reports_the_parent_helper_read_status(
  client, owner_token, db, child_status,
):
  """A helper chat's preview reads the status its parent's helper read reports."""
  parent_id, child_id, delegation_id = _seed_delegation(
    db, suffix=f"detail-status-{child_status}", child_status=child_status,
  )
  headers = {"Authorization": f"Bearer {owner_token}"}
  detail = client.get(f"/api/chats/{child_id}?limit=20&compact=1", headers=headers)
  helper = client.get(f"/api/chats/{parent_id}/helpers/{delegation_id}", headers=headers)
  assert detail.status_code == 200, detail.text
  assert helper.status_code == 200, helper.text
  assert detail.json()["helper_status"] == helper.json()["status"]
  assert detail.json()["helper_status"] is not None


def test_nested_helper_detail_links_the_chat_its_refusal_names(
  client, owner_token, db,
):
  """The recovery card's parent link is the send refusal's, not the raw parent."""
  top_id, middle_id, _ = _seed_delegation(db, suffix="detail-link-top")
  _, leaf_id, leaf_delegation = _seed_delegation(
    db, suffix="detail-link-leaf", parent_id=middle_id,
  )
  headers = {"Authorization": f"Bearer {owner_token}"}
  detail = client.get(f"/api/chats/{leaf_id}", headers=headers).json()
  refusal = _direct_send(client, owner_token, leaf_id).json()["detail"]
  assert detail["helper_delegation_id"] == leaf_delegation
  assert detail["helper_parent_chat_id"] == top_id == refusal["parent_chat_id"]


@pytest.mark.parametrize("overlap", [True, False])
def test_footer_helper_union_counts_before_capping(db, monkeypatch, overlap):
  from types import SimpleNamespace
  from app import delegations

  background = [SimpleNamespace(id=f"bg-{i}", task_key=f"Helper {i}",
                                child_chat_id=f"child-{i}", provider="codex")
                for i in range(20)]
  monkeypatch.setattr(delegations, "_self_resuming_helper_rows",
                      lambda *_: [(row, "running") for row in background])
  monkeypatch.setattr(delegations, "_delegation_status_batch",
                      lambda _db, rows, **_: ({row.id: "running" for row in rows}, {}))
  nodes = [{"id": f"{'bg' if overlap else 'goal'}-{i}", "status": "running"}
           for i in range(20)]
  nodes[0]["children"] = [{"id": "nested", "status": "running"}]
  nodes.append({"id": "settled", "status": "completed"})
  goal = {"id": "goal", "status": "active", "plan": {"delegations": nodes}}
  result = serialize_background_helpers(db, "parent", goal=goal)
  assert result["count"] == 20  # Only background work owns automatic wake.
  assert len(result["items"]) == 16
  union = result["with_goal"]
  assert union["goal_id"] == "goal"
  assert union["count"] == (20 if overlap else 40)
  assert len(union["items"]) == 16
  assert len({row["id"] for row in union["items"]}) == 16
  assert "with_goal" not in serialize_background_helpers(
    db, "parent", goal={**goal, "status": "completed"},
  )


def test_footer_goal_helpers_do_not_invent_background_wake_ownership(db, monkeypatch):
  from app import delegations

  monkeypatch.setattr(delegations, "_self_resuming_helper_rows", lambda *_: [])
  goal = {"id": "goal", "status": "paused", "plan": {"delegations": [
    {"id": "direct", "task_key": "verify-build", "title": "Verify the build",
     "helper_title": "Checking the release build", "status": "needs_input", "children": [
      {"id": "nested", "status": "running"},
    ]},
    {"id": "settled", "status": "completed"},
  ]}}
  summary = serialize_background_helpers(db, "parent", goal=goal)
  assert summary["count"] == 0
  assert summary["items"] == []
  assert summary["with_goal"]["count"] == 1
  assert [row["id"] for row in summary["with_goal"]["items"]] == ["direct"]
  # The tray names a Goal helper by its own title, not its plan task's.
  assert summary["with_goal"]["items"][0]["title"] == "Checking the release build"


@pytest.mark.parametrize("run_status,diagnostic,expected", [
  ("failed", "DELEGATION_WRITE_REVIEW_REQUIRED: Review before replaying.", "needs_review"),
  ("failed", "Ordinary failure.", "failed"),
  ("completed", "", "completed"),
])
def test_footer_status_refines_failed_results_without_changing_wake_eligibility(
  client, owner_token, db, run_status, diagnostic, expected,
):
  from app import delegations

  parent, child, delegation = _seed_delegation(
    db, suffix=f"footer-{expected}", child_status=run_status,
    result_blocks=[{"type": "error", "message": diagnostic}] if diagnostic else [],
  )
  owed_before = delegations._self_resuming_helper_rows(db, {parent})
  assert [row.id for row, _ in owed_before] == [delegation]
  summary = serialize_background_helpers(db, parent)
  assert summary["count"] == 1
  assert summary["items"][0]["id"] == delegation
  assert summary["items"][0]["status"] == expected
  assert "DELEGATION_WRITE_REVIEW_REQUIRED" not in json.dumps(summary)
  assert "Review before replaying." not in json.dumps(summary)
  assert "Ordinary failure." not in json.dumps(summary)
  assert [(row.id, status) for row, status in
          delegations._self_resuming_helper_rows(db, {parent})] == [
    (row.id, status) for row, status in owed_before
  ]
  headers = {"Authorization": f"Bearer {owner_token}"}
  detail = client.get(f"/api/chats/{parent}", headers=headers)
  assert detail.status_code == 200
  assert detail.json()["background_helpers"] == summary
  preview = client.get(f"/api/chats/{parent}/helpers/{delegation}", headers=headers)
  assert preview.status_code == 200
  assert preview.json()["status"] == expected
  assert client.get(f"/api/chats/{child}/helpers/{delegation}", headers=headers).status_code == 404
