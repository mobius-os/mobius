"""Files an agent hands to a connection's tool by path instead of typing them out.

An MCP tool that takes a file wants its bytes as base64 in the call, which a
model would have to reproduce character by character. For the tools a managed
service names (``FileInput``, data on the service), Möbius adds a
``filePath`` input beside the base64 one; when a call uses it, the relay
reads that file and puts its exact bytes where the tool expects them. The
service sees the same call it always did.

A path may only name a regular file in the calling chat's own folders: its
uploads, deliverables and media, and its scratch folder. No link is followed,
and no hidden file is read: scratch can hold a helper turn's access tokens in
one (``helper_hosts.TurnEnvFile``). So a mistaken or injected path cannot
attach saved sign-ins, keys or another chat's files.
"""

from __future__ import annotations

import base64
import copy
import mimetypes
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from app.config import get_settings
from app.connection_managers import CallRefused
from app.generated_files import chat_folder, open_regular_file

FILE_PATH = "filePath"
_CHAT_FOLDERS = ("uploads", "deliverables", "media")
# Python's own table, plus common types it leaves to the system's, which the
# image does not have.
_TYPES = mimetypes.MimeTypes()
for _ending, _type in {
  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  ".odt": "application/vnd.oasis.opendocument.text",
  ".ods": "application/vnd.oasis.opendocument.spreadsheet",
  ".odp": "application/vnd.oasis.opendocument.presentation",
  ".epub": "application/epub+zip",
  ".rtf": "application/rtf",
  ".ics": "text/calendar",
  ".webp": "image/webp",
}.items():
  _TYPES.add_type(_type, _ending)


@dataclass(frozen=True)
class FileInput:
  """Where one tool takes a file: its argument names, and how much it takes."""

  content: str              # the base64 bytes
  mime_type: str
  max_bytes: int            # for all of one call's files, which it also holds in memory
  name: str | None = None   # the file's name, when it goes beside the bytes
  items: str | None = None  # the list argument holding the files, if several
  # The argument that keeps the service from converting the file, set unless
  # the call says otherwise: a file sent by path arrives as it is.
  keep_as_is: str | None = None


@dataclass(frozen=True)
class SentFile:
  name: str    # as the recipient sees it
  source: str  # the file's own name
  size: int


class FileRefused(CallRefused):
  """Why a file could not be sent."""


def describe(tool: dict, takes: FileInput) -> dict:
  """``tool`` with the ``filePath`` input added; unchanged if its schema is not
  the shape ``takes`` describes, so a change at the service never breaks it."""
  tool = copy.deepcopy(tool)
  schema = tool.get("inputSchema")
  holder = _file_schema(schema, takes)
  if holder is None:
    return tool
  content = holder["properties"][takes.content]
  if isinstance(content, dict) and isinstance(content.get("description"), str):
    content["description"] = content["description"].removeprefix("Required. ")
  kept = f" It is kept in its own format unless you pass `{takes.keep_as_is}: false`." if takes.keep_as_is else ""
  holder["properties"][FILE_PATH] = {
    "type": "string",
    "description": (
      f"Use this instead of `{takes.content}` to send a file: its absolute path, in this "
      "chat's uploads, deliverables or $TMPDIR (copy it there first if it is elsewhere). "
      f"Möbius reads the file and sends its exact contents; never type a file out in `{takes.content}`."
      f"{kept} At most {_size(takes.max_bytes)} per call."
    ),
  }
  if isinstance(holder.get("required"), list):
    holder["required"] = [name for name in holder["required"] if name != takes.content]
  return tool


def _file_schema(schema: object, takes: FileInput) -> dict | None:
  """The object schema holding the base64 input, following one local ``$ref``."""
  holder = schema
  if takes.items is not None:
    items = _properties(schema).get(takes.items)
    holder = items.get("items") if isinstance(items, dict) else None
    ref = holder.get("$ref") if isinstance(holder, dict) else None
    if isinstance(ref, str):
      definitions = schema.get("$defs")
      name = ref.removeprefix("#/$defs/")
      holder = definitions.get(name) if isinstance(definitions, dict) else None
  return holder if takes.content in _properties(holder) else None


def _properties(schema: object) -> dict:
  properties = schema.get("properties") if isinstance(schema, dict) else None
  return properties if isinstance(properties, dict) else {}


def insert_files(
  arguments: object, takes: FileInput, chat_id: str | None,
) -> tuple[object, list[SentFile]]:
  """``arguments`` with every ``filePath`` replaced by that file's contents,
  and the files sent. Raises ``FileRefused`` before anything is sent."""
  if not isinstance(arguments, dict):
    return arguments, []
  sent: list[SentFile] = []
  if takes.items is None:
    return _insert(arguments, takes, chat_id, sent), sent
  if arguments.get(FILE_PATH):
    # The service might ignore it there, and the message go without its file.
    raise FileRefused(f"{FILE_PATH} belongs inside an entry of {takes.items}.")
  entries = arguments.get(takes.items)
  if not isinstance(entries, list):
    return arguments, []
  filled = [_insert(entry, takes, chat_id, sent) for entry in entries]
  return {**arguments, takes.items: filled}, sent


def _insert(entry: object, takes: FileInput, chat_id: str | None, sent: list[SentFile]) -> object:
  if not isinstance(entry, dict) or FILE_PATH not in entry:
    return entry
  filled = {key: value for key, value in entry.items() if key != FILE_PATH}
  if not entry[FILE_PATH]:  # an engine may fill inputs it does not use with null or ""
    return filled
  if entry.get(takes.content):
    raise FileRefused(f"Pass either {FILE_PATH} or {takes.content}, not both.")
  path = _allowed_path(entry[FILE_PATH], chat_id)
  data = _read(path, takes.max_bytes - sum(file.size for file in sent), takes)
  filled[takes.content] = base64.b64encode(data).decode("ascii")
  name = path.name
  if takes.name is not None:
    name = str(filled.get(takes.name) or name)
    filled[takes.name] = name
  if not filled.get(takes.mime_type):
    filled[takes.mime_type] = _guessed_type(name) or _guessed_type(path.name) or "application/octet-stream"
  if takes.keep_as_is is not None and filled.get(takes.keep_as_is) is None:
    filled[takes.keep_as_is] = True
  sent.append(SentFile(name, path.name, len(data)))
  return filled


def _guessed_type(name: str) -> str | None:
  """The type ``name`` suggests; for a compressed file not that of what is inside it."""
  guessed, compression = _TYPES.guess_type(name)
  return "application/octet-stream" if compression else guessed


def _allowed_path(value: object, chat_id: str | None) -> Path:
  from app.agent_scratch import scratch_path

  if not chat_id:
    raise FileRefused("Files can only be sent from a chat.")
  folder = chat_folder(get_settings().data_dir, chat_id)
  roots = (*(folder / name for name in _CHAT_FOLDERS), scratch_path(chat_id))
  path = Path(value) if isinstance(value, str) and "\x00" not in value else None
  root = next((root for root in roots if path is not None and root in path.parents), None)
  # Hidden names include "..", which would climb out of the folder.
  if root is None or any(part.startswith(".") for part in path.relative_to(root).parts):
    raise FileRefused(
      f"{FILE_PATH} must be the absolute path of a file in this chat's folders: "
      f"{', '.join(map(str, roots))}. Hidden files are not sent. Copy the file there first.",
    )
  return path


def _read(path: Path, limit: int, takes: FileInput) -> bytes:
  try:
    fd, info = open_regular_file(path)
  except OSError as exc:
    raise FileRefused(f"There is no readable file at {path} (links are not followed).") from exc
  with os.fdopen(fd, "rb") as file:
    data = file.read(limit + 1) if info.st_size <= limit else None
  if data is None or len(data) > limit:
    raise FileRefused(
      f"The files are larger than the {_size(takes.max_bytes)} this tool can take in one call.",
    )
  return data


def owner_summary(files: list[SentFile]) -> str:
  """The files, as the owner reads them on the card that approves sending them."""
  lines = []
  for file in files:
    renamed = f", sent from {plain(file.source)}" if file.source != file.name else ""
    lines.append(f"**File:** {plain(file.name)} ({_size(file.size)}{renamed})  ")
  return "\n".join(lines)


def plain(name: str) -> str:
  """A name as one line of code text that reads as it is: it cannot add
  lines or formatting, nor reorder or hide its letters (Unicode Cf)."""
  line = " ".join(name.replace("`", "'").split())
  return f"`{''.join(char for char in line if unicodedata.category(char) != 'Cf')}`"


def _size(size: int) -> str:
  if size < 1024:
    return f"{size} bytes"
  if size < 1024 * 1024:
    return f"{size / 1024:.0f} KB"
  return f"{size / (1024 * 1024):.1f} MB"
