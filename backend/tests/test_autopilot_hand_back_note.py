"""The note an autopilot round hands back: shown whole, announced briefly, cleared by either answer."""
import json

from app import contribution_autopilot as autopilot
from app import models
from app.routes import github as publication
from tests.test_contribution_direct_merge import desk  # noqa: F401  (fixture)
from tests.test_contribution_follow import (
  _agent_headers,
  _claim,
  _grant,
  _record_path,
  _row,
  _sent_record,
  _toggle,
  _write,
)

LONG_FIRST_SENTENCE = "The only failing check is a transient CI flake that never ran a single test " * 5 + "at all."


def _hand_back(desk, db, message):
  record = _sent_record()
  _write(desk.app_id, record)
  if autopilot.get_row(db, desk.app_id, "rec1") is None:
    _grant(db, desk.app_id, record)
  return desk.client.post(
    f"/api/github/contributions/{desk.app_id}/rec1/escalate",
    json={"run_id": _claim(db, desk.app_id), "message": message}, headers=_agent_headers(db),
  )


def _ledger(desk):
  return json.loads(_record_path(desk.app_id).read_text())


def test_a_note_at_the_limit_is_kept_whole(desk, db):
  note = "x" * publication.ESCALATE_NOTE_MAX
  assert _hand_back(desk, db, note).status_code == 200
  assert _ledger(desk)["attention"]["message"] == note


def test_a_note_over_the_limit_is_refused_and_the_round_keeps_its_claim(desk, db):
  response = _hand_back(desk, db, "x" * (publication.ESCALATE_NOTE_MAX + 1))
  assert response.status_code == 422
  assert "message" in json.dumps(response.json()["detail"])
  assert _row(db, desk.app_id).state == "responding"
  assert "attention" not in _ledger(desk) and db.query(models.Notification).count() == 0


def test_the_push_carries_the_first_sentence_and_the_page_carries_the_rest(desk, db):
  note = "The failing check is a CI flake. It never ran a test.\n\nRe-run it."
  assert _hand_back(desk, db, note).status_code == 200
  assert db.query(models.Notification).one().body.endswith("— The failing check is a CI flake.")
  assert _ledger(desk)["attention"]["message"] == note


def test_a_first_sentence_that_would_not_fit_a_push_is_shortened(desk, db):
  assert _hand_back(desk, db, LONG_FIRST_SENTENCE).status_code == 200
  body = db.query(models.Notification).one().body
  assert body.endswith("…") and len(body.split("— ", 1)[1]) <= 140


def test_a_note_with_no_sentence_end_is_announced_whole(desk, db):
  assert _hand_back(desk, db, "Needs a person").status_code == 200
  assert db.query(models.Notification).one().body.endswith("— Needs a person")


def test_pausing_answers_the_hand_back_as_resuming_does(desk, db):
  assert _hand_back(desk, db, "Needs a person").status_code == 200
  record = _ledger(desk)
  record["waiting_attention"] = [{"type": "merge_conflict", "key": "merge_conflict:x"}]
  _record_path(desk.app_id).write_text(json.dumps(record))

  assert _toggle(desk, {"enabled": False}).status_code == 200

  after = _ledger(desk)
  assert after["attention"] is None and after["needs_attention"] is False
  assert after["waiting_attention"][0]["type"] == "merge_conflict"
  assert after["autopilot"]["enabled"] is False
