# backend/app/request_body_limits.py
"""How many request-body bytes each API path may send.

FastAPI buffers and parses the whole body of a route that declares a body
model (JSON, multipart) BEFORE it runs that route's login dependency. So an
anonymous caller could make the server read and ``json.loads`` tens of MiB on
the single event loop. The limit therefore has to be decided from the path and
headers alone, before the route runs.

Every path gets ``DEFAULT_BODY_BYTES`` unless a rule below says otherwise. A
rule exists only for a route that really takes more, and it keeps the old
``LARGEST_BODY_BYTES`` ceiling for that route. Rules come in three kinds:

* ``login="token"``: FastAPI parses the body before login, so the big limit is
  granted only to a request that carries a validly signed, unexpired token. It
  is the same cheap signature check the route's own login does (no database).
* ``login="bearer"``: the same, for the host token of a paired computer. That
  token is not a signed one, so only its presence can be checked here. A made-up
  token therefore still lets a 64 MiB body through, and Connect output/result
  parse it before they verify the host (a gap that predates this table).
* no login: the route reads its raw body itself, after its own login dependency
  where it has one, with its own tighter cap (storage 50 MB, app services, model
  relay...), or it serves anonymous visitors by design (public app services).
  ``/api/fs/write`` is the exception: it declares a FastAPI body parameter, so
  FastAPI reads its body before the login runs, as it did before this table.

A route whose schema allows a larger body than its path's limit is caught by
``test_request_body_limits.py``, so a new big-body route cannot be forgotten.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from app import auth
from app.storage_io import MAX_REQUEST_BODY_BYTES

MIB = 1024 * 1024
DEFAULT_BODY_BYTES = 1 * MIB
# The global backstop: the ceiling for routes that really take big bodies.
LARGEST_BODY_BYTES = MAX_REQUEST_BODY_BYTES

Login = Literal["token", "bearer"]


@dataclass(frozen=True)
class BodyRule:
  pattern: re.Pattern[str]
  max_bytes: int
  methods: frozenset[str] | None = None  # None: every method
  login: Login | None = None


@dataclass(frozen=True)
class BodyLimit:
  max_bytes: int
  # True when a bigger limit applies to this route but the request carries no
  # usable login: refusing it is a 401, as the route itself would answer.
  signed_out: bool = False


def _rule(
  pattern: str, max_bytes: int = LARGEST_BODY_BYTES, *,
  methods: tuple[str, ...] | None = None, login: Login | None = None,
) -> BodyRule:
  return BodyRule(
    re.compile(pattern), max_bytes,
    frozenset(methods) if methods else None, login,
  )


_CHAT_TEXT = (
  r"^/api/chats/[^/]+/(?:messages|pending/[^/]+|input-requests/answers|question-answers)$"
)

# First match wins. Keep these anchored: a loose pattern would hand a big limit
# to an unrelated route.
BODY_RULES: tuple[BodyRule, ...] = (
  # Parsed before login (JSON or multipart): big only for a signed-in caller.
  _rule(r"^/api/chats/[^/]+/uploads$", methods=("POST",), login="token"),
  # Owner messages are uncapped by design (a pasted log, a delegated prompt).
  _rule(_CHAT_TEXT, login="token"),
  # Create and replace a chat with its messages. pinned-order is a short list.
  _rule(r"^/api/chats(?:/(?!pinned-order$)[^/]+)?$", methods=("POST", "PUT"), login="token"),
  _rule(r"^/api/app-chats/start$", methods=("POST",), login="token"),
  _rule(
    r"^/api/delegations(?:/[^/]+/(?:messages|questions))?$",
    methods=("POST",), login="token",
  ),
  _rule(r"^/api/agent-coordination/messages$", methods=("POST",), login="token"),
  _rule(r"^/api/agent/app-tools/call$", methods=("POST",), login="token"),
  _rule(r"^/api/connect/hosts/[^/]+/exec$", methods=("POST",), login="token"),
  _rule(r"^/api/apps/[^/]+/store-listing$", methods=("PUT",), login="token"),
  _rule(r"^/api/(?:projects/[^/]+|apps/[^/]+/source)/file$", methods=("PUT",), login="token"),
  _rule(r"^/api/projects/[^/]+/changeset$", methods=("POST",), login="token"),
  _rule(r"^/api/shared-folders/[^/]+/commands$", methods=("POST",), login="token"),
  _rule(
    r"^/api/(?:screen-control/sessions/[^/]+|shared-folders)/responses$",
    methods=("POST",), login="token",
  ),
  # Routes with a known, smaller need.
  _rule(r"^/api/identity/avatar$", 8 * MIB, methods=("POST",), login="token"),
  _rule(r"^/api/community/editorial/assets$", 2 * MIB, methods=("POST",), login="token"),
  # A flush of the phone's backlog: up to 5000 fixes, about 220 bytes each.
  _rule(r"^/api/location/batch$", 2 * MIB, methods=("POST",), login="token"),
  _rule(
    r"^/api/github/(?:contributions/[^/]+/)?review-runs/", 2 * MIB,
    methods=("POST",), login="token",
  ),
  # A paired computer posts command output with its host token. Only the
  # token's presence is checked here; both routes parse their body model before
  # they verify the host, so a made-up token still reaches the 64 MiB parse.
  _rule(r"^/api/connect/(?:output|result)$", methods=("POST",), login="bearer"),
  # Raw bodies the route reads after its own login, with its own tighter cap.
  _rule(r"^/api/storage/(?:apps/[^/]+|shared)/", methods=("PUT",)),
  # NOT login-gated here, and FastAPI parses this body before the route's login
  # (``Body(...)``), so an anonymous caller can still make it read up to 64 MiB.
  # Known gap, not changed by this table; it needs the route to read a raw body.
  _rule(r"^/api/fs/write$", methods=("PUT",)),
  _rule(r"^/api/projects/[^/]+/(?:file-bytes|versions/[^/]+)$", methods=("PUT",)),
  _rule(r"^/api/apps/[^/]+/(?:source/file-bytes|icon)$", methods=("PUT",)),
  _rule(r"^/api/keys/use/"),
  _rule(r"^/api/connectors/[^/]+/broker$", methods=("POST",)),
  # App services also answer anonymous visitors of a public app; they stream
  # and meter their own body (service.max_bytes, up to 60 MiB).
  _rule(r"^/api/(?:app-services|services)/[^/]+/"),
  _rule(r"^/api/apps/[^/]+/service/"),
  _rule(r"^/services(?:/|$)"),
  # Model and project relays forward whole conversations upstream.
  _rule(r"^/api/agent-gateway/"),
  _rule(r"^/api/agent-relay/[^/]+/"),
  _rule(r"^/api/model-relay/"),
  _rule(r"^/api/remote-projects/[^/]+"),
  _rule(r"^/api/remote-project-chats/[^/]+/[^/]+/"),
  # A shared chat's upload relayed to the Möbius that holds it: the same
  # limit as that host's own upload route. The relay checks its key before
  # it reads the body; every other relayed call keeps the default.
  _rule(r"^/api/chat-invites/[^/]+/[^/]+/chats/[^/]+/uploads$", methods=("POST",)),
)

_DEFAULT_RULE = _rule(r"", DEFAULT_BODY_BYTES)


_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Browsers send no body with these, but app services and relays read one on any
# method (a service route may declare a GET request ceiling). Only the rules
# that name no method and need no login apply: they keep their old outer cap.
_ANY_METHOD_RULES = tuple(
  rule for rule in BODY_RULES if rule.methods is None and rule.login is None
)


def _rule_for(method: str, path: str) -> BodyRule:
  # FastAPI redirects "/x/" to the route "/x" after this middleware has run, so
  # the slash form needs the limit of the route it leads to. Only that one
  # direction: no route is declared with a trailing slash, and adding a slash
  # would let "/api/agent-relay/ticket" match the prefix rule "/api/agent-relay/".
  canonical = path[:-1] if path.endswith("/") else path
  rules = _ANY_METHOD_RULES if method in _BODYLESS_METHODS else BODY_RULES
  for rule in rules:
    if (rule.pattern.match(path) or rule.pattern.match(canonical)) and (
      rule.methods is None or method in rule.methods
    ):
      return rule
  return _DEFAULT_RULE


def _bearer(authorization: str | None) -> str:
  scheme, _, token = (authorization or "").partition(" ")
  return token.strip() if scheme.lower() == "bearer" else ""


def _may_send_big_body(login: Login, authorization: str | None) -> bool:
  token = _bearer(authorization)
  if login == "bearer":
    return bool(token)
  return bool(token) and auth.decode_access_token(token) is not None


def body_limit(
  method: str, path: str, authorization: str | None, declared_length: int | None,
) -> BodyLimit:
  """The limit for one request. ``declared_length`` is None when unknown."""
  rule = _rule_for(method, path)
  if rule.max_bytes <= DEFAULT_BODY_BYTES:
    return BodyLimit(DEFAULT_BODY_BYTES)
  # A body no longer than the default needs no login to be read.
  small = declared_length is not None and declared_length <= DEFAULT_BODY_BYTES
  if rule.login and not small and not _may_send_big_body(rule.login, authorization):
    return BodyLimit(DEFAULT_BODY_BYTES, signed_out=True)
  return BodyLimit(rule.max_bytes)
