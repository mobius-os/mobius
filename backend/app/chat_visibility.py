"""Shared owner-drawer visibility policy for chats.

The drawer list and every derived view of that list (notably full-text search)
must use one predicate. Keeping the legacy JSON coercion here also makes old
text-backed rows behave identically at every caller.
"""

import json

from sqlalchemy.orm import object_session

from app import models


def coerce_agent_settings(raw) -> dict:
  """Return a fresh dict from a dict or legacy JSON string; otherwise empty."""
  if raw is None:
    return {}
  if isinstance(raw, dict):
    return dict(raw)
  if isinstance(raw, str):
    try:
      parsed = json.loads(raw)
      return dict(parsed) if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
      return {}
  return {}


def visible_in_owner_drawer(chat: models.Chat) -> bool:
  """Whether an active chat belongs in the owner's primary chat history.

  This is the chat's stored place. The drawer list additionally surfaces a
  hidden chat while it waits on the owner (`listed_in_owner_drawer`); that is
  a projection, so search and provider switching keep reading this predicate.
  """
  settings = coerce_agent_settings(chat.agent_settings_json)
  # Explicit drawer_hidden wins in either direction. Autopilot follow-up chats
  # use it to become visible while an escalation awaits the owner: escalation
  # is ledger attention, not an owner-input card, so the waiting projection
  # below does not cover it.
  hidden = settings.get("drawer_hidden")
  if hidden is not None:
    return not bool(hidden)
  if chat.created_by_app_id is None:
    return True
  return settings.get("owner_visible") is True


def listed_in_owner_drawer(chat: models.Chat, *, waiting_on_owner: bool) -> bool:
  """Whether the owner's drawer list shows this chat right now.

  A chat waiting on its owner (an open question, approval or restart card, or
  a pending secure input) is listed even when it is normally hidden, so a
  background or app chat can never ask a question nobody can find. It returns
  to its stored place once nothing waits; no stored flag changes. Archived
  chats are always listed and stay under Archived while they wait; the drawer
  marks that tab instead. Helper chats ask their parent, never the owner, so they
  stay hidden.
  """
  return waiting_on_owner or visible_in_owner_drawer(chat)


def provider_switch_allowed(chat: models.Chat) -> bool:
  """Whether the provider picker may move this chat (and condense it).

  Hidden chats are autonomous execution records (app work, delegations, or
  background follow-ups) whose provider is fixed when the record is created.
  A chat becomes switchable only while the same durable visibility policy puts
  it in the owner's drawer, or when it is a project member's own chat: hidden
  only from the owner, it is a conversation its author drives, so its provider
  is theirs to choose, among the models of whoever pays for it (their own
  subscription for a member by @handle, ``project_guest_chats.pays_own_way``;
  the owner's for a member by link). So is the owner's own agent in a chat
  shared with her: its chat shows inside that one (``own_agent_chats``).
  Keeping this predicate beside drawer visibility gives every route and the
  writer's final commit gate one answer.
  """
  if visible_in_owner_drawer(chat):
    return True
  from app import own_agent_chats, project_guest_chats
  db = object_session(chat)
  return db is not None and (
    project_guest_chats.member_of(db, chat.id) is not None
    or own_agent_chats.shared_chat_of(db, chat.id) is not None
  )
