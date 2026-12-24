"""Send a publication the way Contribute does: with the record(s) the owner confirmed.

Every publication route refuses a request that does not carry the frozen
record the owner confirmed. Tests whose subject is something else post through
``post_confirmed``, which confirms exactly what the ledger holds at send time
(as an owner pressing Send on the current card would). A body that already
names its confirmation is sent unchanged, so approval tests keep full control.
"""
import json
import re

from fastapi import HTTPException

from app.contribution_records import record_paths

_SINGLE = re.compile(
  r"^/api/(?:github/contributions|contribution-relay)/(\d+)/([^/]+)/"
  r"(?:submit|update-existing)$"
)
_STACK = re.compile(r"^/api/github/contributions/(\d+)/(?:submit|update)-stack$")


def confirmed_record(app_id: int, record_id: str) -> dict:
  """The ledger row as the owner would have confirmed it right now."""
  try:
    return json.loads(record_paths(app_id, record_id)[0].read_text())
  except (HTTPException, OSError, ValueError):
    # A missing or unreadable row is the route's own refusal to report.
    return {"id": record_id}


def with_confirmation(url: str, body: dict | None) -> dict | None:
  """``body`` plus the current confirmation when ``url`` publishes."""
  path = url.split("?", 1)[0]
  if single := _SINGLE.match(path):
    body = dict(body or {})
    body.setdefault(
      "expected_record", confirmed_record(int(single[1]), single[2]),
    )
  elif (stack := _STACK.match(path)) and isinstance(
    (body or {}).get("record_ids"), list,
  ):
    body = dict(body)
    body.setdefault("expected_records", [
      confirmed_record(int(stack[1]), str(record_id))
      for record_id in body["record_ids"]
    ])
  return body


def post_confirmed(client, url: str, *, json=None, **kwargs):
  return client.post(url, json=with_confirmation(url, json), **kwargs)
