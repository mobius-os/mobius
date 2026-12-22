"""An approved repair push survives a target branch that only advanced.

The repair is re-proved on the base it was validated on; the live target
must still contain that base. A rewritten target branch still refuses it.
"""
from app import contribution_review_repairs as repairs
from app import contribution_review_runs as reviews
from tests.test_chat_approved_review_actions import (  # noqa: F401
  answer, apply, ask, proposed, push_intent, refused,
)
from tests.test_contribution_review_runs import setup  # noqa: F401

NEWER = "c" * 40


def test_an_approved_push_proceeds_when_the_target_only_advanced(proposed, monkeypatch):
  db, row, principal, attempt, pushes = proposed
  validated_on = []
  real_validate = repairs.validate_repair
  monkeypatch.setattr(repairs, "validate_repair",
                      lambda *a, **kw: validated_on.append(kw.get("base_sha")) or real_validate(*a, **kw))
  monkeypatch.setattr(reviews, "base_head", lambda *a: NEWER)
  monkeypatch.setattr(reviews, "assert_approved_base_ancestry", lambda *a: None)
  monkeypatch.setattr(repairs, "target_contains", lambda _gh, _cwd, _repo, ancestor, tip: True)
  intent = push_intent(row, attempt)
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  result = apply(db, principal, approval_id, intent)
  assert pushes == [1] and result["repair"]["state"] == "pushed"
  # Re-proved on the proposal's own base, not refused for the newer tip.
  assert validated_on and set(validated_on) == {attempt["base_sha"]}


def test_an_approved_push_is_refused_when_the_target_was_rewritten(proposed, monkeypatch):
  db, row, principal, attempt, pushes = proposed
  monkeypatch.setattr(reviews, "base_head", lambda *a: NEWER)
  monkeypatch.setattr(reviews, "assert_approved_base_ancestry", lambda *a: None)
  monkeypatch.setattr(repairs, "target_contains", lambda *a: False)
  intent = push_intent(row, attempt)
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  assert refused(apply, db, principal, approval_id, intent) == 409
  assert pushes == []
