"""Owner-selected PR review runs; exact public merge is a separate DB grant."""
import asyncio
import hashlib
import json
import re
import subprocess
import logging
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from datetime import datetime
from functools import cache, partial
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import Text, and_, cast, null, or_
from sqlalchemy.orm import Session, load_only, object_session

from app import chat_queue, chat_writer, contribution_review_runs as reviews, models, owner_grants, owner_input_requests, providers, transcript_rows, settled
from app import owner_typed_messages, pull_set_approval
from app.owner_typed_messages import OwnerMessageCitation
from app.timeutil import now_naive_utc
from app import contribution_review_list as list_view
from app import contribution_review_lifecycle as review_lifecycle
from app import contribution_review_queries as queries
from app import contribution_review_settle as review_settle
from app import contribution_review_presets as presets
from app import contribution_review_held as held
from app import contribution_review_post_findings as post_findings
from app import contribution_review_public as public
from app import contribution_review_repair_actions as repair_actions
from app.contribution_review_public_actions import post_public_review
from app.contribution_review_public import EVIDENCE_MAX_CHARS
from app.contribution_errors import ContributionSubmitError
from app import contribution_direct_merge as direct_merge
from app import contribution_pr_facts as pr_facts
from app import contribution_pr_machine as pr_machine
from app import contribution_pull_status as pull_status
from app import contribution_review_merge_actions as merge_actions
from app import contribution_review_verdicts as verdicts
from app.chat_handoffs import chat_handoff as _chat_handoff
from app.chat_start import start_programmatic_chat_turn
from app.chat_visibility import coerce_agent_settings
from app.config import get_settings
from app.contribution_autopilot import resolve_round_choice
from app.contribution_review_effects import DispatchResult, WriteWatch
from app.database import get_db
from app.deps import (Principal, acts_for_guest, get_agent_run_principal, get_principal, is_owner_input_principal,
                      is_owner_typed_principal, reject_cross_site, require_account_owner,
                      require_account_owner_control, require_nondelegated_owner_or_app_control)
from app.github_contributions import _validate_submit_app
from app.github_contribution_git import _gh
from app.github_connection import _github_connection_transaction

router = APIRouter(tags=["contribution-reviews"])
_log = logging.getLogger(__name__)
APP_PREFIX = "/api/github/contributions"
SCOPE = set(reviews.REVIEW_SCOPE)
# request_review_now: Contribute's Request review button. Retire the key once the Store's minimum Möbius includes
# the release that added it, because the app then no longer needs to ask whether this platform has the route.
# owner_confirm: the shell can confirm an action for an app (window.mobius.ownerGrant). The older owner_grant
# key is deliberately never advertised: released Contribute reads it as proof of the owner's tap and turns Post on.
# publish_confirm: send, Ready, update and Assign need the owner's sheet (actions publish and assign_review);
# an app token without one is refused owner_grant_required. Apps may also list it in their manifest's requires.
REVIEW_CAPABILITIES = {"post_review": True, "post_review_merge": True, "propose_verdict": True,
                       "review_fix_merge": True, "draft_takeover": True, "merge_now": True,
                       "push_approval": True, "comment_verdict": True, "agent_submits_verdict": True,
                       "mark_ready_now": True, "back_to_draft_now": True, "close_now": True,
                       "request_review_now": True, "request_rereview_now": True, "ask_approval_now": True,
                       "pr_machine": True, "owner_confirm": True, "publish_confirm": True, "post_findings_now": True,
                       # Following (the autopilot grant) can start on a sent PR, and can ask before each push.
                       "follow_after_send": True, "follow_ask_mode": True,
                       # An autopilot hand-back can carry choices, and Resume takes the owner's picks for them.
                       "autopilot_choices": True}
PUBLISHING_MODES = {"review", "review_merge"}
TAKEOVER_SCOPE = "named_pr_repairs_and_reviewed_successors"
REVIEW_STOP_KEY = "_review_stop"
READY_FOR_YOUR_MERGE = ("Ready for your Merge: this version is all clear. Nothing was merged or marked "
                        "ready for review by the agent; if it is still a draft, open it for review first.")
READY_HEAD_MOVED = "The head changed; GitHub's ready event cannot identify the reviewed head. No action was repeated."
READY_WINDOW_OPEN = ("A request from that attempt might still reach GitHub, so its receipt keeps "
  "fencing new public actions until an hour after it began. Observe again then.")


class PullIdentity(BaseModel):
  repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256)
  number: int = Field(ge=1)
  head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class SelectedPR(PullIdentity):
  base_ref: str = Field(min_length=1, max_length=256)
  base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class ChatApproval(BaseModel):
  # The owning agent interprets consent in context; this is an auditable
  # attestation, not a keyword classifier or permission inferred from PR text.
  context: str = Field(min_length=1, max_length=2000)

  @field_validator("context")
  @classmethod
  def nonempty_context(cls, value):
    if not value.strip():
      raise ValueError("Explain the owner's explicit approval in this chat.")
    return value.strip()


class ReviewOptions(BaseModel):
  model_config = ConfigDict(extra="forbid")
  review_prompt: str | None = Field(default=None, max_length=20000)
  fix_prompt: str | None = Field(default=None, max_length=20000)
  merge_prompt: str | None = Field(default=None, max_length=20000)
  max_rounds: int | None = Field(default=None, ge=1, strict=True)
  autopilot: bool = False
  post_review: bool | None = None
  propose_verdict: bool | None = None
  # The owner's own choice, made only when starting a Review: its verdict goes out without another tap.
  agent_submits_verdict: bool | None = None


class ReviewAgentChoice(BaseModel):
  model_config = ConfigDict(extra="forbid")
  provider: str = Field(max_length=32)
  model: str = Field(min_length=1, max_length=256)
  effort: str | None = Field(default=None, max_length=32)


class StartReviews(BaseModel):
  source_chat_id: str | None = Field(default=None, min_length=1, max_length=64)
  agent: ReviewAgentChoice | None = None
  preview_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
  request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
  mode: Literal["review", "review_merge", "review_fix_merge"]
  options: ReviewOptions | None = None
  confirmation_scope: Literal["named_pr_repairs_and_reviewed_successors"] | None = None
  # Why the owner takes over someone else's PR; frozen into the grant and shown in its brief.
  takeover_reason: str | None = Field(default=None, min_length=1, max_length=500)
  items: list[SelectedPR] = Field(min_length=1, max_length=20)
  chat_approval: ChatApproval | None = None

  @field_validator("takeover_reason")
  @classmethod
  def meaningful_reason(cls, value):
    if value is not None and not value.strip():
      raise ValueError("Say why you are taking over this PR.")
    return value.strip() if value is not None else None


class ReviewOutcome(PullIdentity):
  publish: bool = Field(default=False, strict=True)
  state: Literal["all_clear", "needs_you"]
  summary: str = Field(min_length=1, max_length=EVIDENCE_MAX_CHARS)
  scope: list[str] = Field(default_factory=list, max_length=6)
  tests: str = Field(default="", max_length=EVIDENCE_MAX_CHARS)
  tests_passed: bool | None = None
  reviewed_base_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
  independent_receipt_id: str | None = Field(default=None, max_length=64)
  # False when no finding should hold the PR up: a verdict proposal is then a plain comment.
  blocking: bool = Field(default=True, strict=True)
  # The obstacle outside the reviewer's control that ended this review early. Never a verdict.
  blocked: str | None = Field(default=None, min_length=1, max_length=2000)

  @model_validator(mode="after")
  def only_findings_can_be_non_blocking(self):
    if not self.blocking and self.state != "needs_you":
      raise ValueError("blocking:false describes findings (needs_you); an all_clear result has none.")
    return self

  @model_validator(mode="after")
  def a_blocked_review_is_private(self):
    if self.blocked and (self.state != "needs_you" or self.publish):
      raise ValueError("blocked names why a review could not finish: send it as needs_you without publish.")
    return self


class IndependentReviewOutcome(ReviewOutcome):
  """A reviewer child's evidence: a wrong shape is named, never silently dropped.

  Extras are kept so the route can refuse them once it knows the target (see
  ``independent_unknown_keys``): echoing that target's own fields stays valid.
  """
  model_config = ConfigDict(extra="allow")

  @field_validator("scope", mode="before")
  @classmethod
  def scope_is_the_six_names(cls, value):
    expected = json.dumps(list(reviews.REVIEW_SCOPE))
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
      raise ValueError(f"scope must be a flat list of review-area names, not {type(value).__name__}: {expected}.")
    unknown = [name for name in value if name not in SCOPE]
    if unknown:
      raise ValueError(f"scope has unknown names {unknown}; use only {expected}.")
    return value


def independent_unknown_keys(body, target) -> list[str]:
  """Keys that are neither evidence fields nor an exact echo of the target.

  An echoed target field must carry the target's own value: a different
  base_ref or base_sha would otherwise pass unread beside the checked fields.
  """
  extra = body.model_extra or {}
  return sorted(name for name, value in extra.items() if name not in target or target[name] != value)


def independent_all_clear_gaps(body) -> list[str]:
  """Why this all_clear is not full-diff, tested evidence; empty when it is."""
  expected = json.dumps(list(reviews.REVIEW_SCOPE))
  gaps = []
  if not body.scope:
    gaps.append(f"scope is empty; an all_clear lists all six areas: {expected}")
  elif set(body.scope) != SCOPE:
    gaps.append(f"scope is missing {sorted(SCOPE - set(body.scope))}; an all_clear lists all six: {expected}")
  if body.tests_passed is not True:
    gaps.append("tests_passed must be the JSON boolean true (failed or unclear tests mean needs_you)")
  if not body.tests.strip():
    gaps.append("tests must be one non-empty string naming the checks run and their evidence")
  return gaps


def _row(db, app_id, run_id, principal):
  _authorize_context(db, app_id, principal)
  row = db.query(models.ContributionReviewRun).filter_by(
    id=run_id, app_id=app_id, owner_id=principal.owner.id,
  ).first()
  if row is None:
    raise HTTPException(404, "Review run not found.")
  return row


def _assert_execution_live(db, row, principal):
  # Recheck after awaited remote preflight; Stop, uninstall and permission
  # revocation must still win before this exact public attempt is armed.
  db.refresh(row)
  if _review_stop_requested(row):
    raise HTTPException(409, f"{_stopped_words(row)}. No new action was started.")
  active = db.query(models.ChatRun.id).filter_by(
    id=principal.run_id, chat_id=row.chat_id, status="running",
  ).first()
  if not active:
    raise HTTPException(409, "This review stopped or its authorization changed. No merge was started.")
  _assert_app_current(db, row.app_id, row.app_nonce)


def _assert_app_current(db, app_id, nonce):
  if app_id is None:
    return
  app = db.query(models.App).populate_existing().filter_by(id=app_id).first()
  if app is None or app.deleted_at is not None or not app.github_access or app.token_nonce != nonce:
    raise HTTPException(409, "Contribute's permission changed. No new review or merge was started.")


def _authorize_context(db, app_id, principal):
  if app_id is not None:
    return _validate_submit_app(app_id, principal, db)
  if principal.scope != "owner" or principal.app_id is not None:
    raise HTTPException(403, "Core GitHub review workflows require an owner token.")
  return None


def _fingerprint(snapshot):
  return hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _reject_takeover_options(mode, options):
  """Only a takeover uses fix_prompt and max_rounds.

  review/review_merge still accept main's no-op values (the Contribute app
  always sends max_rounds: null); _options_input never freezes them there.
  """
  if mode != "review_fix_merge" and (options.fix_prompt not in (None, presets.FIX_PROMPT)
                                     or options.max_rounds is not None):
    raise HTTPException(422, "fix_prompt and max_rounds are not supported outside review_fix_merge mode")


def _options_input(body):
  if body.options is None:
    return None
  options = body.options.model_dump(exclude_none=True, exclude_unset=True)
  mode = getattr(body, "mode", "review")
  _reject_takeover_options(mode, body.options)
  if options.get("autopilot") is True:
    raise HTTPException(422, "autopilot is not supported by this review-only workflow")
  selected = {key: options[key] for key in presets.PROMPT_KEYS if key in options}
  if mode == "review_fix_merge":
    if "fix_prompt" in options:
      selected["fix_prompt"] = options["fix_prompt"]
    if "max_rounds" in body.options.model_fields_set:
      selected["max_rounds"] = body.options.max_rounds
  for flag in ("post_review", "propose_verdict", "agent_submits_verdict"):
    if options.get(flag) is True:
      selected[flag] = True
  return selected



def _saved_options_input(row):
  """Compare legacy no-op defaults without rewriting frozen consent.

  These fields are unused only in review/review_merge. A takeover grant may
  enforce them, so its exact option comparison must remain untouched.
  """
  saved = row.options_json.get("input_options")
  if row.mode not in {"review", "review_merge"} or not isinstance(saved, dict):
    return saved
  normalized = dict(saved)
  for key, default in (("max_rounds", None), ("autopilot", False),
                       ("fix_prompt", presets.FIX_PROMPT)):
    if key in normalized and type(normalized[key]) is type(default) and normalized[key] == default:
      del normalized[key]
  return normalized


def _snapshot(db, body, principal):
  """The options and model one preview or new grant freezes, for this caller."""
  _refuse_agent_enabled_auto_send(body.options, principal)
  choice = resolve_round_choice(db)
  requested = getattr(body, "agent", None)
  if requested:
    if requested.provider not in providers.PROVIDERS or providers._model_belongs_to_other_provider(requested.model, requested.provider):
      raise HTTPException(422, "The selected provider/model does not match.")
    try:
      settings = providers.snapshot_chat_agent_settings(get_settings().data_dir,
        requested.provider, model=requested.model, effort=requested.effort,
        fallback_model=requested.model)
    except ValueError as exc:
      raise HTTPException(422, str(exc)) from exc
    choice = {"provider": requested.provider, **settings}
  if principal.chat_id and principal.run_id:
    chat = db.get(models.Chat, principal.chat_id)
    if chat:
      actual = {"provider": chat.provider, **coerce_agent_settings(chat.agent_settings_json)}
      if not actual.get("model"):
        raise HTTPException(409, "The owning chat has no snapshotted model. Select one before previewing this review.")
      if requested and any(actual.get(k) != choice.get(k) for k in ("provider", "model", "effort")):
        raise HTTPException(409, "The owning chat is executing a different model. Preview its actual run choice.")
      choice = {k: actual[k] for k in ("provider", "model", "effort") if k in actual}
    else:
      raise HTTPException(409, "The owning chat is unavailable. No review was started.")
  try:
    return presets.resolve_options(db, _options_input(body), choice=choice,
                                   mode=getattr(body, "mode", "review"))
  except ValueError as exc:
    raise HTTPException(422, str(exc)) from exc


AGENT_ENABLED_AUTO_SEND = (
  "Only the owner can let a review send its verdict by itself, by choosing \"Agent posts\" when starting it "
  "in Contribute. Start this review without agent_submits_verdict: its verdict then waits for the owner's Send.")


def _is_agent(principal) -> bool:
  return principal.chat_id is not None or principal.run_id is not None


def _refuse_agent_enabled_auto_send(options, principal) -> None:
  """Sending a verdict unseen is the owner's own choice in the review window.

  A chat approval is the agent's attestation, so it never grants this: the owner
  would learn what was posted in their name only after it was public. An app
  token an agent minted carries the same provenance (``via_agent_chat``) even
  though it drops the agent's chat/run identity, so it is refused too; the
  owner's own browser mints an app token with no such provenance and keeps its
  legitimate access.
  """
  agent_backed = _is_agent(principal) or principal.via_agent_chat is not None
  if options is not None and options.agent_submits_verdict is True and agent_backed:
    raise HTTPException(403, AGENT_ENABLED_AUTO_SEND)


def _chat_approval(db, body, principal):
  is_agent = _is_agent(principal)
  if body.source_chat_id is not None and (not is_agent or body.source_chat_id != principal.chat_id):
    raise HTTPException(403, "A source chat may only name the current authenticated owning conversation.")
  if principal.delegation_id is not None:
    raise HTTPException(403, "Only the owning conversation can use chat approval, not a delegated helper.")
  if not is_agent:
    if body.chat_approval is not None:
      raise HTTPException(403, "Chat approval requires the current owning agent run.")
    return None
  if (body.chat_approval is None or principal.scope != "owner"
      or principal.app_id is not None or not principal.chat_id or not principal.run_id):
    raise HTTPException(403, "Explicit approval in the owning chat is required. Otherwise use an owner-approved selection flow.")
  live = db.query(models.ChatRun.id).join(models.Chat).filter(
    models.ChatRun.id == principal.run_id,
    models.ChatRun.chat_id == principal.chat_id,
    models.ChatRun.status == "running", models.Chat.deleted_at.is_(None),
  ).first()
  if not live:
    raise HTTPException(409, "The approving conversation is no longer running.")
  return {"source": "chat", "chat_id": principal.chat_id,
          "run_id": principal.run_id, "context": body.chat_approval.context}


# The PR machine action each admission is, by mode and the owner's role on the PR.
# Review and merge on the owner's own PR has no action: the author never reviews in public.
_ADMISSION_ACTIONS = {("review", "author"): "check_my_pr", ("review", "reviewer"): "review",
                      ("review_merge", "reviewer"): "review",
                      ("review_fix_merge", "author"): "finish_it", ("review_fix_merge", "reviewer"): "take_over"}
# The one comment admitting a takeover of someone else's PR posts from the owner's
# account, with their own reason; the app's confirm sheet shows these exact words.
TAKEOVER_NOTICE_KEY = "_takeover_notice"
TAKEOVER_ACTOR_CHANGED = ("The connected GitHub account changed after you approved this, so nothing was posted. "
                          "Reconnect the account you approved and start it again.")
TAKEOVER_NOTICE_UNCONFIRMED = {"code": "takeover_comment_unconfirmed", "message": (
  "GitHub may have posted the takeover comment. Check the pull request: it is never sent twice, "
  "and nothing was started.")}


def takeover_comment(reason: str) -> str:
  return f"Taking this PR over: {reason}"


OWN_PR_REVIEW_MERGE = ("Review and merge is for someone else's PR. Check your own PR instead, and merge "
                       "it yourself once someone else approves it.")
TAKEOVER_REASON_NEEDED = "Say why you are taking over someone else's PR. The reason goes with the takeover."


def _require_new_grant_shape(body):
  """Rules a new run must meet; repeating an admitted request still returns its saved run."""
  options = body.options or ReviewOptions()
  if body.mode == "review_merge" and options.propose_verdict is not True:
    raise HTTPException(422, "Review and merge needs verdict proposals (propose_verdict): it merges only "
                             "after you submit the approval yourself.")
  if body.takeover_reason is not None and body.mode != "review_fix_merge":
    raise HTTPException(422, "A takeover reason belongs to a takeover (review_fix_merge) only.")


async def _admission_facts(cwd, target, actor: dict) -> dict:
  """The PR machine's facts for one selected PR, read now (its job is checked at admission)."""
  repo, pull = await asyncio.to_thread(reviews.current_pull, _gh, cwd, target)  # unsettled: read-only (GitHub observation; no mutation)
  return await asyncio.to_thread(pr_facts.read_facts, _gh, cwd, target, repo, pull,  # unsettled: read-only (GitHub reviews and checks)
                                 actor_id=actor["id"], actor_login=actor.get("login") or "", job=None)


def _admission_action(body, facts) -> str:
  """The machine action this run takes on one PR, given the owner's role there."""
  if body.mode == "review_merge" and facts["role"] == "author":
    raise HTTPException(409, OWN_PR_REVIEW_MERGE)
  action = _ADMISSION_ACTIONS[(body.mode, facts["role"])]
  if action == "take_over" and not body.takeover_reason:
    raise HTTPException(422, TAKEOVER_REASON_NEEDED)
  return action


def _require_no_other_agent(db, owner_id, app_id, admitted, *, name_holder=False):
  """One agent job per PR: the caller holds the owner's admission lock through the run's insert.

  An agent's start (``name_holder``) is told which run or chat holds the PR; the owner's keeps the plain words.
  """
  for target, facts, action in admitted:
    job = _pr_job(db, owner_id, target["repo"], target["number"], app_id=app_id, name_holder=name_holder)
    pr_facts.require_allowed({**facts, "job": job}, action)


def _takeover_notices(body, admitted) -> dict:
  """The comment each taken-over PR receives, armed with the run so a lost answer is never resent."""
  return {reviews.key(target): {"state": "posting", "body": takeover_comment(body.takeover_reason),
                                "armed_at": reviews.utc_now_iso()}
          for target, _facts, action in admitted if action == "take_over"}


async def _admit_run(db, body, principal, app_id, app_nonce, snapshot, actor, targets,
                     admitted) -> models.ContributionReviewRun:
  """Insert the run under the owner's admission lock, after its last one-job-per-PR check."""
  async with chat_queue.get_transition_lock(f"review-pr-admission:{principal.owner.id}"):
    db.rollback()
    _require_no_other_agent(db, principal.owner.id, app_id, admitted, name_holder=_is_agent(principal))
    # Consent in chat stays in that chat. An app selection without a source
    # conversation still receives its own durable review conversation.
    approval = _chat_approval(db, body, principal)
    _assert_app_current(db, app_id, app_nonce)
    if approval:
      chat_id = principal.chat_id
      targets = [{**target, "approval": approval} for target in targets]
    else:
      chat_id = _new_review_chat(db, snapshot["choice"], app_id)
    notices = _takeover_notices(body, admitted)
    row = models.ContributionReviewRun(id=str(uuid.uuid4()), app_id=app_id,
      owner_id=principal.owner.id, request_id=body.request_id, mode=body.mode,
      targets_json=targets, outcomes_json={TAKEOVER_NOTICE_KEY: notices} if notices else {}, chat_id=chat_id,
      github_actor_id=str(actor["id"]),
      app_nonce=app_nonce, options_json={**snapshot, "input_options": _options_input(body) or {},
        "confirmation_scope": body.confirmation_scope, "takeover_reason": body.takeover_reason,
        "preview_sha256": _fingerprint(snapshot),
        "input_agent": body.agent.model_dump() if body.agent else None})
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _new_review_chat(db, choice, app_id) -> str:
  chat = chat_writer.create_chat(id=str(uuid.uuid4()), title="Review selected contributions",
                                 provider=choice["provider"], created_by_app_id=app_id,
                                 agent_settings_json={key: value for key, value in choice.items()
                                                      if key != "provider"})
  db.add(chat)
  return chat.id


def _save_notice(db, row, item_key, notice) -> None:
  reviews.save_effect_outcome(db, row, TAKEOVER_NOTICE_KEY, lambda current: {**current, item_key: notice})


def _notice_unconfirmed(notice) -> bool:
  """GitHub may have this takeover comment: it was neither confirmed nor refused before dispatch."""
  return notice.get("state") not in {"posted", "not_dispatched"}


def _require_takeover_announced(row) -> None:
  """A takeover starts only once GitHub confirmed its comment; a lost answer is never resent."""
  for notice in ((row.outcomes_json or {}).get(TAKEOVER_NOTICE_KEY) or {}).values():
    if notice.get("state") == "not_dispatched":
      raise HTTPException(409, f"The takeover comment was not posted, so nothing was started. {notice.get('summary', '')}".strip())
    if _notice_unconfirmed(notice):
      raise HTTPException(502, TAKEOVER_NOTICE_UNCONFIRMED)


def _takeover_unconfirmed(row) -> bool:
  """A takeover comment is still on its way or GitHub's answer to it was lost: it may be posted."""
  return any(map(_notice_unconfirmed, ((row.outcomes_json or {}).get(TAKEOVER_NOTICE_KEY) or {}).values()))


def _takeover_refusal(db, row, actor) -> str | None:
  """Why the comment must not go out now, or None: the connected account is not the one that approved
  the run, the owner stopped it, or Contribute's permission was withdrawn since admission."""
  if str(actor.get("id") or "") != row.github_actor_id:
    return TAKEOVER_ACTOR_CHANGED
  try:
    _owner_decision_authority(db, row)
  except HTTPException as exc:
    return str(exc.detail)
  return None


async def _announce_one(db, row, cwd, item_key, notice, target, caller) -> str:
  """One takeover comment, from its last proof to its saved receipt; returns the receipt's state.

  The proof and the dispatch happen under the connection lock and the run's admission lock, which Stop
  also takes to save its flag, so a Stop is either seen here or comes after the comment.
  """
  async with _github_connection_transaction():
    # The connection lock keeps the account still but does not say whose it is.
    actor = await asyncio.to_thread(reviews.read, _gh, cwd, "user")  # unsettled: read-only (GitHub observation; no mutation)
    async with chat_queue.get_transition_lock(f"review-admission:{row.id}"):
      refusal = _takeover_refusal(db, row, actor)
      if refusal is None and caller.cancelling():
        refusal = "The request was cancelled before the comment began."
      if refusal is not None:
        result = DispatchResult.not_dispatched(refusal)
      else:
        result = await settled.run_settled(public.post_issue_comment, _gh, cwd, target, notice["body"])
  fields = {"state": {"confirmed": "posted", "unknown": "unknown", "not_dispatched": "not_dispatched"}[result.state],
            **(result.receipt or {}), **({"summary": result.reason} if result.reason else {})}
  _save_notice(db, row, item_key, {**notice, **fields})
  if result.state != "confirmed":
    reviews.save_outcome(db, row, REVIEW_STOP_KEY, {"state": "requested", "actor": "platform",
                                                     "reason": "The takeover comment was not confirmed."})
  return fields["state"]


async def _announce_takeover(db, row, cwd) -> None:
  """Post each armed takeover comment once. Unless GitHub confirms it, the run is stopped
  (it holds nothing) and the start is refused."""
  caller = asyncio.current_task()
  for item_key, notice in list(((row.outcomes_json or {}).get(TAKEOVER_NOTICE_KEY) or {}).items()):
    target = next(t for t in row.targets_json if reviews.key(t) == item_key)
    # Dispatch and its receipt are one unit: a cancelled request still records what GitHub answered
    # instead of stranding the notice as "posting", which would refuse the same start for good.
    state = await settled.settle(_announce_one(db, row, cwd, item_key, notice, target, caller),
                                 what="Takeover comment and its receipt")
    if state != "posted":
      _require_takeover_announced(row)


@router.post(APP_PREFIX + "/{app_id}/review-runs", dependencies=[Depends(reject_cross_site),
             Depends(require_account_owner_control)])
async def start_reviews(app_id: int | None, body: StartReviews,
                        db: Session = Depends(get_db),
                        principal: Principal = Depends(get_principal)):
  approval = _chat_approval(db, body, principal)
  app_nonce = _authorize_context(db, app_id, principal)
  _assert_app_current(db, app_id, app_nonce)
  if body.mode == "review_fix_merge" and body.confirmation_scope != TAKEOVER_SCOPE:
    raise HTTPException(422, "Confirm scoped repairs to the named PR and freshly reviewed successors before takeover.")
  if body.options is not None and body.options.post_review and body.mode not in PUBLISHING_MODES:
    raise HTTPException(422, "Posting a review on GitHub is available for Review only and Review and merge.")
  if body.options is not None and body.options.propose_verdict and not body.options.post_review:
    raise HTTPException(422, "Proposing an approve or request-changes verdict needs posting allowed.")
  selection = sorted([{**i.model_dump(), "repo": i.repo.lower()} for i in body.items], key=reviews.key)
  if len({reviews.key(i) for i in selection}) != len(selection):
    raise HTTPException(422, "Select each pull request only once.")
  async with chat_queue.get_transition_lock(f"review-start:{principal.owner.id}:{app_id}:{body.request_id}"):
    db.rollback()
    row = db.query(models.ContributionReviewRun).filter_by(
      app_id=app_id, request_id=body.request_id, owner_id=principal.owner.id,
    ).first()
    if row is not None:
      previous = [{"repo": t["repo"].lower(), **{k: t[k] for k in ("number", "head_sha", "base_ref", "base_sha")}} for t in row.targets_json]
      if (row.mode != body.mode or previous != selection
          or (row.options_json and (
            _saved_options_input(row) != (_options_input(body) or {})
            or row.options_json.get("input_agent") != (body.agent.model_dump() if body.agent else None)
            or row.options_json.get("confirmation_scope") != body.confirmation_scope
            or row.options_json.get("takeover_reason") != body.takeover_reason
            or (body.preview_sha256 and row.options_json.get("preview_sha256") != body.preview_sha256)))):
        raise HTTPException(409, "This request already approves a different selection.")
      if approval and row.chat_id != principal.chat_id:
        raise HTTPException(409, {"message": "This selection already belongs to another review conversation. Follow it instead of starting again.",
                                  "chat_id": row.chat_id, "run_id": row.id})
    else:
      if body.options is not None:
        _reject_takeover_options(body.mode, body.options)
      _require_new_grant_shape(body)
      if body.mode == "review_fix_merge" and not body.preview_sha256:
        raise HTTPException(422, "Preview and confirm the exact frozen takeover prompts/model before admission.")
      snapshot = _snapshot(db, body, principal)
      if body.preview_sha256 and body.preview_sha256 != _fingerprint(snapshot):
        raise HTTPException(409, "The resolved prompts or model changed. Preview and confirm again.")
      cwd = Path(get_settings().data_dir) / "platform"
      actor = await asyncio.to_thread(reviews.read, _gh, cwd, "user")  # unsettled: read-only (GitHub observation; no mutation)
      if not actor.get("id"):
        raise HTTPException(409, "Connect GitHub before starting this review.")
      targets = [await asyncio.to_thread(reviews.inspect_target, _gh, cwd, item, body.mode)  # unsettled: read-only (GitHub observation; no mutation)
                 for item in selection]
      admitted = []
      for target in targets:
        facts = await _admission_facts(cwd, target, actor)
        action = _admission_action(body, facts)
        pr_facts.require_allowed(facts, action)
        target["role"] = facts["role"]
        admitted.append((target, facts, action))
      if body.mode == "review_fix_merge":
        for target in targets:
          target["allowed_files"] = await asyncio.to_thread(reviews.repair_file_scope, _gh, cwd, target)  # unsettled: read-only (GitHub observation; no mutation)
          await asyncio.to_thread(reviews.assert_current_base, _gh, cwd, target)  # unsettled: read-only (GitHub observation; no mutation)
      row = await _admit_run(db, body, principal, app_id, app_nonce, snapshot, actor, targets, admitted)
      await _announce_takeover(db, row, cwd)

    # Any durable first turn owns recovery; clicking twice never starts a second
    # review or revives a stopped run. An admission failure retries the empty chat.
    if not db.query(models.ChatRun).filter_by(chat_id=row.chat_id).first():
      _require_takeover_announced(row)
      chat = db.get(models.Chat, row.chat_id)
      frozen = row.options_json or {}
      if not _frozen_model_matches(frozen, chat):
        raise HTTPException(409, "The saved review chat no longer matches the frozen provider/model/effort.")
      _assert_app_current(db, row.app_id, row.app_nonce)
      started = await start_programmatic_chat_turn(chat_id=chat.id, title=chat.title,
        content=reviews.brief(row), provider=chat.provider, initiated_by_app_id=app_id)
      if not started:
        raise HTTPException(503, "The review conversation could not start. Retry this same selection.")
    return {"run": _run_view(db, row), "brief": reviews.brief(row)}


LIST_PAGE = 100
ITEM_POST_FINDINGS = "post_findings"  # per item: may its findings be posted (see contribution_review_post_findings.offer)


def _cursor_after(cursor: str | None):
  """The (created_at, id) a page continues after, from the opaque cursor the previous page returned."""
  if cursor is None:
    return None
  moment, _, run_id = cursor.partition("|")
  try:
    return datetime.fromisoformat(moment), run_id
  except ValueError:
    raise HTTPException(400, "This cursor is not one this list returned.") from None


def _unfinished_runs(db, scope, owner_id) -> list:
  """The owner's runs that are not complete, however old: the list never hides one behind its page size."""
  run = models.ContributionReviewRun
  ids = queries.run_ids(db, queries.UNFINISHED, owner_id)
  rows = scope.filter(run.id.in_(ids)).all() if ids else []
  return [row for row in rows if reviews.view(row)["state"] != "complete"]


def _finished_page(scope, skip_ids, limit, after):
  """One page of the remaining runs, newest first, and the cursor of the next page (None at the end)."""
  run = models.ContributionReviewRun
  query = scope.filter(run.id.notin_(skip_ids)) if skip_ids else scope
  if after is not None:
    moment, run_id = after
    query = query.filter(or_(run.created_at < moment, and_(run.created_at == moment, run.id < run_id)))
  rows = query.order_by(run.created_at.desc(), run.id.desc()).limit(limit + 1).all()
  page = rows[:limit]
  return page, (f"{page[-1].created_at.isoformat()}|{page[-1].id}" if len(rows) > limit else None)


@router.get(APP_PREFIX + "/{app_id}/review-runs")
def list_reviews(app_id: int | None, db: Session = Depends(get_db),
                 principal: Principal = Depends(get_principal),
                 view: Literal["full", "summary"] = "full", limit: int = LIST_PAGE, cursor: str | None = None):
  """The owner's review runs, newest first.

  `view=summary` is the cheap form for a client that polls: every run keeps what a row or badge
  needs and loses its documents (see `contribution_review_list`); a run's full detail is `GET .../review-runs/{run_id}`.
  An answer in that form says so with a top-level `"view": "summary"`; a Möbius older than the option
  ignores it and answers in full, without the marker.

  The first page holds every run that is not complete, whatever its age, and the newest `limit` (at most 100)
  of the others. `has_more` says whether older runs remain, and `next_cursor` (pass it back as `cursor`) pages
  through them; the pages after the first hold only complete runs, so a run is listed once.
  """
  _authorize_context(db, app_id, principal)
  run = models.ContributionReviewRun
  scope = db.query(run).filter(run.owner_id == principal.owner.id, _read_context_filter(app_id))
  after = _cursor_after(cursor)
  unfinished = _unfinished_runs(db, scope, principal.owner.id)
  page, next_cursor = _finished_page(scope, {row.id for row in unfinished}, max(1, min(limit, LIST_PAGE)), after)
  rows = sorted([*([] if after else unfinished), *page], key=lambda row: (row.created_at, row.id), reverse=True)
  handoff_for = _listed_chat_handoffs(db, {row.chat_id for row in rows})
  answer = {"runs": [_list_run_view(db, row, app_id, view, handoff_for=handoff_for) for row in rows],
            "respond_chats": _respond_chats(db, app_id) if app_id is not None and after is None else [],
            "has_more": next_cursor is not None, "next_cursor": next_cursor}
  if view == "summary":
    answer["view"] = view
  return answer


def _list_run_view(db, row, app_id, view="full", *, handoff_for=None):
  """A run as the list shows it: one the asking app owns whole (or as its summary), a core run it reads through always minimized."""
  value = _run_view(db, row, context_app_id=app_id, settle=True, handoff_for=handoff_for)
  if app_id is None or row.app_id == app_id:
    return _summary_with_lifecycle(value) if view == "summary" else value
  value["items"] = [list_view.navigation_item(item) for item in value["items"]]
  if "options" in value:
    value["options"] = list_view.navigation_options(value["options"])
  return value


def _summary_with_lifecycle(value):
  """The summary row, with each item's vector as a short list row reads it (the history stays in the run)
  and whether its findings can be posted."""
  light = list_view.summary_run(value)
  for brief, item in zip(light["items"], value["items"]):
    if item.get(review_lifecycle.KEY):
      brief[review_lifecycle.KEY] = review_lifecycle.compact(item[review_lifecycle.KEY])
    if item.get(ITEM_POST_FINDINGS):
      brief[ITEM_POST_FINDINGS] = item[ITEM_POST_FINDINGS]
  return light


UNFINISHED_IS_NOT_A_RESULT = (
  "This review publishes what it finds: send findings with publish:true. A private needs_you is only for an "
  "obstacle outside your control, named in \"blocked\". An unfinished review is not a result: finish it first.")


def _reported_outcome(previous, body, row, principal):
  """Build private review evidence once; callers add only transition facts."""
  found = (reviews.found_now(previous, body.head_sha) if _finds_problems(body) else reviews.reported_findings(previous))
  return {**previous, "reported_findings": found, "state": body.state, "summary": body.summary, "scope": body.scope,
    "tests": body.tests, "tests_passed": body.tests_passed,
    "reviewed_base_sha": body.reviewed_base_sha, "independent_receipt_id": body.independent_receipt_id,
    "head_sha": body.head_sha, "blocking": body.blocking, "blocked": body.blocked,
    "review_chat_id": row.chat_id, "review_run_id": principal.run_id}


def _finds_problems(body) -> bool:
  return body.state == "needs_you" and body.blocking and not body.blocked


async def _keep_findings_after_verdict(db, row, item_key, body, principal):
  """Problems the chat finds after its all-clear, or once its verdict is frozen or its merge started, change none
  of these. Kept beside them, they still hold a set card's merge. A verdict sent again finds nothing new."""
  previous = (row.outcomes_json or {}).get(item_key, {})
  settled_verdict = previous.get("state") == "all_clear" or public.is_frozen(previous) or _merge_attempted(previous)
  if (not _finds_problems(body) or not settled_verdict
      or public.evidence(body.model_dump()) == (previous.get("frozen_evidence") or public.evidence(previous))):
    return
  async with chat_queue.get_transition_lock(f"review-admission:{row.id}"):
    _parent(db, row, principal)  # Refresh before considering any private evidence.
    current = (row.outcomes_json or {}).get(item_key, {})
    if current.get("state") != "merged":
      reviews.save_outcome(db, row, item_key, {
        **current, "reported_findings": reviews.found_now(current, body.head_sha)})


async def _name_receipt_later(db, row, item_key, body, principal):
  """A Review that reported all clear without its independent receipt, or before a newer one, may still name it.

  Its judgment stays as recorded; `_all_clear_receipt` checks the receipt in full whenever it is used."""
  async with chat_queue.get_transition_lock(f"review-admission:{row.id}"):
    _parent(db, row, principal)  # Refresh before considering any private evidence.
    current = (row.outcomes_json or {}).get(item_key, {})
    named = body.independent_receipt_id
    if (row.mode == "review" and current.get("state") == body.state == "all_clear"
        and named != current.get("independent_receipt_id")
        and any(receipt.get("id") == named for receipt in current.get("independent_reviews", []))):
      reviews.save_outcome(db, row, item_key, {**current, "independent_receipt_id": named})


async def _record_failed_live_read(db, row, item_key, body, principal, error):
  """A read failure cannot erase a receipt another worker armed during I/O."""
  async with chat_queue.get_transition_lock(f"review-admission:{row.id}"):
    _parent(db, row, principal)  # Refresh before considering any private evidence.
    current = (row.outcomes_json or {}).get(item_key, {})
    if ((current.get("public_review") or {}).get("state") in {"posting", "posted", "unknown"}
        or _merge_attempted(current)):
      return
    posting = body.publish and _posts_review(row) and not _proposes_verdict(row)
    outcome = _reported_outcome(current, body, row, principal)
    outcome.update(state=body.state if posting else "needs_you", live_blocker=str(error.detail))
    if posting:
      outcome["public_review"] = {"state": "not_dispatched", "summary": str(error.detail)}
    else:
      # The display state is downgraded to "needs_you", but the reviewed verdict must survive the delivery
      # failure so "Post it anyway" proposes the judgment the run actually reached, not a request for changes.
      outcome["reviewed_state"] = body.state
    reviews.save_outcome(db, row, item_key, outcome)


def _last_reply_error(chat) -> str:
  """The provider's own error on the conversation's last reply, if it recorded one.

  A run that stopped on out-of-credits or a provider block should say so,
  rather than only that it stopped.
  """
  db = object_session(chat) if chat else None
  message = transcript_rows.last_assistant(db, chat) if db else None
  if not isinstance(message, dict):
    return ""
  errors = [block["message"].strip() for block in (message.get("blocks") or [])
            if isinstance(block, dict) and block.get("type") == "error"
            and isinstance(block.get("message"), str) and block["message"].strip()]
  return errors[-1].splitlines()[0][:240] if errors else ""


def _frozen_model_matches(frozen, chat) -> bool:
  if not frozen.get("model"):
    return True
  actual = coerce_agent_settings(chat.agent_settings_json) if chat else {}
  return bool(chat and chat.provider == frozen.get("provider")
              and actual.get("model") == frozen["model"]
              and actual.get("effort") == frozen.get("reasoning_effort"))


def _posts_review(row) -> bool:
  return row.mode in PUBLISHING_MODES and (row.options_json or {}).get("post_review") is True


def _proposes_verdict(row) -> bool:
  return _posts_review(row) and (row.options_json or {}).get("propose_verdict") is True


def _agent_submits_verdict(row) -> bool:
  """The owner chose up front that this Review sends its verdict without another tap; a merge never does."""
  return (row.mode == "review" and _proposes_verdict(row)
          and (row.options_json or {}).get("agent_submits_verdict") is True)


async def _submit_agent_verdict(db, row, item_key, target, principal, cwd):
  """Send the run's own proposal now, under its frozen grant; a refusal leaves it for the owner."""
  proposal = row.outcomes_json[item_key]["verdict_proposal"]
  try:
    receipt = await verdicts.submit(db, row, item_key, target, proposal["id"], gh=_gh, cwd=cwd,
                                    authorize=lambda: _parent(db, row, principal))
  except HTTPException as exc:
    db.refresh(row)
    return {"run": _run_view(db, row), "blocked": f"{exc.detail} It waits for the owner in Contribute."}
  db.refresh(row)
  return {"run": _run_view(db, row), "verdict": receipt}


def _merge_continues(row, item) -> bool:
  """Frozen evidence may still reach the merge once its public step is posted.

  Only a merge grant whose comment or owner-submitted APPROVE is confirmed,
  and whose merge never started, continues; every other retry is read-only.
  """
  return (row.mode == "review_merge" and (item.get("frozen_evidence") or item).get("state") == "all_clear"
          and not _merge_attempted(item) and (item.get("public_review") or item.get("verdict_proposal"))
          and reviews.public_merge_blocker(row, item) is None)


def _merge_attempted(outcome) -> bool:
  return reviews.merge_pending(outcome)


async def _observe_merge(previous, target, pull, cwd):
  """The merge fact GitHub shows now, as fields for settle_merge_observation."""
  return await asyncio.to_thread(reviews.reconcile_merge, _gh, cwd, target, previous, pull)  # unsettled: read-only (GitHub merge and queue proof)


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/outcomes",
             dependencies=[Depends(reject_cross_site)])
async def report_outcome(app_id: int | None, run_id: str, body: ReviewOutcome,
                         db: Session = Depends(get_db),
                         principal: Principal = Depends(get_agent_run_principal)):
  row = _row(db, app_id, run_id, principal)
  _parent(db, row, principal)
  item_key = reviews.key(body.model_dump())
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    db.refresh(row)
    original = next((t for t in row.targets_json if reviews.key(t) == item_key), None)
    target = reviews.effective_target(row, original) if original else None
    if target is None or target["head_sha"] != body.head_sha:
      raise HTTPException(409, "This head was not in the approved selection.")
    await _keep_findings_after_verdict(db, row, item_key, body, principal)
    previous = row.outcomes_json.get(item_key, {})
    if public.require_same_evidence(previous, body.model_dump()) and not _merge_continues(row, previous):
      await _name_receipt_later(db, row, item_key, body, principal)
      return {"run": _run_view(db, row)}
    attempted = _merge_attempted(previous)
    if previous.get("state") == "merged":
      return {"run": _run_view(db, row)}
    if row.mode == "review" and previous.get("state") == "all_clear":
      if not (row.options_json or {}).get("post_review"):
        await _name_receipt_later(db, row, item_key, body, principal)
        return {"run": _run_view(db, row)}
      # Failed-live-read reporting also writes evidence without arming a post.
      # Preserve this precheck as well as the concurrent writer-fenced check.
      if public.evidence(previous) != public.evidence(body.model_dump()):
        raise HTTPException(409, "Retry the public review with its recorded evidence unchanged.")
    if body.state == "all_clear" and (set(body.scope) != SCOPE or not body.tests.strip() or body.tests_passed is False):
      raise HTTPException(422, "Record the complete review scope and test evidence before all clear.")
    if body.publish and not _posts_review(row):
      raise HTTPException(403, "This grant does not authorize a public review.")
    if _posts_review(row) and body.state == "needs_you" and not body.publish and not body.blocked:
      raise HTTPException(422, UNFINISHED_IS_NOT_A_RESULT)
    if row.mode == "review_merge" and _posts_review(row) and body.state == "all_clear" and not body.publish:
      raise HTTPException(422, "This grant posts its review before merging. Send the all-clear outcome with publish:true.")
    if row.mode == "review" and not attempted and not body.publish:
      # Private findings are facts about the selected head, not the live PR.
      # A moved or temporarily unreadable PR must not replace their evidence.
      async with chat_queue.get_transition_lock(f"review-admission:{run_id}"):
        _parent(db, row, principal)
        current = (row.outcomes_json or {}).get(item_key, {})
        if public.require_same_evidence(current, body.model_dump()):
          return {"run": _run_view(db, row)}
        if current != previous:
          raise HTTPException(409, "This review changed during private reporting. Refresh before continuing.")
        reviews.save_outcome(db, row, item_key, _reported_outcome(current, body, row, principal))
      return {"run": _run_view(db, row)}
    cwd = Path(get_settings().data_dir) / "platform"
    try:
      repo, pull = await asyncio.to_thread(reviews.current_pull, _gh, cwd, target)  # unsettled: read-only (GitHub observation)
    except HTTPException as exc:
      await _record_failed_live_read(db, row, item_key, body, principal, exc)
      # Say so in the reply itself: the refusal is saved as a private result, and a reply that only carries the run
      # reads as success to the agent that submitted it.
      return {"run": _run_view(db, row),
              "not_posted": held.not_posted_reply(str(exc.detail), target["head_sha"],
                                                  await held.current_head(_gh, cwd, target),
                                                  core=row.app_id is None and _proposes_verdict(row))}
    outcome = _reported_outcome(previous, body, row, principal)
    if attempted:
      reviews.settle_merge_observation(db, row, item_key, previous,
                                       await _observe_merge(previous, target, pull, cwd))
      return {"run": _run_view(db, row)}
    if body.state == "all_clear" and row.mode == "review_fix_merge":
      try:
        await asyncio.to_thread(reviews.assert_current_base, _gh, cwd, target)  # unsettled: read-only (GitHub base proof)
      except HTTPException as exc:
        try:
          if await _record_base_advance(db, row, original, previous, principal, cwd):
            return {"run": _run_view(db, row)}
        except HTTPException as observation_error:
          _parent(db, row, principal)
          exc = observation_error
        db.refresh(row)
        if (row.outcomes_json or {}).get(item_key, {}) != previous:
          raise HTTPException(409, "This review changed during base observation. Refresh before continuing.")
        reviews.save_outcome(db, row, item_key, {**previous, "state": "needs_you",
          "head_sha": target["head_sha"], "summary": str(exc.detail)})
        return {"run": _run_view(db, row)}
      _parent(db, row, principal)
      reviews.require_independent_clear(row, target, body)
      # A takeover never merges: its all-clear waits for the owner's own Merge tap. It is
      # not offered past a push or merge whose outcome is still unconfirmed on this PR.
      reviews.require_public_transition_clear(db, row, target)
      reviews.save_outcome(db, row, item_key, {**outcome, "summary": f"{body.summary}\n\n{READY_FOR_YOUR_MERGE}"},
                           expected=previous)
      return {"run": _run_view(db, row)}
    if body.publish and verdicts.own_pull(row, pull):
      # The owner never reviews their own PR in public: GitHub refuses a verdict, and a plain
      # comment from themselves is not a review. The result stays private; they fix or set it aside.
      _parent(db, row, principal)
      reviews.save_outcome(db, row, item_key, outcome, expected=previous)
      return {"run": _run_view(db, row)}
    if body.publish and _proposes_verdict(row):
      if not previous.get("verdict_proposal"):
        # Proposing posts nothing and freezes the evidence the owner will read.
        async with chat_queue.get_transition_lock(f"review-admission:{run_id}"):
          _parent(db, row, principal)
          reviews.save_outcome(db, row, item_key, {**outcome, "frozen_evidence": public.evidence(outcome),
            "verdict_proposal": verdicts.propose(outcome, target)}, expected=previous)
        if _agent_submits_verdict(row):
          return await _submit_agent_verdict(db, row, item_key, target, principal, cwd)
        return {"run": _run_view(db, row)}
    elif (body.publish and _posts_review(row)
        and (previous.get("public_review") or {}).get("state") not in {"posting", "posted", "unknown"}):
      outcome = await post_public_review(db, row, item_key, target, outcome, principal, cwd,
        gh=_gh, authorize=lambda: _parent(db, row, principal))
      if row.mode == "review_merge" and body.state == "all_clear":
        reviews.save_effect_outcome(db, row, item_key, outcome)
        db.refresh(row)
        outcome = {**outcome, **{k: v for k, v in row.outcomes_json.get(item_key, {}).items()
                                 if k in ("public_review", "verdict_proposal")}}
    # A private review remains true of its pinned base after that base moves.
    # Only an actual merge candidate requires current-base proof.
    if body.state == "all_clear" and row.mode == "review_merge":
      blocker = reviews.public_merge_blocker(row, outcome)
      if blocker:
        if not outcome.get("public_review") and not outcome.get("verdict_proposal"):
          raise HTTPException(409, blocker)
        return {"run": _run_view(db, row)}
      _require_ready_attempt_resolved(previous, target)
      await merge_actions.merge_reviewed_target(db, row, target, outcome, repo, pull, principal,
        gh=_gh, cwd=cwd, authorize=lambda: _parent(db, row, principal),
        pr_job=partial(_pr_job_held, db, row.owner_id, target["repo"], target["number"],
                       exclude_run_id=row.id, app_id=row.app_id))
      return {"run": _run_view(db, row)}
    if outcome.get("merge_attempted") or outcome.get("public_review"):
      reviews.save_effect_outcome(db, row, item_key, outcome)
    else:
      _parent(db, row, principal)
      reviews.save_outcome(db, row, item_key, outcome, expected=previous)
    return {"run": _run_view(db, row)}


class ReviewPreview(BaseModel):
  mode: Literal["review", "review_merge", "review_fix_merge"] = "review"
  agent: ReviewAgentChoice | None = None
  options: ReviewOptions | None = None


def _presets_view():
  # One editor serves every advertised mode. The plain modes accept the
  # takeover defaults unchanged, so the editor gets them all.
  return {"presets": presets.presets(mode="review_fix_merge"), "capabilities": REVIEW_CAPABILITIES}


@router.get(APP_PREFIX + "/{app_id}/review-presets")
def review_presets(app_id: int, db: Session = Depends(get_db),
                   principal: Principal = Depends(get_principal)):
  _authorize_context(db, app_id, principal)
  return _presets_view()


@router.post(APP_PREFIX + "/{app_id}/review-preview", dependencies=[Depends(reject_cross_site)])
def review_preview(app_id: int, body: ReviewPreview, db: Session = Depends(get_db),
                   principal: Principal = Depends(get_principal)):
  _authorize_context(db, app_id, principal)
  snapshot = _snapshot(db, body, principal)
  return {"options": snapshot, "preview_sha256": _fingerprint(snapshot)}


@router.get(APP_PREFIX + "/{app_id}/review-runs/{run_id}")
def get_review(app_id: int, run_id: str, db: Session = Depends(get_db),
               principal: Principal = Depends(get_principal)):
  _authorize_context(db, app_id, principal)
  row = db.query(models.ContributionReviewRun).filter(
    models.ContributionReviewRun.id == run_id,
    models.ContributionReviewRun.owner_id == principal.owner.id,
    _read_context_filter(app_id),
  ).first()
  if row is None:
    raise HTTPException(404, "Review run not found.")
  foreign_core = app_id is not None and row.app_id is None
  return {"run": _run_view(db, row, context_app_id=app_id, settle=True),
          "brief": None if foreign_core else reviews.brief(row)}


def _read_context_filter(app_id):
  """App presentation may include core work; its mutation grant stays core."""
  if app_id is None:
    return models.ContributionReviewRun.app_id.is_(None)
  return or_(models.ContributionReviewRun.app_id == app_id,
             models.ContributionReviewRun.app_id.is_(None))


STALLED_SUMMARY = ("This review did not report back: its conversation ended, or an hour passed without a result. "
                   "Start the review again, or stop it. A result it still reports counts.")


def _last_run(db, row):
  run = models.ChatRun
  return db.query(run.status, run.ended_at).filter_by(chat_id=row.chat_id).order_by(run.started_at.desc()).first()


def _chat_and_last_run(db, row):
  """The run's conversation and its last turn, read in the order that keeps them consistent.

  The turn is read first and the chat after it, past this session's identity map: a question is committed
  before the turn that asked it ends, so a finished turn this read sees always comes with its open question.
  A chat this session already held (an earlier row, the caller's own) would otherwise read as asking nothing
  and be settled as a dead chat. The chat costs the one query it always did.
  """
  last = _last_run(db, row)
  return db.get(models.Chat, row.chat_id, populate_existing=True), last


def _chat_standing(row, chat, last, has_next_move) -> tuple[bool, bool]:
  """(ended, working): the run's conversation can no longer report, or something will still move it.

  Ended: never started, stopped, failed, or quiet with no next move. Working: a live run, or a finished
  turn with a next move (an armed Wait, a self-resuming helper, a parked continuation).

  A turn that merely ended is only inferred to be over after the same short grace the first turn gets, so a
  helper that is still registering is not mistaken for a dead review.
  """
  from app.timeutil import now_naive_utc
  if chat is None:
    return True, False
  def quiet(moment) -> bool:
    return moment is None or (now_naive_utc() - moment).total_seconds() > FIRST_TURN_GRACE_SECONDS
  if last is None:
    return quiet(row.created_at), False
  if last.status in _HALTED_RUNS:
    return True, False
  if last.status in models.NONTERMINAL_RUN_STATUSES:
    return False, True
  if last.status != "completed":
    return False, False
  moves = has_next_move()
  return quiet(last.ended_at) and not moves, moves


def _chat_facts(row, chat, last, has_next_move) -> dict:
  """What the run's conversation tells the review's machine: Stop pressed, a question open, the chat over or working."""
  asking = bool(chat and chat.pending_question_id)
  ended, working = (False, False) if asking else _chat_standing(row, chat, last, has_next_move)
  return {"stopped": _review_stop_requested(row), "asking": asking, "ended": ended, "working": working}


def sweep_review_lifecycles(db) -> int:
  """The periodic tick for runs with no screen open (see `contribution_review_settle.sweep`)."""
  def facts_of(row):
    chat, last = _chat_and_last_run(db, row)
    return _chat_facts(row, chat, last, lambda: _has_next_move(db, chat))
  return review_settle.sweep(db, facts_of)


def _settled_vectors(db, row, chat, last, settle, has_next_move, confirm_next_move=None) -> dict[str, dict]:
  """Each item's review vector, after writing what the clock and the chat moved when `settle`.

  The write comes first, so the view built next already shows it. `has_next_move` may be the list's
  candidate snapshot, which a handoff made after it was taken can outdate. A "no next move" it gave is
  only a display hint: before a write rests on it (a dead chat, an hour gone quiet), `confirm_next_move`
  asks the exact projection once, so only rows about to change pay for the exact check.
  """
  at = review_settle.now()
  facts = {}
  if review_settle.has_live(row, at):
    answers = []
    def asked():
      answers.append(has_next_move())
      return answers[-1]
    facts = _chat_facts(row, chat, last, asked)
    if settle and confirm_next_move and answers and not answers[-1] and _would_settle(row, facts, at):
      facts = _chat_facts(row, chat, last, confirm_next_move)
  if settle:
    review_settle.settle_safely(db, row, facts, at)
  return review_settle.run_vectors(row, facts, at)


def _would_settle(row, facts, at) -> bool:
  """Whether settling with these facts would write any item (the same test `settle_run` makes first)."""
  saved, started = row.outcomes_json or {}, review_settle.started_at(row)
  return any(review_settle.item_change(saved.get(reviews.key(target), {}), started, facts, at) is not None
             for target in row.targets_json)


def _decorate_items(row, value, vectors) -> None:
  """Put each item's review vector and its Post-findings offer on the view."""
  saved = row.outcomes_json or {}
  for item in value["items"]:
    item[review_lifecycle.KEY] = vectors[reviews.key(item)]
    kept = saved.get(reviews.key(item)) or {}
    item[ITEM_POST_FINDINGS] = {**post_findings.offer(kept), **held.mark(kept, _proposes_verdict(row))}


def _conversation_overlay(value, chat, last, has_next_move) -> None:
  """What the owning conversation says about a run that is not complete: a question, a stop, a stall, or running."""
  if value["state"] != "complete" and chat and chat.pending_question_id:
    # An open owner card is the conversation's real state, however its last
    # turn ended: it continues when the owner answers, so it is not stopped.
    value.update(state="needs_you", execution_state="awaiting_owner",
                 summary="The review conversation asked you a question. It continues when you answer.")
  elif value["state"] != "complete" and last and last.status in {"stopped", "failed", "interrupted"}:
    reason = _last_reply_error(chat)
    value.update(state="needs_you", execution_state=last.status, summary=(
      f"The review conversation stopped: {reason}" if reason
      else "The review conversation stopped. Open it to continue the remaining work."))
  elif value["state"] == "reviewing" and last and last.status == "completed" and not has_next_move():
    value.update(state="needs_you", execution_state="interrupted", summary=(
      "Nothing is working on this review any more: its reviewer stopped before it reported, "
      "for example when Möbius restarted. Open the review conversation to continue it, or start the review again."))
  elif value["state"] != "complete" and any(review_lifecycle.stalled(item[review_lifecycle.KEY]) for item in value["items"]):
    # Stalled by the clock or a dead chat: the old readers know "interrupted", so say it that way.
    value.update(state="needs_you", execution_state="interrupted", summary=STALLED_SUMMARY)
  elif last:
    value["execution_state"] = last.status


def _run_view(db, row, *, context_app_id=None, settle=False, handoff_for=None):
  chat, last = _chat_and_last_run(db, row)

  exact = {}

  def confirm_next_move():
    if "moves" not in exact:
      exact["moves"] = _has_next_move(db, chat)
    return exact["moves"]

  @cache
  def listed_next_move():
    return handoff_for(chat)["kind"] != "none"

  def has_next_move():
    # Once the exact projection was asked, the view says what the write rested on.
    if handoff_for is None or exact:
      return confirm_next_move()
    return listed_next_move()

  vectors = _settled_vectors(db, row, chat, last, settle, has_next_move,
                             confirm_next_move if handoff_for is not None else None)
  value = reviews.view(row)
  for item in value["items"]:
    # The private reviewer reports to this chat as a self-resuming helper. With
    # nothing left to move the chat, that reviewer died and holds the PR no more.
    if (item.get("private_review") or {}).get("state") == "reviewing" and (chat is None or not has_next_move()):
      item["private_review"] = {**item["private_review"], "state": "stalled"}
  _decorate_items(row, value, vectors)
  if (row.outcomes_json or {}).get(TAKEOVER_NOTICE_KEY):
    value["takeover_notice"] = row.outcomes_json[TAKEOVER_NOTICE_KEY]
  value["chat_created_by_app_id"] = chat.created_by_app_id if chat else None
  stop_context = context_app_id if context_app_id is not None else row.app_id
  value["can_stop"] = bool(chat and (stop_context is None or chat.created_by_app_id == stop_context))
  value["stop_semantics"] = "revokes_future_actions; an already-admitted public action may finish"
  frozen = row.options_json or {}
  if value["state"] != "complete" and not _frozen_model_matches(frozen, chat):
    value.update(state="needs_you", summary="The owning chat model choice no longer matches this frozen workflow.")
  _conversation_overlay(value, chat, last, has_next_move)
  if value["state"] != "complete" and _review_stop_requested(row):
    value.update(state="needs_you", execution_state="stopped",
                 summary=f"{_stopped_words(row)}. No new evidence or public action is admitted.")
  if context_app_id is not None and row.app_id is None:
    # Read-through is navigation only. Another app's GitHub capability does
    # not grant access to core prompts, approval words or private findings.
    items = []
    for item in value["items"]:
      public = item.get("public_review") or {}
      projected = {key: item[key] for key in ("repo", "number", "head_sha", "base_ref", "base_sha", "state") if key in item}
      if public:
        projected["public_review"] = {key: public[key] for key in ("state", "url") if key in public}
      items.append(projected)
    value = {key: value[key] for key in ("id", "chat_id", "state", "execution_state", "mode", "created_at") if key in value} | {
      "app_id": None, "can_stop": False, "post_review": bool((row.options_json or {}).get("post_review")),
      "details_in_owning_chat": True, "items": items,
    }
  return value


def _review_stop_requested(row):
  return (row.outcomes_json or {}).get(REVIEW_STOP_KEY, {}).get("state") == "requested"


# Item states that leave a PR to the owner or to GitHub, not to the run's agent
# (the same split as Contribute's reviewItemProgress). An attempt still on its
# way to GitHub is not an agent's job either: its receipt fences what follows.
_SETTLED_ITEMS = {"all_clear", "merged", "queued"}
_OWNER_ITEMS = {"needs_you", "merge_unknown", "ready_unknown", "ready_unattributable",
                "verdict_pending", "verdict_unknown"}
_SENDING_ITEMS = {"merging", "pushing", "marking_ready", "verdict_posting"}
_HALTED_RUNS = {"stopped", "failed", "interrupted"}


def _job_on_pull(view, repo, number) -> dict | None:
  """The PR machine's job fact one run holds on a PR: running, needs_answer, stalled, or none."""
  item = next((i for i in view["items"]
               if i["repo"].lower() == repo.lower() and i["number"] == number), None)
  # A private reviewer of a review-only revision is a job of its own, whatever
  # the selected item's verdict says; it ends when that reviewer reports or dies.
  private = (item.get("private_review") or {}).get("state") if item else None
  if item is None or (item.get("state") in _SETTLED_ITEMS and private is None):
    return None
  execution = view.get("execution_state")
  if execution == "awaiting_owner":
    return {"state": "needs_answer", "run_id": view["id"]}
  if execution in _HALTED_RUNS:
    return {"state": "stalled", "run_id": view["id"]}
  if private == "reviewing":
    return {"state": "running", "run_id": view["id"]}
  if item.get("state") in _SETTLED_ITEMS | _OWNER_ITEMS | _SENDING_ITEMS:
    return {"state": "stalled", "run_id": view["id"]} if private == "stalled" else None
  return {"state": "running", "run_id": view["id"]}


# How long an admitted run may wait for its first turn before it stops holding its PRs.
# The run row is committed before that turn starts, so a younger run without one still
# holds them: a second admission must never slip in between.
FIRST_TURN_GRACE_SECONDS = 120


def _never_started(db, row) -> bool:
  """A run whose conversation never got a turn, well after admission: its start failed."""
  from app.timeutil import now_naive_utc
  if db.query(models.ChatRun.id).filter_by(chat_id=row.chat_id).first():
    return False
  return (now_naive_utc() - row.created_at).total_seconds() > FIRST_TURN_GRACE_SECONDS


def _run_held_by(row) -> str:
  """Where an agent finds the review run holding a PR, and how that run is let go (pr_machine.job_busy)."""
  return (f"Review run {row.id} in chat {row.chat_id} holds it. If that run can no longer continue, "
          f"ask its chat to release it (POST {reviews.run_endpoint(row)}/release).")


def _stopped_words(row) -> str:
  """How the owner is told the run ended: released by its own chat, or stopped."""
  stop = (row.outcomes_json or {}).get(REVIEW_STOP_KEY) or {}
  return "This review was released by its own chat" if stop.get("released_by_owning_chat") else "This review was stopped"


def _named_respond(job: dict) -> dict:
  """A Respond chat's job, saying which chat holds the PR (for an agent caller)."""
  return {**job, "held_by": f"Chat {job['chat_id']} holds it."}


def _run_job(db, row, repo, number, *, app_id=None, name_holder=False) -> dict | None:
  job = _job_on_pull(_run_view(db, row), repo, number)
  # A stopped or released run holds nothing, even one whose items already read complete
  # (a pending private reviewer would otherwise keep it holding the PR).
  if job and (_review_stop_requested(row) or (job["state"] == "running" and _never_started(db, row))):
    job = {**job, "state": "stalled"}
  # Only an agent is told where the holder is: the owner's taps keep the machine's plain words.
  # An app asking about its own work is never told which conversation outside it holds the PR.
  nameable = name_holder and (app_id is None or row.app_id == app_id)
  return {**job, **({"held_by": _run_held_by(row)} if nameable else {})} if job else None


def _pr_job(db, owner_id, repo, number, *, exclude_run_id=None, app_id=None, name_holder=False) -> dict | None:
  """The agent job another review run or a Respond chat holds on this PR, a live one before a stalled one.

  One agent job per PR: the machine refuses new jobs, merges and status
  changes while a live one holds the PR. A stalled job holds nothing.
  ``name_holder`` is for an agent caller: the job then says who holds the PR
  (``held_by``), which the refusal repeats (pr_machine.job_busy).
  """
  jobs = [_run_job(db, row, repo, number, app_id=app_id, name_holder=name_holder)
          for row in reviews.runs_naming_pull(db, owner_id, repo, number) if row.id != exclude_run_id]
  jobs = [job for job in jobs if job]
  live = next((job for job in jobs if job["state"] != "stalled"), None)
  if live:
    return live
  respond = _respond_job(db, app_id, repo, number)
  if respond:
    return _named_respond(respond) if name_holder else respond
  return jobs[0] if jobs else None


@asynccontextmanager
async def _pr_job_held(db, owner_id, repo, number, *, exclude_run_id=None, app_id=None, name_holder=False):
  """Hold the owner's PR-job admission and hand over a lookup of the PR's job as it is now.

  A status change or merge asks the PR machine after waiting for the GitHub connection, so a job fact
  read when the request began proves nothing then. Under admission's own lock no review run can enter
  between the caller's last look and its write. A Respond chat starts through the ordinary app-chat
  start, which this lock does not guard: every look reads the chats afresh, and only a chat started
  after the last look escapes it.
  """
  async with chat_queue.get_transition_lock(f"review-pr-admission:{owner_id}"):
    db.rollback()  # as admission does: read the job as it is now, not as this request's snapshot saw it
    yield lambda: _pr_job(db, owner_id, repo, number, exclude_run_id=exclude_run_id, app_id=app_id,
                          name_holder=name_holder)


# Contribute starts "Respond to feedback" as an ordinary app chat under this scope. No run row
# tracks it, so the chat itself is the job: it holds its PR for as long as it can still move.
_RESPOND_SCOPE = re.compile(r"contribute-address:(.+)#([0-9]+)")


def _respond_pull(chat) -> tuple[str, int] | None:
  """The (lowercased repo, number) a Respond chat answers feedback on, from its app chat scope."""
  scope = coerce_agent_settings(chat.agent_settings_json).get("chat_scope")
  found = _RESPOND_SCOPE.fullmatch(scope.strip()) if isinstance(scope, str) else None
  return (found[1].lower(), int(found[2])) if found else None


def _respond_chats(db, app_id, *, pull=None) -> list[dict]:
  """The app's live Respond chats as {repo, number, chat_id, state}; `pull` narrows them to one PR.

  Live means the chat still has a next move; `needs_answer` means that move is the
  owner's (a card or secure input waiting), else `running`. Only the scope column is
  read until a chat matches, because a handoff costs several queries. The whole list
  rules its quiet chats out together, as answered chats only add up; admission (`pull`)
  asks for the exact handoff.
  """
  chats = db.query(models.Chat).options(load_only(
    models.Chat.id, models.Chat.agent_settings_json, models.Chat.pending_question_id)).filter(
    models.Chat.deleted_at.is_(None), (models.Chat.created_by_app_id == app_id if app_id is not None else models.Chat.created_by_app_id.is_not(None)),
    cast(models.Chat.agent_settings_json, Text).like("%contribute-address:%")).all()
  targets = [(chat, target) for chat in chats if (target := _respond_pull(chat)) and pull in (None, target)]
  handoff_for = (partial(_chat_handoff, db) if pull
                 else _listed_chat_handoffs(db, {chat.id for chat, _ in targets}))
  found = []
  for chat, target in targets:
    kind = handoff_for(chat)["kind"]
    if kind != "none":
      found.append({"repo": target[0], "number": target[1], "chat_id": chat.id,
                    "state": "needs_answer" if kind == "owner_input" else "running"})
  return found


def _respond_job(db, app_id, repo, number) -> dict | None:
  """The job a live Respond chat holds on this PR. Only an app has Respond chats; core routes have none."""
  if app_id is None:
    return None
  chat = next(iter(_respond_chats(db, app_id, pull=(repo.lower(), number))), None)
  return {"kind": "respond", "state": chat["state"], "chat_id": chat["chat_id"]} if chat else None


def _has_next_move(db, chat) -> bool:
  """Whether anything will still move the owning chat: a turn, an armed Wait, a
  self-resuming helper, a parked continuation or an owner card.

  A review ends its own turn once its independent reviewer starts and sleeps
  until that helper reports, so the chat's last run reads "completed" for the
  whole review. A helper killed with the process (an unplanned restart stays
  manual by design) leaves the chat with no next move and the run "reviewing"
  for good. The same handoff projection the chat list shows says so honestly.
  """
  return _chat_handoff(db, chat)["kind"] != "none"


def _listed_chat_handoffs(db, chat_ids):
  """Skip handoff work for old, quiet chats on the list's potentially long first page.

  Like the drawer, take a superset from the small live-state tables once and
  resolve an exact handoff only for a candidate. Detail and admission still
  use the exact current projection, not a list snapshot.
  """
  from app import secure_inputs
  from app.chat import is_chat_running
  from app.chat_waits import outstanding_wait_chat_ids
  from app.delegations import background_helper_chat_ids
  from app.goal_plans import presented_deferred_goals, presented_dependency_goals
  from app.owner_input_requests import owner_waiting_chat_ids

  parked = db.query(models.ChatRun.chat_id).filter(
    models.ChatRun.chat_id.in_(chat_ids),
    models.ChatRun.status.in_(models.CONTINUATION_RUN_STATUSES),
  ).distinct()
  # A muted request still holds the chat's next move: the mute is the owner's
  # attention, never the review's lifecycle.
  candidates = (
    secure_inputs.pending_chat_ids()
    | outstanding_wait_chat_ids(db) | background_helper_chat_ids(db, chat_ids)
    | {r.chat_id for r in parked} | owner_waiting_chat_ids(db, list(chat_ids))
    | set(presented_deferred_goals(db, chat_ids))
    | set(presented_dependency_goals(db, chat_ids))
  ) & chat_ids

  @cache
  def handoff_for(chat):
    if chat and (chat.id in candidates or chat.pending_question_id or is_chat_running(chat.id)):
      return _chat_handoff(db, chat)
    return {"kind": "none", "reason": None}

  return handoff_for


def _parent(db, row, principal):
  if principal.delegation_id is not None or principal.chat_id != row.chat_id:
    raise HTTPException(403, "Only this review's owning conversation may report an outcome or merge.")
  # Its posts, repairs, merges and readiness act as the owner on GitHub, so a
  # turn a guest started in that shared conversation cannot drive them.
  require_account_owner(principal)
  _assert_execution_live(db, row, principal)
  frozen = row.options_json or {}
  chat = db.query(models.Chat).populate_existing().filter_by(id=row.chat_id).first()
  if not _frozen_model_matches(frozen, chat):
    raise HTTPException(409, "The owning conversation's model choice changed. This frozen workflow cannot "
                             f"continue under a different choice. Release it (POST {reviews.run_endpoint(row)}/release) "
                             "and start a fresh run under the new choice. Releasing also ends every decision still "
                             "waiting for the owner on this run, such as a proposed verdict.")


@router.post("/api/github/review-runs", dependencies=[Depends(reject_cross_site), Depends(require_account_owner_control)])
async def core_start_reviews(body: StartReviews, db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  return await start_reviews(None, body, db, principal)


@router.get("/api/github/review-runs")
def core_list_reviews(db: Session = Depends(get_db), principal: Principal = Depends(get_principal),
                      limit: int = LIST_PAGE, cursor: str | None = None):
  return list_reviews(None, db, principal, limit=limit, cursor=cursor)


@router.get("/api/github/review-runs/{run_id}")
def core_get_review(run_id: str, db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  return get_review(None, run_id, db, principal)


@router.get("/api/github/review-presets")
def core_review_presets(db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  _authorize_context(db, None, principal)
  return _presets_view()


@router.post("/api/github/review-preview", dependencies=[Depends(reject_cross_site)])
def core_review_preview(body: ReviewPreview, db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  _authorize_context(db, None, principal)
  snapshot = _snapshot(db, body, principal)
  return {"options": snapshot, "preview_sha256": _fingerprint(snapshot)}


@router.post("/api/github/review-runs/{run_id}/outcomes", dependencies=[Depends(reject_cross_site)])
async def core_report_outcome(run_id: str, body: ReviewOutcome, db: Session = Depends(get_db), principal: Principal = Depends(get_agent_run_principal)):
  return await report_outcome(None, run_id, body, db, principal)


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/stop",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def stop_review(app_id: int | None, run_id: str, db: Session = Depends(get_db),
                      principal: Principal = Depends(get_principal)):
  from app.chat import stop_chat_tree
  row = _row(db, app_id, run_id, principal)
  # An app may stop only the dedicated app-created review chat, never the
  # owner's chat where a conversational approval happened to be recorded.
  chat = db.get(models.Chat, row.chat_id)
  if principal.app_id is not None and (chat is None or chat.created_by_app_id != principal.app_id):
    raise HTTPException(403, "Open the owning conversation to stop this owner-chat workflow.")
  # Stopping a run stops the chat executing it. From that chat's own agent this
  # would silently end the caller's turn mid-command, never what it asked for.
  if principal.chat_id is not None and principal.chat_id == row.chat_id:
    raise HTTPException(409, "This review run belongs to your own chat, so stopping it would stop "
                             "your current turn. A superseded run is bound to its exact head and "
                             "needs no stop; start a fresh run for the new head instead. To let go "
                             "of a run this chat can no longer continue, release it "
                             f"(POST {reviews.run_endpoint(row)}/release).")
  # Goal holds accept only these actors; anything else reads as an unexplained interruption.
  actor = ("owner" if is_owner_input_principal(principal)
           else "agent" if principal.run_id is not None else "unknown")
  # Persist the run-level revocation before awaiting either the parent Stop or
  # child cancellation. A completed parent has no running root to mark stopped,
  # and child cancellation may wait or time out without latching cancelled_at.
  async with chat_queue.get_transition_lock(f"review-admission:{run_id}"):
    db.refresh(row)
    if not _review_stop_requested(row):
      reviews.save_outcome(db, row, REVIEW_STOP_KEY, {"state": "requested", "actor": actor})
  # One hold covers the parent's Stop and its helpers, which a review's Stop
  # reaches even when the parent's own Stop did not settle.
  parent_stopped = (await stop_chat_tree(
    row.chat_id, db=db, actor=actor,
    actor_id=principal.run_id or principal.chat_id, helpers_if_unstopped=True,
  )).chat.stopped
  db.rollback()
  from app.delegations import ACTIVE_DELEGATION_STATUSES, derived_status
  remaining = db.query(models.Delegation).filter(
    models.Delegation.parent_chat_id == row.chat_id,
    models.Delegation.cancelled_at.is_(None),
  ).all()
  children_stopped = not any(derived_status(db, child, load_result=False)[0]
                             in ACTIVE_DELEGATION_STATUSES for child in remaining)
  # Sweep even when cancellation has not settled. The receipt classifier
  # protects active editors and uncertain effects; a later Stop/prepare can
  # collect what was still active at this boundary.
  if row.mode == "review_fix_merge":
    try:
      async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
        db.refresh(row)
        await settled.run_settled(repair_actions.sweep_checkout_receipts_once)
    except Exception:
      _log.exception("repair checkout GC failed after Stop for review run %s", run_id)
  db.refresh(row)
  return {"stopped": parent_stopped and children_stopped, "run": _run_view(db, row)}


async def release_review(app_id: int | None, run_id: str, db: Session, principal: Principal):
  """The owning chat lets go of its own run: its PRs are free for a fresh run.

  The way out when the run can no longer continue (its frozen model choice
  no longer matches the chat, after a provider or model switch) and Stop
  would end the caller's own turn. It saves the same revocation Stop saves,
  so the run admits no new evidence, verdict or public action and holds no
  PR, whatever model it was frozen with; it records no outcome, authorizes
  nothing, and leaves the chat, its Goal and its cards as they are. A
  public attempt already on its way keeps its receipt and fence until
  /observe settles it. Like Stop, it ends the owner's pending decisions on
  this run (submitting a proposed verdict, posting findings): they are
  refused afterwards. Unlike Stop it cancels none of the run's reviewer or
  repair helpers: they finish on their own, and their late reports are
  refused. Its repair checkouts are left to the supervisor's periodic sweep.
  The run also gives up its request id, so starting the same selection again
  (the review script derives the id from it) makes a fresh run rather than
  returning this one; while its takeover comment is unconfirmed it keeps the
  id, so the same start returns this run and never sends that comment twice.
  """
  row = _row(db, app_id, run_id, principal)
  if principal.delegation_id is not None or principal.chat_id != row.chat_id:
    raise HTTPException(403, "Only this review's owning conversation may release it; ask that "
                             "conversation (a helper: its parent) to release it.")
  require_account_owner(principal)
  async with chat_queue.get_transition_lock(f"review-admission:{run_id}"):
    db.rollback()  # the turn may have ended while this waited for the lock
    db.refresh(row)
    if not db.query(models.ChatRun.id).filter_by(id=principal.run_id, chat_id=row.chat_id,
                                                 status="running").first():
      raise HTTPException(409, "This conversation's turn is no longer live. Nothing was released.")
    # Committed with the stop record (alone when the run was already stopped):
    # start_reviews returns the run holding a request id, and the same selection
    # must start fresh rather than revive this one. A refused write rolls back both.
    # A takeover comment GitHub has not confirmed keeps the id: it is what stops the
    # same start from sending that comment a second time.
    if not _takeover_unconfirmed(row):
      row.request_id = f"released-{row.id}"
      db.flush()
    if not _review_stop_requested(row):
      reviews.save_outcome(db, row, REVIEW_STOP_KEY, {"state": "requested", "actor": "agent",
                                                      "released_by_owning_chat": True})
    else:
      db.commit()
  db.refresh(row)
  return {"released": True, "run": _run_view(db, row)}


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/release", dependencies=[Depends(reject_cross_site)])
async def app_release_review(app_id: int, run_id: str, db: Session = Depends(get_db),
                             principal: Principal = Depends(get_agent_run_principal)):
  return await release_review(app_id, run_id, db, principal)


@router.post("/api/github/review-runs/{run_id}/release", dependencies=[Depends(reject_cross_site)])
async def core_release_review(run_id: str, db: Session = Depends(get_db),
                              principal: Principal = Depends(get_agent_run_principal)):
  return await release_review(None, run_id, db, principal)


class VerdictDecision(PullIdentity):
  proposal_id: str = Field(pattern=r"^[0-9a-f]{32}$")
  decision: Literal["submit", "discard", "dismiss", "continue_merge"]
  # Submit the proposal's findings as a plain comment instead of its approve or request-changes.
  event: Literal["COMMENT"] | None = None

  @model_validator(mode="after")
  def comment_only_when_submitting(self):
    if self.event is not None and self.decision != "submit":
      raise ValueError("Only a submitted verdict can be sent as a comment.")
    return self


VERDICT_CHANGED = "This verdict no longer matches the reviewed version. Refresh before deciding."


def _require_owner_hands(principal: Principal, refusal: str) -> None:
  """A public action only the owner's own tap may take: an agent bearer, and the app token one minted, are refused."""
  if (principal.chat_id is not None or principal.run_id is not None or principal.delegation_id is not None
      or principal.via_agent_chat is not None):
    raise HTTPException(403, refusal)


def _owner_decision_authority(db, row):
  """Re-prove the run is live for an owner decision; the agent is not involved."""
  db.refresh(row)
  if _review_stop_requested(row):
    raise HTTPException(409, f"{_stopped_words(row)}. Nothing was sent to GitHub.")
  _assert_app_current(db, row.app_id, row.app_nonce)


async def _resume_run(db, row, content: str) -> bool:
  """Wake the run's own conversation, under its frozen model, with the owner's decision.

  A run stopped meanwhile stays stopped: a decision never revives it.
  """
  db.refresh(row)
  chat = db.get(models.Chat, row.chat_id)
  if _review_stop_requested(row) or not chat or not _frozen_model_matches(row.options_json or {}, chat):
    return False
  return await start_programmatic_chat_turn(chat_id=chat.id, title=chat.title, provider=chat.provider,
    initiated_by_app_id=row.app_id, content=content)


def _merge_resume_note(item) -> str:
  return (f"The owner submitted the APPROVE verdict for {item['repo']}#{item['number']} at {item['head_sha'][:12]}. "
          "Re-send that item's identical all_clear outcome once so the guarded merge can run. "
          "Do not change its evidence or post anything else.")


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/verdict",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def decide_verdict(app_id: int | None, run_id: str, body: VerdictDecision,
                         db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  """The owner's own submit or discard of one exact proposed verdict, dismissal of an unconfirmed one,
  or continuing the merge of an approval GitHub already holds."""
  _require_owner_hands(principal, "Only you can submit, discard or dismiss a verdict. An agent cannot decide its own proposal.")
  owner_grants.consume_owner_grant(db, principal, app_id, "verdict", body, run_id=run_id)
  row = _row(db, app_id, run_id, principal)
  item_key = reviews.key(body.model_dump())
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    if body.decision == "dismiss":
      db.refresh(row)  # a dismissal sends nothing, so even a stopped review may be dismissed
    else:
      _owner_decision_authority(db, row)
    original = next((t for t in row.targets_json if reviews.key(t) == item_key), None)
    target = reviews.effective_target(row, original) if original else None
    item = (row.outcomes_json or {}).get(item_key) or {}
    proposal = item.get("verdict_proposal") or {}
    if (target is None or target["head_sha"] != body.head_sha or proposal.get("id") != body.proposal_id
        or proposal.get("head_sha") != body.head_sha):
      raise HTTPException(409, VERDICT_CHANGED)
    if body.decision in {"discard", "dismiss"}:
      (verdicts.discard if body.decision == "discard" else verdicts.dismiss)(db, row, item_key, body.proposal_id)
      return {"run": _run_view(db, row)}
    if body.decision == "continue_merge":
      # The owner's own tap re-arranges the guarded merge of an approval GitHub already holds.
      if not reviews.approved_merge_waiting(row, item):
        raise HTTPException(409, "No confirmed approval is waiting for its merge. Refresh to see the current state.")
      resumed = await _resume_run(db, row, _merge_resume_note({**original, "head_sha": target["head_sha"]}))
      db.refresh(row)
      return {"run": _run_view(db, row), "merge_resumed": resumed}
    cwd = Path(get_settings().data_dir) / "platform"
    receipt = await verdicts.submit(db, row, item_key, target, body.proposal_id, gh=_gh, cwd=cwd,
                                    authorize=lambda: _owner_decision_authority(db, row), event=body.event)
    resumed = None
    if (receipt.get("state") == "posted" and receipt.get("event") == "APPROVE"
        and row.mode == "review_merge" and not _merge_attempted(row.outcomes_json[item_key])):
      resumed = await _resume_run(db, row, _merge_resume_note({**original, "head_sha": target["head_sha"]}))
    db.refresh(row)
    return {"run": _run_view(db, row), "verdict": receipt, "merge_resumed": resumed}


@router.post("/api/github/review-runs/{run_id}/verdict",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def core_decide_verdict(run_id: str, body: VerdictDecision, db: Session = Depends(get_db),
                              principal: Principal = Depends(get_principal)):
  return await decide_verdict(None, run_id, body, db, principal)


class PostFindings(PullIdentity):
  # A public tap: a misspelled field must fail loudly, never be ignored.
  model_config = ConfigDict(extra="forbid")
  preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _saved_item(row, body):
  """The run's pinned target and saved item for the pull request a request names, at its exact version."""
  item_key = reviews.key(body.model_dump())
  original = next((t for t in row.targets_json if reviews.key(t) == item_key), None)
  target = reviews.effective_target(row, original) if original else None
  if target is None or target["head_sha"] != body.head_sha:
    raise HTTPException(409, "This review is of another version. Nothing was posted.")
  return item_key, target, (row.outcomes_json or {}).get(item_key) or {}


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/post-preview", dependencies=[Depends(reject_cross_site)])
def preview_posted_findings(app_id: int, run_id: str, body: PullIdentity, db: Session = Depends(get_db),
                            principal: Principal = Depends(get_principal)):
  """Read-only: the exact words Post to GitHub would send for this private review, and their hash."""
  _item_key, target, item = _saved_item(_row(db, app_id, run_id, principal), body)
  return post_findings.preview(item, target)


@router.post("/api/github/review-runs/{run_id}/post-preview", dependencies=[Depends(reject_cross_site)])
def core_preview_posted_findings(run_id: str, body: PullIdentity, db: Session = Depends(get_db),
                                 principal: Principal = Depends(get_principal)):
  """Read-only, for a core run: the words and hash a post-findings chat card names."""
  _item_key, target, item = _saved_item(_row(db, None, run_id, principal), body)
  return post_findings.preview(item, target)


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/post",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def post_findings_now(app_id: int, run_id: str, body: PostFindings, db: Session = Depends(get_db),
                            principal: Principal = Depends(get_principal)):
  """The owner's own tap: post a finished private review's previewed words, once, as a plain comment review.

  200 {state: posted, url, review_id}; 409 with a plain reason when nothing was posted;
  502 post_unconfirmed when GitHub may have taken it. See contribution_review_post_findings.
  """
  _require_owner_hands(principal, "Only you can post a review from here. An agent cannot press Post.")
  owner_grants.consume_owner_grant(db, principal, app_id, "post_findings", body, run_id=run_id)
  row = _row(db, app_id, run_id, principal)
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    _owner_decision_authority(db, row)
    item_key, target, _item = _saved_item(row, body)
    cwd = Path(get_settings().data_dir) / "platform"
    return await post_findings.post(db, row, item_key, target, body.preview_sha256, principal, cwd, gh=_gh,
                                    authorize=lambda: _owner_decision_authority(db, row))


class HeldVerdict(PullIdentity):
  # An owner's tap: a misspelled field must fail loudly, never be ignored.
  model_config = ConfigDict(extra="forbid")


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/held-verdict",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def propose_held_verdict(app_id: int, run_id: str, body: HeldVerdict, db: Session = Depends(get_db),
                               principal: Principal = Depends(get_principal)):
  """The owner's own tap, Post it anyway: save the exact verdict proposal for a review the platform held back because the
  PR moved, worded with the commit it covered. It sends nothing; the owner then submits it like any other verdict.

  200 {run}; 409 with a plain reason when nothing was proposed. See contribution_review_held.
  """
  _require_owner_hands(principal, "Only you can post a held-back review. An agent cannot press Post it anyway.")
  row = _row(db, app_id, run_id, principal)
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    _owner_decision_authority(db, row)
    item_key, target, _item = _saved_item(row, body)
    cwd = Path(get_settings().data_dir) / "platform"
    await held.propose(db, row, item_key, target, proposes_verdict=_proposes_verdict(row), gh=_gh, cwd=cwd,
                       authorize=lambda: _owner_decision_authority(db, row),
                       job=_pr_job(db, row.owner_id, target["repo"], target["number"], exclude_run_id=row.id, app_id=row.app_id))
    db.refresh(row)
    return {"run": _run_view(db, row)}


class DirectMerge(PullIdentity):
  # An irreversible tap: a misspelled field must fail loudly, never be ignored.
  model_config = ConfigDict(extra="forbid")
  method: Literal["squash", "merge", "rebase"] | None = None


@router.post(APP_PREFIX + "/{app_id}/pulls/merge",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def merge_pull_now(app_id: int, body: DirectMerge, db: Session = Depends(get_db),
                         principal: Principal = Depends(get_principal)):
  """The owner's own tap: merge exactly the pull-request head named, now, with no agent run.

  200 {state: merged|queued, merge_sha, method, repo, number, head_sha}; 409 with a
  plain reason when GitHub's live answer or the PR machine's merge guard refuses it
  (the reason is the machine's own words); 502 merge_unconfirmed when the write's
  outcome is unknown. See contribution_direct_merge.
  """
  _require_owner_hands(principal, "Only you can merge a pull request from here. An agent cannot press Merge.")
  owner_grants.consume_owner_grant(db, principal, app_id, "merge", body)
  nonce = _authorize_context(db, app_id, principal)
  cwd = Path(get_settings().data_dir) / "platform"
  return await direct_merge.merge_exact_pull(
    _gh, cwd, body, partial(_assert_app_current, db, app_id, nonce), db, principal.owner.id,
    pr_job=partial(_pr_job_held, db, principal.owner.id, body.repo, body.number, app_id=app_id))


class PullStatusChange(PullIdentity):
  # A public tap Contribute cannot take back: a misspelled field must fail loudly, never be ignored.
  model_config = ConfigDict(extra="forbid")


def _github_logins(value: list[str]) -> list[str]:
  if any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", login) for login in value):
    raise ValueError("Name each reviewer by their GitHub login.")
  return list(dict.fromkeys(value))


class ReviewerRequest(PullStatusChange):
  reviewers: list[str] = Field(min_length=1, max_length=15)

  @field_validator("reviewers")
  @classmethod
  def github_logins(cls, value):
    return _github_logins(value)


class ApprovalRequest(PullStatusChange):
  people: list[str] = Field(min_length=1, max_length=15)
  note: str = Field(min_length=1, max_length=1000)

  @field_validator("people")
  @classmethod
  def github_logins(cls, value):
    return _github_logins(value)

  @field_validator("note", mode="before")
  @classmethod
  def trimmed(cls, value):
    # The note posted is exactly what was validated: whitespace around it is never part of the length.
    return value.strip() if isinstance(value, str) else value


async def _owner_status_change(app_id, name, body, db, principal):
  """One owner tap on a PR's status: never an agent, and refused when the PR machine says no.

  200 {state, observed_head_sha, repo, number, head_sha}; 409 with the plain
  reason (the machine's own words when it refuses); 404 when GitHub cannot be
  read; 502 {code: <ready|draft|close|reviewers|approval>_unconfirmed, message} when the
  write's outcome is unknown. See contribution_pull_status.
  """
  _require_owner_hands(principal, "Only you can change a pull request's status from here. An agent cannot press it.")
  owner_grants.consume_owner_grant(db, principal, app_id, pull_status.CHANGES[name].machine_action, body)
  nonce = _authorize_context(db, app_id, principal)
  cwd = Path(get_settings().data_dir) / "platform"
  return await pull_status.change_pull_status(
    _gh, cwd, name, body, partial(_assert_app_current, db, app_id, nonce),
    pr_job=partial(_pr_job_held, db, principal.owner.id, body.repo, body.number, app_id=app_id))


class RepairScopeAmendment(PullIdentity):
  """Exact additional test paths for the repair of one head the merge queue removed."""
  model_config = ConfigDict(extra="forbid")
  request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
  base_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
  removal_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
  files: list[str] = Field(min_length=1, max_length=20)
  # One line: the confirm sheet and the approval card show it as a single fact.
  reason: str = Field(min_length=1, max_length=1000, pattern=r"^[^\x00-\x1f\x7f-\x9f\u2028\u2029]+$")


class ChatRepairPush(PullIdentity):
  """The push of one exact repair proposal of a review run this conversation owns."""
  model_config = ConfigDict(extra="forbid")
  run_id: str = Field(min_length=1, max_length=64)
  attempt_id: str = Field(min_length=1, max_length=64)


class ChatRepairScope(RepairScopeAmendment):
  run_id: str = Field(min_length=1, max_length=64)


class ChatVerdict(PullIdentity):
  """The owner's submit of one exact verdict proposed by a review run this conversation owns."""
  model_config = ConfigDict(extra="forbid")
  run_id: str = Field(min_length=1, max_length=64)
  proposal_id: str = Field(pattern=r"^[0-9a-f]{32}$")
  # Send the proposal's findings as a plain comment instead of its approve or request-changes.
  event: Literal["COMMENT"] | None = None


class ChatRespondPost(BaseModel):
  """The Post of one prepared Respond result Contribute's helper saved in this conversation, at its digest."""
  model_config = ConfigDict(extra="forbid")
  repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256)
  number: int = Field(ge=1)
  result_id: str = Field(pattern=r"^r-[0-9a-f]{12}$")
  digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ChatFollow(BaseModel):
  """Automatic follow-ups switched on for a pull request Contribute sent, or another push mode for its grant."""
  model_config = ConfigDict(extra="forbid")
  record_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
  repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256)
  number: int = Field(ge=1)
  # The version a first grant covers, as the owner's own Follow names it; a mode change keeps its grant's target.
  head_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
  push_mode: Literal["auto", "ask"]


class ChatPublish(BaseModel):
  """A send, Ready or update of a pull request Contribute prepared, at its exact version.

  ``head_sha`` is the prepared head for a send or an update, and the pull
  request's head for a Ready. The stage and follow-ups are a send's choices.
  """
  model_config = ConfigDict(extra="forbid")
  record_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
  operation: Literal["submit", "ready", "update_existing"]
  head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
  publication_stage: Literal["draft", "ready"] = "draft"
  autopilot: bool = False


class ChatPostFindings(PostFindings):
  """Post a finished private review of a core run this conversation owns, as previewed, as a plain comment."""
  run_id: str = Field(min_length=1, max_length=64)


class ChatHeldVerdict(HeldVerdict):
  """Post it anyway for a held-back review of a core run this conversation owns: save its proposal; sends nothing."""
  run_id: str = Field(min_length=1, max_length=64)


# The actions an owner may approve on a platform-written card in a live,
# top-level owner conversation. Each card is written by the platform, pins the
# exact request and the connected GitHub account, and is spent once through the
# same guarded path as the owner's button. The three run actions also need the
# conversation to own the review run. A verdict card only submits a proposal
# exactly as worded (or as its plain comment): the agent still never decides
# its own proposal, the owner's tick does. A respond-post card quotes a
# prepared response Contribute's helper saved in this conversation and lets
# that helper post it once. Discarding a verdict or a repair sends nothing and
# stays in Contribute; review starts deliberately have no entry here. A
# follow card writes the follow-up grant the owner's own Follow writes, and a
# publish card lets this conversation send, open for review or update one
# pull request Contribute prepared, exactly as the card shows it. For a
# core review run this conversation owns, post-findings posts its finished
# private review as previewed, and held-verdict (Post it anyway) saves a
# held-back review's proposal for its own verdict card; Contribute's runs keep
# their buttons.
CHAT_STATUS_MODELS = {
  "close": PullStatusChange,
  "draft": PullStatusChange,
  "request-review": ReviewerRequest,
  "request-reviewers": ReviewerRequest,
  "ask-approval": ApprovalRequest,
  "ready": PullStatusChange,
  "merge": DirectMerge,
  "repair-push": ChatRepairPush,
  "repair-scope": ChatRepairScope,
  "verdict": ChatVerdict,
  "respond-post": ChatRespondPost,
  "follow": ChatFollow,
  "publish": ChatPublish,
  "post-findings": ChatPostFindings,
  "held-verdict": ChatHeldVerdict,
}
# Words that go out in the owner's name that only the card quotes: no cited
# message or other card approves them.
CARD_ONLY_ACTIONS = frozenset({"verdict", "respond-post", "follow", "post-findings", "held-verdict"})


class ChatStatusIntent(BaseModel):
  model_config = ConfigDict(extra="forbid")
  action: Literal["close", "draft", "request-review", "request-reviewers", "ask-approval",
                  "ready", "merge", "repair-push", "repair-scope", "verdict", "respond-post", "follow", "publish",
                  "post-findings", "held-verdict"]
  payload: dict
  # The owner's approval given in chat: a message they typed in their own
  # session, or their typed reply on a request card, cited instead of asking
  # with a card. The server checks only its provenance (owner_typed_messages);
  # the agent judges what it approves.
  owner_message: OwnerMessageCitation | None = None
  # The owner's live set card in this conversation that covers this step
  # (pull_set_approval): the step is then saved already answered by it.
  set_card: str | None = Field(default=None, min_length=1, max_length=64)

  @property
  def allows(self) -> str:
    """The action whose approval rules apply. Opening a pull request with follow-ups on also starts following, and
    publishing a draft as ready is ``ready``."""
    if self.action == "publish":
      publication = ChatPublish.model_validate(self.payload)
      if publication.operation == "submit" and publication.autopilot:
        return "follow"
      if publication.operation == "ready":
        return "ready"
    return self.action

  @property
  def tick_only(self) -> bool:
    """Whether only the tick on its own card approves it, as for a publication that is also another action."""
    return self.allows in CARD_ONLY_ACTIONS or (self.action == "publish" and self.allows != "publish")

  @model_validator(mode="after")
  def card_only(self):
    # A review or a response goes out in the owner's name in words only its card quotes, so only their tick on it
    # sends one.
    if self.tick_only and self.owner_message is not None:
      what = {"verdict": "verdict is submitted",
              "publish": "publish with follow-ups on, or of a draft as ready, is approved"}.get(
        self.action, f"{self.action} is approved")
      raise ValueError(f"a {what} "
                       "only on its own card: ask without owner_message")
    if self.set_card is not None and self.owner_message is not None:
      raise ValueError("name either set_card or owner_message, not both")
    if self.set_card is not None and self.action not in pull_set_approval.STEPS:
      raise ValueError(f"a set card covers only {', '.join(sorted(pull_set_approval.STEPS))}; "
                       f"{self.action} needs its own approval")
    return self


# What a conversation an app created may ask for: a pull request opened, updated, sent for review or merged.
APP_CHAT_ACTIONS = frozenset({"merge", "publish", "request-review", "request-reviewers"})
APP_CHAT_REFUSED = ("An app created this conversation, so it can open a pull request with follow-ups off, update one, "
                    "ask for its review or merge it, but do nothing else here. Use an ordinary chat or Contribute. "
                    "Nothing was sent.")


def _chat_status_actor(db, principal, action: str):
  require_account_owner(principal)
  if (principal.scope != "owner" or principal.app_id is not None or principal.via_agent_chat is not None
      or principal.delegation_id is not None or not principal.chat_id or not principal.run_id):
    raise HTTPException(403, "Only the originating top-level owner conversation can use this approval.")
  live = db.query(models.ChatRun.id, models.Chat.created_by_app_id).join(models.Chat).filter(
    models.ChatRun.id == principal.run_id, models.ChatRun.chat_id == principal.chat_id,
    models.ChatRun.status == "running", models.Chat.deleted_at.is_(None)).first()
  if not live:
    raise HTTPException(409, "The originating conversation is no longer live.")
  # An app may show this chat in its own frame, so its yes is taken only from the owner's own shell:
  # a tick there (``owner_input_requests.stage_owner_answers``) or a message typed there (``owner_typed_messages``).
  if live.created_by_app_id is not None and action not in APP_CHAT_ACTIONS:
    raise HTTPException(403, APP_CHAT_REFUSED)


def _chat_status_payload(intent):
  try:
    return CHAT_STATUS_MODELS[intent.action].model_validate(intent.payload)
  except ValueError as exc:
    raise HTTPException(422, str(exc)) from exc


def _chat_status_binding(intent, body):
  return owner_grants.sha256_json({"v": 1, "action": intent.action,
                                    "body": body.model_dump(mode="json")})


def _chat_run(db, principal, run_id):
  """A live core takeover run whose owning conversation is the caller's own."""
  row = _row(db, None, run_id, principal)
  _repair_allowed(row)
  _parent(db, row, principal)
  return row


def _repair_decision(body: ChatRepairPush):
  return RepairDecision(**body.model_dump(exclude={"run_id"}), decision="push")


def _scope_request(body: ChatRepairScope) -> RepairScopeAmendment:
  return RepairScopeAmendment(**body.model_dump(exclude={"run_id"}))


def _verdict_run(db, principal, run_id):
  """A live core review run whose owning conversation is the caller's own."""
  row = _row(db, None, run_id, principal)
  _parent(db, row, principal)
  return row


def _verdict_submit(body: ChatVerdict) -> VerdictDecision:
  return VerdictDecision(**body.model_dump(exclude={"run_id"}), decision="submit")


def post_findings_identity(row, body) -> dict:
  """What a post-findings card pins besides its request: the previewed words and the run's GitHub account."""
  return {"run_id": row.id, "head_sha": body.head_sha, "preview_sha256": body.preview_sha256,
          "actor_id": row.github_actor_id}


def _run_owner_authority(db, row, principal, authorize):
  def run_authority():
    authorize()
    _parent(db, row, principal)
    _owner_decision_authority(db, row)
  return run_authority


async def _post_chat_findings(db, principal, body: ChatPostFindings, identity, authorize, gh, cwd) -> dict:
  """Post the previewed findings the owner approved on the card, once, as their Post in Contribute does."""
  row = _verdict_run(db, principal, body.run_id)
  run_authority = _run_owner_authority(db, row, principal, authorize)
  async with chat_queue.get_transition_lock(f"review-outcome:{row.id}"):
    run_authority()
    item_key, target, _item = _saved_item(row, body)
    if post_findings_identity(row, body) != identity:
      raise HTTPException(409, post_findings.CHANGED)
    return await post_findings.post(db, row, item_key, target, body.preview_sha256, principal, cwd, gh=gh,
                                    authorize=run_authority)


async def _held_from_chat(db, principal, body: ChatHeldVerdict, identity, authorize, gh, cwd) -> dict:
  """Save the held-back review's proposal the owner approved on the card, as their Post it anyway does."""
  from app.routes import contribution_owner_grants as sheets
  row = _verdict_run(db, principal, body.run_id)
  sheet = await sheets.describe_chat_held_verdict(sheets.Ask(db, principal, None, {"run_id": row.id}, body))
  if sheet["identity"] != identity:
    raise HTTPException(409, "The held-back review or the pull request changed. Nothing was proposed.")
  run_authority = _run_owner_authority(db, row, principal, authorize)
  async with chat_queue.get_transition_lock(f"review-outcome:{row.id}"):
    run_authority()
    item_key, target, _item = _saved_item(row, body)
    await held.propose(db, row, item_key, target, proposes_verdict=_proposes_verdict(row), gh=gh, cwd=cwd,
                       authorize=run_authority,
                       job=_pr_job(db, row.owner_id, target["repo"], target["number"], exclude_run_id=row.id,
                                   app_id=row.app_id))
  db.refresh(row)
  proposal = ((row.outcomes_json or {}).get(item_key) or {}).get("verdict_proposal") or {}
  return {"run": _run_view(db, row), "proposal_id": proposal.get("id"),
          "next": ("The review is saved as a proposal worded for the version it covered; nothing was sent. Ask "
                   f"once with its verdict card: action verdict, run_id {row.id}, proposal_id {proposal.get('id')}, "
                   f"head_sha {target['head_sha']}.")}


def verdict_identity(row, proposal) -> dict:
  """What a verdict card pins besides its request: the exact proposed wording and the run's GitHub account."""
  return {"run_id": row.id, "proposal_id": proposal.get("id"), "head_sha": proposal.get("head_sha"),
          "body_sha256": proposal.get("body_sha256"), "comment_body_sha256": proposal.get("comment_body_sha256"),
          "actor_id": row.github_actor_id}


async def _submit_chat_verdict(db, principal, body: ChatVerdict, identity, authorize, gh, cwd) -> dict:
  """Post the verdict the owner approved on the card, once, as their Submit in Contribute does.

  The run's own conversation is the live caller, so it cannot be woken to
  continue a review_merge as the owner's Submit does: ``next`` says that step.
  """
  row = _verdict_run(db, principal, body.run_id)
  run_authority = _run_owner_authority(db, row, principal, authorize)
  decision = _verdict_submit(body)
  item_key = reviews.key(decision.model_dump())
  async with chat_queue.get_transition_lock(f"review-outcome:{row.id}"):
    run_authority()
    original = next((t for t in row.targets_json if reviews.key(t) == item_key), None)
    target = reviews.effective_target(row, original) if original else None
    proposal = ((row.outcomes_json or {}).get(item_key) or {}).get("verdict_proposal") or {}
    if (target is None or target["head_sha"] != body.head_sha or proposal.get("id") != body.proposal_id
        or proposal.get("head_sha") != body.head_sha or verdict_identity(row, proposal) != identity):
      raise HTTPException(409, VERDICT_CHANGED)
    receipt = await verdicts.submit(db, row, item_key, target, body.proposal_id, gh=gh, cwd=cwd,
                                    authorize=run_authority, event=body.event)
  db.refresh(row)
  result = {"run": _run_view(db, row), "verdict": receipt}
  if (receipt.get("state") == "posted" and receipt.get("event") == "APPROVE"
      and row.mode == "review_merge" and not _merge_attempted(row.outcomes_json[item_key])):
    result["next"] = _merge_resume_note({**original, "head_sha": target["head_sha"]})
  return result


async def _chat_action_sheet(db, principal, action, body) -> dict:
  """What the card says for this exact request, with the identity it pins."""
  from app.routes import contribution_owner_grants as sheets
  if action == "respond-post":
    return await sheets.describe_chat_respond_post(db, principal, body)
  if action == "follow":
    return await sheets.describe_chat_follow(db, principal, body)
  if action == "publish":
    return await sheets.describe_chat_publish(db, principal, body)
  if action in ("post-findings", "held-verdict"):
    row = _verdict_run(db, principal, body.run_id)
    ask = sheets.Ask(db, principal, None, {"run_id": row.id}, body)
    if action == "post-findings":
      return await sheets._describe_post_findings(ask, chat_approval=True)
    return await sheets.describe_chat_held_verdict(ask)
  if action == "verdict":
    row = _verdict_run(db, principal, body.run_id)
    ask = sheets.Ask(db, principal, None, {"run_id": row.id}, _verdict_submit(body))
    return await sheets._describe_verdict(ask, chat_approval=True)
  if action in ("repair-push", "repair-scope"):
    row = _chat_run(db, principal, body.run_id)
    ask = sheets.Ask(db, principal, None, {"run_id": row.id},
                     _repair_decision(body) if action == "repair-push" else _scope_request(body))
    describe = sheets._describe_repair if action == "repair-push" else sheets._describe_repair_scope
    return await describe(ask, chat_approval=True)
  ask = sheets.Ask(db, principal, 0, {}, body)
  if action == "merge":
    return await sheets._describe_merge(ask, chat_approval=True)
  return await sheets._describe_status(ask, action, chat_approval=True)


# A cited owner message approves a merge or an opening for review only on the
# owner's own pull request, with conditions the server checks itself (they are
# what an owner's standing "merge my own PRs once reviewed" asks for):
CITED_NOT_OWN_PULL = ("A cited message approves a merge or opening for review only of a pull request the "
                      "connected GitHub account authored. Ask with the approval card.")
CITED_CHECKS_NOT_GREEN = ("Every check on this exact head must have passed (none registered is not enough) "
                          "before a cited message can merge it. Wait for them, or ask with the approval card.")
CITED_NOT_REVIEWED = ("This pull request is in this conversation's review run, and its exact head and live "
                      "base have no independent all-clear there. Get a fresh independent review first.")
CITED_BASE_MOVED = ("The target branch moved since the independent review, so a cited message does not "
                    "cover this version. Get a fresh independent review against the new base.")
CITED_ACCOUNT_CHANGED = "The connected GitHub account is not the one the review run names. Nothing was sent."
CITED_CONDITIONED = ("merge", "ready")


def _all_clear_receipt(item: dict, target: dict) -> dict:
  """The run's independent all-clear receipt for the exact head and base, still its reviewer's latest."""
  # A private receipt (a review-only revision's) is never action evidence.
  receipts = item.get("independent_reviews", [])
  receipt = next((r for r in receipts if r.get("id") == item.get("independent_receipt_id")
                  and not reviews.is_private_review(r)), None)
  latest = next((r for r in reversed(receipts)
                 if receipt and r.get("delegation_id") == receipt.get("delegation_id")), None)
  if (item.get("state") != "all_clear" or item.get("head_sha") != target["head_sha"]
      or receipt is None or latest is not receipt
      or receipt.get("state") != "all_clear" or receipt.get("tests_passed") is not True
      or receipt.get("head_sha") != target["head_sha"] or receipt.get("base_sha") != target["base_sha"]):
    raise HTTPException(403, CITED_NOT_REVIEWED)
  return receipt


def _chat_runs_naming(db, principal, body) -> list:
  """The review runs this conversation owns that name this PR, newest first."""
  wanted = reviews.key(body.model_dump())
  runs = db.query(models.ContributionReviewRun).filter_by(
    owner_id=principal.owner.id, chat_id=principal.chat_id).order_by(
      models.ContributionReviewRun.created_at.desc()).all()
  return [run for run in runs if any(reviews.key(t) == wanted for t in run.targets_json or [])]


def _chat_run_item(db, principal, body):
  """The newest review run this conversation owns that names this PR, or None."""
  return next(iter(_chat_runs_naming(db, principal, body)), None)


def _run_evidence(db, principal, body) -> dict | None:
  """For a PR in this conversation's review run: its all-clear receipt on the exact head and base."""
  run = _chat_run_item(db, principal, body)
  if run is None:
    return None
  db.refresh(run)
  original = next(t for t in run.targets_json if reviews.key(t) == reviews.key(body.model_dump()))
  target = reviews.effective_target(run, original)
  if target["head_sha"] != body.head_sha:
    raise HTTPException(403, CITED_NOT_REVIEWED)
  receipt = _all_clear_receipt((run.outcomes_json or {}).get(reviews.key(original), {}), target)
  return {"review_run_id": run.id, "github_actor_id": run.github_actor_id,
          "independent_receipt_id": receipt["id"], "base_sha": receipt["base_sha"]}


def _require_green(checks: dict, head_sha: str) -> None:
  """Every check on the head has passed; none registered yet is not enough."""
  commits = (checks.get("commits") or {}).get("nodes") or []
  rollup = (commits[0].get("commit") or {}).get("statusCheckRollup") if len(commits) == 1 else None
  if checks.get("headRefOid") != head_sha or not rollup or rollup.get("state") != "SUCCESS":
    raise HTTPException(403, CITED_CHECKS_NOT_GREEN)


def _read_cited_facts(gh, cwd, body, action) -> dict:
  """GitHub now: the connected account, the PR's author, its target-branch tip, and for a merge its checks."""
  try:
    actor = direct_merge._read_object(gh, cwd, "user")
    repo = direct_merge._read_object(gh, cwd, f"repos/{body.repo}")
    pull = direct_merge._read_object(gh, cwd, f"repos/{body.repo}/pulls/{body.number}")
    if (pull.get("head") or {}).get("sha") != body.head_sha:
      raise HTTPException(409, direct_merge.CHANGED)
    target = direct_merge._merge_target(gh, cwd, body, repo, pull)
    checks = reviews.pull_checks(gh, cwd, target) if action == "merge" else None
  except direct_merge._READ_FAILURES as exc:
    raise HTTPException(404, direct_merge.UNREADABLE) from exc
  return {"actor_id": actor.get("id"), "author_id": (pull.get("user") or {}).get("id"),
          "base_sha": target["base_sha"], "checks": checks}


def _check_cited_facts(facts: dict, evidence: dict | None, action: str, head_sha: str) -> None:
  if not facts["actor_id"] or str(facts["author_id"]) != str(facts["actor_id"]):
    raise HTTPException(403, CITED_NOT_OWN_PULL)
  if evidence is not None:
    if str(evidence["github_actor_id"]) != str(facts["actor_id"]):
      raise HTTPException(403, CITED_ACCOUNT_CHANGED)
    if facts["base_sha"] != evidence["base_sha"]:
      raise HTTPException(403, CITED_BASE_MOVED)
  if action == "merge":
    _require_green(facts["checks"], head_sha)


async def _cited_conditions(db, principal, action, body) -> tuple[dict, object] | None:
  """Check what a cited message needs for a merge or opening for review; the run evidence, if any.

  Own PR (the author is the connected account); for a merge, every check on
  the exact head passed; and for a PR in this conversation's review run, an
  independent all-clear on its exact head and the live base. Other actions
  approved by a message keep the card's guards. Returns the run evidence
  ({} outside a run) and the connected account's id.
  """
  if action not in CITED_CONDITIONED:
    return None
  evidence = _run_evidence(db, principal, body)
  facts = await asyncio.to_thread(_read_cited_facts, _gh, Path(get_settings().data_dir) / "platform", body, action)  # unsettled: read-only (GitHub account, pull request, base tip and checks)
  _check_cited_facts(facts, evidence, action, body.head_sha)
  return evidence or {}, facts["actor_id"]


def _cited_merge_guard(evidence: dict, head_sha: str, actor_id):
  """The same conditions on the facts the merge itself reads, pinning a reviewed base."""
  def guard(target, pull, checks):
    _check_cited_facts({"actor_id": actor_id, "author_id": (pull.get("user") or {}).get("id"),
                        "base_sha": target["base_sha"], "checks": checks},
                       evidence or None, "merge", head_sha)
  return guard


async def _apply_chat_action(db, principal, approval_id, action, body, identity, authorize, gh,
                             owner_message=None, merge_guard=None) -> dict:
  """Spend an approval through the guarded path the owner's own button uses.

  The approval is an answered card or, with ``owner_message``, the owner's own
  cited chat message; a repair's saved receipt names whichever it was.
  """
  cwd = Path(get_settings().data_dir) / "platform"
  if action == "respond-post":
    from app.routes import contribution_owner_grants as sheets
    return await sheets.grant_chat_respond_post(db, principal, body, identity, authorize)
  if action == "follow":
    from app.routes import contribution_owner_grants as sheets
    return await sheets.follow_from_chat(db, principal, body, identity, authorize)
  if action == "publish":
    from app.routes import contribution_owner_grants as sheets
    return await sheets.grant_chat_publish(db, principal, body, identity, authorize)
  if action == "post-findings":
    return await _post_chat_findings(db, principal, body, identity, authorize, gh, cwd)
  if action == "held-verdict":
    return await _held_from_chat(db, principal, body, identity, authorize, gh, cwd)
  if action == "verdict":
    return await _submit_chat_verdict(db, principal, body, identity, authorize, gh, cwd)
  if action in ("repair-push", "repair-scope"):
    row = _chat_run(db, principal, body.run_id)

    def run_authority():
      authorize()
      _parent(db, row, principal)

    approval = {"source": "chat", "chat_id": principal.chat_id, "approval_id": approval_id,
                **({"owner_message": owner_message} if owner_message else {})}
    if action == "repair-scope":
      if scope_identity(row) != identity:
        raise HTTPException(409, "The review run or its GitHub account changed. Nothing was recorded.")
      return await _amend_repair_scope(db, row, _scope_request(body), approval, run_authority)
    async with chat_queue.get_transition_lock(f"review-outcome:{row.id}"):
      run_authority()
      original, target, attempt = _proposed_repair(row, _repair_decision(body))
      if repair_identity(row, attempt) != identity:
        raise HTTPException(409, "The proposed repair or its GitHub account changed. Nothing was pushed.")
      blocked = await _push_repair_once(db, row, target, attempt, cwd,
        authority=_RunAuthority(run_authority, principal.run_id, row.chat_id), approval=approval)
      return await _repair_decided(db, row, original, target, attempt, blocked)
  pr_job = partial(_chat_status_job, db, principal.owner.id, body.repo, body.number)
  if action == "merge":
    return await direct_merge.merge_exact_pull(gh, cwd, body, authorize, db, principal.owner.id,
                                               pr_job=pr_job, expected_identity=identity, guard=merge_guard)
  return await pull_status.change_pull_status(gh, cwd, action, body, authorize,
                                              expected_identity=identity, pr_job=pr_job)


PUBLISH_CARD_NOT_READ = (
  "The owner's words publish only what its card already showed them, unchanged, before they wrote. Ask without "
  "owner_message; once the card is shown, their tick or a message they type then approves it. If the open card no "
  "longer matches the prepared version, withdraw it first. Nothing was sent.")


TICK_NEEDED = ("The owner's words no longer approve this action, only the tick on its card. Ask again without "
               "owner_message. Nothing was sent.")


def _answers_shown_card(card: models.OwnerInputRequest | None, cited: dict, identity: dict) -> bool:
  """Whether the cited words can approve the publication ``card`` shows: a message, or words typed on that card
  itself, from after it was shown and any "Not now" on it, while it is open and pins exactly what would be sent."""
  if card is None or card.shown_revision != card.revision or card.spec_json.get("github_identity") != identity:
    return False
  if cited.get("request_id") not in (None, card.id):
    return False
  # A card that needs its tick: also every one saved before showing and "Not now" were timed.
  if owner_input_requests.typed_words_route(card.spec_json) != "cite":
    return False
  # A reply typed on the card touches it just before the reply is stamped.
  return card.updated_at < datetime.fromisoformat(cited["typed_at"].removesuffix("Z"))


def _asks_exactly(spec: dict, action: str, body) -> bool:
  """Whether an agent's card names exactly this guarded action in its work_key, and nothing beyond its four facts."""
  wanted = {"action": action, "repo": str(getattr(body, "repo", "")).lower(),
            "number": getattr(body, "number", None), "head_sha": getattr(body, "head_sha", None)}
  return (owner_input_requests.pr_action_of(spec.get("work_key")) == wanted
          and set(body.model_dump(exclude_none=True)) == set(PullIdentity.model_fields))


WRITTEN_CARD_ANSWER = ("The owner wrote that on your own card for this action, which it settles too: add answer to "
                       "owner_message, the exact label of the option their words chose. If they declined, take no "
                       "action and withdraw the card. Nothing was sent.")


def _written_card(db, intent: ChatStatusIntent, body, cited: dict | None):
  """(card, chosen option's id) when the cited words were written on an agent's own open card for exactly this
  action: that card is answered too, by the option the agent names (an agent orders its own options)."""
  card = db.get(models.OwnerInputRequest, cited["request_id"]) if cited and cited.get("request_id") else None
  if card is None or card.status != "open" or not _asks_exactly(card.spec_json or {}, intent.action, body):
    return None
  chosen = owner_input_requests.option_id(card.spec_json, intent.owner_message.answer)
  if chosen is None:
    raise HTTPException(422, WRITTEN_CARD_ANSWER)
  return card, chosen


def _settle_written_card(db, written, cited: dict, read_at) -> None:
  """Answer that card in the caller's transaction, unless the owner wrote on it again since ``read_at``."""
  if written is None:
    return
  card, chosen = written
  if not owner_input_requests.stage_answered(
      db, card, {**_owner_message_answer(cited), "selected": [chosen]}, revision=cited["revision"],
      by=owner_input_requests.OWNER_MESSAGE_ANSWER, unchanged_since=read_at):
    db.rollback()
    raise HTTPException(409, owner_typed_messages.NEWER_CARD_REPLY)


@router.post("/api/github/pulls/status-approval", dependencies=[Depends(reject_cross_site)])
async def ask_chat_status_approval(intent: ChatStatusIntent, db: Session = Depends(get_db),
                                   principal: Principal = Depends(get_agent_run_principal)):
  """Ask the owner with platform-written, exact-scope words; never an agent label.

  With ``owner_message`` the owner already approved in this conversation:
  the cited message's provenance is verified (owner_typed_messages.verify),
  and for a merge or opening for review the server's own conditions too
  (``_cited_conditions``: own PR, green checks for a merge, an independent
  all-clear in this conversation's review run). The approval is then saved
  answered by it, with a visible record in the chat and no card; the same
  one-use apply spends it (github-workflows, "Chat-approved actions"). A
  publication counts it only once its own card was shown (``_answers_shown_card``).
  """
  # A set card has no proof of the owner's own session, so a conversation an app created cannot use one.
  asks = "set-card" if intent.set_card is not None else intent.allows
  _chat_status_actor(db, principal, asks)
  body = _chat_status_payload(intent)
  # The same live reads that build the owner-tap sheet.
  sheet = await _chat_action_sheet(db, principal, intent.action, body)
  binding = _chat_status_binding(intent, body)
  key = "pr-status-" + binding
  # This is deliberately not the agent-editable approval path. The note and
  # every recipient appear in full, exactly as they will be sent.
  spec = {"kind": "approval", "prompt": sheet["headline"],
          "context": sheet["context"],
          "options": [{"label": "Approve this exact action"}, {"label": "Not now"}],
          "work_key": f"pr-status:{binding}"}
  # normalize_spec's ordinary context cap is for agent prose. The server
  # supplies this text from the guarded sheet, including a 1000-char note.
  from app.agent_work_claims import claim_work
  async with chat_queue.get_transition_lock(f"pr-status-ask:{binding}"):
    _chat_status_actor(db, principal, asks)
    # Read before the words are checked: a reply the owner types on that card meanwhile changes it.
    replied = (db.get(models.OwnerInputRequest, intent.owner_message.request_id)
               if intent.owner_message is not None and intent.owner_message.request_id else None)
    read_at = replied.updated_at if replied is not None else None
    cited = (owner_typed_messages.verify(db, principal, intent.owner_message)
             if intent.owner_message is not None else None)
    written = _written_card(db, intent, body, cited)
    if cited is not None:
      # Refused here, before anything is saved, when the message cannot cover it.
      await _cited_conditions(db, principal, intent.action, body)
    covered = None
    if intent.set_card is not None:
      # The card covers this step only while live, for a ticked pull request, with the account it was approved
      # with; a merge also needs its own conditions, read now, before anything is saved.
      covered = pull_set_approval.require_step(db, principal.chat_id, intent.set_card, body.repo, body.number,
                                               sheet["identity"].get("actor_id"))
      if intent.action == "merge":
        await pull_set_approval.merge_conditions(db, principal, body)
    # Who already answered: the owner's cited message, or their set card.
    settled = ((owner_input_requests.OWNER_MESSAGE_ANSWER, _owner_message_answer(cited)) if cited is not None
               else (pull_set_approval.STEP_ANSWER, pull_set_approval.step_answer(covered)) if covered else None)
    existing = owner_input_requests.open_request_by_key(db, principal.chat_id, key)
    if cited is not None and intent.action == "publish" and not _answers_shown_card(existing, cited, sheet["identity"]):
      raise HTTPException(403, PUBLISH_CARD_NOT_READ)
    if existing is not None:
      if settled is None:
        return {"approval_id": existing.id, "state": "waiting_for_owner", "work_key": spec["work_key"]}
      # The owner already said yes in chat or on their set card: that settles the open card.
      if not owner_input_requests.stage_answered(
          db, existing, settled[1], revision=existing.revision, by=settled[0],
          unchanged_since=read_at if existing is replied else None):
        db.rollback()
        raise HTTPException(409, "The open approval changed. Ask again.")
      if cited is not None:
        owner_input_requests.stage_owner_message_record(db, existing, cited)
        _settle_written_card(db, written, cited, read_at)
      db.commit()
      return _approved_by_message(existing.id, spec, cited) if cited is not None else _approved_by_set_card(
        existing.id, spec, covered)
    try:
      normalized = owner_input_requests.normalize_spec({**spec, "context": None})
      normalized["context"] = spec["context"]
      if sheet["changes"]:
        normalized["changes"] = sheet["changes"]
      if sheet.get("links"):
        normalized["links"] = sheet["links"]
      normalized["github_identity"] = sheet["identity"]
      normalized["platform_status"] = binding
      normalized["tick_only"] = intent.tick_only
      owner_input_requests.require_can_add(db, principal.chat_id, normalized)
      claim = claim_work(db, owner_id=principal.owner.id, chat_id=principal.chat_id,
                         run_id=principal.run_id, work_key=spec["work_key"], summary=spec["prompt"])
    except ValueError as exc:
      raise HTTPException(409, str(exc)) from exc
    if claim["state"] in {"completed", "held_by_peer"}:
      return claim
    normalized["acquisition"] = claim["acquisition_id"]
    row = models.OwnerInputRequest(id=str(uuid.uuid4()), chat_id=principal.chat_id,
      goal_id=claim["owner_goal_id"], created_by_run_id=principal.run_id, key=key, revision=1,
      spec_json=normalized, blocks_json={}, status="open")
    if settled is not None:
      # Saved already answered by the owner's message or set card: no card is
      # shown, and the same one-use apply below spends it.
      row.status, row.answer_json, row.answered_revision = "answered", settled[1], 1
      row.answered_by, row.answered_at = settled[0], now_naive_utc()
    db.add(row)
    if cited is not None:
      db.flush()
      owner_input_requests.stage_owner_message_record(db, row, cited)
      _settle_written_card(db, written, cited, read_at)
    db.commit()
    if cited is not None:
      return _approved_by_message(row.id, spec, cited)
    if covered is not None:
      return _approved_by_set_card(row.id, spec, covered)
    return {"approval_id": row.id, "state": "waiting_for_owner", "work_key": spec["work_key"]}


def _owner_message_answer(cited: dict) -> dict:
  return {"selected": ["0"], "owner_message": cited}


def _approved_by_message(approval_id: str, spec: dict, cited: dict) -> dict:
  return {"approval_id": approval_id, "state": "approved_by_owner_message",
          "work_key": spec["work_key"], "owner_message": cited}


def _approved_by_set_card(approval_id: str, spec: dict, covered: dict) -> dict:
  return {"approval_id": approval_id, "state": "approved_by_set_card",
          "work_key": spec["work_key"], "set_card": covered["id"]}


def _recheck_owner_message(db, principal, cited) -> None:
  """The cited message still verifies and still has the words it was approved with."""
  ref = {"request_id": cited["request_id"]} if cited.get("request_id") else {"cid": cited["cid"]}
  again = owner_typed_messages.verify(db, principal, OwnerMessageCitation(chat_id=cited["chat_id"], **ref))
  if again["content_sha256"] != cited["content_sha256"]:
    raise HTTPException(403, owner_typed_messages.NOT_OWNER_TYPED)


def chat_status_pr_job(db, owner_id, repo, number) -> dict | None:
  """The agent job a chat-approved merge or status change asks about.

  A standalone chat acts outside any single app, so Respond jobs count
  regardless of which Contribute installation owns their chat. Only an agent
  asks for a chat status approval, so the job names its holder.
  """
  review = _pr_job(db, owner_id, repo, number, name_holder=True)
  if review and review["state"] != "stalled":
    return review
  respond = next(iter(_respond_chats(db, None, pull=(repo.lower(), number))), None)
  return _named_respond({"kind": "respond", **respond}) if respond else review


@asynccontextmanager
async def _chat_status_job(db, owner_id, repo, number):
  async with _pr_job_held(db, owner_id, repo, number, name_holder=True):
    yield lambda: chat_status_pr_job(db, owner_id, repo, number)


@router.post("/api/github/pulls/status-approval/{approval_id}/apply",
             dependencies=[Depends(reject_cross_site)])
async def apply_chat_status_approval(approval_id: str, intent: ChatStatusIntent,
                                     db: Session = Depends(get_db),
                                     principal: Principal = Depends(get_agent_run_principal)):
  """Spend an owner's exact yes before any GitHub write; unknown effects are never replayed.

  When the action fails and it is certain that nothing was sent to GitHub, the
  spend is handed back (``approval: "unspent"``), so the owner need not approve
  the same action twice. A request GitHub received stays spent, even one it
  refused.
  """
  _chat_status_actor(db, principal, intent.allows)
  body = _chat_status_payload(intent)
  binding = _chat_status_binding(intent, body)
  row = db.query(models.OwnerInputRequest).filter_by(id=approval_id, chat_id=principal.chat_id).first()
  if row is None or not status_approval_answered(row, binding):
    raise HTTPException(403, "The owner has not approved this exact status change.")
  cited = None
  if row.answered_by == owner_input_requests.OWNER_MESSAGE_ANSWER:
    cited = (row.answer_json or {}).get("owner_message")
    if not isinstance(cited, dict):
      raise HTTPException(403, "The owner has not approved this exact status change.")
    if intent.tick_only:  # saved before this action needed its tick
      raise HTTPException(403, TICK_NEEDED)
  set_card = pull_set_approval.step_card(row)
  pinned_actor = (row.spec_json.get("github_identity") or {}).get("actor_id")
  if set_card is not None:
    pull_set_approval.require_step(db, principal.chat_id, set_card["id"], body.repo, body.number, pinned_actor)
  # A cited message's own conditions (merge and ready), and a set card's merge conditions, are read from GitHub
  # before the burn, so a refusal leaves the approval unspent; the merge checks them again on its own read.
  checked = (await _cited_conditions(db, principal, intent.action, body) if cited is not None
             else await pull_set_approval.merge_conditions(db, principal, body)
             if set_card is not None and intent.action == "merge" else None)
  evidence = checked[0] if checked else None

  # A released or transferred claim cannot carry consent into another acquisition.
  def authorize():
    _chat_status_actor(db, principal, intent.allows)
    if cited is not None:
      # A deleted or rewritten message withdraws the approval it gave.
      _recheck_owner_message(db, principal, cited)
    if set_card is not None:
      # A Stop, a newer card or the card's end withdraws it, up to the write.
      pull_set_approval.require_step(db, principal.chat_id, set_card["id"], body.repo, body.number, pinned_actor)
    if (evidence and _run_evidence(db, principal, body) != evidence
        or set_card is not None and checked and pull_set_approval.open_findings(db, principal, body) != checked[2]):
      raise HTTPException(409, "The review evidence changed. Nothing was sent.")
    released = status_approval_released(db, principal.owner.id, row)
    if released:
      raise HTTPException(409, released)
  authorize()
  # Spent before the action, so a concurrent or lost-response apply can never
  # start a second write; only this call may hand it back, below.
  burned = owner_input_requests.stage_approval_spent(db, row)
  db.commit()
  if not burned:
    raise HTTPException(409, "This approval was already spent; never repeat an uncertain effect.")
  merge_guard = (pull_set_approval.merge_guard(evidence, body, checked[1], checked[2])
                 if checked and set_card is not None and intent.action == "merge"
                 else _cited_merge_guard(evidence, body.head_sha, checked[1])
                 if checked and intent.action == "merge" else None)
  watch = WriteWatch(_gh)
  try:
    result = await _apply_chat_action(db, principal, approval_id, intent.action, body,
                                      row.spec_json["github_identity"], authorize, watch, owner_message=cited,
                                      merge_guard=merge_guard)
  except Exception as exc:  # never a cancellation: its work may still be running
    db.rollback()
    # 502 is the action's own word that its write may have landed: always believed.
    unconfirmed = isinstance(exc, HTTPException) and exc.status_code == 502
    if unconfirmed or not _hand_back(db, row, intent.action, body, watch, authorize):
      raise
    if not isinstance(exc, HTTPException):
      _log.exception("Chat-approved %s failed before anything was sent", intent.action)
      raise HTTPException(503, f"The action failed before it reached GitHub. {APPROVAL_STANDS}") from exc
    detail = ({**exc.detail, "approval": "unspent"} if isinstance(exc.detail, dict)
              else f"{exc.detail} {APPROVAL_STANDS}")
    raise HTTPException(exc.status_code, detail, headers=exc.headers) from exc
  if intent.action == "repair-push" and _hand_back(db, row, intent.action, body, watch, authorize):
    result = {**result, "approval": "unspent"}
  if set_card is not None and isinstance(result, dict) and result.get("state") in ("merged", "queued"):
    pull_set_approval.note_merge(db, set_card["id"], body.repo, body.number, result["state"])
  return {**result, "owner_message": cited} if cited is not None and isinstance(result, dict) else result


def status_approval_answered(row, binding: str) -> bool:
  """Whether a status card holds the owner's current yes to exactly the request ``binding`` names."""
  return owner_input_requests.owner_approved(row) and (row.spec_json or {}).get("platform_status") == binding


def status_approval_released(db, owner_id, row) -> str | None:
  """Why a status card no longer carries its chat's consent: a later request for the same action in that chat,
  or the work claim it was asked under released, completed or held elsewhere; None while it does."""
  newest = db.query(models.OwnerInputRequest.id).filter_by(chat_id=row.chat_id, key=row.key).order_by(
    models.OwnerInputRequest.created_at.desc(), models.OwnerInputRequest.id.desc()).first()
  if not newest or newest.id != row.id:
    return "A later request superseded this approval."
  if not db.query(models.AgentWorkClaim.id).filter_by(
      owner_id=owner_id, owner_chat_id=row.chat_id, work_key=row.spec_json["work_key"],
      acquisition_id=row.spec_json["acquisition"], released_at=None, completed_at=None).first():
    return "This status approval's work is no longer held by this chat."
  return None


@router.post("/api/github/pulls/set-approval", dependencies=[Depends(reject_cross_site)])
async def ask_pull_set_approval(body: pull_set_approval.PullSetAsk, db: Session = Depends(get_db),
                                principal: Principal = Depends(get_agent_run_principal)):
  """Ask the owner, on one platform-written card, to let this conversation get several of their own pull requests
  merged (pull_set_approval). Returns ``{card_id, state: "waiting_for_owner"}``; the owner ticks it in this chat.
  Each step it covers is then asked at status-approval with ``set_card`` and applied as usual."""
  return await pull_set_approval.ask(db, principal, body)


@router.get("/api/github/pulls/set-approval/{card_id}")
async def read_pull_set_approval(card_id: str, db: Session = Depends(get_db),
                                 principal: Principal = Depends(get_principal)):
  """A set card as its record shows it: each pull request's state, whether it is live, why it ended."""
  if principal.scope != "owner" or principal.app_id is not None or acts_for_guest(principal):
    raise HTTPException(403, "Only the owner and their agents read a set card.")
  return await pull_set_approval.read_view(db, card_id, chat_id=principal.chat_id)


@router.post("/api/github/pulls/set-approval/{card_id}/stop", dependencies=[Depends(reject_cross_site)])
async def stop_pull_set_approval(card_id: str, db: Session = Depends(get_db),
                                 principal: Principal = Depends(get_principal)):
  """The owner's Stop on a set card: nothing more is allowed under it. Idempotent; only their own session.
  Its answer reads the states again: one already in GitHub's merge queue can still merge."""
  if not is_owner_typed_principal(principal):
    raise HTTPException(403, "Only you can stop a set card, from your own Möbius session.")
  pull_set_approval.stop(db, card_id)
  return await pull_set_approval.read_view(db, card_id, fresh=True)


# True for every hand-back: a cause that clears lets the same approval through, while a pull
# request or account that changed is refused again, because the approval names the old one.
APPROVAL_STANDS = ("The owner's approval is still unused, since nothing reached GitHub: apply it again once the "
                   "cause has cleared, such as a busy pull request or a failed read. If it cannot clear, or the "
                   "pull request or account changed, ask the owner again instead.")


def _chat_action_unsent(db, action: str, body, watch: WriteWatch, identity=None) -> bool:
  """Whether this apply certainly sent nothing to GitHub.

  A repair push is a Git push, so its own saved attempt answers: it is armed
  before the push, and only one still waiting for the owner's decision was
  never sent and can be pushed again. A refusal after arming drops the attempt,
  so there is nothing left to apply and the approval stays spent. A scope
  amendment sends nothing by design, and its approval is never handed back:
  the apply spends it whether or not the amendment was recorded.
  """
  if action == "repair-scope":
    return False
  if action == "respond-post":
    # The apply only mints the grant the Post helper spends; once one exists the helper may have posted.
    from app.routes import contribution_owner_grants as sheets
    return watch.close_unsent() and isinstance(identity, dict) and sheets.respond_grant_unused(db, identity)
  if action == "follow":
    # The grant is the effect: once it is written as asked, rounds may push under it.
    from app.routes import contribution_owner_grants as sheets
    return watch.close_unsent() and sheets.follow_unwritten(db, body)
  if action == "publish":
    # The apply only mints the grant the publish route spends; once one exists the publication may have gone out.
    from app.routes import contribution_owner_grants as sheets
    return watch.close_unsent() and isinstance(identity, dict) and sheets.publish_grant_unused(db, identity)
  if action in ("post-findings", "held-verdict"):
    run = db.get(models.ContributionReviewRun, body.run_id, populate_existing=True)
    item = ((run.outcomes_json if run else None) or {}).get(reviews.key(body.model_dump())) or {}
    if action == "held-verdict":
      # Proposing sends nothing; once the proposal is saved its card has nothing left to apply.
      return watch.close_unsent() and not item.get("verdict_proposal")
    # A post still postable (refused before dispatch, or never started) certainly sent nothing.
    return (watch.close_unsent()
            and (item.get("public_review") or {}).get("state") not in post_findings.HELD_RECEIPTS)
  if action == "verdict":
    # A proposal that left `proposed` cannot be submitted again, so its card has nothing left to apply.
    run = db.get(models.ContributionReviewRun, body.run_id, populate_existing=True)
    item = ((run.outcomes_json if run else None) or {}).get(reviews.key(body.model_dump())) or {}
    proposal = item.get("verdict_proposal") or {}
    return (watch.close_unsent() and proposal.get("id") == body.proposal_id
            and proposal.get("state") == "proposed")
  if action != "repair-push":
    return watch.close_unsent()
  run = db.get(models.ContributionReviewRun, body.run_id, populate_existing=True)
  states = [attempt.get("state") for item in ((run.outcomes_json if run else None) or {}).values()
            for attempt in item.get("repair_attempts", []) if attempt.get("id") == body.attempt_id]
  return states == [reviews.REPAIR_PROPOSED]


def _hand_back(db, row, action: str, body, watch: WriteWatch, authorize) -> bool:
  """Undo this apply's spend when nothing was sent and the approval itself still holds.

  A withdrawn, replaced or released approval stays spent. The next apply
  re-proves every binding. Whether anything was sent is read from the watch
  over the ``gh`` this apply handed the action, so an action must reach GitHub
  only through it.
  """
  if not _chat_action_unsent(db, action, body, watch, (row.spec_json or {}).get("github_identity")):
    return False
  try:
    authorize()
  except HTTPException:
    return False
  updated = db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.id == row.id, models.OwnerInputRequest.status == "answered",
    models.OwnerInputRequest.outcome_json.is_not(None)).update(
      # SQL NULL, which the spend's `is_(None)` matches; a bare None would store JSON null.
      {models.OwnerInputRequest.outcome_json: null()}, synchronize_session=False)
  db.commit()
  if updated == 1:
    _log.info("Handed back the owner's approval %s for %s: nothing was sent to GitHub", row.id, action)
  return updated == 1


@router.post(APP_PREFIX + "/{app_id}/pulls/ready",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def mark_pull_ready_now(app_id: int, body: PullStatusChange, db: Session = Depends(get_db),
                              principal: Principal = Depends(get_principal)):
  """The owner's own Open for review of their draft (the PR machine's open_for_review)."""
  return await _owner_status_change(app_id, "ready", body, db, principal)


@router.post(APP_PREFIX + "/{app_id}/pulls/draft",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def back_to_draft_now(app_id: int, body: PullStatusChange, db: Session = Depends(get_db),
                            principal: Principal = Depends(get_principal)):
  """The owner's own Back to draft of their open pull request (back_to_draft)."""
  return await _owner_status_change(app_id, "draft", body, db, principal)


@router.post(APP_PREFIX + "/{app_id}/pulls/close",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def close_pull_now(app_id: int, body: PullStatusChange, db: Session = Depends(get_db),
                         principal: Principal = Depends(get_principal)):
  """The owner's own Close, unmerged (close): their own PR, or one they can write to."""
  return await _owner_status_change(app_id, "close", body, db, principal)


@router.post(APP_PREFIX + "/{app_id}/pulls/request-review",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def request_review_now(app_id: int, body: ReviewerRequest, db: Session = Depends(get_db),
                             principal: Principal = Depends(get_principal)):
  """The owner's own Request review (request_review): GitHub's review request to people they pick, who need not have reviewed."""
  return await _owner_status_change(app_id, "request-review", body, db, principal)


@router.post(APP_PREFIX + "/{app_id}/pulls/request-reviewers",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def request_rereview_now(app_id: int, body: ReviewerRequest, db: Session = Depends(get_db),
                               principal: Principal = Depends(get_principal)):
  """The owner's own Ask for re-review (ask_rereview), only of people whose review is of an older version."""
  return await _owner_status_change(app_id, "request-reviewers", body, db, principal)


@router.post(APP_PREFIX + "/{app_id}/pulls/ask-approval",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def ask_approval_now(app_id: int, body: ApprovalRequest, db: Session = Depends(get_db),
                           principal: Principal = Depends(get_principal)):
  """The owner's own Ask for approval (ask_approval): one short note on the PR, only to people who looked again."""
  return await _owner_status_change(app_id, "ask-approval", body, db, principal)


@router.post("/api/github/review-runs/{run_id}/stop",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def core_stop_review(run_id: str, db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  return await stop_review(None, run_id, db, principal)


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/observe",
             dependencies=[Depends(reject_cross_site)])
async def observe_review(app_id: int | None, run_id: str, db: Session = Depends(get_db),
                          principal: Principal = Depends(get_principal)):
  """Read-only GitHub reconciliation: never starts agents or public actions.

  The existing durable Wait owner may call this after resumption. It also
  settles lost receipts while a chat is stopped without reviving that chat.
  """
  if app_id is not None:
    _authorize_context(db, app_id, principal)
    foreign_core = db.query(models.ContributionReviewRun.id).filter_by(
      id=run_id, app_id=None, owner_id=principal.owner.id).first()
    if foreign_core:
      raise HTTPException(403, {"code": "details_in_owning_chat",
        "message": "Open the owning conversation to observe this core review run."})
  row = _row(db, app_id, run_id, principal)
  cwd = Path(get_settings().data_dir) / "platform"
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    db.refresh(row)
    for original in row.targets_json:
      previous = row.outcomes_json.get(reviews.key(original), {})
      receipt = previous.get("public_review") or {}
      if receipt.get("state") in {"posting", "unknown"}:
        observed = await asyncio.to_thread(public.reconcile_review, _gh, cwd, original, receipt, row.github_actor_id)  # unsettled: read-only (public review receipt observation)
        reviews.save_effect_outcome(db, row, reviews.key(original), {**previous, "public_review": observed})
        continue
      verdict = previous.get("verdict_proposal") or {}
      if verdict.get("state") in {"posting", "unknown"}:
        read_at = time.time()
        review, complete = await asyncio.to_thread(public.find_review, _gh, cwd, {**original, "head_sha": verdict["head_sha"]},  # unsettled: read-only (verdict receipt observation)
                                                   verdict, row.github_actor_id, verdict["event"])
        verdicts.settle_observed(db, row, reviews.key(original), verdict, review, complete_scan=complete, read_at=read_at)
        previous = row.outcomes_json.get(reviews.key(original), {})
      pending = next((a for a in previous.get("repair_attempts", [])
                      if a.get("state") in {"pushing", "push_unknown"}), None)
      if pending:
        if not await repair_actions.reconcile_push(db, row, original, pending, gh=_gh, cwd=cwd):
          repair_actions.escalate_unconfirmed_push(db, row, original, pending)
          continue
        previous = row.outcomes_json[reviews.key(original)]
      attempt = previous.get("ready_attempt")
      if attempt and attempt.get("state") in {"attempting", "unknown"}:
        if await _reconcile_ready_attempt(db, row, reviews.key(original), attempt, cwd):
          continue
        previous = row.outcomes_json[reviews.key(original)]
      if not _merge_attempted(previous):
        continue
      try:
        target = reviews.effective_target(row, original)
      except HTTPException:
        continue  # An ambiguous receipt chain needs the owner; observe the others.
      read_at = time.time()
      try:
        _repo, pull = await asyncio.to_thread(reviews.current_pull, _gh, cwd, target)  # unsettled: read-only (GitHub API reads)
      except HTTPException:
        # The selection no longer matches, but the same PR at a later head can
        # prove the head-pinned attempt can no longer land (see later_pull_fact).
        read_at = time.time()
        pull = await asyncio.to_thread(reviews.selected_pull, _gh, cwd, target)  # unsettled: read-only (GitHub API reads)
        fact = pull and await asyncio.to_thread(reviews.later_pull_fact, _gh, cwd, target, previous, pull, read_at)  # unsettled: read-only (GitHub merge queue read)
        if fact:
          reviews.settle_merge_observation(db, row, reviews.key(original), previous, fact)
        continue
      # A PR closed unmerged at the attempted head still matches the selection.
      fact = await asyncio.to_thread(reviews.later_pull_fact, _gh, cwd, target, previous, pull, read_at)  # unsettled: read-only (GitHub merge queue read)
      if fact:
        reviews.settle_merge_observation(db, row, reviews.key(original), previous, fact)
        continue
      try:
        fact = await _observe_merge(previous, target, pull, cwd)
      except HTTPException:
        # A failed read proves no new fact; preserve evidence and attempt fence.
        continue
      reviews.settle_merge_observation(db, row, reviews.key(original), previous, fact)
    return {"run": _run_view(db, row, settle=True)}


@router.post("/api/github/review-runs/{run_id}/observe", dependencies=[Depends(reject_cross_site)])
async def core_observe_review(run_id: str, db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  return await observe_review(None, run_id, db, principal)


def _target(row, body):
  original = next((t for t in row.targets_json if reviews.key(t) == reviews.key(body.model_dump())), None)
  target = reviews.effective_target(row, original) if original else None
  if target is None or target["head_sha"] != body.head_sha:
    raise HTTPException(409, "This head has no approved selection or guarded successor receipt.")
  return target


def _private_review_target(row, body):
  """The action target, or the exact revision taken up for private review only."""
  original = next((t for t in row.targets_json if reviews.key(t) == reviews.key(body.model_dump())), None)
  private = reviews.review_only_target(row, original) if original else None
  if private is not None and private["head_sha"] == body.head_sha:
    return private
  return _target(row, body)


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/review-only-revision",
             dependencies=[Depends(reject_cross_site)])
async def take_up_review_only_revision(app_id: int | None, run_id: str, body: SelectedPR,
                                       db: Session = Depends(get_db),
                                       principal: Principal = Depends(get_agent_run_principal)):
  """Let the owning chat take up one changed PR version for private review only.

  This does not amend the selected target, create a repair successor, or grant
  any public action. Old findings and receipts stay attached to their heads.
  """
  row = _row(db, app_id, run_id, principal)
  _parent(db, row, principal)
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    await _take_up_revision(db, row, principal, body)
    return {"run": _run_view(db, row)}


async def _take_up_revision(db, row, principal, body: SelectedPR) -> None:
  """Pin the exact current revision for private review; the caller holds the review-outcome lock."""

  def current_item():
    """The selected item and its outcome, refused while a public attempt is unresolved."""
    if row.mode != "review_fix_merge":
      raise HTTPException(403, "Only a scoped review (Review, fix & merge) may take up a changed revision.")
    original = next((t for t in row.targets_json if reviews.key(t) == reviews.key(body.model_dump())), None)
    if original is None or original["base_ref"] != body.base_ref:
      raise HTTPException(409, "Only one selected PR and its selected target branch may be refreshed.")
    previous = (row.outcomes_json or {}).get(reviews.key(original), {})
    if (reviews.private_admission_fenced(previous) or reviews.ready_pending(previous)
        or (previous.get("public_review") or {}).get("state") in {"posting", "unknown"}
        or (previous.get("verdict_proposal") or {}).get("state") in {"posting", "unknown"}
        or any(a.get("state") in {"pushing", "push_unknown"}
               for a in previous.get("repair_attempts", []))):
      raise HTTPException(409, "Reconcile this item's public attempt before taking up another revision.")
    if body.head_sha == reviews.effective_target(row, original)["head_sha"]:
      raise HTTPException(409, "This is already the selected or receipted successor head.")
    return original, previous

  db.refresh(row)
  original, _ = current_item()
  # GitHub reads stay outside the conversation lock, which Stop also takes.
  cwd = Path(get_settings().data_dir) / "platform"
  _, pull = await asyncio.to_thread(reviews.moved_pull, _gh, cwd, original)  # unsettled: read-only (GitHub observation; no mutation)
  live_base = await asyncio.to_thread(reviews.base_head, _gh, cwd, original["repo"], original["base_ref"])  # unsettled: read-only (GitHub observation; no mutation)
  if pull.get("head", {}).get("sha") != body.head_sha or live_base != body.base_sha:
    raise HTTPException(409, "The requested head and base are not the current PR revision. Refresh them.")
  async with chat_queue.get_transition_lock(row.chat_id):
    db.refresh(row)
    _parent(db, row, principal)
    original, previous = current_item()
    revision = {"head_sha": body.head_sha, "base_sha": body.base_sha}
    if previous.get("review_only_revision") == revision:
      return
    history = list(previous.get("review_only_history", []))
    if previous.get("review_only_revision"):
      history.append(previous["review_only_revision"])
    reviews.save_outcome(db, row, reviews.key(original), {**previous, "review_only_revision": revision,
      "review_only_history": history[-reviews.REVIEW_ONLY_HISTORY_MAX:]}, expected=previous)


@router.post("/api/github/review-runs/{run_id}/review-only-revision",
             dependencies=[Depends(reject_cross_site)])
async def core_take_up_review_only_revision(run_id: str, body: SelectedPR,
                                            db: Session = Depends(get_db),
                                            principal: Principal = Depends(get_agent_run_principal)):
  return await take_up_review_only_revision(None, run_id, body, db, principal)


def _assert_independent_reviewer(row, child, target):
  # Trusted execution is the current delegation contract. Read-only is this
  # server-created task's instruction, not a retired execution permission mode.
  if child.scope != "write":
    raise HTTPException(403, "Legacy read-mode reviewers cannot supply new evidence. Approve a fresh review.")
  if child.parent_chat_id != row.chat_id:
    raise HTTPException(403, "This independent reviewer belongs to a different owning conversation.")
  previous = row.outcomes_json.get(reviews.key(target), {})
  step = next((s for s in previous.get("reviewer_steps", [])
    if s.get("delegation_id") == child.id and s.get("head_sha") == target["head_sha"]
    and s.get("base_sha") == target["base_sha"]), None)
  if step is None:
    earlier = next((s for s in previous.get("reviewer_steps", [])
      if s.get("delegation_id") == child.id and s.get("head_sha") == target["head_sha"]), None)
    if earlier is not None and earlier.get("base_sha") != target["base_sha"]:
      # The base advanced after this reviewer started, and only a fresh
      # reviewer may judge the new base; say so instead of a bare refusal.
      raise HTTPException(403, f"The target branch moved to {target['base_sha']} after this reviewer started "
        f"on base {earlier.get('base_sha')}, so this reviewer can no longer record evidence. Do not retry or "
        "rename the base: return your findings to the owning parent conversation, which calls /reviewers "
        "again to start a fresh reviewer for the new base.")
    raise HTTPException(403, "Only the server-registered independent reviewer for this exact head and base may record evidence.")
  frozen = row.options_json or {}
  if (child.prompt_sha256 not in reviews.independent_brief_digests(row, target) or child.provider != frozen.get("provider")
      or child.model != frozen.get("model") or child.effort != frozen.get("reasoning_effort")
      or any(step.get(k) != getattr(child, k) for k in ("prompt_sha256", "provider", "model", "effort"))):
    raise HTTPException(409, "This child does not match the run-frozen independent review prompt and model.")
  return step


def _reviewer_root_allows_evidence(db, child):
  """A durable reviewer belongs to its spawning work, not today's parent turn.

  A Goal-owned reviewer follows its Goal: a chat Stop holds it. The Goal is
  child.goal_id, or the legacy layout's overloaded parent_root_run_id.
  """
  from app.delegations import delegation_goal_id
  root_id = child.parent_root_run_id
  goal_id = delegation_goal_id(db, child)
  if goal_id is not None:
    goal = db.query(models.ChatGoal).populate_existing().filter_by(id=goal_id).first()
    return (goal is not None and goal.chat_id == child.parent_chat_id and goal.status == "open"
      and db.query(models.ChatRun.id).filter_by(
        chat_id=child.parent_chat_id, goal_id=goal_id).first() is not None)
  root = db.query(models.ChatRun).populate_existing().filter_by(
    id=root_id, chat_id=child.parent_chat_id).first()
  if root is None:
    return False
  # A successful parent turn may finish while its child is still working.
  # Stop, including a stopped physical continuation of this root, revokes it.
  stopped = db.query(models.ChatRun.id).filter(
    models.ChatRun.chat_id == child.parent_chat_id,
    or_(models.ChatRun.id == root_id, models.ChatRun.root_run_id == root_id),
    models.ChatRun.status == "stopped",
  ).first()
  return stopped is None


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/independent-reviews",
             dependencies=[Depends(reject_cross_site)])
async def independent_review(app_id: int | None, run_id: str, body: IndependentReviewOutcome,
                             db: Session = Depends(get_db),
                             principal: Principal = Depends(get_agent_run_principal)):
  row = _row(db, app_id, run_id, principal)
  child = db.query(models.Delegation).filter_by(id=principal.delegation_id,
    parent_chat_id=row.chat_id, child_chat_id=principal.chat_id).first() if principal.delegation_id else None
  if child is None or child.cancelled_at is not None:
    raise HTTPException(403, "A separate server-created independent reviewer must record this evidence.")
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    db.refresh(row)
    if _review_stop_requested(row):
      raise HTTPException(409, f"{_stopped_words(row)}. No new evidence admitted.")
    target = _private_review_target(row, body)
    _assert_independent_reviewer(row, child, target)
    unknown = independent_unknown_keys(body, target)
    if unknown:
      raise HTTPException(422, f"Unknown keys {unknown} (or echoed target fields with another value). "
        f"Send only {list(reviews.INDEPENDENT_REPORT_KEYS)}, "
        f"as in your brief; the six review areas go in scope as a flat list: {json.dumps(list(reviews.REVIEW_SCOPE))}.")
    if body.reviewed_base_sha != target["base_sha"]:
      raise HTTPException(409, f"Review evidence must name the exact target base: send reviewed_base_sha "
        f"{target['base_sha']}, the base in your brief, and test against that base.")
    gaps = independent_all_clear_gaps(body) if body.state == "all_clear" else []
    if gaps:
      raise HTTPException(422, "Independent all-clear requires full-diff scope and passing test evidence: "
        + "; ".join(gaps) + ".")
    cwd = Path(get_settings().data_dir) / "platform"
    await asyncio.to_thread(reviews.current_pull, _gh, cwd, target)  # unsettled: read-only (GitHub observation; no mutation)
    # A receipt is evidence about the exact (head, base) its reviewer was given,
    # so a target branch that moved meanwhile does not refuse it: refusing left
    # no base this reviewer could ever name, because only the owning review may
    # adopt the new one. It cannot authorize a merge of the new base: the
    # all-clear and merge paths still prove the live tip equals the receipt's
    # base, and an observed advance requires a fresh reviewer (given this
    # verdict as context) before any merge.
    moved_to = await asyncio.to_thread(reviews.moved_base_tip, _gh, cwd, target)  # unsettled: read-only (GitHub observation; no mutation)
    # Serialize the final admission with Stop, not the remote preflight. A
    # reviewer can finish after a successful parent turn, but not after Stop.
    async with chat_queue.get_transition_lock(row.chat_id):
      _assert_app_current(db, row.app_id, row.app_nonce)
      db.refresh(child)
      if child.cancelled_at is not None:
        raise HTTPException(409, "This independent reviewer was cancelled during preflight.")
      if child.child_chat_id != principal.chat_id:
        raise HTTPException(409, "The independent reviewer conversation changed during preflight.")
      db.refresh(row)
      if _review_stop_requested(row):
        raise HTTPException(409, f"{_stopped_words(row)} during preflight. No new evidence admitted.")
      step = _assert_independent_reviewer(row, child, _private_review_target(row, body))
      active = db.query(models.ChatRun.id).filter_by(id=principal.run_id,
        chat_id=principal.chat_id, status="running").first()
      if not active or not _reviewer_root_allows_evidence(db, child):
        raise HTTPException(409, "Review execution stopped. No new evidence admitted.")
      previous = row.outcomes_json.get(reviews.key(target), {})
      receipts = list(previous.get("independent_reviews", []))
      # Retries of one child execution cannot manufacture fresh review rounds.
      existing = next((r for r in receipts if r["review_run_id"] == principal.run_id), None)
      receipt = {"id": str(uuid.uuid4()), "head_sha": body.head_sha,
        "base_sha": body.reviewed_base_sha, "state": body.state, "summary": body.summary,
        "scope": body.scope, "tests": body.tests, "tests_passed": body.tests_passed,
        "review_chat_id": principal.chat_id, "review_run_id": principal.run_id,
        "delegation_id": child.id,
        # The purpose the server gave this reviewer at registration, never the caller's.
        **({"purpose": reviews.PRIVATE_REVIEW} if reviews.is_private_review(step) else {})}
      moved = {} if moved_to is None else {"base_moved": (
        f"Recorded for head {target['head_sha']} against base {target['base_sha']} only. The target branch "
        f"has since moved to {moved_to}, so this verdict cannot authorize a merge of the new base; that "
        "needs a fresh independent review against it, which the owning conversation starts by calling "
        "/reviewers again for this head.")}
      if existing:
        if any(existing[k] != receipt[k] for k in receipt if k != "id"):
          raise HTTPException(409, "This independent review execution already recorded different evidence.")
        return {"independent_receipt_id": existing["id"], "run": _run_view(db, row), **moved}
      if any(r.get("delegation_id") == child.id and r.get("head_sha") == body.head_sha
             and r.get("base_sha") == body.reviewed_base_sha for r in receipts):
        raise HTTPException(409, "This reviewer delegation already reported on this head and base. "
          "Its verdict stands: each head and base admits one independent reviewer, and /reviewers "
          "returns this same one. To continue, publish a new repair (a new head), observe a "
          "target-base advance, or ask the owner for a new grant.")
      receipts.append(receipt)
      reviews.save_outcome(db, row, reviews.key(target), {**previous,
        "state": previous.get("state", "reviewing"), "independent_reviews": receipts,
        "reported_findings": reviews.reported_findings(previous)})
      return {"independent_receipt_id": receipt["id"], "run": _run_view(db, row), **moved}


class RepairCheckout(PullIdentity):
  findings: str = Field(min_length=1, max_length=EVIDENCE_MAX_CHARS)


class RepairPublish(PullIdentity):
  summary: str = Field(min_length=1, max_length=EVIDENCE_MAX_CHARS)
  tests: str = Field(min_length=1, max_length=EVIDENCE_MAX_CHARS)
  tests_passed: bool


def _repair_allowed(row):
  if row.mode != "review_fix_merge" or (row.options_json or {}).get("confirmation_scope") != TAKEOVER_SCOPE:
    raise HTTPException(403, "This mode does not authorize public repairs. Confirm scoped takeover separately.")


def _repair_target_with_scope(target, item):
  return {**target, "scope_extension": reviews.repair_scope_extension(target, item)}


def repair_identity(row, attempt) -> dict:
  """What a repair-push card pins besides its request: the proposed commit and the run's GitHub account."""
  return {"run_id": row.id, "attempt_id": attempt["id"], "head_sha": attempt["head_sha"],
          "diff_sha256": attempt["diff_sha256"], "actor_id": row.github_actor_id}


def scope_identity(row) -> dict:
  return {"run_id": row.id, "actor_id": row.github_actor_id}


def scope_amendment_check(row, body: RepairScopeAmendment, files: list[str]):
  """The removed head this amendment names, as saved now: (target, item, an identical earlier amendment)."""
  target = _target(row, body)
  item = (row.outcomes_json or {}).get(reviews.key(target), {})
  request = {**body.model_dump(), "files": files}
  amendments = item.get("repair_scope_amendments") or []
  prior = next((a for a in amendments if a.get("request_id") == body.request_id), None)
  if prior is not None:
    if prior.get("request") != request:
      raise HTTPException(409, "This repair-scope request id already names different intent.")
    return target, item, prior
  if (body.base_sha != target["base_sha"] or body.removal_sha256 != reviews.queue_removal_fingerprint(item)
      or not reviews.merge_attempted(item)):
    raise HTTPException(409, "This scope request does not match the removed head and base saved for this PR.")
  if any(a.get("head_sha") == target["head_sha"] for a in amendments):
    raise HTTPException(409, "This removed head already has a scope amendment.")
  if set(files) & set(target.get("allowed_files") or []):
    raise HTTPException(409, "Name only test paths outside the original repair scope.")
  if any(a.get("state") in {"proposed", "pushing", "push_unknown", "pushed"}
         and a.get("from_sha") == target["head_sha"] for a in item.get("repair_attempts", [])):
    raise HTTPException(409, "A repair proposal or push already owns this head. Its scope cannot change now.")
  _require_ready_attempt_resolved(item, target)
  return target, item, None


async def _amend_repair_scope(db, row, body: RepairScopeAmendment, approval: dict, authorize) -> dict:
  """Append one approved, head/base/removal-bound test-file amendment; nothing reaches GitHub.

  The frozen selection is untouched. The checkout, the proposal and the push
  each rederive this exact amendment, and a successor head never inherits it.
  """
  from app import contribution_review_repairs as repairs
  files = repairs.checked_scope_extension({"repo": body.repo, "scope_extension": body.files})
  async with chat_queue.get_transition_lock(f"review-outcome:{row.id}"):
    authorize()
    target, previous, prior = scope_amendment_check(row, body, files)
    if prior is not None:
      return {"run": _run_view(db, row), "amendment": prior}
    reviews.require_public_transition_clear(db, row, target, repair=True)
    if reviews.unconfirmed_direct_merge(db, row.owner_id, target):
      raise HTTPException(409, "An earlier direct merge may still land. Observe it before changing repair scope.")
    cwd = Path(get_settings().data_dir) / "platform"
    async with _github_connection_transaction():
      actor = await asyncio.to_thread(reviews.read, _gh, cwd, "user")  # unsettled: read-only (connected GitHub account)
      if not isinstance(actor, dict) or str(actor.get("id") or "") != row.github_actor_id:
        raise HTTPException(409, "The connected GitHub account changed. No scope amendment was recorded.")
      await asyncio.to_thread(reviews.require_repairable_merge, _gh, cwd, target, previous)  # unsettled: read-only (exact saved queue removal)
      authorize()
      amendment = {"id": str(uuid.uuid4()), "request_id": body.request_id,
        "head_sha": target["head_sha"], "base_sha": target["base_sha"],
        "removal_sha256": body.removal_sha256, "files": files,
        "request": {**body.model_dump(), "files": files},
        "approval": approval, "approved_at": reviews.utc_now_iso()}
      reviews.save_outcome(db, row, reviews.key(target), {**previous,
        "repair_scope_amendments": [*(previous.get("repair_scope_amendments") or []), amendment]},
        expected=previous)
      return {"run": _run_view(db, row), "amendment": amendment}


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/repair-scope",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def amend_repair_scope(app_id: int | None, run_id: str, body: RepairScopeAmendment,
                             db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  """The owner's own approval of extra test paths for the next repair of one head the merge queue removed.

  200 {run, amendment}; 403 for any agent bearer or without the owner's grant;
  409 when the head, base or removal moved, or a repair already owns this head.
  """
  _require_owner_hands(principal, "Only you can widen a repair's file scope. An agent cannot approve its own scope.")
  owner_grants.consume_owner_grant(db, principal, app_id, "repair_scope", body, run_id=run_id)
  row = _row(db, app_id, run_id, principal)
  _repair_allowed(row)
  return await _amend_repair_scope(db, row, body, {"source": "owner"}, lambda: _owner_decision_authority(db, row))


@router.post("/api/github/review-runs/{run_id}/repair-scope",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def core_amend_repair_scope(run_id: str, body: RepairScopeAmendment, db: Session = Depends(get_db),
                                  principal: Principal = Depends(get_principal)):
  return await amend_repair_scope(None, run_id, body, db, principal)


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/repair-checkout",
             dependencies=[Depends(reject_cross_site)])
async def repair_checkout(app_id: int | None, run_id: str, body: RepairCheckout,
                          db: Session = Depends(get_db),
                          principal: Principal = Depends(get_agent_run_principal)):
  from app import contribution_review_repairs as repairs
  row = _row(db, app_id, run_id, principal)
  _repair_allowed(row)
  _parent(db, row, principal)
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    db.refresh(row)
    try:
      await settled.run_settled(repair_actions.sweep_checkout_receipts_once)
    except Exception:
      _log.exception("repair checkout GC failed before checkout preparation for review run %s", run_id)
    target = _target(row, body)
    previous = row.outcomes_json.get(reviews.key(target), {})
    # First of all, whatever stops the repair itself: they hold a set card's merge until it is pushed.
    _parent(db, row, principal)
    previous = {**previous, "state": previous.get("state", "reviewing"),
                "repair_findings": reviews.found_now(previous, target["head_sha"])}
    reviews.save_outcome(db, row, reviews.key(target), previous)
    target = _repair_target_with_scope(target, previous)
    _require_ready_attempt_resolved(previous, target)
    attempts = previous.get("repair_attempts", [])
    if any(r.get("state") in {"pushing", "push_unknown"} for r in attempts):
      raise HTTPException(409, "An earlier push has an unclear public outcome. Reconcile it; do not prepare another repair.")
    reviews.require_public_transition_clear(db, row, target, repair=True)
    cwd = Path(get_settings().data_dir) / "platform"
    _require_round_for_rebuild(row, attempts, await _stale_proposals(attempts, target["head_sha"], target, cwd))
    async with _github_connection_transaction():
      actor = await asyncio.to_thread(reviews.read, _gh, cwd, "user")  # unsettled: read-only (GitHub observation; no mutation)
      if str(actor.get("id") or "") != row.github_actor_id:
        raise HTTPException(409, "The connected GitHub actor changed. Approve a new selection.")
      await asyncio.to_thread(reviews.require_repairable_merge, _gh, cwd, target, previous)  # unsettled: read-only (exact saved queue removal)
      _parent(db, row, principal)
      if (previous.get("checkout") and previous["checkout"].get("initial_head_sha") == target["head_sha"]
          and previous["checkout"].get("scope_extension", []) == target["scope_extension"]
          and repairs.checkout_present(previous["checkout"].get("checkout"))):
        checkout = {**previous["checkout"], "target_base_sha": await settled.run_settled(
          repairs.fetch_target_base, _gh, cwd, Path(previous["checkout"]["checkout"]), target)}
        _parent(db, row, principal)
        reviews.save_outcome(db, row, reviews.key(target), {**previous, "checkout": checkout},
                             expected=previous)
        return {"checkout": checkout, "run": _run_view(db, row)}
      # Scope was frozen during admission, never supplied by an editing agent; only an
      # owner-approved amendment for this exact removed head adds test paths.
      allowed = target.get("allowed_files")
      if not allowed:
        raise HTTPException(409, "This grant has no frozen repair file scope. Approve a fresh selection.")
      try:
        checkout = await settled.run_settled(repairs.prepare_checkout, _gh, cwd, row, target, allowed)
      except HTTPException as exc:
        reviews.save_outcome(db, row, reviews.key(target), {**previous, "state": "needs_you", "summary": str(exc.detail)})
        raise
      try:
        _parent(db, row, principal)
        reviews.save_outcome(db, row, reviews.key(target), {**previous, "state": "repairing",
          "checkout": checkout, "findings": body.findings, "head_sha": target["head_sha"]},
          expected=previous)
      except HTTPException:
        # This newly created path has never owned a public receipt.
        await settled.run_settled(repairs.discard_checkout, checkout.get("checkout"))
        raise
    return {"checkout": checkout, "run": _run_view(db, row)}


AWAITING_PUSH_DECISION = ("This repair is waiting for the owner's push decision in Contribute. "
                          "End your turn; this chat is resumed when they decide.")
PUSH_DECISION_SUMMARY = "A repair is ready for you. Read it, then push it or discard it."


async def _validated_repair(db, row, principal, target, previous, cwd, *, proved_base=None) -> dict:
  """Derive the repair from its server checkout and today's GitHub; this only reads and checks.

  Returns the validation (candidate head, diff hash, files) and the base it was proved against:
  the live tip for a new proposal, or a push's ``proved_base`` (its proposal's base) while the
  target branch still contains it. A branch that only advanced never stales a repair; a
  rewritten one does.
  """
  from app import contribution_review_repairs as repairs
  actor = await asyncio.to_thread(reviews.read, _gh, cwd, "user")  # unsettled: read-only (GitHub observation; no mutation)
  if str(actor.get("id") or "") != row.github_actor_id:
    raise HTTPException(409, "The connected GitHub actor changed. No push started.")
  await asyncio.to_thread(reviews.require_repairable_merge, _gh, cwd, target, previous)  # unsettled: read-only (exact saved queue removal)
  principal.authorize()
  current_base = await asyncio.to_thread(reviews.base_head, _gh, cwd, target["repo"], target["base_ref"])  # unsettled: read-only (GitHub observation; no mutation)
  await asyncio.to_thread(reviews.assert_approved_base_ancestry, _gh, cwd, target, current_base)  # unsettled: read-only (GitHub ancestry proof; no mutation)
  base = proved_base or current_base
  if not await asyncio.to_thread(repairs.target_contains, _gh, cwd, target["repo"], base, current_base):  # unsettled: read-only (GitHub ancestry proof; no mutation)
    raise HTTPException(409, "The target branch no longer contains the base this repair was validated on.")
  try:
    validation = await settled.run_settled(repairs.validate_repair, _gh, cwd, row, target,
                                           previous.get("checkout"), target["allowed_files"], base_sha=base)
  except HTTPException as exc:
    reviews.save_outcome(db, row, reviews.key(target), {**previous, "state": "needs_you", "summary": str(exc.detail)})
    raise
  live = await asyncio.to_thread(reviews.base_head, _gh, cwd, target["repo"], target["base_ref"])  # unsettled: read-only (GitHub observation; no mutation)
  if not await asyncio.to_thread(repairs.target_contains, _gh, cwd, target["repo"], base, live):  # unsettled: read-only (GitHub ancestry proof; no mutation)
    raise HTTPException(409, "The target branch was rewritten during repair validation. Test the new combined result first.")
  if previous.get("queue_removal") and validation["head_sha"] == target["head_sha"]:
    raise HTTPException(409, "A removed queue head cannot be retried. Prepare a new repaired successor.")
  return {**validation, "base_sha": base}


def _require_repair_evidence(body, previous, target):
  if body.tests_passed is not True:
    raise HTTPException(422, "Failed or unknown tests block public repair publication.")
  if not body.summary.strip() or not body.tests.strip():
    raise HTTPException(422, "Concrete repair and test evidence are required.")
  checkout = previous.get("checkout")
  if not checkout or checkout.get("initial_head_sha") != target["head_sha"]:
    raise HTTPException(409, "Prepare this exact head in its dedicated server checkout first.")


def _waiting_proposals(attempts, head_sha) -> list:
  return [r for r in attempts if r.get("from_sha") == head_sha and r.get("state") == reviews.REPAIR_PROPOSED]


def _proposal_matches(proposal, base_sha, scope_extension) -> bool:
  """Whether a waiting proposal is on the live base and active scope, so a rebuild would only repeat it."""
  return (proposal.get("base_sha") == base_sha
          and proposal.get("scope_extension", []) == scope_extension)


async def _stale_proposals(attempts, head_sha, target, cwd) -> set:
  """Ids of this head's waiting proposals proved on a base the target has since left,
  or under a repair scope (`target["scope_extension"]`) that is no longer the active one.

  One on an older base can still be pushed while the target branch contains
  that base, but the agent may rebuild it on the newer base: it neither blocks
  that rebuild nor spends a repair round, and the rebuilt proposal supersedes
  it (`_supersede_stale`).
  """
  waiting = _waiting_proposals(attempts, head_sha)
  if not waiting:
    return set()
  current_base = await asyncio.to_thread(reviews.base_head, _gh, cwd, target["repo"], target["base_ref"])  # unsettled: read-only (GitHub observation; no mutation)
  return {r.get("id") for r in waiting
          if not _proposal_matches(r, current_base, target["scope_extension"])}


def _require_round_for_rebuild(row, attempts, stale) -> None:
  reviews.require_repair_round_available(row, [a for a in attempts if a.get("id") not in stale])


async def _earlier_repair_answer(db, row, original, attempts, head_sha, cwd, stale) -> dict | None:
  """A repair of this head already pushed or waiting for the owner: reconcile or wait, never repeat.

  A waiting proposal blocks only while the target base is still the one it was
  proved against; for a `stale` one the run's agent may rebuild and propose a
  replacement, which supersedes it.
  """
  pending = next((r for r in attempts if r.get("from_sha") == head_sha
                  and r.get("state") in {"pushing", "push_unknown", "pushed"}), None)
  if pending:
    confirmed = await repair_actions.reconcile_push(db, row, original, pending, gh=_gh, cwd=cwd)
    return {"run": _run_view(db, row), **({} if confirmed else {
      "blocked": "The earlier push is not confirmed. It was not repeated."})}
  if any(r.get("id") not in stale for r in _waiting_proposals(attempts, head_sha)):
    return {"run": _run_view(db, row), "blocked": AWAITING_PUSH_DECISION}
  return None


def _supersede_stale(attempts, head_sha, validation, successor_id) -> list | None:
  """Mark this head's undecided proposals proved on an older base or another scope as replaced by the new one.

  Returns None when a proposal on this exact base and scope is still waiting:
  that one is the owner's to push or discard. Nothing public happened for a superseded
  proposal; it stays in the history as an audited non-effect.
  """
  waiting = _waiting_proposals(attempts, head_sha)
  if any(_proposal_matches(r, validation["base_sha"], validation.get("scope_extension", [])) for r in waiting):
    return None
  ids = {r.get("id") for r in waiting}
  now = reviews.utc_now_iso()
  return [{**a, "state": reviews.REPAIR_SUPERSEDED, "superseded_at": now, "superseded_by": successor_id}
          if a.get("id") in ids else a for a in attempts]


class _RunAuthority:
  """Who may continue a repair step: the run's own live agent, or the owner's own tap."""

  def __init__(self, check, run_id, chat_id=None):
    self.authorize, self.run_id, self.chat_id = check, run_id, chat_id


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/repairs",
             dependencies=[Depends(reject_cross_site)])
async def publish_repair(app_id: int | None, run_id: str, body: RepairPublish,
                         db: Session = Depends(get_db),
                         principal: Principal = Depends(get_agent_run_principal)):
  """The agent's repair of one exact head, saved as a proposal for the owner; nothing is pushed.

  The owner pushes or discards it through /repairs/decision. A push for this head
  that already started is only reconciled here, never repeated. A proposal for this
  head still waiting on its own base blocks a new one; one left behind by a moved
  base is superseded by the rebuilt proposal, never pushed.
  """
  row = _row(db, app_id, run_id, principal)
  _repair_allowed(row)
  _parent(db, row, principal)
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    db.refresh(row)
    original = next((t for t in row.targets_json if reviews.key(t) == reviews.key(body.model_dump())), None)
    if original is None:
      raise HTTPException(409, "This PR is not named in the takeover grant.")
    previous = row.outcomes_json.get(reviews.key(original), {})
    attempts = list(previous.get("repair_attempts", []))
    cwd = Path(get_settings().data_dir) / "platform"
    # Only a waiting proposal needs the active scope; reading it otherwise must not
    # stand in front of reconciling an earlier push.
    scoped = (_repair_target_with_scope(reviews.effective_target(row, original), previous)
              if _waiting_proposals(attempts, body.head_sha) else original)
    stale = await _stale_proposals(attempts, body.head_sha, scoped, cwd)
    earlier = await _earlier_repair_answer(db, row, original, attempts, body.head_sha, cwd, stale)
    if earlier is not None:
      return earlier
    target = _repair_target_with_scope(_target(row, body), previous)
    _require_ready_attempt_resolved(previous, target)
    _require_repair_evidence(body, previous, target)
    _require_round_for_rebuild(row, attempts, stale)
    reviews.require_public_transition_clear(db, row, target, repair=True)
    agent = _RunAuthority(lambda: _parent(db, row, principal), principal.run_id, principal.chat_id)
    async with _github_connection_transaction():
      validation = await _validated_repair(db, row, agent, target, previous, cwd)
    proposal = {**validation, "id": str(uuid.uuid4()), "state": reviews.REPAIR_PROPOSED,
      "from_sha": target["head_sha"], "summary": body.summary, "tests": body.tests, "tests_passed": True,
      "author_chat_id": principal.chat_id, "author_run_id": principal.run_id, "proposed_at": reviews.utc_now_iso()}
    kept = _supersede_stale(attempts, target["head_sha"], validation, proposal["id"])
    if kept is None:
      return {"run": _run_view(db, row), "blocked": AWAITING_PUSH_DECISION}
    _parent(db, row, principal)
    reviews.save_outcome(db, row, reviews.key(target), {**previous, "state": "needs_you",
      "summary": PUSH_DECISION_SUMMARY, "repair_attempts": [*kept, proposal]}, expected=previous)
    return {"run": _run_view(db, row), "proposed": proposal}


class RepairDecision(PullIdentity):
  # A push the owner cannot take back: a misspelled field must fail loudly, never be ignored.
  model_config = ConfigDict(extra="forbid")
  attempt_id: str = Field(min_length=1, max_length=64)
  decision: Literal["push", "discard"]


def _proposed_repair(row, body):
  """The exact undecided proposal on the PR's current version, or a 409."""
  original = next((t for t in row.targets_json if reviews.key(t) == reviews.key(body.model_dump())), None)
  target = reviews.effective_target(row, original) if original else None
  item = (row.outcomes_json or {}).get(reviews.key(original), {}) if original else {}
  attempt = next((a for a in item.get("repair_attempts", []) if a.get("id") == body.attempt_id), None)
  if (target is None or attempt is None or attempt.get("state") != reviews.REPAIR_PROPOSED
      or attempt.get("from_sha") != body.head_sha or target["head_sha"] != body.head_sha):
    raise HTTPException(409, "This repair was already decided or no longer matches the PR's version. "
                             "Refresh before deciding.")
  return original, _repair_target_with_scope(target, item), attempt


def _discard_repair(db, row, original, attempt):
  previous = row.outcomes_json[reviews.key(original)]
  attempts = [{**a, "state": "discarded", "discarded_at": reviews.utc_now_iso()} if a.get("id") == attempt["id"] else a
              for a in previous.get("repair_attempts", [])]
  reviews.save_outcome(db, row, reviews.key(original), {**previous, "state": "needs_you",
    "summary": "You discarded the proposed repair. Nothing was pushed.", "repair_attempts": attempts},
    expected=previous)


REPAIR_CHECKS_FAILED = ("The checks before the push could not finish, so nothing was pushed. It can be "
                        "tried again; if it fails the same way, the pull request or its branch may have changed.")


@contextmanager
def _nothing_pushed_yet():
  """Name a failure of the read-only checks before a repair's one push, never a bare 500.

  Everything inside only reads GitHub or the server checkout, so a failure
  here proves nothing was sent: a refusal keeps its own words and status, and
  any other GitHub or command failure is a 503.
  """
  try:
    yield
  except ContributionSubmitError as exc:
    if exc.code:
      raise HTTPException(exc.status_code, exc.message) from exc
    _log.warning("The checks before a repair push failed; nothing was pushed", exc_info=True)
    raise HTTPException(503, REPAIR_CHECKS_FAILED) from exc
  except (OSError, subprocess.SubprocessError, ValueError) as exc:  # ValueError covers bad JSON
    _log.warning("The checks before a repair push failed; nothing was pushed", exc_info=True)
    raise HTTPException(503, REPAIR_CHECKS_FAILED) from exc


async def _push_repair_once(db, row, target, attempt, cwd, *, authority=None, approval=None) -> str | None:
  """The owner's push of one exact proposal: re-proved now, then the one guarded push.

  The owner's tap, or ``authority`` with the ``approval`` card the owner answered
  in the run's owning conversation. Returns why it was not started, if a saved
  attempt already owns it. Its result (pushed, push_unknown, or released) is
  saved on the attempt itself.
  """
  previous = row.outcomes_json[reviews.key(target)]
  decider = authority or _RunAuthority(lambda: _owner_decision_authority(db, row), attempt.get("author_run_id"), row.chat_id)

  def authorize():
    decider.authorize()
    current = (row.outcomes_json or {}).get(reviews.key(target), {})
    if reviews.repair_scope_extension(target, current) != target["scope_extension"]:
      raise HTTPException(409, "The approved repair scope changed before the push.")

  owner = _RunAuthority(authorize, decider.run_id, decider.chat_id)
  async with _github_connection_transaction():
    with _nothing_pushed_yet():
      repo, pull = await asyncio.to_thread(reviews.current_pull, _gh, cwd, target)  # unsettled: read-only (GitHub observation; no mutation)
      facts = await asyncio.to_thread(pr_facts.read_facts, _gh, cwd, target, repo, pull,  # unsettled: read-only (GitHub reviews and checks)
        actor_id=row.github_actor_id,
        job=_pr_job(db, row.owner_id, target["repo"], target["number"], exclude_run_id=row.id, app_id=row.app_id,
                    name_holder=approval is not None))  # an agent applies a card; the owner's tap keeps plain words
      pr_facts.require_allowed(facts, "finish_it" if facts["role"] == "author" else "take_over")
      # Proved again on the proposal's own base: a target branch that only advanced since
      # does not stale it. The pushed head still needs its own fresh review and checks.
      validation = await _validated_repair(db, row, owner, target, previous, cwd, proved_base=attempt["base_sha"])
    if (validation["head_sha"], validation["diff_sha256"], validation["base_sha"],
        validation.get("scope_extension", [])) != (attempt["head_sha"], attempt["diff_sha256"],
                                                   attempt["base_sha"], attempt.get("scope_extension", [])):
      raise HTTPException(409, "The repair or its target branch changed since it was proposed. Nothing was pushed. "
                               "Discard it, or ask the agent to rebuild it on the current base: "
                               "its new proposal replaces this one.")
    decided = {"pushed_by": "chat", "chat_approval": approval} if approval else {"pushed_by": "owner"}
    receipt = {**attempt, **validation, "state": "pushing", **decided, "decided_at": reviews.utc_now_iso()}
    return await repair_actions.publish_attempt(db, row, target, validation, receipt, owner,
      gh=_gh, cwd=cwd, authorize=owner.authorize)


def _repair_resume_note(target, attempt, blocked=None, *, owner_tap=False) -> str:
  """What the run's agent is told: beside the answer for a card, or alone when the owner's tap wakes it."""
  pr = f"{target['repo']}#{target['number']}"
  again = ("Once that clears, the owner pushes it again." if owner_tap else
           "Once that clears, apply the same approval again if this answer says it is unspent; "
           "otherwise the owner pushes it again.")
  notes = {
    "pushed": (f"Your repair of {pr} was pushed with the owner's approval; its head is now "
               f"{attempt['head_sha'][:12]}. Start a fresh independent review of that exact head through "
               "/reviewers before reporting. Never merge or mark it ready for review without the owner's own tap "
               "or their approval for that exact action (a card, or their own chat message cited as owner_message)."),
    "push_unknown": (f"The owner pushed your repair of {pr}, but GitHub did not confirm it. Do not push again: "
                     "POST /observe to reconcile it read-only, and continue only from a confirmed head."),
    "discarded": (f"The owner discarded your proposed repair of {pr} at {attempt['from_sha'][:12]}. Do not push "
                  "it. Ask them what they want instead, or end here."),
    # Refused before anything was sent, with the proposal kept: pushing it again is the way on.
    reviews.REPAIR_PROPOSED: (f"The push of your repair of {pr} was refused before anything reached GitHub. "
                              f"{blocked or 'The item summary says why.'} The proposal still stands: do not "
                              f"propose it again. {again}"),
    # GitHub received the push and refused to update the branch; the proposal is dropped.
    "rejected": (f"GitHub refused the push of your repair of {pr}, so the branch did not change and the "
                 f"proposal was dropped. {blocked or 'The item summary says why.'} Propose again only if it "
                 "still applies."),
    # Released: refused before anything was sent, and the proposal was dropped with it.
    "released": (f"The push of your repair of {pr} was refused before anything reached GitHub, and the "
                 f"proposal was dropped. {blocked or 'The item summary says why.'} Propose again only if it "
                 "still applies."),
  }
  # A state this note does not know claims nothing about GitHub: reconcile before acting on it.
  return notes.get(attempt.get("state"), (
    f"The push of your repair of {pr} ended in a state this note does not describe "
    f"({attempt.get('state')}). Do not push or propose it again yet: POST /observe to reconcile it "
    "read-only, then act on the item as it reads."))


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/repairs/decision",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def decide_repair(app_id: int | None, run_id: str, body: RepairDecision,
                        db: Session = Depends(get_db), principal: Principal = Depends(get_principal)):
  """The owner's own push or discard of one exact repair the run proposed.

  200 {run, repair, resumed, blocked?}: `repair` is the attempt as saved now
  (pushed, push_unknown, discarded, rejected when GitHub refused the push, or
  absent when a pre-dispatch refusal released it), `resumed` whether the run's
  conversation was woken with the decision. 403 for any agent bearer; 409 when
  the proposal was already decided, no longer matches the PR's version, or the
  PR machine refuses; 503 when the read-only checks before the push could not
  finish, so nothing was pushed and the proposal still stands.
  """
  _require_owner_hands(principal, "Only you can push or discard a repair. An agent cannot approve its own push.")
  owner_grants.consume_owner_grant(db, principal, app_id, "repair", body, run_id=run_id)
  row = _row(db, app_id, run_id, principal)
  _repair_allowed(row)
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    _owner_decision_authority(db, row)
    original, target, attempt = _proposed_repair(row, body)
    blocked = None
    if body.decision == "discard":
      _discard_repair(db, row, original, attempt)
    else:
      blocked = await _push_repair_once(db, row, target, attempt, Path(get_settings().data_dir) / "platform")
    return await _repair_decided(db, row, original, target, attempt, blocked, resume=True)


async def _repair_decided(db, row, original, target, attempt, blocked, *, resume=False) -> dict:
  """The decision's answer. An owner tap wakes the run's conversation; an approval card answers it directly."""
  db.refresh(row)
  item = row.outcomes_json[reviews.key(original)]
  saved = next((a for a in item.get("repair_attempts", []) if a.get("id") == attempt["id"]), None)
  if saved is None or saved.get("state") == "rejected":
    # A refusal released or rejected the attempt; its reason is the item's summary.
    blocked = blocked or item.get("summary")
  # An attempt missing from the item was released, whatever state it had before the push.
  note = _repair_resume_note(target, saved or {**attempt, "state": "released"}, blocked, owner_tap=resume)
  outcome = {"resumed": await _resume_run(db, row, note)} if resume else {"next": note}
  db.refresh(row)
  return {"run": _run_view(db, row), "repair": saved, **outcome, **({"blocked": blocked} if blocked else {})}


@router.post("/api/github/review-runs/{run_id}/repairs/decision",
             dependencies=[Depends(reject_cross_site), Depends(require_nondelegated_owner_or_app_control)])
async def core_decide_repair(run_id: str, body: RepairDecision, db: Session = Depends(get_db),
                             principal: Principal = Depends(get_principal)):
  return await decide_repair(None, run_id, body, db, principal)


@router.post("/api/github/review-runs/{run_id}/independent-reviews", dependencies=[Depends(reject_cross_site)])
async def core_independent_review(run_id: str, body: IndependentReviewOutcome, db: Session = Depends(get_db), principal: Principal = Depends(get_agent_run_principal)):
  return await independent_review(None, run_id, body, db, principal)


@router.post("/api/github/review-runs/{run_id}/repair-checkout", dependencies=[Depends(reject_cross_site)])
async def core_repair_checkout(run_id: str, body: RepairCheckout, db: Session = Depends(get_db), principal: Principal = Depends(get_agent_run_principal)):
  return await repair_checkout(None, run_id, body, db, principal)


@router.post("/api/github/review-runs/{run_id}/repairs", dependencies=[Depends(reject_cross_site)])
async def core_publish_repair(run_id: str, body: RepairPublish, db: Session = Depends(get_db), principal: Principal = Depends(get_agent_run_principal)):
  return await publish_repair(None, run_id, body, db, principal)


# A head and base admit one reviewer; a replacement is only for one that failed
# without reporting, and this bounds how many such failures it can absorb.
MAX_REVIEWER_ATTEMPTS = 3


def _reviewer_task_key(row, target, attempt, purpose=None):
  """The first reviewer keeps the original key; a replacement adds its attempt.

  A private reviewer's key also names its purpose, so it is never the action
  reviewer of the same head and base.
  """
  seed = f"{row.id}:{reviews.key(target)}:{target['head_sha']}:{target['base_sha']}"
  if purpose:
    seed = f"{seed}:{purpose}"
  return "review-" + hashlib.sha256((f"{seed}:{attempt}" if attempt else seed).encode()).hexdigest()


def _reviewer_failed_unreported(db, reviewer, previous, target, purpose=None) -> bool:
  """Whether a registered reviewer ended in error and recorded no evidence.

  Only that reviewer may be replaced. One that is live, armed, paused, stopped,
  finished or waiting on a question keeps its seat, and any receipt for this
  head and base is final: a verdict is never replaced by asking another reviewer.
  """
  from app.chat import is_chat_busy
  from app.delegations import delegation_statuses
  if any(r.get("head_sha") == target["head_sha"] and r.get("base_sha") == target["base_sha"]
         and r.get("purpose") == purpose for r in previous.get("independent_reviews", [])):
    return False
  child = db.get(models.Chat, reviewer.child_chat_id)
  return (child is not None and not is_chat_busy(db, child)
    and delegation_statuses(db, [reviewer])[reviewer.id] in {"failed", "needs_review"})


@router.post(APP_PREFIX + "/{app_id}/review-runs/{run_id}/reviewers",
             dependencies=[Depends(reject_cross_site)])
async def start_independent_reviewer(app_id: int | None, run_id: str, body: PullIdentity,
                                     db: Session = Depends(get_db),
                                     principal: Principal = Depends(get_agent_run_principal)):
  from app.delegations import (DelegationIntent, create_or_attach_delegation,
    ensure_delegation_started, serialize_delegation, parent_root_run_id,
    latch_cancelled, mark_cancelled)
  row = _row(db, app_id, run_id, principal)
  _parent(db, row, principal)
  async with chat_queue.get_transition_lock(f"review-outcome:{run_id}"):
    db.refresh(row)
    original = next((t for t in row.targets_json if reviews.key(t) == reviews.key(body.model_dump())), None)
    cwd = Path(get_settings().data_dir) / "platform"
    if (original is not None and row.mode == "review_fix_merge"
        and reviews.effective_target(row, original)["head_sha"] == body.head_sha):
      await _record_base_advance(db, row, original,
        (row.outcomes_json or {}).get(reviews.key(original), {}), principal, cwd)
    private = reviews.review_only_target(row, original) if original is not None else None
    if private is not None and private["head_sha"] == body.head_sha:
      # The private counterpart of an observed advance: repin the review-only
      # revision to the live tip, with the same checks as taking it up.
      live = await asyncio.to_thread(reviews.base_head, _gh, cwd, original["repo"], original["base_ref"])  # unsettled: read-only (GitHub observation; no mutation)
      if live != private["base_sha"]:
        await _take_up_revision(db, row, principal, SelectedPR(**{**private, "base_sha": live}))
    async with AsyncExitStack() as admission:
      if app_id is not None:
        await admission.enter_async_context(chat_queue.get_transition_lock(f"app-lifecycle:{app_id}"))
      await admission.enter_async_context(chat_queue.get_transition_lock(row.chat_id))
      db.refresh(row)
      _parent(db, row, principal)
      target = _private_review_target(row, body)
      # A review-only revision records evidence beside the item; its state and head stay.
      review_only = target["head_sha"] != reviews.effective_target(row, original)["head_sha"]
      purpose = reviews.PRIVATE_REVIEW if review_only else None
      previous = row.outcomes_json.get(reviews.key(target), {})
      frozen = row.options_json or {}
      if not frozen.get("model"):
        raise HTTPException(409, "A fresh selection with run-frozen prompt/model is required.")
      prompt = reviews.independent_brief(row, target)
      attempts = sum(s.get("head_sha") == target["head_sha"] and s.get("base_sha") == target["base_sha"]
                     and s.get("purpose") == purpose for s in previous.get("reviewer_steps", []))
      task_key = _reviewer_task_key(row, target, max(attempts - 1, 0), purpose)
      existing = db.query(models.Delegation).filter_by(parent_chat_id=row.chat_id, task_key=task_key).first()
      superseded = None
      if existing:
        # Never revive a stopped child when observing a saved step, even across
        # parent turns with a fresh logical root id.
        _assert_independent_reviewer(row, existing, target)
        if attempts < MAX_REVIEWER_ATTEMPTS and _reviewer_failed_unreported(db, existing, previous, target, purpose):
          superseded, task_key = existing, _reviewer_task_key(row, target, attempts, purpose)
        else:
          if not db.query(models.ChatRun.id).filter_by(chat_id=existing.child_chat_id).first():
            await ensure_delegation_started(db, existing, start_turn=start_programmatic_chat_turn)
            _parent(db, row, principal)
          return {"delegation": serialize_delegation(db, existing), "run": _run_view(db, row)}
      # Registration resets the item to reviewing. That would hide a live merge
      # from /observe and the cross-grant fence, or mask an unclear push. A
      # private reviewer leaves the item as it is, so a proved queue exit of
      # the attempted head is enough for it.
      merge_fenced = reviews.private_admission_fenced(previous) if review_only else _merge_attempted(previous)
      if merge_fenced or any(a.get("state") in {"pushing", "push_unknown"}
                             for a in previous.get("repair_attempts", [])):
        raise HTTPException(409, "An earlier merge or push for this item must be reconciled before a new reviewer starts.")
      if review_only:
        # The selected item's verdict may hold nothing, so ask the one-job-per-PR
        # boundary directly before this run starts another job on the PR. Like the
        # repair push, this reads without the owner's admission lock; a run admitted
        # in the same instant is the accepted, narrow race.
        job = _pr_job(db, row.owner_id, target["repo"], target["number"], exclude_run_id=row.id,
                      app_id=row.app_id, name_holder=True)
        if job and job["state"] != "stalled":
          raise HTTPException(409, pr_machine.job_busy(job))
      root_id = parent_root_run_id(db, row.chat_id, require_active=True)
      if not root_id:
        raise HTTPException(409, "The owning review stopped before reviewer admission.")
      parent_run = db.get(models.ChatRun, principal.run_id)
      intent = DelegationIntent(app_id=app_id, parent_chat_id=row.chat_id,
        parent_root_run_id=root_id, goal_id=parent_run.goal_id,
        task_key=task_key, prompt=prompt,
        provider=frozen["provider"], model=frozen["model"], effort=frozen.get("reasoning_effort"),
        cwd=str(Path(get_settings().data_dir)), notify_parent_on_complete=True)
      def register_reviewer(admitted):
        if superseded:
          # Committed with the replacement, so the old reviewer can never report late.
          latch_cancelled(db, superseded)
        reviews.write_outcome(db, row, reviews.key(target), {**previous,
          **({} if review_only else {"state": "reviewing", "head_sha": target["head_sha"]}),
          "reviewer_steps": [*previous.get("reviewer_steps", []), {
            "delegation_id": admitted.id, "head_sha": target["head_sha"], "base_sha": target["base_sha"],
            "prompt_sha256": admitted.prompt_sha256, "provider": admitted.provider, "model": admitted.model,
            "effort": admitted.effort, **({"purpose": purpose} if purpose else {})}]})
      child, _ = create_or_attach_delegation(db, intent, admit_child=register_reviewer)
      if superseded:
        mark_cancelled(db, superseded)  # the cancelled lifecycle event; the latch above already committed
      db.refresh(row)
      _assert_independent_reviewer(row, child, target)
      _parent(db, row, principal)
      await ensure_delegation_started(db, child, prompt, start_turn=start_programmatic_chat_turn)
      _parent(db, row, principal)
      return {"delegation": serialize_delegation(db, child), "run": _run_view(db, row)}


@router.post("/api/github/review-runs/{run_id}/reviewers", dependencies=[Depends(reject_cross_site)])
async def core_start_independent_reviewer(run_id: str, body: PullIdentity, db: Session = Depends(get_db), principal: Principal = Depends(get_agent_run_principal)):
  return await start_independent_reviewer(None, run_id, body, db, principal)


async def _record_base_advance(db, row, original, previous, principal, cwd) -> bool:
  """Observe and persist a target-branch advance; False when none applies."""
  advanced = await asyncio.to_thread(reviews.observe_base_advance, _gh, cwd, row, original, previous)  # unsettled: read-only (GitHub API reads)
  if advanced is None:
    return False
  _save_base_advance(db, row, original, previous, advanced, principal)
  return True


def _save_base_advance(db, row, original, previous, advanced, principal):
  """Persist an observed advance only for the still-live owning run.

  Callers hold this run's review-outcome lock. The live run, app nonce and
  frozen model are rechecked after GitHub I/O, so Stop or revocation wins and
  is never converted into an ordinary blocked item.
  """
  _parent(db, row, principal)
  db.refresh(row)
  if (row.outcomes_json or {}).get(reviews.key(original), {}) != previous:
    raise HTTPException(409, "This review changed. Refresh before continuing.")
  reviews.save_outcome(db, row, reviews.key(original), advanced)


def _require_ready_attempt_resolved(previous, target):
  # A retired (unattributable) receipt no longer fences other heads, but the
  # readiness of its own head stays unknown.
  attempt = previous.get("ready_attempt") or {}
  if reviews.ready_pending(previous) or (
      attempt.get("state") == "unattributable" and attempt.get("head_sha") == target["head_sha"]):
    raise HTTPException(409, "The draft readiness attempt is uncertain. Reconcile it read-only before any new public action.")


async def _confirm_ready_attempt(target, cwd) -> str | None:
  """Observe only PR identity, the saved head and non-draft state.

  A ReadyForReviewEvent has no head SHA, so a moved head cannot prove that the
  event belongs to this attempt. Never use today's actor or rights to judge a
  past GitHub effect.
  """
  try:
    _repo, pull = await asyncio.to_thread(reviews.current_pull, _gh, cwd, target)  # unsettled: read-only (GitHub observation)
  except HTTPException:
    # The selection no longer matches, but the same PR still proves its own
    # head and draft state.
    pull = await asyncio.to_thread(reviews.selected_pull, _gh, cwd, target)  # unsettled: read-only (GitHub observation)
    if pull is None:
      return "The earlier readiness attempt could not be read or tied to this pull request; it was not repeated."
  except (ContributionSubmitError, subprocess.SubprocessError, OSError, json.JSONDecodeError):
    return "The earlier readiness attempt is uncertain; it was not repeated."
  head = pull.get("head")
  head_sha = head.get("sha") if isinstance(head, dict) else None
  if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
    return "The earlier readiness attempt has no trustworthy live head; it was not repeated."
  if head_sha != target["head_sha"]:
    return READY_HEAD_MOVED
  if pull.get("draft") is not False:
    return f"The earlier readiness attempt is not confirmed; it was not repeated. {reviews.READY_UNKNOWN_RECOVERY}"
  return None


async def _reconcile_ready_attempt(db, row, item_key, attempt, cwd) -> str | None:
  """Settle one saved readiness attempt read-only at its own saved head.

  Returns why it stays unconfirmed, or None once it is confirmed ready.
  """
  original = next(t for t in row.targets_json if reviews.key(t) == item_key)
  read_at = time.time()
  blocked = await _confirm_ready_attempt({**original, "head_sha": attempt["head_sha"]}, cwd)
  if blocked is None:
    if attempt.get("state") != "ready":
      reviews.save_ready_attempt(db, row, item_key, {**attempt, "state": "ready"})
    return None
  if attempt.get("state") == "attempting":
    # A leftover "attempting" receipt (crash or lost response) that cannot be
    # confirmed must surface to the owner instead of silently blocking.
    reviews.save_ready_attempt(db, row, item_key, {**attempt, "state": "unknown"})
  elif attempt.get("state") == "unknown" and blocked == READY_HEAD_MOVED:
    # GitHub's mark-ready mutation names no head: a request still in flight
    # (an orphaned gh child after a crash) would mark whatever head is live.
    # Keep the fence until every request for this attempt has been evaluated
    # or dropped; the old-head receipt and audit always remain.
    if not reviews.dispatch_window_closed(attempt.get("armed_at"), read_at):
      return f"{blocked} {READY_WINDOW_OPEN}"
    reviews.save_ready_attempt(db, row, item_key, {**attempt, "state": "unattributable"})
  return blocked


