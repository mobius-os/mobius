"""Chat-owned snapshots of the images a Codex agent views.

Codex's native image viewer reports only a path, and a path (often under the
global ``/tmp``) is mutable and shared, so it cannot prove which bytes the
model saw. Codex does record that proof: the view call's output, holding the
exact image it sent to the model (after its own downscaling), is appended to
the thread's rollout. That record is written after the view item completes and
before the turn completes, so the runner binds a turn's views once the turn
ends. It reads only the rollout lines this turn appended, stores each view's
recorded image under the viewing chat's media as an immutable
content-addressed snapshot, and the owner's preview serves that snapshot.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from app.codex_rollouts import rollout_paths

_SIGNATURES = (
  (b"\x89PNG\r\n\x1a\n", "image/png"),
  (b"\xff\xd8\xff", "image/jpeg"),
  (b"GIF87a", "image/gif"),
  (b"GIF89a", "image/gif"),
)
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
SNAPSHOT_NAME = re.compile(r"^viewed-[0-9a-f]{64}\.(?:png|jpg|gif|webp)$")
_DATA_URL = re.compile(r"^data:(image/[a-z]+);base64,")
# Skip prompts, reasoning and prose. Code mode records the view and the
# model-bound image on different events inside the enclosing exec call.
_VIEW_RECORD = re.compile(rb'"(?:(?:function_call|custom_tool_call)(?:_output)?|item_completed)"')


def image_type(data: bytes) -> str | None:
  """The raster type the bytes really are, never the type a name claims."""
  for signature, mime in _SIGNATURES:
    if data.startswith(signature):
      return mime
  if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
    return "image/webp"
  return None


def snapshot_name(data: bytes, mime: str) -> str:
  return f"viewed-{hashlib.sha256(data).hexdigest()}.{_EXTENSIONS[mime]}"


def chat_media_dir(data_dir: str | os.PathLike, chat_id: str) -> Path:
  return Path(data_dir) / "chats" / chat_id / "media"


def store_snapshot(media_dir: Path, data: bytes, mime: str) -> str:
  """Publish the bytes once under their digest; an existing name is the same image.

  The temporary file is linked into place, so a reader never observes a
  partial snapshot and no writer can replace a published one.
  """
  name = snapshot_name(data, mime)
  media_dir.mkdir(parents=True, exist_ok=True)
  target = media_dir / name
  if target.is_file():
    return name
  temporary = media_dir / f".{name}.{os.getpid()}.tmp"
  try:
    with open(temporary, "xb") as handle:
      handle.write(data)
    try:
      os.link(temporary, target)
    except FileExistsError:
      pass
  finally:
    temporary.unlink(missing_ok=True)
  return name


def rollout_path(codex_home: str | os.PathLike, thread_id: str) -> Path | None:
  """The thread's one live rollout; several bind nothing, since none is provably it."""
  matches = rollout_paths(codex_home, thread_id)
  return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class TurnMark:
  """Where one turn's records begin in its thread's rollout.

  A thread's first turn may create the rollout, so a missing file marks the
  start of the file it later becomes. Otherwise the mark remembers the file's
  identity and the bytes just before the offset: a rollout replaced or
  truncated and regrown since the mark fails that check, because its lines
  past the offset cannot be attributed to this turn.
  """
  codex_home: str
  thread_id: str
  path: Path | None
  offset: int
  file_id: tuple[int, int] | None = None
  prefix_digest: str = ""

  @classmethod
  def capture(cls, codex_home: str | os.PathLike, thread_id: str) -> "TurnMark":
    path = rollout_path(codex_home, thread_id)
    if path is not None:
      try:
        with open(path, "rb") as handle:
          stat = os.fstat(handle.fileno())
          return cls(
            str(codex_home), thread_id, path, stat.st_size,
            (stat.st_dev, stat.st_ino), _prefix_digest(handle, stat.st_size),
          )
      except OSError:
        pass
    return cls(str(codex_home), thread_id, None, 0)

  def turn_records(self) -> Iterable[bytes]:
    """This turn's call boundaries, completions and outputs only."""
    path = self.path or rollout_path(self.codex_home, self.thread_id)
    if path is None:
      return
    with open(path, "rb") as handle:
      if self.path is not None:
        stat = os.fstat(handle.fileno())
        if (
          (stat.st_dev, stat.st_ino) != self.file_id
          or stat.st_size < self.offset
          or _prefix_digest(handle, self.offset) != self.prefix_digest
        ):
          return
      handle.seek(self.offset)
      for line in handle:
        if line.endswith(b"\n") and _VIEW_RECORD.search(line):
          yield line


# Enough of the bytes before a mark that a regrown file matching them by
# chance is not a practical concern; Codex's lines carry timestamps and ids.
_PREFIX_WINDOW = 4096


def _prefix_digest(handle, offset: int) -> str:
  start = max(0, offset - _PREFIX_WINDOW)
  handle.seek(start)
  return hashlib.sha256(handle.read(offset - start)).hexdigest()


def _recorded_image(output: object) -> tuple[bytes, str] | None:
  """The one image a view's recorded output carried to the model."""
  if not isinstance(output, list):
    return None
  urls = [
    part.get("image_url") for part in output
    if isinstance(part, dict) and part.get("type") == "input_image"
  ]
  if len(urls) != 1 or not isinstance(urls[0], str):
    return None
  header = _DATA_URL.match(urls[0])
  if header is None:
    return None
  try:
    data = base64.b64decode(urls[0][header.end():], validate=True)
  except (binascii.Error, ValueError):
    return None
  mime = image_type(data)
  return (data, mime) if mime is not None and mime == header.group(1) else None


def _view_outputs(mark: TurnMark, turn_id: str | None) -> Iterable[tuple[str, object]]:
  """Join a nested ImageView to its enclosing exec, never by image order.

  A native call already has the view's id. In code mode only the outer
  call has an output id. Require its matching start/end, the same turn,
  one completed view from this thread and no competing image-producing
  tools. Overlapping calls or multiple views have no reliable pairing.
  """
  active: set[str] = set()
  enclosing = view = None
  for line in mark.turn_records():
    try:
      record = json.loads(line)
    except (ValueError, RecursionError):
      enclosing = None
      continue
    payload = record.get("payload") if isinstance(record, dict) else None
    if not isinstance(payload, dict):
      continue
    kind = payload.get("type")
    if record.get("type") == "event_msg" and kind == "item_completed" and enclosing:
      item = payload.get("item")
      if isinstance(item, dict) and item.get("type") == "CommandExecution":
        continue
      if (
        view is None and isinstance(item, dict) and item.get("type") == "ImageView"
        and payload.get("thread_id") == mark.thread_id and payload.get("turn_id") == turn_id
        and isinstance(item.get("id"), str) and item["id"]
      ):
        view = item["id"]
      else:
        enclosing = None
      continue
    if record.get("type") != "response_item":
      continue
    call_id = payload.get("call_id")
    if not isinstance(call_id, str) or not call_id:
      enclosing = None
      continue
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    same_turn = bool(turn_id) and isinstance(metadata, dict) and metadata.get("turn_id") == turn_id
    if kind in ("function_call", "custom_tool_call"):
      eligible = (
        not active and same_turn and kind == "custom_tool_call" and payload.get("name") == "exec"
      )
      active.add(call_id)
      enclosing = call_id if eligible else None
      view = None
    elif kind in ("function_call_output", "custom_tool_call_output"):
      active.discard(call_id)
      if kind == "function_call_output":
        yield call_id, payload.get("output")
      elif call_id == enclosing and same_turn and view:
        yield view, payload.get("output")
      enclosing = None


def recorded_view_images(
  mark: TurnMark, call_ids: Iterable[str], *, turn_id: str | None = None,
) -> dict[str, tuple[bytes, str]]:
  """Each view's image exactly as this turn's rollout recorded it."""
  wanted = set(call_ids)
  found: dict[str, tuple[bytes, str]] = {}
  for call_id, output in _view_outputs(mark, turn_id):
    if call_id in wanted and call_id not in found:
      image = _recorded_image(output)
      if image is not None:
        found[call_id] = image
    if len(found) == len(wanted):
      break
  return found


def bind_turn_views(
  data_dir: str | os.PathLike,
  chat_id: str,
  mark: TurnMark,
  call_ids: Iterable[str],
  *,
  turn_id: str | None = None,
) -> dict[str, str]:
  """Store this turn's viewed images as chat snapshots; name each by call.

  A view whose recorded image is missing or invalid gets no snapshot and so
  no served preview. Failing to read or write never fails the turn.
  """
  try:
    images = recorded_view_images(mark, call_ids, turn_id=turn_id)
    media = chat_media_dir(data_dir, chat_id)
    return {
      call_id: store_snapshot(media, data, mime)
      for call_id, (data, mime) in images.items()
    }
  except OSError:
    return {}
