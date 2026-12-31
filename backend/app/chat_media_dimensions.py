"""Project stored image dimensions into chat messages for stable first layout."""

import re
from pathlib import Path
from urllib.parse import quote, unquote

from fastapi import HTTPException

from app import generated_files
from app.image_previews import stored_image_dimensions
from app.models import GeneratedFile
from app.path_utils import validate_path_within_base


# Filenames written by the upload and generated-media paths contain no
# whitespace. Stop before Markdown/HTML delimiters and before query/hash data;
# dimensions are keyed by pathname so auth/preview parameters never matter.
MEDIA_FILENAME = r"[^\s?#)>\]\"']+"


def _media_path_pattern(chat_id: str) -> re.Pattern:
  return re.compile(
    rf"(?P<path>/api/chats/{re.escape(chat_id)}/"
    rf"(?P<kind>uploads|media|generated-files)/(?P<filename>{MEDIA_FILENAME}))"
  )


def _message_markdown(message: dict):
  content = message.get("content")
  if isinstance(content, str):
    yield content
  blocks = message.get("blocks")
  if not isinstance(blocks, list):
    return
  for block in blocks:
    if not isinstance(block, dict) or block.get("type") != "text":
      continue
    text = block.get("content")
    if isinstance(text, str):
      yield text


def _stored_dimensions(base: Path, filename: str) -> dict | None:
  try:
    file_path = validate_path_within_base(filename, base)
  except HTTPException:
    return None
  if not file_path.is_file():
    return None
  return stored_image_dimensions(file_path, base)


def _message_image_references(message: dict, pattern, chat_id: str):
  references = {}
  for markdown in _message_markdown(message):
    for match in pattern.finditer(markdown):
      references.setdefault(match.group("path"),
        (match.group("kind"), unquote(match.group("filename"))))
  # Generated images are attachments, not Markdown; key them by the same URL
  # the renderer builds with encodeURIComponent. A native picture recorded its
  # size at capture, so it needs neither the row lookup nor a file read.
  for block in message.get("blocks") or []:
    if not isinstance(block, dict) or block.get("type") != "generated_files":
      continue
    for file in block.get("files") or []:
      if (isinstance(file, dict) and isinstance(file.get("name"), str)
          and str(file.get("mime_type", "")).startswith("image/")
          and file.get("previewable") is True
          and not ("width" in file and "height" in file)):
        encoded_name = quote(file["name"], safe="~!*'()")
        references.setdefault(f"/api/chats/{chat_id}/generated-files/{encoded_name}",
          ("generated-files", file["name"]))
  return references


def project_message_image_dimensions(
  messages: list[dict],
  *,
  chat_id: str,
  data_dir: str,
  db=None,
) -> list[dict]:
  """Attach intrinsic dimensions to messages that reference local images.

  This is a response projection: persisted transcript JSON stays untouched.
  Each message owns only the paths it renders, which means pagination and live
  detail refreshes naturally carry the right metadata without a second cache
  merge protocol.
  """
  pattern = _media_path_pattern(chat_id)
  chat_root = Path(data_dir) / "chats" / chat_id
  projected: list[dict] | None = None
  message_references = [_message_image_references(message, pattern, chat_id) for message in messages]
  generated_names = {filename for references in message_references
    for kind, filename in references.values() if kind == "generated-files"}
  # Stored rows are bounded per chat; Markdown references are not. Intersect
  # in Python so hostile text cannot exhaust the database bind-parameter limit.
  generated_base: Path | None = None
  generated_paths = {}
  if generated_names and db is not None:
    try:
      generated_base = generated_files.stored_dir(data_dir, chat_id)
    except (OSError, ValueError):
      pass
    else:
      generated_paths = {
        row.name: row.path for row in db.query(GeneratedFile).filter(
          GeneratedFile.chat_id == chat_id,
        ).all() if row.name in generated_names and row.mime_type.startswith("image/")
      }

  for message_index, message in enumerate(messages):
    references = message_references[message_index]
    if not references:
      continue

    # Every referenced path gets an entry. ``None`` says the server looked and
    # the image is unreadable (invalid path, missing file or undecodable
    # bytes), so the renderer shows an error. A path with no entry is merely
    # unknown to this map, e.g. text streamed after the response was built,
    # and keeps the default frame.
    dimensions = {}
    for url_path, (kind, filename) in references.items():
      if kind != "generated-files":
        dimensions[url_path] = _stored_dimensions(chat_root / kind, filename)
      elif generated_base is not None and filename in generated_paths:
        dimensions[url_path] = _stored_dimensions(generated_base, generated_paths[filename])
      else:
        dimensions[url_path] = None

    if projected is None:
      projected = list(messages)
    next_message = dict(message)
    next_message["media_dimensions"] = dimensions
    projected[message_index] = next_message

  return projected if projected is not None else messages
