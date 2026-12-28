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
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app import contribution_direct_merge as direct_merge
from app import contribution_pr_machine as machine
from app import contribution_pull_status as pull_status
from app import contribution_review_post_findings as post_findings
from app import contribution_review_runs as reviews
from app import app_connections, contribution_records, models, owner_grants, schemas
from app.config import get_settings
from app.database import get_db
from app.deps import Principal, get_agent_run_principal, get_principal, reject_cross_site
from app.github_contributions import _validate_submit_app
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
  "ask": "An agent only prepares each fix. Nothing is pushed until you press Update PR.",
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
  describe: Callable[[Ask], Awaitable[dict]]  # the sheet: headline, facts, verb, tone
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


def _pull_facts(body, pull: dict) -> list[dict]:
  return [
    _fact("Pull request", f"{body.repo}#{body.number}: {pull.get('title')}"),
    _fact("Author", (pull.get("user") or {}).get("login")),
    _fact("Branch", f"{pull['head']['ref']} → {pull['base']['ref']}"),
    _fact("Version", body.head_sha[:7]),
  ]


def _standing(facts: dict) -> dict:
  return _fact("Where it stands", machine.decide(facts)["headline"])


def _chat_card(sheet: dict, identity: dict, title, changes: dict | None = None, own: list[dict] = ()) -> dict:
  """A chat approval's sheet: `context` is what the owner reads there, `identity` what the approval pins.

  The card says what Contribute's own card says, the pull request's title and
  size (`changes`, drawn as its own line), then only what this action itself
  sends or allows (`own`, which owner_input_requests.shown_whole keeps from
  being cut short), or what may stop it (a merge's tests nobody has started).
  The version, branch and account are pinned and checked, not read out.
  """
  if not identity.get("actor_id"):
    raise HTTPException(409, "Connect GitHub before asking for this approval.")
  lines = [title, *(f"{fact['label']}: {fact['value']}" for fact in own)]
  return {**sheet, "identity": identity, "changes": changes,
          "context": "\n".join(line for line in lines if line)}


def _changes(files, added, removed) -> dict | None:
  """How much an action changes, or nothing when a count is not known."""
  if not all(isinstance(count, int) for count in (files, added, removed)):
    return None
  return {"files": files, "added": added, "removed": removed}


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


async def _describe_verdict(ask: Ask) -> dict:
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
  return _sheet(f"Post {words} on {pr}", [*facts, _fact("Posted exactly as", text)], verb, "caution")


async def _describe_post_findings(ask: Ask) -> dict:
  """A finished private review going out as a plain comment: the sheet quotes the exact words."""
  body = ask.body
  row = routes._row(ask.db, ask.app_id, ask.scope["run_id"], ask.principal)
  _item_key, target, item = routes._saved_item(row, body)
  words = post_findings.preview(item, target)
  if words["preview_sha256"] != body.preview_sha256:
    raise HTTPException(409, post_findings.CHANGED)
  pr = f"{body.repo}#{body.number}"
  return _sheet(f"Post a comment on {pr}", [
    _fact("Pull request", pr), _fact("Version", body.head_sha[:7]),
    _fact("Result", "A plain comment review from your connected account. Not an approval or a change request."),
    _fact("Posted exactly as", words["body"]),
  ], REVIEW_EVENTS["COMMENT"][0], "caution")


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
  # Contribute is the package installed from its own repository. A slug can be
  # retaken and any manifest can declare this id; only the install's source
  # repository is the provenance. (Contribute declares no package_id, so it has
  # no source_identity.) A fork install is refused until it is allowed here.
  root = parse_root_manifest(app.manifest_url or "")
  if (
    requested_manifest_source(app.manifest_url or "")[1] != "contribute"
    or root is None or root.repository != _CONTRIBUTE_REPOSITORY
  ):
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


async def _describe_follow(ask: Ask) -> dict:
  """Following switched on for a sent pull request, or an existing grant's push mode changed."""
  change = await publication.autopilot_follow_change(ask.db, ask.app_id, ask.scope["record_id"], ask.body)
  pr = f"{change['repo']}#{change['number']}"
  pull = await _read_pull(change["repo"], change["number"])
  if pull.get("state") != "open":
    raise HTTPException(409, "This pull request is no longer open, so it cannot be followed.")
  starts = change["grant"] is not None
  # A new grant covers the head the owner reads here, as Merge covers its version.
  version = [_fact("Version", f"{change['grant']['head_sha'][:7]}, as it is on GitHub now")] if starts else []
  return _sheet(f"Follow {pr}" if starts else f"Change how {pr} is followed", [
    _fact("Pull request", f"{pr}: {pull.get('title')}"),
    _fact("Author", (pull.get("user") or {}).get("login")),
    _fact("Branch", change["branch"]),
    *version,
    _fact("Pushes", FOLLOW_MODES[change["push_mode"]]),
    _fact("Replies", "An agent may answer review comments on GitHub with your connected account."),
    _fact("Result", "Stays on until you pause it or the pull request is merged or closed."),
  ], "Follow" if starts else "Change", "caution")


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


# The one list of actions a grant can cover: the owner-tap routes of
# contribution_reviews.py (Merge, the six status changes, a verdict decision,
# a repair decision and a repair-scope amendment), Post, and Follow (a first follow-up grant for a sent
# pull request, or another push mode for an existing one). Review start is not here: who may start a
# publishing review is for the platform design to settle, because a start
# approved in chat conflicts with a grant rule.
#
# Which PUBLIC writes need the owner's tap is not one rule today, and this list
# is not it. The publication routes in routes/github.py that write to GitHub
# under the owner's name (submit, ready, update-existing, submit-stack,
# update-stack, land-stack) use require_account_owner_control and
# _validate_submit_app, so they accept github_access app tokens and top-level
# agents, and land-stack fast-forwards an upstream branch. They are NOT covered
# here. Whether they need the owner's tap is an open policy decision for the
# platform; no grant check may claim that gap closed while they stand. One
# narrow case is settled: update-existing for a pull request followed in
# ask-before-push mode refuses every caller but the owner's own press (no grant
# is spent), so an agent cannot publish what it only prepared.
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
  "connection": Guarded(app_connections.ConnectionChoice, _describe_connection,
                        app_nonce=_connection_app, bound=_connection_bound),
  "device": Guarded(app_devices.DeviceChoice, _describe_device, app_nonce=_device_app),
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
def consume_post_grant(ask: ConsumePost, principal: Principal = Depends(get_agent_run_principal),
                       db: Session = Depends(get_db)):
  """The Post helper spends the owner's grant before it reads or posts anything. 403 without one.

  The chat is the caller's own, so a grant minted for another chat's agent never matches.
  """
  body = RespondPost(chat_id=principal.chat_id, **ask.body.model_dump())
  owner_grants.consume_owner_grant(db, principal, ask.app_id, ask.action, body)
  return {"consumed": True}
