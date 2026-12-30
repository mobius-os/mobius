"""Send a publication the way Contribute does: with the record the owner confirmed.

Every publication route refuses a request that does not carry the frozen
record the owner confirmed. Tests whose subject is something else post through
``post_confirmed``, which confirms exactly what the ledger holds at send time
(as an owner pressing Send on the current card would). A body that already
names its confirmation is sent unchanged, so approval tests keep full control.

A single send, update or Ready also needs the owner's tap on the confirm
sheet when an app token sends it (routes/github.PublishApproval):
``post_confirmed`` mints that grant for exactly the request it sends, as the
owner's tap would. Tests of the approval itself mint their own, or none.
"""
import json
import re

from fastapi import HTTPException

from app import github_auth, models, owner_grants
from app.contribution_records import record_paths
from app.database import SessionLocal

_SINGLE = re.compile(
  r"^/api/(?:github/contributions|contribution-relay)/(\d+)/([^/]+)/"
  r"(?:submit|update-existing)$"
)
_PUBLISH = re.compile(r"^/api/github/contributions/(\d+)/([^/]+)/(submit|update-existing|ready)$")
_OPERATIONS = {"submit": "submit", "update-existing": "update_existing", "ready": "ready"}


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
  return body


def grant_publication(app_id: int, record_id: str, operation: str, body: dict | None, *,
                      action: str = "publish", chat_id: str | None = None) -> None:
  """The owner's tap on the sheet (or a chat's card) for exactly this publication request."""
  from app.routes import github as routes
  body = body or {}
  confirmed = (confirmed_record(app_id, record_id) if operation == "ready"
               else body.get("expected_record"))
  # Where the sheet read that a new pull request goes: conftest answers for GitHub, or the test does.
  plan = (confirmed or {}).get("plan") or {}
  target = routes.publication_target(plan.get("repo") or "", "octocat") if operation == "submit" else None
  approval = routes.publish_approval(
    operation, confirmed, target=target, account_id=github_auth.connected_user_id() or "-", chat_id=chat_id,
    publication_stage=body.get("publication_stage", "draft"), autopilot=bool(body.get("autopilot")),
    expected_head_sha=body.get("expected_head_sha"))
  with SessionLocal() as db:
    app = db.get(models.App, app_id)
    if app is None or app.deleted_at is not None:
      return
    owner = db.query(models.Owner).first()
    owner_grants.mint(db, owner, app_id, app.token_nonce, action,
                      owner_grants.binding_sha256(action, app_id, {"record_id": record_id}, approval), "0" * 64)


def _app_bearer(headers: dict | None) -> bool:
  """Whether the request is sent with an app's token (claims read unverified: the route verifies them)."""
  import base64
  token = str((headers or {}).get("Authorization") or "").removeprefix("Bearer ")
  try:
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
  except (IndexError, ValueError):
    return False
  return isinstance(claims, dict) and claims.get("app_id") is not None


def post_confirmed(client, url: str, *, json=None, **kwargs):
  body = with_confirmation(url, json)
  if (publish := _PUBLISH.match(url.split("?", 1)[0])) and _app_bearer(kwargs.get("headers")):
    grant_publication(int(publish[1]), publish[2], _OPERATIONS[publish[3]], body)
  return client.post(url, json=body, **kwargs)


def grant_assign_review(app_id: int, body: dict) -> None:
  """The owner's tap on the Assign sheet for exactly this assignment."""
  from app.routes import github as routes
  approval = routes.AssignReviewApproval(**body, account_id=github_auth.connected_user_id() or "-")
  with SessionLocal() as db:
    app = db.get(models.App, app_id)
    owner = db.query(models.Owner).first()
    owner_grants.mint(db, owner, app_id, app.token_nonce, "assign_review",
                      owner_grants.binding_sha256("assign_review", app_id, {}, approval), "0" * 64)
