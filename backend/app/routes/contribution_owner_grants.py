"""The owner's confirm sheet, server side: describe an action, then mint its grant.

The shell sends identifiers only (app, action, the route's path parameters and
its request body). The words the owner reads are built here from facts the
server holds (stored review rows, a live GitHub read, the chat's title) or
from a body that is itself the payload (a note, the people asked). Mint
rebuilds the same words and refuses, 409 owner_grant_changed, when they differ
from what the owner saw. Only the owner's own browser session can preview or
mint: an app, an agent or a shared-browser guest is refused.

The preview only reads the facts it shows. The route does its own checks and
may still refuse after the owner confirmed: the grant then expires unused, or
is burned when the route had already spent it, and the owner confirms again.

``GUARDED`` is the one list of actions a grant can cover. Each entry names the
route's own request model, so preview, mint and the route that spends the
grant (owner_grants.consume_owner_grant) parse one request the same way.
"""

import asyncio
import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app import contribution_direct_merge as direct_merge
from app import contribution_pr_machine as machine
from app import contribution_pull_status as pull_status
from app import contribution_review_post_findings as post_findings
from app import contribution_review_runs as reviews
from app import app_connections, contribution_records, github_auth, models, owner_grants, private_shares, schemas
from app import github_contribution_git as git_ops
from app import owner_input_requests
from app import store_owner_grants as store
from app.config import get_settings
from app.database import get_db
from app.deps import Principal, get_agent_run_principal, get_principal, reject_cross_site
from app.contribution_errors import ContributionSubmitError
from app.github_contributions import _validate_submit_app, publication_approval_sha256
from app.manifest_identity import parse_root_manifest, requested_manifest_source
from app.resource_access import get_active_chat_or_404
from app.routes import app_devices
from app.routes import contribution_reviews as routes
from app.routes import github as publication

router = APIRouter(prefix="/api/owner-grants", tags=["owner-grants"])

# Where Contribute is published; GitHub compares owner/repo case-insensitively.
_CONTRIBUTE_REPOSITORY = ("mobius-os", "app-contribute")

MERGE_VERBS = {"squash": "Squash and merge", "merge": "Merge", "rebase": "Rebase and merge",
               None: "Add to the merge queue"}
REVIEW_EVENTS = {"APPROVE": ("Approve", "an approval"), "REQUEST_CHANGES": ("Request changes", "a request for changes"),
                 "COMMENT": ("Post comment", "a comment")}
# The words for the verdict decisions that send nothing new to GitHub: headline, verb, tone, result.
QUIET_VERDICTS = {
  "discard": ("Discard the proposed verdict on {pr}", "Discard", "plain",
              "The proposed review is thrown away. Nothing is sent to GitHub."),
  "dismiss": ("Discard the unconfirmed verdict on {pr}", "Discard", "plain",
              "Stops waiting for GitHub to confirm it. Nothing is sent to GitHub."),
  "continue_merge": ("Continue the merge of {pr}", "Continue merge", "caution",
                     "The review agent continues the guarded merge of the approval GitHub already holds. "
                     "Merging still checks GitHub first."),
}


# What each push mode of a follow-up grant lets an agent do without asking.
FOLLOW_MODES = {
  "auto": "When reviews, failing checks or conflicts arrive, an agent pushes its fix to this branch without asking.",
  "ask": "An agent only prepares each fix. Nothing is pushed until you approve it: Update PR in Contribute, or its card in chat.",
}


class RespondPostResult(BaseModel):
  """The prepared response a Post covers, as the Post helper names it; the chat is the caller's own."""
  model_config = ConfigDict(extra="forbid")
  repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256)
  number: int = Field(ge=1)
  result_id: str = Field(pattern=r"^r-[0-9a-f]{12}$")
  digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class RespondPost(RespondPostResult):
  chat_id: str = Field(min_length=1, max_length=64)


@dataclass(frozen=True)
class Ask:
  """One request to describe: who asks, for which app, the route's path parameters and parsed body."""
  db: Session
  principal: Principal
  app_id: int
  scope: dict[str, str]
  body: Any


def _github_app(ask: Ask) -> str | None:
  """The asking app's install nonce, checked as its own token is at a GitHub
  route, which needs github_access."""
  return _validate_submit_app(
    ask.app_id, Principal(owner=ask.principal.owner, app_id=ask.app_id, scope="app"), ask.db)


@dataclass(frozen=True)
class Guarded:
  model: type[BaseModel]  # the guarded route's own request model
  # The sheet: headline, facts, verb, tone. With the body to bind when that comes from the same reads (publish).
  describe: Callable[[Ask], Awaitable[dict | tuple[dict, BaseModel]]]
  scope: tuple[str, ...] = ()  # the route's path parameters besides the app id
  app_nonce: Callable[[Ask], str | None] = _github_app  # may this app ask; its install nonce
  # The body the grant is bound to, when the route binds more than the request
  # names (the state it was confirmed in); the route spends it with the same.
  bound: Callable[[Ask], BaseModel] | None = None


def _fact(label: str, value) -> dict:
  return {"label": label, "value": str(value)}


def _sheet(headline: str, facts: list[dict], verb: str, tone: Literal["plain", "caution"]) -> dict:
  return {"headline": headline, "facts": facts, "verb": verb, "tone": tone}


async def _read(fn, *args):
  """Run one of the effect modules' own GitHub reads, which refuse in the route's own words."""
  return await asyncio.to_thread(fn, routes._gh, Path(get_settings().data_dir) / "platform", *args)


async def connected_actor_id() -> str:
  """The connected GitHub account's id, read now; empty when GitHub names none."""
  actor = await _read(reviews.read, "user")
  return str(actor.get("id") or "") if isinstance(actor, dict) else ""


def _pull_facts(body, pull: dict) -> list[dict]:
  return [
    _fact("Pull request", f"{body.repo}#{body.number}: {pull.get('title')}"),
    _fact("Author", (pull.get("user") or {}).get("login")),
    _fact("Branch", f"{pull['head']['ref']} → {pull['base']['ref']}"),
    _fact("Version", body.head_sha[:7]),
  ]


def _standing(facts: dict) -> dict:
  return _fact("Where it stands", machine.decide(facts)["headline"])


def _chat_card(sheet: dict, identity: dict, title, changes: dict | None = None, own: list[dict] = (),
               links: list[dict] = ()) -> dict:
  """A chat approval's sheet: `context` is what the owner reads there, `identity` what the approval pins.

  The card says what Contribute's own card says, the pull request's title and
  size (`changes`, drawn as its own line), then only what this action itself
  sends or allows (`own`, which owner_input_requests.shown_whole keeps from
  being cut short), or what may stop it (a merge's tests nobody has started).
  The version, branch and account are pinned and checked; an action reads
  them out only when they are what it allows (a follow's or an update's pushes).
  A pull request's description is never written out: `links` opens it.
  """
  if not identity.get("actor_id"):
    raise HTTPException(409, "Connect GitHub before asking for this approval.")
  # Quoted and on one line, so a title written to look like a fact is not read as Möbius's own words.
  quoted = f"“{' '.join(str(title).split())}”" if title else ""
  lines = [quoted, *(owner_input_requests.fact_line(fact["label"], fact["value"]) for fact in own)]
  return {**sheet, "identity": identity, "changes": changes, "links": list(links),
          "context": "\n".join(line for line in lines if line)}


def _contribute_link(app: models.App, label: str, intent: str) -> dict:
  return {"label": label, "url": f"/shell/?app={app.slug}&intent={quote(intent, safe='')}"}


def _changes(files, added, removed, earlier=0) -> dict | None:
  """How much an action changes, or nothing when a count is not known; ``earlier`` counts the paths only its
  earlier commits touch (reviewed_changes), named when there are any."""
  if not all(isinstance(count, int) for count in (files, added, removed)):
    return None
  return {"files": files, "added": added, "removed": removed, **({"earlier": earlier} if earlier else {})}


def _pull_changes(pull: dict) -> dict | None:
  return _changes(pull.get("changed_files"), pull.get("additions"), pull.get("deletions"))


def _stat_changes(diff_stat) -> dict | None:
  """The counts in git's own `--shortstat` line, which leaves out a zero side."""
  if not diff_stat:
    return None
  found = (re.search(rf"(\d+) {side}", diff_stat) for side in ("file", "insertion", "deletion"))
  return _changes(*(int(match[1]) if match else 0 for match in found))


async def _describe_merge(ask: Ask, *, chat_approval=False) -> dict:
  body = ask.body
  target, repo, pull, checks, facts = await _read(direct_merge._read_mergeable_pull, body)
  if chat_approval:
    # Never ask the owner to approve a merge the merge guard will refuse (UNSTABLE, a working agent, ...).
    # The owner's own Merge button keeps its sheet: the "Where it stands" line helps them decide.
    async with routes._chat_status_job(ask.db, ask.principal.owner.id, body.repo, body.number) as job:
      direct_merge._require_clear(target, repo, pull, checks, {**facts, "job": job()})
  method = direct_merge._method_to_send(body.method, repo, checks)
  verb = MERGE_VERBS[method]
  waiting = await _read(direct_merge.waiting_test_runs, body)
  notes = [_fact("Tests not started", f"Someone must press Approve and run on GitHub for: {', '.join(waiting)}. "
                                      "If the project requires them, GitHub refuses this merge.")] if waiting else []
  sheet = _sheet(f"Merge {body.repo}#{body.number}", [
    *_pull_facts(body, pull), _fact("Method", verb),
    _fact("Result", "Merges on GitHub with your connected account. This cannot be undone."),
    _standing(facts), *notes,
  ], verb, "caution")
  if chat_approval:
    identity, _actor = await _read(direct_merge.merge_identity, target, method)
    # The approval pins the method, so its headline names it.
    pr = f"{body.repo}#{body.number}"
    sheet["headline"] = f"{verb} {pr}" if method else f"Add {pr} to the merge queue"
    return _chat_card(sheet, identity, pull.get("title"), _pull_changes(pull), notes)
  return sheet


def _asked_of(body) -> list[dict]:
  """People and note of a status change whose body is itself the payload, shown exactly as sent."""
  if isinstance(body, routes.ReviewerRequest):
    return [_fact("Asking", ", ".join(body.reviewers))]
  if isinstance(body, routes.ApprovalRequest):
    return [_fact("Asking", ", ".join(body.people)), _fact("Note, exactly as posted", body.note)]
  return []


async def _describe_status(ask: Ask, name: str, *, chat_approval=False) -> dict:
  """A status change on a pull request, in the PR machine's own words for that action."""
  change, body = pull_status.CHANGES[name], ask.body
  target, pull, facts = await _read(pull_status._read_pull_facts, body)
  action = next((a for a in machine.decide(facts)["actions"] if a["id"] == change.machine_action), None)
  if action is None:  # the machine has no words for an action this role does not have
    raise HTTPException(409, machine.action_blocker(facts, change.machine_action))
  # The sheet is the confirmation the Close action's own detail ("Asks you to confirm first.") promises.
  detail = [_fact("What happens", action["detail"])] if action["detail"] and name != "close" else []
  sheet = _sheet(f"{action['title']}: {body.repo}#{body.number}",
                 [*_pull_facts(body, pull), *detail, *_asked_of(body), _standing(facts)], action["title"],
                 "caution" if name in ("close", "ask-approval") else "plain")
  if chat_approval:
    return _chat_card(sheet, pull_status.status_identity(target), pull.get("title"), _pull_changes(pull), _asked_of(body))
  return sheet


def _stored_proposal(ask: Ask) -> dict:
  """The run's stored verdict proposal, only when it is the exact one the request names: the sheet quotes its text."""
  body = ask.body
  row = routes._row(ask.db, ask.app_id, ask.scope["run_id"], ask.principal)
  proposal = ((row.outcomes_json or {}).get(reviews.key(body.model_dump())) or {}).get("verdict_proposal") or {}
  if proposal.get("id") != body.proposal_id or proposal.get("head_sha") != body.head_sha:
    raise HTTPException(409, routes.VERDICT_CHANGED)
  return proposal


# A chat verdict card's headline, which says the review it sends in the owner's name.
CHAT_VERDICT_HEADLINES = {"APPROVE": "Approve {pr} on GitHub", "REQUEST_CHANGES": "Request changes on {pr}",
                          "COMMENT": "Post a review comment on {pr}"}
VERDICT_MERGE_FOLLOWS = "The merge this review was started for continues once GitHub's checks and rules allow it."


async def _describe_verdict(ask: Ask, *, chat_approval=False) -> dict:
  body = ask.body
  pr = f"{body.repo}#{body.number}"
  facts = [_fact("Pull request", pr), _fact("Version", body.head_sha[:7])]
  if body.decision != "submit":
    headline, verb, tone, result = QUIET_VERDICTS[body.decision]
    return _sheet(headline.format(pr=pr), [*facts, _fact("Result", result)], verb, tone)
  proposal = _stored_proposal(ask)
  event = body.event or proposal.get("event")
  text = proposal.get("comment_body" if event == "COMMENT" else "body")
  if event not in REVIEW_EVENTS or not text:
    raise HTTPException(409, routes.VERDICT_CHANGED)
  verb, words = REVIEW_EVENTS[event]
  sheet = _sheet(f"Post {words} on {pr}", [*facts, _fact("Posted exactly as", text)], verb, "caution")
  if not chat_approval:
    return sheet
  # Never ask the owner to approve a verdict that cannot be sent: one already
  # decided, another account, or a pull request that moved on or closed.
  if proposal.get("state") != "proposed":
    raise HTTPException(409, "This verdict was already submitted or discarded. Nothing is waiting on the owner.")
  row = routes._row(ask.db, ask.app_id, ask.scope["run_id"], ask.principal)
  await _run_account(row)
  pull = await _read_pull(body.repo, body.number)
  if pull.get("state") != "open" or pull.get("merged"):
    raise HTTPException(409, "The pull request is no longer open. Nothing was asked.")
  if not proposal.get("moved_to") and (pull.get("head") or {}).get("sha") != body.head_sha:
    raise HTTPException(409, routes.VERDICT_CHANGED)
  sheet["headline"] = CHAT_VERDICT_HEADLINES[event].format(pr=pr)
  own = [_fact("Review, exactly as posted", text)]
  if event == "APPROVE" and row.mode == "review_merge":
    own.append(_fact("Then", VERDICT_MERGE_FOLLOWS))
  return _chat_card(sheet, routes.verdict_identity(row, proposal), pull.get("title"), _pull_changes(pull), own)


async def _describe_post_findings(ask: Ask, *, chat_approval=False) -> dict:
  """A finished private review going out as a plain comment: the sheet quotes the exact words."""
  body = ask.body
  row = routes._row(ask.db, ask.app_id, ask.scope["run_id"], ask.principal)
  _item_key, target, item = routes._saved_item(row, body)
  words = post_findings.preview(item, target)
  if words["preview_sha256"] != body.preview_sha256:
    raise HTTPException(409, post_findings.CHANGED)
  pr = f"{body.repo}#{body.number}"
  sheet = _sheet(f"Post a comment on {pr}", [
    _fact("Pull request", pr), _fact("Version", body.head_sha[:7]),
    _fact("Result", "A plain comment review from your connected account. Not an approval or a change request."),
    _fact("Posted exactly as", words["body"]),
  ], REVIEW_EVENTS["COMMENT"][0], "caution")
  if not chat_approval:
    return sheet
  # Never ask for a post the route will refuse: another account, or a pull request closed, moved or the owner's own.
  await _run_account(row)
  pull = await _read_pull(body.repo, body.number)
  if pull.get("state") != "open" or pull.get("merged"):
    raise HTTPException(409, "The pull request is no longer open. Nothing was asked.")
  if (pull.get("head") or {}).get("sha") != body.head_sha:
    raise HTTPException(409, "The pull request moved since this review. Nothing was asked.")
  if str((pull.get("user") or {}).get("id") or "") == row.github_actor_id:
    raise HTTPException(409, "A review of your own pull request stays private. Nothing was asked.")
  sheet["headline"] = CHAT_VERDICT_HEADLINES["COMMENT"].format(pr=pr)
  return _chat_card(sheet, routes.post_findings_identity(row, body), pull.get("title"), _pull_changes(pull),
                    [_fact("Review, exactly as posted", words["body"])])


async def describe_chat_held_verdict(ask: Ask) -> dict:
  """A chat card for Post it anyway: saves the held-back review as a proposal worded for the commit it covered.

  It sends nothing; the owner then approves sending that proposal on its own verdict card.
  """
  from app import contribution_review_held as held
  body = ask.body
  row = routes._row(ask.db, None, ask.scope["run_id"], ask.principal)
  _item_key, target, item = routes._saved_item(row, body)
  if not held.mark(item, routes._proposes_verdict(row)):
    raise HTTPException(409, held.NOT_HELD)
  await _run_account(row)
  now = await held.current_head(routes._gh, Path(get_settings().data_dir) / "platform", target)
  if not now:
    raise HTTPException(409, held.UNCONFIRMED)
  if now == target["head_sha"]:
    raise HTTPException(409, held.NOT_MOVED)
  pull = await _read_pull(body.repo, body.number)
  pr = f"{body.repo}#{body.number}"
  event = _held_verdict_event(item)
  own = [_fact("Verdict", REVIEW_EVENTS[event][0]),
         _fact("Reviewed version", f"{target['head_sha'][:7]}; the pull request is now at {now[:7]}"),
         _fact("Result", "Saves this review, worded for the version it covered, as a proposal. Nothing is sent: "
                         "you then approve sending it on its own card.")]
  sheet = _sheet(f"Prepare the held-back review of {pr} for sending", [_fact("Pull request", pr), *own],
                 "Post it anyway", "plain")
  identity = {"run_id": row.id, "head_sha": target["head_sha"], "moved_to": now, "event": event,
              "actor_id": row.github_actor_id}
  return _chat_card(sheet, identity, pull.get("title"), _pull_changes(pull), own)


def _held_verdict_event(item: dict) -> str:
  """The verdict a held-back review proposes: from its reviewed judgment, as held.propose builds it."""
  from app import contribution_review_verdicts as verdicts
  try:
    event = verdicts.proposed_event({**item, "state": item.get("reviewed_state", item.get("state"))})
  except KeyError:
    event = None
  if event not in REVIEW_EVENTS:
    raise HTTPException(409, "This review has no verdict to propose. Nothing was asked.")
  return event


async def _run_account(row) -> None:
  """Refuses unless the live connected account is still the one the review run was started with."""
  actor = await _read(reviews.read, "user")
  if not isinstance(actor, dict) or str(actor.get("id") or "") != row.github_actor_id:
    raise HTTPException(409, "The connected GitHub account changed since this review started.")


async def _describe_repair(ask: Ask, *, chat_approval=False) -> dict:
  body = ask.body
  pr = f"{body.repo}#{body.number}"
  if body.decision == "discard":
    return _sheet(f"Discard the proposed repair of {pr}", [
      _fact("Pull request", pr), _fact("Result", "The repair is thrown away. Nothing is pushed.")],
      "Discard", "plain")
  row = routes._row(ask.db, ask.app_id, ask.scope["run_id"], ask.principal)
  _original, target, attempt = routes._proposed_repair(row, body)
  extra = target["scope_extension"]
  sheet = _sheet(f"Push the proposed repair to {pr}", [
    _fact("Pull request", pr), _fact("Pushes to", f"{attempt.get('head_repo')}, branch {attempt.get('head_ref')}"),
    _fact("Version change", f"{attempt['from_sha'][:7]} to {attempt['head_sha'][:7]}"),
    _fact("Changes", attempt.get("diff_stat") or "not available"),
    _fact("Files", ", ".join(attempt.get("files") or []) or "none"),
    *([_fact("Test files you added to its scope", ", ".join(extra))] if extra else []),
    _fact("Result", "A new commit lands on the pull request's branch on GitHub."),
  ], "Push this fix", "caution")
  if chat_approval:
    await _run_account(row)
    return _chat_card(sheet, routes.repair_identity(row, attempt), target.get("title"), _stat_changes(attempt.get("diff_stat")))
  return sheet


async def _describe_repair_scope(ask: Ask, *, chat_approval=False) -> dict:
  """More test files for the next repair of a head the merge queue removed; nothing reaches GitHub."""
  from app import contribution_review_repairs as repairs
  body = ask.body
  pr = f"{body.repo}#{body.number}"
  row = routes._row(ask.db, ask.app_id, ask.scope["run_id"], ask.principal)
  routes._repair_allowed(row)
  files = repairs.checked_scope_extension({"repo": body.repo, "scope_extension": body.files})
  target, _item, _prior = routes.scope_amendment_check(row, body, files)
  added = [_fact("Test files added", ", ".join(files)), _fact("Why", body.reason)]
  sheet = _sheet(f"Let the repair of {pr} also change these test files", [
    _fact("Pull request", pr), _fact("Version", body.head_sha[:7]),
    _fact("Original repair scope", ", ".join(target.get("allowed_files") or []) or "none"),
    *added,
    _fact("Result", "Only the next repair of this exact version may also change these test files. "
                    "Nothing is pushed: each push still needs your approval."),
  ], "Allow these files", "plain")
  if chat_approval:
    await _run_account(row)
    return _chat_card(sheet, routes.scope_identity(row), target.get("title"), own=added)
  return sheet


async def _read_pull(repo: str, number: int) -> dict:
  try:
    return await _read(direct_merge._read_object, f"repos/{repo}/pulls/{number}")
  except direct_merge._READ_FAILURES as exc:
    raise HTTPException(404, direct_merge.UNREADABLE) from exc


def _respond_chat(db: Session, app_id: int, body: RespondPost) -> models.Chat:
  """Bind a Respond wake to an app chat or this PR's recorded source chat.

  A source chat is not generally app-messageable. Only a contribution record
  naming that exact public PR and chat gives this one owner-approved wake a
  destination; no caller-supplied message text crosses this boundary.
  """
  chat = get_active_chat_or_404(db, body.chat_id, load_fields=(
    models.Chat.id, models.Chat.title, models.Chat.created_by_app_id,
  ))
  if chat.created_by_app_id == app_id:
    return chat
  if chat.created_by_app_id is not None:
    raise HTTPException(404, "That conversation was not found.")
  folder = contribution_records.records_dir(app_id)
  if folder.is_symlink():
    raise HTTPException(404, "That conversation is not linked to this pull request.")
  try:
    paths = list(folder.glob("*.json"))
  except OSError:
    paths = []
  # The app controls its ledger, not the owner grant. A fabricated association
  # still needs the owner's host-sheet tap for this chat and this PR.
  for path in paths:
    if path.is_symlink():
      continue
    try:
      record = contribution_records.read_record(path)
    except HTTPException:
      continue
    chats = record.get("chat_ids") if isinstance(record.get("chat_ids"), list) else []
    plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
    if (record.get("id") == path.stem
        and record.get("type") == "pr"
        and record.get("status") in {"prepared", "open", "draft"}
        and plan.get("action") in {"pr", "pr_update"}
        and str(record.get("repo") or "").casefold() == body.repo.casefold()
        and record.get("number") == body.number
        and record.get("url") == f"https://github.com/{body.repo}/pull/{body.number}"
        and body.chat_id in [record.get("chat_id"), *chats]):
      return chat
  raise HTTPException(404, "That conversation is not linked to this pull request.")


def is_contribute(app: models.App) -> bool:
  """Contribute is the package installed from its own repository. A slug can be
  retaken and any manifest can declare this id; only the install's source
  repository is the provenance. (Contribute declares no package_id, so it has
  no source_identity.) A fork install is refused until it is allowed here."""
  root = parse_root_manifest(app.manifest_url or "")
  return (requested_manifest_source(app.manifest_url or "")[1] == "contribute"
          and root is not None and root.repository == _CONTRIBUTE_REPOSITORY)


RESPOND_NOT_THIS_CHAT = ("Only the conversation that prepared this response can ask to post it. Nothing was asked.")
RESPOND_PR_MOVED = ("The pull request moved or closed since this response was prepared, so it cannot be posted. "
                    "Nothing was asked; ask for another Respond pass.")


def _contribute_install(db: Session) -> models.App:
  apps = [app for app in db.query(models.App).filter(models.App.deleted_at.is_(None)).all() if is_contribute(app)]
  if len(apps) != 1:
    raise HTTPException(409, "Contribute is not installed from its own repository, or is installed twice. "
                             "Nothing was asked.")
  return apps[0]


# Text that shows an attached image as `](screenshot:NAME)`: Contribute's post links each such reference to the image
# only once it has uploaded it (respond_screenshots.pin), so that text is quoted as approved, saying so.
_SHOWS_SCREENSHOT = re.compile(r"\]\(screenshot:")
SCREENSHOT_LINKS = "Each screenshot shown in the text below is posted as a link to that image."


def _as_posted(text: str) -> str:
  return "as posted with screenshot links" if _SHOWS_SCREENSHOT.search(text) else "exactly as posted"


def _respond_facts(result: dict) -> list[dict]:
  """Everything the saved result lets a post send in the owner's name, in the order it is sent.

  Every step the digest covers is quoted, even one a failed post already
  receipted: receipts lie outside the digest, so they never hide a step.
  """
  pr = result["pr"]
  own = []
  if result.get("screenshots"):
    own.append(_fact("Screenshots added", "; ".join(
      f"{shot['name']} ({shot['alt']})" if isinstance(shot.get("alt"), str) and shot["alt"] else shot["name"]
      for shot in result["screenshots"]) + ". " + SCREENSHOT_LINKS))
  if result["commits"]:
    titles = "; ".join(str(commit.get("title") or commit["sha"][:7]) for commit in result["commits"])
    own.append(_fact("Commits pushed", f"{len(result['commits'])} to {pr['head_repo']}, branch {pr['head_ref']}: "
                                       f"{titles}"))
  for reply in result["replies"]:
    where = reply.get("reply_to")
    label = f"Reply in review thread {where}" if isinstance(where, int) else "Comment"
    own.append(_fact(f"{label}, {_as_posted(reply['body'])}", reply["body"]))
  if result["description"] is not None:
    own.append(_fact("Description", "Replaced with the new text"))
  if result["rerequest"]:
    own.append(_fact("Asking", ", ".join(result["rerequest"])))
  return own


def _respond_changes(result: dict) -> dict | None:
  files = result.get("files") if result["commits"] else None
  if not isinstance(files, list):
    return None
  counts = [(entry.get("added"), entry.get("removed")) for entry in files if isinstance(entry, dict)]
  if len(counts) != len(files) or not all(isinstance(a, int) and isinstance(r, int) for a, r in counts):
    return None
  return _changes(len(files), sum(a for a, _ in counts), sum(r for _, r in counts))


async def describe_chat_respond_post(db: Session, principal: Principal, body: "routes.ChatRespondPost") -> dict:
  """A chat card for Post: quotes exactly what the saved response sends, pins its result, digest, chat and account.

  Never asks for a response that cannot be posted now: one replaced, changed,
  discarded, still choosing or already posted, or a pull request that moved.
  """
  from app import contribution_respond_results as respond_results
  app = _contribute_install(db)
  result = respond_results.postable(app.id, body.repo, body.number, body.result_id, body.digest)
  if result.get("chat_id") != principal.chat_id:
    raise HTTPException(403, RESPOND_NOT_THIS_CHAT)
  actor_id = await connected_actor_id()
  pull = await _read_pull(result["repo"], body.number)
  pr, head = result["pr"], (pull.get("head") or {})
  allowed = {result["tip_sha"]} if result["receipts"]["push"] else {pr["head_sha"], result["tip_sha"]}
  if (pull.get("state") != "open" or pull.get("merged") or head.get("sha") not in allowed
      or head.get("ref") != pr["head_ref"] or str((head.get("repo") or {}).get("full_name") or "").lower()
      != pr["head_repo"].lower()):
    raise HTTPException(409, RESPOND_PR_MOVED)
  pr_name = f"{result['repo']}#{body.number}"
  own = _respond_facts(result)
  sheet = _sheet(f"Post your prepared response on {pr_name}", [_fact("Pull request", pr_name), *own],
                 "Post to GitHub", "caution")
  identity = {"app_id": app.id, "repo": result["repo"], "number": body.number, "result_id": result["id"],
              "digest": result["digest"], "chat_id": principal.chat_id, "head_sha": pr["head_sha"],
              "tip_sha": result["tip_sha"], "actor_id": actor_id,
              "decision_sha256": respond_results.decision_sha256(app.id, result["repo"], body.number)}
  links = ([_contribute_link(app, "Read the new description", f"pull-request:{result['repo']}#{body.number}")]
           if result["description"] is not None else [])
  return _chat_card(sheet, identity, pull.get("title"), _respond_changes(result), own, links)


def respond_grant_binding(identity: dict) -> str:
  """The exact respond_post grant the helper spends for the result a card pins, in this card's chat, and only while
  the card's GitHub account is the connected one (consume_post_grant reads it again before the helper writes)."""
  return owner_grants.binding_sha256("respond_post", identity["app_id"], {"actor": identity["actor_id"]}, RespondPost(
    repo=identity["repo"], number=identity["number"], result_id=identity["result_id"],
    digest=identity["digest"], chat_id=identity["chat_id"]))


async def grant_chat_respond_post(db: Session, principal: Principal, body: "routes.ChatRespondPost", identity: dict,
                                  authorize) -> dict:
  """The owner ticked the card: mint the one respond_post grant its Post helper spends, for this result and chat.

  Nothing reaches GitHub here. The helper spends the grant before any write and
  keeps every check of its own (the digest, the pull request, the screenshots).
  """
  from app import contribution_respond_results as respond_results
  sheet = await describe_chat_respond_post(db, principal, body)
  if sheet["identity"] != identity:
    raise HTTPException(409, "The prepared response, its pull request or the GitHub account changed. "
                             "Nothing was posted.")
  authorize()
  app = db.get(models.App, identity["app_id"])
  # The decision Contribute's Post saves, then the grant, under the app's storage lock: a Discard or Withdraw
  # pressed in Contribute since the card was shown refuses here, and a failed mint leaves the earlier decision.
  await respond_results.record_approval(
    db, app, identity["repo"], identity["number"], identity["result_id"], identity["digest"],
    identity["decision_sha256"],
    lambda: owner_grants.mint(db, principal.owner, app.id, app.token_nonce, "respond_post",
                              respond_grant_binding(identity),
                              owner_grants.sha256_json({"chat_card": sheet["context"], "identity": identity})))
  helper = Path(app.source_dir) / "respond_result.py"
  command = f"python3 {shlex.quote(str(helper))} post --pr {identity['repo']}#{identity['number']} --id {identity['result_id']}"
  return {"state": "granted", "result_id": identity["result_id"],
          "next": (f"The owner approved this Post. Run exactly this once, now (the approval lasts "
                   f"{int(owner_grants.AGENT_TTL.total_seconds() // 60)} minutes), and report its result:\n\n"
                   f"    {command}\n\n"
                   "The helper spends the approval and checks the exact saved response. Never make a separate "
                   "GitHub write, and never run it again after an unclear result: read the pull request instead.")}


def respond_grant_unused(db: Session, identity: dict) -> bool:
  """No respond_post grant for this card's result and chat was ever minted, so nothing could have been posted."""
  return not db.query(models.OwnerGrant.id).filter(
    models.OwnerGrant.app_id == identity.get("app_id"), models.OwnerGrant.action == "respond_post",
    models.OwnerGrant.binding_sha256 == respond_grant_binding(identity)).first()


async def _describe_respond_post(ask: Ask) -> dict:
  body = ask.body
  chat = _respond_chat(ask.db, ask.app_id, body)
  pull = await _read_pull(body.repo, body.number)
  return _sheet(f"Post your prepared response on {body.repo}#{body.number}", [
    _fact("Pull request", f"{body.repo}#{body.number}: {pull.get('title')}"),
    _fact("Author", (pull.get("user") or {}).get("login")),
    _fact("Conversation", chat.title),
    _fact("Prepared response", body.result_id),
    _fact("What is posted", "The replies and changes you read in Contribute. They are not shown here."),
  ], "Post to GitHub", "caution")


@router.post("/respond-deliver", dependencies=[Depends(reject_cross_site)])
async def deliver_respond_post(
  body: RespondPost, principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Wake only the owner-approved Respond chat with one host-built instruction.

  The app token cannot send to arbitrary owner chats; this endpoint grants no
  GitHub write. The chat's agent must separately spend the bound grant.
  """
  app_id = principal.app_id
  if app_id is None or principal.scope != "app":
    raise HTTPException(403, "Only the contributing app can deliver its response.")
  _validate_submit_app(app_id, principal, db)
  app = db.get(models.App, app_id)
  if not is_contribute(app):
    raise HTTPException(403, "Only Contribute can deliver a prepared response.")
  helper = Path(app.source_dir) / "respond_result.py"
  chat = _respond_chat(db, app_id, body)
  grant_id = owner_grants.live_grant_id(db, principal.owner, app_id,
                                        "respond_post", body)
  if grant_id is None:
    raise HTTPException(403, owner_grants.OWNER_GRANT_REQUIRED)
  from app.routes.chats_stream import send_message
  from hashlib import sha256

  command = (
    f"python3 {shlex.quote(str(helper))} post "
    f"--pr {body.repo}#{body.number} --id {body.result_id}"
  )
  content = (
    f"Contribute's owner-approved Post for {body.repo}#{body.number}, "
    f"result {body.result_id}. Run exactly this and report its result:\n\n"
    f"    {command}\n\n"
    "The helper spends the owner's grant and checks the exact saved result. "
    "Do not make a separate GitHub write."
  )
  cid = "respond-post-" + sha256(
    f"{app_id}:{body.chat_id}:{body.result_id}:{body.digest}:{grant_id}".encode()
  ).hexdigest()[:32]
  response = await send_message(
    schemas.SendMessage(content=content, cid=cid, hidden=True),
    chat.id, Principal(owner=principal.owner, app_id=None), db,
  )
  status_code = getattr(response, "status_code", 500)
  if status_code >= 400:
    raise HTTPException(status_code, "Möbius did not accept this Post handoff.")
  try:
    result = json.loads(response.body)
  except (AttributeError, TypeError, ValueError):
    raise HTTPException(503, "Möbius could not confirm the Post handoff.")
  if result.get("status") == "rejected":
    raise HTTPException(409, "Möbius rejected the Post handoff.")
  return {"ok": True, "chat_id": chat.id,
          "duplicate": result.get("status") == "duplicate"}


async def _describe_follow(ask: Ask, *, chat_approval=False) -> dict:
  """Following switched on for a sent pull request, or an existing grant's push mode changed."""
  change = await publication.autopilot_follow_change(ask.db, ask.app_id, ask.scope["record_id"], ask.body)
  pr = f"{change['repo']}#{change['number']}"
  pull = await _read_pull(change["repo"], change["number"])
  if pull.get("state") != "open":
    raise HTTPException(409, "This pull request is no longer open, so it cannot be followed.")
  starts = change["grant"] is not None
  pin = follow_pin(ask.db, ask.app_id, ask.scope["record_id"])
  # A new grant covers the head the owner reads here, as Merge covers its version; a mode change, the existing
  # grant's own version, which the card pins.
  version = ([_fact("Version", f"{change['grant']['head_sha'][:7]}, as it is on GitHub now")] if starts else
             [_fact("Version", f"{pin['granted_head_sha'][:7]}, the version it already follows")]
             if pin and pin["granted_head_sha"] else [])
  # The branch and version are what the pushes below cover, so the chat card reads them out too.
  own = [_fact("Branch", change["branch"]), *version,
         _fact("Pushes", FOLLOW_MODES[change["push_mode"]]),
         _fact("Replies", "An agent may answer review comments on GitHub with your connected account."),
         _fact("Result", "Stays on until you pause it or the pull request is merged or closed.")]
  sheet = _sheet(f"Follow {pr}" if starts else f"Change how {pr} is followed", [
    _fact("Pull request", f"{pr}: {pull.get('title')}"),
    _fact("Author", (pull.get("user") or {}).get("login")),
    *own,
  ], "Follow" if starts else "Change", "caution")
  if not chat_approval:
    return sheet
  identity = {"app_id": ask.app_id, "record_id": ask.scope["record_id"], "repo": change["repo"],
              "number": change["number"], "branch": change["branch"], "push_mode": change["push_mode"],
              "head_sha": change["grant"]["head_sha"] if starts else (pin or {}).get("granted_head_sha"),
              "starts": starts, "grant_pin": pin, "actor_id": await connected_actor_id()}
  return _chat_card(sheet, identity, pull.get("title"), _pull_changes(pull), own)


def follow_pin(db: Session, app_id: int, record_id: str) -> dict | None:
  """The existing follow-up grant a mode change acts on (its version, target and stamp), None when there is none."""
  from app import contribution_autopilot as autopilot
  db.expire_all()
  row = autopilot.get_row(db, app_id, record_id)
  if row is None:
    return None
  return {"granted_head_sha": row.granted_head_sha, "granted_at": row.granted_at.isoformat() if row.granted_at else None,
          **{name: getattr(row, name) for name in publication._AUTOPILOT_TARGET_FIELDS}}


def _chat_follow_ask(db: Session, principal: Principal, body) -> Ask:
  """The owner's Follow sheet's own request, for Contribute's record that a chat card names."""
  app = _contribute_install(db)
  toggle = publication.AutopilotToggleBody(enabled=True, push_mode=body.push_mode, repo=body.repo,
                                           number=body.number, head_sha=body.head_sha)
  return Ask(db, principal, app.id, {"record_id": body.record_id}, toggle)


async def describe_chat_follow(db: Session, principal: Principal, body) -> dict:
  """A chat card for Follow: the same facts as the owner's sheet, pinning the record, mode, version and account."""
  return await _describe_follow(_chat_follow_ask(db, principal, body), chat_approval=True)


async def follow_from_chat(db: Session, principal: Principal, body, identity: dict, authorize) -> dict:
  """The owner ticked the card: write the follow-up grant the owner's own Follow writes, once.

  Nothing reaches GitHub here: later rounds re-check the ledger against the
  grant on every action, and an ask-mode round still pushes nothing unasked.
  """
  from app import contribution_autopilot as autopilot
  ask = _chat_follow_ask(db, principal, body)
  sheet = await _describe_follow(ask, chat_approval=True)
  if sheet["identity"] != identity:
    raise HTTPException(409, "The pull request, its follow-up settings or the GitHub account changed. "
                             "Nothing was switched on.")
  change = await publication.autopilot_follow_change(db, ask.app_id, body.record_id, ask.body)
  # After the last read of GitHub: the grant a mode change acts on is still the one the card pinned.
  if follow_pin(db, ask.app_id, body.record_id) != identity.get("grant_pin"):
    raise HTTPException(409, "The pull request, its follow-up settings or the GitHub account changed. "
                             "Nothing was switched on.")
  authorize()
  row = publication._autopilot_apply_follow_change(db, ask.app_id, body.record_id, change)
  if row is None:
    raise HTTPException(404, "No autopilot grant for this record.")
  if change["grant"] is None:
    # A mode change resumes the grant, so it answers the hand-back shown, as the owner's own toggle does.
    await autopilot.clear_ledger_attention(ask.app_id, body.record_id, ["human_required"], untyped=True,
                                           shown_only=True)
  await autopilot.mirror_to_ledger(ask.app_id, body.record_id)
  return {"state": "following" if row.enabled else "paused", "enabled": row.enabled,
          "push_mode": row.push_mode or "auto", "repo": identity["repo"], "number": identity["number"]}


def follow_unwritten(db: Session, body) -> bool:
  """The grant is not yet as the card asked, so this apply wrote nothing."""
  from app import contribution_autopilot as autopilot
  try:
    app = _contribute_install(db)
  except HTTPException:
    return False
  toggle = publication.AutopilotToggleBody(enabled=True, push_mode=body.push_mode)
  db.expire_all()
  return publication._autopilot_follow_needs_owner(autopilot.get_row(db, app.id, body.record_id), toggle)


class PublishAsk(BaseModel):
  """The publication an app asks the owner to confirm: the operation, and its route's own choices.

  ``expected_record`` is the record the app shows (submit and update), as its
  route then sends it; a Ready names the exact head instead.
  """
  model_config = ConfigDict(extra="forbid")
  operation: Literal["submit", "ready", "update_existing"]
  expected_record: dict | None = None
  publication_stage: Literal["draft", "ready"] = "draft"
  autopilot: bool = False
  expected_head_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")


PUBLICATION_CHANGED = "This contribution changed after it was shown. Refresh it and confirm again. Nothing was sent."
FOLLOW_UPS = {True: "On: an agent may push fixes and answer reviews on this pull request, as Contribute's Follow allows.",
              False: "Off."}


async def _ledger_record(app_id: int, record_id: str) -> dict:
  from app import fs_locks
  async with fs_locks.app_storage_lock(app_id):
    return publication._read_record(publication._record_paths(app_id, record_id)[0])


def _plan(record: dict) -> dict:
  return record.get("plan") if isinstance(record.get("plan"), dict) else {}


async def reviewed_changes(record: dict, *, target: git_ops.PublicationTarget | None = None,
                           live: dict | None = None) -> dict:
  """The changes a send or update pushes, read from its reviewed base and head in Git, never from the record.

  ``list`` is every file the reviewed base and head differ in; ``earlier_list``
  every other path a pushed commit touches, ``earlier`` its length, and
  ``commits`` how many are pushed. What is already public is asked of GitHub
  now, and the base must hold nothing more: for a new pull request (``target``)
  the tip of the branch it goes into; for an update of the pull request
  ``live``, its head and the tips of upstream's default branch, of its own base
  branch and of the one a successor points it at.
  """
  plan = _plan(record)

  def read():
    repo = publication._safe_repo_path(plan.get("repo_path"))
    upstream = git_ops._validate_repo_slug(plan.get("repo") or record.get("repo"))
    if live is None:
      public, branches = (), (target.base_branch,)
    else:
      successor = plan.get("successor")
      public = (str(live.get("head_sha") or ""),)
      branches = (git_ops._upstream_default_branch(repo, upstream), live.get("base_branch"),
                  *([successor.get("base_branch")] if isinstance(successor, dict) else []))
    public += tuple(git_ops.published_tip(repo, upstream, branch)
                    for branch in dict.fromkeys(map(git_ops._validate_branch, branches)))
    with git_ops.reviewed_copy(repo, plan.get("base_sha"), plan.get("head_sha"), public) as copy:
      git_ops.assert_base_published(copy, plan.get("base_sha"), public)
      return (git_ops.reviewed_changes(copy, plan.get("base_sha"), plan.get("head_sha")),
              git_ops.sent_history(copy, plan.get("base_sha"), plan.get("head_sha"), public))
  try:
    files, history = await asyncio.to_thread(read)
  except (ContributionSubmitError, OSError, subprocess.SubprocessError) as exc:
    message = exc.message if isinstance(exc, ContributionSubmitError) else "GitHub could not be asked. Try again."
    raise HTTPException(409, f"{message} Nothing was asked.") from exc
  return {**_changes(len(files), sum(entry["added"] or 0 for entry in files),
                     sum(entry["removed"] or 0 for entry in files), len(history["earlier"])),
          "list": files, "earlier_list": history["earlier"], "commits": history["commits"]}


def _screenshot_names(plan: dict) -> list[str]:
  from app import contribution_screenshots
  return [str(entry.get("name")) for entry in contribution_screenshots.plan_entries(plan) if isinstance(entry, dict)]


# A prepared version, or one whose send stopped mid-way (_resumes).
SENDABLE = ("prepared", "submitting")
RESUMED = "Already started"


def _resumes(app_id: int, record: dict, ask: PublishAsk) -> list[dict]:
  """What the sheet adds for a send that stopped mid-way; nothing when the record's version is simply prepared.

  A restart leaves the record ``submitting`` with its approval spent, and only a fresh approval lets the route
  resume it. Whatever the route would refuse to resume is refused here, before the owner is asked. A send still
  running holds the record's action lock.
  """
  if record.get("status") != "submitting":
    return []
  if publication._ready_action_lock(app_id, str(record.get("id"))).locked():
    raise HTTPException(409, "This is being sent right now. Read its result instead. Nothing was asked.")
  action = ({"action": "submit", "publication_stage": ask.publication_stage, "autopilot": ask.autopilot}
            if ask.operation == "submit" else {"action": "update_existing"})
  phase = publication.interrupted_attempt_phase(app_id, record, action)
  if phase is None:
    raise HTTPException(409, "An earlier send of this has no confirmed result, and this request cannot continue it. "
                             "Nothing was asked.")
  # Screenshots are hosted before the first signed push.
  if phase in publication._NO_EFFECT_ATTEMPT_PHASES and not _screenshot_names(_plan(record)):
    return []
  return [_fact(RESUMED, "An earlier send was cut off, so part of this may already be on GitHub. This finishes it.")]


async def _submit_facts(record: dict, stage: str, autopilot: bool,
                        target: git_ops.PublicationTarget) -> tuple[str, list[dict]]:
  from app import github_contributions as contributions
  plan = _plan(record)
  if record.get("status") not in SENDABLE or plan.get("action") != "pr":
    raise HTTPException(409, "No new pull request is prepared in this record. Nothing was asked.")
  contributions._require_all_clear_review(record)
  login = str((github_auth.read_state() or {}).get("login") or "")
  try:
    title, description = contributions._exact_reviewed_pr_text(record)
    repo = git_ops._validate_repo_slug(plan.get("repo") or record.get("repo"))
    branch = git_ops._validate_branch(plan.get("branch") or record.get("branch"))
    labels = contributions._reviewed_pr_labels(plan)
  except ContributionSubmitError as exc:
    raise HTTPException(409, f"{exc.message} Nothing was asked.") from exc
  where = repo if target.to_target else f"your fork of {repo} (account {login})"
  facts = [
    _fact("Pushes", f"version {str(plan.get('head_sha'))[:7]} to {where}, branch {branch}"),
    _fact("Opens", f"a {'draft ' if stage == 'draft' else ''}pull request into {repo}'s {target.base_branch} branch"
                   f"{'' if stage == 'draft' else ', ready for review'}"),
    _fact("Reviewers", "Nobody is asked while it is a draft." if stage == "draft"
          else "GitHub asks the reviewers the repository names for these files (its code owners)."),
    _fact("Title, exactly as posted", title),
    *([_fact("Labels", ", ".join(labels))] if labels else []),
    *([_fact("Screenshots added", ", ".join(names))] if (names := _screenshot_names(plan)) else []),
    _fact("Follow-ups", FOLLOW_UPS[autopilot]),
    _fact(f"Description, {_as_posted(description)}", description),
  ]
  return f"Open a {'draft ' if stage == 'draft' else ''}pull request on {repo}", facts


async def _update_facts(db: Session, app_id: int, record_id: str, record: dict, *,
                        chat_approval: bool) -> tuple[str, list[dict], dict]:
  """An update of an open pull request, checked as update-existing will check it; the live pull request too."""
  from app import contribution_autopilot as autopilot
  from app import github_contributions as contributions
  plan = _plan(record)
  if record.get("status") not in SENDABLE or plan.get("action") != "pr_update":
    raise HTTPException(409, "No update is prepared for this pull request. Nothing was asked.")
  successor = plan.get("successor") if isinstance(plan.get("successor"), dict) else None
  if successor is not None and chat_approval:
    # A merged-parent successor also rewrites the branch and retargets the base: the owner confirms it in Contribute.
    raise HTTPException(409, "This update replaces the branch after its parent merged, so only the owner's own "
                             "Update PR in Contribute sends it. Nothing was asked.")
  row = autopilot.get_row(db, app_id, record_id)
  if row is not None and row.enabled and row.state == "responding":
    raise HTTPException(409, "Autopilot is already updating this pull request. Nothing was asked.")
  try:
    repo, number, head_repository, branch = publication._prepared_existing_pr_target(record)
    title, description = contributions._exact_reviewed_pr_text(record)
    old_title, old_body = contributions._reviewed_existing_pr_metadata(record)
    labels = contributions._reviewed_pr_labels(plan)
  except ContributionSubmitError as exc:
    raise HTTPException(409, f"{exc.message} Nothing was asked.") from exc
  live = await asyncio.to_thread(publication._autopilot_live_target, repo, number, head_repository, branch)
  if live.get("error"):
    raise HTTPException(409, f"The open pull request changed since this update was prepared: {live['error']}")
  try:
    contributions._assert_reviewed_existing_pr_metadata(record, live_title=live.get("title"),
                                                      live_body=live.get("body"))
  except ContributionSubmitError as exc:
    raise HTTPException(409, exc.message) from exc
  head = str(plan.get("head_sha"))[:7]
  pushes = (_fact("Replaces", f"branch {branch} on {head_repository} with version {head}, because its parent "
                              f"merged, then points the pull request at {successor.get('base_branch')}")
            if successor is not None else _fact("Pushes", f"version {head} to {head_repository}, branch {branch}"))
  facts = [pushes,
           *([_fact("Labels it should have", ", ".join(labels))] if labels else []),
           *([_fact("Screenshots added", ", ".join(names))] if (names := _screenshot_names(plan)) else []),
           *([_fact("Title, exactly as posted", title)] if title != old_title else []),
           *([_fact(f"Description, {_as_posted(description)}", description)] if description != old_body else [])]
  return f"Update {repo}#{number} on GitHub", facts, live


def _ready_facts(record: dict, expected_head_sha: str | None) -> tuple[str, list[dict]]:
  from app import github_contributions as contributions
  if record.get("status") not in {"draft", "open"}:
    raise HTTPException(409, "This contribution is not an open draft. Nothing was asked.")
  target = contributions._personal_ready_target(record)
  if expected_head_sha != target.head_sha:
    raise HTTPException(409, PUBLICATION_CHANGED)
  pr = f"{target.repo}#{target.number}"
  return f"Open {pr} for review", [
    _fact("Pull request", pr), _fact("Version", target.head_sha[:7]),
    _fact("Result", "It is no longer a draft: GitHub asks the reviewers the repository names (its code owners)."),
  ]


async def _describe_publication(db: Session, app_id: int, record_id: str, ask: PublishAsk, *,
                                chat_id: str | None = None) -> tuple[dict, publication.PublishApproval, str | None]:
  """(sheet, the approval its route spends, live title) for one publication; ``chat_id`` for a chat's own card.

  The words come from the ledger record and Git, never from what the app
  sends: the app's ``expected_record`` must be that record. Refuses what the
  route would refuse, so a tick is rarely burned on a request that cannot go.
  """
  record = await _ledger_record(app_id, record_id)
  if ask.operation != "ready":
    if publication.in_retired_stack(record):
      raise HTTPException(409, publication.RETIRED_STACK_MESSAGE)
    if ask.expected_record is None:
      raise HTTPException(422, "expected_record: the record shown is required to send or update.")
    if publication_approval_sha256(ask.expected_record) != publication_approval_sha256(record):
      raise HTTPException(409, PUBLICATION_CHANGED)
  account_id = github_auth.connected_user_id()
  if not account_id:
    raise HTTPException(409, "Connect GitHub before asking for this approval.")
  resumed = _resumes(app_id, record, ask) if ask.operation != "ready" else []
  changes, title, target, live = None, None, None, None
  if ask.operation == "submit":
    # One read of the destination: what the sheet says is what the approval binds.
    target = await publication.submit_target(record)
    headline, facts = await _submit_facts(record, ask.publication_stage, ask.autopilot, target)
    title = _plan(record).get("title") or record.get("title")
  elif ask.operation == "update_existing":
    headline, facts, live = await _update_facts(db, app_id, record_id, record, chat_approval=chat_id is not None)
    title = live.get("title")
  else:
    headline, facts = _ready_facts(record, ask.expected_head_sha)
    title = _plan(record).get("title") or record.get("title")
  if ask.operation != "ready":
    if ask.expected_head_sha is not None and ask.expected_head_sha != _plan(record).get("head_sha"):
      raise HTTPException(409, PUBLICATION_CHANGED)
    changes = await reviewed_changes(record, target=target, live=live)
    if changes["commits"] > 1:
      at = next((n for n, fact in enumerate(facts) if fact["label"].startswith("Description")), len(facts))
      facts.insert(at, _fact("Commits", f"{changes['commits']}, each published as it is: an earlier version of a "
                                        "file in one can be read on GitHub too."))
  sheet = _sheet(headline, [*resumed, *facts], {"submit": "Send", "ready": "Open for review", "update_existing": "Update PR"}[
    ask.operation], "caution")
  if changes is not None:
    # The fingerprint the owner's changes read (/publish-changes) opens each file's patch with; the digest covers it.
    sheet["changes"], sheet["approval_sha256"] = changes, publication_approval_sha256(record)
  return sheet, publication.publish_approval(
    ask.operation, record, account_id=account_id, chat_id=chat_id, publication_stage=ask.publication_stage,
    autopilot=ask.autopilot, expected_head_sha=ask.expected_head_sha, target=target), title


async def _describe_publish(ask: Ask) -> tuple[dict, BaseModel]:
  sheet, approval, _title = await _describe_publication(ask.db, ask.app_id, ask.scope["record_id"], ask.body)
  return sheet, approval


async def _describe_assign_review(ask: Ask) -> dict:
  body = ask.body
  try:
    repo = git_ops._validate_repo_slug(body.repo)
  except ContributionSubmitError as exc:
    raise HTTPException(422, exc.message) from exc
  login = str((github_auth.read_state() or {}).get("login") or "")
  if not github_auth.connected_user_id() or not login:
    raise HTTPException(409, "Connect GitHub before asking for this approval.")
  pull = await _read_pull(repo, body.number)
  if body.expected_head_sha is not None and (pull.get("head") or {}).get("sha") != body.expected_head_sha:
    raise HTTPException(409, "This pull request changed. Refresh it before assigning.")
  who = body.assignee or f"{login} (you)"
  return _sheet(f"Assign {who} to {repo}#{body.number}", [
    _fact("Pull request", f"{repo}#{body.number}: {pull.get('title')}"),
    _fact("Assigns", who),
    _fact("Result", "GitHub shows them as assigned, and notifies them, from your connected account."),
  ], "Assign", "plain")


def _assign_review_bound(ask: Ask) -> BaseModel:
  return publication.AssignReviewApproval(**ask.body.model_dump(), account_id=github_auth.connected_user_id())


async def describe_chat_publish(db: Session, principal: Principal, body) -> dict:
  """A chat card for one publication, pinning the exact record, choices, chat and account.

  Its headline says what is opened or updated, and where. The routine rest
  (version, branch, labels, reviewers, screenshots) is pinned and checked but
  not read out; follow-ups are, when on, because they allow later pushes.
  """
  app = _contribute_install(db)
  record = await _ledger_record(app.id, body.record_id)
  ask = PublishAsk(operation=body.operation, publication_stage=body.publication_stage, autopilot=body.autopilot,
                   expected_head_sha=body.head_sha,
                   expected_record=record if body.operation != "ready" else None)
  sheet, approval, title = await _describe_publication(db, app.id, body.record_id, ask, chat_id=principal.chat_id)
  identity = {"app_id": app.id, "record_id": body.record_id, "head_sha": body.head_sha,
              **approval.model_dump(), "actor_id": approval.account_id}
  # The card opens with a new pull request's title and its size. The description and every changed file are read in
  # Contribute: GitHub has no page for a new pull request yet, and an open one's page still shows the old text.
  own = [fact for fact in sheet["facts"]
         if (fact["label"] == "Follow-ups" and body.autopilot) or fact["label"] == RESUMED
         or (fact["label"].startswith("Title, ") and body.operation == "update_existing")]
  changes = sheet.get("changes")
  links = [_contribute_link(app, "See it in Contribute", f"review:{body.record_id}")] if changes else []
  return _chat_card(sheet, identity, title,
                    changes and _changes(*(changes.get(n, 0) for n in ("files", "added", "removed", "earlier"))),
                    own, links)


def publish_grant_binding(identity: dict) -> str:
  """The chat_publish grant the card's own chat spends at the route, for exactly its record, choices and account."""
  return owner_grants.binding_sha256("chat_publish", identity["app_id"], {"record_id": identity["record_id"]},
                                     publication.PublishApproval(
                                       **{name: identity[name] for name in publication.PublishApproval.model_fields}))


PUBLISH_ROUTES = {"submit": "submit", "ready": "ready", "update_existing": "update-existing"}


async def grant_chat_publish(db: Session, principal: Principal, body, identity: dict, authorize) -> dict:
  """The owner ticked the card: mint the one chat_publish grant its route accepts from this chat.

  Nothing reaches GitHub here; the route keeps every check of its own and
  checks the account again before each public write.
  """
  from app.github_contributions import PUBLICATION_APPROVAL_FIELDS
  sheet = await describe_chat_publish(db, principal, body)
  if sheet["identity"] != identity:
    raise HTTPException(409, "The prepared publication, its pull request or the GitHub account changed. "
                             "Nothing was sent.")
  authorize()
  app = db.get(models.App, identity["app_id"])
  record = await _ledger_record(app.id, body.record_id)
  if publication_approval_sha256(record) != identity["approval_sha256"]:
    raise HTTPException(409, "The prepared publication changed after it was shown. Nothing was sent.")
  owner_grants.mint(db, principal.owner, app.id, app.token_nonce, "chat_publish", publish_grant_binding(identity),
                    owner_grants.sha256_json({"chat_card": sheet["context"], "identity": identity}))
  if body.operation == "ready":
    request = {"expected_head_sha": body.head_sha}
  elif body.operation == "submit":
    request = {"expected_record": {key: record.get(key) for key in PUBLICATION_APPROVAL_FIELDS},
               "publication_stage": body.publication_stage, "autopilot": body.autopilot}
  else:
    request = {"expected_record": {key: record.get(key) for key in PUBLICATION_APPROVAL_FIELDS}}
  route = f"/api/github/contributions/{app.id}/{body.record_id}/{PUBLISH_ROUTES[body.operation]}"
  return {"state": "granted", "route": route, "request": request,
          "next": (f"The owner approved this. Now POST {route} once from this conversation with the request "
                   f"above, unchanged (the approval lasts {int(owner_grants.AGENT_TTL.total_seconds() // 60)} "
                   "minutes), and report its result. Never send it again after an unclear result: read the pull "
                   "request instead, and ask again only for a fresh approval.")}


def publish_grant_unused(db: Session, identity: dict) -> bool:
  """No chat_publish grant for this card's record, choices and chat was ever minted, so nothing could have been sent."""
  return not db.query(models.OwnerGrant.id).filter(
    models.OwnerGrant.app_id == identity.get("app_id"), models.OwnerGrant.action == "chat_publish",
    models.OwnerGrant.binding_sha256 == publish_grant_binding(identity)).first()


async def _describe_connection(ask: Ask) -> dict:
  return app_connections.confirm_sheet(ask.db, ask.app_id, ask.body)[1]


def _connection_app(ask: Ask) -> str | None:
  return app_connections.confirm_sheet(ask.db, ask.app_id, ask.body)[0]


def _connection_bound(ask: Ask) -> BaseModel:
  return app_connections.bound_choice(app_connections.live_app(ask.db, ask.app_id), ask.body)


async def _describe_device(ask: Ask) -> dict:
  return app_devices.confirm_sheet(ask.db, ask.app_id, ask.body)[1]


def _device_app(ask: Ask) -> str | None:
  return app_devices.confirm_sheet(ask.db, ask.app_id, ask.body)[0]


def _store_app(ask: Ask) -> str | None:
  """The asking app's install nonce, when it holds the Store's own two permissions (routes/community.store_github_owner)."""
  app = ask.db.query(models.App).filter(models.App.id == ask.app_id, models.App.deleted_at.is_(None)).first()
  if app is None or not (app.manage_apps and app.github_access):
    raise HTTPException(403, "Only an app that may publish and share your apps can ask for this.")
  return app.token_nonce


NOT_PUBLIC = _fact("Who can see it", "Only you and the people you invite. It is not public.")


async def _invitation(invite_id: int) -> dict:
  """An open app invitation to this owner, as the invitee routes read it, in their words when it is gone."""
  from app.routes import private_shares as routes_shares
  try:
    token, _state = routes_shares._private_access_token()
    async with routes_shares._session(token) as client:
      return (await routes_shares._app_invitation(routes_shares._GitHub(client), invite_id))[1]
  except routes_shares.ShareError as exc:
    raise HTTPException(exc.status_code, {"code": exc.code, "message": exc.detail}) from exc


async def _listing_name(listing_id: str) -> str:
  """A Store listing's name, as the App Store shows it now."""
  from app.routes import community
  listing, _status, _headers = await community._broker_result("GET", f"{community.COMMUNITY_PREFIX}/apps/{listing_id}")
  listing = listing if isinstance(listing, dict) else {}
  return str((listing.get("manifest") or {}).get("name") or listing.get("name") or listing_id)


def _publish_repository(app, approval: store.StoreApproval, me: str) -> str:
  """Where a publish puts, or an unfinished publish of this version already put, the app's source."""
  from app.routes import community
  journal = community._publication_journal(local_app_id=community._local_app_id(app), accepted_commit=approval.version or "",
                                           repository_name=approval.repository_name.casefold())
  if journal is None:
    return f"{me}/{approval.repository_name}"
  owner = journal.repository.split("/", 1)[0]
  unfinished = journal.state != "live" and (journal.state != "failed" or journal.admission_retryable)
  if unfinished and owner.casefold() != me.casefold():
    raise HTTPException(409, f"This version's source is already on GitHub in {journal.repository}. Connect @{owner} to "
                             "finish publishing it. Nothing was asked.")
  return journal.repository


async def _describe_store(ask: Ask) -> tuple[dict, BaseModel]:
  """A Store change in short plain words: what becomes public, or who gains or loses access. Nothing is quoted
  but a listing's own restart reason; an app's description never is."""
  body = ask.body
  try:
    approval, app, record = await store.target(ask.db, body, github_auth.connected_user_id() or store.NO_ACCOUNT)
  except private_shares.PrivateShareStateError as exc:
    raise HTTPException(409, str(exc)) from exc
  me = str((github_auth.read_state() or {}).get("login") or "")
  revision = approval.revision or {}
  if not me and body.operation != "withdraw" and (body.operation != "list" or revision.get("public_identity") == "github"):
    raise HTTPException(409, "Connect GitHub before confirming this. Nothing was asked.")
  name = (app.name or app.slug) if app else ""
  if body.operation in ("invite", "remove", "stop") and record is None:
    raise HTTPException(409, f"{name} is not shared privately. Nothing was asked.")
  op, who = body.operation, f"@{body.login}"
  if op == "publish":
    sheet = _sheet(f"Publish {name} in the App Store", [
      _fact("Public now", f"Its source code, on GitHub in {_publish_repository(app, approval, me)}"),
      _fact("Public after review", f"{name} in the App Store, for anyone to install")], "Publish", "caution")
  elif op == "list":
    reason = revision.get("history_restart_reason")
    sheet = _sheet(f"List {revision['repository']} in the App Store", [
      _fact("Shown as", f"@{me}" if revision["public_identity"] == "github" else "Anonymous"),
      *([_fact("Why its history starts again, as posted", reason)] if reason else []),
      _fact("Public after review", "The app, for anyone to install")], "List", "caution")
  elif op == "withdraw":
    sheet = _sheet(f"Take {await _listing_name(body.listing_id)} off the App Store", [
      _fact("Stops", "People can no longer find or install it. Installed copies keep working, and you can publish it "
                     "again.")], "Take down", "caution")
  elif op == "share":
    access = [_fact("Gets access", f"{who}, who can install it and edit this copy.")] if body.login else []
    if record is None:
      sheet = _sheet(f"Share {name} privately" + (f" with {who}" if body.login else ""), [
        _fact("Creates", f"A private repository {me}/{approval.repository_name} on your GitHub with its source code"),
        *access, NOT_PUBLIC], "Share", "plain")
    else:
      sheet = _sheet(f"Send the update of {name}", [
        _fact("Who gets it", "The people you share it with, in their Updates"), *access],
        "Send", "plain")
  elif op == "invite":
    sheet = _sheet(f"Invite {who} to {name}", [
      _fact("Gets access", f"{who}, who can install it and edit the copy in {record.repository}")],
      "Invite", "plain")
  elif op == "remove":
    sheet = _sheet(f"Remove {who} from {name}", [
      _fact("Loses access", f"{who}, to {record.repository}. A copy they installed keeps working.")], "Remove", "plain")
  elif op == "stop":
    sheet = _sheet(f"Stop sharing {name}", [
      _fact("Loses access", f"Everyone you shared it with. Installed copies keep working, and {record.repository} "
                            "stays private on your GitHub.")], "Stop sharing", "plain")
  elif op in ("accept", "decline"):
    invite = await _invitation(body.invite_id)
    sender = f"@{invite['from']['login']}'s invitation" if invite["from"]["login"] else "the invitation"
    if op == "accept":
      if invite["expired"]:
        raise HTTPException(409, "This invitation expired. Ask the sender to invite you again.")
      sheet = _sheet(f"Accept {sender} to {invite['app_name']}", [
        _fact("Gets access", f"Your GitHub account @{me}, to the private repository {invite['repository']}")],
        "Accept", "plain")
    else:
      sheet = _sheet(f"Decline {sender} to {invite['app_name']}", [
        _fact("Removes", f"The invitation to {invite['repository']}. You get no access.")], "Decline", "plain")
  else:
    try:
      shared = private_shares.find_received(body.repository)
    except private_shares.PrivateShareStateError as exc:  # any damaged record of a share you received
      raise HTTPException(409, str(exc)) from exc
    again = f" @{shared.from_login} can invite you again." if shared and shared.from_login else ""
    sheet = _sheet(f"Leave {shared.app_name if shared and shared.app_name else body.repository}", [
      _fact("Loses access", f"Your GitHub account @{me}, to {body.repository}.{again}")], "Leave", "plain")
  return sheet, approval


# The one list of actions a grant can cover, each always needing the owner's
# confirmation for an app token (owner_grants.consume_owner_grant): the
# owner-tap routes of contribution_reviews.py (Merge, the six status changes, a
# verdict decision, a repair decision and a repair-scope amendment), Post,
# Follow (a first follow-up grant for a sent pull request, or another push
# mode for an existing one), Publish (send, Ready or update of a pull request
# under the owner's account: routes/github.PublishApproval) and Assign. Review
# start is not here: who may start a publishing review is for the platform
# design to settle, because a start approved in chat conflicts with a grant
# rule.
#
# A conversation's agent publishes only with the owner's tick on that chat's
# publish card (grant_chat_publish), which mints the agent-spent
# ``chat_publish``; it is not in GUARDED, so no app can mint it.
#
# Store (store_owner_grants) is publishing in the App Store, withdrawing a
# listing and every private-share change, asked by an app holding manage_apps and github_access.
#
# Connection is not a GitHub action: it allows an app one of its declared
# optional owner connections (app_connections.py), so the asking app is
# checked by that declaration rather than by github_access.
GUARDED = {
  "merge": Guarded(routes.DirectMerge, _describe_merge),
  "open_for_review": Guarded(routes.PullStatusChange, partial(_describe_status, name="ready")),
  "back_to_draft": Guarded(routes.PullStatusChange, partial(_describe_status, name="draft")),
  "close": Guarded(routes.PullStatusChange, partial(_describe_status, name="close")),
  "request_review": Guarded(routes.ReviewerRequest, partial(_describe_status, name="request-review")),
  "ask_rereview": Guarded(routes.ReviewerRequest, partial(_describe_status, name="request-reviewers")),
  "ask_approval": Guarded(routes.ApprovalRequest, partial(_describe_status, name="ask-approval")),
  "verdict": Guarded(routes.VerdictDecision, _describe_verdict, ("run_id",)),
  "repair": Guarded(routes.RepairDecision, _describe_repair, ("run_id",)),
  "repair_scope": Guarded(routes.RepairScopeAmendment, _describe_repair_scope, ("run_id",)),
  "post_findings": Guarded(routes.PostFindings, _describe_post_findings, ("run_id",)),
  "respond_post": Guarded(RespondPost, _describe_respond_post),
  "follow": Guarded(publication.AutopilotToggleBody, _describe_follow, ("record_id",)),
  "publish": Guarded(PublishAsk, _describe_publish, ("record_id",)),
  "assign_review": Guarded(publication.ContributionAssignReviewBody, _describe_assign_review,
                           bound=_assign_review_bound),
  "connection": Guarded(app_connections.ConnectionChoice, _describe_connection,
                        app_nonce=_connection_app, bound=_connection_bound),
  "device": Guarded(app_devices.DeviceChoice, _describe_device, app_nonce=_device_app),
  store.ACTION: Guarded(store.StoreAsk, _describe_store, app_nonce=_store_app),
}


class GrantAsk(BaseModel):
  model_config = ConfigDict(extra="forbid")
  app_id: int
  action: str = Field(max_length=32)
  scope: dict[str, str] = Field(default_factory=dict)
  body: dict[str, Any]


class GrantMint(GrantAsk):
  digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ConsumePost(BaseModel):
  model_config = ConfigDict(extra="forbid")
  app_id: int
  action: Literal["respond_post"]
  body: RespondPostResult


def owner_hands(principal: Principal = Depends(get_principal)) -> Principal:
  """The installation owner's own browser session: never an app, an agent, a helper or a guest."""
  if not owner_grants.is_owner_hands(principal):
    raise HTTPException(403, "Only you, in your own Möbius session, can confirm this.")
  return principal


async def _described(ask: GrantAsk, principal: Principal, db: Session) -> tuple[str, str, dict, str]:
  """(app nonce, binding, sheet, digest) for one request, built the same way for preview and mint."""
  guarded = GUARDED.get(ask.action)
  if guarded is None or set(ask.scope) != set(guarded.scope):
    raise HTTPException(422, "This action cannot be confirmed here.")
  try:
    body = guarded.model.model_validate(ask.body)
  except ValidationError as exc:
    raise HTTPException(422, "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())) from exc
  described = Ask(db, principal, ask.app_id, ask.scope, body)
  nonce = guarded.app_nonce(described)
  sheet = await guarded.describe(described)
  if isinstance(sheet, tuple):
    sheet, bound = sheet
  else:
    bound = guarded.bound(described) if guarded.bound is not None else body
  binding = owner_grants.binding_sha256(ask.action, ask.app_id, ask.scope, bound)
  return nonce, binding, sheet, owner_grants.sha256_json({"binding": binding, "sheet": sheet})


@router.post("/preview", dependencies=[Depends(reject_cross_site)])
async def preview_grant(ask: GrantAsk, principal: Principal = Depends(owner_hands), db: Session = Depends(get_db)):
  """What the owner is about to confirm, in plain words, and the digest that pins those words."""
  _nonce, _binding, sheet, digest = await _described(ask, principal, db)
  return {**sheet, "digest": digest}


@router.post("", dependencies=[Depends(reject_cross_site)])
async def mint_grant(ask: GrantMint, principal: Principal = Depends(owner_hands), db: Session = Depends(get_db)):
  """Mint the one grant for what the owner just confirmed. No grant id is returned: nothing to pass around."""
  nonce, binding, _sheet_words, digest = await _described(ask, principal, db)
  if digest != ask.digest:
    raise HTTPException(409, {"code": "owner_grant_changed",
                              "message": "This changed after you looked. Review it again."})
  grant = owner_grants.mint(db, principal.owner, ask.app_id, nonce, ask.action, binding, digest)
  return {"granted": True, "expires_at": grant.expires_at.isoformat() + "Z"}


@router.post("/consume", dependencies=[Depends(reject_cross_site)])
async def consume_post_grant(ask: ConsumePost, principal: Principal = Depends(get_agent_run_principal),
                             db: Session = Depends(get_db)):
  """The Post helper spends the owner's grant before it reads or posts anything. 403 without one.

  The chat is the caller's own, so a grant minted for another chat's agent never matches. Contribute's own Post
  mints the grant as it is; a chat card's grant also names the GitHub account the card pinned
  (respond_grant_binding), so it is spent only while that account is still the connected one.
  """
  body = RespondPost(chat_id=principal.chat_id, **ask.body.model_dump())
  chat_card = (owner_grants.live_grant_id(db, principal.owner, ask.app_id, ask.action, body) is None
               and owner_grants.any_live(db, principal.owner, ask.app_id, ask.action))
  scope = {"actor": await connected_actor_id()} if chat_card else {}
  owner_grants.consume_owner_grant(db, principal, ask.app_id, ask.action, body, **scope)
  return {"consumed": True}


class PublishChanges(BaseModel):
  """A publication's changes, as one owner-only read: one page of one file's patch (the sheet carries the list)."""
  model_config = ConfigDict(extra="forbid")
  app_id: int
  record_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
  # The approval fingerprint the sheet pins: the read follows that record.
  approval_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
  path: str = Field(min_length=1, max_length=4096)
  page: int = Field(default=1, ge=1)


@router.post("/publish-changes", dependencies=[Depends(reject_cross_site)])
async def read_publish_changes(ask: PublishChanges, principal: Principal = Depends(owner_hands),
                               db: Session = Depends(get_db)):
  """What a publication the owner is asked to approve changes, read from Git, never from the record.

  Only the owner's own session reads it, and only for the exact record the
  approval pins: once the record changes, the read refuses with
  owner_grant_changed and the sheet must be shown again.
  """
  _github_app(Ask(db, principal, ask.app_id, {}, None))
  db.close()
  record = await _ledger_record(ask.app_id, ask.record_id)
  if publication_approval_sha256(record) != ask.approval_sha256:
    raise HTTPException(409, {"code": "owner_grant_changed", "message": "This changed after you looked. Review it again."})
  plan = _plan(record)

  def read():
    repo = publication._safe_repo_path(plan.get("repo_path"))
    with git_ops.reviewed_copy(repo, plan.get("base_sha"), plan.get("head_sha"), history=False) as copy:
      return git_ops.reviewed_file_patch(copy, plan.get("base_sha"), plan.get("head_sha"), ask.path, ask.page)
  try:
    return await asyncio.to_thread(read)
  except ContributionSubmitError as exc:
    raise HTTPException(404 if exc.code == "not_changed" else 409, exc.message) from exc
