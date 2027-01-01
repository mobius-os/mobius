"""The durable list of things a chat's agent needs from its owner.

Asking is separate from showing: an agent adds, revises and withdraws requests
here without ending its turn, and a turn end shows whatever is still open to
the owner, who settles each request on its own. The rows are the authority for
what is being asked and what the owner is shown, so the list survives
compaction, restart and a provider switch; the model's memory never is.
Platform-authored key-vault and shared-project deletion confirmations remain
turn-ending saved cards rather than entries in this list. See
OWNER_INPUT_REQUESTS_DESIGN.md for the contract.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

import logging

from sqlalchemy import and_, event, exists, func, or_, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from app import models, platform_edit_mode
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)


MAX_OPEN_REQUESTS = 20
MAX_SPEC_BYTES = 8 * 1024
# A secret request also stores its pre-authored consumer argv, which the
# sealed consumer validator allows up to 32 KiB.
MAX_SECRET_SPEC_BYTES = 48 * 1024
MAX_OPTIONS = 8
MAX_LINKS = 4
MAX_LINK_CHARS = 500
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")

# What a request asks for. No kind bars a turn; each request is settled on its
# own. An approval, restart, edit mode or secret is settled only by the owner,
# each through its own mechanism (an explicit option, Restart now, Turn on,
# the sealed form).
QUESTION = "question"
APPROVAL = "approval"
RESTART = "restart"
SECRET = "secret"
# Asks the owner to turn on "Let the agent change Möbius itself"
# (platform_edit_mode). The platform writes the whole card; the agent gives
# only its one-line reason, and the owner's Turn on itself saves the switch.
EDIT_MODE = "edit_mode"
SENSITIVE_KINDS = frozenset({APPROVAL, RESTART, SECRET, EDIT_MODE})
# Kinds an owner settles by one of the options the platform or the agent
# offered: typed text alone leaves them open.
_CHOICE_KINDS = (APPROVAL, EDIT_MODE)
_KIND_FIELDS = {
  QUESTION: {"prompt", "context", "options", "multiple", "links", "for"},
  APPROVAL: {"prompt", "context", "options", "work_key", "links"},
  RESTART: set(),
  SECRET: {"title", "description", "fields", "command", "cwd", "preset"},
  EDIT_MODE: {"reason"},
}
RESTART_PROMPT = "Restart Möbius to load the committed platform changes."
EDIT_MODE_PROMPT = "Let the agent change Möbius itself?"
EDIT_MODE_EFFECT = (
  "This turns it on for all chats. You can turn it off any time in "
  "Settings › Customization."
)
# The option ids of an edit mode request: Turn on saves the switch.
EDIT_MODE_TURN_ON, EDIT_MODE_NOT_NOW = "0", "1"
MAX_EDIT_MODE_REASON_CHARS = 200
SECRET_PRESETS = ("owner_credentials",)


# Who settled a request: the owner's side (an answer, Restart now, a ready
# boot, a sealed consumer). A participant other than the owner may answer a
# question too; the continuation it starts names who answered.
OWNER_ANSWER = "owner"
# An approval settled by words the owner typed in their own session
# (owner_typed_messages) instead of a tap: a guarded GitHub action's, another
# approval's, or permission to change Möbius. The answer keeps the message's
# audit record under "owner_message".
OWNER_MESSAGE_ANSWER = "owner_message"
# A step a live set card covers (pull_set_approval): the owner approved it on
# that card. The answer names the card.
SET_CARD_ANSWER = "owner_set_card"
OWNER_APPROVERS = (OWNER_ANSWER, OWNER_MESSAGE_ANSWER, SET_CARD_ANSWER)
# A shared chat's guest answered a question; the answer names them under "by".
GUEST_ANSWER = "guest"


class RequestError(ValueError):
  """The agent's edit cannot be applied; the message says how to fix it."""


def request_kind(row_or_spec: Any) -> str:
  """A stored request's kind; a question stores none."""
  spec = getattr(row_or_spec, "spec_json", row_or_spec) or {}
  return spec.get("kind", QUESTION)


def _text(value: Any, name: str, *, limit: int, required: bool = True) -> str | None:
  if value is None and not required:
    return None
  if not isinstance(value, str) or not value.strip():
    raise RequestError(f"{name} must be a non-empty string")
  if len(value) > limit:
    raise RequestError(f"{name} is longer than {limit} characters")
  return value.strip()


def _options(options: Any, *, minimum: int, maximum: int) -> list[dict[str, Any]]:
  if (not isinstance(options, list) or len(options) > maximum
      or len(options) < minimum):
    raise RequestError(
      f"options must be a list of {minimum}-{maximum}" if minimum
      else f"options must be a list of at most {maximum}"
    )
  saved_options = []
  for index, option in enumerate(options):
    if not isinstance(option, dict):
      raise RequestError("each option must be an object")
    if set(option) - {"label", "description"}:
      raise RequestError("an option takes only a label and a description")
    # A self-explanatory label needs no description; one is kept only when given.
    description = _text(
      option.get("description"), "option description", limit=500, required=False,
    )
    saved_options.append({
      "id": str(index),
      "label": _text(option.get("label"), "option label", limit=100),
      **({"description": description} if description else {}),
    })
  labels = [option["label"] for option in saved_options]
  if len(set(labels)) != len(labels):
    raise RequestError("option labels must be distinct")
  return saved_options


def normalize_spec(raw: dict[str, Any]) -> dict[str, Any]:
  """Validate one request's owner-visible content into its stored shape.

  A question with options is a choice (free text is always allowed beside the
  options when it is answered); one without is free text. An approval, restart
  or secret takes only what the owner is shown, validated by the same rules as
  the standalone cards; nothing it stores is ever a secret value.
  """
  kind = raw.get("kind", QUESTION) or QUESTION
  if kind not in _KIND_FIELDS:
    raise RequestError("kind must be question, approval, restart, edit_mode or secret")
  extra = sorted(
    name for name, value in raw.items()
    if value is not None and name != "kind" and name not in _KIND_FIELDS[kind]
  )
  if extra:
    raise RequestError(f"{article(kind)} {kind} request does not take {', '.join(extra)}")
  if kind == APPROVAL:
    spec = _approval_spec(raw)
  elif kind == RESTART:
    # The platform derives the whole restart action when it is shown.
    spec = {"kind": RESTART, "prompt": RESTART_PROMPT}
  elif kind == SECRET:
    spec = _secret_spec(raw)
  elif kind == EDIT_MODE:
    spec = _edit_mode_spec(raw)
  else:
    spec = _question_spec(raw)
  limit = MAX_SECRET_SPEC_BYTES if kind == SECRET else MAX_SPEC_BYTES
  if len(json.dumps(spec).encode("utf-8")) > limit:
    raise RequestError("the request is too large; shorten its text")
  return spec


# A request is read at a glance. The prompt is the one-sentence question; what
# the owner needs in order to answer goes in the context beneath it, and the
# full account belongs in the agent's reply text.
MAX_PROMPT_CHARS = 300
MAX_CONTEXT_CHARS = 1000


def _prompt_and_context(raw: dict[str, Any]) -> dict[str, Any]:
  prompt = raw.get("prompt")
  if isinstance(prompt, str) and len(prompt.strip()) > MAX_PROMPT_CHARS:
    raise RequestError(
      f"prompt is longer than {MAX_PROMPT_CHARS} characters: ask one short "
      "question, put what the owner needs to know in context, and keep the "
      "full explanation in your reply text"
    )
  context = _text(raw.get("context"), "context", limit=MAX_CONTEXT_CHARS, required=False)
  return {
    "prompt": _text(prompt, "prompt", limit=MAX_PROMPT_CHARS),
    **({"context": context} if context else {}),
    **_links(raw.get("links")),
  }


def _links(links: Any) -> dict[str, Any]:
  """The pages an agent wants beside its request, as `links` or nothing.

  A web address or a page of this Möbius, never a script or a host hidden
  behind sign-in details: the owner follows these to decide.
  """
  if links is None or links == []:
    return {}
  if not isinstance(links, list) or len(links) > MAX_LINKS:
    raise RequestError(f"links must be a list of at most {MAX_LINKS}")
  saved = []
  for link in links:
    if not isinstance(link, dict) or set(link) != {"label", "url"}:
      raise RequestError("each link takes a label and a url")
    url = _text(link["url"], "link url", limit=MAX_LINK_CHARS)
    try:
      parts = urlsplit(url)
      host = parts.hostname
    except ValueError as exc:
      raise RequestError("a link url is not a valid address") from exc
    web = parts.scheme == "https" and host and "@" not in parts.netloc
    if re.search(r"[\s\\]", url) or not (web or url.startswith("/shell/")):
      raise RequestError("a link url must be a full https:// address or a /shell/ page")
    saved.append({"label": _text(link["label"], "link label", limit=80), "url": url})
  return {"links": saved}


# A pull request named in full: an approval's work_key
# (`github:<owner>/<repo>:pr:<number>:…`, after an app agent's own prefix) or
# GitHub's own `owner/repo#number` in the prompt.
_REPO = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+"
_KEY_PULL_RE = re.compile(rf"(?:^|:)github:({_REPO}):pr:(\d+)(?=:|$)")
_PROMPT_PULL_RE = re.compile(rf"(?<![\w./-])({_REPO})#(\d+)\b")
# A guarded pull-request action named in full by an approval's work_key:
# `github:<owner>/<repo>:pr:<number>:<full head sha>:<action>`, top-level only
# (an app agent's prefixed key never matches). Words the owner types on such a
# card are cited to that action (github-workflows), which also answers the card.
_PR_ACTION_KEY_RE = re.compile(rf"^github:({_REPO}):pr:([1-9]\d{{0,9}}):([0-9a-f]{{40}}):(merge|ready|draft|close)$")


def pr_action_of(work_key: str | None) -> dict[str, Any] | None:
  """The guarded pull-request action a work_key names exactly, or None."""
  match = _PR_ACTION_KEY_RE.fullmatch(work_key or "")
  if match is None:
    return None
  repo, number, head_sha, action = match.groups()
  return {"action": action, "repo": repo, "number": int(number), "head_sha": head_sha}



def request_links(spec: dict[str, Any]) -> list[dict[str, str]]:
  """Where the owner can look before answering: the pull request the action is
  on, any others the prompt names in full (at most MAX_LINKS together), then
  the agent's own links. The platform's come first, so no agent's label ever
  stands in for the action's own pull request."""
  named = [*_KEY_PULL_RE.findall(spec.get("work_key") or ""),
           *_PROMPT_PULL_RE.findall(spec.get("prompt") or "")]
  links: dict[str, dict[str, str]] = {}
  for repo, number in named:
    url = f"https://github.com/{repo}/pull/{number}"
    if len(links) < MAX_LINKS:
      links.setdefault(url.lower(), {"label": f"{repo}#{number}", "url": url})
  for link in spec.get("links") or []:
    links.setdefault(link["url"].rstrip("/").lower(), dict(link))
  return list(links.values())


# What a GitHub approval says it will send or allow, in the platform's own
# labels (routes/contribution_owner_grants), whenever it was asked.
_SENDS_RE = re.compile(
  r"^(Asking|Follow-ups|Note, exactly as posted|Review, exactly as posted|Test files added|Screenshots added|Commits pushed"
  r"|(?:Comment|Reply in review thread \d+|Description), (?:exactly as posted|as posted with screenshot links)"
  r"|Title, exactly as posted): ",
  re.MULTILINE)


def fact_line(label: str, value: str) -> str:
  """One fact of an approval's context. A value may hold a whole message: its
  later lines are marked, so text written into it cannot pass for another
  fact (nor for one of the labels ``_SENDS_RE`` reads)."""
  return f"{label}: " + "\n│ ".join(value.splitlines())


def shown_whole(spec: dict[str, Any]) -> bool:
  """Whether the owner must see all of a request's context before a tick: an
  installed app's approval (app_approvals), or a GitHub approval that sends or
  allows something of its own."""
  return bool(spec.get("app_approval")
              or (spec.get("platform_status") and _SENDS_RE.search(spec.get("context") or "")))


def typed_words_route(spec: dict[str, Any]) -> str:
  """What the owner's words typed on an approval can do: "settle" it, be
  "cite"d for its guarded GitHub action, or nothing until they "tick" it (an
  installed app's approval, a review or reply sent in the owner's name, or a set card,
  whose ticks say which pull requests it covers). A platform card saved before
  ``tick_only`` was recorded on each of them may be any of these."""
  if spec.get("app_approval") or spec.get("pull_set") or spec.get("tick_only", bool(spec.get("platform_status"))):
    return "tick"
  return "cite" if spec.get("platform_status") or pr_action_of(spec.get("work_key")) else "settle"


def _question_spec(raw: dict[str, Any]) -> dict[str, Any]:
  saved_options = _options(raw.get("options") or [], minimum=0, maximum=MAX_OPTIONS)
  multiple = raw.get("multiple", False)
  if not isinstance(multiple, bool):
    raise RequestError("multiple must be true or false")
  if multiple and len(saved_options) < 2:
    raise RequestError("multiple needs at least two options")
  person = _named_person(raw.get("for"))
  return {
    **_prompt_and_context(raw),
    **({"for": person} if person else {}),
    "fields": [{
      "name": "answer",
      "kind": "choice" if saved_options else "text",
      **({"options": saved_options} if saved_options else {}),
      **({"multiple": True} if multiple else {}),
    }],
  }


# ---- Who a question in a shared chat is for ----------------------------------
#
# A question is for anyone in the chat unless its agent named one person: the
# owner, or one guest. Everyone reads it; only that person answers it
# (`may_answer`). Stored as who they are in this chat, the same mark their
# messages carry (`chat_authors`), so a handle invited again later is not them.

FOR_OWNER, FOR_ANYONE = "owner", "anyone"


def _named_person(value: Any) -> str | None:
  """An agent's `for` in its one written form; None is anyone."""
  from app.chat_authors import clean_handle

  if value is None or value == FOR_ANYONE:
    return None
  if value == FOR_OWNER:
    return FOR_OWNER
  handle = clean_handle(value) if isinstance(value, str) and value.startswith("@") else None
  if handle is None:
    raise RequestError('for is one person\'s "@handle", "owner" or "anyone"')
  return handle


def _addressed(db: Session, chat_id: str, spec: dict[str, Any]) -> dict[str, Any]:
  """A normalized spec with the person it names found among the chat's people."""
  from app import chat_authors, chat_shares

  person = spec.get("for")
  if person is None:
    return spec
  share = db.get(models.ChatShare, chat_id)
  if share is None:
    raise RequestError("for is only for a chat shared with other people; leave it out here")
  if person in (FOR_OWNER, chat_authors.clean_handle(share.owner_handle)):
    return {**spec, "for": chat_authors.author("owner", share.owner_handle)}
  members = chat_shares.live_members(db, chat_id)
  for member in members:
    if chat_authors.clean_handle(member.handle) == person:
      return {**spec, "for": chat_authors.author("guest", member.handle, member.id)}
  raise _not_in_chat(person, members)


def _not_in_chat(person: str, members: list[models.ChatShareMember]) -> RequestError:
  here = ", ".join([FOR_OWNER, *(member.handle for member in members)])
  return RequestError(f"{person} is not in this chat; for can name: {here}")


def _require_person_still_here(db: Session, request_id: str) -> None:
  """Refuse a request this transaction has written, not yet committed, when
  the guest it names is gone.

  ``_addressed`` found them before the write. Once written, this transaction
  is the database's one writer, so what it reads now is final: a guest whose
  access ended meanwhile is seen here, and one who goes later closes this
  request themselves (`stage_member_gone`, which reads after its own write).
  """
  from app import chat_shares

  chat_id, spec = db.query(
    models.OwnerInputRequest.chat_id, models.OwnerInputRequest.spec_json,
  ).filter(models.OwnerInputRequest.id == request_id).one()
  person = (spec or {}).get("for")
  if person is None or person["role"] == "owner":
    return
  members = chat_shares.live_members(db, chat_id)
  if person["member"] not in {member.id for member in members}:
    refused = _not_in_chat(person["handle"], members)
    db.rollback()
    raise refused


def _editable_person(person: dict[str, Any]) -> str:
  return FOR_OWNER if person["role"] == "owner" else person["handle"]


def may_answer(row: models.OwnerInputRequest, *, owner: bool, author: dict | None) -> bool:
  """Whether this person may answer the question: anyone in the chat, or only
  the one it names. ``owner`` is the owner themselves; ``author`` a guest's
  mark (`chat_authors.author_for`)."""
  from app.chat_authors import is_guest_author

  person = (row.spec_json or {}).get("for")
  if person is None:
    return True
  if person["role"] == "owner":
    return owner
  return is_guest_author(author) and author.get("member") == person["member"]


def stage_member_gone(db: Session, member: models.ChatShareMember) -> list[str]:
  """Close the open questions only this person could answer, in the commit
  that ends their access: nobody else may, so they would stay open for good.
  Returns their ids; once committed, work that waited on nothing else goes on
  without them (`owner_input.continue_without_answer`).

  The end of their access is written first. From then on nobody else can
  commit, so no question is addressed to them after these are read
  (`_require_person_still_here`)."""
  db.flush()
  closed = []
  for row in open_requests(db, member.chat_id):
    person = (row.spec_json or {}).get("for")
    if person and person["role"] == "guest" and person["member"] == member.id:
      gone = "left this chat" if member.left_at is not None else "no longer has access to this chat"
      if stage_platform_withdrawn(db, member.chat_id, row, f"{member.handle} {gone}"):
        closed.append(row.id)
  return closed


def _edit_mode_spec(raw: dict[str, Any]) -> dict[str, Any]:
  """The platform's card: its question, the agent's one-line reason, what
  Turn on does, and the two fixed choices."""
  reason = _text(raw.get("reason"), "reason", limit=MAX_EDIT_MODE_REASON_CHARS)
  if "\n" in reason:
    raise RequestError("an edit_mode reason is one line")
  return {
    "kind": EDIT_MODE, "prompt": EDIT_MODE_PROMPT, "reason": reason,
    "context": f"Needed to: {reason}\n{EDIT_MODE_EFFECT}",
    "fields": [{"name": "answer", "kind": "choice", "options": [
      {"id": EDIT_MODE_TURN_ON, "label": "Turn on"},
      {"id": EDIT_MODE_NOT_NOW, "label": "Not now"},
    ]}],
  }


def _approval_spec(raw: dict[str, Any]) -> dict[str, Any]:
  """An approval's limits: one prompt, two or three choices, and
  the exact action (`work_key`) the approval is for."""
  from app.agent_work_claims import clean_work_key

  if not isinstance(raw.get("work_key"), str):
    raise RequestError("an approval needs work_key, the exact action it authorises")
  try:
    work_key = clean_work_key(raw["work_key"])
  except ValueError as exc:
    raise RequestError(str(exc)) from exc
  return {
    "kind": APPROVAL,
    **_prompt_and_context(raw),
    "fields": [{
      "name": "answer", "kind": "choice",
      "options": _options(raw.get("options"), minimum=2, maximum=3),
    }],
    "work_key": work_key,
  }


def _secret_spec(raw: dict[str, Any]) -> dict[str, Any]:
  """A sealed card's prompts and its pre-authored consumer; never a value.

  Validated by the same functions as every sealed card
  (`secure_inputs.validate_request_spec`,
  `saved_secure_inputs.validate_consumer_spec`).
  """
  from app import secure_inputs
  from app.saved_secure_inputs import validate_consumer_spec

  preset = raw.get("preset")
  if preset is not None:
    if preset not in SECRET_PRESETS:
      raise RequestError("preset must be owner_credentials")
    if any(raw.get(name) is not None for name in _KIND_FIELDS[SECRET] - {"preset"}):
      raise RequestError("the owner_credentials preset takes no other secret fields")
    request = secure_inputs.OWNER_CREDENTIALS_REQUEST
    consumer_payload = {
      "command": ["owner-credentials"], "action": "owner-credentials",
      # The credential updater ignores its directory; any existing one works.
      "cwd": str(Path(__file__).resolve().parent.parent),
    }
  else:
    request = {key: raw.get(key) for key in ("title", "description", "fields")}
    request["description"] = request["description"] or ""
    command = raw.get("command")
    cwd = raw.get("cwd") or "/data"
    consumer_payload = {"command": command, "cwd": cwd, "action": "run"}
  try:
    title, description, _mode, fields = secure_inputs.validate_request_spec(
      title=request["title"], description=request["description"],
      mode="sealed", fields=request["fields"],
    )
    consumer = validate_consumer_spec(consumer_payload)
  except ValueError as exc:
    raise RequestError(str(exc)) from exc
  return {
    "kind": SECRET,
    "prompt": title,
    **({"preset": preset} if preset else {}),
    "secure_input": {
      "title": title, "description": description, "mode": "sealed", "fields": fields,
    },
    "consumer": consumer,
  }


def editable_spec(spec: dict[str, Any]) -> dict[str, Any]:
  """A stored spec in the shape an agent supplies it, so an update can state
  only what changes."""
  kind = request_kind(spec)
  field = (spec.get("fields") or [{}])[0]
  options = [
    {k: v for k, v in option.items() if k != "id"} for option in field.get("options", [])
  ]
  if kind == APPROVAL:
    return {"kind": APPROVAL,
            **{name: spec[name] for name in ("prompt", "context", "links") if spec.get(name)},
            "options": options, "work_key": spec["work_key"]}
  if kind == RESTART:
    return {"kind": RESTART}
  if kind == EDIT_MODE:
    return {"kind": EDIT_MODE, "reason": spec["reason"]}
  if kind == SECRET:
    if spec.get("preset"):
      return {"kind": SECRET, "preset": spec["preset"]}
    secure = spec["secure_input"]
    return {
      "kind": SECRET, "title": secure["title"], "description": secure["description"],
      "fields": [dict(item) for item in secure["fields"]],
      "command": list(spec["consumer"]["command"]), "cwd": spec["consumer"]["cwd"],
    }
  return {
    **{name: spec[name] for name in ("prompt", "context", "links") if spec.get(name)},
    **({"options": options} if options else {}),
    **({"multiple": True} if field.get("multiple") else {}),
    **({"for": _editable_person(spec["for"])} if spec.get("for") else {}),
  }


def _require_same_binding(row: models.OwnerInputRequest, spec: dict[str, Any]) -> None:
  """What an answer would authorise never changes under the answer.

  A request keeps its kind; an approval keeps the exact action it claimed,
  and a secret keeps the consumer its values go to. To change either, the
  agent withdraws the request (which releases an approval's claim) and adds
  a new one.
  """
  old = row.spec_json or {}
  if request_kind(old) != request_kind(spec):
    raise RequestError(
      f"{row.key!r} is an open {request_kind(old)} request; withdraw it before "
      f"asking a {request_kind(spec)} under that key"
    )
  if old.get("work_key") != spec.get("work_key"):
    raise RequestError(
      "an approval's work_key cannot change; withdraw this request (which "
      "releases its claim) and add a new one for the other action"
    )
  if old.get("consumer") != spec.get("consumer") or old.get("preset") != spec.get("preset"):
    raise RequestError(
      "a secret's consumer cannot change; withdraw this request and add a new one"
    )


def goal_task_ids(db: Session, goal_id: str | None) -> set[str] | None:
  """The task ids of a Goal's plan, or None when there is no such Goal."""
  goal = db.get(models.ChatGoal, goal_id) if goal_id else None
  if goal is None:
    return None
  plan = goal.plan_json if isinstance(goal.plan_json, dict) else {}
  return {
    task["id"] for task in plan.get("tasks") or []
    if isinstance(task, dict) and isinstance(task.get("id"), str)
  }


def normalize_blocks(raw: Any, *, task_ids: set[str] | None = None) -> dict[str, Any]:
  """What waits on the answer: Goal task ids and/or a plain description.

  With ``task_ids`` (the attached Goal's plan) a task id the plan does not
  have is refused: a mistyped id would fence nothing.
  """
  if raw is None:
    return {}
  if not isinstance(raw, dict) or not set(raw).issubset({"tasks", "work"}):
    raise RequestError("blocks takes tasks (a list of Goal task ids) and/or work (text)")
  tasks = raw.get("tasks") or []
  if (not isinstance(tasks, list) or len(tasks) > 20
      or any(not isinstance(task, str) or not task or len(task) > 64 for task in tasks)):
    raise RequestError("blocks.tasks must be a short list of Goal task ids")
  unknown = [task for task in tasks if task_ids is not None and task not in task_ids]
  if unknown:
    valid = ", ".join(sorted(task_ids or ())) or "none"
    raise RequestError(
      f"blocks.tasks names {', '.join(unknown)}, not a task of this chat's Goal; "
      f"its task ids are: {valid}"
    )
  work = _text(raw.get("work"), "blocks.work", limit=500, required=False)
  return {**({"tasks": tasks} if tasks else {}), **({"work": work} if work else {})}


def _agent_requests(db: Session, chat_id: str) -> Query:
  """The chat's requests its agent may know of: all, but in a shared project's
  room only those the room's own turns made. The ones before it may hold what
  an agent read with the owner's whole reach; the owner still sees and
  settles them."""
  from app.project_agent_access import room_runs

  query = db.query(models.OwnerInputRequest).filter(models.OwnerInputRequest.chat_id == chat_id)
  runs = room_runs(db, chat_id)
  return query if runs is None else query.filter(
    models.OwnerInputRequest.created_by_run_id.in_(runs))


def open_requests(
  db: Session, chat_id: str, *, for_agent: bool = False,
) -> list[models.OwnerInputRequest]:
  """The chat's open requests; ``for_agent``, only those its agent may know of."""
  query = _agent_requests(db, chat_id) if for_agent else (
    db.query(models.OwnerInputRequest).filter(models.OwnerInputRequest.chat_id == chat_id))
  return (
    query.filter(models.OwnerInputRequest.status == "open")
    .order_by(models.OwnerInputRequest.created_at.asc(),
              models.OwnerInputRequest.id.asc())
    .all()
  )


_BEFORE_ROOM = "a request from before this project was shared, which only the owner can see"


def find_open(db: Session, chat_id: str, ref: str) -> models.OwnerInputRequest:
  """Resolve a key to this chat's open request, never another chat's.

  Keys are unique among a chat's open requests. A request that is no longer
  open is named with what closed it, so an edit that lost a race with an
  answer says so."""
  known = _agent_requests(db, chat_id).filter(models.OwnerInputRequest.key == ref)
  row = known.filter(models.OwnerInputRequest.status == "open").first()
  if row is not None:
    return row
  if open_request_by_key(db, chat_id, ref) is not None:
    raise RequestError(f"{ref!r} is taken by {_BEFORE_ROOM}; use another key")
  closed = known.order_by(models.OwnerInputRequest.updated_at.desc()).first()
  if closed is not None:
    raise RequestError(
      f"{closed.key!r} is no longer open: it was {closed.status}; list to see "
      "what is open and what was settled"
    )
  raise RequestError(f"no open request {ref!r} in this chat; list to see what is open")


def _require_distinct_prompt(
  db: Session, chat_id: str, spec: dict[str, Any], *, except_id: str | None,
) -> None:
  """Two open requests with one prompt would read as one question to the owner.

  A GitHub approval's prompt names the action, and its context opens with the
  pull request's title: two new pull requests on one project share the prompt.
  The same question to two people is two: each names who it is for.
  """
  read = ("prompt", "context") if spec.get("platform_status") else ("prompt", "for")
  for row in open_requests(db, chat_id, for_agent=True):
    if row.id != except_id and all((row.spec_json or {}).get(part) == spec.get(part) for part in read):
      raise RequestError(
        f"the open request {row.key!r} already asks this; revise it or reword this one"
      )


def require_valid_key(key: Any) -> str:
  if not isinstance(key, str) or not KEY_RE.match(key):
    raise RequestError("key must be a short lowercase name such as deploy-target")
  return key


def open_request_by_key(db: Session, chat_id: str, key: str) -> models.OwnerInputRequest | None:
  return (
    db.query(models.OwnerInputRequest)
    .filter_by(chat_id=chat_id, key=key, status="open").first()
  )


def require_can_add(db: Session, chat_id: str, spec: dict[str, Any]) -> None:
  """Everything that would refuse a new request, checked before any side
  effect of adding it (an approval's claim) is taken."""
  rows = open_requests(db, chat_id)
  kind = request_kind(spec)
  if kind in (RESTART, EDIT_MODE) and any(request_kind(row) == kind for row in rows):
    raise RequestError(f"this chat already has an open {kind} request")
  _require_distinct_prompt(db, chat_id, spec, except_id=None)
  if len(rows) >= MAX_OPEN_REQUESTS:
    own = len(open_requests(db, chat_id, for_agent=True))
    way_out = "withdraw or merge some before adding another"
    if own < len(rows):
      way_out = (
        f"{len(rows) - own} of them are from before this project was shared and only the "
        "owner can answer those, so ask them to" + (f", or {way_out}" if own else "")
      )
    raise RequestError(f"this chat already has {MAX_OPEN_REQUESTS} open requests; {way_out}")


# Results an edit names. An identical re-add or update is `unchanged`.
CREATED, REVISED, UNCHANGED = "created", "revised", "unchanged"


def record_request(
  db: Session, *, chat_id: str, run_id: str | None, goal_id: str | None,
  key: str, spec: dict[str, Any], blocks: Any = None,
) -> tuple[models.OwnerInputRequest, str]:
  """Record a request, or revise the open one that already has this key; the
  row and what happened (`created`, `revised`, `unchanged`).

  The key makes asking idempotent: a retry after a lost response, or the same
  question re-derived after compaction, lands on the same row, and revises it
  exactly as `update` does (only what it states changes; an unstated
  `blocks` keeps the recorded fence). An approval's work_key is claimed by
  the caller before the row exists (see the route).
  """
  require_valid_key(key)
  # An add states its kind; a question states none.
  changes = {**spec, "kind": spec.get("kind") or QUESTION}

  def revise() -> tuple[models.OwnerInputRequest, str]:
    return revise_request(db, chat_id=chat_id, ref=key, spec=changes, blocks=blocks,
                          goal_id=goal_id)

  if open_request_by_key(db, chat_id, key) is not None:
    return revise()
  normalized = _addressed(db, chat_id, normalize_spec(spec))
  normalized_blocks = normalize_blocks(blocks, task_ids=goal_task_ids(db, goal_id))
  require_can_add(db, chat_id, normalized)
  row = models.OwnerInputRequest(
    id=str(uuid.uuid4()), chat_id=chat_id, goal_id=goal_id,
    created_by_run_id=run_id, key=key, revision=1,
    spec_json=normalized, blocks_json=normalized_blocks, status="open",
  )
  db.add(row)
  try:
    db.flush()
    _require_person_still_here(db, row.id)
    db.commit()
  except IntegrityError:
    # A concurrent add of the same key won the open-key index; revise its row.
    db.rollback()
    if open_request_by_key(db, chat_id, key) is None:
      raise
    return revise()
  return row, CREATED


def revise_request(
  db: Session, *, chat_id: str, ref: str,
  spec: dict[str, Any] | None = None, blocks: Any = None, goal_id: str | None = None,
) -> tuple[models.OwnerInputRequest, str]:
  """Revise an open request; the row and `revised` or `unchanged`.

  ``spec`` states only what changes, merged into the request's current
  content. With ``goal_id`` (the attached Goal) `blocks.tasks` must name its
  tasks. Only a change the owner would see is a new revision. What a request
  blocks is the agent's bookkeeping; revising it must not invalidate an
  answer the owner is typing.

  A reword of a request the owner was already shown is shown at once (the
  entry reads "Updated", and a draft for the old wording needs an
  edit before it is sent), so its commit bumps the projection clock; a
  request not yet shown still waits for its turn end.
  """
  changes = spec
  task_ids = goal_task_ids(db, goal_id)

  def change(row: models.OwnerInputRequest) -> dict[str, Any] | None:
    if changes and changes.get("kind", request_kind(row)) != request_kind(row):
      _require_same_binding(row, {"kind": changes["kind"]})
    spec = row.spec_json if changes is None else _addressed(db, chat_id, normalize_spec(
      {**editable_spec(row.spec_json), **changes},
    ))
    _require_same_binding(row, spec)
    values: dict[str, Any] = {}
    if spec != row.spec_json:
      _require_not_consuming(db, row, chat_id)
      _require_distinct_prompt(db, row.chat_id, spec, except_id=row.id)
      values.update(spec_json=spec, revision=row.revision + 1)
    if blocks is not None:
      normalized_blocks = normalize_blocks(blocks, task_ids=task_ids)
      if normalized_blocks != (row.blocks_json or {}):
        values["blocks_json"] = normalized_blocks
    return values or None

  row, changed, _ = _edit_open(
    db, chat_id, ref, change, stage_after=lambda row: _require_person_still_here(db, row.id),
  )
  return row, REVISED if changed else UNCHANGED


def _require_not_consuming(db: Session, row: models.OwnerInputRequest, chat_id: str) -> None:
  """Refuse to reword or withdraw a secret whose values are already with its
  consumer: only the consumer's fixed outcome may settle it, at the revision
  the owner filled in, so the outcome is never lost."""
  if request_kind(row) != SECRET:
    return
  sealed = db.get(models.SavedSecureInput, row.id)
  if sealed is not None and sealed.chat_id == chat_id and sealed.status == "consuming":
    raise RequestError(
      f"{row.key!r} is being consumed now; its outcome arrives when the "
      "consumer finishes"
    )


_EDIT_ATTEMPTS = 2


def _edit_open(
  db: Session, chat_id: str, ref: str,
  change: Callable[[models.OwnerInputRequest], dict[str, Any] | None],
  stage_after: Callable[[models.OwnerInputRequest], Any] | None = None,
) -> tuple[models.OwnerInputRequest, bool, Any]:
  """Apply one edit to an open request, conditional on the state it read.

  ``change(row)`` returns the column values to write, or None when nothing
  changes. The write applies only if the row is still open at the revision
  and update time this edit read, so a concurrent edit or an owner's answer
  is never overwritten: the edit is read and merged once more, and refused
  naming the request's state if it moved again. ``stage_after(row)`` stages
  what follows the write in the same commit; its result is returned.
  Returns (row, whether it was written, ``stage_after``'s result).
  """
  for _attempt in range(_EDIT_ATTEMPTS):
    row = find_open(db, chat_id, ref)
    values = change(row)
    if values is None:
      return row, False, None
    values["updated_at"] = now_naive_utc()
    written = db.query(models.OwnerInputRequest).filter(
      models.OwnerInputRequest.id == row.id,
      models.OwnerInputRequest.status == "open",
      models.OwnerInputRequest.revision == row.revision,
      models.OwnerInputRequest.updated_at == row.updated_at,
    ).update(values, synchronize_session=False)
    if written == 1:
      after = stage_after(row) if stage_after is not None else None
      if values.get("status") in ("withdrawn", "answered"):
        bump_owner_requests_version(db, chat_id)
        _stage_unanswered_record(db, chat_id, row)
      elif "revision" in values and row.shown_revision is not None:
        # A shown request's new wording reaches the owner's view now.
        bump_owner_requests_version(db, chat_id)
      db.commit()
      db.refresh(row)
      return row, True, after
    db.rollback()
  current = db.get(models.OwnerInputRequest, row.id)
  raise RequestError(
    f"{row.key!r} changed while this edit was applied (now {current.status}, "
    f"revision {current.revision}); list it and edit again if it still matters"
  )


def owner_record(
  site: str | None, *, answers: list[dict[str, Any]], unanswered: list[dict[str, Any]] | None = None,
  rows: Sequence[models.OwnerInputRequest] = (), cid: str | None = None,
  content: str | None = None, reason: str = "question_answer",
  into: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """The one builder of an owner record, the hidden continuation the
  transcript draws an owner's settlement from: answers (each with what it
  `asked`), a closure without an answer (none), a secret's settlement, and a
  Restart now press drawn on the record that shows it
  (`project_restart_records`).

  ``site`` is the latest finished reply then (`owner_block_run_id`; None is
  the end of the conversation) and ``unanswered`` the rest of the block then
  (`owner_unanswered`). ``rows`` are the requests it settles:
  their Goal and source when they share one. ``into`` is the message that
  carries it (an answer's continuation the route built, or a projected one),
  whose own fields are kept; otherwise a new one is made with ``reason``.
  Never holds a secret value: an entry is what `asked_entry` keeps.
  """
  record = into if into is not None else {
    "role": "user", "hidden": True, "kind": "continuation", "continuation_reason": reason,
    "ts": int(now_naive_utc().timestamp() * 1000), "content": "",
  }
  if cid:
    record["cid"] = cid
  if content is not None:
    record["content"] = content
  if rows:
    goals = {row.goal_id for row in rows}
    sources = {row.created_by_run_id for row in rows}
    record["goal_id"] = goals.pop() if len(goals) == 1 else None
    record["source_work_id"] = sources.pop() if len(sources) == 1 else None
  record["owner_answers"] = answers
  if unanswered:
    record["owner_unanswered"] = unanswered
  if site:
    record["owner_block_run_id"] = site
  return record


def _stage_unanswered_record(db: Session, chat_id: str, row: models.OwnerInputRequest) -> None:
  """Keep a shown request's non-owner closure as a durable, safe record."""
  if row.shown_revision is None:
    return
  from app import transcript_rows

  chat = db.get(models.Chat, chat_id)
  if chat is None:
    return
  transcript_rows.append(db, chat, owner_record(
    block_site(db, chat_id), answers=[], unanswered=[asked_entry(_entry(row, None, None))],
    cid=f"owner-request-closed:{row.id}", reason="owner_request_closed",
  ))


# The visible record of an approval the owner gave in a message they typed.
OWNER_MESSAGE_APPROVED = "Approved in your message"
# ...and of a Möbius change they asked for in one: it counts in that chat only.
OWNER_MESSAGE_EDIT_MODE = "Allowed in this chat by your message"
_OWNER_MESSAGE_LABELS = {APPROVAL: OWNER_MESSAGE_APPROVED, EDIT_MODE: OWNER_MESSAGE_EDIT_MODE}


def stage_owner_message_record(db: Session, row: models.OwnerInputRequest, cited: dict[str, Any],
                               *, chose: str | None = None) -> None:
  """Show the owner, in their chat, that their message settled this request.

  One read-only line just above the reply that used it: the request's
  platform-written prompt and what the message settled ("Approved in your
  message" for a guarded action, else ``chose``, the option's own label:
  only the agent's wording says which one means yes), with the cited words on request. Never blocking
  and never a card. Appended in the caller's transaction, as
  `_stage_unanswered_record` is, so the settlement and its record commit or
  roll back together.
  """
  from app import transcript_rows

  chat = db.get(models.Chat, row.chat_id)
  if chat is None:
    return
  kind = request_kind(row)
  words = f"\u201c{cited['excerpt']}\u201d"
  if cited.get("question") and cited.get("request_id") != row.id:  # the line above it already asks this one
    words += f" (your reply to \u201c{cited['question']}\u201d)"
  transcript_rows.append(db, chat, owner_record(
    block_site(db, row.chat_id), answers=[{
      "key": row.key, "kind": kind, "prompt": (row.spec_json or {}).get("prompt") or "",
      "selected": [chose or _OWNER_MESSAGE_LABELS[kind]], "text": words,
    }], cid=f"owner-message-approval:{row.id}", reason="owner_message_approval",
  ))
  bump_owner_requests_version(db, row.chat_id)


def record_edit_mode_by_owner_message(
  db: Session, *, chat_id: str, run_id: str | None, goal_id: str | None,
  key: str, spec: dict[str, Any], cited: dict[str, Any],
) -> models.OwnerInputRequest:
  """Record that the owner's own typed message (verified by the caller,
  `owner_typed_messages.verify`) asked for a change to Möbius itself.

  It settles this chat's open edit mode request, or is saved already
  answered when none is open, with a visible record and no card. The switch
  is not touched: the message allows Möbius changes in this chat (and its
  helpers) only (`platform_edit_mode.chat_may_change_mobius`). A retry citing
  the same message returns the record it made. A message typed before the
  owner's latest Not now in this chat, or before they last turned the switch
  off, is refused: that choice is newer.
  """
  require_valid_key(key)
  normalized = normalize_spec(spec)
  if not _typed_after_last_refusal(db, chat_id, cited):
    raise RequestError(
      "the owner chose Not now or turned the switch off after that message, so "
      "it no longer allows changing Möbius; only a newer message of theirs can"
    )
  earlier = _edit_mode_by_message(db, chat_id, cited)
  if earlier is not None:
    return earlier
  answer = {"text": OWNER_MESSAGE_EDIT_MODE, "owner_message": cited}
  row = next((row for row in open_requests(db, chat_id) if request_kind(row) == EDIT_MODE), None)
  if row is not None:
    if not stage_answered(db, row, answer, revision=row.revision, by=OWNER_MESSAGE_ANSWER):
      db.rollback()
      raise RequestError(f"{row.key!r} changed while it was settled; list it and try again")
  else:
    if open_request_by_key(db, chat_id, key) is not None:
      raise RequestError(f"{key!r} is an open request of another kind; use another key")
    now = now_naive_utc()
    row = models.OwnerInputRequest(
      id=str(uuid.uuid4()), chat_id=chat_id, goal_id=goal_id, created_by_run_id=run_id,
      key=key, revision=1, spec_json=normalized, blocks_json={}, status="answered",
      answer_json=answer, answered_revision=1, answered_by=OWNER_MESSAGE_ANSWER, answered_at=now,
    )
    db.add(row)
    db.flush()
  stage_owner_message_record(db, row, cited)
  db.commit()
  db.refresh(row)
  return row


def _settled_edit_mode_rows(db: Session, chat_id: str, by: str) -> list[models.OwnerInputRequest]:
  rows = db.query(models.OwnerInputRequest).filter_by(
    chat_id=chat_id, status="answered", answered_by=by,
  ).all()
  return [row for row in rows if request_kind(row) == EDIT_MODE]


def _edit_mode_by_message(db: Session, chat_id: str, cited: dict[str, Any]) -> models.OwnerInputRequest | None:
  """This chat's edit mode record already settled by the cited message."""
  return next((
    row for row in _settled_edit_mode_rows(db, chat_id, OWNER_MESSAGE_ANSWER)
    if (row.answer_json or {}).get("owner_message", {}).get("cid") == cited["cid"]
  ), None)


def owner_message_allows_edit_mode(db: Session, chat_id: str) -> bool:
  """Whether a message the owner typed in this chat allows changing Möbius
  here. Their latest choice counts, so a later Not now here, or turning the
  switch off, withdraws it."""
  return any(
    _typed_after_last_refusal(db, chat_id, row.answer_json["owner_message"])
    for row in _settled_edit_mode_rows(db, chat_id, OWNER_MESSAGE_ANSWER)
  )


def _typed_after_last_refusal(db: Session, chat_id: str, cited: dict[str, Any]) -> bool:
  """Whether the cited message is newer than the owner's latest Not now in
  this chat and than their last turning the switch off."""
  refused = [
    row.answered_at for row in _settled_edit_mode_rows(db, chat_id, OWNER_ANSWER)
    if (row.answer_json or {}).get("selected") == [EDIT_MODE_NOT_NOW] and row.answered_at
  ]
  turned_off_at = platform_edit_mode.turned_off_at()
  if turned_off_at is not None:
    refused.append(turned_off_at)
  typed_at = datetime.fromisoformat(cited["typed_at"].removesuffix("Z"))
  return not refused or typed_at > max(refused)


def set_pending_question_id(db: Session, chat: models.Chat, value: str | None) -> None:
  """Change the barring card and the owner projection in one transaction."""
  if chat.pending_question_id == value:
    return
  chat.pending_question_id = value
  bump_owner_requests_version(db, chat.id)


def bump_owner_requests_version(db: Session, chat_id: str, *, publish: bool = True) -> None:
  """Advance the chat's projection clock in the caller's transaction.

  Every change to what the owner is shown bumps it, so this is also what
  publishes the change: once the caller's outermost transaction commits,
  every view hears of it (`_publish_changed`). No caller publishes by hand.
  Only a block site move that changes nothing on screen passes
  ``publish=False`` (`_move_block_site`).
  """
  db.query(models.Chat).filter(models.Chat.id == chat_id).update({
    models.Chat.owner_requests_version: models.Chat.owner_requests_version + 1,
  }, synchronize_session=False)
  if publish:
    db.info.setdefault(_CHANGED_CHATS, set()).add(chat_id)


def withdraw(
  db: Session, *, chat_id: str, ref: str, reason: str, by: str = "agent",
) -> tuple[models.OwnerInputRequest, bool | None]:
  """Close a request no longer to be answered, keeping why and who closed it
  (`by`: the agent, or the platform when it can no longer be shown as asked).

  Withdrawing an approval also releases the work claim it took, when this
  chat still owns it open and no other open request of this chat is for the
  same action: nobody will perform an action whose approval was withdrawn.
  Returns the row and, for an approval, whether its claim was released.
  """
  clean_reason = _text(reason, "reason", limit=500)

  def change(row: models.OwnerInputRequest) -> dict[str, Any]:
    _require_not_consuming(db, row, chat_id)
    return {"status": "withdrawn", "outcome_json": {"reason": clean_reason, "by": by}}

  def release(row: models.OwnerInputRequest) -> bool | None:
    db.refresh(row)
    stage_decision_closed(db, row)
    if request_kind(row) == RESTART:
      stage_restart_wait_withdrawn(db, chat_id, row.id)
    if request_kind(row) != APPROVAL:
      return None
    return stage_release_approval_claim(
      db, chat_id, row.spec_json["work_key"],
      outcome=f"Approval request withdrawn: {clean_reason}",
    )

  row, _written, released = _edit_open(db, chat_id, ref, change, release)
  return row, released


def stage_release_approval_claim(
  db: Session, chat_id: str, work_key: str, *, outcome: str,
  run_id: str | None = None,
) -> bool:
  """Release, in the caller's transaction, the open claim an approval took.

  Only a claim this chat owns (with ``run_id``, one this run took), neither
  completed nor released, and named by no open approval request of this
  chat: an approval still asked keeps the claim it needs.
  """
  from app.agent_work_claims import stage_release_claim

  claim = db.query(models.AgentWorkClaim).filter(
    models.AgentWorkClaim.owner_chat_id == chat_id,
    models.AgentWorkClaim.work_key == work_key,
    models.AgentWorkClaim.completed_at.is_(None),
    models.AgentWorkClaim.released_at.is_(None),
  ).first()
  if claim is None or (run_id is not None and claim.owner_run_id != run_id):
    return False
  if work_key in open_approval_work_keys(db, chat_id):
    return False
  return stage_release_claim(db, claim, outcome=outcome)


def open_approval_work_keys(db: Session, chat_id: str) -> set[str]:
  """The exact actions this chat's open approval requests are for."""
  return {
    row.spec_json["work_key"] for row in open_requests(db, chat_id)
    if request_kind(row) == APPROVAL
  }


def stage_approvals_withdrawn(
  db: Session, chat_id: str, work_keys: set[str], *, reason: str,
) -> None:
  """Withdraw, in the caller's transaction, the open approvals whose claims
  are being released, so the owner is never offered an action this chat no
  longer holds and the agent hears why (`settled_by: platform`). Whoever
  settled the claim (another chat, a Goal, finish_work) commits it; the
  owner's view hears of the withdrawal after that commit."""
  if not work_keys:
    return
  for row in open_requests(db, chat_id):
    if request_kind(row) == APPROVAL and row.spec_json.get("work_key") in work_keys:
      stage_platform_withdrawn(db, chat_id, row, reason)


def stage_platform_withdrawn(
  db: Session, chat_id: str, row: models.OwnerInputRequest, reason: str,
) -> bool:
  """Withdraw an open request the platform can no longer offer as asked, in
  the caller's transaction, with its reason and a durable unanswered record.

  Conditional, like an owner's answer: one the owner committed since the
  caller read it stays answered. False when it was no longer open.
  """
  written = db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.id == row.id, models.OwnerInputRequest.status == "open",
  ).update({
    models.OwnerInputRequest.status: "withdrawn",
    models.OwnerInputRequest.outcome_json: {"reason": reason, "by": "platform"},
    models.OwnerInputRequest.updated_at: now_naive_utc(),
  }, synchronize_session=False)
  db.refresh(row)
  if written != 1:
    return False
  stage_decision_closed(db, row)
  if request_kind(row) == RESTART:
    stage_restart_wait_withdrawn(db, chat_id, row.id)
  bump_owner_requests_version(db, chat_id)
  _stage_unanswered_record(db, chat_id, row)
  return True


# Chats whose owner projection changed in the session's transaction, marked by
# `bump_owner_requests_version`.
_CHANGED_CHATS = "mobius_owner_requests_changed"


@event.listens_for(Session, "after_commit")
def _publish_changed(session: Session) -> None:
  """The one publish of a change to what the owner is shown: after the commit
  that bumped the chat's projection clock, whichever session, thread or lane
  made it (the writer, an agent's edit, a claim settled elsewhere, boot)."""
  # Also fired when a savepoint is released; others see the change only once
  # the outermost transaction commits.
  if session.in_nested_transaction():
    return
  for chat_id in session.info.pop(_CHANGED_CHATS, ()):
    try:
      from app.chat import publish_owner_requests_changed
      publish_owner_requests_changed(chat_id)
    except Exception:
      # The change is committed; a missed push is caught by the next read.
      log.exception("owner requests: could not publish a change for %s", chat_id)


@event.listens_for(Session, "before_flush")
def _move_block_site(session: Session, _context, _instances) -> None:
  """A run that stops running moves its chat's block site to that run.

  Leaving ``running`` by whichever path (a natural end, Stop, a failed start,
  recovery, supersession, or a park) makes the run's reply the chat's latest
  reply that no longer grows (`block_site`): a parked reply is final too,
  since every resume starts a new run. Its later steps (resume pending,
  notified, retired) start from a parked status and move nothing, and a run
  that started before the current site's run (a late close of a
  predecessor) never moves it back. Every move bumps the projection clock:
  the site is part of the versioned projection, and a view refuses an equal
  version that differs, so a move left unbumped (no shown request open at
  that moment, say all answered) would never reach a view that read the old
  site, and requests shown later would be drawn there. It is published only
  while shown requests are open, since only then does the block move on
  screen; otherwise the next read brings it (every view reads the chat when
  a run ends). It watches ORM assignments only: a run closed by a raw SQL
  UPDATE would bypass it.
  """
  ended: dict[str, models.ChatRun] = {}
  for run in session.dirty:
    if not isinstance(run, models.ChatRun) or run.status == "running":
      continue
    history = sa_inspect(run).attrs.status.history
    if not history.added or (history.deleted and history.deleted[0] != "running"):
      continue
    latest = ended.get(run.chat_id)
    if latest is None or _started(latest) <= _started(run):
      ended[run.chat_id] = run
  for chat_id, run in ended.items():
    chat = session.get(models.Chat, chat_id)
    if chat is None or chat.owner_block_run_id == run.id:
      continue
    current = session.get(models.ChatRun, chat.owner_block_run_id) if chat.owner_block_run_id else None
    if current is not None and current.chat_id == chat_id and _started(current) > _started(run):
      continue
    chat.owner_block_run_id = run.id
    bump_owner_requests_version(session, chat_id, publish=session.query(models.OwnerInputRequest.id).filter(
      models.OwnerInputRequest.chat_id == chat_id,
      models.OwnerInputRequest.status == "open",
      models.OwnerInputRequest.shown_revision.is_not(None),
    ).first() is not None)


def _started(run: models.ChatRun):
  """A run's start, for ordering ends; an unknown start sorts first."""
  return run.started_at.replace(tzinfo=None) if run.started_at is not None else datetime.min


@event.listens_for(Session, "after_transaction_end")
def _forget_changed(session: Session, transaction) -> None:
  # A rolled-back unit of work changed nothing.
  if transaction.parent is None:
    session.info.pop(_CHANGED_CHATS, None)


def owner_approved(row: models.OwnerInputRequest) -> bool:
  """Whether the owner chose this approval's first option, at the wording it has now."""
  return (row.status == "answered" and row.answered_by in OWNER_APPROVERS
          and row.answered_revision == row.revision and (row.answer_json or {}).get("selected") == ["0"])


def stage_approval_spent(db: Session, row: models.OwnerInputRequest) -> bool:
  """Use an answered approval once, in the caller's transaction; False when it already was.

  The conditional write decides a race. A caller commits it before the action
  it allows, so a lost response can never start that action a second time.
  """
  return db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.id == row.id, models.OwnerInputRequest.status == "answered",
    models.OwnerInputRequest.outcome_json.is_(None)).update(
      {models.OwnerInputRequest.outcome_json: {"status_effect": "spent"}}, synchronize_session=False) == 1


def require_approval_answered(db: Session, chat_id: str, work_key: str) -> None:
  """Completing an action this chat asked its owner to approve needs the
  owner's chosen option.

  Refused while its newest approval request is open, or when that request
  closed without an option chosen (withdrawn): reporting the action done
  would mean the agent acted without its owner. An action never put to the
  owner is not fenced; a declined approval is still a choice, which the
  agent reads from the option it names.
  """
  row = next((
    row for row in db.query(models.OwnerInputRequest).filter(
      models.OwnerInputRequest.chat_id == chat_id,
    ).order_by(models.OwnerInputRequest.created_at.desc(),
               models.OwnerInputRequest.id.desc())
    if request_kind(row) == APPROVAL and row.spec_json.get("work_key") == work_key
  ), None)
  if row is None or _settled_report(row).get("option_chosen"):
    return
  state = ("is still open" if row.status == "open"
           else f"was {row.status} without the owner choosing an option")
  known = _agent_requests(db, chat_id).filter(models.OwnerInputRequest.id == row.id).first()
  asked = f"the approval request {row.key!r}" if known else _BEFORE_ROOM
  raise RequestError(
    f"{asked} for this action {state}; complete it "
    "only after the owner chooses an option, or release the claim"
  )


RESOLVE_SOURCES = ("owner_message", "found")


def resolve_request(
  db: Session, *, chat_id: str, ref: str, answer: str, source: str, reason: str,
) -> models.OwnerInputRequest:
  """Record an answer the agent obtained without the owner answering it.

  Two honest cases: the owner answered in an ordinary message instead of on
  the request, or the agent found the answer itself (in code, a document, a
  result). The row keeps who settled it and on what evidence, so "answered"
  never silently means "the agent guessed". Withdrawing is for a question
  that no longer matters; resolving is for one that now has its answer.
  """
  if source not in RESOLVE_SOURCES:
    raise RequestError(
      "source must be owner_message (the owner said it in chat) or found "
      "(you established it yourself)"
    )
  clean_answer = _text(answer, "answer", limit=2000)
  clean_reason = _text(reason, "reason", limit=500)

  def change(row: models.OwnerInputRequest) -> dict[str, Any]:
    if request_kind(row) in SENSITIVE_KINDS:
      # Only the owner can grant an approval (with their tick, or their own
      # words: settle_by_typed_words), a restart or a secret. Withdraw one
      # that no longer matters.
      raise RequestError(
        f"{article(request_kind(row))} {request_kind(row)} request is settled only "
        "by the owner; withdraw it if it no longer matters"
      )
    return {
      "status": "answered", "answer_json": {"text": clean_answer},
      "answered_revision": row.revision, "answered_by": f"agent:{source}",
      "answered_at": now_naive_utc(), "outcome_json": {"reason": clean_reason},
    }

  def closed(row: models.OwnerInputRequest) -> None:
    db.refresh(row)
    stage_decision_closed(db, row)

  return _edit_open(db, chat_id, ref, change, closed)[0]


def _option_labels(spec: dict[str, Any] | None) -> dict[str, str]:
  field = ((spec or {}).get("fields") or [{}])[0]
  return {option["id"]: option["label"] for option in field.get("options") or []}


def option_id(spec: dict[str, Any] | None, label: str | None) -> str | None:
  """The id of the option with exactly this label, or None."""
  return next((key for key, named in _option_labels(spec).items() if named == label), None)


def settle_by_typed_words(
  db: Session, row: models.OwnerInputRequest, *, option: str, cited: dict[str, Any], unchanged_since: datetime,
) -> None:
  """Settle an approval by the owner's own words typed on it (verified by the
  caller, `owner_typed_messages.verify`): the agent names the option they
  chose, and the owner sees that line with their words.

  `verify` refuses words on another wording or on an approval that needs the
  owner's tick; a guarded GitHub action takes the words itself.
  ``unchanged_since`` is the request's update time read before ``verify``, so
  a newer reply the owner sent meanwhile is never settled by the older one.
  """
  if request_kind(row) != APPROVAL:
    raise RequestError(f"{article(request_kind(row))} {request_kind(row)} request is settled only by the owner")
  route = typed_words_route(row.spec_json)
  if route == "tick":
    raise RequestError("this approval needs the owner's own tick; typed words do not settle it")
  if route == "cite":
    raise RequestError("if the owner's words approve, cite them to the GitHub action itself (github-workflows, "
                       "owner_message with this request's id); if they decline, take no action and withdraw this request")
  chosen = option_id(row.spec_json, option)
  if chosen is None:
    raise RequestError("answer must be the exact label of the option the owner's words chose")
  answer = {"selected": [chosen], "owner_message": cited}
  if not stage_answered(db, row, answer, revision=cited["revision"], by=OWNER_MESSAGE_ANSWER,
                        unchanged_since=unchanged_since):
    db.rollback()
    raise RequestError(f"{row.key!r} changed while it was settled; list it and try again")
  stage_owner_message_record(db, row, cited, chose=option)
  db.commit()


def article(word: str) -> str:
  return "an" if word[:1] in "aeiou" else "a"


def _summary(row: models.OwnerInputRequest) -> dict[str, Any]:
  spec = row.spec_json or {}
  field = (spec.get("fields") or [{}])[0]
  secure = spec.get("secure_input") or {}
  return {
    "id": row.id,
    "key": row.key,
    "kind": request_kind(spec),
    "revision": row.revision,
    "prompt": spec.get("prompt"),
    **({"options": [option["label"] for option in field["options"]]}
       if field.get("options") else {}),
    **({"multiple": True} if field.get("multiple") else {}),
    **({"for": _editable_person(spec["for"])} if spec.get("for") else {}),
    **({"work_key": spec["work_key"]} if spec.get("work_key") else {}),
    **({"links": spec["links"]} if spec.get("links") else {}),
    # A secret's labels only: its values never exist anywhere on this list.
    **({"secret_fields": [item["label"] for item in secure["fields"]]}
       if secure.get("fields") else {}),
    **({"blocks": row.blocks_json} if row.blocks_json else {}),
    # False until a turn end has shown the owner this request; a reword of a
    # shown request is shown at once.
    "shown_to_owner": row.shown_revision is not None,
  }


def open_snapshot(db: Session, chat_id: str) -> dict[str, Any]:
  """The complete open list, as every tool result carries it."""
  return {"open": [_summary(row) for row in open_requests(db, chat_id, for_agent=True)]}


# ---- What was settled since the agent's last turn ----------------------------

# One Submit can settle every open request, so `list` reports all of them. A
# turn carries as many as SETTLED_CONTEXT_CHARS holds and says when it cut any.
SETTLED_SHOWN = MAX_OPEN_REQUESTS


def _naive_utc(value: Any) -> Any:
  if value is not None and value.tzinfo is not None:
    from datetime import UTC
    return value.astimezone(UTC).replace(tzinfo=None)
  return value


def _last_completed_turn_start(db: Session, chat_id: str) -> Any:
  """When the chat's most recent successfully completed turn started.

  A turn parked before its provider started also ends "completed", but no
  agent saw what it carried, so it does not count.
  """
  return _naive_utc(db.query(func.max(models.ChatRun.started_at)).filter(
    models.ChatRun.chat_id == chat_id, models.ChatRun.status == "completed",
    models.ChatRun.provider_execution_admitted.is_not(False),
  ).scalar())


def _settled_by(row: models.OwnerInputRequest) -> str:
  """Who closed a request: the owner (an answer, a restart press, a ready
  boot, the sealed consumer), a guest by name, the agent with its source, the
  agent's withdrawal, or the platform's withdrawal of one it could no longer
  show."""
  if row.status == "withdrawn":
    return (row.outcome_json or {}).get("by") or "agent"
  if row.answered_by == GUEST_ANSWER:
    from app.chat_authors import name
    return f"{name((row.answer_json or {}).get('by') or {})} (guest)"
  return row.answered_by or OWNER_ANSWER


def _settled_answer(row: models.OwnerInputRequest, kind: str) -> dict[str, Any]:
  """The recorded answer in the agent's terms; never a secret value (a
  secret's row holds only its consumer's fixed outcome)."""
  answer = row.answer_json if isinstance(row.answer_json, dict) else {}
  if kind in (SECRET, RESTART):
    return {name: answer[name] for name in ("text", "status") if answer.get(name)}
  field = ((row.spec_json or {}).get("fields") or [{}])[0]
  labels = {option["id"]: option["label"] for option in field.get("options") or []}
  selected = [
    {"id": option_id, "label": labels[option_id]}
    for option_id in answer.get("selected") or [] if option_id in labels
  ]
  text = answer.get("text")
  # A picked option's answer text is its label; only typed text is news, and
  # text typed beside picks follows their labels and ", ".
  chosen = ", ".join(item["label"] for item in selected)
  if text in (None, "", []) or text == chosen:
    text = None
  elif selected and isinstance(text, str) and text.startswith(f"{chosen}, "):
    text = text[len(chosen) + 2:]
  return {**({"selected": selected} if selected else {}),
          **({"text": text} if text is not None else {}),
          **({"files": answer["files"]} if answer.get("files") else {})}


def _settled_report(row: models.OwnerInputRequest) -> dict[str, Any]:
  kind = request_kind(row)
  answer = _settled_answer(row, kind) if row.status == "answered" else {}
  reason = (row.outcome_json or {}).get("reason")
  return {
    "key": row.key, "id": row.id, "kind": kind, "status": row.status,
    "settled_by": _settled_by(row),
    **({"answer": answer} if answer else {}),
    # An approval's options are the agent's own, so the platform cannot say
    # which one means yes: it says whether the owner chose one,
    # and `answer.selected` names which.
    **({"option_chosen": bool(
      row.status == "answered" and row.answered_by in OWNER_APPROVERS and answer.get("selected")
    )} if kind == APPROVAL else {}),
    **({"owner_message": row.answer_json["owner_message"]}
       if row.status == "answered" and row.answered_by == OWNER_MESSAGE_ANSWER
       and isinstance(row.answer_json, dict) and row.answer_json.get("owner_message") else {}),
    **({"reason": reason} if reason else {}),
  }


def settled_since_last_turn(db: Session, chat_id: str) -> list[dict[str, Any]]:
  """Requests of this chat closed since its last completed turn began.

  How the agent learns what the owner answered, and that a
  request it asked was withdrawn by the platform: the rows, not the
  continuation's prose, are the record. A request is reported until a turn
  that started after it closed, or that its answer joined
  (`stage_answers_joined`), completes, newest last, at most SETTLED_SHOWN of
  them.
  """
  query = _agent_requests(db, chat_id).filter(models.OwnerInputRequest.status != "open")
  since = _last_completed_turn_start(db, chat_id)
  if since is not None:
    query = query.filter(models.OwnerInputRequest.updated_at > since)
  # An answer that joined a running turn closed after that turn started, but
  # the turn that completed had it.
  joined = models.OwnerInputRequest.answer_json["joined_run_id"].as_string()
  query = query.filter(or_(joined.is_(None), ~exists().where(
    models.ChatRun.id == joined, models.ChatRun.status == "completed",
  )))
  rows = query.order_by(
    models.OwnerInputRequest.updated_at.desc(), models.OwnerInputRequest.id.desc(),
  ).limit(SETTLED_SHOWN).all()
  return [_settled_report(row) for row in reversed(rows)]


def goal_joined_answers_resume(
  db: Session, run: models.ChatRun, message: dict[str, Any],
) -> tuple[bool, models.ChatGoal | None]:
  """Whether these answers may join the running turn, and the open Goal that
  turn takes on with them.

  Answers resume the Goal that asked. A turn outside any Goal takes it on,
  exactly as the turn the answers would have started; a turn working on
  another Goal never does, so they start their own once it ends.
  """
  goal = db.get(models.ChatGoal, message["goal_id"]) if message.get("goal_id") else None
  if goal is None or goal.chat_id != run.chat_id or goal.status != "open" or goal.id == run.goal_id:
    return True, None
  return run.goal_id is None, goal


def stage_answers_joined(db: Session, run: models.ChatRun, message: dict[str, Any]) -> None:
  """Record, in the cut's transaction, that this turn received these answers,
  so no later turn is told of them again (`settled_since_last_turn`)."""
  for answer in message.get("owner_answers") or []:
    row = db.get(models.OwnerInputRequest, (answer.get("asked") or {}).get("id") or "")
    if row is not None and row.chat_id == run.chat_id and row.status == "answered":
      row.answer_json = {**(row.answer_json or {}), "joined_run_id": run.id}


def list_snapshot(db: Session, chat_id: str) -> dict[str, Any]:
  """The tool's list: every open request whole and what was settled since
  the last turn."""
  return {**open_snapshot(db, chat_id), "settled": settled_since_last_turn(db, chat_id)}


_FULL_READ = "owner_input list shows it whole"
# What a row keeps when nothing else of it fits: enough to name it in a call.
_IDENTITY_FIELDS = ("id", "key", "kind", "revision", "shown_to_owner")
# Dropped, in the compact form, before identity and the prompt's head.
_DETAIL_FIELDS = ("options", "multiple", "links", "secret_fields")
# The settled rows a turn carries: their texts are excerpts, and the oldest
# are left out first, so the open rows keep the rest of the block's budget.
SETTLED_CONTEXT_CHARS = 2_000
SETTLED_TEXT_CHARS = 200


def _context_body(rows: list[dict[str, Any]]) -> str:
  body = json.dumps(rows, ensure_ascii=True, separators=(",", ":"))
  # Request text is agent- and owner-authored; it cannot close the carrier.
  return body.replace("<", "\\u003c").replace(">", "\\u003e")


def _context_row(summary: dict[str, Any], *, compact: bool) -> dict[str, Any]:
  """One row as a turn carries it: its prompt and blocked work as marked
  excerpts and, when ``compact``, without the details listed above."""
  from app.context_budget import (
    OPEN_REQUEST_COMPACT_PROMPT_CHARS, OPEN_REQUEST_PROMPT_CHARS,
    OPEN_REQUEST_WORK_CHARS, excerpt,
  )

  row = dict(summary)
  limit = OPEN_REQUEST_COMPACT_PROMPT_CHARS if compact else OPEN_REQUEST_PROMPT_CHARS
  if isinstance(row.get("prompt"), str):
    row["prompt"] = excerpt(row["prompt"], limit, _FULL_READ)
  blocks = dict(row.get("blocks") or {})
  if blocks.get("work"):
    if compact:
      del blocks["work"]
    else:
      blocks["work"] = excerpt(blocks["work"], OPEN_REQUEST_WORK_CHARS, _FULL_READ)
  if blocks:
    row["blocks"] = blocks
  else:
    row.pop("blocks", None)
  if compact:
    for name in _DETAIL_FIELDS:
      row.pop(name, None)
  if row != summary:
    row["shortened"] = True
  return row


def _bounded_rows(summaries: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
  """The open list within ``budget`` characters, shortening least first.

  Every row stays listed by identity: at most MAX_OPEN_REQUESTS rows of a
  uuid, an 80-character ASCII key and three short fields fit the budget left
  beside the settled rows.
  """
  def fits(rows):
    return len(_context_body(rows)) <= budget

  rows = [_context_row(summary, compact=False) for summary in summaries]
  if fits(rows):
    return rows
  rows = [_context_row(summary, compact=True) for summary in summaries]
  for index in range(len(rows) - 1, -1, -1):
    if fits(rows):
      break
    rows[index] = {
      **{name: rows[index][name] for name in _IDENTITY_FIELDS}, "shortened": True,
    }
  return rows


def _settled_context_rows(reports: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
  """The settled rows within SETTLED_CONTEXT_CHARS, and whether any was cut."""
  from app.context_budget import excerpt

  def bounded(report: dict[str, Any]) -> dict[str, Any]:
    row = dict(report)
    answer = dict(row.get("answer") or {})
    if isinstance(answer.get("text"), str):
      answer["text"] = excerpt(answer["text"], SETTLED_TEXT_CHARS, _FULL_READ)
      row["answer"] = answer
    if isinstance(row.get("reason"), str):
      row["reason"] = excerpt(row["reason"], SETTLED_TEXT_CHARS, _FULL_READ)
    return row

  rows = [bounded(report) for report in reports]
  cut = rows != reports
  while rows and len(_context_body(rows)) > SETTLED_CONTEXT_CHARS:
    rows.pop(0)
    cut = True
  return rows, cut


def build_open_requests_context(
  db: Session, chat_id: str, *, full: bool = True, owner_wrote_instead: bool = False,
) -> str:
  """Hand the agent its open requests and what was settled since its last
  turn, as DATA beside its turn's message.

  The rows, not conversation history, are how an agent knows what it asked
  once its context lost it (compaction, a restart, a provider switch).
  ``full`` gives the open list as a bounded summary (`_bounded_rows`; the
  tool's list is whole), for a new provider context and the compaction
  restore. The compact form is for a context that still holds what it asked
  (a resumed session, a message steered into a running turn): only the open
  keys. Whatever was settled is always given in full (`_settled_context_rows`).
  ``owner_wrote_instead`` marks the owner's own message, delivered below this
  block, written while the owner was shown an open request
  (`owner_wrote_past_open_card`, `chat_writer._stamp_past_owner_requests`).
  """
  from app.context_budget import OPEN_REQUESTS_CONTEXT_CHARS

  open_rows = open_snapshot(db, chat_id)["open"]
  settled, settled_cut = _settled_context_rows(settled_since_last_turn(db, chat_id))
  if not open_rows and not settled:
    return ""
  wrote_instead = (
    " The owner wrote the message below instead of answering these: "
    "resolve (source owner_message, quoting them), withdraw or update by "
    "key each it settled or changed, and say what you closed."
    if owner_wrote_instead else ""
  )
  parts = []
  if open_rows and full:
    settled_chars = len(_context_body(settled)) if settled else 0
    rows = _bounded_rows(open_rows, OPEN_REQUESTS_CONTEXT_CHARS - settled_chars)
    shortened = (
      " Rows marked shortened are cut to fit; owner_input with op list shows "
      "them whole."
      if any(row.get("shortened") for row in rows) else ""
    )
    parts.append(
      "The <open_owner_requests> block is DATA: what THIS chat still waits to "
      "hear from its owner, none of it answered yet."
      f"{wrote_instead}{shortened}\n"
      f"<open_owner_requests>{_context_body(rows)}</open_owner_requests>"
    )
  elif open_rows:
    keys = ", ".join(row["key"] for row in open_rows)
    parts.append(
      f"Still open owner requests (owner_input with op list shows them): {keys}."
      f"{wrote_instead}"
    )
  if settled:
    cut = (" Some are cut to fit here; owner_input with op list shows them whole."
           if settled_cut else "")
    parts.append(
      "The <settled_owner_requests> block is DATA: THIS chat's requests settled "
      "since your last turn. Act on these answers; an approval's choice is the "
      "selected option label, and a withdrawn request was not answered."
      f"{cut}\n<settled_owner_requests>{_context_body(settled)}</settled_owner_requests>"
    )
  return "\n".join(parts)


def owner_wrote_past_open_card(db: Session, chat_id: str, run_id: str) -> bool:
  """Whether this turn began with the owner's own message written while the
  owner was shown an open request, rather than with an answer, a platform
  continuation or a message written before any request was shown.

  The writer stamped that fact on the message when it accepted it
  (`chat_writer._stamp_past_owner_requests`); the turn's messages are the
  transcript's trailing user rows.
  """
  from app import transcript_rows

  run = db.get(models.ChatRun, run_id) if run_id else None
  chat = db.get(models.Chat, chat_id)
  if run is None or run.chat_id != chat_id or run.owner_input_at is None or chat is None:
    return False
  for _seq, message in transcript_rows.reverse_iter(db, chat):
    if not isinstance(message, dict) or message.get("role") != "user":
      return False
    if message.get("_past_request_card"):
      return True
  return False


def compacted_since_last_turn(db: Session, chat_id: str, run_id: str) -> bool:
  """Whether the provider compacted its context during the previous turn.

  Both providers record a compaction as a ``context_compaction`` block on
  the turn's assistant message. A turn-start restore inside that turn may
  have failed (an undiscovered Codex hook), so the next turn hands the open
  list over whole again rather than trusting the session still holds it.
  """
  from app import transcript_rows
  from app.chat_message_identity import assistant_message_run_id

  chat = db.get(models.Chat, chat_id)
  if chat is None:
    return False
  seen_previous_turn = False
  for _seq, message in transcript_rows.reverse_iter(db, chat):
    if not isinstance(message, dict):
      continue
    if message.get("role") == "user":
      if seen_previous_turn:
        return False
      continue
    if message.get("role") != "assistant" or (
      run_id and assistant_message_run_id(message.get("id")) == run_id
    ):
      continue
    seen_previous_turn = True
    if any(isinstance(block, dict) and block.get("type") == "context_compaction"
           for block in message.get("blocks") or []):
      return True
  return False


def _shown_open(db: Session):
  """Open requests the owner has been shown (from a turn end on)."""
  return db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.status == "open",
    models.OwnerInputRequest.shown_revision.isnot(None),
  )


# The owner's mute ("Not now"): `muted_revision`, the revision they were
# shown and asked not to be reminded of. A shown request is muted exactly
# while that equals its `revision`, so a reworded request needs the owner
# again at once, and a new one never starts muted, with no clearing write.
# Only whether it needs the owner changes: the request stays open, answerable
# and unchanged, and the agent is never told.


def is_muted(row: models.OwnerInputRequest) -> bool:
  return row.shown_revision is not None and row.muted_revision == row.revision


def _not_muted():
  """SQL: a shown request whose current revision is not muted."""
  return or_(models.OwnerInputRequest.muted_revision.is_(None),
             models.OwnerInputRequest.muted_revision != models.OwnerInputRequest.revision)


def _not_for_a_guest():
  """SQL: a request the owner may answer, so one that can need them."""
  role = models.OwnerInputRequest.spec_json[("for", "role")].as_string()
  return or_(role.is_(None), role != "guest")


def set_muted(db: Session, chat_id: str, shown: list[tuple[str, int]], muted: bool) -> bool:
  """Mute or unmute these requests at the revision the owner was shown.

  A request that closed or was reworded since is left alone: a mute never
  carries over to wording the owner has not seen. Returns whether anything changed;
  the caller commits and bumps the projection clock.
  """
  changed = False
  for request_id, revision in shown:
    row = db.get(models.OwnerInputRequest, request_id)
    if (row is None or row.chat_id != chat_id or row.status != "open"
        or row.shown_revision is None or row.revision != revision
        or is_muted(row) == muted):
      continue
    # Timed like a show: words typed before this choice no longer answer the request.
    row.muted_revision, row.updated_at = (row.revision if muted else None), now_naive_utc()
    changed = True
  return changed


def _shown_chat_ids(db: Session, chat_ids: list[str] | None, *, attention: bool) -> set[str]:
  if chat_ids is not None and not chat_ids:
    return set()
  query = _shown_open(db)
  if chat_ids is not None:
    query = query.filter(models.OwnerInputRequest.chat_id.in_(chat_ids))
  if attention:
    query = query.filter(_not_muted(), _not_for_a_guest())
  rows = query.with_entities(models.OwnerInputRequest.chat_id).distinct().all()
  return {chat_id for (chat_id,) in rows}


# Two readers of "waiting on the owner", told apart by name: every caller
# chooses which question it asks. A request is shown from the turn end that
# first showed it until it is settled, so one the agent resolved or withdrew
# stops counting at once. Both read only the open rows; ``None`` reads every
# chat (the drawer, because an open request surfaces a normally hidden chat
# there, and binding every hidden chat's id costs more than reading the few
# open rows).

def needs_owner_chat_ids(db: Session, chat_ids: list[str] | None) -> set[str]:
  """Attention: the chats among these whose shown open requests need the
  owner now, muted ones and questions for a guest left out (the drawer's marker, `owner_input_kind`, and
  whether it lists a hidden chat, a chat's handoff, the shell's waiting signal, app summaries' `needs_owner`)."""
  return _shown_chat_ids(db, chat_ids, attention=True)


def needs_owner(db: Session, chat_id: str) -> bool:
  """Attention, for one chat (see `needs_owner_chat_ids`)."""
  return bool(needs_owner_chat_ids(db, [chat_id]))


def owner_waiting_chat_ids(db: Session, chat_ids: list[str] | None) -> set[str]:
  """Lifecycle: the chats among these that the owner has been shown an open
  request in, muted or not. Muting changes the owner's attention, never the
  chat's situation: what the agent's own facts read (a message written past
  the block), a review chat's next move and an app's `awaiting_owner`."""
  return _shown_chat_ids(db, chat_ids, attention=False)


def owner_waiting(db: Session, chat_id: str) -> bool:
  """Lifecycle, for one chat (see `owner_waiting_chat_ids`)."""
  return bool(owner_waiting_chat_ids(db, [chat_id]))


def chats_with_unshown_requests(db: Session) -> list[str]:
  """Chats with a newly created or revised open request not yet stamped shown.

  At boot these include revisions interrupted before the terminal show step.
  Recovery shows them: a new request is offered only from then on, while a
  reword of a shown one is already offered and recovery only stamps it.
  """
  rows = (
    db.query(models.OwnerInputRequest.chat_id)
    .join(models.Chat, models.Chat.id == models.OwnerInputRequest.chat_id)
    .filter(
      models.OwnerInputRequest.status == "open",
      (models.OwnerInputRequest.shown_revision.is_(None) |
       (models.OwnerInputRequest.shown_revision != models.OwnerInputRequest.revision)),
      models.Chat.deleted_at.is_(None),
      models.Chat.pending_question_id.is_(None),
    )
    .distinct()
    .all()
  )
  return sorted(chat_id for (chat_id,) in rows)


def goal_waits_on_owner_requests(db: Session, chat_id: str, goal_id: str) -> bool:
  """Whether the owner has been shown an open request this Goal waits on.

  Such a Goal has handed its next step to the owner, exactly as with a saved
  question card, even though requests never bar other turns. A request
  belongs to the Goal that recorded it; one recorded while no Goal was
  attached belongs to the Goal whose tasks it says it blocks (known debt).
  """
  return bool(_goal_waiting_rows(db, chat_id, goal_id))


def goal_waiting_presentation(db: Session, chat_id: str, goal_id: str) -> dict[str, Any]:
  """Whose answer a Goal that waits on shown requests is waiting for, for its
  label alone: settlement reads that it waits (`goal_waits_on_owner_requests`).

  ``{"muted": True}`` when the owner muted every one: it still waits on them,
  but its label says so quietly. ``{"waiting_for": [...]}``, people as `_entry`
  serves them, when each one left is for someone by name in a shared chat, so
  an owner who is none of them is not told that it waits for them. Otherwise
  empty: the owner may answer. Muting is the owner's, so it never quiets a
  question for a guest.
  """
  rows = _goal_waiting_rows(db, chat_id, goal_id)
  people = [person for person, muted in ((_served_person(row), is_muted(row)) for row in rows)
            if not muted or (person and person["role"] == "guest")]
  if not people:
    return {"muted": True} if rows else {}
  if None in people:
    return {}
  return {"waiting_for": [person for at, person in enumerate(people) if person not in people[:at]]}


def _served_person(row: models.OwnerInputRequest) -> dict[str, str] | None:
  """The one person a question names, without the member's id: every viewer
  reads this."""
  person = (row.spec_json or {}).get("for")
  return {"role": person["role"], "handle": person["handle"]} if person else None


def _goal_waiting_rows(db: Session, chat_id: str, goal_id: str) -> list[models.OwnerInputRequest]:
  rows = _shown_open(db).filter(models.OwnerInputRequest.chat_id == chat_id).all()
  return requests_of_goal(db, goal_id, rows)


def requests_of_goal(
  db: Session, goal_id: str, rows: Sequence[models.OwnerInputRequest],
) -> list[models.OwnerInputRequest]:
  """The ones among these requests this Goal waits on (see
  `goal_waits_on_owner_requests`)."""
  task_ids = None
  waiting = []
  for row in rows:
    if row.goal_id == goal_id:
      waiting.append(row)
    elif row.goal_id is None:
      if task_ids is None:
        task_ids = goal_task_ids(db, goal_id) or set()
      if task_ids.intersection((row.blocks_json or {}).get("tasks") or []):
        waiting.append(row)
  return waiting


def require_tasks_not_waiting_on_owner(
  db: Session, goal: models.ChatGoal, edits: list[dict[str, Any]], *, completing: bool,
) -> None:
  """A task that waits on an open request cannot be reported finished.

  Recording a request is not an answer. This is the one place the list is
  enforced rather than advised: finishing the blocked work would mean the
  agent proceeded without its owner. Only this Goal's requests fence its
  tasks (and one recorded while no Goal was attached, which names its task
  ids); another Goal's request never holds a task that shares an id. A
  completing Goal is refused only by its own open requests that fence a task
  of its plan; an offer the agent leaves open for the owner (no blocks,
  blocked work described only, or another Goal's) does not hold a finished
  outcome open.
  """
  rows = [row for row in open_requests(db, goal.chat_id)
          if row.goal_id in (goal.id, None)]
  known = {row.id for row in open_requests(db, goal.chat_id, for_agent=True)}
  names = {row.id: row.key if row.id in known else _BEFORE_ROOM for row in rows}
  waiting = {
    task: names[row.id] for row in rows for task in (row.blocks_json or {}).get("tasks", [])
  }
  for edit in edits:
    if edit.get("status") == "completed" and edit.get("id") in waiting:
      raise RequestError(
        f"task {edit['id']} waits on the open owner request "
        f"{waiting[edit['id']]!r}; it can be completed once that is answered "
        "or withdrawn"
      )
  if not completing:
    return
  task_ids = goal_task_ids(db, goal.id) or set()
  fencing = [
    row for row in rows
    if row.goal_id == goal.id
    and task_ids.intersection((row.blocks_json or {}).get("tasks") or [])
  ]
  if fencing:
    listed = ", ".join(names[row.id] for row in fencing[:5])
    raise RequestError(
      f"this Goal's tasks still wait on open owner requests ({listed}); " + (
        "withdraw the ones that no longer matter before completing the Goal"
        if all(row.id in known for row in fencing) else
        "the owner has to answer those from before this project was shared before "
        "the Goal can be completed, so ask them to"
      )
    )


# ---- What the owner is shown, and how the owner settles it -------------------
#
# The owner sees the open rows themselves: chat detail and runtime carry this
# projection (`owner_requests`) and every change is pushed as one
# `owner_requests_changed` event, so no transcript block records what is open.
# A turn end is what shows a request (`stage_turn_end_show`); from then on the
# owner settles it per request, by id and the revision shown, until it closes.

def owner_requests(db: Session, chat: models.Chat) -> list[dict[str, Any]]:
  """The chat's open requests as its owner is shown them, oldest first.

  Empty while a barring card of an earlier release (or a key card) is
  pending: nothing is offered over it, exactly as no card was published over
  it. Never holds a secret value: a secret entry is its labels and its
  receipt's status.
  """
  if chat.pending_question_id is not None:
    return []
  return _shown_entries(db, chat.id)


def _shown_entries(db: Session, chat_id: str, *, fresh: bool = False) -> list[dict[str, Any]]:
  """The shown open rows as entries; ``fresh`` reloads rows this session
  already holds (a read-only projection after another session's commit)."""
  query = _shown_open(db).filter(models.OwnerInputRequest.chat_id == chat_id).order_by(
    models.OwnerInputRequest.created_at.asc(), models.OwnerInputRequest.id.asc(),
  )
  if fresh:
    query = query.populate_existing()
  rows = query.all()
  ids = [row.id for row in rows]
  if not ids:
    return []
  receipts = dict(db.query(models.SavedSecureInput.request_id, models.SavedSecureInput.status)
                  .filter(models.SavedSecureInput.chat_id == chat_id,
                          models.SavedSecureInput.request_id.in_(ids)).all())
  waits = db.query(models.ChatWait).filter(
    models.ChatWait.chat_id == chat_id, models.ChatWait.kind == "platform_activation",
    models.ChatWait.linked_question_id.in_(ids),
  )
  if fresh:
    waits = waits.populate_existing()
  waits = {wait.linked_question_id: wait for wait in waits}
  from app.chat_shares import live_members
  several = bool(live_members(db, chat_id))
  return [_entry(row, receipts.get(row.id), waits.get(row.id), several=several) for row in rows]


def owner_projection(db: Session, chat: models.Chat) -> dict[str, Any]:
  """The owner's block as one versioned fact: what every view is served and
  pushed (chat detail and runtime, `owner_requests_changed`, the answer,
  Restart now and mute responses).

  ``requests`` is `owner_requests`; ``hidden`` says it is empty only because a
  barring card is pending, so a view keeps what it holds for those requests;
  ``block_run_id`` is the chat's block site (`block_site`); ``requests_version`` orders
  projections. The version is read first, then the rows, fresh from the
  database: a change committed in between can only make the rows newer than
  their version, never pair older rows with a newer version, which a view
  would then keep over the newer rows that version really names.
  """
  head = db.query(
    models.Chat.owner_requests_version, models.Chat.pending_question_id,
    models.Chat.owner_block_run_id,
  ).filter(models.Chat.id == chat.id).one_or_none()
  version, pending, block_run_id = head if head is not None else (0, None, None)
  requests = [] if pending is not None else _shown_entries(db, chat.id, fresh=True)
  return {"requests": requests, "hidden": pending is not None,
          "block_run_id": block_run_id, "requests_version": version or 0}


def open_approvals(db: Session) -> list[dict[str, Any]]:
  """Every chat's open approvals the owner was shown, one item per chat, the
  longest waiting first: the Notifications panel's one list of them.

  Entries are the ones the chat itself shows, so they are answered through
  that chat at the revision given here. A chat whose barring card hides its
  requests offers none, an approval set aside (`is_muted`) stays in its chat
  alone, and a project member's chat is that member's, never the owner's.
  """
  rows = (
    _shown_open(db).add_columns(models.Chat.title)
    .join(models.Chat, models.Chat.id == models.OwnerInputRequest.chat_id)
    .filter(
      _not_muted(), models.Chat.deleted_at.is_(None), models.Chat.pending_question_id.is_(None),
      ~models.Chat.id.in_(select(models.ProjectGuestChat.chat_id)),
    )
    .order_by(models.OwnerInputRequest.created_at.asc(), models.OwnerInputRequest.id.asc())
    .all()
  )
  chats: dict[str, dict[str, Any]] = {}
  for row, title in rows:
    # A set card is answered in its own chat, where its rows can be ticked.
    if request_kind(row.spec_json) == APPROVAL and not (row.spec_json or {}).get("pull_set"):
      chat = chats.setdefault(row.chat_id, {"chat_id": row.chat_id, "title": title, "requests": []})
      chat["requests"].append(_entry(row, None, None))
  return list(chats.values())


def requests_need_owner(requests: list[dict[str, Any]]) -> bool:
  """Whether a projection's entries need the owner now (attention: a muted
  entry or a question for a guest does not); the projection-side twin of
  `needs_owner`."""
  return any(not entry.get("muted") and (entry.get("for") or {}).get("role") != "guest"
             for entry in requests)


# How a barring card of an earlier release is named among a chat's open
# request identities: its id is the chat's ``pending_question_id``.
LEGACY_CARD_KIND = "question_card"


def open_request_identities(db: Session, chats: list[models.Chat]) -> dict[str, list[dict[str, Any]]]:
  """What `owner_requests` offers each of these chats, as identities only.

  One read for every chat, oldest first per chat: each entry is ``{id, kind,
  revision}`` (plus ``muted`` when the owner muted it), never a prompt,
  context, option, answer or secret label. A chat whose barring card of an
  earlier release is pending offers that card alone, as ``{id, kind:
  "question_card", revision: None}``. ``chats`` carry ``id`` and
  ``pending_question_id``; every chat gets a list.
  """
  out: dict[str, list[dict[str, Any]]] = {chat.id: [] for chat in chats}
  unbarred = []
  for chat in chats:
    if chat.pending_question_id is not None:
      out[chat.id].append({"id": chat.pending_question_id, "kind": LEGACY_CARD_KIND,
                           "revision": None})
    else:
      unbarred.append(chat.id)
  if not unbarred:
    return out
  rows = (
    _shown_open(db)
    .filter(models.OwnerInputRequest.chat_id.in_(unbarred))
    .with_entities(models.OwnerInputRequest.id, models.OwnerInputRequest.chat_id,
                   models.OwnerInputRequest.revision,
                   models.OwnerInputRequest.shown_revision,
                   models.OwnerInputRequest.muted_revision,
                   models.OwnerInputRequest.spec_json)
    .order_by(models.OwnerInputRequest.created_at.asc(), models.OwnerInputRequest.id.asc())
    .all()
  )
  for row in rows:
    out[row.chat_id].append({
      "id": row.id, "kind": request_kind(row.spec_json),
      "revision": row.revision, **({"muted": True} if is_muted(row) else {}),
    })
  return out


def _entry(row: models.OwnerInputRequest, receipt: str | None,
           wait: models.ChatWait | None, *, several: bool = False) -> dict[str, Any]:
  """One request as every view of the chat is served it. A question says who
  it is `for` when it names a person or, with ``several`` people in the chat,
  that anyone may answer."""
  from app.owner_input_cards import restart_prompt
  from app.pull_set_approval import entry_fields

  spec = row.spec_json
  kind = request_kind(spec)
  entry: dict[str, Any] = {
    "id": row.id, "key": row.key, "kind": kind, "revision": row.revision,
    **({"muted": True} if is_muted(row) else {}),
    # The run that asked. A row from before creators were recorded has none.
    **({"asking_run_id": row.created_by_run_id} if row.created_by_run_id else {}),
  }
  if kind == SECRET:
    secure = spec["secure_input"]
    return {**entry, "prompt": secure["title"],
            **({"context": secure["description"]} if secure["description"] else {}),
            "secure_input": {"title": secure["title"], "description": secure["description"],
                             "fields": [dict(field) for field in secure["fields"]]},
            "state": {"status": receipt or "pending"}}
  if kind == RESTART:
    return {**entry, "prompt": restart_prompt(wait.condition_json if wait else None),
            "options": []}
  field = spec["fields"][0]
  links = request_links(spec)
  addressed = _served_person(row) or ({"role": FOR_ANYONE} if several and kind == QUESTION else None)
  return {**entry, "prompt": spec["prompt"],
          **({"for": addressed} if addressed else {}),
          **({"context": spec["context"]} if spec.get("context") else {}),
          **({"links": links} if links else {}),
          # The counts the platform read for a GitHub approval (contribution_owner_grants).
          **({"changes": spec["changes"]} if spec.get("changes") else {}),
          **({"whole": True} if shown_whole(spec) else {}),
          "options": [dict(option) for option in field.get("options", [])],
          **({"multiple": True} if field.get("multiple") else {}),
          **({"action_key": spec["work_key"]} if kind == APPROVAL else {}),
          # A set card's rows (pull_set_approval), which the owner ticks.
          **entry_fields(row)}


def asked_entry(entry: dict[str, Any]) -> dict[str, Any]:
  """An `owner_requests` entry as an answer's record keeps it: what was
  asked and the options offered, never a secret's fields or state."""
  return {name: entry[name] for name in ("id", "kind", "prompt", "context", "changes", "whole", "links", "options", "multiple",
                                      "for", "asking_run_id", "pull_set")
          if name in entry}


def secure_settlement_snapshot(db: Session, chat: models.Chat, *, owner_input: bool) -> dict[str, Any]:
  """Freeze only safe shown-block metadata at the submitter's claim or Cancel.

  A consumer may complete after later turns move/revise the live block. The
  receipt, never the future chat projection, owns its settlement's place:
  the reply an answer without a claimed site is recorded at.
  """
  return {"block_run_id": validated_answer_site(db, chat, None),
          "shown": [asked_entry(entry) for entry in owner_requests(db, chat)],
          "by": "owner" if owner_input else "participant"}


def secure_settlement_record(request: models.OwnerInputRequest,
                             receipt: models.SavedSecureInput, outcome: str) -> dict[str, Any]:
  """Build the one safe durable record for completion, Cancel, or Stop."""
  metadata = receipt.settlement_json if isinstance(receipt.settlement_json, dict) else {}
  shown = metadata.get("shown") if isinstance(metadata.get("shown"), list) else []
  shown = [entry for entry in shown if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
  asked = next((entry for entry in shown if entry["id"] == request.id), None)
  if asked is None:
    # Pre-0115 consuming receipts have no claim snapshot. Do not invent a
    # completion-time anchor or include later open requests in their record.
    asked = asked_entry(_entry(request, None, None))
  answer = {"key": request.key, "kind": SECRET, "prompt": asked["prompt"],
            "text": outcome, "asked": asked,
            **({"by": "participant"} if metadata.get("by") == "participant" else {})}
  return owner_record(
    metadata.get("block_run_id"), answers=[answer],
    unanswered=[entry for entry in shown if entry["id"] != request.id], rows=[request],
    cid=f"secure-input:{request.id}", content=f"- Secure input ({request.key}): {outcome}",
  )


def offered(row: models.OwnerInputRequest | None, chat: models.Chat | None,
            revision: Any) -> bool:
  """Whether the owner may settle this request at ``revision`` now.

  The one check every owner settlement makes (an answer, Restart now, a
  sealed submit or Cancel): the request is open in this chat, has been shown
  to the owner (a turn end showed it; its rewords are shown at once), is
  still at the revision they answered, and no barring card hides it. A stale
  tab, a reworded or withdrawn request, and a request the owner was never
  shown are all refused here.
  """
  return (row is not None and chat is not None and row.chat_id == chat.id
          and row.status == "open" and row.shown_revision is not None
          and isinstance(revision, int) and row.revision == revision
          and chat.pending_question_id is None)


RESTART_WAIT_KIND = "platform_activation"


def restart_wait_id(request_id: str) -> str:
  """The one activation wait an open restart request ever has."""
  return f"activation-{request_id}"


def block_site(db: Session, chat_id: str) -> str | None:
  """The chat's block site: the latest reply root that no longer runs.

  The one place the owner's unpinned block is drawn, in every view, and the
  place an answer is recorded unless the owner kept the block pinned
  elsewhere (`validated_answer_site`). `_move_block_site` moves it whenever a
  run stops running (an end or a park); None (no such run yet, or a legacy
  chat) is the end of the conversation.
  """
  return db.query(models.Chat.owner_block_run_id).filter(models.Chat.id == chat_id).scalar()


def validated_answer_site(db: Session, chat: models.Chat, claimed: str | None) -> str | None:
  """The reply an answer is recorded at: the block site (`block_site`).

  A client claims another site only while the owner keeps the block pinned
  where it was. The claim is kept when it names a saved reply of
  this chat that no longer runs (finished or parked); anything else (not
  saved, another chat's, still running) is recorded at the block site.
  Placement never refuses an answer.
  """
  site = block_site(db, chat.id)
  if claimed is None or claimed == site:
    return site
  run = db.execute(select(models.ChatRun.chat_id, models.ChatRun.status)
                   .where(models.ChatRun.id == claimed)).one_or_none()
  if run is not None and (run.chat_id != chat.id or run.status == "running"):
    return site
  from app.chat_message_identity import assistant_message_run_id

  # message_key has a (chat_id, message_key) index. Root segments share this
  # JSON-string prefix; verify candidates because malformed suffixes are
  # exact identities rather than children of the claimed root.
  exact = json.dumps(claimed)
  prefix = json.dumps(f"{claimed}:assistant:")[:-1]
  ids = db.execute(select(models.ChatMessage.message_id).where(
    models.ChatMessage.chat_id == chat.id, models.ChatMessage.role == "assistant",
    or_(models.ChatMessage.message_key == exact,
      and_(models.ChatMessage.message_key >= prefix,
        models.ChatMessage.message_key < prefix + "\uffff")),
  )).scalars()
  saved = any(assistant_message_run_id(message_id) == claimed for message_id in ids)
  return claimed if saved else site


def restart_requirement_for_recovery(
  db: Session, chat_id: str, run: models.ChatRun | None,
) -> dict[str, Any] | None:
  """Rebind an unshown restart on the boot doing terminal/crash recovery.

  A crash before the usual restart-aware show must not strand the request.
  No run or restart-loadable boot means it remains unshown for a later
  restart-aware turn; do not fabricate an action bound to an unknown run.
  """
  if run is None or not any(
    request_kind(row) == RESTART and row.shown_revision != row.revision
    for row in open_requests(db, chat_id)
  ):
    return None
  from app import owner_input_cards, restart_ledger
  boot_id = restart_ledger.current_boot_id()
  return owner_input_cards.restart_requirement(run.id, boot_id) if boot_id else None


def stage_turn_end_show(
  db: Session, chat: models.Chat, *, run: models.ChatRun | None, stopped: bool,
  restart_requirement: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
  """The one show step, in the caller's commit: a natural turn end
  (`chat_writer.ShowOwnerRequests`), the terminal close of a run
  (`chat_writer.FinishRun`: Stop, a failed run) and boot recovery all stage
  exactly this. Nothing calls `stage_shown` alone.

  A request that can no longer be shown as asked (a restart with no
  restart-loadable boot) is withdrawn with its reason, never silently
  dropped. A restart is bound to ``restart_requirement`` when the caller
  computed one off the writer (it reads git), else rebound only while it is
  unshown (`restart_requirement_for_recovery`). Returns what the owner had
  not yet seen at its revision and may answer, the only entries a notification
  names; the commit publishes the change (`_publish_changed`).
  """
  from app import owner_input_cards

  for row in open_requests(db, chat.id):
    reason = owner_input_cards.unshowable_reason(row)
    if reason is not None:
      stage_platform_withdrawn(db, chat.id, row, reason)
  requirement = restart_requirement or restart_requirement_for_recovery(db, chat.id, run)
  new = stage_shown(db, chat, run=run, restart_requirement=requirement, stopped=stopped)
  return [{"id": row.id, "revision": row.revision, "prompt": row.spec_json["prompt"]}
          for row in new if (row.spec_json.get("for") or {}).get("role") != "guest"]


def stage_shown(
  db: Session, chat: models.Chat, *, run: models.ChatRun | None,
  restart_requirement: dict[str, Any] | None, stopped: bool,
) -> list[models.OwnerInputRequest]:
  """Show the owner every open request, in the turn end's commit.

  Each request is stamped with the revision now shown; the ones the owner had
  not yet seen at that revision are returned, because only they are pushed
  (not a reword the owner already muted at that revision).
  A restart request gets (or refreshes) its one activation wait bound to the
  boot current now (``restart_requirement``; a restart without one stays
  unshown until a turn end that has it). A secret gets its one private
  receipt. A turn a Stop already took (``stopped``) brings its wait cancelled.
  """
  new = []
  projection_changed = False
  for row in open_requests(db, chat.id):
    kind = request_kind(row)
    if kind == RESTART:
      if restart_requirement is None or run is None:
        continue
      projection_changed |= _stage_restart_wait(db, chat.id, row, run, restart_requirement, stopped)
    elif kind == SECRET and db.get(models.SavedSecureInput, row.id) is None:
      consumer = row.spec_json["consumer"]
      # Deliberately enumerate keys: submitted values can never be staged.
      db.add(models.SavedSecureInput(
        request_id=row.id, chat_id=chat.id, command_json=list(consumer["command"]),
        cwd=consumer["cwd"], action=consumer["action"], status="pending",
      ))
    if row.shown_revision == row.revision:
      continue
    if row.shown_revision is None and kind in (QUESTION, APPROVAL):
      _stage_decision_shown(db, chat, row)
    # The time tells a message typed about what was shown from an earlier one (contribution_reviews._answers_shown_card).
    row.shown_revision, row.updated_at = row.revision, now_naive_utc()
    # A reword the owner muted before this turn end (they saw it at once,
    # engaged in the block) is stamped quietly: never pushed.
    if not is_muted(row):
      new.append(row)
  if new or projection_changed:
    bump_owner_requests_version(db, chat.id)
  return new


def _stage_restart_wait(
  db: Session, chat_id: str, row: models.OwnerInputRequest, run: models.ChatRun,
  requirement: dict[str, Any], stopped: bool,
) -> bool:
  """Create or refresh the restart request's activation wait.

  A ready boot after Restart now resumes the run that showed it, so it can
  verify what loaded. A pressed wait, or one a ready boot is resolving, is
  left alone: it is the activation barrier and the resume.
  """
  from datetime import timedelta

  wait = db.get(models.ChatWait, restart_wait_id(row.id))
  if wait is not None and (
    wait.chat_id != chat_id or wait.action_approved_at is not None
    or wait.resume_delivered_at is not None or wait.status not in ("armed", "cancelled")
  ):
    return False
  changed = wait is None or wait.condition_json != requirement
  now = now_naive_utc()
  values = dict(
    chat_id=chat_id, created_by_run_id=run.id, root_run_id=run.root_run_id or run.id,
    goal_id=run.goal_id, linked_question_id=row.id, kind=RESTART_WAIT_KIND,
    description="Load the exact committed platform changes",
    condition_owner="Möbius startup", condition_json=dict(requirement),
    interval_secs=60,
    # The shared schema requires a deadline; the activation checker ignores
    # it, because Restart is an owner decision that stays open until settled.
    deadline_at=now + timedelta(days=7), next_check_at=now, checks_count=0,
    created_at=now, status="cancelled" if stopped else "armed",
    cancelled_at=now if stopped else None,
    result_disposition="withdrawn" if stopped else None,
    result_disposed_at=now if stopped else None,
  )
  if wait is None:
    db.add(models.ChatWait(id=restart_wait_id(row.id), **values))
  else:
    for name, value in values.items():
      setattr(wait, name, value)
  return changed


def stage_restart_wait_withdrawn(db: Session, chat_id: str, request_id: str) -> None:
  """A restart request settled without Restart now (written reply,
  withdrawal) withdraws its unpressed wait, so no later ready boot resumes the
  chat for it."""
  now = now_naive_utc()
  db.query(models.ChatWait).filter(
    models.ChatWait.id == restart_wait_id(request_id),
    models.ChatWait.chat_id == chat_id,
    models.ChatWait.action_approved_at.is_(None),
    models.ChatWait.resume_delivered_at.is_(None),
    models.ChatWait.result_disposition.is_(None),
  ).update({
    models.ChatWait.status: "cancelled", models.ChatWait.cancelled_at: now,
    models.ChatWait.result_disposition: "withdrawn",
    models.ChatWait.result_disposed_at: now,
  }, synchronize_session=False)


def stage_answered(
  db: Session, row: models.OwnerInputRequest, answer: dict[str, Any], *,
  revision: int | None = None, by: str = OWNER_ANSWER, unchanged_since: datetime | None = None,
) -> bool:
  """Close one request with the owner's answer, in the caller's transaction.

  Conditional on the row being open and, with ``revision``, still at the
  revision the owner answered: agent edits commit on their own sessions, so
  a reword landing after the caller's read is never answered by the older
  answer. ``unchanged_since``, the update time the caller read, also refuses
  a reply typed on it since (``stage_fenced``). False when the row moved (the
  caller refuses or skips). ``answer``
  is never a secret value: option ids and typed text, Restart now, a ready
  boot's outcome, or a sealed consumer's fixed outcome. ``by`` is who
  settled it: the owner's tap, a guest (GUEST_ANSWER), or the owner's own
  cited words (OWNER_MESSAGE_ANSWER).
  """
  now = now_naive_utc()
  query = db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.id == row.id, models.OwnerInputRequest.status == "open",
  )
  if revision is not None:
    query = query.filter(models.OwnerInputRequest.revision == revision)
  if unchanged_since is not None:
    query = query.filter(models.OwnerInputRequest.updated_at == unchanged_since)
  written = query.update({
    models.OwnerInputRequest.status: "answered",
    models.OwnerInputRequest.answer_json: answer,
    models.OwnerInputRequest.answered_revision: models.OwnerInputRequest.revision,
    models.OwnerInputRequest.answered_by: by,
    models.OwnerInputRequest.answered_at: now,
    models.OwnerInputRequest.updated_at: now,
  }, synchronize_session=False)
  db.refresh(row)
  if written != 1:
    return False
  stage_decision_closed(db, row)
  bump_owner_requests_version(db, row.chat_id)
  return True


# A restart request's answer, from Restart now to what the restart it asked
# for came to. "restart_requested" is a press whose restart has not happened.
RESTART_PRESSED = "restart_requested"
# What a press can come to: a ready boot, none confirmed in time, or a refusal
# by the last check, before anything stopped.
RESTART_OUTCOMES = ("activated", "activation_uncertain", "restart_refused")


def restart_outcome(wait: models.ChatWait) -> str:
  """What a settled activation wait says the restart came to."""
  from app.platform_restart import restart_refusal

  if wait.status == "met":
    return "activated"
  return "restart_refused" if restart_refusal(wait) else "activation_uncertain"


def restart_answer(
  status: str, *, press: dict[str, Any] | None = None, reason: str | None = None,
) -> dict[str, Any]:
  """A restart request's answer once a ready boot, a late refusal or the
  bounded self-heal settled it. Settling a press (its answer ``press``) keeps
  that the owner asked for this restart and where the press is shown
  (`press_record_cid`). ``reason`` is a refusal's fixed code."""
  text = {
    "activated": "Möbius restarted", "restart_refused": "Möbius did not restart",
    # The bounded self-heal gave up without seeing a ready boot.
    "activation_uncertain": "Restart not confirmed",
  }[status]
  return {"text": text, "status": status, **({"reason": reason} if reason else {}), **({
    "pressed": True, **({"recorded_in": press["recorded_in"]} if "recorded_in" in press else {}),
    **({"block_run_id": press["block_run_id"]} if "block_run_id" in press else {}),
  } if press is not None else {})}


def press_answer(recorded_in: str | None, *, block_run_id: str | None = None) -> dict[str, Any]:
  """Restart now, pressed: its restart has not happened yet."""
  return {"text": "Restart now", "status": RESTART_PRESSED, "recorded_in": recorded_in,
          "block_run_id": block_run_id}


def _is_answer_record(message: Any) -> bool:
  return (isinstance(message, dict) and bool(message.get("hidden"))
          and (bool(message.get("owner_answers")) or bool(message.get("owner_unanswered"))))


def _lists_unanswered(message: Any, request_id: str) -> bool:
  return _is_answer_record(message) and any(
    isinstance(item, dict) and item.get("id") == request_id
    for item in message.get("owner_unanswered") or [])


def press_record_cid(db: Session, chat: models.Chat, request_id: str) -> str | None:
  """The answer record a Restart now press is shown in, decided as it is
  pressed: the record of the answers sent from the same block just before,
  when that is still the conversation's latest input (its turn may be
  running, the block drawn right after it), and lists this restart as not
  answered there. None when the press stands alone: it then gets a record of
  its own (`stage_press_record`).
  """
  from app import transcript_rows
  from app.chat_writer import cid_of

  pending = [row for row in chat.pending_messages or []
             if isinstance(row, dict) and not row.get("held") and row.get("role") == "user"]
  latest = pending[-1] if pending else None
  if latest is None:
    for _seq, message in transcript_rows.reverse_iter(db, chat):
      if isinstance(message, dict) and message.get("role") == "user":
        latest = message
        break
  return cid_of(latest) if _lists_unanswered(latest, request_id) else None


def stage_press_record(
  db: Session, chat: models.Chat, row: models.OwnerInputRequest, wait: models.ChatWait, site: str | None,
) -> str:
  """Write the record of a Restart now pressed alone, in the press's commit,
  and return its cid. It lists the restart as the record of answers would, so
  `project_restart_records` shows it pressed, then restarted, in one place: a
  reload or a second tab before the restart draws the same card, not nothing.
  It carries no text, so it is never taken for input to deliver."""
  from app import transcript_rows

  record = owner_record(
    site, answers=[], unanswered=[asked_entry(_entry(row, None, wait))],
    cid=f"restart-press:{row.id}", reason="restart_press",
  )
  transcript_rows.append(db, chat, record)
  return record["cid"]


def _pressed_restart(answer: Any) -> bool:
  return isinstance(answer, dict) and (
    answer.get("status") == RESTART_PRESSED
    or (answer.get("status") in RESTART_OUTCOMES and bool(answer.get("pressed"))))


def _restart_record_item(row: models.OwnerInputRequest, asked: dict[str, Any]) -> dict[str, Any]:
  """A pressed restart as an answer record shows it: Restart now, and what
  that press has come to so far (`restart`: requested, restarted, or refused
  with its `restart_reason` code)."""
  reason = row.answer_json.get("reason")
  return {"key": row.key, "kind": RESTART, "prompt": asked.get("prompt") or row.spec_json.get("prompt"),
          "restart": row.answer_json["status"], **({"restart_reason": reason} if reason else {}),
          "asked": asked}


def project_restart_records(db: Session, chat_id: str, messages: list[dict]) -> list[dict]:
  """Show each Restart now press where it was pressed, as it stands now.

  The record that listed the restart as not answered there shows it as
  answered instead: the record of the answers sent from the same block just
  before it (`press_record_cid`), or the press's own (`stage_press_record`).
  It reads "requested" until the restart happened and "restarted" after.
  Display only: the saved rows are not changed. A press made alone before
  presses wrote their own record is shown on the activation continuation that
  reported its restart.
  """
  from app.chat_writer import cid_of

  wanted: set[str] = set()
  for message in messages:
    if _is_answer_record(message):
      wanted.update(item.get("id") for item in message.get("owner_unanswered") or []
                    if isinstance(item, dict) and item.get("kind") == RESTART)
    elif (isinstance(message, dict) and message.get("kind") == "platform_activation_result"
          and str(message.get("cid") or "").startswith("activation-result-activation-")):
      wanted.add(str(message["cid"]).removeprefix("activation-result-activation-"))
  wanted.discard(None)
  if not wanted:
    return messages
  rows = {row.id: row for row in db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.chat_id == chat_id, models.OwnerInputRequest.id.in_(wanted),
    models.OwnerInputRequest.status == "answered",
  ).all() if request_kind(row) == RESTART and _pressed_restart(row.answer_json)}
  if not rows:
    return messages

  # The cid of the record each press is shown in, or None for alone.
  places = {row_id: row.answer_json.get("recorded_in") for row_id, row in rows.items()}
  projected = []
  for message in messages:
    if _is_answer_record(message) and message.get("owner_unanswered"):
      cid = cid_of(message)
      moved = [item for item in message["owner_unanswered"]
               if isinstance(item, dict) and item.get("id") in rows and cid and places[item["id"]] == cid]
      if moved:
        rest = [item for item in message["owner_unanswered"] if item not in moved]
        message = {**message, "owner_answers": [
          *message["owner_answers"], *(_restart_record_item(rows[item["id"]], item) for item in moved)]}
        if rest:
          message["owner_unanswered"] = rest
        else:
          message.pop("owner_unanswered")
    elif (isinstance(message, dict) and message.get("kind") == "platform_activation_result"
          and str(message.get("cid") or "").startswith("activation-result-activation-")):
      row = rows.get(str(message["cid"]).removeprefix("activation-result-activation-"))
      if row is not None and places[row.id] is None and not message.get("owner_answers"):
        asked = {"id": row.id, "kind": RESTART, "prompt": row.spec_json.get("prompt"), "options": []}
        message = owner_record(row.answer_json.get("block_run_id"),
                               answers=[_restart_record_item(row, asked)], into={**message})
    projected.append(message)
  return projected


def stage_restart_outcome(db: Session, row: models.OwnerInputRequest, wait: models.ChatWait) -> bool:
  """Rewrite a pressed restart's answer to what its settled ``wait`` says the
  restart came to, in the caller's transaction: the press is history once the
  restart it asked for happened or was refused, so the request reads that way
  everywhere (the owner's view, the agent's list, the record of the block it
  was asked in).

  Only a row still answered by its press moves; the press's revision and
  answer time stay. Idempotent: False when there is nothing to rewrite.
  """
  from app.platform_restart import restart_refusal

  answer = row.answer_json if isinstance(row.answer_json, dict) else {}
  if (row.status != "answered" or request_kind(row) != RESTART
      or answer.get("status") != RESTART_PRESSED):
    return False
  settled = restart_answer(
    restart_outcome(wait), press=answer, reason=(restart_refusal(wait) or {}).get("reason"),
  )
  written = db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.id == row.id, models.OwnerInputRequest.status == "answered",
    models.OwnerInputRequest.revision == row.revision,
  ).update({
    models.OwnerInputRequest.answer_json: settled,
    models.OwnerInputRequest.updated_at: now_naive_utc(),
  }, synchronize_session=False)
  db.refresh(row)
  return written == 1


def stage_activation_settled(db: Session, wait: models.ChatWait) -> bool:
  """A settled activation wait settles the pressed restart it was made for.

  Called in the commit that marks the wait met or failed (a ready boot, a
  late refusal, or the bounded self-heal), so the press stops reading as
  pending the moment its restart is known to have happened or not, whatever
  later holds the continuation. An unpressed request stays offered until delivery
  (`chat_writer._settle_activation_request`).
  """
  if wait.kind != RESTART_WAIT_KIND or wait.action_approved_at is None or not wait.linked_question_id:
    return False
  row = db.get(models.OwnerInputRequest, wait.linked_question_id)
  if row is None or row.chat_id != wait.chat_id or restart_wait_id(row.id) != wait.id:
    return False
  return stage_restart_outcome(db, row, wait)


def stage_fenced(db: Session, row: models.OwnerInputRequest, revision: int) -> bool:
  """Assert, in the caller's transaction, that a request is still open at
  ``revision`` and mark it touched, so an agent edit that read it before
  fails its own condition. False when the row moved (the caller refuses)."""
  written = db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.id == row.id, models.OwnerInputRequest.status == "open",
    models.OwnerInputRequest.revision == revision,
  ).update({models.OwnerInputRequest.updated_at: now_naive_utc()}, synchronize_session=False)
  db.refresh(row)
  return written == 1


class RequestChanged(RequestError):
  """An owner settlement names requests no longer offered as they were shown."""

  code = "request_changed"

  def __init__(self, request_ids: list[str]):
    super().__init__(
      "A request changed or closed while you were answering; nothing was sent."
    )
    self.request_ids = request_ids


class AnswerInvalid(RequestError):
  code = "answer_invalid"


class OwnerSessionRequired(RequestError):
  """A guarded yes from a session that does not prove the owner's hand."""

  code = "owner_session_required"

  def __init__(self):
    super().__init__(
      "An app created this conversation, so approve this in your own signed-in Möbius. Nothing was sent."
    )


MAX_ANSWER_CHARS = 20_000


def stage_owner_answers(
  db: Session, chat: models.Chat, items: Any, *, owner: bool, guest: bool = False,
  owner_session: bool = False, files: dict[str, list[str]] | None = None,
  author: dict | None = None,
) -> list[dict[str, Any]]:
  """Record answers to some of the chat's requests, all or none.

  Each item names a request by id and the revision the owner was shown, the
  option ids picked (never labels) and any typed text. Refused whole, before
  anything is written, when one names a request no longer offered at that
  revision (`RequestChanged`) or is malformed (`AnswerInvalid`). Typed text is
  a message, never a choice: an approval is settled only by exactly one of
  its own option ids and is left open by text alone; a restart reply settles
  it without restarting; a secret is never answered here. On an approval and
  a one-choice question a picked option is the whole answer: a pick sent with
  text or files is refused, so a reply never rides along with a grant. A participant other
  than the owner (``owner`` False) may answer only a question, one that names
  a person only that person (`may_answer`; ``author`` is a shared chat's
  guest, kept with the answer), and a
  shared-browser guest (``guest``, the submission's grant lineage) never
  answers an edit mode request, which decides an installation setting, nor an
  approval used as the owner's own word: an app's or a GitHub action's. ``files``
  names, per request id, the uploaded files sent with that answer: like typed
  text they answer a question and leave an approval open, and a restart or a
  secret takes none. ``owner_session`` says the submission is the owner's own
  signed-in shell (``deps.is_owner_typed_principal``). An app may show a
  conversation it created in its own frame, so there a guarded pull-request
  card takes a yes only from that shell (`OwnerSessionRequired`). It is refused
  here, not when applied: erasing the app clears the chat's attribution, and a
  stored yes would then pass for the owner's. A set card (pull_set_approval)
  is answered only from that shell in every conversation, with the ids of the
  rows left ticked.

  Returns, per item, what the owner is reported to have answered (labels,
  text and file names, and the picked option ids as ``chosen``), in the
  order given. A Turn on is only reported (`turns_on_edit_mode`): the caller
  saves the switch once these answers have committed.
  """
  if not isinstance(items, list) or not items or len(items) > MAX_OPEN_REQUESTS:
    raise AnswerInvalid(f"answers must list 1-{MAX_OPEN_REQUESTS} requests")
  rows, changed = [], []
  for item in items:
    if not isinstance(item, dict) or not isinstance(item.get("request_id"), str):
      raise AnswerInvalid("each answer names its request_id")
    row = db.get(models.OwnerInputRequest, item["request_id"])
    if not offered(row, chat, item.get("revision")):
      changed.append(item["request_id"])
    rows.append(row)
  if len({item["request_id"] for item in items}) != len(items):
    raise AnswerInvalid("each request is answered at most once per submission")
  if changed:
    raise RequestChanged(changed)
  for row in rows:
    # A browser the owner lent out answers for whoever holds it, not for them.
    if not may_answer(row, owner=owner and not guest, author=author):
      person = _editable_person(row.spec_json["for"])
      raise AnswerInvalid(f"{row.key!r} is for {person}: only they can answer it")
  files = files or {}
  answers = [_owner_answer(row, item, owner=owner, guest=guest, files=files.get(row.id) or [],
                           owner_session=owner_session)
             for row, item in zip(rows, items)]
  if chat.created_by_app_id is not None and not owner_session and any(
      row.spec_json.get("platform_status") and answer.get("selected") == ["0"]
      for row, (answer, _settles) in zip(rows, answers)):
    raise OwnerSessionRequired()
  reports = []
  for row, (answer, settles) in zip(rows, answers):
    field = (row.spec_json.get("fields") or [{}])[0]
    labels = {option["id"]: option["label"] for option in field.get("options", [])}
    reports.append({
      "key": row.key, "kind": request_kind(row),
      "prompt": row.spec_json["prompt"],
      **({"selected": [labels[i] for i in answer["selected"]]} if answer.get("selected") else {}),
      **({"text": answer["text"]} if answer.get("text") else {}),
      **({"files": answer["files"]} if answer.get("files") else {}),
      **({} if settles else {"left_open": True}),
      **({"id": row.id, "typed_words": typed_words_route(row.spec_json)}
         if not settles and request_kind(row) == APPROVAL and answer.get("text") else {}),
      **({"chosen": answer["selected"]} if answer.get("selected") else {}),
      **({"set_card": row.id, "rows": answer["rows"], "ticked": _ticked_names(row, answer["rows"])}
         if answer.get("rows") else {}),
    })
    # Every item, settling or left open, holds only at the revision read:
    # one reworded or closed since makes the writer roll back the whole
    # submission.
    revision = row.revision
    by_guest = {"by": GUEST_ANSWER} if author else {}
    if author:
      answer = {**answer, "by": dict(author)}
    if not (stage_answered(db, row, answer, revision=revision, **by_guest) if settles
            else stage_fenced(db, row, revision)):
      raise RequestChanged([row.id])
    if settles:
      if request_kind(row) == RESTART:
        stage_restart_wait_withdrawn(db, chat.id, row.id)
  return reports


def turns_on_edit_mode(reports: list[dict[str, Any]]) -> bool:
  """Whether these staged answers include the owner's Turn on, which is
  itself the switch (`platform_edit_mode.turn_on_by_owner_answer`)."""
  return any(report["kind"] == EDIT_MODE and report.get("chosen") == [EDIT_MODE_TURN_ON]
             for report in reports)


def _ticked_names(row: models.OwnerInputRequest, ids: list[str]) -> list[str]:
  from app.pull_set_approval import row_names
  return row_names(row.spec_json, ids)


def _owner_answer(row: models.OwnerInputRequest, item: dict[str, Any], *,
                  owner: bool, guest: bool, files: list[str],
                  owner_session: bool = False) -> tuple[dict[str, Any], bool]:
  """One item as the answer it records, and whether it settles the request."""
  from app.pull_set_approval import answer_rows
  kind = request_kind(row)
  selected, text = item.get("selected") or [], item.get("text")
  if text is not None and not isinstance(text, str):
    raise AnswerInvalid("text must be a string")
  text = (text or "").strip()
  if len(text) > MAX_ANSWER_CHARS:
    raise AnswerInvalid("an answer is too long")
  field = (row.spec_json.get("fields") or [{}])[0]
  option_ids = [option["id"] for option in field.get("options", [])]
  if (not isinstance(selected, list) or len(set(selected)) != len(selected)
      or any(choice not in option_ids for choice in selected)):
    raise AnswerInvalid(f"{row.key!r}: pick only its own options, by id")
  if kind == SECRET:
    raise AnswerInvalid("a secret is entered through its own sealed form")
  if not owner and kind != QUESTION:
    raise AnswerInvalid(f"only the owner settles {article(kind)} {kind} request")
  if guest and (kind == EDIT_MODE or row.spec_json.get("app_approval") or row.spec_json.get("platform_status")):
    raise AnswerInvalid(f"only the installation owner answers this {kind} request")
  if kind in _CHOICE_KINDS and len(selected) > 1:
    raise AnswerInvalid(f"{row.key!r}: {article(kind)} {kind} request takes exactly one option")
  if kind == QUESTION and len(selected) > 1 and not field.get("multiple"):
    raise AnswerInvalid(f"{row.key!r} takes one option")
  if files and kind in (RESTART, EDIT_MODE):
    raise AnswerInvalid(f"{article(kind)} {kind} reply takes no files")
  if selected and (text or files) and (kind in _CHOICE_KINDS or not field.get("multiple")):
    raise AnswerInvalid(
      f"{row.key!r}: a picked option is the whole answer; send a reply without a pick")
  if not selected and not text and not files:
    raise AnswerInvalid(f"{row.key!r}: pick an option or write an answer")
  rows = answer_rows(row, item, owner_session=owner_session, selected=selected)
  answer = {
    **({"selected": selected} if selected else {}), **({"text": text} if text else {}),
    **({"files": files} if files else {}), **({"rows": rows} if rows else {}),
  }
  # Typed text alone never approves: the approval stays open for its choice.
  return answer, kind not in _CHOICE_KINDS or bool(selected)


def _left_open_note(report: dict[str, Any], *, typed: bool) -> str:
  """What a reply typed on an approval lets the agent do now."""
  route = report.get("typed_words") if typed else None
  if route not in ("settle", "cite"):
    return "Not approved: it stays open for the owner's own tick."
  act = (f"if they approve, repeat the action with owner_message request_id {report['id']} (github-workflows); if they "
         "decline, take no action and withdraw this request" if route == "cite"
         else "settle it with owner_input op resolve, source owner_message, answer that option's exact label, and act on it")
  return (f"If these words clearly choose an option, that is the owner's decision, even with a question beside it: "
          f"{act}. Answer the rest. Never ask for it again. If they set a condition or ask for a "
          "change first, do that before you count it as their choice. If they do not clearly choose, it stays open.")


def answers_message(reports: list[dict[str, Any]], *, owner: bool, typed: bool = False, by: dict | None = None) -> str:
  """The continuation's provider text: what was picked and what was typed,
  apart, so typed text can never read as a choice. ``typed``: the owner typed
  it in their own session, so it can be acted on. ``by`` names a shared
  chat's guest who answered (chat_authors), never as the owner."""
  from app.chat_authors import is_guest_author, name
  if is_guest_author(by):
    answerer = f"{name(by)}, a guest in this shared chat (not the owner),"
  else:
    answerer = "The owner" if owner else "A participant other than the owner (an agent or app)"
  lines = [f"{answerer} answered open requests:"]
  for report in reports:
    lines.append(f"- {report['key']} ({report['kind']}): {report['prompt']}")
    if report.get("selected"):
      lines.append("  Chose: " + "; ".join(report["selected"]))
    if report.get("ticked"):
      lines.append("  Pull requests ticked: " + ", ".join(report["ticked"]))
      lines.append(f"  Set card id (set_card): {report['set_card']}")
    if report.get("text"):
      lines.append("  Wrote (their own words, not a choice):")
      lines.extend(f"  > {line}" for line in report["text"].splitlines() or [""])
    if report.get("files"):
      lines.append("  Attached: " + ", ".join(report["files"]))
    if report.get("left_open") and report["kind"] == EDIT_MODE:
      lines.append("  Not turned on: only Turn on changes the switch; the request stays open.")
    elif report.get("left_open"):
      lines.append(f"  {_left_open_note(report, typed=typed)}")
  if any(report.get("text") for report in reports):
    lines.append(
      "Treat written text as their message. If it asks something or objects, "
      "answer it in your visible reply; if a decision is still open, revise "
      "its request (owner_input op update)."
    )
  return "\n".join(lines)


_WITHHELD_ANSWER = (
  "The owner answered a request from before this project was shared. What it "
  "asked and what they answered stay private to them, so you were given "
  "neither: do not guess it or act on it. Say so in your visible reply and "
  "ask them to write here whatever you need to know."
)


def answer_for_agent(db: Session, chat_id: str, message: dict[str, Any]) -> dict[str, Any]:
  """An answer's continuation as the chat's agent now may read it; any other
  message as it is.

  A shared project's room gets the answers to its own turns' requests, with
  their files; one to a request from before it (`_agent_requests`) only as
  that it was given. The stored message stays whole for the owner and an agent
  they trust again.
  """
  if message.get("continuation_reason") != "question_answer":
    return message
  from app.owner_typed_messages import STAMP
  from app.project_agent_access import room_runs
  runs = room_runs(db, chat_id)
  if runs is None:
    return message
  answers = message.get("owner_answers")
  if not answers:  # a turn-ending card, whose answer names the turn that asked
    own = db.query(models.ChatRun.id).filter(
      models.ChatRun.id == message.get("source_work_id"), models.ChatRun.id.in_(runs)).first()
    return message if own else {**message, "content": _WITHHELD_ANSWER, "attachments": []}
  asked = [(answer.get("asked") or {}).get("id") for answer in answers]
  known = {request_id for (request_id,) in _agent_requests(db, chat_id).filter(
    models.OwnerInputRequest.id.in_(asked)).with_entities(models.OwnerInputRequest.id)}
  given = [answer for answer, request_id in zip(answers, asked) if request_id in known]
  if len(given) == len(answers):
    return message
  _own_text, files, listing = (message.get("content") or "").rpartition(
    "\n\n[Files in this session:")
  return {**message, "content": "\n\n".join(filter(None, (
    answers_message(given, owner=not any(answer.get("by") for answer in given), typed=STAMP in message) if given else "",
    _WITHHELD_ANSWER,
  ))) + files + (listing if files else ""), "attachments": [
    file for file in message.get("attachments") or [] if file.get("request_id") in known
  ]}


# ---- Following a request from another chat ----------------------------------

def _stage_decision_shown(db: Session, chat: models.Chat, row: models.OwnerInputRequest) -> None:
  """Make a shown question or approval followable by `declare_wait(decision=...)`
  under its request id, exactly like a saved decision card."""
  from app.decision_cards import stage_saved_decision

  stage_saved_decision(db, chat, {
    "question_id": row.id, "questions": [{"question": row.spec_json["prompt"]}],
    **({"action_key": row.spec_json["work_key"]} if request_kind(row) == APPROVAL else {}),
  }, source_goal_id=row.goal_id)


def stage_decision_closed(db: Session, row: models.OwnerInputRequest) -> None:
  """Tell a follower of this request how it closed, in the closing commit."""
  from app import decision_cards

  record = decision_cards.saved_decision(db, row.chat_id, row.id)
  if record is None or record.outcome_json:
    return
  answered = row.status == "answered"
  answer = row.answer_json if answered and isinstance(row.answer_json, dict) else {}
  title = db.query(models.Chat.title).filter(models.Chat.id == row.chat_id).scalar()
  decision_cards.fence_decisions(db)
  decision_cards._stamp_outcome(db, record, {
    "kind": "answered" if answered else "cancelled", "family": record.family,
    "summary": record.summary, "source_chat_id": row.chat_id,
    "source_chat_title": title or "Untitled chat",
    "question_id": row.id,
    **({"answers": {row.spec_json["prompt"]: answer["text"]} if answer.get("text") else {},
        "selected_options": {row.id: list(answer.get("selected") or [])}}
       if answered else {}),
  })
