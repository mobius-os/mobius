"""What a shared chat's guest may put in a request body.

A guest's request is rebuilt from an allow-list, never passed on as the
owner's would be: one forgotten field (``hidden``, a Resume control, a
force-steer of someone else's rows, a model choice, anything added later)
must not carry the owner's authority. For each body a guest may post:

- ``allowed``: fields a guest may set;
- ``dropped``: hints the shared screen always sends that describe the owner's
  own environment (time zone, screen size); a guest's are ignored, not passed
  to the agent;
- every other field is refused with 403 when it differs from its default, so
  a field added to the model later is refused for guests until someone
  allows it here;
- a ``cid`` must have the shell's own format (`SHELL_CID`), else 422.
"""
from __future__ import annotations

import re

from fastapi import HTTPException
from pydantic import BaseModel

REFUSED = "A guest in this chat can't do that."
BAD_ID = "That message id isn't valid."

# The message ids the shell mints (`mintSendCid`, `newCid`): a random UUID,
# or its fallback where a LAN page has no secure context. A guest's id must
# look like one, so it can never take an id the platform derives for its own
# rows (``secure-input:…``, ``wait-result-…``, ``peer-steer:…``).
SHELL_CID = re.compile(
  r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
  r"|cid-[0-9]{10,16}-[0-9a-z]{1,11}"
)

SEND_ALLOWED = frozenset({"content", "attachments", "cid", "direct_steer"})
SEND_DROPPED = frozenset({"timezone", "viewport"})
ANSWERS_ALLOWED = frozenset({"answers", "attachments", "cid", "answer_site_run_id"})
PENDING_UPDATE_ALLOWED = frozenset({"content", "add_attachments", "remove_attachments"})
STOP_ALLOWED = frozenset({"chat_id"})


def _default(field) -> object:
  if field.default_factory is not None:
    return field.default_factory()
  return field.default


def allow_only(body: BaseModel, allowed: frozenset[str], dropped: frozenset[str] = frozenset()) -> BaseModel:
  """``body`` with only ``allowed`` fields kept as sent and ``dropped`` ones
  reset; 403 if any other field was set to something other than its default."""
  fields = type(body).model_fields
  refused = sorted(
    name for name, field in fields.items()
    if name not in allowed and name not in dropped and getattr(body, name) != _default(field)
  )
  if refused:
    raise HTTPException(status_code=403, detail=REFUSED)
  cid = getattr(body, "cid", None) if "cid" in fields else None
  if cid is not None and not (isinstance(cid, str) and SHELL_CID.fullmatch(cid)):
    raise HTTPException(status_code=422, detail=BAD_ID)
  reset = {name: _default(fields[name]) for name in dropped if name in fields}
  return body.model_copy(update=reset) if reset else body
