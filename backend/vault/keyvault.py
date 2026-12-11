"""Möbius key vault: keeps keys encrypted and lends them to apps by name.

The owner and the owner's agents may read a key. Apps never receive a value:
they send an ordinary HTTPS request through the vault, naming the key and the
destination, and the vault adds the key on the way out.

The vault listens on one Unix socket in its folder (mode 0600). App server
code still runs as the server's own user, so that mode is not yet a boundary
against it (see KEY_VAULT_DESIGN.md). The vault trusts whoever can open that
socket: the Möbius server, owner tools running as the same user such as
``store-key.py``, and anything else with that user's rights; any of them can
state any caller. The server authenticates every caller with its own
platform-issued token and passes the attested identity in ``X-Vault-Caller``
(the owner-only rules and notifications are the server routes'):

    app:<app-id>:<install-id> | agent:<chat-id> | owner | platform:<purpose>

An app is named by its id and its installation: SQLite reuses app ids, so a
grant, a request or a key's origin names both, and matches an app caller only
when both match.

    METHOD /use/<key>/<host>/<path>?<query>    use a key (apps, agents, owner)
    GET    /keys/<key>/value                   reveal (never for app callers)
    GET    /keys/<key>/oauth2                  whether a sign-in key is signed in
    POST   /keys/<key>/oauth2/exchange | /disconnect
                                               sign it in (an authorization code) or out
    POST   /requests                           an app or an agent asks to use a key
    POST   /requests/<id>/approve | /deny      the owner answers
    DELETE /requests/<id>                      the owner (or the platform) removes one
    DELETE /chats/<chat-id>/requests?before=<time>
                                               a deleted chat's waiting asks go, those
                                               it made up to its deletion
    POST   /apps/installs                      the platform names each app's installation

For a use, the vault checks the caller and the destination against the key's
grants (default deny), injects the key into its one configured slot (a header
or a query parameter), connects to a public address it resolved and pinned
itself, never follows redirects, streams the answer back with the value
redacted, and appends a traffic record that never contains the value. Reads,
changes, grants and requests go to a separate audit log, so a flood of refused
uses cannot push them out.

This program imports nothing from the Möbius server, so the store keeps one
small owner that is easy to review.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import calendar
import contextlib
import copy
import fcntl
import fnmatch
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey, MLKEM768PublicKey
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


# 2: each app grant carries its own sites ({"id", "sites", "paused"}); version 1
# stores are migrated at load, each app keeping the key's sites it could reach
# then. ``paused`` arrived later within version 2: a grant without it is live.
# 3: each app grant and a key's origin name the app's installation
# (``install``). An older store is migrated at load with ``install`` None
# ("unstamped"), which matches no app caller until the platform names the
# installation (``Vault.adopt_installs``).
# 4: a key holds named parts (``parts``) instead of one sealed value. In
# memory every key has parts (an older value is the secret part ``value``,
# sealed exactly as before). The store is still written as version 3 while
# every key is that one value sent in a header or query parameter, so an
# older vault (the recovery fallback, a restore from the image, a rollback)
# keeps reading it; it is written as version 4 only once a key needs parts or
# another recipe (``_store_payload``).
STORE_VERSION = 4
SOCKET_NAME = "vault.sock"
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
HOST_RE = re.compile(
  r"^(\*\.)?(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
TOKEN_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}$")
# An app's installation id (the server's ``apps.install_id``).
INSTALL_RE = re.compile(r"[0-9a-f]{32}")
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
MIN_VALUE_LENGTH = 1
MAX_VALUE_LENGTH = 8192
# A site that echoes what it is sent could otherwise tell a caller which of
# its guesses is a short secret (the guess that comes back redacted).
MIN_SENT_SECRET = 8
# Characters that reorder how a label reads on the owner's card.
BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
# A key's parts: the one most keys have is ``value``; others name themselves.
# Eight matches the fields one sealed owner card can carry.
VALUE_PART = "value"
MAX_PARTS = 8
MAX_PART_LABEL = 80
MAX_SLOTS = 8
MAX_TEMPLATE = 256
TEMPLATE_PART_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9_-]{0,63})\}")
QUERY_NAME_RE = re.compile(r"[A-Za-z0-9_.~-]{1,64}")
BODY_FIELD_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
BODY_FORMATS = {"json": "application/json", "form": "application/x-www-form-urlencoded"}
# Signing recipes: the vault signs the request (AWS) or mints a token from a
# private key (JWT) itself, so neither the secret nor what it makes leaves.
AWS_NAME_RE = re.compile(r"[a-z0-9-]{1,32}")
# What the vault sets on an AWS-signed request; a caller's copy never travels.
AWS_SET_BY_VAULT = ("authorization", "x-amz-date", "x-amz-security-token", "x-amz-content-sha256")
AWS_UNRESERVED = "-_.~"
# A caller's own copy source would read from any bucket or key the access key
# can, outside the paths the grant allows; refused rather than signed.
AWS_REFUSED_HEADER_PREFIXES = ("x-amz-copy-source",)
# The header forms of the S3 sub-resources below: set on an upload, they change
# who may reach the object (a canned ACL, a grant), where reading it leads (a
# website redirect) or whether it can be removed again (object lock).
AWS_ACCESS_HEADER_PREFIXES = (
  "x-amz-acl", "x-amz-grant-", "x-amz-website-redirect-location", "x-amz-object-lock-",
  "x-amz-bypass-governance-retention",
)
# The one service the vault signs for: S3 and the stores speaking its API
# (R2, B2, MinIO, Wasabi, Spaces), where the path names the bucket and object
# a site rule can narrow. Other AWS APIs name the operation in X-Amz-Target or
# Action= on POST /, so no rule could keep a borrow from, say, minting an ECR
# registry password; only the access key's own policy could.
AWS_SIGNED_SERVICE = "s3"
# S3 picks a bucket's or object's configuration by query parameter, which a
# path rule can't tell apart: these change who may reach it or where it goes,
# so a borrow can't sign them (an owner who needs one uses the key directly).
S3_REFUSED_SUBRESOURCES = frozenset({
  "acl", "policy", "policystatus", "cors", "website", "replication", "encryption", "ownershipcontrols",
  "publicaccessblock", "lifecycle", "notification", "logging", "object-lock", "legal-hold", "retention",
  "versioning", "accelerate", "requestpayment", "inventory", "analytics", "metrics", "intelligent-tiering",
})
JWT_ALGS = ("RS256", "ES256")
JWT_CLAIMS = ("iss", "sub", "aud", "scope")
JWT_MAX_CLAIM = 512
JWT_DEFAULT_LIFETIME = 600
JWT_MAX_LIFETIME = 3600
# Where a JWT is exchanged for an access token: fixed by the recipe's kind,
# never named by the caller or the key file.
GOOGLE_TOKEN = ("oauth2.googleapis.com", "/token")
GOOGLE_AUDIENCE = "https://oauth2.googleapis.com/token"
GITHUB_API = "api.github.com"
# Where a GitHub App's JWT buys an installation token (on GitHub or GitHub
# Enterprise's /api/v3). The exchange recipe does that inside the vault; a
# token sent as it is never reaches it, or the caller would get the new token.
GITHUB_TOKEN_PATH_RE = re.compile(r"(?:^|/)installations/[^/]+/access_tokens/?$", re.IGNORECASE)
# Google's endpoints that turn a service account's token into another
# credential (an access token, a signed JWT, a new key file).
GOOGLE_CREDENTIAL_HOSTS = frozenset({"iam.googleapis.com", "iamcredentials.googleapis.com"})
# GitHub refuses an app JWT that lives longer than ten minutes.
GITHUB_MAX_LIFETIME = 600
# Recipes sent as a token the vault mints (``jwt_bearer``) or renews from a
# sign-in (``oauth2_refresh``) itself: ``Authorization: Bearer <token>``.
TOKEN_RECIPES = ("jwt_bearer", "oauth2_refresh")
MAX_TOKEN_ANSWER = 64 * 1024
# A cached token is renewed this long before it expires.
TOKEN_MARGIN_SECS = 60
# A sign-in (``oauth2_refresh``): the vault holds an OAuth client and the
# refresh token a sign-in gave it, and renews access tokens itself. Its token
# and revoke endpoints are part of the recipe the owner approves.
OAUTH_CLIENT_AUTH = ("post", "basic")
MAX_ENDPOINT = 512
# A provider that leaves out how long its token lasts is taken to mean an
# hour; no token is kept longer than a day, whatever it says.
OAUTH_DEFAULT_LIFETIME = 3600
OAUTH_MAX_LIFETIME = 86400
# Who renews a sign-in when the provider hands back a new refresh token.
OAUTH_RENEWER = ("platform", "oauth-refresh")
SIGN_IN_LABEL = "Sign-in"
MAX_AUTH_CODE = 2048
MAX_REDIRECT_URI = 2048
# What a sign-in's answer may relay from the provider: a standard OAuth error
# code (RFC 6749 5.2, RFC 7009 and the common ones; any other is left out, so
# a provider can't pass text through it), the scope it granted
# (space-separated scope names or URLs), the email of the account (from its
# id_token) and the provider's id for that account (``signed_in_account``),
# each only in a strict, bounded form.
OAUTH_ERRORS = frozenset({
  "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client", "unsupported_grant_type",
  "invalid_scope", "access_denied", "unsupported_token_type", "server_error", "temporarily_unavailable",
})
OAUTH_SCOPE_RE = re.compile(r"[A-Za-z0-9._:/~+=-]{1,256}(?: [A-Za-z0-9._:/~+=-]{1,256}){0,31}")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,63}")
ACCOUNT_RE = re.compile(r"[A-Za-z0-9._:@|-]{1,255}")
PKCE_VERIFIER_RE = re.compile(r"[A-Za-z0-9._~-]{43,128}")
# A token endpoint that refuses in a 2xx answer (``{"ok": false, "error":
# "invalid_code"}``, Slack's way) names a code of this shape; these ones
# mean the sign-in itself is gone, so renewing asks to sign in again.
OK_FALSE_ERROR_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
OK_FALSE_SIGN_IN_GONE = frozenset({"invalid_refresh_token", "invalid_grant", "token_revoked", "app_uninstalled"})
NOT_SIGNED_IN = "This key isn't signed in yet."
SIGN_IN_EXPIRED = "The sign-in for this key has expired or was revoked; sign in again."
MAX_KEYS = 200
# What the per-app secret store allowed; apps' own keys keep that bound.
MAX_OWNED_PER_APP = 16
# Keeping fields of an answer in a key (``X-Vault-Keep``): the answer is read
# whole to find them, so it is bounded, and a kept secret reads as KEPT in it.
MAX_KEEP_SPEC = 2048
MAX_KEEP_ANSWER = 1024 * 1024
KEEP_FIELD_RE = re.compile(r"[A-Za-z0-9_-]{1,64}(?:\.[A-Za-z0-9_-]{1,64}){0,7}")
KEPT = b"[kept in key vault]"
MAX_SITES = 50
MAX_LIST = 100
MAX_REQUEST_BYTES = 10 * 1024 * 1024
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_ADMIN_BYTES = 256 * 1024
MAX_REQUESTS = 200
# One app may not crowd out the others' requests or flood the owner with asks;
# the owner's agents together are held to the same number.
MAX_REQUESTS_PER_APP = 10
# An app's ask for a fresh value of a key it already uses is its own request,
# beside any ask for sites: ``<app>-<key>:renew`` (a key name never holds a colon).
RENEW_SUFFIX = ":renew"
# Where an agent refused a key, or a site for it, asks the owner instead.
AGENT_ASK = "the request_key tool"
# What a locked key tells an agent. The owner types the vault password only
# in Settings › Keys, so no card an agent writes can collect it.
AGENT_UNLOCK = ("ask the owner to unlock it with the request_key tool (key, reason, sites): it shows "
                "them an Unlock card. Never ask for the vault password yourself")
# How long one unlock lets a locked key be used before it locks itself again.
UNLOCK_SECS = 3600
# Anyone who can read the vault's files can try passwords against lock.json
# offline, so the password is long and every guess costs Argon2id's memory.
MIN_LOCK_PASSWORD = 10
MAX_LOCK_PASSWORD = 1024
LOCK_KDF = {"name": "argon2id", "iterations": 8, "lanes": 4, "memory_kib": 128 * 1024}
LOCK_INFO = b"mobius-vault-lock-v1"
# Seals that need both halves of the hybrid lock (X25519 and ML-KEM-768).
LOCK_HYBRID_INFO = b"mobius-vault-lock-v2-x25519-mlkem768"
# Email reset: a second wrap of the lock's private halves under a key derived
# from a random recovery key R = A XOR B. The lock keeps A, the owner's
# mobius.you account keeps B, and R is never stored.
LOCK_RECOVERY_INFO = b"mobius-vault-lock-recovery-v1"
RECOVERY_SHARE_BYTES = 32
# The account's revision of its share: opaque text, as long as this at most
# (a split's generation is one).
MAX_RECOVERY_REVISION = 64
# Splits one lock keeps at most: the confirmed one and a few whose upload
# outcome is unknown (each a wrap of a few KB); and as many generations of
# dropped splits, whose share the account may still hold.
MAX_RECOVERY_SPLITS = 8
MAX_REASON = 300
# The sites one ask may list, as stored: ten asks from one app stay small.
MAX_ASK_SITES_BYTES = 8 * 1024
UPSTREAM_TIMEOUT_SECS = 60
# A borrow ends after this long however steadily the site trickles its answer,
# so a purge waiting for the app's borrows always finishes.
BORROW_DEADLINE_SECS = 300
# Borrows beyond this many at once are answered 429 instead of each holding a
# thread and a buffered body.
MAX_CONCURRENT_BORROWS = 32
# One caller (an app, an agent's chat, the owner) beyond this many borrows at
# once is answered 429 itself, so it cannot take every slot from the others.
MAX_BORROWS_PER_CALLER = 8
# A caller that takes this long to accept the next piece of an answer is cut
# off, so one that stops reading cannot hold its slot until the deadline.
CALLER_SEND_TIMEOUT_SECS = 60
CALLER_SEND_SLICE = 64 * 1024
# Synthesizes IPv6 addresses for IPv4 hosts; the embedded IPv4 is the real
# destination, so it must be public too.
NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
USAGE_ROTATE_BYTES = 512 * 1024
AUDIT_ROTATE_BYTES = 2 * 1024 * 1024
# Log fields come partly from callers; bounded lines keep the logs useful.
LOG_FIELD_LIMITS = {"key": 80, "caller": 140, "host": 260, "path": 300, "outcome": 120, "reason": 300}
REDACTED = b"[redacted by key vault]"
# The slot may never name a header that frames or routes the request, nor one
# that sites routinely log or echo as ordinary metadata: a key sent there could
# reach whoever reads those logs, out of redaction's sight.
FORBIDDEN_SLOT_HEADERS = frozenset({
  "host", "content-length", "transfer-encoding", "connection", "upgrade",
  "te", "trailer", "keep-alive", "proxy-authorization", "proxy-connection",
  "x-vault-caller", "accept-encoding",
  "user-agent", "referer", "origin", "content-type", "accept", "accept-language",
  "from", "via", "forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip",
  # Headers the vault drops from callers because they redirect the method or
  # path, or slice the answer past redaction.
  "x-http-method-override", "x-http-method", "x-method-override",
  "x-original-url", "x-rewrite-url", "x-override-url", "range", "if-range",
})
HOP_BY_HOP = frozenset({
  "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
  "proxy-connection", "te", "trailer", "trailers", "transfer-encoding",
  "upgrade",
})
# Headers some APIs (Google's among them) read as the real method. The site
# rule checks the wire method, so a caller allowed only POST could otherwise
# have the site run PATCH or DELETE with the key.
METHOD_OVERRIDE_HEADERS = frozenset({
  "x-http-method-override", "x-http-method", "x-method-override",
})
# Headers some servers and proxies (IIS, Symfony, Zend) read as the real
# path. The path rule checks the request line, so these would let a grant on
# one path run another with the key.
URL_OVERRIDE_HEADERS = frozenset({"x-original-url", "x-rewrite-url", "x-override-url"})


class VaultError(Exception):
  """A request the vault refuses, with an owner- or caller-facing reason.

  ``code``, when set, names the refusal for code that acts on it (an app
  that shows a sign-in button on ``not_signed_in``); the answer carries it.
  """

  def __init__(self, status: int, reason: str, *, code: str | None = None) -> None:
    super().__init__(reason)
    self.status = status
    self.reason = reason
    self.code = code

  def coded(self) -> dict:
    """The ``code`` field of the refusal's answer, when it has one."""
    return {"code": self.code} if self.code else {}


class GrantRefusal(VaultError):
  """A use the key's grants refuse: no such key, caller or site.

  ``logged`` is the reason the owner's usage log records, when the caller is
  told less: a paused app hears what an app without a grant hears.
  """

  def __init__(self, status: int, reason: str, *, logged: str | None = None) -> None:
    super().__init__(status, reason)
    self.logged = logged or reason


# ---------------------------------------------------------------------------
# Validation of owner-supplied key records
# ---------------------------------------------------------------------------

def validate_name(name: str) -> str:
  if not isinstance(name, str) or not NAME_RE.fullmatch(name):
    raise VaultError(400, "Key names start with a letter and use letters, digits, - or _ (max 64).")
  return name


def validate_value(value) -> str:
  if not isinstance(value, str):
    raise VaultError(400, "The key value must be text.")
  value = value.strip()
  if len(value) < MIN_VALUE_LENGTH:
    raise VaultError(400, "The key value can't be empty.")
  if len(value) > MAX_VALUE_LENGTH:
    raise VaultError(400, "The key value is too long.")
  if "\x00" in value:
    raise VaultError(400, "The key value cannot contain NUL characters.")
  return value


# How a key is sent when nobody chose otherwise: an app's own save, or an
# approved request for a new key whose app did not say.
DEFAULT_INJECT = {"type": "header", "name": "Authorization", "prefix": "Bearer "}


def _slot_header_name(raw) -> str:
  name = str(raw or "").strip()
  if not TOKEN_RE.fullmatch(name) or name.lower() in FORBIDDEN_SLOT_HEADERS:
    raise VaultError(400, f"The header {name or '(empty)'} can't carry a key.")
  return name


def _part_name(raw, what: str) -> str:
  name = str(raw or "").strip()
  if not NAME_RE.fullmatch(name):
    raise VaultError(400, f"{what} must name one of the key's parts.")
  return name


def _template(raw) -> str:
  template = str(raw or "")
  literal = TEMPLATE_PART_RE.sub("", template)
  if not TEMPLATE_PART_RE.search(template):
    raise VaultError(400, "A header template names at least one part, like Token {secret}.")
  if len(template) > MAX_TEMPLATE or any(ch in literal for ch in "{}\r\n\x00"):
    raise VaultError(400, f"A header template is one line of at most {MAX_TEMPLATE} characters, "
                     "with braces only around part names.")
  try:
    literal.encode("latin-1")
  except UnicodeEncodeError:
    raise VaultError(400, "A header template has characters a header can't carry.")
  return template


def _validate_slot(raw) -> dict:
  if not isinstance(raw, dict):
    raise VaultError(400, "Each slot is a header, a query parameter or a body field.")
  kind = raw.get("type")
  if kind == "header":
    return {"type": "header", "name": _slot_header_name(raw.get("name")), "template": _template(raw.get("template"))}
  if kind == "query":
    name = str(raw.get("name") or "").strip()
    if not QUERY_NAME_RE.fullmatch(name):
      raise VaultError(400, f"The query parameter {name or '(empty)'} can't carry a key.")
    return {"type": "query", "name": name, "part": _part_name(raw.get("part"), "A query slot")}
  if kind == "body":
    fmt = raw.get("format")
    if fmt not in BODY_FORMATS:
      raise VaultError(400, "A body slot's format is json or form.")
    field = str(raw.get("field") or "").strip()
    if not BODY_FIELD_RE.fullmatch(field):
      raise VaultError(400, f"The body field {field or '(empty)'} can't carry a key.")
    return {"type": "body", "format": fmt, "field": field, "part": _part_name(raw.get("part"), "A body slot")}
  raise VaultError(400, "Each slot is a header, a query parameter or a body field.")


def validate_inject(raw) -> dict:
  """How a key is sent: its send recipe.

  ``header`` and ``query`` send the part ``value`` in one slot. ``basic``
  sends two parts as ``Authorization: Basic``. ``slots`` places several parts,
  each in a header (a template naming parts), a query parameter or a field of
  a JSON or form body. Which parts a recipe uses is ``recipe_parts``.
  """
  if not isinstance(raw, dict):
    raise VaultError(400, "Choose where the key is sent: a header or a query parameter.")
  kind = raw.get("type")
  name = str(raw.get("name") or "").strip()
  if kind == "header":
    if not TOKEN_RE.fullmatch(name) or name.lower() in FORBIDDEN_SLOT_HEADERS:
      raise VaultError(400, "That header name can't carry a key.")
    prefix = str(raw.get("prefix") or "")
    if len(prefix) > 64 or any(ch in prefix for ch in "\r\n\x00"):
      raise VaultError(400, "The header prefix must be short and on one line.")
    return {"type": "header", "name": name, "prefix": prefix}
  if kind == "query":
    if not QUERY_NAME_RE.fullmatch(name):
      raise VaultError(400, "That query parameter name can't carry a key.")
    return {"type": "query", "name": name}
  if kind == "basic":
    username = _part_name(raw.get("username"), "Basic's username")
    password = _part_name(raw.get("password"), "Basic's password")
    if username == password:
      raise VaultError(400, "Basic's username and password are two different parts.")
    return {"type": "basic", "username": username, "password": password}
  if kind == "slots":
    slots = raw.get("slots")
    if not isinstance(slots, list) or not 1 <= len(slots) <= MAX_SLOTS:
      raise VaultError(400, f"A key is sent in between one and {MAX_SLOTS} slots.")
    slots = [_validate_slot(slot) for slot in slots]
    headers = [slot["name"].lower() for slot in slots if slot["type"] == "header"]
    queries = [slot["name"] for slot in slots if slot["type"] == "query"]
    bodies = [slot for slot in slots if slot["type"] == "body"]
    if len(set(headers)) != len(headers) or len(set(queries)) != len(queries):
      raise VaultError(400, "Two slots name the same header or query parameter.")
    if len({slot["field"] for slot in bodies}) != len(bodies):
      raise VaultError(400, "Two slots name the same body field.")
    if len({slot["format"] for slot in bodies}) > 1:
      raise VaultError(400, "A key's body slots all use one format: json or form.")
    return {"type": "slots", "slots": slots}
  if kind == "aws_sigv4":
    return _validate_aws(raw)
  if kind == "jwt_bearer":
    return _validate_jwt(raw)
  if kind == "oauth2_refresh":
    return _validate_oauth2(raw)
  raise VaultError(400, "A key is sent in a header or a query parameter, as basic, in slots, "
                   "signed for S3-compatible storage (aws_sigv4), as a token from a private key (jwt_bearer), "
                   "or as a token from a sign-in (oauth2_refresh).")


_AWS_S3_ONLY = ("The vault signs only for S3-compatible storage (service s3): other AWS APIs choose "
                "the operation where a site rule can't limit it.")


def _validate_aws(raw: dict) -> dict:
  recipe = {
    "type": "aws_sigv4",
    "access_key_id": _part_name(raw.get("access_key_id"), "The access key id"),
    "secret_access_key": _part_name(raw.get("secret_access_key"), "The secret access key"),
  }
  if raw.get("session_token") is not None:
    recipe["session_token"] = _part_name(raw.get("session_token"), "The session token")
  if len(set(recipe.values())) != len(recipe):
    raise VaultError(400, "An AWS key's id, secret and session token are different parts.")
  for field in ("region", "service"):
    value = str(raw.get(field) or "").strip()
    if not AWS_NAME_RE.fullmatch(value):
      raise VaultError(400, f"Name the AWS {field}, such as {'eu-central-1' if field == 'region' else 's3'}.")
    recipe[field] = value
  if recipe["service"] != AWS_SIGNED_SERVICE:
    raise VaultError(400, _AWS_S3_ONLY)
  return recipe


def _jwt_text(value, what: str) -> str:
  if not isinstance(value, str):
    raise VaultError(400, f"{what} is text.")
  text = value.strip()
  if not text or len(text) > JWT_MAX_CLAIM or any(ch in text for ch in "\r\n\x00"):
    raise VaultError(400, f"{what} is one line of at most {JWT_MAX_CLAIM} characters.")
  return text


def _validate_jwt(raw: dict) -> dict:
  """A token signed with the key's private key, with claims fixed here.

  Sent as ``Authorization: Bearer`` itself, or first exchanged at a fixed
  endpoint: ``google`` (a service account; the scope is required and the
  audience is Google's token endpoint) or ``github`` (an app, for one
  installation). The caller never chooses a claim.
  """
  alg = raw.get("alg") or "RS256"
  if alg not in JWT_ALGS:
    raise VaultError(400, "A token is signed RS256 or ES256.")
  claims_raw = raw.get("claims") or {}
  if not isinstance(claims_raw, dict) or set(claims_raw) - set(JWT_CLAIMS):
    raise VaultError(400, f"A token's claims are only {', '.join(JWT_CLAIMS)}.")
  claims = {name: _jwt_text(value, f"The {name} claim") for name, value in claims_raw.items()}
  lifetime = raw.get("lifetime_secs", JWT_DEFAULT_LIFETIME)
  if isinstance(lifetime, bool) or not isinstance(lifetime, int) or not 60 <= lifetime <= JWT_MAX_LIFETIME:
    raise VaultError(400, f"A token lives between 60 and {JWT_MAX_LIFETIME} seconds.")
  recipe = {"type": "jwt_bearer", "private_key": _part_name(raw.get("private_key"), "The private key"),
            "alg": alg, "claims": claims, "lifetime_secs": lifetime}
  if raw.get("key_id") is not None:
    recipe["key_id"] = _jwt_text(raw["key_id"], "The key id")
  exchange = raw.get("exchange")
  if exchange is None:
    if "iss" not in claims:
      raise VaultError(400, "A token sent as it is names its issuer (the iss claim).")
    return recipe
  kind = exchange.get("kind") if isinstance(exchange, dict) else None
  if kind == "google":
    if alg != "RS256" or "scope" not in claims:
      raise VaultError(400, "A Google service account signs RS256 and names its scope.")
    if claims.get("aud", GOOGLE_AUDIENCE) != GOOGLE_AUDIENCE:
      raise VaultError(400, f"A Google service account's audience is {GOOGLE_AUDIENCE}.")
    claims["aud"] = GOOGLE_AUDIENCE
    recipe["exchange"] = {"kind": "google"}
  elif kind == "github":
    installation = str(exchange.get("installation_id") or "").strip()
    if alg != "RS256" or "iss" not in claims or not re.fullmatch(r"[1-9][0-9]{0,19}", installation):
      raise VaultError(400, "A GitHub App signs RS256, names its app (the iss claim) and one installation id.")
    recipe["lifetime_secs"] = min(lifetime, GITHUB_MAX_LIFETIME)
    recipe["exchange"] = {"kind": "github", "installation_id": installation}
  else:
    raise VaultError(400, "A token is exchanged with google or github, or not at all.")
  return recipe


def _validate_oauth2(raw: dict) -> dict:
  """A sign-in the vault renews: an OAuth client (``client_id``, plain, and
  ``client_secret``; public clients without a secret are not supported) and
  the ``refresh_token`` signing in gives, exchanged at ``token_endpoint`` for access tokens sent as
  ``Authorization: Bearer``. ``client_auth`` sends the client in the form
  (``post``) or as Basic (``basic``). ``revoke_endpoint``, when given, is where
  signing out revokes the refresh token."""
  recipe = {"type": "oauth2_refresh", "client_id": _part_name(raw.get("client_id"), "The client id"),
            "client_secret": _part_name(raw.get("client_secret"), "The client secret")}
  recipe["refresh_token"] = _part_name(raw.get("refresh_token"), "The refresh token")
  if len(set(recipe.values())) != len(recipe):
    raise VaultError(400, "A sign-in's client id, client secret and refresh token are different parts.")
  client_auth = raw.get("client_auth") or "post"
  if client_auth not in OAUTH_CLIENT_AUTH:
    raise VaultError(400, "A sign-in sends its client in the form (post) or as Basic (basic).")
  recipe["client_auth"] = client_auth
  recipe["token_endpoint"] = _endpoint(raw.get("token_endpoint"), "The token endpoint")
  if raw.get("revoke_endpoint") is not None:
    recipe["revoke_endpoint"] = _endpoint(raw.get("revoke_endpoint"), "The revoke endpoint")
  return recipe


def _endpoint(raw, what: str) -> str:
  """An endpoint a recipe names, checked like a site: HTTPS on its usual
  port, an exact host and a path, nothing else (no user, query or fragment)."""
  text = raw.strip() if isinstance(raw, str) else ""
  refusal = VaultError(400, f"{what} is an https address with a path, like https://oauth2.googleapis.com/token.")
  try:
    url = urllib.parse.urlsplit(text)
  except ValueError:
    raise refusal
  host = url.hostname or ""
  if (len(text) > MAX_ENDPOINT or url.scheme != "https" or url.netloc.lower() != host
      or not HOST_RE.fullmatch(host) or host.startswith("*.")
      or not url.path.startswith("/") or "?" in text or "#" in text):
    raise refusal
  try:
    normalized_request_path(url.path)
  except VaultError:
    raise refusal
  return f"https://{host}{url.path}"


def endpoint_target(endpoint: str) -> tuple[str, str]:
  """The host and path of an endpoint ``_endpoint`` checked."""
  url = urllib.parse.urlsplit(endpoint)
  return url.hostname, url.path


def sign_in_part(inject: dict) -> str | None:
  """The part signing in fills (a sign-in's refresh token), or None."""
  return inject["refresh_token"] if inject["type"] == "oauth2_refresh" else None


def recipe_parts(inject: dict) -> list[str]:
  """The parts a validated recipe sends, in the order it names them."""
  kind = inject["type"]
  if kind in ("header", "query"):
    return [VALUE_PART]
  if kind == "basic":
    return [inject["username"], inject["password"]]
  if kind == "aws_sigv4":
    return [inject["access_key_id"], inject["secret_access_key"],
            *([inject["session_token"]] if inject.get("session_token") else [])]
  if kind == "jwt_bearer":
    return [inject["private_key"]]
  if kind == "oauth2_refresh":
    return [inject["client_id"], inject["client_secret"], inject["refresh_token"]]
  names = []
  for slot in inject["slots"]:
    names += TEMPLATE_PART_RE.findall(slot["template"]) if slot["type"] == "header" else [slot["part"]]
  return list(dict.fromkeys(names))


def recipe_fits(inject: dict, part_names) -> list[str]:
  """The parts ``inject`` sends that ``part_names`` lacks (empty when it fits).

  A sign-in's refresh token is never lacking: signing in fills it, so a key
  is saved and approved before anyone signs in (``sign_in_part``)."""
  have = set(part_names) | {sign_in_part(inject)}
  return [name for name in recipe_parts(inject) if name not in have]


def validate_part_specs(raw) -> list[dict]:
  """The parts a request proposes for a new key: names, labels and whether
  each is secret, never values (the owner pastes those on the card)."""
  if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_PARTS:
    raise VaultError(400, f"A key has between one and {MAX_PARTS} parts.")
  specs = []
  for item in raw:
    if not isinstance(item, dict):
      raise VaultError(400, "Each part names itself and says whether it is secret.")
    spec = _part_meta(item, None)
    # A hint for the card: a key file is pasted into a box, not a line.
    if item.get("multiline") is not None:
      if not isinstance(item["multiline"], bool) or (item["multiline"] and not spec["secret"]):
        raise VaultError(400, f"Only a secret part such as a key file has several lines ({spec['name']}).")
      spec["multiline"] = item["multiline"]
    specs.append(spec)
  if len({spec["name"] for spec in specs}) != len(specs):
    raise VaultError(400, "Two parts have the same name.")
  if not any(spec["secret"] for spec in specs):
    raise VaultError(400, "A key has at least one secret part.")
  return specs


def _part_meta(item: dict, existing: dict | None) -> dict:
  """A part's name, label and secrecy; an existing part keeps what ``item`` omits."""
  name = _part_name(item.get("name"), "A part")
  label = item.get("label")
  label = (existing or {}).get("label", "") if label is None else str(label).strip()
  if len(label) > MAX_PART_LABEL or any(ch in label for ch in "\r\n\x00") or BIDI_CONTROLS & set(label):
    raise VaultError(400, f"A part's label is one line of at most {MAX_PART_LABEL} characters, in plain text.")
  secret = item.get("secret")
  if secret is None:
    secret = (existing or {}).get("secret", True)
  if not isinstance(secret, bool):
    raise VaultError(400, f"Part {name} is secret or not: true or false.")
  return {"name": name, "label": label, "secret": secret}


def validate_site(raw) -> dict:
  if not isinstance(raw, dict):
    raise VaultError(400, "Each site needs a host, methods and paths.")
  host = str(raw.get("host") or "").strip().lower().rstrip(".")
  if not HOST_RE.fullmatch(host):
    raise VaultError(400, f"'{host or '(empty)'}' is not a site name like api.example.com.")
  methods = raw.get("methods") or []
  if not isinstance(methods, list) or not methods:
    raise VaultError(400, f"Choose at least one method for {host}.")
  methods = sorted({str(m).upper() for m in methods})
  for method in methods:
    if method not in METHODS:
      raise VaultError(400, f"Unsupported method {method}.")
  paths = raw.get("paths") or []
  if not isinstance(paths, list) or not paths or len(paths) > 20:
    raise VaultError(400, f"Give {host} between one and 20 paths, such as /v1/*.")
  clean_paths = []
  for pattern in paths:
    pattern = str(pattern).strip()
    if not pattern.startswith("/") or len(pattern) > 200 or any(
      ch in pattern for ch in "?#\\\r\n\x00[]"
    ):
      raise VaultError(400, f"Path '{pattern}' must start with / (use * as a wildcard).")
    clean_paths.append(pattern)
  return {"host": host, "methods": methods, "paths": sorted(set(clean_paths))}


LEGACY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def validate_app_id(raw, what: str = "Invalid app id.") -> int:
  if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
    raise VaultError(400, what)
  return raw


def validate_install(raw, app_id) -> str:
  """An app's installation id, which every app grant, request and origin names."""
  if not isinstance(raw, str) or not INSTALL_RE.fullmatch(raw):
    raise VaultError(400, f"App {app_id} needs its installation id (install).")
  return raw


def validate_origin(raw) -> dict:
  """The app (id and installation) and the app's own secret name a key was created for."""
  if not isinstance(raw, dict):
    raise VaultError(400, "A key's origin names an app id, its installation and its secret name.")
  app_id, name = validate_app_id(raw.get("app"), "Invalid origin app id."), raw.get("name")
  if not isinstance(name, str) or not LEGACY_NAME_RE.fullmatch(name):
    raise VaultError(400, "Invalid origin secret name.")
  return {"app": app_id, "install": validate_install(raw.get("install"), app_id), "name": name}


def validate_keep(raw) -> dict:
  """What an app's borrow asks the vault to keep from the site's answer
  (``X-Vault-Keep``): ``{name, parts: [{name, field, label?, secret?}]}``.

  ``name`` is the app's own name for the key (as for ``save_owned``); each
  part names the field of a JSON answer holding its value, as a dotted path
  of object keys (``credentials.client_secret``). Parts are secret unless
  marked ``secret: false``, and at least one is secret.
  """
  if isinstance(raw, str):
    if len(raw) > MAX_KEEP_SPEC:
      raise VaultError(400, "What to keep from the answer is too long.")
    try:
      raw = json.loads(raw)
    except ValueError:
      raise VaultError(400, "Say what to keep from the answer as JSON.") from None
  if not isinstance(raw, dict) or not isinstance(raw.get("parts"), list):
    raise VaultError(400, "Say what to keep from the answer: a name and its parts.")
  name = raw.get("name")
  if not isinstance(name, str) or not LEGACY_NAME_RE.fullmatch(name):
    raise VaultError(400, "Name the key the answer's fields are kept in (letters, digits, . _ or -).")
  specs = validate_part_specs([{k: v for k, v in item.items() if k != "field"} if isinstance(item, dict) else item
                               for item in raw["parts"]])
  for spec, item in zip(specs, raw["parts"]):
    field = item.get("field")
    if not isinstance(field, str) or not KEEP_FIELD_RE.fullmatch(field):
      raise VaultError(400, f"Part {spec['name']} names the answer's field it is kept from, "
                       "like credentials.client_secret.")
    spec["field"] = field
    spec.pop("multiline", None)
  return {"name": name, "parts": specs}


def kept_values(data: bytes, keep: dict) -> dict | None:
  """The value of each part ``keep`` names in JSON answer ``data``, or None
  unless every one is there as text a key can hold."""
  try:
    answer = json.loads(data)
  except ValueError:
    return None
  values = {}
  for part in keep["parts"]:
    node = answer
    for step in part["field"].split("."):
      node = node.get(step) if isinstance(node, dict) else None
    if not isinstance(node, str):
      return None
    try:
      values[part["name"]] = validate_value(node)
    except VaultError:
      return None
  return values


def owned_name_candidates(app_id: int, secret_name: str):
  """Vault names to try for a new app-owned key: always scoped to the app.

  A plain name would let an app plant a key under the name another app later
  asks for, so the owner's approval card would offer the planter's value as
  if it were the owner's own key.
  """
  plain = re.sub(r"[^A-Za-z0-9_-]", "-", secret_name)
  scoped = f"app{int(app_id)}-{plain}"
  yield scoped[:64]
  for n in range(2, 100):
    suffix = f"-{n}"
    yield scoped[:64 - len(suffix)] + suffix


def validate_sites(sites, whose: str) -> list[dict]:
  if sites is None:
    sites = []
  if not isinstance(sites, list) or len(sites) > MAX_SITES:
    raise VaultError(400, f"{whose} can use a key on at most {MAX_SITES} sites.")
  return [validate_site(site) for site in sites]


def validate_grants(raw) -> dict:
  """Who may use a key, and where.

  ``sites`` are where the owner and agents may send it; each app grant has
  its own ``sites``, so approving sites for one app never widens another app
  or the agents. A ``paused`` app keeps its grant and sites but may not use
  the key until it is switched back on. Each app grant names the app's
  ``install``ation as well as its id, and a key grants an app id once.
  """
  if raw is None:
    raw = {}
  if not isinstance(raw, dict):
    raise VaultError(400, "Grants must list apps, agent use and sites.")
  apps = raw.get("apps") or []
  if not isinstance(apps, list) or len(apps) > MAX_LIST:
    raise VaultError(400, "Too many apps.")
  clean_apps = {}
  for grant in apps:
    app_id = grant.get("id") if isinstance(grant, dict) else None
    # Apps are granted by numeric id and installation: names and slugs, and
    # ids alone, can be reused.
    validate_app_id(app_id, f"'{app_id if isinstance(grant, dict) else grant}' is not an app id.")
    paused = grant.get("paused")
    if paused is not None and not isinstance(paused, bool):
      raise VaultError(400, f"App {app_id} is paused or not: true or false.")
    clean_apps[app_id] = {
      "id": app_id, "install": validate_install(grant.get("install"), app_id),
      "sites": validate_sites(grant.get("sites"), "An app"), "paused": bool(paused),
    }
  return {
    "apps": [clean_apps[app_id] for app_id in sorted(clean_apps)],
    "agents": bool(raw.get("agents")),
    "sites": validate_sites(raw.get("sites"), "You and your agents"),
  }


def app_grant(grants: dict, app_id: int, install: str | None) -> dict | None:
  """The grant for app ``app_id`` in installation ``install``, or None.

  A grant not yet stamped with its installation (``install`` None, from a
  store before installations were recorded) names no installation, so it
  matches no app until ``Vault.adopt_installs`` stamps it.
  """
  if install is None:
    return None
  return next((grant for grant in grants.get("apps") or []
               if grant["id"] == app_id and grant.get("install") == install), None)


def origin_holds_grant(record: dict) -> bool:
  """Whether the app that created a key (its ``origin``: id and installation)
  still holds its grant on it, which is what makes the key that app's own."""
  origin = record.get("origin")
  return bool(origin) and any(
    grant["id"] == origin["app"] and grant.get("install") == origin.get("install")
    for grant in record["grants"].get("apps") or []
  )


def without_app(grants: dict, app_id: int) -> list[dict]:
  """Every app grant but app id ``app_id``'s, whatever its installation."""
  return [grant for grant in grants.get("apps") or [] if grant["id"] != app_id]


def widened_apps(before: dict | None, after: dict) -> list[int]:
  """Apps ``after`` lets use the key, or use it somewhere ``before`` did not.

  Compared by what the sites allow, not their text, so removing, narrowing or
  reordering sites never counts as widening. Switching a paused app back on
  does; pausing one only takes use away.
  """
  widened = []
  for grant in after.get("apps") or []:
    old = app_grant(before, grant["id"], grant["install"]) if before else None
    if (old is None or sites_outside(old["sites"], grant["sites"])
        or (old.get("paused") and not grant.get("paused"))):
      widened.append(grant["id"])
  return widened


# ---------------------------------------------------------------------------
# Rules: caller, site, method and path (default deny)
# ---------------------------------------------------------------------------

CALLER_RE = re.compile(r"(app|agent|owner|platform)(?::([A-Za-z0-9_.-]{1,128}))?")
# ``app:<id>:<install>``: an app caller always names its installation.
APP_CALLER_RE = re.compile(r"app:([1-9][0-9]{0,17}):([0-9a-f]{32})")


def parse_caller(header: str | None) -> tuple[str, str]:
  """Return (kind, id) for the caller the server attested, or raise.

  An app's id is ``<app-id>:<install>`` (``app_caller`` splits it): an app
  caller without its installation is refused, so it can never match a grant
  given to another installation that had the same id.
  """
  text = (header or "").strip()
  app = APP_CALLER_RE.fullmatch(text)
  if app:
    return "app", f"{app.group(1)}:{app.group(2)}"
  match = CALLER_RE.fullmatch(text)
  if not match:
    raise VaultError(403, "The caller is not identified.")
  if match.group(1) == "app":
    raise VaultError(403, "App callers are identified by app id and installation.")
  return match.group(1), match.group(2) or ""


def app_caller(ident: str) -> tuple[int, str]:
  """An app caller's (app id, installation), from ``parse_caller``'s id."""
  app_id, _, install = ident.partition(":")
  return int(app_id), install


def caller_text(caller: tuple[str, str]) -> str:
  return f"{caller[0]}:{caller[1]}" if caller[1] else caller[0]


def caller_name(caller: tuple[str, str]) -> str:
  """How a refusal names its caller: an app by its id (the log keeps its installation)."""
  return f"app:{app_caller(caller[1])[0]}" if caller[0] == "app" else caller_text(caller)


def caller_allowed(grants: dict, kind: str, ident: str) -> bool:
  if kind == "owner":
    return True
  if kind == "agent":
    return bool(grants.get("agents"))
  if kind == "app":
    grant = app_grant(grants, *app_caller(ident))
    return grant is not None and not grant.get("paused")
  return False


def caller_sites(grants: dict, kind: str, ident: str) -> list[dict]:
  """Where this caller may send the key: an app only to its own grant's sites."""
  if kind == "app":
    grant = app_grant(grants, *app_caller(ident))
    return grant["sites"] if grant else []
  return grants.get("sites") or []


def normalized_request_path(raw_path: str) -> str:
  """Decode a request path for rule matching, refusing ambiguous forms.

  Dot segments, encoded slashes and backslashes are refused outright: a path
  that means one thing to the rule and another to the server would let a
  narrow grant reach a different endpoint. So are the forms some servers
  decode further than the rule does: a dot segment with path parameters
  (``..;``, which Java servers treat as ``..``), an encoded ``%`` (a second
  decoding pass would reveal ``%2e%2e``) and encoded bytes that are not valid
  UTF-8 (overlong ``%C0%AE`` is a dot to lenient decoders).
  """
  if not raw_path.startswith("/"):
    raise VaultError(400, "The destination path must start with /.")
  if any(not "\x21" <= ch <= "\x7e" for ch in raw_path):
    raise VaultError(400, "Percent-encode spaces and non-ASCII characters in the path.")
  lowered = raw_path.lower()
  if "%2f" in lowered or "%5c" in lowered or "\\" in raw_path or "%00" in lowered:
    raise VaultError(403, "Encoded slashes are not allowed in key requests.")
  if "%25" in lowered:
    raise VaultError(403, "Encoded percent signs are not allowed in key requests.")
  try:
    decoded = urllib.parse.unquote(raw_path, errors="strict")
  except UnicodeDecodeError:
    raise VaultError(403, "Encoded bytes in the path must be valid UTF-8.")
  for segment in decoded.split("/"):
    if segment.split(";", 1)[0] in (".", ".."):
      raise VaultError(403, "Dot segments are not allowed in key requests.")
  if "//" in decoded:
    raise VaultError(403, "Empty path segments are not allowed in key requests.")
  return decoded


def host_matches(pattern: str, host: str) -> bool:
  if pattern.startswith("*."):
    return host.endswith(pattern[1:]) and host != pattern[2:]
  return host == pattern


def _pattern_within(pattern: str, allowed: str) -> bool:
  """Whether every path ``pattern`` matches is matched by ``allowed`` too.

  Matching the narrower pattern's text against the wider one is exact when
  the wider one uses only ``*``: its literal characters must then meet the
  narrower pattern's literal characters, and every wildcard of the narrower
  pattern falls inside one of its ``*``. A ``?`` there is compared only as
  the same text.
  """
  return pattern == allowed or ("?" not in allowed and fnmatch.fnmatchcase(pattern, allowed))


def sites_outside(sites: list[dict], requested: list[dict]) -> list[dict]:
  """The part of ``requested`` that ``sites`` do not already allow.

  Each entry is a host with methods that all lack the same paths, so the
  owner sees exactly what an approval leaves out.
  """
  outside = []
  for want in requested:
    by_paths: dict[tuple, list[str]] = {}
    for method in want["methods"]:
      missing = tuple(
        path for path in want["paths"]
        if not any(
          host_matches(site["host"], want["host"]) and method in site["methods"]
          and any(_pattern_within(path, allowed) for allowed in site["paths"])
          for site in sites
        )
      )
      if missing:
        by_paths.setdefault(missing, []).append(method)
    outside += [
      {"host": want["host"], "methods": methods, "paths": list(paths)}
      for paths, methods in by_paths.items()
    ]
  return outside


def site_allows(sites: list[dict], host: str, method: str, path: str) -> str | None:
  """Return None when some site rule allows the request, else the reason."""
  hosts = [s for s in sites if host_matches(s["host"], host)]
  if not hosts:
    return f"{host} is not an allowed site for this key"
  with_method = [s for s in hosts if method in s["methods"]]
  if not with_method:
    return f"{method} is not allowed on {host}"
  for site in with_method:
    if any(fnmatch.fnmatchcase(path, pattern) for pattern in site["paths"]):
      return None
  return f"{path} is not an allowed path on {host}"


# ---------------------------------------------------------------------------
# Destination pinning and the upstream exchange
# ---------------------------------------------------------------------------

def resolve_public_address(host: str) -> str:
  """Resolve once and pin; refuse unless every address is public.

  Requiring all answers to be global keeps a mixed answer set from steering
  the connection to a private service, and connecting to the pinned address
  closes the gap between check and use (DNS rebinding).
  """
  try:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
  except socket.gaierror:
    raise VaultError(502, f"{host} could not be resolved")
  addresses = []
  for info in infos:
    address = ipaddress.ip_address(info[4][0])
    reached = address
    if address.version == 6 and address in NAT64_PREFIX:
      reached = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if not reached.is_global or reached.is_multicast:
      raise VaultError(403, f"{host} resolves to a non-public address")
    addresses.append(str(address))
  if not addresses:
    raise VaultError(502, f"{host} has no address")
  return addresses[0]


class PinnedHTTPSConnection(http.client.HTTPSConnection):
  """HTTPS to a pre-resolved address, verifying the certificate for the host."""

  def __init__(self, host: str, address: str, timeout: float) -> None:
    super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())
    self._pinned_address = address

  def connect(self) -> None:
    raw = socket.create_connection((self._pinned_address, self.port), self.timeout)
    self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def open_pinned_connection(host: str, timeout: float) -> http.client.HTTPConnection:
  return PinnedHTTPSConnection(host, resolve_public_address(host), timeout)


# JSON's short escapes and the named HTML entities sites commonly emit.
_JSON_SHORT_ESCAPES = {
  '"': '\\"', "\\": "\\\\", "/": "\\/",
  "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t",
}
_NAMED_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;"}
# Encoded forms shorter than this (base64, hex) would hide unrelated text.
MIN_ENCODED_FORM = 8


def _char_echoes(ch: str) -> list[bytes]:
  """Every way an escaping encoder writes one character, longest first."""
  raw = ch.encode()
  units = ch.encode("utf-16-be")
  forms = {
    raw,
    "".join(f"%{byte:02x}" for byte in raw).encode(),
    "".join(f"\\u{int.from_bytes(units[i:i + 2], 'big'):04x}" for i in range(0, len(units), 2)).encode(),
    f"&#{ord(ch)};".encode(),
    f"&#x{ord(ch):x};".encode(),
  }
  if ch == " ":
    forms.add(b"+")
  if ch in _JSON_SHORT_ESCAPES:
    forms.add(_JSON_SHORT_ESCAPES[ch].encode())
  if ch in _NAMED_ENTITIES:
    forms.add(_NAMED_ENTITIES[ch].encode())
  return sorted(forms, key=len, reverse=True)


def _base64_cores(data: bytes) -> set[bytes]:
  """The base64 text ``data`` encodes to wherever it starts in a larger blob.

  Each of the three byte alignments gives different text; the characters that
  also carry neighbouring bytes' bits are left out, so the core is the same
  whatever surrounds the key (``Basic`` credentials, JSON, a token).
  """
  cores = set()
  for offset in range(3):
    encoded = base64.b64encode(b"\0" * offset + data + b"\0\0")
    core = encoded[-(-8 * offset // 6):8 * (offset + len(data)) // 6]
    cores |= {core, core.translate(bytes.maketrans(b"+/", b"-_"))}
  return {core for core in cores if len(core) >= MIN_ENCODED_FORM}


@dataclass(frozen=True)
class SecretEchoes:
  """What an echo of one key can look like, and how long such an echo can be."""
  pattern: re.Pattern
  longest: int

  @property
  def spans_lines(self) -> bool:
    """Whether an echo can contain a newline.

    The pattern is escaped literals in groups joined by ``|``, with letters
    folded only within ASCII, so it can match a newline only where its source
    holds one. Every escaped form is printable ASCII, hex and base64 are too,
    and UTF-8 encodes nothing but a newline itself to a 0x0A byte. What is
    left is a key containing a newline (a PEM private key, say) or one whose
    UTF-16 has a 0x0A byte (U+0A00 to U+0AFF, any U+xx0A such as U+010A).
    """
    return b"\n" in self.pattern.pattern


def _key_echoes(value: str) -> tuple[list[bytes], int]:
  """The alternatives matching one key's echoes, and how long an echo can be."""
  per_char, longest, groups = [], 0, {}
  for ch in value:
    if ch not in groups:
      forms = _char_echoes(ch)
      groups[ch] = (b"(?:" + b"|".join(re.escape(form) for form in forms) + b")", len(forms[0]))
    group, size = groups[ch]
    per_char.append(group)
    longest += size
  data = value.encode()
  whole = [data.hex().encode(), value.encode("utf-16-le"), value.encode("utf-16-be")]
  whole = [form for form in whole if len(form) >= MIN_ENCODED_FORM]
  cores = _base64_cores(data)
  alternatives = [b"(?i:" + b"".join(per_char) + b")", *(b"(?i:" + re.escape(form) + b")" for form in whole),
                  *(re.escape(core) for core in sorted(cores, key=len, reverse=True))]
  longest = max([longest, *map(len, whole), *map(len, cores)])
  return alternatives, longest


def secret_echoes(*values: str) -> SecretEchoes:
  """Match each key wherever a site echoes it, however the site escaped it.

  Escaping is matched per character, so mixed and partial escaping is caught
  too: raw, percent-encoding, JSON ``\\u`` and short escapes, HTML numeric and
  named entities, ``+`` for a space. Letters match in either case, which also
  catches hex digits written either way and an upper-cased echo. Hex, UTF-16
  (either byte order) and base64 at every alignment cover a key the site
  re-encoded whole. A key with several secret parts passes each of them (and
  whatever the vault composed from them). The longest value comes first, so an
  echo of a whole header value wins over the key inside it.
  """
  if not values:
    # Nothing secret was sent: match nothing (an empty pattern matches everywhere).
    return SecretEchoes(re.compile(rb"(?!)"), 0)
  alternatives, longest = [], 0
  for value in sorted(set(values), key=lambda value: (-len(value), value)):
    forms, size = _key_echoes(value)
    alternatives += forms
    longest = max(longest, size)
  # Compiled outside re's process-wide cache: each matcher is large and embeds
  # its key, and keys rotate (an OAuth token on every refresh), so matchers of
  # retired keys would otherwise pile up there until its 512-entry limit.
  return SecretEchoes(re._compiler.compile(b"|".join(alternatives), 0), longest)


def redact(data: bytes, echoes: SecretEchoes, replacement: bytes = REDACTED) -> bytes:
  return echoes.pattern.sub(replacement, data)


class StreamRedactor:
  """Redacts a body that arrives in pieces, exactly as ``redact`` would whole.

  An echo can straddle two pieces, so the last ``longest - 1`` bytes of what
  has arrived always wait for the next piece (or the end), whatever they
  contain: holding back only text that could begin the key would let a site
  echoing a caller's guesses reveal, by when each guess arrives, which ones
  begin the key. Everything before that tail is final and goes out at once.

  When no echo of the key can contain a newline, everything up to the last
  newline is final as well, so an event on a long-lived stream (server-sent
  events end in a blank line) goes out when it is complete rather than when
  the next one arrives. Where that cut falls depends on the key only through
  ``spans_lines``, never on whether what has arrived matches it.
  """

  def __init__(self, echoes: SecretEchoes, replacement: bytes = REDACTED) -> None:
    self.echoes = echoes
    self.replacement = replacement
    self.hold = max(echoes.longest - 1, 0)
    self.release_lines = not echoes.spans_lines
    self.pending = b""

  def feed(self, data: bytes) -> bytes:
    data = self.pending + data
    cut = len(data) - self.hold
    if self.release_lines:
      cut = max(cut, data.rfind(b"\n") + 1)
    if cut <= 0:
      self.pending = data
      return b""
    # From any start before ``cut`` the longest echo fits in what has arrived,
    # or the echo would have to cross a newline, so these matches are the
    # ones whole-body redaction would find.
    out, position = [], 0
    for match in self.echoes.pattern.finditer(data):
      if match.start() >= cut:
        break
      out += [data[position:match.start()], self.replacement]
      position = match.end()
    end = max(position, cut)
    out.append(data[position:end])
    self.pending = data[end:]
    return b"".join(out)

  def finish(self) -> bytes:
    out, self.pending = redact(self.pending, self.echoes, self.replacement), b""
    return out


class Inflater:
  """Decodes a response body piece by piece, so redaction sees what the caller will.

  The vault asks for identity encoding, but a site may compress anyway, and a
  compressed echo of the key would slip past redaction only to be inflated by
  the caller. gzip and deflate are decoded (bounded like any response); any
  other encoding is refused before the answer starts, and so is any transfer
  coding but plain ``chunked``, which the HTTP client would otherwise pass on
  undecoded.
  """

  def __init__(self, headers: list[tuple[str, str]]) -> None:
    transfer = [value.strip().lower() for name, value in headers if name.lower() == "transfer-encoding"]
    if transfer and transfer != ["chunked"]:
      raise VaultError(502, f"The site answered with an unsupported transfer encoding ({', '.join(transfer)}).")
    encodings = [
      token.strip().lower()
      for name, value in headers if name.lower() == "content-encoding"
      for token in value.split(",") if token.strip()
    ]
    encodings = [token for token in encodings if token != "identity"]
    if len(encodings) > 1 or (encodings and encodings[0] not in ("gzip", "x-gzip", "deflate")):
      raise VaultError(502, f"The site answered with an unsupported encoding ({', '.join(encodings)}).")
    self.encoding = encodings[0] if encodings else None
    self.headers = [(name, value) for name, value in headers if name.lower() != "content-encoding"]
    self._inflater = None
    self._head = b""
    self._total = 0

  def _bounded(self, data: bytes) -> bytes:
    self._total += len(data)
    if self._total > MAX_RESPONSE_BYTES:
      raise VaultError(502, "The response is too large for the key vault.")
    return data

  def _start(self, data: bytes):
    if self.encoding != "deflate":
      return zlib.decompressobj(47)  # gzip or zlib framing
    # "deflate" arrives zlib-framed or raw; a zlib header is two bytes whose
    # value is a multiple of 31 and names method 8.
    zlib_framed = len(data) >= 2 and data[0] & 0x0F == 8 and (data[0] * 256 + data[1]) % 31 == 0
    return zlib.decompressobj(15 if zlib_framed else -15)

  def _inflate(self, data: bytes) -> bytes:
    try:
      out = self._inflater.decompress(data, MAX_RESPONSE_BYTES - self._total + 1)
    except zlib.error:
      raise VaultError(502, "The site sent a response that could not be decompressed.")
    if self._inflater.unconsumed_tail:
      raise VaultError(502, "The response is too large for the key vault.")
    return self._bounded(out)

  def feed(self, data: bytes) -> bytes:
    if self.encoding is None or not data:
      return self._bounded(data)
    if self._inflater is None:
      self._head += data
      if len(self._head) < 2:
        return b""
      data, self._head = self._head, b""
      self._inflater = self._start(data)
    return self._inflate(data)

  def finish(self) -> bytes:
    """The rest of the body; a compressed body that stops short is an error."""
    out = b""
    if self._inflater is None:
      if not self._head:
        return b""
      self._inflater = self._start(self._head)
      out = self._inflate(self._head)
    out += self._bounded(self._inflater.flush())
    if not self._inflater.eof:
      raise VaultError(502, "The site's compressed answer ended early.")
    return out


@dataclass(frozen=True)
class UpstreamRequest:
  method: str
  host: str
  target: str
  headers: list[tuple[str, str]]


@dataclass(frozen=True)
class Loan:
  """What one allowed use sends: the recipe, the parts it uses, and which of
  them are secret (redacted from the answer; plain parts are not)."""
  inject: dict
  values: dict
  secret: frozenset

  def echoes(self, *minted: str) -> SecretEchoes:
    """What to redact: every secret part sent, what the vault composed from
    them, and any token it ``minted`` for this use."""
    secrets_sent = [self.values[name] for name in self.values if name in self.secret]
    if self.inject["type"] == "basic":
      # The pair as it travels, should a site echo the header back whole.
      secrets_sent.append(_basic_credentials(self.inject, self.values))
    if self.inject["type"] == "slots":
      # A header built around a secret, should a site echo or re-encode it whole.
      secrets_sent += [header for (_, header), slot in zip(recipe_headers(self.inject, self.values),
                                                           [s for s in self.inject["slots"] if s["type"] == "header"])
                       if set(TEMPLATE_PART_RE.findall(slot["template"])) & self.secret]
    if self.inject["type"] == "jwt_bearer":
      # A private key is never sent; the token made from it is.
      secrets_sent = [value for value in secrets_sent if value != self.values[self.inject["private_key"]]]
    return secret_echoes(*secrets_sent, *minted)


def _basic_credentials(inject: dict, values: dict) -> str:
  pair = f"{values[inject['username']]}:{values[inject['password']]}"
  return base64.b64encode(pair.encode()).decode()


def recipe_headers(inject: dict, values: dict) -> list[tuple[str, str]]:
  """The headers a recipe adds, refused (400) when one can't carry its parts."""
  kind = inject["type"]
  if kind == "header":
    added = [(inject["name"], f"{inject.get('prefix', '')}{values[VALUE_PART]}")]
  elif kind == "basic":
    if ":" in values[inject["username"]]:
      raise VaultError(400, "A Basic username can't contain a colon.")
    added = [("Authorization", "Basic " + _basic_credentials(inject, values))]
  elif kind == "slots":
    added = [(slot["name"], TEMPLATE_PART_RE.sub(lambda m: values[m.group(1)], slot["template"]))
             for slot in inject["slots"] if slot["type"] == "header"]
  else:
    added = []
  for name, header_value in added:
    if any(ch in header_value for ch in "\r\n"):
      raise VaultError(400, f"A part sent in {name} has line breaks, so it can't be sent in a header.")
    try:
      header_value.encode("latin-1")
    except UnicodeEncodeError:
      raise VaultError(400, f"A part sent in {name} has characters a header can't carry.")
  return added


def _recipe_queries(inject: dict, values: dict) -> list[tuple[str, str]]:
  if inject["type"] == "query":
    return [(inject["name"], values[VALUE_PART])]
  if inject["type"] == "slots":
    return [(slot["name"], values[slot["part"]]) for slot in inject["slots"] if slot["type"] == "query"]
  return []


class _JsonNumber(str):
  """A JSON number kept exactly as the caller wrote it."""


def _refuse_constant(name: str):
  raise ValueError(f"{name} is not JSON")


def _json_text(item) -> str:
  if isinstance(item, _JsonNumber):
    return str(item)
  if isinstance(item, str):
    # Escaped as JSON allows, so a lone surrogate the caller sent stays
    # exactly as it was instead of failing to encode.
    return json.dumps(item)
  if item is True:
    return "true"
  if item is False:
    return "false"
  if item is None:
    return "null"
  if isinstance(item, _JsonObject):
    return "{" + ",".join(f"{json.dumps(k)}:{_json_text(v)}" for k, v in item) + "}"
  return "[" + ",".join(_json_text(v) for v in item) + "]"


class _JsonObject(list):
  """A JSON object as the pairs the caller wrote, in order."""


def _media_type(headers: list[tuple[str, str]]) -> str | None:
  value = next((v for k, v in headers if k.lower() == "content-type"), None)
  return value.split(";", 1)[0].strip().lower() if value is not None else None


def recipe_body(
  inject: dict, values: dict, body: bytes | None, headers: list[tuple[str, str]],
) -> tuple[bytes | None, str | None]:
  """The body with the recipe's fields set, and a Content-Type to add (or None).

  The caller's body must be in the slots' format (JSON with a top-level
  object, or a form). No body is an empty one, and then the vault names the
  format itself. A field the caller already gave is replaced, and a JSON body
  with a duplicate top-level member is refused, so how the site resolves a
  duplicate can never decide which value it reads. JSON is written back
  member for member, numbers exactly as given.
  """
  slots = [slot for slot in inject["slots"] if slot["type"] == "body"] if inject["type"] == "slots" else []
  if not slots:
    return body, None
  fmt = slots[0]["format"]
  wanted = BODY_FORMATS[fmt]
  media = _media_type(headers)
  empty = not body
  add_type = None
  if media is None:
    if not empty:
      raise VaultError(400, f"This key goes in a {fmt} body; send it with Content-Type: {wanted}.")
    add_type = wanted
  elif not (media == wanted or (fmt == "json" and media.endswith("+json"))):
    raise VaultError(400, f"This key goes in a {fmt} body; send it with Content-Type: {wanted}.")
  fields = [(slot["field"], values[slot["part"]]) for slot in slots]
  names = {name for name, _ in fields}
  if fmt == "json":
    try:
      parsed = _JsonObject() if empty else json.loads(
        body.decode("utf-8"), object_pairs_hook=_JsonObject,
        parse_float=_JsonNumber, parse_int=_JsonNumber, parse_constant=_refuse_constant,
      )
    except (UnicodeDecodeError, ValueError):
      raise VaultError(400, "The request body is not valid JSON (UTF-8).")
    except RecursionError:
      raise VaultError(400, "The JSON body is nested too deeply.")
    if not isinstance(parsed, _JsonObject):
      raise VaultError(400, "This key goes in a JSON body whose top level is an object.")
    members = [k for k, _ in parsed]
    if len(set(members)) != len(members):
      raise VaultError(400, "The JSON body names a member twice; send each once.")
    kept = _JsonObject((k, v) for k, v in parsed if k not in names)
    kept += fields
    try:
      return _json_text(kept).encode("utf-8"), add_type
    except RecursionError:
      raise VaultError(400, "The JSON body is nested too deeply.")
  try:
    pairs = [] if empty else urllib.parse.parse_qsl(body.decode("ascii"), keep_blank_values=True,
                                                    strict_parsing=True, errors="strict")
  except (UnicodeDecodeError, ValueError):
    raise VaultError(400, "The request body is not a valid form; percent-encode it as UTF-8.")
  pairs = [(k, v) for k, v in pairs if k not in names] + fields
  return urllib.parse.urlencode(pairs).encode("ascii"), add_type


# -- signing ---------------------------------------------------------------

def _aws_quote(text: str) -> str:
  return urllib.parse.quote(text, safe=AWS_UNRESERVED)


def aws_canonical_target(raw_path: str, raw_query: str, service: str) -> tuple[str, str, str, str]:
  """The path and query as sent, and as signed.

  Each path segment is decoded and encoded the AWS way (only unreserved
  characters kept); every service but S3 signs that path encoded once more.
  The query is sorted and encoded the same way, and sent exactly as signed
  so the site computes the same string.
  """
  try:
    wire_path = "/".join(_aws_quote(urllib.parse.unquote(seg, errors="strict")) for seg in raw_path.split("/")) or "/"
    caller_pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True, errors="strict")
  except UnicodeDecodeError:
    raise VaultError(400, "Percent-encode the path and query as UTF-8 for a signed request.")
  signed_path = wire_path if service == "s3" else urllib.parse.quote(wire_path, safe="/" + AWS_UNRESERVED)
  for name, _ in caller_pairs:
    lowered = name.lower()
    if lowered.startswith("x-amz-"):
      # The vault signs requests; it never makes a presigned URL, which would
      # outlive the grant (X-Amz-Expires, X-Amz-Signature and their kin).
      raise VaultError(400, f"A signed request can't carry {name} in its query: the vault signs it.")
    if service == "s3" and lowered in S3_REFUSED_SUBRESOURCES:
      raise VaultError(400, f"Changing a bucket's or object's {name} through a borrowed key is refused.")
  pairs = sorted((_aws_quote(k), _aws_quote(v)) for k, v in caller_pairs)
  query = "&".join(f"{k}={v}" for k, v in pairs)
  return wire_path, signed_path, query, query


def _aws_signed_header(name: str) -> bool:
  lowered = name.lower()
  return lowered in ("host", "content-type", "content-md5") or lowered.startswith("x-amz-")


def aws_sigv4_authorization(
  *, method: str, signed_path: str, signed_query: str, headers: list[tuple[str, str]],
  payload_hash: str, access_key_id: str, secret_access_key: str, region: str, service: str, amz_date: str,
) -> str:
  """The ``Authorization`` value AWS Signature Version 4 gives this request.

  ``headers`` are the request's own, ``X-Amz-Date`` (``amz_date``) included;
  the signature covers ``Host``, ``Content-Type``, ``Content-MD5`` and every
  ``X-Amz-*`` header among them.
  """
  canonical: dict[str, list[str]] = {}
  for name, value in headers:
    if _aws_signed_header(name):
      canonical.setdefault(name.lower(), []).append(" ".join(value.split()))
  names = sorted(canonical)
  canonical_headers = "".join(f"{name}:{','.join(canonical[name])}\n" for name in names)
  signed_headers = ";".join(names)
  request = "\n".join([method, signed_path, signed_query, canonical_headers, signed_headers, payload_hash])
  scope = f"{amz_date[:8]}/{region}/{service}/aws4_request"
  to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(request.encode()).hexdigest()])
  key = ("AWS4" + secret_access_key).encode()
  for step in (amz_date[:8], region, service, "aws4_request"):
    key = hmac.new(key, step.encode(), hashlib.sha256).digest()
  signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
  return (f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
          f"SignedHeaders={signed_headers}, Signature={signature}")


def _b64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _recovery_share(text) -> bytes:
  """An email reset share as given: base64url without padding, 32 bytes."""
  if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", text):
    raise VaultError(400, "Give the reset share.")
  try:
    share = base64.urlsafe_b64decode(text + "=")
  except (binascii.Error, ValueError):
    raise VaultError(400, "Give the reset share.")
  if len(share) != RECOVERY_SHARE_BYTES or _b64url(share) != text:
    raise VaultError(400, "Give the reset share.")
  return share


def jwt_signing_key(text: str):
  """The private key in a PEM part, or in a service-account JSON file pasted
  whole, and the file's ``client_email`` (None for a PEM)."""
  text = text.strip()
  email = None
  if text.startswith("{"):
    try:
      account = json.loads(text)
    except ValueError:
      raise VaultError(400, "The key file is not valid JSON.")
    pem, email = account.get("private_key"), account.get("client_email")
    if not isinstance(pem, str):
      raise VaultError(400, "The key file has no private_key.")
    text = pem
  try:
    key = serialization.load_pem_private_key(text.encode(), password=None)
  except (ValueError, TypeError, UnsupportedAlgorithm):
    raise VaultError(400, "The private key isn't an unencrypted PEM key.")
  return key, email if isinstance(email, str) else None


def sign_jwt(inject: dict, private: str, now: float) -> tuple[str, float]:
  """A JWT with the recipe's claims, signed with ``private``, and when it expires."""
  key, email = jwt_signing_key(private)
  alg = inject["alg"]
  if alg == "RS256" and not isinstance(key, rsa.RSAPrivateKey):
    raise VaultError(400, "RS256 needs an RSA private key.")
  if alg == "ES256" and not (isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name == "secp256r1"):
    raise VaultError(400, "ES256 needs a P-256 private key.")
  claims = dict(inject["claims"])
  if "iss" not in claims:
    if email is None:
      raise VaultError(400, "Name the token's issuer: the iss claim, or a key file with client_email.")
    claims["iss"] = email
  issued = int(now) - (60 if (inject.get("exchange") or {}).get("kind") == "github" else 0)
  expires = int(now) + inject["lifetime_secs"]
  header = {"alg": alg, "typ": "JWT", **({"kid": inject["key_id"]} if inject.get("key_id") else {})}
  payload = {**claims, "iat": issued, "exp": expires}
  signing_input = (_b64url(json.dumps(header, separators=(",", ":")).encode()) + "."
                   + _b64url(json.dumps(payload, separators=(",", ":")).encode()))
  if alg == "RS256":
    signature = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
  else:
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
  return f"{signing_input}.{_b64url(signature)}", float(expires)


def signing_refusal(inject: dict, host: str, path: str) -> str | None:
  """Why a signing key may not reach this destination, or None.

  An AWS key signs only for S3 (a key stored before that rule is refused
  here). Redaction hides only what the vault knows, so an answer carrying a
  fresh credential (an access token, an installation token) would reach the
  caller whole: these are the known places a token key's own authority buys
  one. Any other approved site that mints credentials still hands them out,
  which is why the owner approves only the paths a key needs.
  """
  kind = inject["type"]
  if kind == "aws_sigv4" and inject["service"] != AWS_SIGNED_SERVICE:
    return _AWS_S3_ONLY
  if kind in ("jwt_bearer", "oauth2_refresh") and host in GOOGLE_CREDENTIAL_HOSTS:
    return f"A token from this key can't be sent to {host}: it answers with new credentials."
  if kind == "oauth2_refresh" and any(
    # ``path`` is decoded (``normalized_request_path``); compared loosely, so
    # no spelling of the endpoint reaches it with the key's token.
    (host, path.rstrip("/").lower()) == (end_host, urllib.parse.unquote(end_path).rstrip("/").lower())
    for end_host, end_path in (endpoint_target(inject[field]) for field in ("token_endpoint", "revoke_endpoint")
                               if inject.get(field))
  ):
    return "A sign-in's token and revoke endpoints are reached only by the vault itself."
  if kind == "jwt_bearer" and inject.get("exchange") is None and GITHUB_TOKEN_PATH_RE.search(path):
    return "An installation token is made inside the vault (exchange github), never handed to a caller."
  return None


def build_upstream_request(
  *, method: str, host: str, raw_path: str, raw_query: str,
  caller_headers: list[tuple[str, str]], loan: Loan, body: bytes | None = None,
  bearer: str | None = None, now: float | None = None,
) -> tuple[UpstreamRequest, bytes | None]:
  """Place the key's parts as its recipe says and drop anything that could
  displace them: the caller's own header or query parameter with a slot's
  name never travels, nor a body field a slot fills. A ``jwt_bearer`` or
  ``oauth2_refresh`` key is sent as the token the vault minted or renewed
  (``bearer``); an ``aws_sigv4`` request is signed last, over exactly what
  goes out, at ``now``."""
  inject, values = loan.inject, loan.values
  added_headers = recipe_headers(inject, values)
  if inject["type"] in TOKEN_RECIPES:
    added_headers = [("Authorization", f"Bearer {bearer}")]
  slots = {name.lower() for name, _ in added_headers}
  if inject["type"] == "aws_sigv4":
    slots |= set(AWS_SET_BY_VAULT)
  body, content_type = recipe_body(inject, values, body, caller_headers)
  headers = []
  for name, header_value in caller_headers:
    lowered = name.lower()
    # An obsolete folded line reaches here as a value spanning lines; sent
    # on, the site could read its continuation as a header of its own.
    if "\r" in header_value or "\n" in header_value:
      raise VaultError(400, f"The {name} header is folded over several lines; send it on one line.")
    if (
      lowered in HOP_BY_HOP or lowered in METHOD_OVERRIDE_HEADERS or lowered in URL_OVERRIDE_HEADERS
      # A ranged answer could carry an echoed key in slices that redaction,
      # which matches the whole value, would never recognise.
      or lowered in ("host", "content-length", "accept-encoding", "range", "if-range")
      or lowered.startswith("x-vault-") or lowered.startswith("proxy-")
      or lowered in slots
    ):
      continue
    headers.append((name, header_value))
  headers.append(("Host", host))
  # Identity encoding keeps an echoed key visible to redaction.
  headers.append(("Accept-Encoding", "identity"))
  if content_type is not None:
    headers.append(("Content-Type", content_type))
  headers += added_headers
  query = raw_query
  queries = _recipe_queries(inject, values)
  if queries:
    names = {name for name, _ in queries}
    pairs = [
      (k, v) for k, v in urllib.parse.parse_qsl(raw_query, keep_blank_values=True)
      if k not in names
    ]
    query = urllib.parse.urlencode(pairs + queries)
  if inject["type"] == "aws_sigv4":
    return _aws_signed(method, host, raw_path, query, headers, body, inject, values, now)
  target = raw_path + (f"?{query}" if query else "")
  return UpstreamRequest(method=method, host=host, target=target, headers=headers), body


def _aws_signed(method, host, raw_path, raw_query, headers, body, inject, values, now):
  for name, value in headers:
    if name.lower().startswith(AWS_REFUSED_HEADER_PREFIXES):
      raise VaultError(400, f"A signed request can't carry {name}: it reads outside the paths the key may reach.")
    if name.lower().startswith(AWS_ACCESS_HEADER_PREFIXES):
      raise VaultError(400, f"Setting {name} through a borrowed key is refused: "
                       "it changes the object's access or retention.")
    if _aws_signed_header(name) and not value.isascii():
      # The signature covers its bytes as UTF-8 while HTTP carries Latin-1.
      raise VaultError(400, f"The {name} header must be plain ASCII on a signed request.")
  wire_path, signed_path, wire_query, signed_query = aws_canonical_target(raw_path, raw_query, inject["service"])
  amz_date = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() if now is None else now))
  payload_hash = hashlib.sha256(body or b"").hexdigest()
  headers = [*headers, ("X-Amz-Date", amz_date)]
  if inject["service"] == "s3":
    # S3 and stores speaking its API need the payload hash as a header.
    headers.append(("X-Amz-Content-Sha256", payload_hash))
  if inject.get("session_token"):
    headers.append(("X-Amz-Security-Token", values[inject["session_token"]]))
  authorization = aws_sigv4_authorization(
    method=method, signed_path=signed_path, signed_query=signed_query, headers=headers,
    payload_hash=payload_hash, access_key_id=values[inject["access_key_id"]],
    secret_access_key=values[inject["secret_access_key"]], region=inject["region"],
    service=inject["service"], amz_date=amz_date,
  )
  headers.append(("Authorization", authorization))
  target = wire_path + (f"?{wire_query}" if wire_query else "")
  return UpstreamRequest(method=method, host=host, target=target, headers=headers), body


# ---------------------------------------------------------------------------
# Encrypted store and usage log
# ---------------------------------------------------------------------------

def _now() -> str:
  return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _now_precise() -> str:
  """Now to the microsecond, for when a request was asked: a deletion stamp
  is compared against it (``Vault.forget_chat``)."""
  return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _instant(text: str) -> datetime:
  """A stored or given ISO time as an aware UTC datetime (naive means UTC)."""
  moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
  return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _atomic_write(path: Path, data: bytes) -> None:
  fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
  try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as handle:
      handle.write(data)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(tmp, path)
  except BaseException:
    try:
      os.unlink(tmp)
    except FileNotFoundError:
      pass
    raise


class KeyLocked(VaultError):
  """A locked key that is not unlocked right now (HTTP 423)."""

  def __init__(self, name: str) -> None:
    super().__init__(423, f"{name} is locked. The owner unlocks it in Settings › Keys.")


class LockKeys:
  """The lock's private halves: X25519, and ML-KEM-768 once the lock is hybrid."""

  def __init__(self, x25519: X25519PrivateKey, mlkem: MLKEM768PrivateKey) -> None:
    self.x25519 = x25519
    self.mlkem = mlkem

  @classmethod
  def generate(cls) -> "LockKeys":
    return cls(X25519PrivateKey.generate(), MLKEM768PrivateKey.generate())

  def raw(self) -> bytes:
    return self.x25519.private_bytes_raw() + self.mlkem.private_bytes_raw()

  @classmethod
  def from_raw(cls, raw: bytes) -> "LockKeys":
    return cls(X25519PrivateKey.from_private_bytes(raw[:32]), MLKEM768PrivateKey.from_seed_bytes(raw[32:]))


def _recovery_revision(value, *, optional: bool = False) -> str | None:
  """The account's revision of its share, as given (None only if ``optional``)."""
  if value is None and optional:
    return None
  if not isinstance(value, str) or not 0 < len(value) <= MAX_RECOVERY_REVISION:
    raise VaultError(400, "Give the reset share's revision.")
  return value


class KeyLock:
  """The owner's vault password, and the lock it opens.

  The lock is a hybrid key pair: X25519 and ML-KEM-768, so a value sealed to
  it stays sealed unless both are broken, including by a future quantum
  computer reading a copy of today's files. Its public halves are stored
  plainly, so any trusted caller can lock a key or replace a locked key's
  value without the password. Its private halves are stored only wrapped
  under a key derived from the password (Argon2id), so nothing on disk, and
  no one with the vault's files or its master key, can open a locked key.
  The vault holds the private halves only while it opens what one unlock
  asks for, then drops them.

  A lock made before the hybrid one has only X25519 (``version`` 1). The
  first time its password is given, the lock gains an ML-KEM-768 half under
  the same password, and the vault reseals what was locked with X25519 alone
  (``Vault._reseal_to_hybrid``). Until then it seals as it always did.

  Changing the password rewraps the same private halves, so no locked key is
  resealed. ``lock.json`` is absent until the owner sets a password.

  Email reset (optional, ``recovery`` in ``lock.json``): the same private
  halves wrapped again, under a key derived from a random recovery key R
  split as R = A XOR B. The lock keeps A and the wrap; B leaves the vault
  once, for the owner's mobius.you account, which hands it back only for a
  code it emailed. Resetting with B rewraps the private halves under a new
  password and makes a fresh split. A lock without ``recovery`` (any lock
  made before it) works as before.

  Each such split has a random ``generation``, which the account stores as
  its share's revision. The account keeps one share per Möbius, and every
  write to it is conditional on the revision it replaces, so a write that
  arrives late, after a newer one, changes nothing; a revision never comes
  back once replaced or deleted. Each split records the revision its upload
  replaces (``replaces``). Whenever the server learns which revision the
  account holds (``account_holds``: its answer to an upload, a read, or a
  code redeemed), that split is confirmed: email reset is on while the
  account holds the confirmed split's B. Every other split goes then, but
  for one whose upload replaces that very revision and may still land.
  So the lock keeps (``recovery``, a list, oldest first) the confirmed split
  until a newer one is confirmed, a used one until its successor is (a reset
  whose answer was lost is made again with the same B), and one whose upload
  outcome is unknown until the account's revision shows it can no longer
  land. Turning email reset off, or a new lock, drops them all and remembers
  their generations (``recovery_dropped``), so a share of one of them that
  the account still holds, or that lands there late, is removed by exactly
  that revision, and nothing newer ever is.
  """

  def __init__(self, path: Path) -> None:
    self.path = path
    self._stored = json.loads(path.read_bytes()) if path.exists() else None
    # One guess at a time: each one holds Argon2id's memory, and guesses in
    # parallel would only speed up guessing.
    self._deriving = threading.Lock()

  @property
  def is_set(self) -> bool:
    return self._stored is not None

  @property
  def is_hybrid(self) -> bool:
    return self._stored is not None and "mlkem_public" in self._stored

  @property
  def _splits(self) -> list[dict]:
    """The email reset splits kept, oldest first."""
    recovery = (self._stored or {}).get("recovery")
    return list(recovery) if isinstance(recovery, list) else []

  @property
  def has_recovery(self) -> bool:
    return bool(self._splits)

  @property
  def recovery_handed_over(self) -> bool:
    """Whether the account confirmed it took the B of a split kept here."""
    return self.recovery_generation is not None

  @property
  def recovery_generation(self) -> str | None:
    """The confirmed split's generation: the revision the account holds
    while email reset is on."""
    return next((split.get("generation") for split in self._splits if split.get("handed_over") is True), None)

  @property
  def _dropped(self) -> list[str]:
    """Generations of splits dropped here whose B the account may hold."""
    dropped = (self._stored or {}).get("recovery_dropped")
    return [item for item in dropped if isinstance(item, str)] if isinstance(dropped, list) else []

  def seal(self, value: bytes, bound_to: bytes) -> dict:
    """``value`` sealed so only the password opens it."""
    stored = self._stored
    if stored is None:
      raise VaultError(409, "Set a vault password in Settings › Keys before locking a key.")
    public = X25519PublicKey.from_public_bytes(base64.b64decode(stored["public"]))
    public_bytes = public.public_bytes_raw()
    ephemeral = X25519PrivateKey.generate()
    ephemeral_bytes = ephemeral.public_key().public_bytes_raw()
    shared = ephemeral.exchange(public)
    sealed = {"locked": base64.b64encode(ephemeral_bytes).decode()}
    if "mlkem_public" in stored:
      kem_shared, kem = MLKEM768PublicKey.from_public_bytes(
        base64.b64decode(stored["mlkem_public"])).encapsulate()
      box = self._hybrid_box(shared, kem_shared, ephemeral_bytes, public_bytes, kem)
      sealed["kem"] = base64.b64encode(kem).decode()
    else:
      box = self._box(shared, ephemeral_bytes, public_bytes)
    nonce = secrets.token_bytes(12)
    return {**sealed, "nonce": base64.b64encode(nonce).decode(),
            "sealed": base64.b64encode(box.encrypt(nonce, value, bound_to)).decode()}

  @staticmethod
  def is_hybrid_seal(part: dict) -> bool:
    return "kem" in part

  @staticmethod
  def _box(shared: bytes, ephemeral: bytes, public: bytes) -> AESGCM:
    return AESGCM(HKDF(hashes.SHA256(), 32, salt=None, info=LOCK_INFO + ephemeral + public).derive(shared))

  @staticmethod
  def _hybrid_box(shared: bytes, kem_shared: bytes, ephemeral: bytes, public: bytes, kem: bytes) -> AESGCM:
    # Both secrets feed one key, bound to the X25519 exchange it came from
    # (ML-KEM binds its own ciphertext), as X-Wing combines them.
    return AESGCM(HKDF(hashes.SHA256(), 32, salt=None,
                       info=LOCK_HYBRID_INFO + ephemeral + public + kem).derive(kem_shared + shared))

  @classmethod
  def open(cls, private: LockKeys, part: dict, bound_to: bytes) -> bytes:
    try:
      ephemeral = base64.b64decode(part["locked"])
      shared = private.x25519.exchange(X25519PublicKey.from_public_bytes(ephemeral))
      public = private.x25519.public_key().public_bytes_raw()
      if cls.is_hybrid_seal(part):
        kem = base64.b64decode(part["kem"])
        box = cls._hybrid_box(shared, private.mlkem.decapsulate(kem), ephemeral, public, kem)
      else:
        box = cls._box(shared, ephemeral, public)
      return box.decrypt(base64.b64decode(part["nonce"]), base64.b64decode(part["sealed"]), bound_to)
    except (InvalidTag, binascii.Error, KeyError, TypeError, ValueError):
      raise VaultError(500, "This key can't be decrypted.")

  @staticmethod
  def _kek(password: str, kdf: dict) -> AESGCM:
    derived = Argon2id(salt=base64.b64decode(kdf["salt"]), length=32, iterations=kdf["iterations"],
                       lanes=kdf["lanes"], memory_cost=kdf["memory_kib"]).derive(password.encode())
    return AESGCM(derived)

  def private_for(self, password) -> LockKeys:
    """The lock's private halves, or a refusal when ``password`` is not the
    vault password. A lock from before the hybrid one gains its ML-KEM half
    here, wrapped under the same password."""
    if self._stored is None:
      raise VaultError(409, "No vault password is set.")
    if not isinstance(password, str) or not password:
      raise VaultError(400, "Give the vault password.")
    with self._deriving:
      stored = self._stored
      kek = self._kek(password[:MAX_LOCK_PASSWORD], stored["kdf"])
      try:
        raw = kek.decrypt(base64.b64decode(stored["nonce"]), base64.b64decode(stored["wrapped"]), LOCK_INFO)
      except InvalidTag:
        raise VaultError(403, "That isn't the vault password.")
      if "mlkem_public" in stored:
        return LockKeys.from_raw(raw)
      keys = LockKeys(X25519PrivateKey.from_private_bytes(raw), MLKEM768PrivateKey.generate())
      # Same password, so the same derived key wraps both halves; a fresh nonce.
      # Email reset needs the hybrid lock, so an X25519-only one has none.
      self._save(kek, stored["kdf"], keys, recovery=None, dropped=self._dropped)
      return keys

  @staticmethod
  def check_new_password(password) -> None:
    if not isinstance(password, str) or len(password) < MIN_LOCK_PASSWORD:
      raise VaultError(400, f"Use a vault password of at least {MIN_LOCK_PASSWORD} characters.")
    if len(password) > MAX_LOCK_PASSWORD:
      raise VaultError(400, f"Use a vault password of at most {MAX_LOCK_PASSWORD} characters.")

  def set_password(self, password, private: LockKeys | None) -> None:
    """Wrap ``private`` (a new lock when None) under ``password`` and save it.
    The same lock keeps its email reset; a new lock has none."""
    self.check_new_password(password)
    kdf = {**LOCK_KDF, "salt": base64.b64encode(secrets.token_bytes(16)).decode()}
    with self._deriving:
      if private is not None and self._stored is not None and self._same_lock(private):
        recovery, dropped = self._splits, self._dropped
      else:
        recovery, dropped = None, self._dropping(self._splits)
      self._save(self._kek(password, kdf), kdf, private or LockKeys.generate(), recovery=recovery,
                 dropped=dropped)

  def _same_lock(self, private: LockKeys) -> bool:
    """Whether ``private`` is this lock's (a change can race a replacement)."""
    public = base64.b64encode(private.x25519.public_key().public_bytes_raw()).decode()
    return self._stored is not None and hmac.compare_digest(self._stored["public"], public)

  def _save(self, kek: AESGCM, kdf: dict, private: LockKeys, *, recovery: list | None,
            dropped: list[str]) -> None:
    """Write the lock: its public halves plainly, its private halves wrapped
    under ``kek``, and the email reset splits of the same halves when given
    (with ``_deriving`` held)."""
    nonce = secrets.token_bytes(12)
    stored = {"version": 2, "kdf": kdf,
              "public": base64.b64encode(private.x25519.public_key().public_bytes_raw()).decode(),
              "mlkem_public": base64.b64encode(private.mlkem.public_key().public_bytes_raw()).decode(),
              "nonce": base64.b64encode(nonce).decode(),
              "wrapped": base64.b64encode(kek.encrypt(nonce, private.raw(), LOCK_INFO)).decode()}
    self._write(self._with_recovery(stored, recovery, dropped))

  @staticmethod
  def _with_recovery(stored: dict, recovery: list | None, dropped: list[str]) -> dict:
    # ``recovery_settling_until`` is what a lock from before revisions kept.
    stored = {key: value for key, value in stored.items()
              if key not in ("recovery", "recovery_dropped", "recovery_settling_until")}
    if recovery:
      stored["recovery"] = recovery
    if dropped:
      stored["recovery_dropped"] = dropped
    return stored

  def _write(self, stored: dict) -> None:
    _atomic_write(self.path, json.dumps(stored, indent=1, sort_keys=True).encode())
    self._stored = stored

  # -- email reset ---------------------------------------------------------

  @staticmethod
  def _recovery_box(recovery_key) -> AESGCM:
    return AESGCM(HKDF(hashes.SHA256(), 32, salt=None, info=LOCK_RECOVERY_INFO).derive(bytes(recovery_key)))

  @classmethod
  def _split(cls, private: LockKeys, replaces: str | None) -> tuple[dict, bytes]:
    """A fresh recovery wrap of ``private`` (a new generation, not handed
    over yet, and the account's revision its upload replaces) and the share
    B that opens it with the A it keeps. R itself is wiped (as far as Python
    allows)."""
    recovery_key = bytearray(secrets.token_bytes(RECOVERY_SHARE_BYTES))
    kept = secrets.token_bytes(RECOVERY_SHARE_BYTES)
    try:
      share = bytes(r ^ a for r, a in zip(recovery_key, kept))
      nonce = secrets.token_bytes(12)
      wrapped = cls._recovery_box(recovery_key).encrypt(nonce, private.raw(), LOCK_RECOVERY_INFO)
    finally:
      recovery_key[:] = bytes(len(recovery_key))
    return {"share": base64.b64encode(kept).decode(), "nonce": base64.b64encode(nonce).decode(),
            "wrapped": base64.b64encode(wrapped).decode(), "generation": _b64url(secrets.token_bytes(16)),
            "handed_over": False, "replaces": replaces}, share

  def _dropping(self, splits: list[dict]) -> list[str]:
    """The dropped generations once ``splits`` go too (the newest kept)."""
    dropped = [*self._dropped, *(split["generation"] for split in splits if isinstance(split.get("generation"), str))]
    return dropped[-MAX_RECOVERY_SPLITS:]

  def _open_split(self, split: dict, share: bytes) -> LockKeys | None:
    """The private halves ``split`` wraps, given its B (None if B doesn't open it)."""
    recovery_key = bytearray(RECOVERY_SHARE_BYTES)
    try:
      kept = base64.b64decode(split["share"])
      if len(kept) != RECOVERY_SHARE_BYTES or len(share) != RECOVERY_SHARE_BYTES:
        return None
      for at in range(RECOVERY_SHARE_BYTES):
        recovery_key[at] = kept[at] ^ share[at]
      raw = self._recovery_box(recovery_key).decrypt(
        base64.b64decode(split["nonce"]), base64.b64decode(split["wrapped"]), LOCK_RECOVERY_INFO)
      private = LockKeys.from_raw(raw)
    except (InvalidTag, binascii.Error, KeyError, TypeError, ValueError):
      return None
    finally:
      recovery_key[:] = bytes(RECOVERY_SHARE_BYTES)
    return private if self._same_lock(private) else None

  @staticmethod
  def _held(splits: list[dict], revision: str) -> list[dict] | None:
    """``splits`` once the account holds split ``revision``'s B: that one
    confirmed, and the others gone but for one whose upload replaces that
    revision (it may still land); None when no split kept is ``revision``."""
    if not any(split.get("generation") == revision for split in splits):
      return None
    return [{**split, "handed_over": True} if split.get("generation") == revision else split
            for split in splits
            if split.get("generation") == revision
            or (split.get("handed_over") is not True and split.get("replaces") == revision)]

  @staticmethod
  def _bounded(splits: list[dict]) -> list[dict]:
    """``splits`` within ``MAX_RECOVERY_SPLITS``: the oldest never confirmed
    go first (the newest, just made, always stays)."""
    splits = list(splits)
    while len(splits) > MAX_RECOVERY_SPLITS:
      oldest = next((index for index, split in enumerate(splits[:-1]) if split.get("handed_over") is not True), 0)
      del splits[oldest]
    return splits

  def add_recovery(self, private: LockKeys, replaces: str | None) -> tuple[bytes, str]:
    """Make a fresh split, whose upload replaces the account's revision
    ``replaces``: returns B, the share that leaves the vault, and the
    split's generation. The splits kept already stay until the account is
    seen holding another, so a working email reset keeps working if this B
    never reaches the account."""
    with self._deriving:
      if not self._same_lock(private):
        raise VaultError(409, "The vault password changed meanwhile. Try again.")
      if "mlkem_public" not in self._stored:
        raise VaultError(409, "Give the vault password once more first.")
      split, share = self._split(private, replaces)
      self._write(self._with_recovery(self._stored, self._bounded([*self._splits, split]), self._dropped))
      return share, split["generation"]

  def account_holds(self, revision, held: bool) -> str | None:
    """The account holds revision ``revision`` (a share when ``held``, else
    a deleted one or none). Holding a split kept here confirms it (see
    ``_held``). Answers ``revision`` when it is a split dropped here: that
    share opens nothing, and the server removes it from the account."""
    if not isinstance(revision, str) or not held:
      return None
    with self._deriving:
      splits = self._held(self._splits, revision)
      if splits is None:
        return revision if revision in self._dropped else None
      if splits != self._splits:
        self._write(self._with_recovery(self._stored, splits, self._dropped))
      return None

  def drop_recovery(self, share: bytes | None = None) -> None:
    """Turn email reset off (every split, remembered as dropped); given
    ``share``, drop only the split it opens (undoing a turn-on whose share
    the account wrote nowhere)."""
    with self._deriving:
      splits = self._splits
      if not splits:
        return
      if share is None:
        self._write(self._with_recovery(self._stored, None, self._dropping(splits)))
        return
      index = next((index for index, split in enumerate(splits) if self._open_split(split, share) is not None), None)
      if index is None:
        raise VaultError(403, "That reset share doesn't open this vault.")
      del splits[index]
      self._write(self._with_recovery(self._stored, splits, self._dropped))

  def reset_with_share(self, share: bytes, revision: str, password) -> tuple[LockKeys, bytes, str]:
    """Set a new password given B, which the account held as ``revision``,
    instead of the old password: the same private halves, rewrapped under
    ``password`` with the same Argon2id parameters, and a fresh split that
    replaces that revision. The split B opened is confirmed (the account
    held it) and stays until the fresh one is: until then the account still
    holds B, and a reset whose answer was lost can be made again with it.
    Returns the halves, the new B and its generation."""
    self.check_new_password(password)
    with self._deriving:
      splits = self._splits
      if not splits:
        raise VaultError(409, "Email reset is not turned on for this vault.")
      used = next((split for split in splits if split.get("generation") == revision), None)
      private = self._open_split(used, share) if used is not None else None
      if private is None:
        raise VaultError(403, "That reset share doesn't open this vault.")
      kdf = {**LOCK_KDF, "salt": base64.b64encode(secrets.token_bytes(16)).decode()}
      split, fresh = self._split(private, revision)
      recovery = self._bounded([*self._held(splits, revision), split])
      self._save(self._kek(password, kdf), kdf, private, recovery=recovery, dropped=self._dropped)
      return private, fresh, split["generation"]


class Vault:
  """The encrypted key store, its grants, its counters and its logs.

  Two logs, neither holding a value: ``usage.jsonl`` records traffic through
  the use path (any caller can make a lot of it), ``audit.jsonl`` records
  reads, changes, grants and requests (only trusted callers or capped asks
  make those). Counters live in ``stats.json`` so they never depend on how
  much log is left.

  Every change goes through ``_change``: it takes effect only once written,
  so the vault never acts on a grant, a deletion or a purge it would lose at
  restart.
  """

  def __init__(self, data_dir: Path) -> None:
    self.dir = data_dir
    self.store_path = data_dir / "keys.json"
    self.master_path = data_dir / "master.key"
    self.usage_path = data_dir / "usage.jsonl"
    self.audit_path = data_dir / "audit.jsonl"
    self.stats_path = data_dir / "stats.json"
    self.requests_path = data_dir / "requests.json"
    self._lock = threading.RLock()
    self._changing = False
    self._audit_after_save: list[dict] | None = None  # a list while a change runs
    self._last_stamp_ms = 0
    self._prepare_folder()
    self._aead = AESGCM(self._load_master_key())
    self.lock = KeyLock(data_dir / "lock.json")
    # What unlocks opened, in memory only: per key, when it locks again and
    # each locked part's value by the nonce it was sealed with, so a value
    # replaced or a key deleted and made again never matches a stale entry.
    self._unlocked: dict[str, dict] = {}
    # Locked values sealed by the running ``put_key`` (nonce -> value), so a
    # value saved while its key is unlocked stays usable for the rest of the
    # unlock: an app refreshing its token must not lock itself out.
    self._fresh_seals: dict[str, str] | None = None
    records, migrated = self._load_records()
    if migrated:
      self._write_store(records)
    self._records = records
    self._refuse_a_master_key_that_opens_nothing()
    self._requests = self._load_requests()
    self._stats = self._load_stats()
    if not self.stats_path.exists():
      self._write_stats(self._stats)

  def _prepare_folder(self) -> None:
    # Reasserted at every start instead of trusting what is found.
    self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(self.dir, 0o700)
    for child in self.dir.iterdir():
      if child.is_file() and not child.is_symlink():
        os.chmod(child, 0o600)
    ignore = self.dir / ".gitignore"
    if not ignore.exists():
      # Keeps the folder out of the /data safety-net repository regardless of
      # which image-owned ignore template is installed.
      _atomic_write(ignore, b"*\n")

  def _load_master_key(self) -> bytes:
    if self.master_path.exists():
      key = self.master_path.read_bytes()
      if len(key) != 32:
        raise SystemExit("key vault: master key is damaged; refusing to start")
      return key
    key = secrets.token_bytes(32)
    if self.store_path.exists():
      raise SystemExit("key vault: master key missing for an existing store; refusing to start")
    _atomic_write(self.master_path, key)
    return key

  def _refuse_a_master_key_that_opens_nothing(self) -> None:
    """A master key from another store would start cleanly, then fail every read and borrow."""
    if self._records and not any(self._opens(name, record) for name, record in self._records.items()):
      raise SystemExit("key vault: the master key opens none of the stored keys; refusing to start")

  def _load_records(self) -> tuple[dict, bool]:
    """The stored keys, and whether an older store was migrated."""
    if not self.store_path.exists():
      return {}, False
    raw = self.store_path.read_bytes()
    payload = json.loads(raw)
    records = payload.get("keys") or {}
    version = payload.get("version")
    if version not in (1, 2, 3, STORE_VERSION):
      raise SystemExit("key vault: unknown store version; refusing to start")
    if version == 1:
      records = {name: _migrated_from_version_one(name, record) for name, record in records.items()}
    for record in records.values():
      for grant in (record.get("grants") or {}).get("apps") or []:
        grant.setdefault("paused", False)
        # Before version 3 a grant named only an app id: unstamped until the
        # platform names the installation that id belongs to.
        grant.setdefault("install", None)
      if record.get("origin"):
        record["origin"].setdefault("install", None)
    if version != STORE_VERSION:
      records = {name: _migrated_to_parts(record) for name, record in records.items()}
    # Rewritten at start when it is older (installation ids to stamp) or its
    # label doesn't match what it holds: version 3 holding parts would stop an
    # older vault, and version 4 holding only single values needlessly would.
    return records, version < 3 or version != _store_payload(records)["version"]

  def _load_requests(self) -> dict:
    """Open requests. A damaged file is set aside rather than stopping the vault:
    losing pending asks only means their apps ask again."""
    if not self.requests_path.exists():
      return {}
    try:
      payload = json.loads(self.requests_path.read_text())
      requests = (payload.get("requests") or {}) if isinstance(payload, dict) else None
      if not isinstance(requests, dict) or not all(map(_is_stored_request, requests.values())):
        raise ValueError("unexpected shape")
      for item in requests.values():
        item.setdefault("requester", "app")  # stored before agents could ask
        if item["requester"] == "app":
          item.setdefault("install", None)  # unstamped, as a store's grants (STORE_VERSION)
    except ValueError as exc:
      aside = self.requests_path.with_name(f"{self.requests_path.name}.damaged-{int(time.time())}")
      os.replace(self.requests_path, aside)
      print(f"key vault: {self.requests_path.name} is damaged ({type(exc).__name__}); moved it to "
            f"{aside.name} and started with no open requests", file=sys.stderr, flush=True)
      return {}
    return requests

  def _load_stats(self) -> dict:
    if self.stats_path.exists():
      return json.loads(self.stats_path.read_text()).get("keys") or {}
    # A store from before counters existed: count what its log still holds once.
    stats: dict[str, dict] = {}
    for entry in reversed(self.usage(limit=None)):
      if entry.get("key") in self._records:
        _count(stats.setdefault(entry["key"], _empty_stats()), entry["outcome"], entry["ts"])
    return stats

  def _write_store(self, records: dict) -> None:
    _atomic_write(self.store_path, json.dumps(_store_payload(records), indent=1, sort_keys=True).encode())

  def _write_requests(self, requests: dict) -> None:
    _atomic_write(self.requests_path, json.dumps({"requests": requests}, indent=1, sort_keys=True).encode())

  def _write_stats(self, stats: dict) -> None:
    _atomic_write(self.stats_path, json.dumps({"keys": stats}, sort_keys=True).encode())

  @contextlib.contextmanager
  def _change(self):
    """Change keys, requests and counters; the change takes effect once written.

    The body edits copies under the lock (no reader sees them before then).
    Each file whose part changed is then written atomically; a part whose
    write fails (a full disk) is put back as it is on disk, and the error
    goes to the caller, so retrying the change really saves it. A refusal
    raised by the body discards the whole change. A change made inside
    another joins it. Every change ends by retiring the asks for a fresh
    value it left without a grant to justify them (``_retire_lost_renewals``).

    The body audits itself with ``_audit_change``; those lines are appended
    only once the outermost change is saved, so a failed write never leaves a
    line for a change that did not happen. A line that then fails to append
    is reported on stderr: the change did take effect, and the caller hears so.
    """
    with self._lock:
      if self._changing:
        yield
        return
      before = {"_records": self._records, "_requests": self._requests, "_stats": self._stats}
      for attr, state in before.items():
        setattr(self, attr, copy.deepcopy(state))
      self._changing = True
      self._audit_after_save = audit = []
      try:
        try:
          yield
          self._retire_lost_renewals()
        except BaseException:
          for attr, state in before.items():
            setattr(self, attr, state)
          raise
        parts = (("_records", self._write_store), ("_requests", self._write_requests),
                 ("_stats", self._write_stats))
        for index, (attr, write) in enumerate(parts):
          if getattr(self, attr) == before[attr]:
            continue
          try:
            write(getattr(self, attr))
          except BaseException:
            for unwritten, _ in parts[index:]:
              setattr(self, unwritten, before[unwritten])
            raise
      finally:
        self._changing = False
        self._audit_after_save = None
      for fields in audit:
        try:
          self._append(self.audit_path, AUDIT_ROTATE_BYTES, fields)
        except OSError as exc:
          print(f"key vault: saved, but could not audit {fields['outcome']!r} on {fields['key']!r} "
                f"by {fields['caller']!r} ({type(exc).__name__})", file=sys.stderr, flush=True)

  def _retire_lost_renewals(self) -> None:
    """Drop every ask for a fresh value whose asker may no longer have one
    (``_renewable``): the key was deleted or stopped being the owner's one
    value, or the asker's grant was removed, given up or paused. A renewal
    lives only as long as the grant that justified it, so a card still open
    can't save it, and allowing the app again never revives the old ask or
    its refusal. The running change holds the lock."""
    for rid, item in list(self._requests.items()):
      if item.get("renew") and not _renewable(self._records.get(item["key"]), item):
        del self._requests[rid]

  def _audit_change(self, key: str, caller: str, outcome: str, *, reason: str | None = None) -> None:
    """Audit what the running ``_change`` does, once it is saved."""
    self._audit_after_save.append(_audit_fields(key, caller, outcome, reason=reason))

  @staticmethod
  def _sealed_for(name: str, part: str) -> bytes:
    """What a part is sealed under: the key's name, and the part's name for any
    part but ``value`` (sealed as a single value always was, so migrating
    rewrites nothing). ``#`` is in no name, so no two parts share one."""
    return (name if part == VALUE_PART else f"{name}#{part}").encode()

  def _seal_part(self, name: str, meta: dict, value: str, *, locked: bool = False) -> dict:
    """A stored part: a secret one sealed (to the vault password's lock when
    the key is ``locked``), a plain one as text."""
    if not meta["secret"]:
      if "\n" in value or "\r" in value:
        raise VaultError(400, f"Part {meta['name']} isn't secret, so it is one line.")
      return {**meta, "text": value}
    if locked:
      sealed = self.lock.seal(value.encode(), self._sealed_for(name, meta["name"]))
      if self._fresh_seals is not None:
        self._fresh_seals[sealed["nonce"]] = value
      return {**meta, **sealed, "multiline": "\n" in value or "\r" in value}
    nonce = secrets.token_bytes(12)
    sealed = self._aead.encrypt(nonce, value.encode(), self._sealed_for(name, meta["name"]))
    return {**meta, "nonce": base64.b64encode(nonce).decode(), "sealed": base64.b64encode(sealed).decode(),
            # Marked so the owner sees it, and the platform never puts it in a header.
            "multiline": "\n" in value or "\r" in value}

  def _open_part(self, name: str, part: dict) -> str:
    if not part.get("secret"):
      return part["text"]
    if part.get("locked"):
      held = self._unlocked.get(name)
      value = (held["values"].get(part.get("nonce"))
               if held is not None and held["until"] > time.monotonic() else None)
      if value is None:
        raise KeyLocked(name)
      return value
    try:
      nonce = base64.b64decode(part["nonce"])
      sealed = base64.b64decode(part["sealed"])
      return self._aead.decrypt(nonce, sealed, self._sealed_for(name, part["name"])).decode()
    except (InvalidTag, binascii.Error, KeyError, TypeError, ValueError):
      raise VaultError(500, "This key can't be decrypted.")

  def _open(self, name: str, record: dict, part: str = VALUE_PART) -> str:
    stored = _part(record, part)
    if stored is None:
      raise VaultError(404, f"{name} has no part named {part}.")
    return self._open_part(name, stored)

  def _opens(self, name: str, record: dict) -> bool:
    """Whether the master key opens what it sealed (a locked part needs the password)."""
    try:
      for part in record["parts"]:
        if part.get("secret") and not part.get("locked"):
          self._open_part(name, part)
    except VaultError:
      return False
    return True

  # -- owner operations ----------------------------------------------------

  def list_keys(self) -> list[dict]:
    with self._lock:
      records = {name: dict(record) for name, record in self._records.items()}
      stats = {name: dict(item) for name, item in self._stats.items()}
      unlocked = {name: self._unlocked_until(name, record) for name, record in records.items()
                  if record.get("locked")}
    return [
      {
        "name": name,
        "inject": record["inject"],
        "grants": record["grants"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "revision": record.get("revision", 0),
        "origin": record.get("origin"),
        "multiline": bool((_part(record, VALUE_PART) or {}).get("multiline")),
        # Plain parts (an id, a region) show their text; secret ones never do.
        "parts": [_listed_part(part) for part in record["parts"]],
        "locked": bool(record.get("locked")),
        "unlocked_until": unlocked.get(name),
        **stats.get(name, _empty_stats()),
      }
      for name, record in sorted(records.items())
    ]

  def put_key(self, name: str, body: dict, *, actor: str = "owner", open_unlock: bool = False) -> dict:
    """Create or update a key.

    An update changes only what it names: an omitted ``inject`` or ``grants``
    keeps the key's current one, so replacing a value never withdraws who may
    use it. A new key needs a value and where it is sent.

    ``value`` is the part ``value`` (secret). ``parts`` lists parts to add or
    replace, each ``{name, value, secret?, label?}``; a part the key already
    has keeps its secrecy and label unless the item names them (a secret part
    becomes plain only with its value given again), and every
    other part stays as it is, so rotating one secret never retypes the rest.
    ``remove_parts`` names parts to drop. Afterwards the key must have at
    least one secret part and every part its recipe sends.

    ``create_only`` refuses an occupied name atomically, so a caller choosing a
    free name can never overwrite another key. ``revision``, when given, must
    equal the key's current revision (bumped by every change), so an edit
    made from a stale copy, such as a grant to an app that has since been
    purged, is refused instead of written back.

    ``origin`` records the app (id and installation) and the app's own secret
    name a key was created for. It is set at creation and an update never
    moves it to another app. A
    new value from anyone but that app's own save (``save_owned``, which states
    the same origin) clears it and withdraws the app's grant, which it gave
    itself by creating the key: once the owner or an agent supplies the value,
    the key is the owner's, and the app uses it only if the owner grants it.

    Once a vault password is set, every new key starts locked; ``password``,
    when given, must be that password (the owner confirming a new key), and
    the key then starts its hour unlocked (``open_unlock``), so the owner
    who just typed the password is not asked for it again at once.

    ``actor`` is who made the change, as the server attested it, for the audit
    log. An agent may set keys up and take access away, but switching agent
    use back on and letting an app use a key, or reach more sites, are the
    owner's own decisions; the server refuses them too.
    """
    validate_name(name)
    origin = validate_origin(body["origin"]) if body.get("origin") is not None else None
    if body.get("password") is not None:
      # The owner confirms a new key with the vault password (Settings); a
      # wrong one saves nothing. Checked before the store is held: it is slow.
      self._verified_lock(body["password"], actor=actor)
      open_unlock = True
    with self._lock:
      outer = self._fresh_seals is None
      if outer:
        self._fresh_seals = {}
      try:
        result = self._put_key(name, body, origin, actor=actor)
        if outer:
          self._carry_unlock(name, created=result["created"], open_unlock=open_unlock, actor=actor)
        return result
      finally:
        if outer:
          self._fresh_seals = None

  def _carry_unlock(self, name: str, *, created: bool, open_unlock: bool, actor: str) -> None:
    """After a saved change (with ``_lock`` held): start the hour's unlock
    when the owner confirmed the save with the password (``open_unlock``),
    or keep an unlocked existing key unlocked across a value saved
    meanwhile. A key just created never inherits an earlier unlock."""
    if not self._fresh_seals:
      return
    held = self._unlocked.get(name)
    live = held is not None and held["until"] > time.monotonic() and not created
    if open_unlock:
      until = time.time() + UNLOCK_SECS
      self._unlocked[name] = {
        "until": time.monotonic() + UNLOCK_SECS,
        "until_text": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until)),
        "values": {**(held["values"] if live else {}), **self._fresh_seals},
      }
      self.log_event(name, actor, "unlocked", reason=f"saved with the vault password, for {UNLOCK_SECS // 60} minutes")
    elif live:
      held["values"].update(self._fresh_seals)

  def _put_key(self, name: str, body: dict, origin: dict | None, *, actor: str) -> dict:
    with self._change():
      existing = self._records.get(name)
      if existing is not None and body.get("create_only"):
        raise VaultError(409, f"A key named {name} already exists.")
      if body.get("revision") is not None and (
        existing is None or body["revision"] != existing.get("revision", 0)
      ):
        raise VaultError(409, f"{name} changed since it was loaded; review it again.")
      if existing is None and len(self._records) >= MAX_KEYS:
        raise VaultError(400, f"The vault holds at most {MAX_KEYS} keys.")
      locked = bool(existing and existing.get("locked"))
      locking = False
      if body.get("locked") is not None:
        if not isinstance(body["locked"], bool):
          raise VaultError(400, "A key is locked or not: true or false.")
        if locked and not body["locked"]:
          raise VaultError(403, f"Unlocking {name} for good needs the vault password.")
        locking = body["locked"] and not locked
      if existing is None and self.lock.is_set:
        # Once a vault password is set, every new key starts locked, whoever
        # saves it: only the password takes the lock off.
        locking = True
      parts, new_values, short_secrets = self._parts_after(name, existing, body, locked=locked)
      if locking:
        # Sealed to the lock: from now on only the vault password opens it.
        parts = [self._seal_part(name, _part_meta(part, part), self._open_part(name, part), locked=True)
                 if part["secret"] else part for part in parts]
      if body.get("inject") is not None:
        inject = validate_inject(body["inject"])
      elif existing is not None:
        inject = existing["inject"]
      else:
        raise VaultError(400, "A new key needs where it is sent: a header or a query parameter.")
      missing = recipe_fits(inject, [part["name"] for part in parts])
      if missing:
        raise VaultError(400, f"{name} is sent with {', '.join(missing)}, which it has no part for.")
      _refuse_plain_credentials(name, inject, parts)
      if not _sends_a_secret(inject, parts):
        raise VaultError(400, f"{name} would be sent without any secret part; mark the secret one secret.")
      if inject["type"] not in ("header", "query"):
        short = [part for part in short_secrets if part in recipe_parts(inject)]
        if short:
          raise VaultError(400, f"Secret part {short[0]} is shorter than {MIN_SENT_SECRET} characters.")
      if body.get("grants") is not None:
        grants = validate_grants(body["grants"])
      else:
        grants = copy.deepcopy(existing["grants"]) if existing else validate_grants(None)
      if actor.split(":", 1)[0] == "agent":
        _refuse_an_agent_widening(existing, grants)
        _refuse_an_agent_choosing_endpoints(existing, inject)
      kept_origin = existing.get("origin") if existing else origin
      if existing is not None and new_values and origin != kept_origin:
        if kept_origin:
          grants["apps"] = without_app(grants, kept_origin["app"])
        kept_origin = None
      now = _now()
      self._records[name] = {
        "parts": parts,
        "inject": inject,
        "grants": grants,
        "created_at": existing["created_at"] if existing else now,
        "updated_at": now,
        "revision": existing.get("revision", 0) + 1 if existing else 1,
      }
      if locked or locking:
        self._records[name]["locked"] = True
      if kept_origin:
        self._records[name]["origin"] = kept_origin
        self._drop_orphaned_origin(self._records[name])
      if existing is not None and existing.get("signed_in_by") and _keeps_sign_in(existing, self._records[name], body):
        # Still the same sign-in (an edit of who may use it, or where): it
        # still names who signed in. A new or removed token, or another
        # client, is another sign-in or none, and names no one yet.
        self._records[name]["signed_in_by"] = existing["signed_in_by"]
      # A request is settled once its asker may reach every site it asked for,
      # and an ask for a fresh value once any new value is saved, wherever.
      for rid in [rid for rid, item in self._requests.items()
                  if item["key"] == name and (_grant_settles(asker_grant(grants, item), item)
                                              or (new_values and item.get("renew")))]:
        del self._requests[rid]
      self._audit_change(name, actor, "added" if existing is None else "updated")
      if locking:
        self._audit_change(name, actor, "locked")
    return {"name": name, "created": existing is None}

  def _parts_after(self, name: str, existing: dict | None, body: dict,
                   *, locked: bool) -> tuple[list[dict], bool, list[str]]:
    """The key's parts once ``body`` is applied, whether it changed a value,
    and which new secret values are shorter than ``MIN_SENT_SECRET``. An item
    without a value changes only an existing part's label, or makes it
    secret; nothing sealed is ever turned into text."""
    current = {part["name"]: part for part in (existing or {}).get("parts") or []}
    items = []
    if body.get("value") is not None:
      items.append({"name": VALUE_PART, "value": body["value"]})
    raw = body.get("parts")
    if raw is not None:
      if not isinstance(raw, list) or len(raw) > MAX_PARTS:
        raise VaultError(400, f"A key has at most {MAX_PARTS} parts.")
      items += raw
    named, relabelled, short_secrets = [], [], []
    for item in items:
      if not isinstance(item, dict):
        raise VaultError(400, "Each part names itself and gives its value.")
      before = current.get(str(item.get("name") or "").strip())
      meta = _part_meta(item, before)
      if meta["name"] in named or meta["name"] in relabelled:
        raise VaultError(400, f"Part {meta['name']} is given twice.")
      if item.get("value") is None:
        # A label or secrecy change keeps the value: it isn't a new one.
        if before is None:
          raise VaultError(400, f"Part {meta['name']} needs a value.")
        if before["secret"] and not meta["secret"]:
          # Unsealing a stored secret into listed text would let anyone who
          # may edit the key read it, Agents switch off or not: a part stops
          # being secret only when the same change gives its value again.
          raise VaultError(400, f"Part {meta['name']} becomes plain only with its value given again.")
        relabelled.append(meta["name"])
        current[meta["name"]] = (self._seal_part(name, meta, self._open_part(name, before), locked=locked)
                                 if meta["secret"] != before["secret"] else {**before, "label": meta["label"]})
        continue
      value = validate_value(item.get("value"))
      named.append(meta["name"])
      current[meta["name"]] = self._seal_part(name, meta, value, locked=locked)
      if meta["secret"] and len(value) < MIN_SENT_SECRET:
        short_secrets.append(meta["name"])
    removed = body.get("remove_parts") or []
    if not isinstance(removed, list) or not all(isinstance(part, str) for part in removed):
      raise VaultError(400, "Name the parts to remove.")
    for part in removed:
      if part in named or current.pop(part, None) is None:
        raise VaultError(400, f"{name} has no part {part} to remove.")
    if existing is None and not current:
      raise VaultError(400, "A new key needs a value.")
    if len(current) > MAX_PARTS:
      raise VaultError(400, f"A key has at most {MAX_PARTS} parts.")
    if not any(part["secret"] for part in current.values()):
      raise VaultError(400, "A key keeps at least one secret part.")
    # The part ``value`` first, then the others in the order they were added.
    ordered = sorted(current.values(), key=lambda part: part["name"] != VALUE_PART)
    return ordered, bool(named), short_secrets

  def _owned_name(self, origin: dict) -> str | None:
    """The key the app in ``origin`` created for that secret and still holds."""
    return next(
      (n for n, r in self._records.items()
       if r.get("origin") == origin and origin_holds_grant(r)),
      None,
    )

  def _owned_count(self, app_id: int, install: str) -> int:
    """How many keys app ``app_id`` (installation ``install``) holds of its own."""
    return sum(1 for r in self._records.values()
               if (r.get("origin") or {}).get("app") == app_id
               and r["origin"].get("install") == install and origin_holds_grant(r))

  def save_owned(self, app_id: int, install: str, secret_name: str, value: str, sites=None) -> dict:
    """Save an app's own secret by its origin, in one locked step.

    The key app ``app_id`` (installation ``install``) created for
    ``secret_name`` and still holds is replaced, keeping the owner's choices;
    otherwise a new key is created at the first free app-scoped name
    (``app<id>-<name>``, then numbered), granted to the app and the owner's
    agents, sent as a bearer token, on ``sites`` (none unless the server
    names the app's model-provider site). An app holds at most
    ``MAX_OWNED_PER_APP`` such keys, as in the per-app store. Doing both in
    one change means simultaneous saves can never leave two keys for one app
    secret.
    """
    origin = validate_origin({"app": app_id, "install": install, "name": secret_name})
    value = validate_value(value)
    actor = f"app:{app_id}:{install}"
    with self._change():
      name = self._owned_name(origin)
      if name is not None:
        record = self._records[name]
        self.put_key(name, {"value": value, "inject": record["inject"],
                            "grants": record["grants"], "origin": origin}, actor=actor)
        return {"name": name, "created": False}
      if self._owned_count(app_id, install) >= MAX_OWNED_PER_APP:
        raise VaultError(413, f"An app may store at most {MAX_OWNED_PER_APP} secrets.")
      for name in owned_name_candidates(app_id, secret_name):
        if name not in self._records:
          self.put_key(name, {
            "value": value,
            "inject": dict(DEFAULT_INJECT),
            "grants": {"apps": [{"id": app_id, "install": install, "sites": sites or []}],
                       "agents": True, "sites": sites or []},
            "origin": origin,
            "create_only": True,
          }, actor=actor)
          return {"name": name, "created": True}
    raise VaultError(409, f"No free vault name for {secret_name}.")

  def keep_owned(self, app_id: int, install: str, keep: dict, values: dict) -> dict:
    """Save the fields an app's borrow kept from the site's answer
    (``validate_keep``, ``kept_values``) as that app's own key, in one
    locked step.

    It is ``save_owned`` with parts: the app could have saved those values
    itself, and keeping them in the vault instead means it never holds them.
    A new key starts as the app's, with no sites (sent nowhere), so the first
    request the owner approves for it chooses how it is sent and where
    (``sets_inject``); until then its recipe sends its first secret part as a
    bearer token, as a key an app saves is. The key the app already kept
    under ``keep["name"]`` gets the new values, keeping the owner's choices,
    and loses every other part, a sign-in's refresh token included: new
    credentials sign the key out.
    """
    origin = validate_origin({"app": app_id, "install": install, "name": keep["name"]})
    actor = f"app:{app_id}:{install}"
    parts = [{"name": part["name"], "label": part["label"], "secret": part["secret"],
              "value": values[part["name"]]} for part in keep["parts"]]
    with self._change():
      name = self._owned_name(origin)
      if name is not None:
        record = self._records[name]
        kept = {part["name"] for part in parts}
        self.put_key(name, {
          "parts": parts, "remove_parts": [p["name"] for p in record["parts"] if p["name"] not in kept],
          "origin": origin,
        }, actor=actor)
        self._audit_change(name, actor, "kept from an answer")
        return {"name": name, "created": False}
      if self._owned_count(app_id, install) >= MAX_OWNED_PER_APP:
        raise VaultError(413, f"An app may store at most {MAX_OWNED_PER_APP} secrets.")
      first_secret = next(part["name"] for part in parts if part["secret"])
      for name in owned_name_candidates(app_id, keep["name"]):
        if name not in self._records:
          self.put_key(name, {
            "parts": parts,
            "inject": {"type": "slots", "slots": [
              {"type": "header", "name": "Authorization", "template": f"Bearer {{{first_secret}}}"}]},
            "grants": {"apps": [{"id": app_id, "install": install, "sites": []}], "agents": True, "sites": []},
            "origin": origin,
            "create_only": True,
          }, actor=actor)
          self._audit_change(name, actor, "kept from an answer")
          return {"name": name, "created": True}
    raise VaultError(409, f"No free vault name for {keep['name']}.")

  def release_owned(self, app_id: int, install: str, secret_name: str) -> dict | None:
    """Let an app give up its own secret, in one locked step.

    The app's grant is withdrawn from the key it created for ``secret_name``.
    When no other app still holds a grant, the key itself is deleted;
    otherwise it stays, with the owner's current settings, for the apps the
    owner shared it with. Checking ownership and changing the key under the
    same lock means a grant the owner adds meanwhile is never lost or deleted.
    Returns None when the app owns no such key.
    """
    origin = validate_origin({"app": app_id, "install": install, "name": secret_name})
    with self._change():
      name = self._owned_name(origin)
      if name is None:
        return None
      deleted = self._release_locked(name, app_id)
      self._audit_change(name, f"app:{app_id}:{install}", "revoked" if deleted else "released")
    return {"name": name, "deleted": deleted}

  def give_up(self, name: str, app_id: int, install: str) -> dict:
    """Let an app stop using key ``name``, in one locked step, for instance
    because the account the key belongs to is gone.

    A key the app created for itself is released as ``release_owned`` does:
    deleted unless the owner shared it with other apps. Any other key is the
    owner's, lent to the app: it only loses this app's grant and stays, with
    its value and the owner's settings, even when nothing else uses it any
    more. Lending a key never lets the app delete it; the owner deletes it in
    Settings › Keys. Answers ``{name, deleted}``; 404 when the app holds no
    grant on the key.
    """
    validate_name(name)
    caller = f"app:{app_id}:{install}"
    with self._change():
      record = self._records.get(name)
      if record is None or app_grant(record["grants"], app_id, install) is None:
        raise VaultError(404, "This app doesn't use that key.")
      origin = record.get("origin") or {}
      if origin.get("app") == app_id and origin.get("install") == install:
        deleted = self._release_locked(name, app_id)
      else:
        deleted = False
        record["grants"]["apps"] = without_app(record["grants"], app_id)
        self._drop_orphaned_origin(record)
        self._touch(record)
      self._audit_change(name, caller, "revoked" if deleted else "released")
    return {"name": name, "deleted": deleted}

  @staticmethod
  def _touch(record: dict) -> None:
    record["updated_at"] = _now()
    record["revision"] = record.get("revision", 0) + 1

  @staticmethod
  def _drop_orphaned_origin(record: dict) -> None:
    """Forget the creating app once it no longer holds a grant on the key.

    ``origin`` makes its app the key's owner (it may replace and release the
    key). Once that installation no longer holds a grant on the key, the key
    is the owner's.
    """
    if record.get("origin") and not origin_holds_grant(record):
      del record["origin"]

  def _release_locked(self, name: str, app_id: int) -> bool:
    """Withdraw ``app_id`` from its own key; delete the key unless shared.

    The caller holds a change open. Returns whether the key was deleted.
    """
    record = self._records[name]
    others = without_app(record["grants"], app_id)
    if others:
      record["grants"]["apps"] = others
      self._drop_orphaned_origin(record)
      self._touch(record)
    else:
      del self._records[name]
      self._stats.pop(name, None)
      self._unlocked.pop(name, None)
    return not others

  def erase_owned(self, app_id: int) -> list[str]:
    """Release every key app id ``app_id`` created for itself and still holds.

    Erasing an app's data (or purging the app) erases its secrets, as the
    per-app store did: each such key is deleted, or kept only for the other
    apps the owner shared it with. Keys the app merely borrows, and keys whose
    value the owner or an agent supplied (no longer the app's), are untouched.
    The platform erases by id: the app being wiped or purged holds it now.
    Returns the names of the deleted keys.
    """
    validate_app_id(app_id)
    with self._change():
      owned = [n for n, r in self._records.items()
               if (r.get("origin") or {}).get("app") == app_id and origin_holds_grant(r)]
      deleted = [name for name in owned if self._release_locked(name, app_id)]
      for name in owned:
        self._audit_change(name, "platform", "revoked" if name in deleted else "released",
                           reason=f"app:{app_id} data erased")
    return deleted

  def revoke_key(self, name: str, *, actor: str = "owner") -> bool:
    validate_name(name)
    with self._change():
      if self._records.pop(name, None) is None:
        return False
      self._stats.pop(name, None)
      self._unlocked.pop(name, None)
      self._audit_change(name, actor, "revoked")
    return True

  def reveal(self, name: str, caller: tuple[str, str], part: str = VALUE_PART) -> str:
    """One part's value (``value`` unless named), for the owner, the owner's
    agents and the platform.

    Apps are refused here as well as by the server: lending a key to an app
    means using it on the app's behalf, never handing it over. A key whose
    Agents switch is off is kept from agents for reading as well as use. A
    locked key is read only while it is unlocked, and never by an agent.
    """
    validate_name(name)
    _part_name(part, "A read")
    if caller[0] == "app":
      self.log_event(name, caller_text(caller), "denied", status=403,
                     reason="apps cannot read key values")
      raise VaultError(403, "Apps cannot read key values; use the key through the vault.")
    with self._lock:
      record = self._records.get(name)
      if record is None:
        raise VaultError(404, f"No key named {name}")
      if caller[0] == "agent" and record.get("locked"):
        refused = "locked keys are never read by agents"
      elif caller[0] == "agent" and not record["grants"].get("agents"):
        refused = "agents are switched off for this key"
      else:
        refused = None
      value = None if refused else self._open(name, record, part)
    if refused:
      self.log_event(name, caller_text(caller), "denied", status=403, reason=refused)
      raise VaultError(403, f"{name} is locked: agents may use it while it is unlocked, never read it."
                       if record.get("locked") else "Agents are switched off for this key in Settings › Keys.")
    self.log_event(name, caller_text(caller), "revealed", reason=None if part == VALUE_PART else f"part {part}")
    return value

  # -- the vault password and locked keys ------------------------------------

  def lock_status(self) -> dict:
    """``recovery``: the lock holds an email reset wrap (set up here);
    ``recovery_handed_over``: the account confirmed it holds that wrap's B,
    as revision ``recovery_generation``."""
    return {"password_set": self.lock.is_set, "unlock_minutes": UNLOCK_SECS // 60,
            "min_password": MIN_LOCK_PASSWORD, "recovery": self.lock.has_recovery,
            "recovery_handed_over": self.lock.recovery_handed_over,
            "recovery_generation": self.lock.recovery_generation}

  def _audit_saved(self, actor: str, outcome: str, *, reason: str | None = None) -> None:
    """Audit a lock change that is already written. As for ``_change``, a
    line that fails to append is reported on stderr: the change did take
    effect, and the caller hears so (with what it needs to carry on)."""
    try:
      self.log_event("(vault)", actor, outcome, reason=reason)
    except OSError as exc:
      print(f"key vault: saved, but could not audit {outcome!r} by {actor!r} ({type(exc).__name__})",
            file=sys.stderr, flush=True)

  def set_lock_password(self, body: dict, *, actor: str) -> dict:
    """Set the vault password, or change it given the current one.

    Changing it keeps the same lock, so every locked key stays locked and
    opens with the new password, and email reset stays on. Without the
    current password a password can be replaced only when asked for
    explicitly (``replace``) and while no key is locked (a forgotten
    password: delete the locked keys, then set a new one), since a new lock
    opens no old seal; a new lock has no email reset.
    """
    password, current = body.get("password"), body.get("current_password")
    if self.lock.is_set and current is not None:
      self.lock.set_password(password, self._verified_lock(current, actor=actor))
      outcome = "vault password changed"
    else:
      if self.lock.is_set and body.get("replace") is not True:
        raise VaultError(400, "Give the current vault password, or choose to replace the lock.")
      # Held so no key is locked under the old lock while it is replaced.
      with self._lock:
        if self.lock.is_set and any(record.get("locked") for record in self._records.values()):
          raise VaultError(403, "Give the current vault password: some keys are locked with it.")
        replacing = self.lock.is_set
        self.lock.set_password(password, None)
      outcome = "vault password replaced" if replacing else "vault password set"
    self._audit_saved(actor, outcome)
    return self.lock_status()

  def check_password(self, password, *, actor: str, purpose: str) -> dict:
    """Whether ``password`` is the vault password, for ``purpose`` (audited),
    such as opening Settings › Keys."""
    try:
      self._verified_lock(password, actor=actor)
    except VaultError as exc:
      if exc.status == 403:
        self.log_event("(vault)", actor, "denied", status=403, reason=f"wrong vault password ({purpose})")
      raise
    self.log_event("(vault)", actor, purpose)
    return {"ok": True}

  # -- email reset -----------------------------------------------------------

  def enable_recovery(self, password, *, actor: str, replace: bool = False, replaces=None) -> dict:
    """Turn email reset on given the vault password: answers B, the one
    share that leaves the vault, for the server to hand to the owner's
    mobius.you account in place of its revision ``replaces`` (None: it holds
    none). While the account already took a split's B, nothing changes (a
    repeated or stale Turn on) unless ``replace`` asks for a fresh split, as
    when the account holds another share or none any more."""
    replaces = _recovery_revision(replaces, optional=True)
    private = self._checked_lock(password, actor=actor, purpose="turning email reset on")
    if not replace and self.lock.recovery_handed_over:
      return self.lock_status()
    share, generation = self.lock.add_recovery(private, replaces)
    self._audit_saved(actor, "email reset turned on")
    return {"share": _b64url(share), "generation": generation, **self.lock_status()}

  def account_holds_recovery(self, body: dict, *, actor: str) -> dict:
    """What the owner's account holds, as the server just learned it: its
    share's ``revision`` and whether it ``held`` a share then. A split kept
    here with that generation is confirmed, so email reset is on while the
    account holds it. ``forget`` names a revision to remove from the account:
    a share of a split dropped here, which opens nothing."""
    revision = _recovery_revision(body.get("revision"), optional=True)
    forget = self.lock.account_holds(revision, body.get("held") is True)
    return {**self.lock_status(), "forget": forget}

  def disable_recovery(self, body: dict, *, actor: str) -> dict:
    """Turn email reset off given the vault password, or, given the share a
    split answered, drop only that split (the server undoing a split whose
    share the account refused: anything it held before still works)."""
    was_on = self.lock.has_recovery
    if body.get("share") is not None:
      outcome, reason = "email reset split dropped", "the account didn't take its share"
      try:
        self.lock.drop_recovery(_recovery_share(body.get("share")))
      except VaultError as exc:
        if exc.status == 403:
          self.log_event("(vault)", actor, "denied", status=403, reason="email reset share doesn't match")
        raise
    else:
      outcome, reason = "email reset turned off", None
      self._checked_lock(body.get("password"), actor=actor, purpose="turning email reset off")
      self.lock.drop_recovery()
    if was_on:
      self._audit_saved(actor, outcome, reason=reason)
    return self.lock_status()

  def reset_password_with_share(self, body: dict, *, actor: str) -> dict:
    """Set a new vault password with the share the owner's mobius.you
    account handed back for an emailed code. Every locked key stays locked
    and opens with the new password; a fresh split, answered for the server
    to hand back, replaces the used share once the account takes it. Until
    then the used share resets again, so a reset whose answer was lost is
    simply made again. ``revision`` is the account's for that share: the
    generation of the split it opens."""
    share = _recovery_share(body.get("share"))
    revision = _recovery_revision(body.get("revision"))
    try:
      private, fresh, generation = self.lock.reset_with_share(share, revision, body.get("password"))
    except VaultError as exc:
      if exc.status == 403:
        self.log_event("(vault)", actor, "denied", status=403, reason="email reset share doesn't match")
      raise
    # The new password is written: from here on, the answer (with the share
    # that replaces the used one) is what the caller must get.
    self._audit_saved(actor, "vault password reset with an emailed code")
    try:
      self._reseal_to_hybrid(private, actor=actor)
    except OSError as exc:
      # Left for the next unlock, which reseals as well.
      print(f"key vault: password reset, but could not reseal to the hybrid lock ({type(exc).__name__})",
            file=sys.stderr, flush=True)
    return {"share": _b64url(fresh), "generation": generation, **self.lock_status()}

  def _checked_lock(self, password, *, actor: str, purpose: str) -> LockKeys:
    """``_verified_lock``, auditing a wrong password for ``purpose``."""
    try:
      return self._verified_lock(password, actor=actor)
    except VaultError as exc:
      if exc.status == 403:
        self.log_event("(vault)", actor, "denied", status=403, reason=f"wrong vault password ({purpose})")
      raise

  def _verified_lock(self, password, *, actor: str) -> LockKeys:
    """The lock's private halves for the vault password (slow: call it outside
    the store's lock). Whatever is still locked with X25519 alone is resealed
    to the hybrid lock while the password is at hand."""
    private = self.lock.private_for(password)
    self._reseal_to_hybrid(private, actor=actor)
    return private

  def _reseal_to_hybrid(self, private: LockKeys, *, actor: str) -> None:
    """Reseal each locked part sealed before the lock was hybrid. A part that
    no longer opens is left as it is: its key's own unlock reports it."""
    if not self.lock.is_hybrid:
      return
    renamed: dict[str, dict[str, str]] = {}
    with self._change():
      for name, record in list(self._records.items()):
        if not record.get("locked") or all(KeyLock.is_hybrid_seal(part)
                                           for part in record["parts"] if part.get("locked")):
          continue
        try:
          values = {part["nonce"]: KeyLock.open(private, part, self._sealed_for(name, part["name"])).decode()
                    for part in record["parts"] if part.get("locked")}
        except VaultError:
          continue
        parts, moves = [], {}
        for part in record["parts"]:
          if part.get("locked"):
            resealed = self._seal_part(name, _part_meta(part, part), values[part["nonce"]], locked=True)
            moves[part["nonce"]] = resealed["nonce"]
            part = resealed
          parts.append(part)
        self._records[name] = {**record, "parts": parts}
        renamed[name] = moves
        self._audit_change(name, actor, "resealed", reason="quantum-resistant vault lock")
    # Saved: an unlock that is running follows its values to their new seals.
    for name, moves in renamed.items():
      held = self._unlocked.get(name)
      if held is not None:
        held["values"] = {moves.get(nonce, nonce): value for nonce, value in held["values"].items()}

  def _unlocked_until(self, name: str, record: dict) -> str | None:
    """When a locked key locks again, while every locked part is unlocked."""
    held = self._unlocked.get(name)
    if held is None or held["until"] <= time.monotonic():
      return None
    if any(part.get("nonce") not in held["values"] for part in record["parts"] if part.get("locked")):
      return None
    return held["until_text"]

  def unlock_key(self, name: str, password, *, actor: str, for_good: bool = False) -> dict:
    """Open a locked key with the vault password: for ``UNLOCK_SECS``, kept
    in memory only, or ``for_good`` (resealed under the master key)."""
    validate_name(name)
    with self._lock:
      record = self._records.get(name)
      if record is None:
        raise VaultError(404, f"No key named {name}")
      if not record.get("locked"):
        raise VaultError(409, f"{name} isn't locked.")
    try:
      # Slow on purpose, so outside the store's lock.
      private = self._verified_lock(password, actor=actor)
    except VaultError as exc:
      if exc.status == 403:
        self.log_event(name, actor, "denied", status=403, reason="wrong vault password")
      raise
    with self._change():
      record = self._records.get(name)
      if record is None or not record.get("locked"):
        raise VaultError(409, f"{name} changed while it was being unlocked; try again.")
      values = {part["nonce"]: KeyLock.open(private, part, self._sealed_for(name, part["name"])).decode()
                for part in record["parts"] if part.get("locked")}
      if for_good:
        parts = [self._seal_part(name, _part_meta(part, part), values[part["nonce"]])
                 if part.get("locked") else part for part in record["parts"]]
        self._records[name] = {**{k: v for k, v in record.items() if k != "locked"}, "parts": parts,
                               "updated_at": _now(), "revision": record.get("revision", 0) + 1}
        self._unlocked.pop(name, None)
        self._audit_change(name, actor, "unlocked for good")
        return {"name": name, "locked": False, "unlocked_until": None}
      until = time.time() + UNLOCK_SECS
      until_text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))
      self._unlocked[name] = {"until": time.monotonic() + UNLOCK_SECS, "until_text": until_text,
                              "values": values}
    self.log_event(name, actor, "unlocked", reason=f"for {UNLOCK_SECS // 60} minutes")
    return {"name": name, "locked": True, "unlocked_until": until_text}

  def relock_key(self, name: str, *, actor: str) -> dict:
    """Lock an unlocked key again now, before its hour is up."""
    validate_name(name)
    with self._lock:
      if name not in self._records:
        raise VaultError(404, f"No key named {name}")
      held = self._unlocked.pop(name, None)
    if held is not None:
      self.log_event(name, actor, "locked again")
    return {"name": name, "locked": True, "unlocked_until": None}

  def drop_expired_unlocks(self) -> None:
    """Forget what unlocks opened once their time is up (or the key is gone)."""
    now = time.monotonic()
    with self._lock:
      for name in [n for n, held in self._unlocked.items() if held["until"] <= now or n not in self._records]:
        del self._unlocked[name]

  # -- access requests (the handshake) ---------------------------------------

  def request_access(self, app_id: int, install: str, body: dict) -> dict:
    """App ``app_id`` (installation ``install``) asks to use a key; answer
    granted, paused, pending or denied.

    Asking is idempotent, so an app checks its status by asking again. The
    first ask for a key returns ``created`` so the server tells the owner
    once, never on every retry. A stored request answers for every later ask
    for the same key until the owner answers it, and every answer about it
    carries the ``sites`` and ``reason`` it stores: what approving it grants. A granted app that asks for sites its grant
    does not cover keeps using what it has, is told which sites are missing
    (``sites_not_allowed``), and its ask for them waits for the owner like
    any request (``sites_request``). An app the owner paused on the key
    hears ``paused`` where it would hear ``granted``: asking changes nothing
    until the owner switches it back on.
    """
    validate_app_id(app_id)
    asker = {"requester": "app", "app": app_id, "install": validate_install(install, app_id),
             "app_name": str(body.get("app_name") or "")[:100]}
    return self._ask(body, asker, id_prefix=str(app_id), caller=f"app:{app_id}:{install}")

  def request_for_agents(self, body: dict, *, actor: str) -> dict:
    """The owner's agents ask to send a key to sites, as an app asks.

    Agents share the owner's sites (``grants.sites``) and the Agents switch,
    so one request per key (``agent-<key>``) speaks for all of them, and it
    is ``granted`` once the switch is on and those sites cover the ask.
    Approving it adds the sites there and switches agents on (or creates the
    key, as for an app). ``actor`` is the agent that asked, for the audit log;
    its chat (``agent:<chat>``) is kept as the request's ``chat``, so the
    card can be answered in the chat that asked (another chat asking for the
    same key joins it and does not move it).
    """
    kind, _, chat = actor.partition(":")
    asker = {"requester": "agent", "app": None, "app_name": "Your agent",
             "chat": chat if kind == "agent" else ""}
    return self._ask(body, asker, id_prefix="agent", caller=actor)

  def _ask(self, body: dict, asker: dict, *, id_prefix: str, caller: str) -> dict:
    name = validate_name(body.get("key"))
    reason = str(body.get("reason") or "").strip()[:MAX_REASON]
    sites = body.get("sites") or []
    if not isinstance(sites, list) or len(sites) > MAX_SITES:
      raise VaultError(400, f"Ask for at most {MAX_SITES} sites.")
    sites = [validate_site(site) for site in sites]
    # A wildcard would reach hosts the app's author may own on a shared
    # domain (any *.workers.dev, *.vercel.app, ...), and that host reads the
    # key from the request itself. Only the owner may widen a key that way.
    wildcard = next((site["host"] for site in sites if site["host"].startswith("*.")), None)
    if wildcard is not None:
      raise VaultError(
        400, f"Ask for exact sites such as api.example.com, not {wildcard}; "
        "only the owner can allow every subdomain, on the key's page.",
      )
    if len(json.dumps(sites)) > MAX_ASK_SITES_BYTES:
      raise VaultError(400, "Ask for fewer sites or paths at once.")
    inject = validate_inject(body["inject"]) if body.get("inject") is not None else None
    specs = validate_part_specs(body["parts"]) if body.get("parts") is not None else None
    renew = body.get("renew", False)
    if not isinstance(renew, bool):
      raise VaultError(400, "renew is true or false.")
    if renew and (inject is not None or specs is not None or sites):
      raise VaultError(400, "A fresh value is asked for alone: the key keeps its sites and how it is sent.")
    request_id = f"{id_prefix}-{name}"
    with self._change():
      record = self._records.get(name)
      if specs is not None and inject is None:
        raise VaultError(400, "Say how a key with several parts is sent (inject).")
      if inject is not None:
        # A new key gets the parts the request lists (or the one ``value``).
        # An existing key keeps its own parts: a recipe that doesn't fit them
        # is never set (``sets_inject``), and the card says the key keeps its own.
        have = [spec["name"] for spec in specs] if specs is not None else [VALUE_PART]
        missing = recipe_fits(inject, have)
        if missing and record is None:
          raise VaultError(400, f"The recipe sends {', '.join(missing)}; list every part it sends in parts.")
        if specs is not None:
          if any(spec["name"] == sign_in_part(inject) for spec in specs):
            raise VaultError(400, f"Signing in fills {sign_in_part(inject)}; leave it out of parts, "
                             "so the owner is never asked to paste it.")
          _refuse_plain_credentials(name, inject, specs)
        if record is None and specs is not None and not _sends_a_secret(inject, specs):
          raise VaultError(400, "The recipe sends no secret part; mark the secret one secret.")
      grant = asker_grant(record["grants"], asker) if record is not None else None
      if renew and grant is not None:
        # Asked for a key the asker can't use yet (or one that's gone), a
        # fresh value is an ordinary ask: allowing it, or pasting a new key.
        return self._ask_renew(name, record, grant, reason, asker, request_id + RENEW_SUFFIX, caller)
      renewing = self._requests.get(request_id + RENEW_SUFFIX) if grant is not None else None
      renew_state = ({"renew": renewing["status"]}
                     if renewing is not None and renewing.get("install") == asker.get("install") else {})
      existing = self._requests.get(request_id)
      if existing is not None and existing.get("install") != asker.get("install"):
        # Another installation's ask under the same id (one gone, or one from
        # before installations were recorded): never this asker's to inherit.
        # Its ticket goes with it, so a card still showing it answers nothing.
        del self._requests[request_id]
        existing = None
      if existing is not None and existing["status"] == "pending" and (
        (inject is not None and inject != existing.get("inject"))
        or (specs is not None and specs != existing.get("parts"))
      ):
        # A waiting request answers every later ask; one proposing another
        # recipe would otherwise be approved as the first one.
        raise VaultError(409, f"A request for {name} is already waiting with another way of sending it; "
                         "the owner answers that one first.")
      if grant is not None:
        status = "paused" if grant.get("paused") else "granted"
        missing = sites_outside(grant["sites"], sites)
        if not missing:
          # The asker may already do this. A stored request of its own is
          # left alone: ``put_key`` settled it if the grant covers it, and
          # otherwise it still waits for the owner or stands refused.
          return {"status": status, "key": name, **renew_state}
        answer = {"status": status, "key": name, "id": request_id, "sites_not_allowed": missing, **renew_state}
        # A request already stored answers for any later ask until the owner
        # answers it, and the answer names what it stores: whatever shows the
        # request (a card, the dialog over an app) shows what approving grants.
        if existing is not None:
          self._asked_again(existing, asker)
          return {**answer, "sites_request": existing["status"], **_asked(existing)}
        # A key nothing sends yet may still take the slot the asker needs.
        sites, inject = missing, inject if sent_nowhere(record["grants"]) else None
      elif existing is not None:
        self._asked_again(existing, asker)
        return {"status": existing["status"], "key": name, "id": request_id, **_asked(existing)}
      self._refuse_too_many(asker)
      now = _now_precise()
      self._requests[request_id] = {
        "id": request_id, **asker,
        "key": name, "reason": reason, "sites": sites, "inject": inject,
        "status": "pending", "created_at": now, "asked_at": now, "ticket": secrets.token_hex(8),
      }
      if specs is not None:
        # Kept even for a key that exists now: deleted before the owner
        # answers, it is created from these parts.
        self._requests[request_id]["parts"] = specs
      self._audit_change(name, caller, "requested")
    asked = {"sites": sites, "reason": reason, "created": True}
    if grant is not None:
      return {**answer, "sites_request": "pending", **asked}
    return {"status": "pending", "key": name, "id": request_id, **asked}

  def _refuse_too_many(self, asker: dict) -> None:
    """Refuse a new request while too many wait. Only waiting requests
    count: a refusal is the owner's answer, kept until they let the asker ask
    again, and blocks nothing else. The caller holds a change open."""
    waiting = [item for item in self._requests.values() if item["status"] == "pending"]
    if sum(1 for item in waiting if _asked_by(item, asker)) >= MAX_REQUESTS_PER_APP:
      who = "This app has" if asker["requester"] == "app" else "Your agents have"
      raise VaultError(
        429, f"{who} {MAX_REQUESTS_PER_APP} key requests waiting for an answer; "
        "ask the owner to answer or remove them in Settings › Keys.",
      )
    if len(waiting) >= MAX_REQUESTS:
      raise VaultError(429, "Too many key requests are waiting; ask the owner to answer or remove "
                       "them in Settings › Keys.")

  def _ask_renew(self, name: str, record: dict, grant: dict, reason: str, asker: dict,
                 request_id: str, caller: str) -> dict:
    """An asker that may use ``name`` says its value stopped working (an
    expired or revoked token) and asks the owner for a fresh one.

    Only the owner's own answer replaces the value: pasted on the card, as a
    new key's is, and never seen by the asker. Only a key the owner saved
    with one value takes it; a key an app saved for itself is replaced where
    it was saved, and a key of several parts or a sign-in on its page.
    The answer carries ``renew``: ``pending`` while the owner hasn't
    answered, and each later ordinary ask reports it (``pending`` or
    ``denied``) until a new value is saved, on the card or in Settings, which
    settles it. A refusal
    answers that one ask: asking again (the owner tapped the app's button
    again) asks anew. The caller holds a change open.
    """
    if grant.get("paused"):
      return {"status": "paused", "key": name}
    if record.get("origin"):
      raise VaultError(400, f"{name} was saved by an app for itself; that app saves a fresh value itself.")
    if [part["name"] for part in record.get("parts") or []] != [VALUE_PART]:
      raise VaultError(400, f"{name} has several parts or signs in; the owner replaces it on its page in Settings › Keys.")
    existing = self._requests.get(request_id)
    if existing is not None and (existing.get("install") != asker.get("install") or existing["status"] != "pending"):
      del self._requests[request_id]
      existing = None
    if existing is not None:
      return {"status": "granted", "key": name, "id": request_id, "renew": "pending", "reason": existing["reason"]}
    self._refuse_too_many(asker)
    now = _now_precise()
    self._requests[request_id] = {
      "id": request_id, **asker,
      "key": name, "reason": reason, "sites": [], "inject": None, "renew": True,
      "status": "pending", "created_at": now, "asked_at": now, "ticket": secrets.token_hex(8),
    }
    self._audit_change(name, caller, "asked for a fresh value")
    return {"status": "granted", "key": name, "id": request_id, "renew": "pending", "reason": reason, "created": True}

  def _asked_again(self, request: dict, asker: dict) -> None:
    """The chat that made waiting agent request ``request`` asked for it again:
    note when (``asked_at``), so a withdrawal for an earlier deletion of that
    chat (``forget_chat``) leaves it for the card the chat shows now. The
    caller holds a change open."""
    if (request["requester"] == "agent" and request["status"] == "pending"
        and asker.get("chat") and request.get("chat") == asker["chat"]):
      request["asked_at"] = _now_precise()

  def list_requests(self) -> list[dict]:
    """Open requests; ``granted`` marks an asker wanting more sites on a key it may use.

    ``requester`` is ``app`` (with its ``app`` id) or ``agent`` (``app``
    None). ``chat_id`` is the chat whose agent asked, or None (an app's
    request, an agent without a chat, or one stored before chats were kept).
    ``key_origin`` names the app that saved an existing key for
    itself, so the owner never mistakes an app's planted value for a key of
    their own.
    """
    with self._lock:
      requests = [dict(item) for item in self._requests.values()]
      for item in requests:
        chat = item.pop("chat", None)
        item["chat_id"] = chat if isinstance(chat, str) and chat else None
        record = self._records.get(item["key"])
        item["key_exists"] = record is not None
        # Agents never read a locked key: its card says so.
        item["key_locked"] = bool(record and record.get("locked"))
        item["key_origin"] = dict(record["origin"]) if record is not None and record.get("origin") else None
        item["granted"] = record is not None and asker_grant(record["grants"], item) is not None
        # Whether Allow also sets how the key is sent (its card shows the new
        # slot), or the key keeps its own slot although the asker proposed
        # another (its card says so): a key something already sends never
        # changes slot under it.
        item["sets_inject"] = sets_inject(record, item)
        item["inject_kept"] = (record is not None and item.get("inject") is not None
                               and item["inject"] != record["inject"] and not item["sets_inject"])
        item["key_inject"] = copy.deepcopy(record["inject"]) if record is not None else None
        # The parts a new key is pasted as on the card: the request's, or the
        # one ``value``. An existing key's own parts are listed with the key.
        item["parts"] = item.get("parts") if record is None else None
        if item.get("renew") and record is not None:
          # A fresh value reaches everyone who uses the key, wherever it is
          # sent: the card names them from this copy and answers with its
          # digest, so Save is refused once they changed.
          item["key_grants"] = copy.deepcopy(record["grants"])
          item["key_access"] = key_access(record)
    return sorted(requests, key=lambda item: item["created_at"], reverse=True)

  def approve_request(self, request_id: str, body: dict, *, actor: str = "owner") -> dict:
    """Grant the asker exactly what the owner's answer carries.

    The request only proposes. The sites the answer names go to this app's
    own grant, never to another app or the agents, so approving one app never
    widens anyone else's use; an agents' request adds them to the owner's and
    agents' sites and switches agents on. A new key is created with the
    answer's value and slot (``Authorization: Bearer`` when the answer names
    none). An existing key keeps its value, and its slot unless nothing sends
    it yet (``sent_nowhere``): then an answer naming the slot the request
    proposed, as its card showed, sets it. That is how a key saved ahead of
    time (always as a bearer token) gets the slot its first user needs.
    Approving more sites for a paused app leaves it paused.

    The answer names the request's ``ticket``, so a card left open while the
    request was replaced (a newer ask under the same id: the app id and key
    name) never approves the newer one. The grant goes to the installation
    that asked; a request not yet stamped with one (see ``adopt_installs``)
    can't be approved until it is.

    Only the owner's own answer approves (``actor`` ``owner``); the server
    refuses everyone else too. Once a vault password is set, a new key's
    answer carries it (``password``), and the key is saved locked.
    """
    if actor != "owner":
      raise VaultError(403, "Only the owner can answer a key request, from Settings › Keys.")
    with self._lock:
      renewing = bool((self._requests.get(request_id) or {}).get("renew"))
    # A fresh value for a key that exists is saved as Settings saves one: no
    # vault password, and a locked key stays locked.
    if not renewing and self.lock.is_set and (body.get("value") is not None or body.get("parts") is not None):
      # A new key, pasted on the card: confirmed with the vault password like
      # one added in Settings. Checked before the store is held (it is slow).
      if not body.get("password"):
        raise VaultError(403, "Enter your vault password to save a new key.")
      self._verified_lock(body["password"], actor=actor)
      confirmed = True
    else:
      confirmed = False
    with self._change():
      request = self._requests.get(request_id)
      if request is None:
        raise VaultError(404, "That request is gone.")
      if body.get("ticket") != request.get("ticket"):
        raise VaultError(409, "That request changed since it was shown; review it again.")
      name = request["key"]
      for_agents = request["requester"] == "agent"
      if not for_agents and request.get("install") is None:
        raise VaultError(409, "That app's request is still being checked; try again in a moment.")
      if request.get("renew"):
        return self._approve_renew(request_id, request, body, actor=actor)
      sites = validate_sites(body.get("sites"), "You and your agents" if for_agents else "An app")
      existing = self._records.get(name)
      if existing is not None:
        if body.get("value") is not None or body.get("parts") is not None:
          raise VaultError(
            409, f"{name} already exists, and approving only says who may use it where. "
            "Change the key itself on its page.",
          )
        grants, inject = existing["grants"], existing["inject"]
        if body.get("inject") is not None:
          if not sets_inject(existing, request) or validate_inject(body["inject"]) != request["inject"]:
            raise VaultError(
              409, f"{name} is already sent another way, or the request changed since it was shown; "
              "review it again.",
            )
          inject = request["inject"]
      else:
        grants = {"apps": [], "agents": False, "sites": []}
        # A key of several parts is sent as its request proposed: no default fits it.
        inject = body.get("inject") or (request["inject"] if request.get("parts") else dict(DEFAULT_INJECT))
      if for_agents:
        grants = {**grants, "agents": True, "sites": _with_sites(grants["sites"], sites)}
      else:
        grant = (app_grant(grants, request["app"], request["install"])
                 or {"id": request["app"], "install": request["install"], "sites": []})
        # A key grants an app id once: this installation's grant replaces any
        # other's for the same id, which no app can use any more.
        grants = {**grants, "apps": [*without_app(grants, request["app"]),
                                     {**grant, "sites": _with_sites(grant["sites"], sites)}]}
      put = {"grants": grants, "inject": inject}
      if existing is None:
        put.update(_new_key_parts(request, body))
      result = self.put_key(name, put, actor=actor, open_unlock=confirmed)
      self._requests.pop(request_id, None)
      self._audit_change(name, actor, f"granted {_asker_label(request)}")
    return {**result, "granted": request["app"] if not for_agents else "agents"}

  def _approve_renew(self, request_id: str, request: dict, body: dict, *, actor: str) -> dict:
    """Save the fresh value the owner pasted for ``request`` (``_ask_renew``).
    Only the value changes: who may use the key, where and how it is sent
    stay as they are.

    Checked in the same locked change as the write: the ask still waits (Not
    now, in any window, answered it), its asker may still be given one
    (``_renewable``), and the answer's ``access`` is the key's ``key_access``
    the card showed, so the value never reaches anyone the card didn't name.
    The caller holds a change open."""
    name = request["key"]
    record = self._records.get(name)
    if request["status"] != "pending":
      raise VaultError(409, "You already said Not now to this ask; the app asks again if it still needs a fresh value.")
    if record is None:
      raise VaultError(409, f"{name} was deleted since it was asked for.")
    if not _renewable(record, request):
      who = "Your agents" if request["requester"] == "agent" else "That app"
      raise VaultError(409, f"{who} may no longer be given a fresh {name}.")
    if body.get("access") != key_access(record):
      raise VaultError(409, f"Who uses {name}, or where it is sent, changed since this was shown; review it again.")
    if any(body.get(field) is not None for field in ("parts", "inject", "sites")):
      raise VaultError(400, "A fresh value changes only the value.")
    if body.get("value") is None:
      raise VaultError(400, f"Paste the fresh value for {name}.")
    # Saving the value settles this ask and any other app's for the same key.
    result = self.put_key(name, {"value": body["value"]}, actor=actor)
    self._audit_change(name, actor, f"saved a fresh value for {_asker_label(request)}")
    return {**result, "renewed": request["app"] if request["requester"] != "agent" else "agents"}

  def deny_request(self, request_id: str, body: dict | None = None, *, actor: str = "owner") -> dict:
    """Refuse an ask. A ``ticket`` in ``body`` must be the request's, as when
    approving, so a card left open while the request was replaced can't deny
    the newer ask.

    A refusal is the owner's answer about the key, so only the owner refuses
    (``actor`` ``owner``), as only the owner approves.
    """
    if actor != "owner":
      raise VaultError(403, "Only the owner can answer a key request, from Settings › Keys.")
    ticket = (body or {}).get("ticket")
    with self._change():
      request = self._requests.get(request_id)
      if request is None:
        raise VaultError(404, "That request is gone.")
      if ticket is not None and ticket != request.get("ticket"):
        raise VaultError(409, "That request changed since it was shown; review it again.")
      request["status"] = "denied"
      request["answered_at"] = _now()
      self._audit_change(request["key"], actor, f"denied {_asker_label(request)}")
    return {"denied": request_id}

  def forget_app(self, app_id: int, *, actor: str = "platform") -> dict:
    """Erase a purged app's own keys and drop its id from every grant and request.

    Erasing its keys is the purge's data deletion. Dropping its grants and
    requests is tidying: they name the purged installation, which no other
    app can ever be, even one that reuses the id.
    """
    validate_app_id(app_id)
    with self._change():
      deleted = self.erase_owned(app_id)
      withdrawn = self._withdraw(lambda entry_id, _install: entry_id == app_id, actor=actor, why="app purged")
    return {"keys": withdrawn["keys"], "deleted": deleted, "requests": withdrawn["requests"]}

  def withdraw_apps(self, installs, *, actor: str = "platform", why: str) -> dict:
    """Drop the app installations ``installs`` (``(app id, install)`` pairs;
    ``install`` None for entries not yet stamped with one) from every grant and
    request, in one change.

    Nothing is erased: a key one of them saved for itself stays, with its
    value, as the owner's (its origin goes with its app's grant), so the owner
    can let an app use it again. Whatever fails part way can therefore only
    leave grants withdrawn, which the owner can allow again. A restore uses
    this for the installations its database does not have; ``why`` says so in
    the audit log.
    """
    pairs = set()
    for app_id, install in installs:
      validate_app_id(app_id)
      pairs.add((app_id, None if install is None else validate_install(install, app_id)))
    return self._withdraw(lambda app_id, install: (app_id, install) in pairs, actor=actor, why=why)

  def _withdraw(self, names, *, actor: str, why: str) -> dict:
    """Drop every app grant and request ``names(app id, install)`` is true for."""
    with self._change():
      keys = []
      for name, record in self._records.items():
        gone = [g for g in record["grants"]["apps"] if names(g["id"], g.get("install"))]
        if not gone:
          continue
        record["grants"]["apps"] = [g for g in record["grants"]["apps"] if g not in gone]
        self._drop_orphaned_origin(record)
        self._touch(record)
        keys.append(name)
        for grant in gone:
          self._audit_change(name, actor, f"revoked app:{grant['id']} ({why})")
      requests = [rid for rid, item in self._requests.items()
                  if item["requester"] == "app" and names(item["app"], item.get("install"))]
      for rid in requests:
        del self._requests[rid]
    return {"keys": keys, "requests": len(requests)}

  def adopt_installs(self, installs: dict, *, actor: str = "platform") -> dict:
    """Stamp every app grant, request and key origin that names no
    installation yet with the installation ``installs`` (app id to install,
    every app the platform holds) gives its id, and withdraw those whose id
    no app holds, as a purge would (values kept).

    Only entries from a store before installations were recorded lack one;
    they match no app caller until stamped. Their ids named the apps the
    platform held then, as purges kept them, so the server calls this once
    it starts, before such an app could ask anew. Stamped entries are never
    changed here: one naming another installation is already unusable, and a
    purge or restore tidies it. A request its asker's grant now covers is
    settled, as when the owner widens a grant.
    """
    if actor.split(":", 1)[0] != "platform":
      raise VaultError(403, "Only the platform names app installations.")
    if not isinstance(installs, dict):
      raise VaultError(400, "Name each app id's installation.")
    known = {}
    for raw_id, install in installs.items():
      app_id = validate_app_id(int(raw_id) if isinstance(raw_id, str) and raw_id.isdigit() else raw_id)
      known[app_id] = validate_install(install, app_id)
    with self._change():
      withdrawn = self._withdraw(lambda app_id, install: install is None and app_id not in known,
                                 actor=actor, why="no app holds this id")
      stamped = 0
      for record in self._records.values():
        unstamped = [g for g in record["grants"]["apps"] if g.get("install") is None]
        for grant in unstamped:
          grant["install"] = known[grant["id"]]
        origin = record.get("origin")
        if origin and origin.get("install") is None and origin["app"] in known:
          origin["install"] = known[origin["app"]]
        self._drop_orphaned_origin(record)
        if unstamped:
          self._touch(record)
          stamped += len(unstamped)
      for item in self._requests.values():
        if item["requester"] == "app" and item.get("install") is None:
          item["install"] = known[item["app"]]
          stamped += 1
      for rid, item in list(self._requests.items()):
        record = self._records.get(item["key"])
        if record is not None and _grant_settles(asker_grant(record["grants"], item), item):
          del self._requests[rid]
    return {"stamped": stamped, **withdrawn}

  def forget_chat(self, chat: str, *, before: str, actor: str = "platform") -> int:
    """Withdraw the waiting requests the agent of deleted chat ``chat`` made
    up to its deletion at ``before``.

    Deleting the chat settled its card for good, so nothing could answer them
    there. A refusal stays: it is the owner's answer about the key, not the
    chat's. A request the chat asked for after ``before`` (``asked_at``: it
    was recovered and asked again) stays for the card it shows now, so a
    withdrawal that reaches the vault late never removes it.
    """
    if actor != "owner" and actor.split(":", 1)[0] != "platform":
      raise VaultError(403, "Only the platform withdraws a deleted chat's key requests.")
    cutoff = _instant(before)
    with self._change():
      waiting = [rid for rid, item in self._requests.items() if item["requester"] == "agent"
                 and item.get("chat") == chat and item["status"] == "pending"
                 and _instant(item.get("asked_at") or item["created_at"]) <= cutoff]
      for rid in waiting:
        request = self._requests.pop(rid)
        self._audit_change(request["key"], actor, f"forgot request {_asker_label(request)} (chat deleted)")
    return len(waiting)

  def forget_request(self, request_id: str, *, ticket: str | None = None, actor: str = "owner") -> bool:
    """Withdraw one request. With ``ticket``, only while it is still that
    exact ask: a later ask under the same id has its own ticket and stays.

    Removing a request, a refusal included, is the owner's choice or the
    platform's tidying, never an agent's: an agent could otherwise close
    another chat's request or undo the owner's refusal of an app.
    """
    if actor != "owner" and actor.split(":", 1)[0] != "platform":
      raise VaultError(403, "Only the owner can remove a key request, from Settings › Keys.")
    with self._change():
      request = self._requests.get(request_id)
      if request is None or (ticket is not None and request.get("ticket") != ticket):
        return False
      del self._requests[request_id]
      self._audit_change(request["key"], actor, f"forgot request {_asker_label(request)}")
    return True

  # -- use -----------------------------------------------------------------

  def authorize(self, name: str, caller: tuple[str, str], method: str, host: str, path: str) -> Loan:
    """Return what an allowed use sends (a ``Loan``), or raise the denial."""
    with self._lock:
      record = self._records.get(name)
      refused = f"{caller_name(caller)} may not use this key"
      if record is None:
        # An app without a grant learns nothing, including whether the name exists.
        if caller[0] == "app":
          raise GrantRefusal(403, refused)
        raise GrantRefusal(404, f"No key named {name}" if NAME_RE.fullmatch(name) else "No key by that name")
      if not caller_allowed(record["grants"], *caller):
        # A paused app is told what any app without a grant is told; the
        # owner's log says why.
        paused = caller[0] == "app" and app_grant(record["grants"], *app_caller(caller[1])) is not None
        raise GrantRefusal(403, refused, logged=f"{caller_name(caller)} is paused for this key" if paused else None)
      reason = site_allows(caller_sites(record["grants"], *caller), host, method, path)
      if reason:
        raise GrantRefusal(403, reason)
      inject = copy.deepcopy(record["inject"])
      refusal = signing_refusal(inject, host, path)
      if refusal:
        raise VaultError(403, refusal)
      used = {part["name"]: part for part in record["parts"] if part["name"] in recipe_parts(inject)}
      if sign_in_part(inject) is not None and sign_in_part(inject) not in used:
        raise VaultError(409, NOT_SIGNED_IN, code="not_signed_in")
      values = {part: self._open_part(name, stored) for part, stored in used.items()}
      if inject["type"] == "header":
        if any(ch in values[VALUE_PART] for ch in "\r\n"):
          raise VaultError(400, f"{name} has line breaks, so it can't be sent in a header.")
        try:
          (inject.get("prefix", "") + values[VALUE_PART]).encode("latin-1")
        except UnicodeEncodeError:
          raise VaultError(400, f"{name} has characters a header can't carry, so it can't be sent in a header.")
      else:
        # Headers can't carry a part with line breaks; a query or body can.
        recipe_headers(inject, values)
      return Loan(inject, values, frozenset(part for part, stored in used.items() if stored.get("secret")))

  # -- sign-ins (``oauth2_refresh``) ----------------------------------------
  #
  # Signing in fills a key's refresh token, signing out removes it, and a
  # provider that rotates it has the vault save the new one. The owner and
  # the owner's agents may sign a key in or out, and so may an app that may
  # use the key somewhere: a live (not paused) grant with a site. An app thus
  # steers a sign-in only into a key it was already granted, and never
  # receives a value.

  def _sign_in_record(self, name: str, caller: tuple[str, str]) -> dict:
    """The sign-in key ``name``, once ``caller`` may sign it in or out. The
    caller holds the lock."""
    record = self._records.get(name)
    if caller[0] == "app":
      grant = app_grant(record["grants"], *app_caller(caller[1])) if record is not None else None
      if grant is None or grant.get("paused") or not grant["sites"]:
        # As with a borrow, an app without a grant learns nothing, not even
        # whether the key exists.
        raise VaultError(403, f"{caller_name(caller)} may not use this key")
    elif record is None:
      raise VaultError(404, f"No key named {name}")
    elif caller[0] == "agent" and not record["grants"].get("agents"):
      # As for a borrow or a read: a key kept from agents is kept whole.
      raise VaultError(403, "Agents are switched off for this key in Settings › Keys.")
    if record["inject"]["type"] != "oauth2_refresh":
      raise VaultError(409, f"{name} isn't sent as a sign-in (oauth2_refresh).")
    return record

  def sign_in_status(self, name: str, caller: tuple[str, str]) -> dict:
    """Whether sign-in key ``name`` is signed in, where it renews, its
    client id (always plain), which an app needs to send the owner
    to the provider's consent page, and who signed it in: the provider's id
    for that account (``signed_in_account``), None when it didn't say or the
    key isn't signed in."""
    validate_name(name)
    with self._lock:
      record = self._sign_in_record(name, caller)
      inject = record["inject"]
      client = _part(record, inject["client_id"])
      signed_in = _part(record, inject["refresh_token"]) is not None
      return {
        "signed_in": signed_in,
        "token_host": endpoint_target(inject["token_endpoint"])[0],
        "client_id": client["text"],
        # Anything that drops the refresh token (signing out, new credentials)
        # hides it, and the next sign-in replaces it.
        "signed_in_by": record.get("signed_in_by") if signed_in else None,
      }

  def sign_in_parts(self, name: str, caller: tuple[str, str]) -> tuple[dict, dict]:
    """Sign-in key ``name``'s recipe and the values of the parts it has, read
    now: the refresh token only once signed in."""
    validate_name(name)
    with self._lock:
      record = self._sign_in_record(name, caller)
      inject = copy.deepcopy(record["inject"])
      values = {part["name"]: self._open_part(name, part) for part in record["parts"]
                if part["name"] in recipe_parts(inject)}
    return inject, values

  def save_sign_in(
    self, name: str, inject: dict, refresh_token: str | None, *,
    caller: tuple[str, str], replaces: str | None = None, account: str | None = None,
  ) -> bool:
    """Save ``refresh_token`` as sign-in key ``name``'s, or with None remove
    it (signing out), while the key is still sent with ``inject`` and
    ``caller`` may still sign it in. A renewal names the token it ``replaces``
    and is saved only while the key still holds that one, so it never undoes
    a sign-out or a newer sign-in. A new sign-in records ``account``, who
    signed in (``signed_in_account``); a renewal keeps it. Audited under
    ``caller``; returns whether the key changed.

    On a locked key the token is sealed to the vault password like every
    other part, and one saved while the key is unlocked stays usable for the
    rest of that unlock (``_carry_unlock``), so a rotation never locks the
    key's own borrows out."""
    with self._lock:
      outer = self._fresh_seals is None
      if outer:
        self._fresh_seals = {}
      try:
        changed = self._save_sign_in(name, inject, refresh_token, caller=caller, replaces=replaces,
                                     account=account)
        if outer and changed:
          self._carry_unlock(name, created=False, open_unlock=False, actor=caller_text(caller))
        return changed
      finally:
        if outer:
          self._fresh_seals = None

  def _save_sign_in(
    self, name: str, inject: dict, refresh_token: str | None, *,
    caller: tuple[str, str], replaces: str | None, account: str | None = None,
  ) -> bool:
    with self._change():
      record = self._sign_in_record(name, caller)
      if record["inject"] != inject:
        raise VaultError(409, f"How {name} is sent changed meanwhile; try again.")
      part_name = inject["refresh_token"]
      current = _part(record, part_name)
      if replaces is not None and (current is None or self._open_part(name, current) != replaces):
        return False
      kept = [part for part in record["parts"] if part["name"] != part_name]
      if refresh_token is None:
        if current is None:
          return False
        record["parts"] = kept
        record.pop("signed_in_by", None)
        outcome = "signed out"
      else:
        if len(kept) >= MAX_PARTS:
          raise VaultError(400, f"A key has at most {MAX_PARTS} parts.")
        meta = {"name": part_name, "label": (current or {}).get("label") or SIGN_IN_LABEL, "secret": True}
        record["parts"] = [*kept, self._seal_part(name, meta, validate_value(refresh_token),
                                                    locked=bool(record.get("locked")))]
        if replaces is None:
          if account:
            record["signed_in_by"] = account
          else:
            record.pop("signed_in_by", None)
        outcome = "sign-in renewed" if replaces is not None else "signed in"
      self._touch(record)
      self._audit_change(name, caller_text(caller), outcome)
    return True

  # -- logs and counters (never values) ----------------------------------------

  def _stamp(self) -> str:
    """A log timestamp that is unique and increasing within this process."""
    ms = max(int(time.time() * 1000), self._last_stamp_ms + 1)
    self._last_stamp_ms = ms
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + f".{ms % 1000:03d}Z"

  def _append(self, path: Path, rotate_bytes: int, fields: dict) -> dict:
    entry = {
      name: (str(value)[:LOG_FIELD_LIMITS[name]] if name in LOG_FIELD_LIMITS else value)
      for name, value in fields.items() if value is not None
    }
    with self._lock:
      entry["ts"] = self._stamp()
      line = (json.dumps(entry, sort_keys=True) + "\n").encode()
      try:
        if path.stat().st_size + len(line) > rotate_bytes:
          os.replace(path, path.with_suffix(".1.jsonl"))
      except FileNotFoundError:
        pass
      fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
      try:
        os.write(fd, line)
      finally:
        os.close(fd)
    return entry

  def log_traffic(
    self, key: str, caller: str, method: str, host: str, path: str, outcome: str,
    *, status: int | None = None, reason: str | None = None, ms: int | None = None,
  ) -> None:
    """One request through the use path, and the key's counters."""
    entry = self._append(self.usage_path, USAGE_ROTATE_BYTES, {
      "key": key, "caller": caller, "method": method, "host": host, "path": path,
      "outcome": outcome, "status": status, "reason": reason, "ms": ms,
    })
    with self._lock:
      if key not in self._records or outcome not in ("used", "denied"):
        return
      # Counted on a copy and kept only once written, like every change
      # (``_change`` would copy the whole store for one counter).
      stats = {**self._stats, key: dict(self._stats.get(key) or _empty_stats())}
      _count(stats[key], outcome, entry["ts"])
      self._write_stats(stats)
      self._stats = stats

  def log_event(
    self, key: str, caller: str, outcome: str,
    *, status: int | None = None, reason: str | None = None,
  ) -> None:
    """A read or a refusal, kept apart from use traffic (changes use ``_audit_change``)."""
    self._append(self.audit_path, AUDIT_ROTATE_BYTES, _audit_fields(key, caller, outcome, status=status, reason=reason))

  def usage(self, *, key: str | None = None, limit: int | None = 100) -> list[dict]:
    """Newest first, traffic and audit together."""
    entries = []
    for path in (
      self.usage_path.with_suffix(".1.jsonl"), self.usage_path,
      self.audit_path.with_suffix(".1.jsonl"), self.audit_path,
    ):
      try:
        lines = path.read_text().splitlines()
      except FileNotFoundError:
        continue
      for line in lines:
        try:
          entry = json.loads(line)
        except ValueError:
          continue
        if key is None or entry.get("key") == key:
          entries.append(entry)
    entries.sort(key=lambda entry: str(entry.get("ts", "")), reverse=True)
    return entries if limit is None else entries[:max(1, min(limit, 500))]


def _audit_fields(key: str, caller: str, outcome: str, *, status: int | None = None,
                  reason: str | None = None) -> dict:
  return {"key": key, "caller": caller, "method": "-", "host": "-", "path": "-",
          "outcome": outcome, "status": status, "reason": reason}


def _empty_stats() -> dict:
  return {"uses": 0, "denied": 0, "last_used": None}


def _count(item: dict, outcome: str, ts: str) -> None:
  if outcome == "used":
    item["uses"] += 1
    item["last_used"] = ts
  elif outcome == "denied":
    item["denied"] += 1


def sent_nowhere(grants: dict) -> bool:
  """No site of its own and no app with a site: nothing can send the key yet
  (an app saved or imported it with no site, say), so the first request
  approved for it may still choose how it is sent."""
  return not grants.get("sites") and not any(grant.get("sites") for grant in grants.get("apps") or [])


def sets_inject(record: dict | None, request: dict) -> bool:
  """Whether approving ``request`` sets how existing key ``record`` is sent:
  it proposed a slot other than the key's own, and nothing sends the key yet."""
  return (record is not None and request.get("inject") is not None
          and sent_nowhere(record["grants"]) and request["inject"] != record["inject"]
          and not recipe_fits(request["inject"], [part["name"] for part in record["parts"]]))


def _credential_parts(inject: dict) -> list[str]:
  """The parts a recipe treats as the secret itself, never shown as text."""
  kind = inject["type"]
  if kind == "basic":
    return [inject["password"]]
  if kind == "aws_sigv4":
    return [inject["secret_access_key"], *([inject["session_token"]] if inject.get("session_token") else [])]
  if kind == "jwt_bearer":
    return [inject["private_key"]]
  if kind == "oauth2_refresh":
    return [inject["client_secret"], inject["refresh_token"]]
  return []


def _refuse_plain_credentials(name: str, inject: dict, parts: list[dict]) -> None:
  """The secret itself stays secret; a sign-in's client id stays plain, since
  the app shows it to the provider's consent page (``sign_in_status``)."""
  for part in parts:
    if part["name"] in _credential_parts(inject) and not part["secret"]:
      raise VaultError(400, f"Part {part['name']} of {name} is the secret itself, so it stays secret.")
    if inject["type"] == "oauth2_refresh" and part["name"] == inject["client_id"] and part["secret"]:
      raise VaultError(400, f"Part {part['name']} of {name} is the client id the consent page shows, "
                       "so it isn't secret (secret: false).")


def _sends_a_secret(inject: dict, parts: list[dict]) -> bool:
  """Whether ``inject`` sends at least one secret part: what it sends is what
  the vault redacts, so a key sent with only plain parts would be no key. A
  sign-in's refresh token doesn't count: signing out removes it, and the key
  keeps its client secret."""
  sent = set(recipe_parts(inject)) - {sign_in_part(inject)}
  return any(part["secret"] for part in parts if part["name"] in sent)


def _new_key_parts(request: dict, body: dict) -> dict:
  """What the owner's answer saves for a key the request creates.

  A request listing parts gets exactly those, with the names, labels and
  secrecy it proposed and the values the answer carries (``parts``, a map
  of part name to value). Any other request gets the one ``value``.
  """
  specs = request.get("parts")
  if not specs:
    return {"value": body.get("value")}
  values = body.get("parts")
  if not isinstance(values, dict) or set(values) != {spec["name"] for spec in specs}:
    raise VaultError(400, "Give a value for each part the request lists.")
  return {"parts": [{**spec, "value": values[spec["name"]]} for spec in specs]}


def _part(record: dict, name: str) -> dict | None:
  return next((part for part in record.get("parts") or [] if part["name"] == name), None)


def _listed_part(part: dict) -> dict:
  listed = {"name": part["name"], "label": part.get("label", ""), "secret": bool(part.get("secret"))}
  if part.get("secret"):
    listed["multiline"] = bool(part.get("multiline"))
  else:
    listed["text"] = part["text"]
  return listed


def _migrated_to_parts(record: dict) -> dict:
  """A version 1 to 3 record: its one sealed value becomes the secret part
  ``value``. A damaged record (no sealed value) still loads, and only its own
  use fails ("can't be decrypted"), as before; one that already holds parts
  passes through."""
  if isinstance(record.get("parts"), list):
    return record
  migrated = {k: v for k, v in record.items() if k not in ("nonce", "sealed", "multiline")}
  migrated["parts"] = [{
    "name": VALUE_PART, "label": "", "secret": True,
    "nonce": record.get("nonce"), "sealed": record.get("sealed"), "multiline": bool(record.get("multiline")),
  }]
  return migrated


def _single_value(record: dict) -> bool:
  """Whether a key is what every key was before parts: one secret ``value``
  sent in a header or a query parameter."""
  parts = record.get("parts") or []
  return (len(parts) == 1 and parts[0]["name"] == VALUE_PART and parts[0].get("secret")
          and record["inject"]["type"] in ("header", "query") and not record.get("locked"))


def _store_payload(records: dict) -> dict:
  """The store as written: version 3 (one sealed value per key) while every
  key fits it, version 4 (parts) once any key needs more."""
  if not all(_single_value(record) for record in records.values()):
    return {"version": STORE_VERSION, "keys": records}
  flat = {}
  for name, record in records.items():
    [part] = record["parts"]
    flat[name] = {**{k: v for k, v in record.items() if k != "parts"},
                  "nonce": part["nonce"], "sealed": part["sealed"], "multiline": bool(part.get("multiline"))}
  return {"version": 3, "keys": flat}


def asker_grant(grants: dict, asker: dict) -> dict | None:
  """What a request's asker (an app, or the owner's agents) may already do
  with a key: the app's own grant, or for agents the owner's sites while the
  Agents switch is on."""
  if asker["requester"] == "agent":
    return {"sites": grants.get("sites") or []} if grants.get("agents") else None
  return app_grant(grants, asker["app"], asker.get("install"))


def _asked(request: dict) -> dict:
  """What a stored request asks: what approving it would grant."""
  return {"sites": request["sites"], "reason": request["reason"]}


def _asked_by(item: dict, asker: dict) -> bool:
  return item["requester"] == asker["requester"] and item["app"] == asker["app"]


def _asker_label(request: dict) -> str:
  """Who a request is for, as the audit log names it."""
  return "agents" if request["requester"] == "agent" else f"app:{request['app']}"


def _with_sites(current: list[dict], added: list[dict]) -> list[dict]:
  """``current`` plus each site of ``added`` it does not already list."""
  merged = {(s["host"], tuple(s["methods"]), tuple(s["paths"])): s for s in current}
  for site in added:
    merged.setdefault((site["host"], tuple(site["methods"]), tuple(site["paths"])), site)
  return list(merged.values())


def _sites_covered(grant: dict | None, wanted: list[dict]) -> bool:
  """Whether a grant (``asker_grant``) already allows everything in ``wanted``."""
  return grant is not None and not sites_outside(grant["sites"], wanted)


def _keeps_sign_in(before: dict, after: dict, body: dict) -> bool:
  """Whether an edit (``body``) that turned key record ``before`` into
  ``after`` left its sign-in as it was: both sign in at the same token
  endpoint with the same client id and refresh token parts, the refresh token
  is still there, and the edit gave neither part a new value nor removed it."""
  old, new = before["inject"], after["inject"]
  if old["type"] != "oauth2_refresh" or new["type"] != "oauth2_refresh":
    return False
  if any(old[field] != new[field] for field in ("token_endpoint", "client_id", "refresh_token")):
    return False
  touched = set(body.get("remove_parts") or [])
  touched |= {str(item.get("name") or "").strip() for item in body.get("parts") or []
              if isinstance(item, dict) and item.get("value") is not None}
  if body.get("value") is not None:
    touched.add(VALUE_PART)
  return _part(after, new["refresh_token"]) is not None and not touched & {new["client_id"], new["refresh_token"]}


def _renewable(record: dict | None, request: dict) -> bool:
  """Whether ``request``'s asker may still be given a fresh value of key
  ``record``: the key exists as the owner's own, with one value, and the
  asker holds a grant on it that isn't paused."""
  if record is None or record.get("origin") or [part["name"] for part in record.get("parts") or []] != [VALUE_PART]:
    return False
  grant = asker_grant(record["grants"], request)
  return grant is not None and not grant.get("paused")


def key_access(record: dict) -> str:
  """A short digest of who may use key ``record`` and where and how it is
  sent (its grants and recipe). The card asking for a fresh value shows those
  and answers with this, so a value saved after they changed is refused."""
  shown = json.dumps({"grants": record["grants"], "inject": record["inject"]}, sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(shown.encode()).hexdigest()[:16]


def _grant_settles(grant: dict | None, request: dict) -> bool:
  """Whether ``grant`` already gives ``request`` what it asks. An ask for a
  fresh value is settled only by the owner's answer, never by a grant."""
  return not request.get("renew") and _sites_covered(grant, request["sites"])


def _refuse_an_agent_widening(existing: dict | None, grants: dict) -> None:
  """Agents may take access away, but giving it is the owner's own decision.

  An agent that needs a key on a new site asks (``AGENT_ASK``), and the
  owner answers the card.
  """
  if existing is not None and grants["agents"] and not existing["grants"].get("agents"):
    raise VaultError(403, "Only you can let agents use this key, from Settings › Keys.")
  if widened_apps(existing["grants"] if existing else None, grants):
    raise VaultError(403, "Only you can let an app use a key, reach more sites or switch back on, "
                     "from Settings › Keys.")
  if sites_outside(existing["grants"]["sites"] if existing else [], grants["sites"]):
    raise VaultError(403, f"Only the owner adds sites a key is sent to; ask with {AGENT_ASK}.")


def _refuse_an_agent_choosing_endpoints(existing: dict | None, inject: dict) -> None:
  """A sign-in's token and revoke endpoints receive its client secret and
  refresh token outside the key's sites, so choosing them is the owner's
  decision, like adding a site. An agent may set up a new sign-in key (only
  its own parts reach those endpoints) and may drop a revoke endpoint, but
  never turn an existing key into a sign-in or move its endpoints: that would
  send the key's secrets, even a locked key's, to a host the agent picked."""
  if existing is None or inject["type"] != "oauth2_refresh":
    return
  before = existing["inject"]
  if (before["type"] != "oauth2_refresh" or inject["token_endpoint"] != before["token_endpoint"]
      or inject.get("revoke_endpoint") not in (None, before.get("revoke_endpoint"))):
    raise VaultError(403, f"Only the owner chooses where a sign-in is renewed or revoked; ask with {AGENT_ASK}.")


def _migrated_from_version_one(name: str, record: dict) -> dict:
  """A version 1 record with each app keeping exactly the sites it could reach.

  Validated like any new grant (duplicate app ids merge, a missing ``sites``
  is no sites), each app grant unstamped (see ``STORE_VERSION``), and an
  origin whose app no longer holds a grant is dropped, as every later change
  would.
  """
  grants = record.get("grants") or {}
  try:
    clean = validate_grants({"agents": grants.get("agents"), "sites": grants.get("sites") or []})
    app_ids = sorted({validate_app_id(app_id, f"'{app_id}' is not an app id.")
                      for app_id in grants.get("apps") or []})
  except VaultError as exc:
    raise SystemExit(f"key vault: version 1 key {name} can't be migrated ({exc.reason}); refusing to start")
  clean["apps"] = [{"id": app_id, "install": None, "sites": copy.deepcopy(clean["sites"]), "paused": False}
                   for app_id in app_ids]
  migrated = {**record, "grants": clean}
  if migrated.get("origin"):
    migrated["origin"] = {**migrated["origin"], "install": None}
  Vault._drop_orphaned_origin(migrated)
  return migrated


def _is_stored_request(item) -> bool:
  if not isinstance(item, dict):
    return False
  if item.get("requester") == "agent":
    asker_ok = item.get("app") is None
  else:
    asker_ok = (item.get("requester") in (None, "app") and isinstance(item.get("app"), int)
                and (item.get("install") is None or isinstance(item["install"], str)))
  return (
    asker_ok and isinstance(item.get("key"), str)
    and isinstance(item.get("sites"), list) and isinstance(item.get("status"), str)
    and isinstance(item.get("created_at"), str)
  )


# ---------------------------------------------------------------------------
# The vault socket: one HTTP server on a mode-0600 Unix socket, spoken to by
# the Möbius server, which attests every caller, and same-user owner tools.
# ---------------------------------------------------------------------------

USE_PATH_RE = re.compile(r"^/use/([^/]+)/([^/]+)(/.*)?$")


class FinalAnswer(http.client.HTTPResponse):
  """A site's final answer: interim 1xx answers (103 Early Hints) are skipped.

  http.client skips only 100 Continue itself and would hand a 103 back as the
  answer, leaving the real one unread. This relies on ``_read_status``, which
  ``begin`` calls for each status line.
  """

  MAX_INTERIM = 16

  def _read_status(self):
    for _ in range(self.MAX_INTERIM):
      version, status, reason = super()._read_status()
      if not 100 < status < 200 or status == 101:
        return version, status, reason
      http.client.parse_headers(self.fp)
    raise http.client.HTTPException("The site sent too many interim answers.")


class BorrowDeadline:
  """When a borrow must end, enforced on the site's connection.

  Connecting is bounded by the connection's timeout (``time_left`` when it is
  made): it limits the TCP connect, and the TLS handshake as a whole, since
  Python applies a socket's timeout to the handshake as one deadline. After
  that each read gets its own timeout, which alone would let a site that
  trickles header or chunk-size lines keep a borrow, and a purge waiting for
  it, open long past the deadline: ``watch`` shuts the site's connection down
  when the deadline passes, and ``stop`` cancels that.
  """

  def __init__(self, started: float) -> None:
    self.at = started + BORROW_DEADLINE_SECS
    self._cut = threading.Event()
    self._timer: threading.Timer | None = None

  @property
  def passed(self) -> bool:
    return self._cut.is_set() or time.monotonic() >= self.at

  def raise_if_passed(self) -> None:
    if self.passed:
      raise self._overrun()

  def time_left(self, limit: float) -> float:
    """The timeout for the next wait, at most ``limit``; 504 once the deadline passed."""
    left = self.at - time.monotonic()
    if self._cut.is_set() or left <= 0:
      raise self._overrun()
    return min(limit, left)

  @staticmethod
  def _overrun() -> VaultError:
    return VaultError(504, f"The site took longer than {BORROW_DEADLINE_SECS} seconds to answer.")

  def watch(self, sock: socket.socket) -> None:
    def cut() -> None:
      self._cut.set()
      # The plain socket's shutdown: an SSL socket's own would drop its TLS
      # state under the thread reading from it. Reads then end at once.
      with contextlib.suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)

    self._timer = threading.Timer(max(0.0, self.at - time.monotonic()), cut)
    self._timer.daemon = True
    self._timer.start()

  def stop(self) -> None:
    if self._timer is not None:
      self._timer.cancel()


class BorrowSlots:
  """Borrows running at once: at most ``per_caller`` for one caller
  (``app:<id>:<install>``, ``agent:<chat>``, ``owner``) and ``total`` in all;
  beyond either, 429."""

  def __init__(self, total: int, per_caller: int) -> None:
    self._lock = threading.Lock()
    self._total = total
    self._per_caller = per_caller
    self._held: dict[str, int] = {}

  def take(self, caller: str) -> None:
    with self._lock:
      if self._held.get(caller, 0) >= self._per_caller:
        raise VaultError(429, f"This caller already has {self._per_caller} requests running through the key vault; try again shortly.")
      if sum(self._held.values()) >= self._total:
        raise VaultError(429, "The key vault is busy with other requests; try again shortly.")
      self._held[caller] = self._held.get(caller, 0) + 1

  def give_back(self, caller: str) -> None:
    with self._lock:
      self._held[caller] -= 1
      if not self._held[caller]:
        del self._held[caller]


def _minted(loan: Loan, request: UpstreamRequest, bearer: str | None) -> list[str]:
  """What the vault made for this use and must hide from the answer: a
  minted token, or an AWS signature (an S3 error echoes it back), which is
  valid for that exact request for a while."""
  if bearer:
    return [bearer]
  if loan.inject["type"] != "aws_sigv4":
    return []
  authorization = next(value for name, value in request.headers if name.lower() == "authorization")
  return [authorization, authorization.rsplit("Signature=", 1)[-1]]


class TokenCache:
  """Tokens minted from private keys or renewed from sign-ins, in memory
  only, until shortly before they expire. Keyed by the key, its recipe and
  the parts it mints from, so any change to them mints afresh; a restart
  forgets them all."""

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self._tokens: dict[str, tuple[str, float]] = {}
    self._minting: dict[str, threading.Lock] = {}
    self._sign_ins: dict[str, threading.Lock] = {}
    # Sign-ins the provider refused (``invalid_grant``), by the cache key of
    # what was refused: borrows are told to sign in again without asking the
    # provider, until the key's parts or recipe change or it is signed in.
    self._refused: set[str] = set()

  def refuse(self, key: str) -> None:
    with self._lock:
      self._refused.add(key)

  def refused(self, key: str) -> bool:
    with self._lock:
      return key in self._refused

  def sign_in_lock(self, name: str) -> threading.Lock:
    """The lock renewing, signing in and signing out key ``name`` share. By
    key name, not by its parts: a provider that rotates refresh tokens may
    revoke the whole sign-in when one is spent twice, so two renewals of one
    key never overlap, and the second reads the token the first saved."""
    with self._lock:
      return self._sign_ins.setdefault(name, threading.Lock())

  def put(self, key: str, token: str, expires: float) -> None:
    with self._lock:
      self._tokens[key] = (token, expires)

  def drop_prefix(self, prefix: str) -> None:
    """Forget every token, and every refusal, whose cache key starts with
    ``prefix`` (one key's sign-in)."""
    with self._lock:
      self._tokens = {k: v for k, v in self._tokens.items() if not k.startswith(prefix)}
      self._refused = {k for k in self._refused if not k.startswith(prefix)}

  def get(self, key: str, mint) -> str:
    """The cached token, or one minted now. Simultaneous borrows of one key
    wait for a single mint rather than each exchanging a token."""
    with self._lock:
      minting = self._minting.setdefault(key, threading.Lock())
    with minting:
      now = time.time()
      with self._lock:
        held = self._tokens.get(key)
      if held is not None and held[1] - TOKEN_MARGIN_SECS > now:
        return held[0]
      token, expires = mint()
      with self._lock:
        self._tokens = {k: v for k, v in self._tokens.items() if v[1] > now}
        self._tokens[key] = (token, expires)
      return token

  def drop(self, key: str) -> None:
    """Forget a token the site refused (revoked upstream), so the next borrow mints afresh."""
    with self._lock:
      self._tokens.pop(key, None)


def _token_answer(host: str, status: int, data: bytes, *sent: str) -> dict:
  """The token endpoint's JSON answer. A refusal is a 502 in fixed words
  with only the provider's standard OAuth ``error`` code (``_oauth2_error``),
  left out should it equal a secret it was ``sent``: its free text could
  carry a secret in a form redaction misses."""
  if len(data) > MAX_TOKEN_ANSWER:
    raise VaultError(502, f"{host} answered the token request with too much.")
  try:
    answer = json.loads(data or b"{}")
  except ValueError:
    answer = None
  if not isinstance(answer, dict):
    raise VaultError(502, f"{host} didn't answer the token request with JSON ({status}).")
  if status >= 300:
    code = _oauth2_error(data)
    code = None if code in sent else code
    raise VaultError(502, f"{host} refused the token ({status}{', ' + code if code else ''}).")
  return answer


def _usable_token(host: str, token) -> str:
  if not isinstance(token, str) or not re.fullmatch(r"[\x21-\x7e]{8,4096}", token):
    raise VaultError(502, f"{host} answered without a usable token.")
  return token


def oauth2_token_form(inject: dict, values: dict, grant: dict) -> tuple[list[tuple[str, str]], bytes]:
  """A request to a sign-in's token or revoke endpoint: the ``grant``'s form
  fields and the client, in the form (``post``) or as Basic (``basic``, its
  id and secret form-encoded first, as OAuth 2 says)."""
  client_id = values[inject["client_id"]]
  secret = values[inject["client_secret"]]
  headers = [("Content-Type", "application/x-www-form-urlencoded"), ("Accept", "application/json")]
  fields = dict(grant)
  if inject["client_auth"] == "basic":
    pair = f"{urllib.parse.quote_plus(client_id)}:{urllib.parse.quote_plus(secret)}"
    headers.append(("Authorization", "Basic " + base64.b64encode(pair.encode()).decode()))
  else:
    fields["client_id"] = client_id
    fields["client_secret"] = secret
  return headers, urllib.parse.urlencode(fields).encode()


def _oauth2_error(data: bytes) -> str | None:
  """The standard OAuth ``error`` code (``OAUTH_ERRORS``) of a token
  endpoint's refusal, or None."""
  try:
    answer = json.loads(data[:MAX_TOKEN_ANSWER] or b"{}")
  except ValueError:
    return None
  code = answer.get("error") if isinstance(answer, dict) else None
  return code if isinstance(code, str) and code in OAUTH_ERRORS else None


def _ok_false_error(data: bytes, *sent: str) -> str | None:
  """The error code of a token endpoint that refuses with a 2xx answer
  saying ``ok: false`` (Slack's ``oauth.v2.access``): a short lowercase
  code, or ``unknown`` when it names none or one that equals a secret it was
  ``sent``. None for any other answer."""
  try:
    answer = json.loads(data[:MAX_TOKEN_ANSWER] or b"{}")
  except ValueError:
    return None
  if not isinstance(answer, dict) or answer.get("ok") is not False:
    return None
  code = answer.get("error")
  if not isinstance(code, str) or not OK_FALSE_ERROR_RE.fullmatch(code) or code in sent:
    return "unknown"
  return code


def oauth2_access(host: str, answer: dict, now: float) -> tuple[str, float]:
  """The access token in a token endpoint's answer and when to stop using
  it: after ``expires_in`` seconds (an hour when it doesn't say, a day at
  most)."""
  lifetime = answer.get("expires_in")
  if isinstance(lifetime, str) and lifetime.isdigit():
    lifetime = int(lifetime)
  if isinstance(lifetime, bool) or not isinstance(lifetime, int) or lifetime <= 0:
    lifetime = OAUTH_DEFAULT_LIFETIME
  return _usable_token(host, answer.get("access_token")), now + min(lifetime, OAUTH_MAX_LIFETIME)


def _id_token_claims(answer: dict) -> dict:
  """The claims of an OpenID token endpoint's ``id_token``, or {}.

  Read without checking its signature: the vault received it straight from
  the token endpoint the owner approved, over TLS, so it says what that
  endpoint said; it only tells the caller which account signed in."""
  try:
    payload = str(answer.get("id_token") or "").split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
  except (IndexError, ValueError, binascii.Error):
    return {}
  return claims if isinstance(claims, dict) else {}


def id_token_email(answer: dict) -> str | None:
  """The ``email`` an OpenID token endpoint's ``id_token`` names, or None."""
  email = _id_token_claims(answer).get("email")
  return email if isinstance(email, str) and len(email) <= 254 and EMAIL_RE.fullmatch(email) else None


def signed_in_account(answer: dict) -> str | None:
  """The provider's own id for the account that signed in, or None: Slack's
  ``authed_user.id`` (the person who added the app to the workspace), else
  the OpenID ``id_token``'s ``sub``. An app uses it to know who signed in,
  for example to greet the person who installed it."""
  slack = answer.get("authed_user")
  account = slack.get("id") if isinstance(slack, dict) else None
  if account is None:
    account = _id_token_claims(answer).get("sub")
  return account if isinstance(account, str) and ACCOUNT_RE.fullmatch(account) else None


def signed_in_answer(answer: dict, *known: str) -> dict:
  """What finishing a sign-in answers: that it worked, the ``scope`` granted,
  the account's ``email`` and the provider's id for it (``signed_in_by``),
  each only in its strict form and dropped (None) if it holds any ``known``
  secret (the client secret, a refresh, access or id token, the code), so a
  provider can't pass one to the caller there."""
  scope = answer.get("scope")
  shown = {"scope": scope if isinstance(scope, str) and len(scope) <= 2048 and OAUTH_SCOPE_RE.fullmatch(scope) else None,
           "email": id_token_email(answer), "signed_in_by": signed_in_account(answer)}
  for field, text in shown.items():
    if text is not None and any(secret and secret in text for secret in known):
      shown[field] = None
  return {"signed_in": True, **shown}


def _authorization_code_grant(body: dict) -> dict:
  """The form that finishes a sign-in, from what the caller's redirect got
  back: the authorization ``code``, the ``redirect_uri`` the sign-in began
  with, and its PKCE ``code_verifier`` if it used one."""
  code, redirect, verifier = body.get("code"), body.get("redirect_uri"), body.get("code_verifier")
  if not isinstance(code, str) or not re.fullmatch(r"[\x21-\x7e]{1,%d}" % MAX_AUTH_CODE, code):
    raise VaultError(400, f"Send the code the sign-in returned: printable text of at most {MAX_AUTH_CODE} characters.")
  url = urllib.parse.urlsplit(redirect) if isinstance(redirect, str) else None
  if (url is None or len(redirect) > MAX_REDIRECT_URI or url.scheme != "https" or not url.hostname
      or not re.fullmatch(r"[\x21-\x7e]+", redirect)):
    raise VaultError(400, "Send the redirect_uri the sign-in began with: an https address.")
  grant = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect}
  if verifier is not None:
    if not isinstance(verifier, str) or not PKCE_VERIFIER_RE.fullmatch(verifier):
      raise VaultError(400, "A code_verifier is 43 to 128 letters, digits, '-', '.', '_' or '~'.")
    grant["code_verifier"] = verifier
  return grant


def _sign_in_cache_key(name: str, inject: dict, values: dict) -> str:
  """Where a sign-in's access token is cached: by its key name (so signing
  out forgets it, ``TokenCache.drop_prefix``), recipe and parts."""
  return f"oauth2:{name}:" + hashlib.sha256(json.dumps([inject, values], sort_keys=True).encode()).hexdigest()


class VaultHandler(BaseHTTPRequestHandler):
  server_version = "MobiusKeyVault/2"
  sys_version = ""
  protocol_version = "HTTP/1.1"
  vault: Vault
  connect = staticmethod(open_pinned_connection)

  def address_string(self) -> str:
    return "vault-socket"

  def log_message(self, format, *args) -> None:  # noqa: A002 - stdlib signature
    pass

  def _send_json(
    self, status: int, payload, *, denied: bool = False, sent_key: str | None = None,
  ) -> None:
    self._answer_started = True
    body = json.dumps(payload).encode()
    self.send_response(status)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Connection", "close")
    if denied:
      self.send_header("X-Vault-Denied", "1")
    if sent_key is not None:
      # The request had already gone out with the key when it failed.
      self.send_header("X-Vault-Key", sent_key)
    self.end_headers()
    if self.command != "HEAD":
      self.wfile.write(body)

  def _handle(self) -> None:
    # One exchange per connection: a refusal can leave a body unread, which
    # must never be parsed as the next request.
    self.close_connection = True
    self._answer_started = False
    split = urllib.parse.urlsplit(self.path)
    try:
      if split.path.startswith("/use/"):
        self._use(split)
      else:
        self._admin_answer(split)
    except OSError as exc:
      # The store or a log could not be written (a full disk): the change did
      # not take effect, and the caller hears so rather than an empty reply.
      if not self._answer_started:
        with contextlib.suppress(OSError):
          self._send_json(500, {"error": f"The key vault could not write its files ({type(exc).__name__})."})

  # -- owner and handshake operations ----------------------------------------

  def _admin_answer(self, split) -> None:
    try:
      self._admin(split)
    except VaultError as exc:
      self._send_json(exc.status, {"error": exc.reason, **exc.coded()})
    except ValueError:
      self._send_json(400, {"error": "Invalid request."})

  def _content_length(self) -> int | None:
    raw = self.headers.get("Content-Length")
    if not raw:
      return None
    if not re.fullmatch(r"[0-9]{1,15}", raw.strip()):
      raise VaultError(400, "Invalid Content-Length.")
    return int(raw)

  def _json_body(self) -> dict:
    size = self._content_length() or 0
    if size > MAX_ADMIN_BYTES:
      raise VaultError(413, "Request too large.")
    try:
      body = json.loads(self.rfile.read(size) or b"{}")
    except ValueError:
      raise VaultError(400, "Invalid JSON.")
    if not isinstance(body, dict):
      raise VaultError(400, "Invalid JSON.")
    return body

  def _manager(self) -> str:
    """Who is changing the store, as the server attested it; never an app.

    Every change names its caller so the audit log records who made it.
    """
    caller = parse_caller(self.headers.get("X-Vault-Caller"))
    if caller[0] == "app":
      raise VaultError(403, "Apps cannot change keys.")
    return caller_text(caller)

  def _admin(self, split) -> None:
    parts = [urllib.parse.unquote(p) for p in split.path.split("/") if p]
    query = dict(urllib.parse.parse_qsl(split.query))
    method = self.command
    vault = self.vault
    if method == "GET" and parts == ["health"]:
      self._send_json(200, {"ok": True, "keys": len(vault.list_keys())})
    elif method == "GET" and parts == ["keys"]:
      self._send_json(200, {"keys": vault.list_keys()})
    elif method == "PUT" and len(parts) == 2 and parts[0] == "keys":
      self._send_json(200, vault.put_key(parts[1], self._json_body(), actor=self._manager()))
    elif method == "DELETE" and len(parts) == 2 and parts[0] == "keys":
      if not vault.revoke_key(parts[1], actor=self._manager()):
        raise VaultError(404, f"No key named {parts[1]}")
      self._send_json(200, {"revoked": parts[1]})
    elif method == "GET" and len(parts) == 3 and parts[0] == "keys" and parts[2] == "value":
      caller = parse_caller(self.headers.get("X-Vault-Caller"))
      part = query.get("part") or VALUE_PART
      answer = {"name": parts[1], "value": vault.reveal(parts[1], caller, part)}
      self._send_json(200, answer if part == VALUE_PART else {**answer, "part": part})
    elif method == "GET" and len(parts) == 3 and parts[0] == "keys" and parts[2] == "oauth2":
      self._send_json(200, vault.sign_in_status(parts[1], parse_caller(self.headers.get("X-Vault-Caller"))))
    elif method == "POST" and len(parts) == 4 and parts[:1] + parts[2:] == ["keys", "oauth2", "exchange"]:
      self._send_json(200, self._sign_in(parts[1], self._json_body()))
    elif method == "POST" and len(parts) == 4 and parts[:1] + parts[2:] == ["keys", "oauth2", "disconnect"]:
      self._send_json(200, self._sign_out(parts[1]))
    elif method == "POST" and len(parts) == 3 and parts[0] == "keys" and parts[2] == "give-up":
      caller = parse_caller(self.headers.get("X-Vault-Caller"))
      if caller[0] != "app":
        raise VaultError(403, "Only an app gives up a key it uses; you delete keys in Settings › Keys.")
      self._send_json(200, vault.give_up(parts[1], *app_caller(caller[1])))
    elif method == "GET" and parts == ["lock"]:
      self._send_json(200, vault.lock_status())
    elif method == "POST" and parts == ["lock", "check"]:
      body = self._json_body()
      self._send_json(200, vault.check_password(body.get("password"), actor=self._manager(),
                                                purpose="opened Settings › Keys"))
    elif method == "PUT" and parts == ["lock", "password"]:
      self._send_json(200, vault.set_lock_password(self._json_body(), actor=self._manager()))
    elif method == "POST" and parts == ["lock", "recovery"]:
      body = self._json_body()
      self._send_json(200, vault.enable_recovery(body.get("password"), actor=self._manager(),
                                                 replace=body.get("replace") is True,
                                                 replaces=body.get("replaces")))
    elif method == "DELETE" and parts == ["lock", "recovery"]:
      self._send_json(200, vault.disable_recovery(self._json_body(), actor=self._manager()))
    elif method == "POST" and parts == ["lock", "recovery", "account"]:
      self._send_json(200, vault.account_holds_recovery(self._json_body(), actor=self._manager()))
    elif method == "POST" and parts == ["lock", "recovery", "reset"]:
      self._send_json(200, vault.reset_password_with_share(self._json_body(), actor=self._manager()))
    elif method == "POST" and len(parts) == 3 and parts[0] == "keys" and parts[2] == "unlock":
      body = self._json_body()
      self._send_json(200, vault.unlock_key(parts[1], body.get("password"), actor=self._manager(),
                                            for_good=body.get("for_good") is True))
    elif method == "POST" and len(parts) == 3 and parts[0] == "keys" and parts[2] == "relock":
      self._send_json(200, vault.relock_key(parts[1], actor=self._manager()))
    elif method == "GET" and parts == ["usage"]:
      limit = int(query.get("limit") or 100)
      self._send_json(200, {"usage": vault.usage(key=query.get("key") or None, limit=limit)})
    elif method == "GET" and parts == ["requests"]:
      self._send_json(200, {"requests": vault.list_requests()})
    elif method == "POST" and parts == ["requests"]:
      caller = parse_caller(self.headers.get("X-Vault-Caller"))
      if caller[0] == "app":
        self._send_json(200, vault.request_access(*app_caller(caller[1]), self._json_body()))
      elif caller[0] == "agent":
        self._send_json(200, vault.request_for_agents(self._json_body(), actor=caller_text(caller)))
      else:
        raise VaultError(403, "Only apps and agents ask for keys.")
    elif method == "POST" and len(parts) == 3 and parts[0] == "requests" and parts[2] == "approve":
      self._send_json(200, vault.approve_request(parts[1], self._json_body(), actor=self._manager()))
    elif method == "POST" and len(parts) == 3 and parts[0] == "requests" and parts[2] == "deny":
      self._send_json(200, vault.deny_request(parts[1], self._json_body(), actor=self._manager()))
    elif method == "POST" and parts == ["owned"]:
      body = self._json_body()
      if not isinstance(body.get("app"), int) or not isinstance(body.get("name"), str):
        raise VaultError(400, "Name the app id, its installation and its secret name.")
      self._send_json(200, vault.save_owned(
        body["app"], body.get("install"), body["name"], body.get("value"), sites=body.get("sites"),
      ))
    elif method == "POST" and parts == ["owned", "release"]:
      body = self._json_body()
      if not isinstance(body.get("app"), int) or not isinstance(body.get("name"), str):
        raise VaultError(400, "Name the app id, its installation and its secret name.")
      released = vault.release_owned(body["app"], body.get("install"), body["name"])
      if released is None:
        raise VaultError(404, "That app owns no such key.")
      self._send_json(200, released)
    elif method == "POST" and parts == ["apps", "installs"]:
      self._send_json(200, vault.adopt_installs(self._json_body().get("installs"), actor=self._manager()))
    elif method == "DELETE" and len(parts) == 2 and parts[0] == "apps" and parts[1].isdigit():
      self._send_json(200, vault.forget_app(int(parts[1]), actor=self._manager()))
    elif method == "DELETE" and len(parts) == 3 and parts[0] == "apps" and parts[1].isdigit() and parts[2] == "owned":
      self._send_json(200, {"deleted": vault.erase_owned(int(parts[1]))})
    elif method == "DELETE" and len(parts) == 3 and parts[0] == "chats" and parts[2] == "requests":
      if not query.get("before"):
        raise VaultError(400, "Name when the chat was deleted (before=).")
      self._send_json(200, {"forgotten": vault.forget_chat(
        parts[1], before=query["before"], actor=self._manager(),
      )})
    elif method == "DELETE" and len(parts) == 2 and parts[0] == "requests":
      if not vault.forget_request(parts[1], ticket=query.get("ticket") or None, actor=self._manager()):
        raise VaultError(404, "That request is gone.")
      self._send_json(200, {"forgotten": parts[1]})
    else:
      self._send_json(404, {"error": "not found"})

  # -- use -------------------------------------------------------------------

  def _use(self, split) -> None:
    match = USE_PATH_RE.fullmatch(split.path)
    if not match:
      self._send_json(404, {"error": "Use /use/<key>/<host>/<path>."})
      return
    name = urllib.parse.unquote(match.group(1))
    # The log names a key only by a valid key name, never by the caller's text.
    logged_name = name if NAME_RE.fullmatch(name) else "(invalid name)"
    host = match.group(2).lower()
    raw_path = match.group(3) or "/"
    method = self.command
    caller_label = "unknown"
    started = time.monotonic()
    deadline = BorrowDeadline(started)
    borrowing = False
    self._keep = None
    try:
      try:
        caller = parse_caller(self.headers.get("X-Vault-Caller"))
        caller_label = caller_text(caller)
        self.server.borrows.take(caller_label)
        borrowing = True
        if not HOST_RE.fullmatch(host) or host.startswith("*."):
          raise VaultError(400, "The destination must be a site name like api.example.com (HTTPS, port 443).")
        path = normalized_request_path(raw_path)
        keep = self.headers.get("X-Vault-Keep")
        if keep is not None:
          if caller[0] != "app":
            raise VaultError(400, "Only an app keeps an answer's fields in a key of its own.")
          self._keep = (validate_keep(keep), app_caller(caller[1]))
        body = self._read_body()
        loan = self.vault.authorize(name, caller, method, host, path)
        bearer = self._bearer(name, loan, deadline) if loan.inject["type"] in TOKEN_RECIPES else None
        request, body = build_upstream_request(
          method=method, host=host, raw_path=raw_path, raw_query=split.query,
          caller_headers=list(self.headers.items()), loan=loan, body=body, bearer=bearer,
        )
      except VaultError as exc:
        refused = exc.status < 500 and exc.status != 429
        self.vault.log_traffic(
          logged_name, caller_label, method, host, raw_path, "denied" if refused else "failed",
          status=exc.status, reason=exc.logged if isinstance(exc, GrantRefusal) else exc.reason,
        )
        answer = {"error": "denied", "reason": exc.reason, **exc.coded()}
        if isinstance(exc, GrantRefusal) and caller_label.split(":", 1)[0] == "agent":
          # Agents do not widen a key themselves: the owner answers a card.
          answer["ask"] = AGENT_ASK
        elif isinstance(exc, KeyLocked) and caller_label.split(":", 1)[0] == "agent":
          answer["ask"] = AGENT_UNLOCK
        self._send_json(exc.status, answer, denied=True)
        return
      self._relay(logged_name, caller_label, request, body, loan.echoes(*_minted(loan, request, bearer)), started, deadline)
    finally:
      deadline.stop()
      if borrowing:
        self.server.borrows.give_back(caller_label)

  # -- tokens from private keys -------------------------------------------

  def _bearer(self, name: str, loan: Loan, deadline: BorrowDeadline) -> str:
    if loan.inject["type"] == "oauth2_refresh":
      return self._renewed(name, deadline)
    inject = loan.inject
    private = loan.values[inject["private_key"]]
    key = hashlib.sha256(json.dumps([name, inject, private], sort_keys=True).encode()).hexdigest()
    self._token_key = key
    return self.server.tokens.get(key, lambda: self._mint(inject, private, deadline))

  def _mint(self, inject: dict, private: str, deadline: BorrowDeadline) -> tuple[str, float]:
    """A token for ``inject``: the signed JWT itself, or what its fixed
    exchange endpoint gives for it."""
    jwt, expires = sign_jwt(inject, private, time.time())
    exchange = inject.get("exchange")
    if exchange is None:
      return jwt, expires
    if exchange["kind"] == "google":
      host, path = GOOGLE_TOKEN
      body = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": jwt,
      }).encode()
      headers = [("Content-Type", "application/x-www-form-urlencoded")]
    else:
      host, path = GITHUB_API, f"/app/installations/{exchange['installation_id']}/access_tokens"
      body = b""
      headers = [("Authorization", f"Bearer {jwt}"), ("Accept", "application/vnd.github+json"),
                 ("X-GitHub-Api-Version", "2022-11-28"), ("User-Agent", "mobius-key-vault")]
    status, data = self._token_request(host, path, headers, body, deadline)
    answer = _token_answer(host, status, data, jwt)
    now = time.time()
    if exchange["kind"] == "google":
      lifetime = answer.get("expires_in")
      if isinstance(lifetime, bool) or not isinstance(lifetime, int) or lifetime <= 0:
        raise VaultError(502, f"{host} didn't say when its token expires.")
      return _usable_token(host, answer.get("access_token")), now + lifetime
    try:
      expires_at = calendar.timegm(time.strptime(str(answer.get("expires_at")), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
      raise VaultError(502, f"{host} didn't say when its token expires.")
    return _usable_token(host, answer.get("token")), float(expires_at)

  # -- sign-ins ------------------------------------------------------------

  def _renewed(self, name: str, deadline: BorrowDeadline) -> str:
    """An access token for sign-in key ``name``: the cached one, or one its
    refresh token buys now. Under the key's sign-in lock the parts are read
    afresh, so a borrow that waited for another's renewal uses the refresh
    token that renewal saved, never the one it spent."""
    with self.server.tokens.sign_in_lock(name):
      inject, values = self.vault.sign_in_parts(name, OAUTH_RENEWER)
      if inject["refresh_token"] not in values:
        raise VaultError(409, NOT_SIGNED_IN, code="not_signed_in")
      key = self._token_key = _sign_in_cache_key(name, inject, values)
      tokens = self.server.tokens
      if tokens.refused(key):
        raise VaultError(409, SIGN_IN_EXPIRED, code="reauth_required")
      try:
        return tokens.get(key, lambda: self._renew(name, inject, values, deadline))
      except VaultError as exc:
        if exc.code == "reauth_required":
          tokens.refuse(key)
        raise

  def _renew(self, name: str, inject: dict, values: dict, deadline: BorrowDeadline) -> tuple[str, float]:
    """Spend the refresh token once. A provider that hands back another
    saves it as a change by ``platform:oauth-refresh``, and the token it
    bought is cached under the renewed parts too, so the next borrow uses it
    rather than renewing again. A refused refresh token (``invalid_grant``)
    means signing in again (``reauth_required``)."""
    refresh = values[inject["refresh_token"]]
    host, answer = self._sign_in_request(
      inject, values, {"grant_type": "refresh_token", "refresh_token": refresh}, deadline, renewing=True,
    )
    token, expires = oauth2_access(host, answer, time.time())
    renewed = answer.get("refresh_token")
    if renewed is not None and renewed != refresh:
      renewed = _usable_token(host, renewed)
      if self.vault.save_sign_in(name, inject, renewed, caller=OAUTH_RENEWER, replaces=refresh):
        self.server.tokens.put(_sign_in_cache_key(name, inject, {**values, inject["refresh_token"]: renewed}),
                               token, expires)
    return token, expires

  def _sign_in_request(
    self, inject: dict, values: dict, grant: dict, deadline: BorrowDeadline, *, renewing: bool = False,
  ) -> tuple[str, dict]:
    """POST ``grant`` to the sign-in's token endpoint; its host and answer."""
    host, path = endpoint_target(inject["token_endpoint"])
    headers, body = oauth2_token_form(inject, values, grant)
    status, data = self._token_request(host, path, headers, body, deadline)
    if renewing and status >= 300 and _oauth2_error(data) == "invalid_grant":
      raise VaultError(409, SIGN_IN_EXPIRED, code="reauth_required")
    sent = [value for field, value in grant.items() if field not in ("grant_type", "redirect_uri")]
    refused = _ok_false_error(data, *values.values(), *sent) if status < 300 else None
    if refused is not None:
      # Slack's style: a 200 answer saying ok: false with an error code.
      if renewing and refused in OK_FALSE_SIGN_IN_GONE:
        raise VaultError(409, SIGN_IN_EXPIRED, code="reauth_required")
      raise VaultError(502, f"{host} refused the token ({refused}).")
    return host, _token_answer(host, status, data, *values.values(), *sent)

  def _sign_in(self, name: str, body: dict) -> dict:
    """Finish a sign-in: exchange the authorization ``code`` the provider
    sent back to ``redirect_uri`` (with the PKCE ``code_verifier``, if the
    sign-in began with one) for a refresh token, and keep it as the key's.
    Answers only whether it worked, the scope granted, the account's
    email and the provider's id for it: never a token."""
    caller = parse_caller(self.headers.get("X-Vault-Caller"))
    grant = _authorization_code_grant(body)
    with self.server.tokens.sign_in_lock(name):
      inject, values = self.vault.sign_in_parts(name, caller)
      host, answer = self._sign_in_request(inject, values, grant, BorrowDeadline(time.monotonic()))
      refresh = answer.get("refresh_token")
      if refresh is None:
        raise VaultError(502, f"{host} signed in but gave no lasting sign-in (no refresh token): ask it "
                         "for offline access, and for consent again if this account signed in before.")
      refresh = _usable_token(host, refresh)
      token, expires = oauth2_access(host, answer, time.time())
      shown = signed_in_answer(answer, values[inject["client_secret"]], values.get(inject["refresh_token"]),
                               refresh, token, str(answer.get("id_token") or ""), grant["code"],
                               grant.get("code_verifier"))
      self.vault.save_sign_in(name, inject, refresh, caller=caller, account=shown["signed_in_by"])
      self.server.tokens.drop_prefix(f"oauth2:{name}:")
      self.server.tokens.put(_sign_in_cache_key(name, inject, {**values, inject["refresh_token"]: refresh}),
                             token, expires)
    return shown

  def _sign_out(self, name: str) -> dict:
    """Sign key ``name`` out: revoke its refresh token where the recipe says
    (best effort: a provider that can't be reached still signs out here),
    then remove it and forget its access tokens."""
    caller = parse_caller(self.headers.get("X-Vault-Caller"))
    revoked = False
    with self.server.tokens.sign_in_lock(name):
      inject, values = self.vault.sign_in_parts(name, caller)
      refresh = values.get(inject["refresh_token"])
      if refresh is not None and inject.get("revoke_endpoint"):
        host, path = endpoint_target(inject["revoke_endpoint"])
        headers, body = oauth2_token_form(inject, values, {"token": refresh})
        try:
          status, _ = self._token_request(host, path, headers, body, BorrowDeadline(time.monotonic()))
          revoked = 200 <= status < 300
        except VaultError:
          pass
      self.vault.save_sign_in(name, inject, None, caller=caller)
      self.server.tokens.drop_prefix(f"oauth2:{name}:")
    return {"signed_in": False, "revoked": revoked}

  def _token_request(self, host, path, headers, body, deadline: BorrowDeadline) -> tuple[int, bytes]:
    connection = None
    try:
      connection = self.connect(host, deadline.time_left(UPSTREAM_TIMEOUT_SECS))
      connection.putrequest("POST", path, skip_host=True, skip_accept_encoding=True)
      for header, value in [("Host", host), ("Accept-Encoding", "identity"), *headers,
                            ("Content-Length", str(len(body)))]:
        connection.putheader(header, value)
      connection.endheaders(body)
      response = connection.getresponse()
      return response.status, response.read(MAX_TOKEN_ANSWER + 1)
    except (OSError, http.client.HTTPException) as exc:
      deadline.raise_if_passed()
      raise VaultError(502, f"{host} could not be reached for a token ({type(exc).__name__}).")
    finally:
      if connection is not None:
        connection.close()

  def _relay(self, name, caller_label, request: UpstreamRequest, body, echoes, started, deadline: BorrowDeadline) -> None:
    method, host, raw_path = request.method, request.host, request.target.split("?", 1)[0]
    connection = None
    self._key_sent = False  # set once the request, key included, starts to leave
    try:
      connection, sock, response = self._open_upstream(request, body, deadline)
      if response.status == 401 and getattr(self, "_token_key", None):
        self.server.tokens.drop(self._token_key)
      inflater = Inflater(response.getheaders())
    except VaultError as exc:
      if connection is not None:
        connection.close()
      # A 403 here is the destination check (non-public address) and a 400 a
      # request HTTP can't carry, refusals like any other; anything else is
      # the site failing to answer.
      refused = exc.status in (400, 403)
      self.vault.log_traffic(
        name, caller_label, method, host, raw_path, "denied" if refused else "failed",
        status=exc.status, reason=exc.reason,
        ms=int((time.monotonic() - started) * 1000),
      )
      self._send_json(
        exc.status, {"error": "denied" if refused else "upstream", "reason": exc.reason},
        denied=True, sent_key=name if self._key_sent else None,
      )
      return

    def record(failure: str | None) -> None:
      self.vault.log_traffic(
        name, caller_label, method, host, raw_path, "failed" if failure else "used",
        status=response.status, reason=failure,
        ms=int((time.monotonic() - started) * 1000),
      )

    try:
      if self._keep is not None:
        self._kept_answer(name, response, inflater, echoes, record, sock, deadline)
      else:
        self._stream_answer(name, response, inflater, echoes, record, sock, deadline)
    finally:
      connection.close()

  def _has_body(self, response) -> bool:
    return self.command != "HEAD" and response.status not in (204, 304) and response.status >= 200

  def _send_head(self, name, response, inflater: Inflater, echoes, has_body: bool, record, extra=()) -> bool:
    """Send the answer's status and headers; False when the caller is gone.

    The status goes out with its standard reason phrase and the site's
    ``X-Vault-*`` headers are dropped: neither may speak for the vault.
    ``extra`` are the vault's own headers about this answer.
    """
    self._answer_started = True
    self.connection.settimeout(CALLER_SEND_TIMEOUT_SECS)
    try:
      self.send_response(response.status)
      for header, header_value in inflater.headers:
        lowered = header.lower()
        if lowered in HOP_BY_HOP or lowered == "content-length" or lowered.startswith("x-vault-"):
          continue
        cleaned = redact(header_value.encode("latin-1", "replace"), echoes).decode("latin-1")
        self.send_header(header, cleaned)
      self.send_header("Transfer-Encoding" if has_body else "Content-Length", "chunked" if has_body else "0")
      self.send_header("Connection", "close")
      self.send_header("X-Vault-Key", name)
      for header, header_value in extra:
        self.send_header(header, header_value)
      self.end_headers()
    except OSError:
      # The key was sent and the site answered: the use happened even though
      # the caller no longer takes the answer, so it is still logged.
      record("The caller stopped waiting before the answer arrived")
      return False
    return True

  def _send_chunk(self, data: bytes, deadline: BorrowDeadline) -> None:
    # One inflated piece can be megabytes, and a socket timeout bounds a whole
    # write: sent in slices, the timeout catches a caller that stopped
    # reading, not one that reads slowly.
    for start in range(0, len(data), CALLER_SEND_SLICE):
      part = data[start:start + CALLER_SEND_SLICE]
      self.connection.settimeout(deadline.time_left(CALLER_SEND_TIMEOUT_SECS))
      try:
        self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
        self.wfile.flush()
      except TimeoutError:
        deadline.raise_if_passed()
        raise VaultError(504, "The caller stopped reading the answer.") from None

  def _kept_answer(self, name, response, inflater: Inflater, echoes, record, sock, deadline: BorrowDeadline) -> None:
    """Relay the site's answer whole, keeping the fields ``X-Vault-Keep``
    named in the app's own key (``Vault.keep_owned``).

    The answer is read to its end first (at most ``MAX_KEEP_ANSWER``), since
    the fields can be anywhere in it. When it is a 2xx JSON answer holding
    every field, they are saved, each secret one reads as ``KEPT`` wherever it
    appears, and ``X-Vault-Kept`` names the key. Otherwise nothing is saved
    and the answer passes as any borrow's would; when saving failed,
    ``X-Vault-Keep-Refused`` says why, and the secret fields still never
    reach the caller.
    """
    keep, (app_id, install) = self._keep
    data = b""
    if self._has_body(response):
      try:
        while not response.isclosed():
          sock.settimeout(deadline.time_left(UPSTREAM_TIMEOUT_SECS))
          piece = response.read1(64 * 1024)
          if not piece:
            break
          data += inflater.feed(piece)
          if len(data) > MAX_KEEP_ANSWER:
            raise VaultError(502, f"The answer is over {MAX_KEEP_ANSWER // 1024} KiB, too large to keep fields from.")
        if response.length:
          raise http.client.IncompleteRead(b"", response.length)
        deadline.raise_if_passed()
        data += inflater.finish()
      except VaultError as exc:
        record(exc.reason)
        self._send_json(502, {"error": "upstream", "reason": exc.reason}, denied=True, sent_key=name)
        return
      except (OSError, http.client.HTTPException) as exc:
        reason = (f"The answer took longer than {BORROW_DEADLINE_SECS} seconds" if deadline.passed
                  else f"The answer broke off ({type(exc).__name__})")
        record(reason)
        self._send_json(502, {"error": "upstream", "reason": reason}, denied=True, sent_key=name)
        return
    extra = []
    values = kept_values(data, keep) if 200 <= response.status < 300 else None
    if values is not None:
      secret = [values[part["name"]] for part in keep["parts"] if part["secret"]]
      try:
        kept = self.vault.keep_owned(app_id, install, keep, values)
        extra.append(("X-Vault-Kept", kept["name"]))
      except VaultError as exc:
        extra.append(("X-Vault-Keep-Refused", exc.reason.encode("ascii", "replace").decode("ascii")[:300]))
      data = redact(data, secret_echoes(*secret), KEPT)
    data = redact(data, echoes)
    has_body = self._has_body(response)
    if not self._send_head(name, response, inflater, echoes, has_body, record, extra):
      return
    record(None)
    if not has_body:
      return
    try:
      if data:
        self._send_chunk(data, deadline)
      self.wfile.write(b"0\r\n\r\n")
      self.wfile.flush()
    except (VaultError, OSError):
      pass

  def _stream_answer(self, name, response, inflater: Inflater, echoes, record, sock, deadline: BorrowDeadline) -> None:
    """Relay the site's answer as it arrives, recording how it ended.

    Server events and streamed model output reach the caller as the site sends
    them. The record is written before the answer completes, so a caller that
    has the whole answer can already find it. Once the status is sent a
    failure can no longer become an error answer, so the vault ends the
    connection without the closing chunk and the caller sees an incomplete
    body rather than a complete-looking one: so does an answer that stops
    short of its Content-Length, or outlasts the borrow's deadline.

    The status goes out with its standard reason phrase and the site's
    ``X-Vault-*`` headers are dropped: neither may speak for the vault.
    """
    has_body = self._has_body(response)
    if not self._send_head(name, response, inflater, echoes, has_body, record):
      return
    if not has_body:
      record(None)
      return
    redactor = StreamRedactor(echoes)

    def send(data: bytes) -> None:
      self._send_chunk(data, deadline)

    try:
      # http.client closes the socket itself once a sized answer is complete.
      while not response.isclosed():
        sock.settimeout(deadline.time_left(UPSTREAM_TIMEOUT_SECS))
        piece = response.read1(64 * 1024)
        if not piece:
          break
        send(redactor.feed(inflater.feed(piece)))
      if response.length:
        raise http.client.IncompleteRead(b"", response.length)
      # A site cut off at the deadline reads as an answer that simply ended.
      deadline.raise_if_passed()
      send(redactor.feed(inflater.finish()))
      send(redactor.finish())
    except VaultError as exc:
      record(exc.reason)
      return
    except (OSError, http.client.HTTPException) as exc:
      late = deadline.passed
      record(f"The answer took longer than {BORROW_DEADLINE_SECS} seconds" if late
             else f"The answer broke off ({type(exc).__name__})")
      return
    record(None)
    try:
      self.wfile.write(b"0\r\n\r\n")
      self.wfile.flush()
    except OSError:
      pass

  def _read_body(self) -> bytes | None:
    if self.headers.get("Transfer-Encoding"):
      raise VaultError(411, "Send a Content-Length; chunked bodies are not supported.")
    size = self._content_length()
    if size is None:
      return None
    if size > MAX_REQUEST_BYTES:
      raise VaultError(413, "The request body is too large.")
    return self.rfile.read(size)

  def _open_upstream(self, request: UpstreamRequest, body: bytes | None, deadline: BorrowDeadline):
    """Send the request; return the open connection, its socket and the answer's head."""
    connection = None
    try:
      # Within the deadline, this timeout bounds connecting and the whole TLS
      # handshake (see BorrowDeadline); never give it a flat timeout.
      connection = self.connect(request.host, deadline.time_left(UPSTREAM_TIMEOUT_SECS))
      connection.response_class = FinalAnswer
      connection.connect()
      deadline.watch(connection.sock)
      connection.putrequest(request.method, request.target, skip_host=True, skip_accept_encoding=True)
      for header, header_value in request.headers:
        connection.putheader(header, header_value)
      if body is not None:
        connection.putheader("Content-Length", str(len(body)))
      # From here the key may have left, even if sending fails part way.
      self._key_sent = True
      connection.endheaders(body)
      # Kept for read timeouts: http.client lets go of it once the answer
      # owns the connection.
      sock = connection.sock
      # http.client never follows redirects; a 3xx goes back to the caller
      # without the key ever travelling to the new location.
      response = connection.getresponse()
      # A head cut off at the deadline may parse as a complete one.
      deadline.raise_if_passed()
      return connection, sock, response
    except VaultError:
      if connection is not None:
        connection.close()
      raise
    except (OSError, http.client.HTTPException) as exc:
      if connection is not None:
        connection.close()
      deadline.raise_if_passed()
      raise VaultError(502, f"{request.host} could not be reached ({type(exc).__name__})")
    except ValueError:
      # Text HTTP can't carry (a non-ASCII query, a header value outside
      # Latin-1) is refused by http.client before anything is sent.
      if connection is not None:
        connection.close()
      raise VaultError(400, "The request has characters HTTP can't carry; percent-encode them.")

  do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _handle


class VaultServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
  daemon_threads = True

  def __init__(self, *args, **kwargs) -> None:
    super().__init__(*args, **kwargs)
    self.borrows = BorrowSlots(MAX_CONCURRENT_BORROWS, MAX_BORROWS_PER_CALLER)
    self.tokens = TokenCache()


def hold_single_instance_lock(data_dir: Path) -> int:
  """Hold the folder's lock for this process's lifetime, or exit.

  Two vaults on one folder would each load their own copy of the store and
  unlink each other's socket. A vault outliving a restarted server exits
  within seconds; until then the new one exits and is restarted by the
  supervisor's backoff, so it loads the store only after the last write.
  """
  data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
  fd = os.open(data_dir / "vault.lock", os.O_RDWR | os.O_CREAT, 0o600)
  try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except BlockingIOError:
    os.close(fd)
    raise SystemExit("key vault: another vault is running on this folder")
  return fd


def serve(data_dir: Path, parent_pid: int | None) -> None:
  hold_single_instance_lock(data_dir)
  vault = Vault(data_dir)
  handler = type("BoundVaultHandler", (VaultHandler,), {"vault": vault})
  socket_path = data_dir / SOCKET_NAME
  for stale in (socket_path, data_dir / "admin.sock"):
    try:
      stale.unlink()
    except FileNotFoundError:
      pass
  previous = os.umask(0o177)
  try:
    server = VaultServer(str(socket_path), handler)
  finally:
    os.umask(previous)
  os.chmod(socket_path, 0o600)
  bound = os.stat(socket_path)

  stop = threading.Event()

  def shutdown(*_args) -> None:
    stop.set()

  signal.signal(signal.SIGTERM, shutdown)
  signal.signal(signal.SIGINT, shutdown)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  print(f"key vault ready on {socket_path}", flush=True)
  # A vault orphaned by a crashed server would hold the socket forever.
  while not stop.wait(2):
    if parent_pid and os.getppid() != parent_pid:
      break
    vault.drop_expired_unlocks()
  server.shutdown()
  remove_own_socket(socket_path, bound)


def remove_own_socket(path: Path, bound: os.stat_result) -> None:
  """Remove ``path`` only while it is still the socket this vault bound.

  Whatever replaced it since (a restore, an owner's tool) is not this
  vault's to remove.
  """
  try:
    current = os.lstat(path)
  except FileNotFoundError:
    return
  if (current.st_dev, current.st_ino) == (bound.st_dev, bound.st_ino):
    path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> None:
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("--data", required=True, type=Path)
  parser.add_argument("--parent", type=int, default=None)
  args = parser.parse_args(argv)
  serve(args.data, args.parent)


if __name__ == "__main__":
  sys.exit(main())
