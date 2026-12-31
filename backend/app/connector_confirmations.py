"""Owner confirmations for MCP actions a service holds until a person approves them.

Some MCP servers (Google's Workspace servers, for one) pause actions such as
sending mail to someone else: a ``tools/call`` answers with ``resultType: "input_required"`` and a
form elicitation (usually one ``approval_choice`` enum), plus an opaque
``requestState``. The client must show that request to a person and replay the
same call with ``requestState`` and ``inputResponses``. The servers are
stateless, so the client declares the capability in ``_meta`` on each request.

The connection broker owns the exchange, for managed connections whose
servers hold actions (``connection_managers``); this module owns the owner's side.
The request is asked as an ordinary saved question card in the running turn of
the chat whose agent made the call (``question_bridge.park_question``): the
card sits in the conversation, stays with its answer, and puts the chat in its
"waiting for you" state. The card is marked owner-only (``OWNER_ONLY``), so
the shell draws it as an approval (its label and look are the shell's) and
the chat routes refuse an agent's answer: an agent can never approve its own
held action or grant itself a permission. In a chat an app created they also
refuse the app's own view of it (``refuse_answer``). An unanswered card is
closed as expired after a bounded wait, which the service then sees as a
cancellation.
A permission card also names a sign-in (``SIGN_IN``) that only direct owner
input may open, from the click that allows it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

CONFIRMATION_TIMEOUT_SECONDS = 300
MAX_CONFIRMATION_ROUNDS = 3
PROTOCOL_VERSION = "2026-07-28"
CLIENT_META = {
  "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
  "io.modelcontextprotocol/clientInfo": {"name": "Möbius", "version": "1"},
  "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
}
_MAX_MESSAGE_CHARS = 4000
_MAX_OPTIONS = 8


def declare_capability(params: object) -> dict:
  """Return request params with the form-elicitation capability in ``_meta``."""
  params = dict(params) if isinstance(params, dict) else {}
  meta = dict(params.get("_meta")) if isinstance(params.get("_meta"), dict) else {}
  meta.update(CLIENT_META)
  params["_meta"] = meta
  return params


@dataclass
class ConfirmationRequest:
  """One form elicitation, reduced to what the owner chooses between."""

  field: str
  question: str
  message: str
  options: list[dict]  # [{"value", "label"}]

  def allowed_by(self, response: dict) -> bool:
    """Whether ``response`` (from ``ask_owner``) may let the action happen.
    Judged by the value the service gets: a label may be worded any way."""
    value = (response.get("content") or {}).get(self.field)
    return value is not None and not value.upper().startswith(_REFUSALS)

  def allow_once(self) -> dict | None:
    """The answer that allows this one action and nothing later, for a call
    the owner already approved; None unless exactly one option says that."""
    once = [
      option["value"] for option in self.options
      if not _is_refusal(option) and "ONCE" in option["value"].upper()
    ]
    return {"action": "accept", "content": {self.field: once[0]}} if len(once) == 1 else None


def parse_input_required(result: object) -> tuple[ConfirmationRequest, str] | None:
  """Read an ``input_required`` result into (request, requestState), or None."""
  if not isinstance(result, dict) or result.get("resultType") != "input_required":
    return None
  state = result.get("requestState")
  requests = result.get("inputRequests")
  if not isinstance(state, str) or not isinstance(requests, dict) or len(requests) != 1:
    return None
  ((key, request),) = requests.items()
  params = request.get("params") if isinstance(request, dict) else None
  if not isinstance(params, dict) or params.get("mode", "form") != "form":
    return None
  schema = params.get("requestedSchema")
  props = schema.get("properties") if isinstance(schema, dict) else None
  prop = props.get(key) if isinstance(props, dict) else None
  if not isinstance(prop, dict):
    return None
  options: list[dict] = []
  if isinstance(prop.get("enum"), list):
    names = prop.get("enumNames") if isinstance(prop.get("enumNames"), list) else []
    for index, value in enumerate(prop["enum"][:_MAX_OPTIONS]):
      label = names[index] if index < len(names) and isinstance(names[index], str) else value
      if isinstance(value, str):
        options.append({"value": value, "label": str(label)})
  elif isinstance(prop.get("oneOf"), list):
    for option in prop["oneOf"][:_MAX_OPTIONS]:
      if isinstance(option, dict) and isinstance(option.get("const"), str):
        options.append({
          "value": option["const"], "label": str(option.get("title") or option["const"]),
        })
  if not options:
    return None
  return ConfirmationRequest(
    field=str(key),
    question=str(prop.get("title") or "Allow this action?"),
    message=str(params.get("message") or "")[:_MAX_MESSAGE_CHARS],
    options=options,
  ), state


# Keys on a card's question. OWNER_ONLY: only direct owner input may answer it.
# SIGN_IN: the id of a permission card's sign-in, opened by the owner's Allow.
OWNER_ONLY = "owner_only"
SIGN_IN = "sign_in"
ALLOW = "Allow"
DONT_ALLOW = "Don't allow"
EXPIRED = "No answer in time — nothing was done"


@dataclass
class _SignIn:
  start: object  # async callable returning the provider's sign-in URL
  # Set when the owner's sign-in window closed: the waiting call stops waiting.
  closed: asyncio.Event = field(default_factory=asyncio.Event)


# Sign-in id -> the sign-in a permission card names, while that card (and the
# call behind it) waits.
_sign_ins: dict[str, _SignIn] = {}


class OwnerBusy(Exception):
  """The owner is already answering another card in this chat."""

  message = "The owner is already answering another request in this chat. Try this again after it."


def running_turn(chat_id: str | None) -> tuple | None:
  """The chat's live turn: its event sink and run generation, or None when no
  turn is running. Stop advances the generation at once, before the runner
  finishes tearing down and drops the sink."""
  from app.chat import current_run_generation
  from app.chat_event_sink import get_active_sink
  sink = get_active_sink(chat_id) if chat_id else None
  return (sink, current_run_generation(chat_id)) if sink is not None else None


def turn_still_running(chat_id: str | None, turn: tuple | None) -> bool:
  """Whether ``turn`` is still the chat's live turn: Stop, or the turn ending,
  ends every call that waited on the owner within it."""
  now = running_turn(chat_id)
  return turn is not None and now is not None and now[0] is turn[0] and now[1] == turn[1]


def owner_only_card(card: dict | None) -> bool:
  """Whether a saved question card may be answered only by direct owner input."""
  return bool(card) and any(
    isinstance(question, dict) and question.get(OWNER_ONLY)
    for question in card.get("questions") or []
  )


def refuse_answer(chat, principal, questions: list[dict] | None) -> None:
  """Refuse an answer to an owner-only card from anyone but the owner.

  An app opens a session for a chat it created with nothing but its own token
  and can answer through it unseen. So no embedded view of a chat answers, and
  in an app's chat only the owner's own signed-in Möbius does (as for a guarded
  pull request, ``owner_input_requests.OwnerSessionRequired``). That is a 409,
  whose reason the question card shows.
  """
  from fastapi import HTTPException
  from app.deps import is_owner_input_principal, is_owner_typed_principal

  if not owner_only_card({"questions": questions}):
    return
  if not is_owner_input_principal(principal):
    raise HTTPException(status_code=403, detail="Only the owner can answer this.")
  framed = principal.scope == "chat_embed" or chat.created_by_app_id is not None
  if framed and not is_owner_typed_principal(principal):
    raise HTTPException(
      status_code=409, detail="Open this chat in your own signed-in Möbius to answer.",
    )


async def start_sign_in(sign_in_id: str) -> str | None:
  """The sign-in URL for a waiting permission card, or None if it is gone."""
  sign_in = _sign_ins.get(sign_in_id)
  return await sign_in.start() if sign_in is not None else None


def close_sign_in(sign_in_id: str) -> bool:
  """The owner's sign-in window closed; False if that sign-in already ended."""
  sign_in = _sign_ins.get(sign_in_id)
  if sign_in is None:
    return False
  sign_in.closed.set()
  return True


def sign_in_closed(sign_in_id) -> asyncio.Event | None:
  """The event set when this sign-in's window closes, while it is waited on."""
  sign_in = _sign_ins.get(sign_in_id) if isinstance(sign_in_id, str) else None
  return sign_in.closed if sign_in is not None else None


async def _close_unanswered(chat_id: str, text: str) -> None:
  """Record ``text`` as the card's answer and release the waiting call.

  The same steps as the chat route's answer to a waiting card, so the card
  shows how it ended and the chat leaves its "waiting for you" state.
  """
  from app import questions
  from app.broadcast import get_broadcast
  from app.chat_event_sink import get_active_sink
  from app.chat_writer import AnswerQuestion, await_ack, get_writer
  from app.owner_input import publish_owner_input_changed

  pending = questions.get(chat_id)
  if pending is None or pending.future.done():
    return
  answers = {pending.questions[0]["question"]: text}
  try:
    await await_ack(get_writer().submit(AnswerQuestion(
      chat_id=chat_id, run_token=pending.run_token or "",
      question_id=pending.question_id, answers=answers, answer_actor="system",
    )))
  except Exception:
    log.warning("an unanswered connection card could not be closed chat_id=%s", chat_id, exc_info=True)
  if questions.claim_if(chat_id, pending) and not pending.future.done():
    pending.future.set_result(answers)
  event = {"type": "answers_applied", "question_id": pending.question_id, "answers": answers}
  sink, bc = get_active_sink(chat_id), get_broadcast(chat_id)
  if sink is not None:
    sink.publish(event)
  elif bc is not None:
    bc.publish(event)
  publish_owner_input_changed(chat_id, None, question_id=None)


async def _ask_in_chat(chat_id: str | None, question: dict) -> str | None:
  """Ask one owner-only question card in the chat's running turn.

  Returns the chosen option's label, or None when it could not be asked or
  was not answered in time (the card then says so). Raises ``OwnerBusy`` when
  another card already waits for the owner in this chat (parallel calls), so
  the agent is not told the owner refused something never asked.
  """
  from app import questions
  from app.chat_event_sink import get_active_sink
  from app.question_bridge import QuestionOverlapError, QuestionPersistenceError, park_question

  sink = get_active_sink(chat_id) if chat_id else None
  if sink is None:
    log.warning("no running turn to ask the owner in chat_id=%s", chat_id)
    return None
  payload = [{**question, "multiSelect": False, OWNER_ONLY: True}]
  task = asyncio.ensure_future(park_question(
    chat_id=chat_id, questions=payload, bc=sink, pending_questions=questions._pending,
  ))
  try:
    answers = await asyncio.wait_for(asyncio.shield(task), CONFIRMATION_TIMEOUT_SECONDS)
  except TimeoutError:
    await _close_unanswered(chat_id, EXPIRED)
    try:
      await task
    except Exception:
      pass
    return None
  except QuestionOverlapError as exc:
    raise OwnerBusy() from exc
  except QuestionPersistenceError:
    log.warning("the owner could not be asked in chat_id=%s", chat_id, exc_info=True)
    return None
  except asyncio.CancelledError:
    # The call went away (Stop, or the agent's runtime gave up): close the card.
    asyncio.get_running_loop().create_task(_close_unanswered(chat_id, EXPIRED))
    raise
  value = answers.get(question["question"]) if isinstance(answers, dict) else None
  return value if isinstance(value, str) else None


def _quoted(markdown: str) -> str:
  """``markdown`` as one Markdown quote block."""
  return "\n".join(f"> {line}" if line.strip() else ">" for line in markdown.splitlines())


def _card_text(prompt: str, why: str, preview: str = "") -> str:
  """A card's question: the prompt in bold, a plain line of why, then any preview."""
  return "\n\n".join(part for part in (f"**{prompt}**", why, preview) if part)


_REFUSALS = ("DENY", "REJECT")


def _is_refusal(option: dict) -> bool:
  return option["value"].upper().startswith(_REFUSALS) or option["label"].lower().startswith(("don", "deny"))


def _option_note(option: dict, provider: str) -> str:
  if _is_refusal(option):
    return "Nothing happens."
  if "ALWAYS" in option["value"].upper():
    return f"{provider} remembers this choice."
  return "Just this time."


def own_request(question: str, message: str) -> ConfirmationRequest:
  """A confirmation Möbius asks for itself, before the service sees the call."""
  return ConfirmationRequest(field="choice", question=question, message=message, options=[
    {"value": "ALLOW_ONCE", "label": ALLOW}, {"value": "DENY_ONCE", "label": DONT_ALLOW},
  ])


async def ask_owner(
  request: ConfirmationRequest,
  *,
  chat_id: str | None,
  service: str,
  provider: str,
  details: str = "",
) -> dict:
  """Ask the owner about a held action; the ``inputResponses`` entry for it.

  ``details`` is what Möbius knows the action sends (its files, a draft's
  sender), shown first in the preview: the service's own may leave it out.

  An unanswered or unaskable request becomes ``{"action": "cancel"}`` so the
  service, not Möbius, decides what a cancelled action returns.
  """
  options = sorted(request.options, key=_is_refusal)  # refusals last
  # One Markdown text, as the chat's other approvals read: the service's
  # question in bold, one plain line of why that stays true once answered or
  # expired, then its preview (say a
  # recipient, subject and the email itself) in the chat's quote box. Kept in
  # the question itself so a shell loaded before an update still shows the
  # preview the owner is approving.
  preview = "\n\n".join(part for part in (details, request.message) if part)
  body = _card_text(
    request.question,
    f"{service} only does this once you OK it.",
    _quoted(preview) if preview else "",
  )
  label = await _ask_in_chat(chat_id, {
    "question": body,
    "options": [{"label": o["label"], "description": _option_note(o, provider)} for o in options],
  })
  chosen = next((o for o in options if o["label"] == label), None)
  log.info("connection confirmation %s for %s", "answered" if chosen else "cancelled", service)
  if chosen is None:
    return {"action": "cancel"}
  return {"action": "accept", "content": {request.field: chosen["value"]}}


async def ask_owner_to_grant(
  permission: str,
  *,
  chat_id: str | None,
  service: str,
  provider: str,
  tool: str,
  start_sign_in,
) -> str | None:
  """Ask the owner to grant a missing permission (MCP step-up authorization).

  ``start_sign_in`` is an async callable returning the provider's sign-in URL
  for that permission; the owner's Allow opens it (``start_sign_in`` by this
  card's ``SIGN_IN`` id). The sign-in id when they allowed it, None when not;
  the caller then waits for the sign-in to land (``sign_in_closed`` tells when
  its window closed) and calls ``end_sign_in`` when it stops waiting.
  """
  sign_in_id = secrets.token_urlsafe(12)
  _sign_ins[sign_in_id] = _SignIn(start_sign_in)
  label = None
  try:
    label = await _ask_in_chat(chat_id, {
      "question": _card_text(
        f"Allow the “{permission}” permission for {service}?",
        f"The agent needs it for what it’s doing now. Your other {service} permissions stay as they are.",
      ),
      "options": [
        {"label": ALLOW, "description": f"Opens {provider} to confirm it. The agent continues once it’s granted."},
        {"label": DONT_ALLOW, "description": "The agent continues without it."},
      ],
      SIGN_IN: sign_in_id,
    })
  finally:
    if label != ALLOW:  # declined, unanswered, or the call went away
      _sign_ins.pop(sign_in_id, None)
  log.info("permission step-up %s for %s %s", "allowed" if label == ALLOW else "declined", service, tool)
  return sign_in_id if label == ALLOW else None


def end_sign_in(sign_in_id) -> None:
  if isinstance(sign_in_id, str):
    _sign_ins.pop(sign_in_id, None)


def replay_params(params: dict, state: str, field: str, response: dict) -> dict:
  """The same call, carrying the server's state and the owner's answer."""
  replay = dict(params)
  replay["requestState"] = state
  replay["inputResponses"] = {field: response}
  return replay


def rpc_from_response(body: bytes, content_type: str, rpc_id: object) -> dict | None:
  """Extract the JSON-RPC response object from a JSON or SSE body."""
  candidates: list[str] = []
  if "text/event-stream" in content_type:
    for line in body.decode("utf-8", "replace").splitlines():
      if line.startswith("data:"):
        candidates.append(line[5:].strip())
  else:
    candidates.append(body.decode("utf-8", "replace"))
  for text in candidates:
    try:
      data = json.loads(text)
    except ValueError:
      continue
    if isinstance(data, dict) and data.get("id") == rpc_id and (
      "result" in data or "error" in data
    ):
      return data
  return None
