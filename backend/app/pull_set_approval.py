"""One owner tick for a set of their own pull requests: the set card.

The owner ticks one platform-written card listing up to twenty of their own
pull requests (open ones, and ones Contribute prepared here that are not open
yet). From then on, for the ticked ones only, this one conversation's agent
may ask for reviews, push reviewed fixes, and merge each once its review and
checks pass, later versions included, without asking again. The owner can
press Stop at any time; the card ends by itself when every ticked pull
request is merged or closed, or seven days after the answer.

The card is an ordinary ``approval`` OwnerInputRequest whose spec carries the
server-only ``pull_set`` field (`SPEC_FIELD`): the rows as the server read
them and the connected GitHub account it read them with. Nothing an agent
sends through owner_input can carry that field (normalize_spec refuses it,
and its key prefix is the platform's). Only the owner's own signed-in
session answers it (`answer_rows`), with the ids of the rows they left
ticked. Everything later checks read is in that row: the answer, the
answer's time, and ``outcome_json`` (Stop, the numbers prepared rows were
bound to when they opened, and the last states read), so it survives a
restart.

The card is never spent. Each step it covers is still one exact status
approval (contribution_reviews ``status-approval`` with ``set_card``), saved
already answered and spent once by the ordinary apply, which re-checks the
card inside its ``authorize`` (`require_step`), so a Stop between ask and
apply wins. A push names the card on Contribute's submit or update-existing
and is checked by `require_push_approved`, the one function a second caller
uses to accept the card as an approval for a push; `push_recheck` asks the
card again right before each public write, so a Stop during the push's own
waits wins too.

A newer card the owner answered in the same chat, Not now included, decides
for each pull request it lists, ticked or not (`deciding_card`); it never
extends or ends an older card's other rows.
"""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import String, func, type_coerce, update
from sqlalchemy.orm import Session

from app import models, owner_input_requests
from app.database import SessionLocal
from app.timeutil import now_naive_utc

SPEC_FIELD = "pull_set"
KEY_PREFIX = "pull-set-"
MAX_ROWS = 20
LIFETIME = timedelta(days=7)
# The only status actions a set card covers. Closing, draft and ready changes,
# reviews, replies, verdicts and repairs keep their own approvals.
STEPS = frozenset({"request-review", "request-reviewers", "merge"})
APPROVE, NOT_NOW = "0", "1"
# Who answered a step's status approval: this conversation's live set card.
STEP_ANSWER = owner_input_requests.SET_CARD_ANSWER
# How long a read of the rows' states stands before a view reads GitHub again.
STATES_FRESH = timedelta(seconds=60)

PROMPT = "Get these pull requests merged?"
UNTICK = "Untick any you want to leave out."
ALLOWS = ("This allows the agent to: ask for reviews; push reviewed fixes; merge each one once its review and "
          "checks pass.")
ENDS = "Ends when all are merged or closed, or after 7 days."
SHAPE_CHANGED = ("This pull request's repository, branch, title, description, labels or screenshots changed after the "
                 "owner approved it on the set card. Nothing was sent. Restore them, or ask for its own approval.")
WORDS_CHANGE = ("This update also changes the pull request's title, description, labels or screenshots, which a set card "
                "does not allow. Nothing was sent. Send the code alone, or ask for its own approval.")
OPTIONS = [{"label": "Approve these pull requests"}, {"label": "Not now"}]

# Why a card no longer allows anything, in the owner's and the agent's words.
ENDED = {
  "open": "The owner has not answered this set card yet.",
  "declined": "The owner chose Not now on this set card.",
  "withdrawn": "This set card was withdrawn.",
  "not_current": "This set card's answer is not the owner's current one.",
  "stopped": "The owner pressed Stop on this set card.",
  "expired": "This set card ended: seven days passed since the owner approved it.",
  "done": "This set card ended: every pull request it covers is merged or closed.",
}
ACCOUNT_CHANGED = "The connected GitHub account is not the one this set card was approved with. Nothing was sent."
NO_CARD = "There is no set card with that id in this conversation."
REVIEW_MISSING = ("A push under a set card needs the prepared change's review to be all clear for exactly this "
                  "version and diff. Nothing was sent.")
NOT_REVIEWED = ("A merge under a set card needs a passing review of this version: another account's approval of it, "
                "or of an earlier version when only its target branch was merged in since, or this conversation's "
                "independent all-clear on it and the current target branch. Nothing was sent.")
FINDINGS_OPEN = ("This conversation's own independent review did not clear this version, so another account's approval "
                 "is not enough. Fix what it found and have the new version reviewed. Nothing was sent.")
CHANGES_REQUESTED = "A reviewer's latest review of this pull request asks for changes. Nothing was sent."
REVIEWS_UNREADABLE = "GitHub could not show every review of this pull request, so nothing was sent."


class PullSetItem(BaseModel):
  """One pull request to list: an open one by repo and number, or one Contribute prepared by its record id."""
  model_config = ConfigDict(extra="forbid")
  repo: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256)
  number: int | None = Field(default=None, ge=1)
  record_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

  @model_validator(mode="after")
  def one_identity(self):
    if (self.record_id is None) == (self.repo is None or self.number is None) or (
        self.record_id is not None and (self.repo is not None or self.number is not None)):
      raise ValueError("name each pull request by repo and number, or by record_id alone")
    return self


class PullSetAsk(BaseModel):
  model_config = ConfigDict(extra="forbid")
  pulls: list[PullSetItem] = Field(min_length=1, max_length=MAX_ROWS)


# ---- The stored card ---------------------------------------------------------

def is_set_card(spec) -> bool:
  return isinstance(spec, dict) and isinstance(spec.get(SPEC_FIELD), dict)


def _rows(card) -> list[dict]:
  return list(((card.spec_json or {}).get(SPEC_FIELD) or {}).get("rows") or [])


def _outcome(card) -> dict:
  return card.outcome_json if isinstance(card.outcome_json, dict) else {}


def _bound(card) -> dict:
  return _outcome(card).get("bound") or {}


def ticked(card) -> list[str]:
  rows = (card.answer_json or {}).get("rows") if isinstance(card.answer_json, dict) else None
  return list(rows) if isinstance(rows, list) else []


def _pull_of(card, row: dict) -> tuple[str, int] | None:
  """The pull request a row names now: its own number, or the one it was bound to when it opened."""
  number = row.get("number") or _bound(card).get(row["id"])
  return (row["repo"].lower(), int(number)) if number else None


def _public_row(card, row: dict) -> dict:
  pull = _pull_of(card, row)
  return {"id": row["id"], "title": row["title"], "repo": row["repo"],
          "number": pull[1] if pull else None, "changes": row.get("changes"),
          **({"prepared": True} if row.get("record_id") else {})}


def entry_fields(row) -> dict:
  """What the owner's block draws for a set card beside its prompt: its rows."""
  if not is_set_card(row.spec_json):
    return {}
  return {SPEC_FIELD: {"rows": [_public_row(row, item) for item in _rows(row)]}}


def row_names(spec: dict, ids: list[str]) -> list[str]:
  by_id = {row["id"]: row for row in (spec.get(SPEC_FIELD) or {}).get("rows") or []}
  return [f"{by_id[i]['repo']}#{by_id[i]['number']}" if by_id[i].get("number")
          else f"{by_id[i]['title']} (not open yet)" for i in ids if i in by_id]


def answer_rows(row, item: dict, *, owner_session: bool, selected: list[str]) -> list[str] | None:
  """The ticked row ids an answer stores, or None; raises AnswerInvalid.

  Only a set card takes rows. Only the owner's own signed-in session answers
  one (never a guest, a participant or an embedded app frame). Approve needs
  at least one of the card's own rows, named; no rows is never read as all.
  """
  rows = item.get("rows")
  if not is_set_card(row.spec_json):
    if rows is not None:
      raise owner_input_requests.AnswerInvalid(f"{row.key!r}: only a set card takes rows")
    return None
  if not owner_session:
    raise owner_input_requests.AnswerInvalid(
      "only the owner, signed in to Möbius in their own session, answers a set card")
  if selected != [APPROVE]:
    if rows is not None:
      raise owner_input_requests.AnswerInvalid(f"{row.key!r}: rows go only with Approve")
    return None
  ids = {item["id"] for item in _rows(row)}
  if (not isinstance(rows, list) or not rows or len(set(rows)) != len(rows)
      or any(not isinstance(value, str) or value not in ids for value in rows)):
    raise owner_input_requests.AnswerInvalid(
      f"{row.key!r}: Approve names at least one of this card's own pull requests, each once")
  return list(rows)


def _approved(card) -> str | None:
  """Why the card holds no current Approve by the owner, or None when it does."""
  if card.status == "open":
    return "open"
  if card.status != "answered":
    return "withdrawn"
  answer = card.answer_json if isinstance(card.answer_json, dict) else {}
  if (card.answered_by != owner_input_requests.OWNER_ANSWER or card.answered_revision != card.revision
      or card.answered_at is None):
    return "not_current"
  if answer.get("selected") != [APPROVE] or not ticked(card):
    return "declined"
  return None


def ended(card, now: datetime | None = None) -> str | None:
  """Why the card allows nothing (a key of `ENDED`), or None while it is live."""
  reason = _approved(card)
  if reason:
    return reason
  if _outcome(card).get("stopped_at"):
    return "stopped"
  if (now or now_naive_utc()) >= card.answered_at + LIFETIME:
    return "expired"
  states = _outcome(card).get("states") or {}
  if all(states.get(row_id) in ("merged", "closed") for row_id in ticked(card)):
    return "done"
  return None


def _set_cards(db: Session, chat_id: str) -> list:
  """This chat's set cards, newest first."""
  rows = db.query(models.OwnerInputRequest).populate_existing().filter(
    models.OwnerInputRequest.chat_id == chat_id,
    models.OwnerInputRequest.key.like(f"{KEY_PREFIX}%"),
  ).order_by(models.OwnerInputRequest.created_at.desc(), models.OwnerInputRequest.id.desc()).all()
  return [row for row in rows if is_set_card(row.spec_json)]


def _card(db: Session, chat_id: str, card_id: str):
  card = next((row for row in _set_cards(db, chat_id) if row.id == card_id), None)
  if card is None:
    raise HTTPException(403, NO_CARD)
  return card


def _row_for_pull(card, repo: str, number: int) -> dict | None:
  wanted = (repo.lower(), int(number))
  return next((row for row in _rows(card) if _pull_of(card, row) == wanted), None)


def _row_for_record(card, app_id: int, record_id: str) -> dict | None:
  return next((row for row in _rows(card)
               if row.get("record_id") == record_id and row.get("app_id") == app_id), None)


def deciding_card(db: Session, chat_id: str, listed) -> object | None:
  """The newest set card the owner answered in this chat that lists this pull request (``listed(card)``).

  Newest wins for each pull request it lists, ticked or not: a later card that
  leaves it out, or that they answered Not now, ends it; one that ticks it
  covers it. A later card still open, or withdrawn, decides nothing.
  """
  return next((card for card in _set_cards(db, chat_id) if _approved(card) in (None, "declined") and listed(card)), None)


def _require_covered(db: Session, card, row: dict | None, listed, name: str) -> dict:
  reason = ended(card)
  if reason:
    raise HTTPException(403, ENDED[reason])
  if row is None:
    raise HTTPException(403, f"{name} is not on this set card. Nothing was sent.")
  if row["id"] not in ticked(card):
    raise HTTPException(403, f"The owner left {name} out of this set card. Nothing was sent.")
  decider = deciding_card(db, card.chat_id, listed)
  if decider is None or decider.id != card.id:
    raise HTTPException(403, f"A newer set card in this conversation decides {name}. Nothing was sent.")
  return {"id": card.id, "row": row["id"]}


def require_step(db: Session, chat_id: str, card_id: str, repo: str, number: int, actor_id) -> dict:
  """The live card covering a status step on this pull request, as ``{id, row}``; 403 otherwise.

  Reads only the database, so a status apply calls it inside its ``authorize``
  before the spend and again right before the write: a Stop wins until then.
  ``actor_id`` is the connected account the step's approval pinned.
  """
  card = _card(db, chat_id, card_id)
  covered = _require_covered(db, card, _row_for_pull(card, repo, number),
                             lambda other: _row_for_pull(other, repo, number) is not None, f"{repo}#{number}")
  if str(actor_id or "") != card.spec_json[SPEC_FIELD].get("actor_id"):
    raise HTTPException(403, ACCOUNT_CHANGED)
  return covered


def step_answer(covered: dict) -> dict:
  """A step's status approval answered by the set card, naming it for audit."""
  return {"selected": ["0"], "set_card": dict(covered)}


def step_card(row) -> dict | None:
  """The set card that answered a step's status approval, or None."""
  if row.answered_by != STEP_ANSWER:
    return None
  card = (row.answer_json or {}).get("set_card") if isinstance(row.answer_json, dict) else None
  if not isinstance(card, dict) or not isinstance(card.get("id"), str):
    raise HTTPException(403, "The owner has not approved this exact status change.")
  return card


# ---- Asking --------------------------------------------------------------------

def _platform():
  from app.config import get_settings
  return Path(get_settings().data_dir) / "platform"


def _read(endpoint: str) -> dict:
  """One GitHub read through the connected account; a failure is a plain 404 naming nothing sent."""
  from app import contribution_direct_merge as direct_merge
  from app.routes import contribution_reviews as routes
  try:
    return direct_merge._read_object(routes._gh, _platform(), endpoint)
  except direct_merge._READ_FAILURES as exc:
    raise HTTPException(404, f"GitHub could not be read ({endpoint}). Nothing was asked or sent.") from exc


async def connected_actor() -> dict:
  return await asyncio.to_thread(_read, "user")


def _title(value) -> str:
  text = " ".join(str(value or "").split())
  return text[:200] or "Untitled pull request"


async def _open_row(repo: str, number: int, actor_id: str) -> dict:
  from app.routes import contribution_owner_grants as sheets
  pull = await asyncio.to_thread(_read, f"repos/{repo}/pulls/{number}")
  name = f"{repo}#{number}"
  author = pull.get("user") or {}
  if str(author.get("id") or "") != actor_id:
    raise HTTPException(403, f"{name} is not your pull request (it was opened by {author.get('login') or 'someone else'}). "
                             "A set card lists only your own. Nothing was asked.")
  if pull.get("merged"):
    raise HTTPException(409, f"{name} is already merged. Nothing was asked.")
  if pull.get("state") != "open":
    raise HTTPException(409, f"{name} is closed. Nothing was asked.")
  full = ((pull.get("base") or {}).get("repo") or {}).get("full_name") or repo
  return {"repo": full, "number": number, "title": _title(pull.get("title")),
          "changes": sheets._pull_changes(pull)}


def _new_pull_repo(record: dict) -> str | None:
  """The repository a prepared new pull request opens in, or None when the record is not one the card can list.
  One rule for the row the owner is shown and for the record later sent."""
  from app.github_contribution_git import _validate_repo_slug
  from app.contribution_errors import ContributionSubmitError
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  if record.get("type") != "pr" or plan.get("action") != "pr" or isinstance(plan.get("stack"), dict):
    return None
  try:
    return _validate_repo_slug(plan.get("repo") or record.get("repo"))
  except ContributionSubmitError:
    return None


def _public_words(record: dict) -> dict:
  """What a prepared pull request shows on GitHub beside its code: title, description, labels, screenshots.
  Raises ContributionSubmitError when GitHub could not publish it exactly."""
  from app import contribution_screenshots, github_contributions
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  title, body = github_contributions._exact_reviewed_pr_text(record)
  return {"title": title, "body": body, "labels": github_contributions._reviewed_pr_labels(plan),
          "screenshots": contribution_screenshots.plan_entries(plan)}


def _approved_shape(record: dict) -> str:
  """Digest of what the owner's tick fixes about a prepared new pull request: its repository, branch and public
  words. The record file is the agent's to write, so the push compares this; only its reviewed code may move on."""
  from app import owner_grants
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  return owner_grants.sha256_json({"repo": str(_new_pull_repo(record)).lower(),
                                   "branch": plan.get("branch") or record.get("branch"), **_public_words(record)})


def _require_code_only(record: dict, live: dict) -> None:
  """An update under a set card pushes reviewed code to the pull request's own branch and changes nothing else."""
  from app import github_contributions
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  if isinstance(plan.get("successor"), dict):
    raise HTTPException(403, "This update replaces the branch after its parent merged, which a set card does not "
                             "allow. Nothing was sent.")
  words = _public_words(record)
  on_it = {str(label.get("name") or "").casefold() for label in live.get("labels") or [] if isinstance(label, dict)}
  if ((words["title"], words["body"]) != github_contributions._reviewed_existing_pr_metadata(record)
      or words["screenshots"] or any(label.casefold() not in on_it for label in words["labels"])):
    raise HTTPException(403, WORDS_CHANGE)


async def _prepared_row(db: Session, record_id: str) -> dict:
  from app import fs_locks
  from app.contribution_errors import ContributionSubmitError
  from app.routes import contribution_owner_grants as sheets
  from app.routes import github as publication
  app = sheets._contribute_install(db)
  async with fs_locks.app_storage_lock(app.id):
    try:
      record = publication._read_record(publication._record_paths(app.id, record_id)[0])
    except HTTPException as exc:
      raise HTTPException(404, f"No prepared pull request {record_id} in Contribute. Nothing was asked.") from exc
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  repo = _new_pull_repo(record)
  if repo is None or record.get("status") != "prepared":
    raise HTTPException(409, f"Contribute record {record_id} is not a prepared new pull request. Name an open "
                             "pull request by its repo and number. Nothing was asked.")
  try:
    title, shape = _public_words(record)["title"], _approved_shape(record)
  except ContributionSubmitError as exc:
    raise HTTPException(409, f"{exc.message} Nothing was asked.") from exc
  return {"repo": repo, "number": None, "title": _title(title), "changes": sheets._stat_changes(plan.get("diff_stat")),
          "app_id": app.id, "record_id": record_id, "shape": shape}


def _identity(row: dict) -> tuple:
  return ("record", row["app_id"], row["record_id"]) if row.get("record_id") else (
    "pull", row["repo"].lower(), row["number"])


async def ask(db: Session, principal, body: PullSetAsk) -> dict:
  """Record the owner's set card for these pull requests, open for their answer; never answered here."""
  from app import chat_queue
  from app.routes import contribution_reviews as routes
  routes._chat_status_actor(db, principal, "set-card")
  actor = await connected_actor()
  actor_id = str(actor.get("id") or "")
  if not actor_id:
    raise HTTPException(409, "Connect GitHub before asking for this approval.")
  rows: list[dict] = []
  for item in body.pulls:
    row = (await _prepared_row(db, item.record_id) if item.record_id
           else await _open_row(item.repo, item.number, actor_id))
    if any(_identity(seen) == _identity(row) for seen in rows):
      raise HTTPException(422, "Each pull request is listed once.")
    rows.append(row)
  rows = [{"id": f"p{index}", **row} for index, row in enumerate(rows, 1)]
  digest = hashlib.sha256(json.dumps({"actor": actor_id, "rows": rows}, sort_keys=True).encode()).hexdigest()
  spec = owner_input_requests.normalize_spec({
    "kind": owner_input_requests.APPROVAL, "prompt": PROMPT, "context": "\n".join((UNTICK, ALLOWS, ENDS)),
    "options": OPTIONS, "work_key": f"pull-set:{digest}"})
  spec[SPEC_FIELD] = {"v": 1, "actor_id": actor_id, "rows": rows}
  key = KEY_PREFIX + digest[:40]
  async with chat_queue.get_transition_lock(f"pull-set-ask:{principal.chat_id}"):
    routes._chat_status_actor(db, principal, "set-card")
    existing = owner_input_requests.open_request_by_key(db, principal.chat_id, key)
    if existing is not None:
      return {"card_id": existing.id, "state": "waiting_for_owner"}
    if any(card.status == "open" for card in _set_cards(db, principal.chat_id)):
      raise HTTPException(409, "This conversation already has an open set card. Wait for the owner's answer, "
                               "or withdraw it with owner_input first.")
    try:
      owner_input_requests.require_can_add(db, principal.chat_id, spec)
    except ValueError as exc:
      raise HTTPException(409, str(exc)) from exc
    run = db.get(models.ChatRun, principal.run_id)
    card = models.OwnerInputRequest(
      id=str(uuid.uuid4()), chat_id=principal.chat_id, goal_id=run.goal_id if run else None,
      created_by_run_id=principal.run_id, key=key, revision=1, spec_json=spec, blocks_json={}, status="open")
    db.add(card)
    db.commit()
    return {"card_id": card.id, "state": "waiting_for_owner"}


# ---- Merging -------------------------------------------------------------------

_OPINIONS = ('query($id:ID!,$after:String){node(id:$id){... on PullRequest {latestOpinionatedReviews(first:100, '
             'after:$after){pageInfo{hasNextPage endCursor} nodes{state author{login} '
             'authorCanPushToRepository commit{oid}}}}}}')
OPINION_PAGES = 10


def review_opinions(gh, cwd, pr_id: str) -> list[dict]:
  """Each reviewer's latest approval or change request (comments never replace one), read to the last page, and
  whether they may write to the repository: anyone on GitHub can approve a public pull request.

  Raises HTTPException when GitHub cannot answer in full: a review not read
  could be the change request that must stop a merge.
  """
  found, cursor = [], None
  for _ in range(OPINION_PAGES):
    flags = ["-f", f"query={_OPINIONS}", "-f", f"id={pr_id}"] + (["-f", f"after={cursor}"] if cursor else [])
    try:
      result = json.loads(gh(cwd, "api", "graphql", *flags).stdout)
    except Exception as exc:  # any failure is an unread review
      raise HTTPException(409, REVIEWS_UNREADABLE) from exc
    reviewed = ((result.get("data") or {}).get("node") or {}).get("latestOpinionatedReviews") \
      if isinstance(result, dict) else None
    nodes = reviewed.get("nodes") if isinstance(reviewed, dict) else None
    paging = reviewed.get("pageInfo") if isinstance(reviewed, dict) else None
    if not isinstance(result, dict) or result.get("errors") or not isinstance(nodes, list) or not isinstance(paging, dict):
      raise HTTPException(409, REVIEWS_UNREADABLE)
    found += [{"by": str((node.get("author") or {}).get("login") or "").lower(), "state": node.get("state"),
               "writer": node.get("authorCanPushToRepository") is True,
               "commit": (node.get("commit") or {}).get("oid")} for node in nodes if isinstance(node, dict)]
    cursor = paging.get("endCursor")
    if paging.get("hasNextPage") is not True:
      return found
    if not cursor:
      break
  raise HTTPException(409, REVIEWS_UNREADABLE)


def open_findings(db: Session, principal, body) -> frozenset:
  """The versions this conversation's newest review run with a verdict on the pull request found problems in since
  its last independent all-clear."""
  from app import contribution_review_runs as reviews
  from app.routes import contribution_reviews as routes
  wanted = reviews.key(body.model_dump())
  for run in routes._chat_runs_naming(db, principal, body):  # newest first
    db.refresh(run)
    verdicts = reviews.verdicts((run.outcomes_json or {}).get(wanted, {}))
    if verdicts:
      since = itertools.takewhile(lambda verdict: verdict.get("state") != "all_clear", reversed(verdicts))
      return frozenset(verdict.get("head_sha") for verdict in since)
  return frozenset()


def _approved_by_another(repo: str, head_sha: str, base_sha: str, me: str, opinions: list[dict], *,
                         carry: bool) -> bool:
  """Whether another account that may write to the repository approved ``head_sha`` or, with ``carry``, an earlier
  version whose own change is proven the same against the target branch's tip ``base_sha`` (contribution_same_work)."""
  from app import contribution_same_work as same_work
  from app.routes import contribution_reviews as routes
  approvals = [dict(o) for o in opinions if o["state"] == "APPROVED" and o["writer"] and o["by"] and o["by"] != me]
  if any(approval["commit"] == head_sha for approval in approvals):
    return True
  if carry:
    same_work.mark_carried_approvals(routes._gh, _platform(), repo, base_sha, head_sha, approvals, author=me)
  return any(approval.get("sameWork") is True for approval in approvals)


def _require_reviewed_head(repo: str, number: int, head_sha: str, base_sha: str, findings: frozenset, *,
                           approval_needed: bool) -> None:
  """No reviewer's latest review asks for changes and, without this chat's all-clear, another account's
  approval covers ``head_sha``. While this chat's own review has ``findings``, only an approval of a later
  version itself does: merging the target branch in fixes nothing."""
  from app.routes import contribution_reviews as routes
  pull = _read(f"repos/{repo}/pulls/{number}")
  actor = _read("user")
  if (pull.get("head") or {}).get("sha") != head_sha or not isinstance(pull.get("node_id"), str):
    raise HTTPException(409, "The pull request changed since you looked. Nothing was sent.")
  opinions = review_opinions(routes._gh, _platform(), pull["node_id"])
  if any(opinion["state"] == "CHANGES_REQUESTED" for opinion in opinions):
    raise HTTPException(403, CHANGES_REQUESTED)
  if not approval_needed:
    return
  if head_sha in findings:
    raise HTTPException(403, FINDINGS_OPEN)
  if not _approved_by_another(repo, head_sha, base_sha, str(actor.get("login") or "").lower(), opinions,
                              carry=not findings):
    raise HTTPException(403, NOT_REVIEWED)


async def merge_conditions(db: Session, principal, body) -> tuple[dict, object, frozenset]:
  """What a merge under a set card needs, read from GitHub now: the owner's own pull request, every check on the
  exact head passed, no outstanding change request, and a passing review. That review is this conversation's
  independent all-clear on this head and the live base, or another account's approval (`_approved_by_another`):
  a run whose all-clear is missing, or was outrun by the target branch, asks for no more than having no run.
  Returns the run evidence ({} when the approval decides), the account id and the open findings judged here:
  the merge is refused when these change before its write."""
  from app.routes import contribution_reviews as routes
  findings = open_findings(db, principal, body)
  try:
    # An all-clear older than the open findings, whichever version they are about, does not count.
    evidence = routes._run_evidence(db, principal, body) if not findings else None
  except HTTPException:  # the run has no all-clear on this head
    evidence = None
  facts = await asyncio.to_thread(routes._read_cited_facts, routes._gh, _platform(), body, "merge")  # unsettled: read-only (GitHub account, pull request, base tip and checks)
  if evidence is not None and evidence["base_sha"] != facts["base_sha"]:
    evidence = None
  routes._check_cited_facts(facts, evidence, "merge", body.head_sha)
  await asyncio.to_thread(_require_reviewed_head, body.repo, body.number, body.head_sha, facts["base_sha"], findings,  # unsettled: read-only (GitHub pull request, reviews and comparisons)
                          approval_needed=not evidence)
  return evidence or {}, facts["actor_id"], findings


def merge_guard(evidence: dict, body, actor_id, findings: frozenset):
  """The same conditions on the facts the merge itself reads, and the reviews read again just before the write."""
  from app.routes import contribution_reviews as routes
  cited = routes._cited_merge_guard(evidence, body.head_sha, actor_id)

  async def guard(target, pull, checks):
    cited(target, pull, checks)
    await asyncio.to_thread(_require_reviewed_head, body.repo, body.number, body.head_sha, target["base_sha"],  # unsettled: read-only (GitHub pull request, reviews and comparisons)
                            findings, approval_needed=not evidence)
  return guard


def note_merge(db: Session, card_id: str, repo: str, number: int, state: str) -> None:
  """GitHub confirmed a merge this card covered (``merged``), or took it into its merge queue (``queued``):
  the row says so without another read."""
  card = db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  row = _row_for_pull(card, repo, number) if card is not None and is_set_card(card.spec_json) else None
  if row is not None:
    _merge_outcome(db, card, {"states": {row["id"]: state}})


# ---- Pushing -------------------------------------------------------------------

def _require_reviewed_record(record: dict) -> None:
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  review = record.get("quality_review") if isinstance(record.get("quality_review"), dict) else {}
  head, diff = plan.get("head_sha"), plan.get("diff_sha256")
  if not (isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head) and isinstance(diff, str)
          and re.fullmatch(r"[0-9a-f]{64}", diff) and review.get("state") == "all_clear"
          and review.get("reviewed_head_sha") == head and review.get("reviewed_diff_sha256") == diff):
    raise HTTPException(403, REVIEW_MISSING)


def _cover_push(db: Session, card, app_id: int, record_id: str, record: dict) -> tuple[dict, tuple[str, int] | None]:
  """The card's cover for sending this record, and the open pull request it updates (None for a new one).
  Reads only the database; 403 or 409 when the card does not cover it now."""
  from app.contribution_errors import ContributionSubmitError
  from app.routes import github as publication
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  if plan.get("action") == "pr":
    row = _row_for_record(card, app_id, record_id)
    if row is not None and _pull_of(card, row) is not None and ended(card) is None:
      raise HTTPException(409, f"This prepared pull request is already open as {row['repo']}#{_pull_of(card, row)[1]}. "
                               "Nothing was sent.")
    return _require_covered(db, card, row, lambda other: _row_for_record(other, app_id, record_id) is not None,
                            f"Contribute record {record_id}"), None
  try:
    repo, number, _head_repository, _branch = publication._prepared_existing_pr_target(record)
  except ContributionSubmitError as exc:
    raise HTTPException(409, exc.message) from exc
  return _require_covered(db, card, _row_for_pull(card, repo, number),
                          lambda other: _row_for_pull(other, repo, number) is not None, f"{repo}#{number}"), (repo, number)


def push_recheck(chat_id: str, card_id: str, *, app_id: int, record_id: str, record: dict):
  """The card asked again right before each public write of a push `require_push_approved` accepted.

  Between that check and the write lie waits for locks, GitHub reads and the
  pre-push checks: a Stop, a newer card's answer or the seventh day's end
  meanwhile refuses the write. It reads only the database, in a session of
  its own, because the push runs on a worker thread. A pull request already
  opened by this push is not asked about again.
  """
  from app.contribution_errors import ContributionSubmitError

  def check() -> None:
    with SessionLocal() as db:
      try:
        _cover_push(db, _card(db, chat_id, card_id), app_id, record_id, record)
      except HTTPException as exc:
        # An earlier write may be public by now, so the reason alone is said here.
        raise ContributionSubmitError(str(exc.detail).removesuffix(" Nothing was sent."), exc.status_code,
                                      code="set_card_ended") from exc
  return check


async def require_push_approved(db: Session, principal, card_id: str, *, app_id: int, record_id: str,
                                record: dict) -> dict:
  """Accept a live set card as the owner's approval to send this exact prepared record; 403 before anything is sent.

  ``record`` is the frozen record the publication route binds its claim to
  (its expected_record), so what is checked here is what is sent. The caller
  is this conversation's live top-level agent; the card covers the pull
  request: for a new one, the row naming this exact record, not opened yet,
  with the repository, branch and public words it had when the owner was asked
  (the caller also has the push create that branch, never move one); for an
  update, the row whose pull request the record updates, changing its code
  only. The record's
  review is all clear for its exact head and diff, and the connected account
  is the card's. Returns ``{id, row, actor_id}``: the
  caller holds every write of the publication to that account.
  """
  from app.routes import contribution_reviews as routes
  from app.contribution_errors import ContributionSubmitError
  routes._chat_status_actor(db, principal, "set-card")
  card = _card(db, principal.chat_id, card_id)
  _require_reviewed_record(record)
  covered, pull = _cover_push(db, card, app_id, record_id, record)
  try:
    if pull is not None:
      _require_code_only(record, await asyncio.to_thread(_read, "repos/{}/pulls/{}".format(*pull)))
    elif _approved_shape(record) != _row_for_record(card, app_id, record_id)["shape"]:
      raise HTTPException(403, SHAPE_CHANGED)
  except ContributionSubmitError as exc:
    raise HTTPException(409, f"{exc.message} Nothing was sent.") from exc
  actor = await connected_actor()
  if str(actor.get("id") or "") != card.spec_json[SPEC_FIELD].get("actor_id"):
    raise HTTPException(403, ACCOUNT_CHANGED)
  return {**covered, "actor_id": card.spec_json[SPEC_FIELD]["actor_id"]}


_PULL_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([0-9]+)/?$")


def bind_opened(db: Session, app_id: int, record_id: str, url: str, number: int) -> None:
  """Bind every set card row naming this prepared record to the pull request GitHub returned for it.

  Called by the server's own publication paths with what GitHub answered (the
  submit's result, or the observation that settled a lost response), never
  with the record file, which agents can write. A row stays bound once bound:
  it is never moved to another number, and a pull request in another
  repository than the row names is not bound.
  """
  match = _PULL_URL.match(str(url or ""))
  if match is None or type(number) is not int or int(match[2]) != number:
    return
  repo = match[1].lower()
  cards = db.query(models.OwnerInputRequest).populate_existing().filter(
    models.OwnerInputRequest.key.like(f"{KEY_PREFIX}%")).all()
  for card in cards:
    row = _row_for_record(card, app_id, record_id) if is_set_card(card.spec_json) else None
    if row is None or row["repo"].lower() != repo or row["id"] in _bound(card):
      continue
    _merge_outcome(db, card, {"bound": {row["id"]: number}})


# ---- Stop and the owner's view --------------------------------------------------

def _merge_outcome(db: Session, card, patch: dict) -> None:
  """Merge ``patch`` into the card's outcome in one database statement.

  Stop, a read of the states and a merge's result can be saved at the same
  moment, from different threads. None of them reads the outcome and writes
  it back whole, so none can undo another's, a Stop least of all.
  """
  column = models.OwnerInputRequest.outcome_json
  db.execute(update(models.OwnerInputRequest).where(models.OwnerInputRequest.id == card.id).values(
    outcome_json=func.json_patch(func.coalesce(type_coerce(column, String), "{}"), json.dumps(patch))),
    execution_options={"synchronize_session": False})
  db.commit()
  db.refresh(card)


def stop(db: Session, card_id: str) -> None:
  """The owner's Stop: idempotent, and every later check of the card refuses."""
  card = db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  if card is None or not is_set_card(card.spec_json):
    raise HTTPException(404, NO_CARD)
  if ended(card) is None:
    _merge_outcome(db, card, {"stopped_at": now_naive_utc().isoformat() + "Z"})


def _row_state(card, row: dict) -> str:
  if _pull_of(card, row) is None:
    return "not_open"
  return (_outcome(card).get("states") or {}).get(row["id"]) or "open"


def view(card) -> dict:
  """The card as its record shows it: each row's state, whether it is live, and why it ended."""
  reason = ended(card)
  chosen = set(ticked(card))
  return {"id": card.id, "live": reason is None, "ended": reason, "ended_text": ENDED.get(reason) if reason else None,
          "expires_at": (card.answered_at + LIFETIME).isoformat() + "Z" if card.answered_at else None,
          "rows": [{**_public_row(card, row), "ticked": row["id"] in chosen, "state": _row_state(card, row)}
                   for row in _rows(card)]}


def _states_now(pulls: dict[str, tuple[str, int]]) -> dict[str, str]:
  """Each pull request's state now, in one GitHub read; one GitHub did not answer for is left out."""
  from app.routes import contribution_reviews as routes
  asked = []
  for row_id, (repo, number) in pulls.items():
    owner, name = repo.split("/", 1)
    asked.append(f"{row_id}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"
                 f"{{pullRequest(number:{int(number)}){{state mergeQueueEntry{{id}}}}}}")
  try:
    answer = json.loads(routes._gh(_platform(), "api", "graphql", "-f", f"query={{{' '.join(asked)}}}",
                                   check=False).stdout or "{}")
  except Exception:  # any failure is an unread state
    return {}
  data = answer.get("data") if isinstance(answer, dict) else None
  states = {}
  for row_id in pulls:
    pull = ((data or {}).get(row_id) or {}).get("pullRequest") or {}
    if pull.get("state") in ("OPEN", "CLOSED", "MERGED"):
      states[row_id] = "queued" if pull["state"] == "OPEN" and pull.get("mergeQueueEntry") else pull["state"].lower()
  return states


async def read_view(db: Session, card_id: str, *, chat_id: str | None = None, fresh: bool = False) -> dict:
  """The card's view, reading its open rows from GitHub once when its last read is older than `STATES_FRESH`.

  An ended card shows what was last read, except while a ticked pull request
  is in GitHub's merge queue: that one can still merge. ``fresh`` reads at
  once: Stop's answer says which ones those are. An agent (``chat_id``) reads
  only its own conversation's cards.
  """
  card = db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  if card is None or not is_set_card(card.spec_json) or (chat_id is not None and card.chat_id != chat_id):
    raise HTTPException(404, NO_CARD)
  outcome = _outcome(card)
  read_at = outcome.get("states_read_at")
  stale = not read_at or now_naive_utc() - datetime.fromisoformat(read_at.removesuffix("Z")) >= STATES_FRESH
  queued = any((outcome.get("states") or {}).get(row_id) == "queued" for row_id in ticked(card))
  pulls = {row["id"]: _pull_of(card, row) for row in _rows(card) if _pull_of(card, row)}
  if pulls and (fresh or stale and (ended(card) is None or queued)):
    states = await asyncio.to_thread(_states_now, pulls)
    _merge_outcome(db, card, {"states": states, "states_read_at": now_naive_utc().isoformat() + "Z"})
  return view(card)
