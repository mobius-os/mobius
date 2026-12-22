"""Public review admission, dispatch, and its immutable evidence receipt."""
import asyncio
import json
import logging
import subprocess
import uuid
from fastapi import HTTPException
from app import chat_queue, settled, models, contribution_review_runs as reviews
from app.decision_cards import fence_owner
from app.contribution_errors import ContributionSubmitError
from app import contribution_review_public as public
from app.github_connection import _github_connection_transaction

log = logging.getLogger(__name__)


def arm_public_review(db, row, item_key, target, outcome, marker, authorize):
  """Fence one exact public review per owner/PR/head across app and core grants."""
  fence_owner(db, row.owner_id)
  try:
    authorize()  # Refreshes the owning grant after the database writer fence.
  except Exception:
    db.rollback()
    raise
  current = (row.outcomes_json or {}).get(item_key, {})
  try:
    already_armed = public.require_same_evidence(current, outcome)
  except HTTPException:
    db.rollback()
    raise
  if already_armed:
    db.rollback()
    return current
  if current.get("state") == "all_clear" and public.evidence(current) != public.evidence(outcome):
    db.rollback()
    raise HTTPException(409, "Retry the public review with its recorded evidence unchanged.")
  holder = db.query(models.ContributionReviewRun.id, models.ContributionReviewRun.chat_id).filter(
    models.ContributionReviewRun.owner_id == row.owner_id,
    models.ContributionReviewRun.outcomes_json[item_key]["head_sha"].as_string() == target["head_sha"],
    models.ContributionReviewRun.outcomes_json[item_key]["public_review"]["state"].as_string().in_(
      ("posting", "posted", "unknown")),
  ).first()
  if holder:
    db.rollback()
    raise HTTPException(409, f"Public review for this head is held by run {holder.id} in chat {holder.chat_id}. "
      "Open that run and observe its receipt; do not post another review.")
  reviews.save_outcome(db, row, item_key, {**outcome,
    "public_review": {"state": "posting", "marker": marker}})
  return None


def _assert_public_target(gh, cwd, target):
  _, pull = reviews.current_pull(gh, cwd, target)
  if pull.get("state") != "open" or pull.get("merged"):
    raise HTTPException(409, "The selected pull request is no longer open.")
  # COMMENT evidence remains historical when this branch advances; only its
  # name and the selected PR head must still match, not today's base SHA.


async def _public_target_refusal(gh, cwd, target):
  """Read failures before the mutation prove non-dispatch, never uncertainty."""
  try:
    await asyncio.to_thread(_assert_public_target, gh, cwd, target)  # unsettled: read-only (exact PR head/branch proof)
  except HTTPException as exc:
    return f"Public review head/branch preflight refused: {exc.detail} No review was posted."
  except (ContributionSubmitError, subprocess.SubprocessError, OSError, json.JSONDecodeError):
    return "The selected PR head/branch could not be confirmed. No review was posted."
  return None


async def post_public_review(db, row, item_key, target, outcome, principal, cwd, *, gh, authorize):
  """Freeze evidence before dispatch; only certified non-dispatch permits retry."""
  # The published judgment stays frozen even when later merge gates rewrite
  # this item's state or summary.
  outcome = {**outcome, "frozen_evidence": public.evidence(outcome)}
  # Format before reserving: a known local rejection is not an uncertain send.
  marker = f"<!-- mobius-review:{uuid.uuid4().hex} -->"
  body = public.review_comment_body(outcome, marker=marker)
  async with _github_connection_transaction():
    actor = await asyncio.to_thread(reviews.read, gh, cwd, "user")  # unsettled: read-only (GitHub actor lookup)
    authorize()
    if str(actor.get("id") or "") != row.github_actor_id:
      return {**outcome, "public_review": {"state": "not_dispatched",
        "summary": "The connected GitHub account changed; no review was posted."}}
    async with chat_queue.get_transition_lock(f"review-admission:{row.id}"):
      # The route's proof predates connection/admission waits and actor lookup.
      refusal = await _public_target_refusal(gh, cwd, target)
      if refusal:
        return {**outcome, "public_review": {"state": "not_dispatched", "marker": marker, "summary": refusal}}
      existing = arm_public_review(db, row, item_key, target, outcome, marker, authorize)
      if existing is not None:
        return existing
      # Reservation can itself wait for the DB writer. Re-prove before dispatch;
      # save_effect_outcome settles only this marker, never another attempt.
      try:
        refusal = await _public_target_refusal(gh, cwd, target)
      except BaseException:
        # Still before the only public write, so this attempt certainly sent
        # nothing; its own reservation must not stay held as if it might have.
        try:
          _persist_public_result(db, row, item_key, marker,
            public.DispatchResult.not_dispatched("The request ended before anything was posted."))
        except Exception:  # The reservation stays held; the original exit still wins.
          log.exception("Could not settle a public review that ended before dispatch")
        raise
      if refusal:
        return {**outcome, "public_review": {"state": "not_dispatched", "marker": marker, "summary": refusal}}
    # There is no await between the final authority check and settled dispatch.
    try:
      authorize()
    except HTTPException as exc:
      return {**outcome, "public_review": {"state": "not_dispatched", "marker": marker, "summary": str(exc.detail)}}
    # A caller cancelled during the post still records what GitHub answered.
    result = await settled.settle(
      asyncio.to_thread(public.post_review, gh, cwd, target, body),
      what="Public review dispatch",
      abandoned=lambda task: _persist_public_result(db, row, item_key, marker, task.result()))
    return {**outcome, "public_review": _receipt(marker, result)}


def _receipt(marker, result):
  receipt = {"marker": marker, "state": {"confirmed": "posted", "unknown": "unknown",
                       "not_dispatched": "not_dispatched"}[result.state]}
  if result.receipt:
    receipt.update(result.receipt)
  if result.reason:
    receipt["summary"] = result.reason
  return receipt


def _persist_public_result(db, row, item_key, marker, result):
  """Settle only this attempt's own unresolved receipt, on the refreshed item.

  Callers save the receipt this module returns; this is for a caller that
  was cancelled and so returns nothing.
  """
  def apply(current):
    saved = current.get("public_review") or {}
    if saved.get("marker") != marker or saved.get("state") not in {"posting", "unknown"}:
      return None
    # The answer replaces the receipt whole: an observer may have saved a
    # "not confirmed" summary meanwhile, which a confirmed answer must not keep.
    return {**current, "public_review": _receipt(marker, result)}
  reviews.save_effect_outcome(db, row, item_key, apply)

