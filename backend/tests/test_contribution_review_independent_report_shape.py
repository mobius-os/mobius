"""A reviewer child's first /independent-reviews POST should succeed or say exactly why not."""
import asyncio
import hashlib
import json
import re

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.chat_writer import create_chat
from app import contribution_review_runs as domain, models
from app.deps import Principal
from app.routes import contribution_reviews as routes
from tests.test_contribution_review_runs import setup, ITEM, BASE  # noqa: F401 (fixture)
from tests.test_contribution_review_workflows import register_reviewer, takeover

SIX = ["correctness", "maintainability", "simplicity", "tests", "security_privacy", "technical_debt"]


def reviewer(setup, monkeypatch, *, prompt=None, step_base=None):
  db, row, principal = takeover(setup, monkeypatch)
  target = row.targets_json[0]
  child_chat = create_chat(id="independent-child", title="Independent")
  db.add(child_chat)
  db.add(models.ChatRun(id="child-review-run", chat_id=child_chat.id, status="running"))
  brief = prompt(row, target) if prompt else domain.independent_brief(row, target)
  child = models.Delegation(id="independent", parent_chat_id=row.chat_id, parent_root_run_id=principal.run_id,
    task_key="independent-review", child_chat_id=child_chat.id, provider="codex", model="gpt-5", effort="xhigh",
    scope="write", cwd="/tmp", prompt_sha256=hashlib.sha256(brief.encode()).hexdigest())
  db.add(child)
  db.commit()
  register_reviewer(db, row, child, {**target, "base_sha": step_base or target["base_sha"]})
  agent = Principal(owner=principal.owner, app_id=None, chat_id=child_chat.id,
                    run_id="child-review-run", delegation_id=child.id)
  return db, row, agent


def submit(db, row, agent, **fields):
  body = routes.IndependentReviewOutcome(**{**ITEM, "state": "all_clear", "summary": "Full diff clear",
    "scope": SIX, "tests": "pytest focused: 4 passed", "tests_passed": True, "reviewed_base_sha": BASE, **fields})
  with pytest.raises(HTTPException) as refused:
    asyncio.run(routes.independent_review(1, row.id, body, db, agent))
  return refused.value


def test_reviewer_brief_shows_the_literal_body_and_curl_style_mapi(setup, monkeypatch):
  _, row, _ = takeover(setup, monkeypatch)
  target = row.targets_json[0]
  brief = domain.independent_brief(row, target)
  body = json.loads(re.search(r"^\{\n.*?^\}$", brief, re.S | re.M).group(0))
  assert set(body) <= set(routes.IndependentReviewOutcome.model_fields)
  assert body["scope"] == SIX and isinstance(body["tests"], str)
  assert (body["repo"], body["number"], body["head_sha"], body["reviewed_base_sha"]) == (
    target["repo"], target["number"], target["head_sha"], target["base_sha"])
  assert ("mapi -X POST -H 'Content-Type: application/json' --data-binary @review.json "
          f"{domain.run_endpoint(row)}/independent-reviews") in brief
  assert "not `mapi POST <path>`" in brief
  filled = routes.IndependentReviewOutcome(**{**body, "state": "all_clear", "tests_passed": True})
  assert routes.independent_unknown_keys(filled, target) == [] and routes.independent_all_clear_gaps(filled) == []


def test_reviewer_admitted_with_the_earlier_brief_can_still_report(setup, monkeypatch):
  """Changing the brief must not strand a reviewer whose prompt hash predates it."""
  legacy = lambda row, target: domain._independent_brief(row, target, domain._legacy_report_instructions(row, target))
  db, row, agent = reviewer(setup, monkeypatch, prompt=legacy)
  assert "all six scope values, tests and tests_passed boolean" in legacy(row, row.targets_json[0])
  routes._assert_independent_reviewer(row, db.get(models.Delegation, agent.delegation_id), row.targets_json[0])


def test_a_reviewer_holding_any_other_prompt_is_still_refused(setup, monkeypatch):
  db, row, agent = reviewer(setup, monkeypatch, prompt=lambda row, target: "an invented prompt")
  with pytest.raises(HTTPException) as refused:
    routes._assert_independent_reviewer(row, db.get(models.Delegation, agent.delegation_id), row.targets_json[0])
  assert refused.value.status_code == 409


@pytest.mark.parametrize("extra,named", [
  ({"scopes": {name: True for name in SIX}}, "scopes"),
  ({"correctness": True}, "correctness"),
])
def test_unknown_keys_are_named_instead_of_silently_dropped(setup, monkeypatch, extra, named):
  db, row, agent = reviewer(setup, monkeypatch)
  refused = submit(db, row, agent, **extra)
  assert refused.status_code == 422
  assert f"Unknown keys ['{named}']" in refused.detail and json.dumps(SIX) in refused.detail
  # It names the brief's keys, not the parent-only fields reviewers must not send.
  assert "publish" not in refused.detail and "independent_receipt_id" not in refused.detail


def test_echoing_the_exact_target_fields_is_not_an_unknown_key(setup, monkeypatch):
  """Existing reviewers copy base_ref/base_sha (and other target fields) from their brief."""
  db, row, agent = reviewer(setup, monkeypatch)
  target = row.targets_json[0]
  body = routes.IndependentReviewOutcome(**{**ITEM, "state": "all_clear", "summary": "s", "scope": SIX,
    "tests": "t", "tests_passed": True, "reviewed_base_sha": BASE, "title": target["title"]})
  assert routes.independent_unknown_keys(body, target) == []


@pytest.mark.parametrize("field", ["base_sha", "base_ref"])
def test_an_echoed_target_field_with_another_value_is_refused(setup, monkeypatch, field):
  """An echo is valid only when it says what the target says; otherwise it would pass unread."""
  db, row, agent = reviewer(setup, monkeypatch)
  refused = submit(db, row, agent, **{field: "e" * 40})
  assert refused.status_code == 422 and f"Unknown keys ['{field}']" in refused.detail
  assert routes.independent_unknown_keys(routes.IndependentReviewOutcome(**{**ITEM, "state": "needs_you",
    "summary": "s", field: row.targets_json[0][field]}), row.targets_json[0]) == []


@pytest.mark.parametrize("scope,says", [
  ({name: True for name in SIX}, "scope must be a flat list"),
  ("correctness", "scope must be a flat list"),
  (["correctness", "security"], "unknown names ['security']"),
])
def test_scope_must_be_a_flat_list_of_the_six_names(scope, says):
  with pytest.raises(ValidationError) as refused:
    routes.IndependentReviewOutcome(**ITEM, state="needs_you", summary="x", scope=scope)
  assert says in str(refused.value) and json.dumps(SIX) in str(refused.value)


def test_parent_outcome_body_keeps_ignoring_extra_keys():
  """Only the reviewer route became strict; the parent /outcomes contract is unchanged."""
  assert routes.ReviewOutcome(**ITEM, state="needs_you", summary="x", scopes=["x"]).scope == []


@pytest.mark.parametrize("fields,says", [
  ({"scope": []}, f"scope is empty; an all_clear lists all six areas: {json.dumps(SIX)}"),
  ({"scope": SIX[:5]}, "scope is missing ['technical_debt']"),
  ({"tests_passed": None}, "tests_passed must be the JSON boolean true"),
  ({"tests": "  "}, "tests must be one non-empty string"),
])
def test_all_clear_refusal_names_what_is_missing(setup, monkeypatch, fields, says):
  db, row, agent = reviewer(setup, monkeypatch)
  refused = submit(db, row, agent, **fields)
  assert refused.status_code == 422 and says in refused.detail


def test_wrong_base_names_the_base_to_send(setup, monkeypatch):
  db, row, agent = reviewer(setup, monkeypatch)
  refused = submit(db, row, agent, reviewed_base_sha="e" * 40)
  assert refused.status_code == 409 and f"send reviewed_base_sha {BASE}" in refused.detail


def test_reviewer_overtaken_by_a_base_advance_is_told_the_next_step(setup, monkeypatch):
  db, row, agent = reviewer(setup, monkeypatch, step_base="d" * 40)
  refused = submit(db, row, agent)
  assert refused.status_code == 403
  assert "moved to" in refused.detail and "calls /reviewers" in refused.detail
