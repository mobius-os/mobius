"""Keeping an answer's fields in a key (``X-Vault-Keep``).

An app that creates an OAuth client through an API (Slack's
``apps.manifest.create``) borrows a key for that call and asks the vault to
keep the client it answers with: the vault saves the named fields as the
app's own key and the secret ones never reach the app. The owner then
approves how that key is sent and where, on one card, and signing in fills
its refresh token as for any sign-in key.

A local stand-in plays the site behind the vault socket.
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import shutil
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest


VAULT_PATH = Path(__file__).parents[1] / "vault" / "keyvault.py"
SPEC = importlib.util.spec_from_file_location("mobius_key_vault_keep", VAULT_PATH)
kv = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = kv
SPEC.loader.exec_module(kv)

INSTALL = "a" * 32
APP = f"app:12:{INSTALL}"
OTHER_APP = f"app:13:{'b' * 32}"
CONFIG_TOKEN = "xoxe.xoxp-1-fake-config-token"
CLIENT_ID = "1111.2222"
CLIENT_SECRET = "f00dfeedcafe0123456789abcdef0000"
SIGNING_SECRET = "5ign1ng5ecret0123456789abcdef00"
REFRESH = "xoxe-1-fake-refresh"
CREATE = {"host": "slack.com", "methods": ["POST"], "paths": ["/api/apps.manifest.create"]}
KEEP = {"name": "slack-bot-signin", "parts": [
  {"name": "client_id", "field": "credentials.client_id", "label": "Client ID", "secret": False},
  {"name": "client_secret", "field": "credentials.client_secret", "label": "Client secret"},
]}
RECIPE = {
  "type": "oauth2_refresh", "client_id": "client_id", "client_secret": "client_secret",
  "refresh_token": "refresh_token", "token_endpoint": "https://slack.com/api/oauth.v2.access",
  "client_auth": "post",
}
API = {"host": "slack.com", "methods": ["GET", "POST"], "paths": ["/api/*"]}
REDIRECT = "https://mobius.example.com/api/keys/oauth2/return"


class _Slack(BaseHTTPRequestHandler):
  """apps.manifest.create, oauth.v2.access and an echoing API method."""

  answer: dict | None = None
  status = 200
  token_requests: list = []

  def log_message(self, *args):
    pass

  def _json(self, status, payload):
    data = json.dumps(payload).encode()
    self.send_response(status)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    self.wfile.write(data)

  def do_POST(self):
    cls = type(self)
    size = int(self.headers.get("Content-Length") or 0)
    body = self.rfile.read(size).decode() if size else ""
    if self.path == "/api/apps.manifest.create":
      return self._json(cls.status, cls.answer if cls.answer is not None else {
        "ok": True, "app_id": "A0123",
        "credentials": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                        "signing_secret": SIGNING_SECRET, "verification_token": "vtok"},
        # A site that also repeats the secret elsewhere.
        "echo": f"made with {CLIENT_SECRET}",
        "headers": dict(self.headers),
      })
    if self.path == "/api/oauth.v2.access":
      form = dict(urllib.parse.parse_qsl(body))
      cls.token_requests.append(form)
      return self._json(200, {"ok": True, "access_token": "xoxe.xoxb-1-fake-access",
                              "refresh_token": REFRESH, "expires_in": 43200, "token_type": "bot"})
    self._json(200, {"path": self.path, "headers": dict(self.headers)})

  do_GET = do_POST


@pytest.fixture(autouse=True)
def slack():
  _Slack.answer, _Slack.status, _Slack.token_requests = None, 200, []
  upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Slack)
  threading.Thread(target=upstream.serve_forever, daemon=True).start()
  yield upstream
  upstream.shutdown()


@pytest.fixture
def vault(tmp_path):
  vault = kv.Vault(tmp_path / "vault")
  vault.put_key("slack-config-token", {
    "value": CONFIG_TOKEN, "inject": dict(kv.DEFAULT_INJECT),
    "grants": {"apps": [{"id": 12, "install": INSTALL, "sites": [CREATE]},
                        {"id": 13, "install": "b" * 32, "sites": [CREATE]}],
               "agents": True, "sites": [CREATE]},
  })
  return vault


@pytest.fixture
def vc(vault, slack):
  def connect(host, timeout):
    return http.client.HTTPConnection("127.0.0.1", slack.server_address[1], timeout=timeout)
  folder = Path(tempfile.mkdtemp(prefix="kvk-"))
  server = kv.VaultServer(str(folder / kv.SOCKET_NAME),
                          type("KeepVault", (kv.VaultHandler,), {"vault": vault, "connect": staticmethod(connect)}))
  threading.Thread(target=server.serve_forever, daemon=True).start()
  try:
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(folder / kv.SOCKET_NAME)),
                      base_url="http://vault", timeout=30) as session:
      yield session
  finally:
    server.shutdown()
    server.server_close()
    shutil.rmtree(folder, ignore_errors=True)


def _create(vc, caller=APP, keep=KEEP):
  headers = {"X-Vault-Caller": caller}
  if keep is not None:
    headers["X-Vault-Keep"] = keep if isinstance(keep, str) else json.dumps(keep)
  return vc.post("/use/slack-config-token/slack.com/api/apps.manifest.create",
                 headers=headers, content=b"manifest={}")


def _parts(vault, name):
  record = vault._records[name]
  return {part["name"]: vault._open_part(name, part) for part in record["parts"]}


# -- what is asked -------------------------------------------------------------------

@pytest.mark.parametrize("keep, message", [
  ("not json", "as JSON"),
  ({"parts": KEEP["parts"]}, "Name the key"),
  ({"name": "x", "parts": []}, "between one and"),
  ({"name": "x", "parts": [{"name": "id", "field": "a.b", "secret": False}]}, "at least one secret"),
  ({"name": "x", "parts": [{"name": "s", "field": "a..b"}]}, "names the answer's field"),
  ({"name": "x", "parts": [{"name": "s", "field": "a.b"}, {"name": "s", "field": "c"}]}, "same name"),
])
def test_what_to_keep_is_refused_unless_it_names_a_key_and_fields(keep, message):
  with pytest.raises(kv.VaultError, match=message):
    kv.validate_keep(keep if isinstance(keep, str) else json.dumps(keep))


def test_only_an_app_keeps_fields_and_nothing_is_sent_when_it_may_not(vault, vc):
  answer = _create(vc, caller="agent:c1")
  assert answer.status_code == 400 and "Only an app" in answer.json()["reason"]
  assert answer.headers.get("x-vault-key") is None


# -- keeping -------------------------------------------------------------------------

def test_the_named_fields_become_the_apps_own_key_and_the_secret_never_reaches_it(vault, vc):
  answer = _create(vc)
  assert answer.status_code == 200, answer.text
  assert answer.headers["x-vault-kept"] == "app12-slack-bot-signin"
  body = answer.json()
  # The plain client id stays readable; the secret reads as kept wherever it appears.
  assert body["credentials"]["client_id"] == CLIENT_ID
  assert body["credentials"]["client_secret"] == "[kept in key vault]"
  assert body["echo"] == "made with [kept in key vault]"
  assert CLIENT_SECRET not in answer.text
  # Fields not asked for pass as any borrow's answer would, and the
  # borrowed key itself is still redacted.
  assert body["credentials"]["signing_secret"] == SIGNING_SECRET
  assert CONFIG_TOKEN not in answer.text
  # The site never saw what to keep.
  assert not any(h.lower() == "x-vault-keep" for h in body["headers"])
  record = vault._records["app12-slack-bot-signin"]
  assert _parts(vault, "app12-slack-bot-signin") == {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
  assert [(p["name"], p["secret"]) for p in record["parts"]] == [("client_id", False), ("client_secret", True)]
  assert record["origin"] == {"app": 12, "install": INSTALL, "name": "slack-bot-signin"}
  # Sent nowhere until the owner approves a request for it.
  assert record["grants"] == {"apps": [{"id": 12, "install": INSTALL, "sites": [], "paused": False}],
                              "agents": True, "sites": []}
  assert kv.sent_nowhere(record["grants"])


def test_an_answer_without_every_field_keeps_nothing_and_passes_unchanged(vault, vc):
  _Slack.answer = {"ok": False, "error": "invalid_manifest"}
  answer = _create(vc)
  assert answer.status_code == 200
  assert answer.json() == {"ok": False, "error": "invalid_manifest"}
  assert "x-vault-kept" not in answer.headers
  assert not [name for name in vault._records if name.startswith("app12-")]


def test_a_refused_answer_keeps_nothing(vault, vc):
  _Slack.status = 500
  answer = _create(vc)
  assert answer.status_code == 500
  assert "x-vault-kept" not in answer.headers
  assert not [name for name in vault._records if name.startswith("app12-")]


def test_keeping_again_replaces_the_client_and_signs_the_key_out(vault, vc):
  _create(vc)
  name = "app12-slack-bot-signin"
  vault.put_key(name, {"parts": [{"name": "refresh_token", "value": REFRESH, "label": "Sign-in"}],
                       "origin": vault._records[name]["origin"]}, actor=APP)
  _Slack.answer = {"ok": True, "credentials": {"client_id": "3333.4444", "client_secret": "n" * 32}}
  answer = _create(vc)
  assert answer.headers["x-vault-kept"] == name
  assert _parts(vault, name) == {"client_id": "3333.4444", "client_secret": "n" * 32}
  assert [n for n in vault._records if n.startswith("app12-")] == [name]


def test_another_app_keeps_its_own_key_never_the_first_apps(vault, vc):
  _create(vc)
  answer = _create(vc, caller=OTHER_APP)
  assert answer.headers["x-vault-kept"] == "app13-slack-bot-signin"
  assert vault._records["app12-slack-bot-signin"]["origin"]["app"] == 12


def test_a_key_that_cannot_be_kept_says_why_and_still_hides_the_secret(vault, vc, monkeypatch):
  monkeypatch.setattr(kv, "MAX_OWNED_PER_APP", 0)
  answer = _create(vc)
  assert answer.status_code == 200
  assert "at most 0 secrets" in answer.headers["x-vault-keep-refused"]
  assert "x-vault-kept" not in answer.headers
  assert CLIENT_SECRET not in answer.text


# -- then approved and signed in -----------------------------------------------------

def test_one_approved_request_sets_the_sign_in_and_its_sites_then_signing_in_works(vault, vc):
  _create(vc)
  name = "app12-slack-bot-signin"
  asked = vault.request_access(12, INSTALL, {"key": name, "reason": "Talk to Slack", "sites": [API],
                                             "inject": RECIPE, "app_name": "Slack Bridge"})
  assert asked["status"] == "granted" and asked["sites_request"] == "pending"
  [request] = vault.list_requests()
  # The card shows the new recipe (its token endpoint) for the owner to approve.
  assert request["sets_inject"] is True and request["inject"] == RECIPE
  vault.approve_request(request["id"], {"ticket": request["ticket"], "sites": [API], "inject": RECIPE})
  record = vault._records[name]
  assert record["inject"] == RECIPE
  assert vault.sign_in_status(name, ("app", f"12:{INSTALL}"))["client_id"] == CLIENT_ID
  done = vc.post(f"/keys/{name}/oauth2/exchange", headers={"X-Vault-Caller": APP},
                 json={"code": "slack-code", "redirect_uri": REDIRECT})
  assert done.status_code == 200, done.text
  assert done.json()["signed_in"] is True
  assert _Slack.token_requests[0]["client_secret"] == CLIENT_SECRET
  used = vc.get(f"/use/{name}/slack.com/api/auth.test", headers={"X-Vault-Caller": APP})
  assert used.status_code == 200, used.text
  assert used.json()["headers"]["Authorization"] == "Bearer [redacted by key vault]"


# -- Slack's refusals ----------------------------------------------------------------

def test_a_token_endpoint_refusing_with_ok_false_says_its_code():
  assert kv._ok_false_error(b'{"ok": false, "error": "invalid_code"}') == "invalid_code"
  assert kv._ok_false_error(b'{"ok": false, "error": "Has Spaces"}') == "unknown"
  assert kv._ok_false_error(b'{"ok": false, "error": "sekrit_value"}', "sekrit_value") == "unknown"
  assert kv._ok_false_error(b'{"ok": true, "access_token": "x"}') is None
  assert kv._ok_false_error(b'{"access_token": "x"}') is None


def test_a_sign_in_slack_refuses_names_slacks_code_not_a_missing_refresh_token(vault, vc, monkeypatch):
  _create(vc)
  name = "app12-slack-bot-signin"
  vault.request_access(12, INSTALL, {"key": name, "reason": "r", "sites": [API], "inject": RECIPE})
  [request] = vault.list_requests()
  vault.approve_request(request["id"], {"ticket": request["ticket"], "sites": [API], "inject": RECIPE})

  def refuse(self):
    size = int(self.headers.get("Content-Length") or 0)
    self.rfile.read(size)
    self._json(200, {"ok": False, "error": "invalid_code"})
  monkeypatch.setattr(_Slack, "do_POST", refuse)
  done = vc.post(f"/keys/{name}/oauth2/exchange", headers={"X-Vault-Caller": APP},
                 json={"code": "stale", "redirect_uri": REDIRECT})
  assert done.status_code == 502
  assert "refused the token (invalid_code)" in done.json()["error"]
