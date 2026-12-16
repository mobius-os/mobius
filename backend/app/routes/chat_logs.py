"""Gated, redacted chat-log read API for mini-apps (capability B).

Design §2. A permission-gated, `summary`-only surface that hands an app
a SERVER-SIDE structurally redacted view of the owner's chats. Distinct
from `/api/chats/*`, which stays owner-only and returns raw rows: this
surface is the ONE place an app token may read other chats, and it never
returns the raw transcript.

Gating (design §2):
  - Owner tokens always pass (the permission map governs apps).
  - App tokens need `App.chat_log_access >= 'summary'`, read from the
    App row at request time via `deps.require_app_permission` — flipping
    the column revokes on the next request, no JWT rotation.
  - Recoverable deleted chats require the explicit
    `summary_with_deleted` tier and an `include_deleted=true` request.
  - Every readable tier serves the same structurally redacted summary view.

Each chat also carries its live state as the owner's drawer shows it:
`running`, `waiting` (durable automatic work) and `open_requests`, the
identities (`id`, `kind`, `revision`) of the saved requests it has shown its
owner. A secure-input card raised live by a running chat is not saved, so it
is not among them. Identities only: a request's prompt, options, context,
answer and a secret's labels never leave through here.

Read-only. No mutation endpoints. Every app-initiated read is written to
the activity log (which app, which scope, when) so the owner can audit
who looked at what — closing the B↔C loop in the design.
"""

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, selectinload

from app import activity, chat_log_redaction as redact, models, project_guest_chats, transcript_rows
from app.owner_input_requests import open_request_identities
from app.routes.chats import live_chat_states
from app.chat_transcript import materialized_messages
from app.database import get_db
from app.deps import Principal, get_principal, require_app_permission
from app.resource_access import get_active_chat_or_404
from app.timeutil import SOFT_DELETE_TTL, now_naive_utc

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat-logs", tags=["chat-logs"])

# Page-size ceiling for the list view. Bounds the response and the
# redaction work per request; the caller pages with `cursor`.
_MAX_LIMIT = 100


def _gate_summary(
  principal: Principal,
  db: Session,
  *,
  include_deleted: bool = False,
) -> None:
  """Require the live app permission for the requested lifecycle scope."""
  require_app_permission(principal, "chat_log_access", "summary", db)
  if include_deleted:
    require_app_permission(
      principal, "chat_log_access", "summary_with_deleted", db,
    )


def _iso(dt) -> str | None:
  return dt.isoformat() if dt else None


def _live_states(db: Session, chats: list[models.Chat]) -> dict[str, dict]:
  """Each chat's `running`, `waiting` and `open_requests`, read for all of
  them at once by the same projections the owner's drawer and chat use.

  A deleted chat asks nothing and does nothing: deletion stops its work but
  leaves an ordinary shown request open, which the owner can no longer reach.
  """
  active = [chat for chat in chats if chat.deleted_at is None]
  states = live_chat_states(db, active)
  requests = open_request_identities(db, active)
  return {
    chat.id: {**states[chat.id], "open_requests": requests[chat.id]}
    if chat.deleted_at is None
    else {"running": False, "waiting": False, "open_requests": []}
    for chat in chats
  }


def _load_page(db: Session, chat_ids: list[str]) -> list[models.Chat]:
  """The page's chats in listing order, with their live reply overlays loaded
  in one query rather than one lazy load per chat. A chat purged since the id
  query is simply absent."""
  chats = {
    chat.id: chat
    for chat in db.query(models.Chat)
    .options(selectinload(models.Chat.live_snapshot))
    .filter(models.Chat.id.in_(chat_ids))
  }
  return [chats[chat_id] for chat_id in chat_ids if chat_id in chats]


@router.get("")
def list_chat_logs(
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
  limit: int = Query(default=20, ge=1, le=_MAX_LIMIT),
  cursor: int = Query(default=0, ge=0),
  before_recency: datetime | None = Query(default=None),
  before_id: str | None = Query(default=None),
  include_deleted: bool = Query(default=False),
  ids: list[str] | None = Query(default=None),
):
  """Paginated list of chats as redacted summaries.

  Each entry: id, scrubbed title, created_at, updated_at, message_count
  (post-redaction visible count), and a short redacted excerpt. Ordered
  newest-activity first. Legacy callers may page with the 0-based `cursor`.
  Durable consumers should instead pass the returned `next_before` pair as
  `before_recency` + `before_id`; that keyset cannot skip a chat merely because
  a newer chat arrived between requests.

  Soft-deleted chats remain excluded by default. A caller with the explicit
  higher tier may request chats still inside their seven-day recovery window.

  Each entry also carries `running`, `waiting` and `open_requests` (see the
  module docstring), so an app can tell when a chat stopped asking.

  `ids` (repeatable, at most `_MAX_LIMIT`) narrows the answer to those chats,
  all of them in one unpaged answer in the same order, to refresh known rows
  cheaply; it takes no `cursor` or `before_*`. A named chat missing from the
  answer is deleted or not readable here.
  """
  _gate_summary(principal, db, include_deleted=include_deleted)
  if ids is not None:
    if len(ids) > _MAX_LIMIT:
      raise HTTPException(
        status_code=422, detail=f"At most {_MAX_LIMIT} chat ids per request.",
      )
    if cursor or before_recency is not None or before_id is not None:
      raise HTTPException(
        status_code=422, detail="ids cannot be combined with pagination",
      )
    ids = list(dict.fromkeys(ids))
    limit = max(len(ids), 1)

  # Recency means "last real activity", same as the owner's drawer
  # (routes/chats.py). updated_at also moves on non-activity writes —
  # a backfill migration once bumped it for 312 historical chats and
  # scrambled this listing — so activity_at leads and updated_at is
  # only the fallback for rows that predate the column.
  # id breaks timestamp ties so offset pagination is deterministic —
  # equal keys with unspecified order can duplicate or drop rows
  # across pages.
  activity_recency = func.coalesce(
    models.Chat.activity_at, models.Chat.updated_at,
  )
  # Deletion is itself the lifecycle event a durable consumer must discover.
  # Without it, deleting an old already-processed chat would leave it behind
  # the caller's keyset marker forever.
  recency = (
    func.coalesce(models.Chat.deleted_at, activity_recency)
    if include_deleted
    else activity_recency
  )
  if (before_recency is None) != (before_id is None):
    raise HTTPException(
      status_code=422,
      detail="before_recency and before_id must be supplied together",
    )
  if before_recency is not None and cursor:
    raise HTTPException(
      status_code=422,
      detail="cursor cannot be combined with keyset pagination",
    )
  if before_recency is not None and before_recency.tzinfo is not None:
    before_recency = before_recency.astimezone(UTC).replace(tzinfo=None)

  # Pin one snapshot before the id query so it and _load_page read the same
  # data: next_before is built from the loaded rows, and a different snapshot
  # could repeat rows on the next keyset page or list a just-deleted chat.
  transcript_rows.pin_read_snapshot(db)

  # Page over ids alone: every column of this query is in the drawer's
  # covering index. Selecting whole chats here made SQLite fetch every live
  # chat's row, and with it that chat's inline legacy transcript, before it
  # could sort and cut the page (a cold page cache held one request for
  # seconds). Only the page's own chats are loaded below.
  # A project member's own chats are theirs alone (project_guest_chats).
  base = project_guest_chats.exclude(db.query(models.Chat.id))
  if include_deleted:
    cutoff = now_naive_utc() - SOFT_DELETE_TTL
    base = base.filter(or_(
      models.Chat.deleted_at.is_(None),
      models.Chat.deleted_at >= cutoff,
    ))
  else:
    base = base.filter(models.Chat.deleted_at.is_(None))
  if ids is not None:
    base = base.filter(models.Chat.id.in_(ids))
  if before_recency is not None and before_id is not None:
    base = base.filter(or_(
      recency < before_recency,
      and_(recency == before_recency, models.Chat.id < before_id),
    ))
  base = base.order_by(recency.desc(), models.Chat.id.desc())
  if before_recency is None:
    base = base.offset(cursor)
  page_ids = [chat_id for (chat_id,) in base.limit(limit + 1)]
  has_more = len(page_ids) > limit
  rows = _load_page(db, page_ids[:limit])
  live = _live_states(db, rows)

  items = []
  for c in rows:
    preview = redact.list_preview(materialized_messages(c))
    items.append({
      "id": c.id,
      # Title is derived from the first user message → scrub it like
      # any other surviving text (design §2 explicitly calls this out).
      "title": redact.scrub_secrets(c.title or ""),
      "created_at": _iso(c.created_at),
      "updated_at": _iso(c.updated_at),
      "recency_at": _iso(
        c.deleted_at if include_deleted and c.deleted_at
        else c.activity_at or c.updated_at
      ),
      "deleted_at": _iso(c.deleted_at),
      "message_count": preview.message_count,
      "excerpt": preview.excerpt,
      **live[c.id],
    })

  if principal.app_id is not None:
    activity.log_event(
      "chat_log_read",
      app_id=principal.app_id,
      scope="list",
      count=len(items),
      include_deleted=include_deleted,
      asserted=False,  # platform-authored audit event, not app-asserted
    )

  next_cursor = (
    cursor + limit if has_more and before_recency is None else None
  )
  next_before = None
  if has_more and rows:
    last = rows[-1]
    next_before = {
      # Must be the exact expression used by ORDER BY above. A deletion can
      # make an old chat newest; returning its old activity timestamp here
      # would jump the following request past every row between those dates.
      "recency_at": _iso(
        last.deleted_at if include_deleted and last.deleted_at
        else last.activity_at or last.updated_at
      ),
      "id": last.id,
    }
  return {
    "items": items,
    "next_cursor": next_cursor,
    "next_before": next_before,
  }


@router.get("/{chat_id}")
def get_chat_log(
  chat_id: str,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
  include_deleted: bool = Query(default=False),
):
  """One chat as a redacted summary: whitelisted {role, text} messages.

  Newest-`MAX_MESSAGES_PER_CHAT` slice, each text truncated and
  secret-scrubbed (chat_log_redaction.redact_messages). Tool / thinking /
  question / error blocks, attachments, hidden + pending messages, and
  the fs-path augmentation are all stripped server-side. It carries the same
  `running`, `waiting` and `open_requests` as a list entry. Soft-deleted chats
  require both the higher permission and an explicit request, and remain
  readable only during their recovery window.
  """
  _gate_summary(principal, db, include_deleted=include_deleted)
  transcript_rows.pin_read_snapshot(db)

  if include_deleted:
    cutoff = now_naive_utc() - SOFT_DELETE_TTL
    chat = project_guest_chats.exclude(db.query(models.Chat)).filter(
      models.Chat.id == chat_id,
      or_(
        models.Chat.deleted_at.is_(None),
        models.Chat.deleted_at >= cutoff,
      ),
    ).first()
    if chat is None:
      raise HTTPException(status_code=404, detail="Chat not found")
  else:
    chat = get_active_chat_or_404(db, chat_id)
  messages = redact.redact_messages(materialized_messages(chat))

  if principal.app_id is not None:
    activity.log_event(
      "chat_log_read",
      app_id=principal.app_id,
      scope="chat",
      chat_id=chat_id,
      count=len(messages),
      include_deleted=include_deleted,
      asserted=False,
    )

  return {
    "id": chat.id,
    "title": redact.scrub_secrets(chat.title or ""),
    "created_at": _iso(chat.created_at),
    "updated_at": _iso(chat.updated_at),
    "deleted_at": _iso(chat.deleted_at),
    "tier": "summary",
    **_live_states(db, [chat])[chat.id],
    "messages": messages,
  }
