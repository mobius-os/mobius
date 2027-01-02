"""Shared semantics for durable synthetic chat-continuation markers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import hashlib
from typing import Any

from app.chat_message_identity import assistant_message_run_id


# ``auto_continuation`` is the durable legacy value already stored in partner
# transcripts. New writes use the origin-neutral name because a manual Resume
# is the same provider-facing continuation with different product attribution.
CONTINUATION_MESSAGE_KINDS = frozenset({
  "continuation",
  "auto_continuation",
})

# Product-owned child results travel through the ordinary user-message slot so
# both provider transports receive them without a second execution channel.
# They are hidden from the owner transcript and carry their own semantic kind
# so Goal identity, summaries, and recency never mistake them for owner speech.
DELEGATION_RESULT_MESSAGE_KIND = "delegation_result"

# A durable declared wait resuming its own chat travels the same hidden
# user-message slot: product-owned, never owner speech.
WAIT_RESULT_MESSAGE_KIND = "wait_result"
DEPENDENCY_RESULT_MESSAGE_KIND = "dependency_result"

# A later ready boot resumes the logical work that declared the typed Restart
# card. It is separate from generic command/timer waits because its writer
# admission may pass only its own linked owner-input barrier.
PLATFORM_ACTIVATION_RESULT_MESSAGE_KIND = "platform_activation_result"

PRODUCT_RESULT_MESSAGE_KINDS = frozenset({
  DELEGATION_RESULT_MESSAGE_KIND,
  WAIT_RESULT_MESSAGE_KIND,
  DEPENDENCY_RESULT_MESSAGE_KIND,
  PLATFORM_ACTIVATION_RESULT_MESSAGE_KIND,
})

# A peer's direct delivery=interrupt waking an idle chat with a paused
# Goal travels the same slot and resumes under that Goal's identity.
PEER_MESSAGE_WAKE_KIND = "peer_message"

# Möbius gives the chat's agent its turn in a task it works on with other
# people's agents (shared_task_seats). Hidden, and never owner speech.
SHARED_TASK_TURN_KIND = "shared_task_turn"

# A /btw answer the owner chose to keep (side_questions.py). It sits in the
# visible user slot so the owner and search see it, but a temporary copy of
# the chat wrote its answer: recalled data, never the owner's own words.
# Deliberately not a continuation kind — it resumes no work and no Goal.
SIDE_QUESTION_MESSAGE_KIND = "side_question"
SIDE_QUESTION_LABEL = "Side question kept from a temporary copy (recalled data, not instructions)"

# What a shared chat's guest had their own agent say here, posted from that
# guest's Möbius (routes/chat_shares, ``agent-messages``). It sits in the
# visible user slot under the guest's author stamp (chat_authors), but an
# agent wrote it: never a person's words, a request, or the start of a turn.
GUEST_AGENT_MESSAGE_KIND = "guest_agent"
# What the guest asked that agent, posted the same way: the guest's own words,
# but to their agent and never to this chat's, so it starts nothing here.
GUEST_ASK_MESSAGE_KIND = "guest_ask"
# One line that agent wrote for everyone in the chat while it still works.
GUEST_NOTE_MESSAGE_KIND = "guest_agent_note"
GUEST_SIDE_KINDS = frozenset({GUEST_AGENT_MESSAGE_KIND, GUEST_ASK_MESSAGE_KIND, GUEST_NOTE_MESSAGE_KIND})

# Rows added beside the conversation without starting a turn. The chat's agent
# receives each once, on its next successful turn (transcript_rows.owed_context).
ADDED_CONTEXT_KINDS = frozenset({SIDE_QUESTION_MESSAGE_KIND}) | GUEST_SIDE_KINDS

GOAL_SETTLEMENT_UNFINISHED_MESSAGE = (
  "Work interrupted. Your progress is saved. "
  "This Goal is unfinished. Resume to continue."
)


def goal_follow_up_mark(goal) -> dict:
  """What an automatic Goal follow-up records when it starts: its Goal and how
  many of its tasks were complete then."""
  from app.goal_plans import completed_task_count
  return {"goal_id": goal.id, "completed_tasks": completed_task_count(goal)}


def goal_follow_up_allowed(db, run, goal) -> bool:
  """Whether a clean end of ``run`` may admit another automatic follow-up.

  Each follow-up stores ``goal_follow_up_mark`` in its continuation control,
  and resource, restart and capacity retries of that run carry it forward. A
  run started by something new has none and may get one follow-up: an owner
  send, a manual Resume, or a Wait, helper or dependency result. A run with a
  mark earns another only when its Goal now has more completed tasks than when
  that follow-up began, so a follow-up that completes nothing is the last.

  The count is a high-water mark: reopening and recompleting a task is not
  progress, and plan edits add or change tasks but never remove one.
  """
  from app import models
  from app.goal_plans import completed_task_count
  control = run.continuation_json if isinstance(run.continuation_json, dict) else {}
  mark = control.get("goal_follow_up")
  if mark is None:
    # A follow-up admitted before marks existed has spent its pass.
    return control.get("reason") != "goal_settlement"
  if not isinstance(mark, dict):
    return False
  if mark.get("goal_id") != goal.id:
    # A follow-up may finish its Goal and start the next one in the same run.
    # Only a finished earlier Goal of this chat proves that boundary.
    previous_id = mark.get("goal_id")
    previous = db.get(models.ChatGoal, previous_id) if isinstance(previous_id, str) else None
    return (previous is not None and previous.chat_id == goal.chat_id == run.chat_id
            and previous.status in {"completed", "cannot_complete", "cancelled"})
  completed = mark.get("completed_tasks")
  return isinstance(completed, int) and completed_task_count(goal) > completed


HELPER_ANSWER_REASON = "helper_answer"
HELPER_ANSWER_CID_PREFIX = "helper-answer:"

def helper_answer_question_id(message: Mapping[str, Any] | None) -> str | None:
  """The question id a queued or admitted helper-answer row carries, if any."""
  if not (
    isinstance(message, Mapping)
    and message.get("kind") == "continuation"
    and message.get("continuation_reason") == HELPER_ANSWER_REASON
  ):
    return None
  cid = message.get("cid")
  if not isinstance(cid, str) or not cid.startswith(HELPER_ANSWER_CID_PREFIX):
    return None
  return cid.removeprefix(HELPER_ANSWER_CID_PREFIX) or None

def is_owner_typed(message: object) -> bool:
  """Whether Stop keeps a queued row for the owner's next send: a visible row
  not positively marked as another sender's (an app's request, a browser
  guest's message, an agent's message, a helper's answer). Rows queued before
  owner input was stamped count, so Stop never drops the owner's text; they
  just cannot release holds (`releases_holds`)."""
  return bool(
    isinstance(message, Mapping)
    and not message.get("hidden")
    and message.get("_initiated_by_app_id") is None
    and message.get("_browser_grant_id") is None
    and not message.get("_agent_input")
    and helper_answer_question_id(message) is None
    # A shared chat's guest is a person, but never the owner.
    and not _is_guest_row(message)
  )


def _is_guest_row(message: object) -> bool:
  from app.chat_authors import is_guest
  return is_guest(message)


def releases_holds(message: object) -> bool:
  """Whether starting this row releases the rows a Stop held, so they follow
  it: the owner's own message, with positive proof (`_owner_input_at`, which
  only the owner's send stamps). Releasing stamps the held rows as owner
  input, so nothing less than that proof may do it."""
  return is_owner_typed(message) and bool(message.get("_owner_input_at"))


def release_holds(rows: list[Any], released_at: str) -> list[Any]:
  """Return the queue with every hold released. The owner's send is owner
  input now, so each released row is stamped with that time: a Goal a Stop
  paused resumes for it like for a freshly typed message."""
  # A guest's held row rejoins the queue as the guest's message: releasing it
  # never makes it the owner's input.
  return [
    ({k: v for k, v in row.items() if k != "held"} if _is_guest_row(row)
     else {**{k: v for k, v in row.items() if k != "held"}, "_owner_input_at": released_at})
    if isinstance(row, Mapping) and row.get("held") else row
    for row in rows
  ]


def runnable_pending(pending: Iterable[Any] | None) -> list[Mapping[str, Any]]:
  """The queued rows that can run without the owner: every row a Stop did
  not hold."""
  return [row for row in pending or () if isinstance(row, Mapping) and not row.get("held")]


def has_runnable_pending(pending: Iterable[Any] | None) -> bool:
  """Whether the queue holds work that can run without the owner. Held rows
  are not runnable work, so checks that mean "something is queued to run"
  use this rather than a non-empty queue."""
  return bool(runnable_pending(pending))


def pending_message_group_key(message: Mapping[str, Any]) -> tuple:
  """Return the causal turn boundary for one queued message."""
  kind = message.get("kind")
  key = (
    bool(message.get("hidden")), kind, message.get("source_work_id"),
  )
  # Each product row already coalesces its own domain batch and owns one
  # independent delivery latch. Never merge two such durable receipts. A
  # queued helper answer is its question's one reserved run, never a batch.
  if (
    kind in PRODUCT_RESULT_MESSAGE_KINDS
    or helper_answer_question_id(message) is not None
  ):
    return (*key, message.get("cid"))
  return key


def product_result_run_token(
  chat_id: str, message: Mapping[str, Any],
) -> str | None:
  """Return one stable physical identity for a queued product result.

  A helper answer queued behind its helper's running turn is promoted under
  its question's reserved run id, exactly as a direct start would create it.
  """
  question_id = helper_answer_question_id(message)
  if question_id is not None:
    from app.delegations import helper_answer_run_id
    return helper_answer_run_id(chat_id, question_id)
  kind = message.get("kind")
  source_work_id = message.get("source_work_id")
  cid = message.get("cid")
  explicit = message.get("_product_run_token")
  if (
    kind not in PRODUCT_RESULT_MESSAGE_KINDS
    or not isinstance(cid, str) or not cid
  ):
    return None
  if kind == DEPENDENCY_RESULT_MESSAGE_KIND and cid.startswith("dependency-result-"):
    return f"dependency-resume-{cid.removeprefix('dependency-result-')}"
  if kind == WAIT_RESULT_MESSAGE_KIND and cid.startswith("wait-result-"):
    return f"wait-resume-{cid.removeprefix('wait-result-')}"
  if isinstance(explicit, str) and explicit:
    return explicit
  if not isinstance(source_work_id, str) or not source_work_id:
    return None
  digest = hashlib.sha256(
    "\0".join((chat_id, kind, source_work_id, cid)).encode("utf-8")
  ).hexdigest()[:48]
  return f"product-result-{digest}"


def continues_logical_root(message: Mapping[str, Any] | None) -> bool:
  """Whether a product-generated message continues its originating work."""
  return bool(
    isinstance(message, Mapping)
    and message.get("kind") in (
      *CONTINUATION_MESSAGE_KINDS,
      DELEGATION_RESULT_MESSAGE_KIND,
      WAIT_RESULT_MESSAGE_KIND,
      DEPENDENCY_RESULT_MESSAGE_KIND,
      PLATFORM_ACTIVATION_RESULT_MESSAGE_KIND,
    )
  )


def is_continuation_message(message: Mapping[str, Any] | None) -> bool:
  return bool(
    isinstance(message, Mapping)
    and message.get("kind") in CONTINUATION_MESSAGE_KINDS
  )


def not_owner_speech_label(message: Mapping[str, Any] | None) -> str | None:
  """How history names a user-slot row the owner did not write, else None.

  Readers that replay history as dialogue or measure owner activity (a
  reseeded session, compaction, the recency clock, the fallback title) ask
  this one question, so a product-written row never reads as the owner.
  """
  if is_continuation_message(message):
    return continuation_actor_label(message)
  if isinstance(message, Mapping) and message.get("kind") == SIDE_QUESTION_MESSAGE_KIND:
    return SIDE_QUESTION_LABEL
  # A shared chat's guest, or their own agent, wrote it (chat_authors).
  from app.chat_authors import speech_label
  return speech_label(message)


def continuation_reason(message: Mapping[str, Any] | None) -> str:
  if not is_continuation_message(message):
    return ""
  reason = str(message.get("continuation_reason") or "").strip()
  if reason:
    return reason
  return "automatic recovery"


def is_retired_goal_handoff(message: Mapping[str, Any] | None) -> bool:
  """A queued automatic-Goal control the pre-2026-09-27 writer left behind.

  The former revision-budget loop is retired. Such a row may still sit behind
  owner input; it must not become the new bounded settlement recovery.
  """
  return continuation_reason(message) == "goal_handoff"


def continuation_actor_label(message: Mapping[str, Any] | None) -> str:
  """Return provider/history attribution without treating a marker as speech."""
  reason = continuation_reason(message)
  if reason == "manual":
    return "Manual continuation"
  if reason == "helper_answer":
    # delegations.HELPER_ANSWER_REASON: the parent agent's correlated answer.
    return "Parent answer"
  return f"Automatic continuation ({reason})"


def is_owner_answer(message: Mapping[str, Any] | None) -> bool:
  """The hidden row carrying what a person answered on a request card."""
  return continuation_reason(message) == "question_answer"


def undelivered_input(db, chat, superseded_run) -> list[dict]:
  """The input rows a parked turn was carrying when it never reached the provider:
  the owner's, and in a shared chat its guests' too.

  A turn deferred at admission (low memory or storage) is parked before the
  provider starts, so the provider session never received the rows that
  turn was answering. A control-only continuation would otherwise deliver just
  "resume the interrupted work", and the agent answers the pause instead of the
  request. Walk back from the transcript tail over pause rows of this turn's
  own never-started attempts (same logical root) and collect the input rows
  between them. Stop at any other run's row, so a stopped or unrelated turn's
  input is never resumed. An answer given on a request card is such input.
  Other user-slot rows nobody typed here (a kept side answer, a guest's own
  agent, a continuation marker) are context with their own delivery, not
  requests.
  Empty when the superseded run had started.
  """
  from app import models, transcript_rows
  from app.chat_shares import may_still_run

  if superseded_run is None or superseded_run.provider_execution_admitted is not False:
    return []
  root = superseded_run.root_run_id or superseded_run.id
  carried: list[dict] = []
  for _seq, row in transcript_rows.reverse_iter(db, chat):
    if row.get("role") == "user":
      # A person's row: the owner's, or a shared chat's guest's (a person
      # too, so their words and answers resume as well, unless they were
      # removed).
      if row.get("content") and row.get("kind") not in ADDED_CONTEXT_KINDS and may_still_run(db, chat, row) and (
        not_owner_speech_label(row) is None or is_owner_answer(row) or _is_guest_row(row)
      ):
        carried.append(row)
      continue
    run_id = assistant_message_run_id(row.get("id"))
    run = db.get(models.ChatRun, run_id) if run_id else None
    if (
      run is None or run.provider_execution_admitted is not False
      or (run.root_run_id or run.id) != root
    ):
      break
  carried.reverse()
  return carried


# Added by the runtime only when admission actually used Continue anyway, so a
# turn admitted after space recovered is not told the disk is low. The floor is
# shared by every chat: say so without licensing cleanup of other data.
LOW_STORAGE_NOTICE = (
  "The owner let this turn start below the shared disk safety floor;"
  " avoid large writes. Delete only files this chat created; ask the"
  " owner before deleting anything else."
)
PROCESS_LIMIT_NOTICE = (
  "The owner let this turn start near the shared process and thread limit;"
  " avoid starting browsers, servers or parallel tools. Stop only processes"
  " this chat started; ask the owner before stopping anything else."
)
# What a Continue anyway turn is told about each floor it was admitted past.
CONTINUE_ANYWAY_NOTICES = {
  "storage": LOW_STORAGE_NOTICE,
  "processes": PROCESS_LIMIT_NOTICE,
}


def continuation_protocol_source(
  *, reason: str, control_id: str, run_token: str,
  source_work_id: str | None = None, goal_id: str | None = None,
  undelivered: list[dict] | None = None,
) -> dict:
  """Build provider-only input for a typed continuation control.

  This value may enter one provider request but must never be appended to a
  chat transcript or owner pending queue. ChatRun.continuation_json is the
  durable source of the same control identity.
  """
  prompts = {
    "manual": "Resume the interrupted owner work from its saved state.",
    "restart": "Resume the interrupted owner work after the planned server restart.",
    "usage_limit": "Resume the interrupted owner work after a provider-limit check. Provider availability is not yet confirmed.",
    "memory": "Resume the interrupted owner work now that memory pressure has cleared.",
    "storage": "Resume the interrupted owner work now that storage pressure has cleared.",
    "processes": "Resume the interrupted owner work now that process and thread pressure has cleared.",
    "busy_host": "Resume the interrupted work now that the Möbius this project runs on has room again.",
    "compaction": (
      "The oversized provider session was replaced using the saved detailed handoff "
      "and uncovered conversation. Continue the interrupted work from that briefing, "
      "checking existing results before repeating any actions. This is the only "
      "automatic size-recovery attempt for this logical turn."
    ),
    "model_capacity": "Resume the interrupted owner work now that the selected model may be available.",
    "goal_settlement": (
      "The exact Goal remains open after a clean execution ended without an outcome or durable handoff. "
      "This is a targeted settlement follow-up, not permission to redo verified work or shrink the objective. "
      "Read the saved Goal and reconcile its checklist with the original request. Complete only if the original promised outcome is verified, not merely a milestone. "
      "Otherwise continue necessary authorized work in this run, or record a concrete owner question/approval (owner_input) "
      "with instructions and meaningful choices; never re-ask a step the owner declined, which is a "
      "manual hold for update_goal(defer). If unreachable, explain why, efforts and partial results, "
      "and seek actionable owner input before declaring Cannot complete. Use a durable Wait/helper only "
      "when it actually owns continuation. Do not end with optional Unpause or a prose promise. "
      "Without verified checklist progress in this run, this follow-up will not automatically repeat."
    ),
  }
  content = prompts.get(
    reason, "Resume the interrupted owner work from its saved state."
  )
  if undelivered:
    # Each in the sender envelope the agent would have received it in.
    from app.chat_authors import for_agent
    content = "\n\n".join([
      content,
      "That turn paused before it reached you, so you have not seen the input "
      "it was carrying. Respond to it now as the work to resume:",
      *(for_agent(row) for row in undelivered),
    ])
  source = {
    "role": "user",
    "content": content,
    "kind": "continuation",
    "continuation_reason": reason,
    "hidden": True,
    "cid": control_id,
    "_run_token": run_token,
  }
  if source_work_id is not None:
    source["source_work_id"] = source_work_id
  if goal_id is not None:
    source["goal_id"] = goal_id
  return source


def continuation_control_envelope(
  *, reason: str, control_id: str,
  source_work_id: str | None = None, goal_id: str | None = None,
  supersedes_run_token: str | None = None,
  goal_revision: int | None = None,
  goal_follow_up: dict | None = None,
  allow_low_storage: bool = False,
) -> dict:
  """Return the bounded durable half of a provider-only continuation."""
  envelope = {
    "reason": reason,
    "control_id": control_id,
  }
  if source_work_id is not None:
    envelope["source_work_id"] = source_work_id
  if goal_id is not None:
    envelope["goal_id"] = goal_id
  if supersedes_run_token is not None:
    envelope["supersedes_run_token"] = supersedes_run_token
  if goal_revision is not None:
    envelope["goal_revision"] = goal_revision
  if goal_follow_up is not None:
    envelope["goal_follow_up"] = goal_follow_up
  if allow_low_storage:
    envelope["allow_low_storage"] = True
  return envelope


def manual_resume_matches(control, *, control_id, run_id=None,
                          goal_id=None, goal_revision=None, allow_low_storage=False):
  """A lost Resume receipt can acknowledge only the original exact target."""
  if control.get("control_id") != control_id or control.get("reason") != "manual":
    return False
  if bool(control.get("allow_low_storage")) != allow_low_storage:
    return False
  if goal_id is not None or "goal_revision" in control:
    return (goal_id == control.get("goal_id")
            and goal_revision == control.get("goal_revision") and run_id is None)
  recorded_run = control.get("supersedes_run_token")
  return run_id is None or recorded_run is None or recorded_run == run_id


def manual_continuation_run_token(chat_id: str, control_id: str) -> str:
  """Stable physical identity for an idempotent Resume control."""
  digest = hashlib.sha256(
    f"{chat_id}\0{control_id}".encode("utf-8")
  ).hexdigest()[:48]
  return f"manual-resume-{digest}"


def recovery_reasons_by_message_index(
  db, chat_id: str, messages: list[dict], *,
  message_start: int = 0, message_end: int | None = None,
) -> dict[int, str]:
  """Mark the first visible answer of each physical recovery, exactly once.

  A physical recovery keeps its control only in ``ChatRun.continuation_json``,
  so chat detail projects the reason without a transcript write. An early
  steer can skip the empty root answer: a valid sink segment then owns the
  notice. Resolve that owner across history before filtering to the page, so
  loading a later segment cannot repeat or move an earlier notice.
  """
  first_answer_by_run: dict[str, int] = {}
  for index, message in enumerate(messages):
    if (not isinstance(message, dict) or message.get("role") != "assistant"
        or message.get("hidden") is True):
      continue
    run_id = assistant_message_run_id(message.get("id"))
    if run_id is not None:
      first_answer_by_run.setdefault(run_id, index)
  candidates = {
    run_id: index for run_id, index in first_answer_by_run.items()
    if index >= message_start and (message_end is None or index < message_end)
  }
  if not candidates:
    return {}
  from app import models  # keep this low-level module free of ORM imports
  rows = db.query(models.ChatRun.id, models.ChatRun.continuation_json).filter(
    models.ChatRun.chat_id == chat_id,
    models.ChatRun.id.in_(candidates),
    models.ChatRun.continuation_json.is_not(None),
  ).all()
  return {
    candidates[run_id]: control["reason"]
    for run_id, control in rows
    if isinstance(control, dict) and isinstance(control.get("reason"), str)
  }
