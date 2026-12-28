"""Serve immutable, chat-scoped agent deliverables by their recorded name."""

import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Path as PathParam
from sqlalchemy.orm import Session

from app import generated_files, models
from app.auth_helpers import TokenSource, get_auth_token_source
from app.config import get_settings
from app.database import get_db
from app.deps import admits_chat_guests, resolve_media_or_header_owner
from app.path_utils import validate_chat_id
from app.streaming import AnchoredFileResponse

router = APIRouter(prefix="/api/chats", tags=["generated-files"])

# Unknown and active-content formats always download. A small explicit set of
# browser-native document/media formats may opt into inline viewing; nosniff
# keeps an agent-authored payload from changing that reviewed type boundary.


@router.get("/{chat_id}/generated-files/{name}", dependencies=[Depends(admits_chat_guests)])
def serve_generated_file(
  chat_id: str,
  name: str = PathParam(...),
  preview: bool = False,
  expected_sha256: str | None = None,
  token_src: TokenSource = Depends(get_auth_token_source),
  db: Session = Depends(get_db),
):
  """Serves an agent-generated file. Auth mirrors uploads.py's serve_upload:
  JWT from header or a short-lived media token on ?token= (never an
  unscoped owner JWT in a query string — those leak into logs/history/
  Referer)."""
  validate_chat_id(chat_id)
  resolve_media_or_header_owner(
    token_src.token, db, chat_id=chat_id, from_query=token_src.from_query,
  )
  if expected_sha256 is not None and (
    len(expected_sha256) != 64
    or any(c not in "0123456789abcdef" for c in expected_sha256)
  ):
    raise HTTPException(status_code=400, detail="Invalid image fingerprint.")

  row = db.query(models.GeneratedFile).filter(
    models.GeneratedFile.chat_id == chat_id,
    models.GeneratedFile.name == name,
  ).first()
  if row is None:
    raise HTTPException(status_code=404, detail="File not found.")

  recorded_path = Path(row.path)
  if recorded_path.is_absolute() or ".." in recorded_path.parts:
    raise HTTPException(status_code=400, detail="Invalid path.")

  data_dir = get_settings().data_dir
  try:
    # Hold the verified inode for the whole response. FileResponse reopens
    # this descriptor through procfs, so a later path/symlink swap cannot
    # change which bytes are served while retaining range-request support.
    file_fd, file_stat = generated_files.open_stored_file(
      data_dir, chat_id, str(recorded_path),
    )
  except OSError:
    raise HTTPException(status_code=404, detail="File not found.")

  # The chat-scoped row is the authority; this client-supplied digest only
  # rejects changed bytes from an already-authorized final attachment.
  if expected_sha256 is not None:
    if generated_files.sha256_open_file(file_fd, file_stat) != expected_sha256:
      os.close(file_fd)
      raise HTTPException(status_code=404, detail="Image content changed.")

  inline = preview and generated_files.previewable_mime_type(row.mime_type)
  headers = {"X-Content-Type-Options": "nosniff"}
  if expected_sha256 is not None:
    headers["Cache-Control"] = "private, no-store"
  try:
    return AnchoredFileResponse(
      file_fd,
      media_type=row.mime_type,
      filename=row.name,
      content_disposition_type="inline" if inline else "attachment",
      headers=headers,
      stat_result=file_stat,
    )
  except Exception:
    os.close(file_fd)
    raise
