"""The files a shared project's agent gets: those sent with a message it gets.

A chat's uploads folder holds every file anyone attached there: before the
project was shared, to a request the agent must not know of, or not sent yet.
So the project's room (``ProjectRoom``) reads a folder of its own, which links
only the files given to its agent, and the messages it gets list only those."""

from __future__ import annotations

import os
import shutil
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import Any

from app import transcript_rows
from app.chat_message_content import with_upload_list
from app.upload_lifecycle import attachment_names, upload_dir, upload_file


def room_uploads(chat_id: str) -> Path:
  return upload_dir(chat_id).with_name("room-uploads")


def _link(chat_id: str, names: Collection[str]) -> None:
  """Give the room these files; a name that leaves the uploads folder, or whose
  file is gone, gives nothing."""
  for name in names:
    path = upload_file(chat_id, name)
    if path is None:
      continue
    try:
      os.link(path, room_uploads(chat_id) / path.name)
    except (FileExistsError, FileNotFoundError):
      continue


def open_folder(chat_id: str, names: Collection[str]) -> Path:
  """The folder a new turn's room reads, holding exactly these files."""
  folder = room_uploads(chat_id)
  shutil.rmtree(folder, ignore_errors=True)
  folder.mkdir(parents=True)
  _link(chat_id, names)
  return folder


def _given_with(db: Any, chat_id: str, rows: Iterable[dict]) -> set[str]:
  from app.owner_input_requests import answer_for_agent
  return {name for row in rows if row.get("role") == "user"
          for name in attachment_names(answer_for_agent(db, chat_id, row).get("attachments"))}


def given_files(db: Any, chat: Any, *, first: int, cid: str | None) -> set[str]:
  """The files of the messages the agent got, from transcript row ``first`` on
  (``unseen_messages``), and of this turn's own, from the row named ``cid`` on:
  a resumed turn carries rows saved before it."""
  own = transcript_rows.client_message_seq(db, chat, cid) if cid else None
  first = first if own is None else min(first, own)
  return _given_with(db, chat.id, transcript_rows.attachment_bodies(db, chat, first=first))


def text_for_room(
  db: Any, chat_id: str, rows: Iterable[dict], content: str, files: Collection[str],
) -> str:
  """``content``, made of these messages, as the room's agent gets it: without
  the answers it may not know, listing only ``files``."""
  from app.owner_input_requests import answer_for_agent
  for row in rows:
    if row.get("continuation_reason") == "question_answer" and row.get("content"):
      content = content.replace(row["content"], answer_for_agent(db, chat_id, row)["content"])
  return with_upload_list(content, files, room_uploads(chat_id))


def steered_into_room(db: Any, chat_id: str, rows: list[dict], content: str) -> str:
  """What a message sent into a running turn tells the agent; in a shared
  project's room, also gives it the files sent along."""
  from app.project_agent_access import room_runs
  if room_runs(db, chat_id) is None:
    return content
  _link(chat_id, _given_with(db, chat_id, rows))
  files = {path.name for path in room_uploads(chat_id).glob("*")}
  return text_for_room(db, chat_id, rows, content, files)
