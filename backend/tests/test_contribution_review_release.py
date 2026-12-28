"""A review run its own chat can no longer continue can be released by that chat, and holds the PR no more.

After a provider or model switch, the run's frozen model no longer matches
its chat: outcomes are refused and Stop from the chat itself would end the
caller's own turn. Release saves the run-level revocation without stopping
the chat, records nothing and authorizes nothing.
"""
import asyncio
import uuid

import pytest
from fastapi import HTTPException

from app import contribution_pr_machine as machine, contribution_review_runs as domain, models
from app.deps import Principal
from app.routes import contribution_reviews as routes
from tests.test_contribution_review_admission import owner, refusal, start  # noqa: F401  (fixture)
from tests.test_contribution_review_runs import ITEM, report, setup  # noqa: F401  (fixture)


FROZEN = {"provider": "gemini", "model": "gemini-3-pro", "reasoning_effort": "high"}


def release(db, principal, run_id="batch"):
  return asyncio.run(routes.release_review(1, run_id, db, principal))


def switched(db, row):
  """The run was frozen with a model its chat no longer uses."""
  row.options_json = {**(row.options_json or {}), **FROZEN}
  db.commit()


def test_the_busy_refusal_names_the_run_and_chat_that_hold_the_pr(owner):  # noqa: F811
  db, _fixture_run, principal, _ = owner
  status, detail = refusal(db, principal)
  assert status == 409 and detail.startswith(machine.JOB_BUSY)
  assert "Review run batch in chat review-chat holds it" in detail


def test_the_machine_still_shows_its_plain_words():
  facts = {"job": {"state": "running", "run_id": "r", "chat_id": "c"}}
  assert machine.job_busy(facts["job"]).startswith(machine.JOB_BUSY)
  assert machine.job_busy({"state": "running"}) == machine.JOB_BUSY
  assert machine.job_busy({"state": "running", "chat_id": "c"}) == f"{machine.JOB_BUSY} Chat c holds it."


def test_the_owning_chat_releases_its_frozen_run_and_the_pr_is_free_again(owner, setup):  # noqa: F811
  db, row, owner_principal, _ = owner
  _db, _row, agent = setup
  switched(db, row)
  with pytest.raises(HTTPException) as refused:
    report(setup)
  assert refused.value.status_code == 409 and "release" in refused.value.detail
  card = models.OwnerInputRequest(id=str(uuid.uuid4()), chat_id=row.chat_id, key="keep-me", revision=1,
                                  spec_json={"prompt": "Still open?"}, blocks_json={}, status="open")
  db.add(card)
  db.commit()
  before = dict(row.outcomes_json or {})

  result = release(db, agent)

  assert result["released"] is True
  db.refresh(row)
  db.refresh(card)
  # Nothing about the PR was recorded: no verdict, no all-clear, no merge.
  assert {k: v for k, v in row.outcomes_json.items() if k != routes.REVIEW_STOP_KEY} == before
  assert row.outcomes_json[routes.REVIEW_STOP_KEY]["released_by_owning_chat"] is True
  # The chat, its turn and its cards are left as they were.
  assert db.get(models.ChatRun, "physical-run").status == "running"
  assert card.status == "open"
  assert start(db, owner_principal)["run"]["id"] != row.id


def test_a_released_run_admits_no_new_outcome(owner, setup):  # noqa: F811
  db, row, _owner_principal, _ = owner
  _db, _row, agent = setup
  release(db, agent)
  with pytest.raises(HTTPException) as refused:
    report(setup)
  assert refused.value.status_code == 409
  assert domain.key(ITEM) not in (row.outcomes_json or {}) or \
    row.outcomes_json[domain.key(ITEM)].get("state") != "all_clear"


@pytest.mark.parametrize("who", ["another_chat", "helper", "finished_turn"])
def test_only_the_owning_chats_live_turn_may_release(setup, who):  # noqa: F811
  db, row, agent = setup
  if who == "another_chat":
    principal = Principal(owner=agent.owner, app_id=None, chat_id="other-chat", run_id="physical-run")
  elif who == "helper":
    principal = Principal(owner=agent.owner, app_id=None, chat_id=row.chat_id, run_id="physical-run",
                          delegation_id="d1")
  else:
    db.get(models.ChatRun, "physical-run").status = "completed"
    db.commit()
    principal = agent
  with pytest.raises(HTTPException) as refused:
    release(db, principal)
  assert refused.value.status_code in (403, 409)
  db.refresh(row)
  assert routes.REVIEW_STOP_KEY not in (row.outcomes_json or {})


def test_an_app_is_never_told_which_conversation_outside_it_holds_the_pr(owner):  # noqa: F811
  db, row, _owner_principal, _ = owner
  repo, number = ITEM["repo"], ITEM["number"]
  inside = routes._pr_job(db, row.owner_id, repo, number, app_id=row.app_id)
  assert inside["chat_id"] == row.chat_id
  outside = routes._pr_job(db, row.owner_id, repo, number, app_id=(row.app_id or 0) + 1)
  assert outside["state"] == inside["state"] and "chat_id" not in outside
  assert machine.job_busy(outside) == machine.JOB_BUSY


def test_a_turn_that_ends_while_release_waits_for_the_lock_releases_nothing(setup):  # noqa: F811
  db, row, agent = setup

  async def scenario():
    async with routes.chat_queue.get_transition_lock("review-admission:batch"):
      waiting = asyncio.create_task(routes.release_review(1, "batch", db, agent))
      await asyncio.sleep(0)
      db.get(models.ChatRun, "physical-run").status = "completed"
      db.commit()
    return await waiting

  with pytest.raises(HTTPException) as refused:
    asyncio.run(scenario())
  assert refused.value.status_code == 409
  db.refresh(row)
  assert routes.REVIEW_STOP_KEY not in (row.outcomes_json or {})
