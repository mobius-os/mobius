"""A task the agents in a shared chat work on together.

In a chat the owner shared (``chat_shares``), she or a guest with a Möbius of
their own can give one message to all their agents. Every other person is
asked first, for that task alone, on their own Möbius; whoever says yes, their
agent takes turns with the others, one at a time, in the chat where everyone
reads along. This module is the chat's side, on the owner's Möbius: who is in,
whose turn it is, and when it ends. It starts no agent. Each person's own
Möbius does that for theirs (``shared_task_seats``) and says here when the
turn is over.

It ends (``ENDINGS``) once every agent in a row had nothing to add, after
``MAX_TURNS``, when anyone in it stops it, when nobody else joins, or when the
agent whose turn it is stopped getting on (``QUIET_S``).
"""
from __future__ import annotations

import threading
from datetime import timedelta

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app import chat_authors, chat_shares, models
from app.timeutil import now_naive_utc

OWNER = "owner"
MAX_TURNS = 10
MAX_TASK_CHARS = 4_000
# The agent whose turn it is gets on, asks its person, or could not go on.
DOING = frozenset({"working", "asking", "stuck"})
# How long a turn may stand still, or its Möbius stay silent.
QUIET_S = 900
# How long the chat says how the last one ended.
SHOWN_S = 600
ENDINGS = frozenset({"done", "limit", "stopped", "alone", "stuck", "away"})

_changing = threading.Lock()


class Refused(Exception):
  """A task that cannot start, in words for the person who gave it."""


def _people(db: Session, chat_id: str) -> list[dict]:
  """Everyone here with an agent of their own: the owner, and the guests whose
  own Möbius joined (someone in by a link has none)."""
  share = db.get(models.ChatShare, chat_id)
  if share is None:
    return []
  owner = chat_authors.clean_handle(share.owner_handle) or chat_authors.OWNER_FALLBACK_HANDLE
  return [{"key": OWNER, "handle": owner}] + [
    {"key": member.id, "handle": chat_authors.clean_handle(member.handle) or "a guest"}
    for member in chat_shares.live_members(db, chat_id)
    if member.kind == "handle" and chat_shares.person_state(db, member) == "joined"
  ]


def possible(db: Session, chat_id: str) -> bool:
  return len(_people(db, chat_id)) > 1


def _end(row: models.SharedTask, ending: str, by: str | None = None) -> None:
  row.ended_at, row.ending, row.ended_by = now_naive_utc(), ending, by
  row.turn_key = row.doing = None


def _give(row: models.SharedTask, key: str) -> None:
  row.turn_key, row.doing = key, "working"
  row.moved_at = row.seen_at = now_naive_utc()


def _person(row: models.SharedTask, key: str | None) -> dict | None:
  return next((person for person in row.people_json if person["key"] == key), None)


def _next(row: models.SharedTask, person: dict) -> None:
  if row.number >= MAX_TURNS:
    return _end(row, "limit")
  row.number += 1
  return _give(row, person["key"])


def _alone(row: models.SharedTask) -> bool:
  return sum(person["state"] != "out" for person in row.people_json) < 2


def _pass_on(row: models.SharedTask) -> None:
  """After a turn: the next agent that is in, the end, or a wait for a yes."""
  people = row.people_json
  joined = [person for person in people if person["state"] == "in"]
  if _alone(row):
    return _end(row, "alone", next((person["handle"] for person in people if person["state"] == "out"), None))
  at = next((n for n, person in enumerate(people) if person["key"] == row.turn_key), -1)
  after = next((person for person in people[at + 1:] + people[:at] if person["state"] == "in"), None)
  finished = all(person["done"] for person in joined)
  if after is None or finished:
    if finished and len(joined) == len([person for person in people if person["state"] != "out"]):
      return _end(row, "done")
    row.turn_key = row.doing = None  # until someone asked says yes
    return None
  return _next(row, after)


def _brought_up_to_date(db: Session, chat_id: str) -> models.SharedTask | None:
  """The chat's task, after what changed around it: someone in it left, or the
  turn stood still for too long. The caller commits."""
  row = db.get(models.SharedTask, chat_id, populate_existing=True)
  if row is None or row.ended_at is not None:
    return row
  here = {person["key"] for person in _people(db, chat_id)}
  gone = [person for person in row.people_json if person["key"] not in here and person["state"] != "out"]
  for person in gone:
    person["state"] = "out"
    flag_modified(row, "people_json")
  if _alone(row) or any(person["key"] == row.turn_key for person in gone):
    _pass_on(row)
  quiet = now_naive_utc() - timedelta(seconds=QUIET_S)
  if row.ended_at is None and row.turn_key and row.moved_at < quiet:
    _end(row, "away" if row.seen_at < quiet else "stuck", _person(row, row.turn_key)["handle"])
  return row


def start(db: Session, chat_id: str, *, task_id: str, key: str, task: str) -> dict:
  """Begin one, given by the person ``key``, whose agent has the first turn.
  Starting it again with the same id answers with it as it stands."""
  with _changing:
    held = _brought_up_to_date(db, chat_id)
    if held is not None and held.id == task_id:
      return _view(db, chat_id, held, key)
    if held is not None and held.ended_at is None:
      raise Refused("The agents here already work on something together. Stop that first.")
    people = _people(db, chat_id)
    giver = next((person for person in people if person["key"] == key), None)
    if giver is None or len(people) < 2:
      raise Refused("Nobody else in this chat has an agent of their own yet.")
    if held is not None:
      db.delete(held)
      db.flush()
    row = models.SharedTask(
      chat_id=chat_id, id=task_id, task=task[:MAX_TASK_CHARS], given_by=giver["handle"], number=1,
      people_json=[{**person, "state": "in" if person is giver else "asked", "done": False} for person in people],
    )
    _give(row, key)
    db.add(row)
    db.commit()
    return _view(db, chat_id, row, key)


def _change(db: Session, chat_id: str, task_id: str, key: str, change) -> dict:
  """Apply ``change(row, person)`` while the task still runs and ``key`` is in
  it, and answer with it as it stands."""
  with _changing:
    row = _brought_up_to_date(db, chat_id)
    if row is not None and row.id == task_id and row.ended_at is None:
      person = _person(row, key)
      if person is not None:
        change(row, person)
        flag_modified(row, "people_json")
    db.commit()
    return _view(db, chat_id, row if row is not None and row.id == task_id else None, key)


def answer(db: Session, chat_id: str, task_id: str, key: str, yes: bool) -> dict:
  """The person said whether their own agent joins."""
  def change(row, person):
    if person["state"] != "asked":
      return
    person["state"] = "in" if yes else "out"
    if yes and row.turn_key is None:
      _next(row, person)
    elif _alone(row) or row.turn_key is None:
      _pass_on(row)
  return _change(db, chat_id, task_id, key, change)


def over(db: Session, chat_id: str, task_id: str, key: str, number: int, done: bool) -> dict:
  """The turn ``number`` of this person's agent is over; ``done`` says it has
  nothing to add. Said again, it changes nothing."""
  def change(row, person):
    if row.turn_key != key or row.number != number:
      return
    if not done:
      # It added something, so the others look at it again.
      for other in row.people_json:
        other["done"] = False
    person["done"] = done
    _pass_on(row)
  return _change(db, chat_id, task_id, key, change)


def look(db: Session, chat_id: str, key: str, *, task_id: str | None = None, doing: str | None = None) -> dict:
  """The task as it stands for ``key``. Their Möbius says with ``task_id`` and
  what their agent is ``doing`` in its turn, once it began, which keeps the turn
  alive while it gets on or waits for its person."""
  with _changing:
    row = _brought_up_to_date(db, chat_id)
    if row is not None and row.ended_at is None and row.id == task_id and row.turn_key == key:
      row.seen_at = now_naive_utc()
      if doing in DOING:
        row.doing = doing
        if doing != "stuck":
          row.moved_at = row.seen_at
    db.commit()
    return _view(db, chat_id, row, key)


def stop(db: Session, chat_id: str, task_id: str, key: str) -> dict:
  """Anyone in the chat may stop it."""
  with _changing:
    row = _brought_up_to_date(db, chat_id)
    if row is not None and row.id == task_id and row.ended_at is None:
      member = db.get(models.ChatShareMember, key) if key != OWNER else None
      by = _person(row, key)
      _end(row, "stopped", by["handle"] if by else member and chat_authors.clean_handle(member.handle))
    db.commit()
    return _view(db, chat_id, row, key)


def drop(db: Session, chat_id: str, task_id: str) -> None:
  """Forget one whose first message was never taken."""
  with _changing:
    db.query(models.SharedTask).filter_by(chat_id=chat_id, id=task_id).delete()
    db.commit()


def _view(db: Session, chat_id: str, row: models.SharedTask | None, key: str) -> dict:
  """What ``key`` is told: only what everyone in the chat may know. ``can``
  says whether there is anyone to work with."""
  can = possible(db, chat_id)
  if row is None or (row.ended_at is not None and row.ended_at < now_naive_utc() - timedelta(seconds=SHOWN_S)):
    return {"can": can, "task": None}
  mine, turn = _person(row, key), _person(row, row.turn_key)
  return {"can": can, "task": {
    "id": row.id, "task": row.task, "by": row.given_by, "number": row.number, "limit": MAX_TURNS,
    "people": [{"handle": person["handle"], "state": person["state"]} for person in row.people_json],
    "turn": {"handle": turn["handle"], "doing": row.doing} if turn else None,
    "you": mine["state"] if mine else None, "your_turn": mine is not None and row.turn_key == key,
    "ending": row.ending, "ended_by": row.ended_by,
  }}
