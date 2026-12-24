"""The Agent Gateway: the only way a confined app agent reaches its AI model.

A confined agent (``agent_roles``) is pointed at Möbius instead of at its
provider and presents its agent key. For each request the gateway:

1. allows only the model endpoints of the run's provider;
2. removes every *provider-run* tool the app did not declare, wherever the
   request carries it (Codex nests tools inside ``input``), and server-side
   execution fields such as hosted MCP servers. Tools the agent runs itself
   are left alone: they run in the room, which limits them. Content the
   provider would fetch from a web address is refused;
3. adds the owner's real login to the outgoing request only, and streams the
   reply back with a fixed short list of headers.

The login is never placed in a body, logged, or returned. The gateway is plain
code and does not interpret prompts.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

from app.agent_roles import AgentKey, provider_web
from app.net_utils import validate_url_safe

# The wire format each room provider speaks, and the endpoints it may use.
WIRE = {"claude": "anthropic", "codex": "responses", "mobius": "responses"}
ENDPOINTS = {
  "anthropic": frozenset({"v1/messages", "v1/messages/count_tokens"}),
  "responses": frozenset({"v1/responses", "v1/alpha/search"}),
}
WEB_ENDPOINTS = frozenset({"v1/alpha/search"})
_DROP_REQUEST_HEADERS = frozenset(
  {
    "host",
    "authorization",
    "x-api-key",
    "content-length",
    "connection",
    "accept-encoding",
    "cookie",
    "transfer-encoding",
    "chatgpt-account-id",
  }
)
REPLY_HEADERS = frozenset({"content-type", "request-id", "x-request-id", "retry-after"})
# Tool types the provider runs itself and that ``web`` unlocks. Search only:
# pages open through Möbius (``open_page``), where each one is recorded.
_PROVIDER_WEB = ("web_search",)
# Tool types the agent runs itself, inside the room. Anything else is dropped.
_AGENT_RUN = frozenset(
  {"", "custom", "function", "namespace", "local_shell", "apply_patch", "shell"}
)
_AGENT_RUN_PREFIXES = ("bash_", "text_editor_", "memory_", "computer_")
# Request fields that make the provider run something; never forwarded.
_SERVER_FIELDS = ("mcp_servers", "container")


class GatewayError(Exception):
  def __init__(self, status: int, message: str):
    super().__init__(message)
    self.status, self.message = status, message


# The providers whose sign-in can end, by the name people know.
_SIGN_INS = {"claude": "Claude", "codex": "Codex"}
# For a member whose chat runs on the owner's sign-in: they have no Settings here.
OWNER_AI_NOT_CONNECTED = (
  "The project owner's AI is not connected right now, so this chat cannot "
  "answer. Ask them to reconnect it in their Möbius, then send your message again."
)


def _login_ended(provider: str, *, relayed: bool) -> str:
  name = _SIGN_INS[provider]
  whose = f"Your {name} sign-in on your own Möbius" if relayed else f"The {name} sign-in on the Möbius this chat runs on"
  return f"{whose} has ended. Reconnect it in Settings there, then send your message again."


class LoginEnded(GatewayError):
  """The sign-in a request would use is missing or no longer works.

  A 403, which a provider's CLI reports at once: it retries a 5xx, and Claude
  Code a 401, for minutes before it says anything. ``relayed`` is what the
  guest whose Möbius this is reads in their chat on the host; ``told_in_chat``
  words it for a guest who uses this Möbius's sign-in."""

  def __init__(self, provider: str):
    super().__init__(403, _login_ended(provider, relayed=False))
    self.relayed = _login_ended(provider, relayed=True)


@dataclass(frozen=True)
class Upstream:
  url: str
  headers: dict[str, str]
  # Set for a peer's address (a guest's relay): ``url`` then names the IP
  # ``validate_url_safe`` checked, and the request keeps the original Host and
  # TLS server name (``federation_transport.pin_request``).
  host_header: str | None = None
  sni_hostname: str | None = None

  @property
  def pinned(self) -> bool:
    return self.sni_hostname is not None


def endpoint_for(provider: str, path: str) -> str:
  """The checked endpoint for this provider, or a refusal."""
  path = path.strip("/")
  wire = WIRE.get(provider)
  if wire is None or path not in ENDPOINTS[wire]:
    raise GatewayError(
      404, "Only this run's model requests are available through the gateway."
    )
  return path


def endpoint(key: AgentKey, path: str) -> str:
  """The checked endpoint for this run's provider, or a refusal."""
  path = endpoint_for(key.provider, path)
  if path in WEB_ENDPOINTS and not provider_web(key.tools):
    raise GatewayError(403, "Web access is not one of this app's agent tools.")
  return path


def _keep(tool: dict, web: bool) -> bool:
  kind = str(tool.get("type") or "")
  if kind.startswith(_PROVIDER_WEB):
    return web
  environment = tool.get("environment")
  local = isinstance(environment, dict) and environment.get("type") == "local"
  if "container" in tool or (environment is not None and not local):
    # The provider would run it in its own container, outside the room.
    return False
  if kind == "shell":
    # OpenAI's shell tool is hosted unless it names a local environment.
    return local
  return kind in _AGENT_RUN or kind.startswith(_AGENT_RUN_PREFIXES)


# tool_choice types that choose a mode or a named tool, not a hosted tool.
_CHOICE_MODES = frozenset(
  {
    "auto",
    "any",
    "none",
    "required",
    "tool",
    "function",
    "custom",
    "allowed_tools",
  }
)


def _refuse_forced_removed_tool(choice: Any, tools: list[dict]) -> None:
  """A request that exists only to run a removed tool fails honestly instead
  of letting the model invent the tool's result."""
  if not isinstance(choice, dict):
    return
  name, kind = choice.get("name"), str(choice.get("type") or "")
  if name and name not in {tool.get("name") for tool in tools}:
    raise GatewayError(403, f"{name} is not one of this app's agent tools.")
  if (
    not name
    and kind
    and kind not in _CHOICE_MODES
    and kind not in {str(tool.get("type") or "") for tool in tools}
  ):
    raise GatewayError(403, f"{kind} is not one of this app's agent tools.")


def _filter_tools(tools: Any, web: bool, removed: list[str]) -> Any:
  if not isinstance(tools, list):
    return tools
  kept = []
  for tool in tools:
    if not isinstance(tool, dict):
      continue
    if not _keep(tool, web):
      removed.append(str(tool.get("type") or tool.get("name") or "?"))
      continue
    if isinstance(tool.get("tools"), list):  # a namespace of tools
      tool = {**tool, "tools": _filter_tools(tool["tools"], web, removed)}
    kept.append(tool)
  return kept


def _fetched_url(block: dict) -> Any:
  """The web address a content block asks the provider to fetch, if any."""
  kind = block.get("type")
  if not isinstance(kind, str):  # e.g. a tool schema property named "type"
    return None
  if kind in ("image", "document"):  # Anthropic
    source = block.get("source")
    return (
      source.get("url")
      if isinstance(source, dict) and source.get("type") == "url"
      else None
    )
  url = block.get({"input_image": "image_url", "input_file": "file_url"}.get(kind, ""))
  url = url.get("url") if isinstance(url, dict) else url
  return None if isinstance(url, str) and url.startswith("data:") else url


def _refuse_provider_fetches(body: dict) -> None:
  """Content the provider would fetch itself would carry app data to any
  address, outside the room. Inline content is kept; pages are opened through
  Möbius (``open_page``), where each one is recorded."""
  stack: list[Any] = [body]
  while stack:
    value = stack.pop()
    if isinstance(value, dict):
      if _fetched_url(value):
        raise GatewayError(
          403,
          "Content from a web address must be inline; the provider does not fetch it.",
        )
      stack.extend(value.values())
    elif isinstance(value, list):
      stack.extend(value)


def prepare_body(key: AgentKey, raw: bytes) -> tuple[bytes, list[str]]:
  """The request body with undeclared provider-run tools removed."""
  return filter_body(raw, web=provider_web(key.tools))


def filter_body(raw: bytes, *, web: bool) -> tuple[bytes, list[str]]:
  """The request body with every provider-run tool removed but web search
  when ``web``, and refused when it asks the provider to fetch content."""
  try:
    body = json.loads(raw or b"{}")
  except ValueError as exc:
    raise GatewayError(400, "The request body is not JSON.") from exc
  if not isinstance(body, dict):
    raise GatewayError(400, "The request body must be a JSON object.")
  _refuse_provider_fetches(body)
  removed = [field for field in _SERVER_FIELDS if body.pop(field, None) is not None]
  if "tools" in body:
    if not isinstance(body["tools"], list):
      raise GatewayError(400, "The request's tools must be a list.")
    body["tools"] = _filter_tools(body["tools"], web, removed)
    _refuse_forced_removed_tool(body.get("tool_choice"), body["tools"])
    if not body["tools"]:
      body.pop("tools")
      body.pop("tool_choice", None)
  for item in body.get("input") if isinstance(body.get("input"), list) else ():
    for field in ("tools", "additional_tools"):
      if isinstance(item, dict) and isinstance(item.get(field), list):
        item[field] = _filter_tools(item[field], web, removed)
  return json.dumps(body).encode(), removed


def _forwarded(incoming: dict[str, str]) -> dict[str, str]:
  return {k: v for k, v in incoming.items() if k.lower() not in _DROP_REQUEST_HEADERS}


def _jwt_expired(token: str) -> bool:
  try:
    part = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    return float(claims.get("exp", 0)) < time.time() + 30
  except (IndexError, ValueError):
    return False


async def provider_upstream(
  provider: str, path: str, query: str, headers: dict[str, str], *, data_dir: str
) -> Upstream:
  """Where a model request for this provider goes, with the owner's login
  added. The login is never placed in a body, logged, or returned."""
  out = _forwarded(headers)
  suffix = f"?{query}" if query else ""
  if provider == "claude":
    from app.providers import claude_access_token, get_provider

    try:
      token = await claude_access_token(data_dir)
    except Exception as exc:  # noqa: BLE001 - reported to the agent as a clean error
      refused = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (400, 401, 403)
      if refused or get_provider("claude").check_auth(data_dir):
        raise LoginEnded("claude") from exc
      # Only the refresh failed: the CLI's own retries may get through.
      raise GatewayError(503, "Claude's sign-in could not be refreshed just now.") from exc
    out["Authorization"] = f"Bearer {token}"
    beta = out.get("anthropic-beta", "")
    if "oauth-2025-04-20" not in beta:
      out["anthropic-beta"] = ",".join(x for x in (beta, "oauth-2025-04-20") if x)
    return Upstream(f"https://api.anthropic.com/{path}{suffix}", out)
  if provider == "mobius":
    from app.providers import get_provider

    # The local broker obtains its own one-use capabilities; the client key is
    # a protocol marker (providers.MobiusProvider.build_env).
    out["Authorization"] = "Bearer local-broker"
    base = get_provider("mobius").declaration["base_url"].rstrip("/")
    return Upstream(f"{base}/{path.removeprefix('v1/')}{suffix}", out)
  try:
    auth = json.loads((Path(data_dir) / "cli-auth" / "codex" / "auth.json").read_text())
  except (OSError, ValueError) as exc:
    raise LoginEnded("codex") from exc
  tokens = auth.get("tokens") if isinstance(auth, dict) else None
  if isinstance(tokens, dict) and tokens.get("access_token"):
    if _jwt_expired(tokens["access_token"]):
      raise LoginEnded("codex")
    out["Authorization"] = f"Bearer {tokens['access_token']}"
    if tokens.get("account_id"):
      out["chatgpt-account-id"] = tokens["account_id"]
    return Upstream(
      f"https://chatgpt.com/backend-api/codex/{path.removeprefix('v1/')}{suffix}",
      out,
    )
  if isinstance(auth, dict) and auth.get("OPENAI_API_KEY"):
    if path in WEB_ENDPOINTS:
      raise GatewayError(403, "Web search is not available while Codex is connected with an API key.")
    out["Authorization"] = f"Bearer {auth['OPENAI_API_KEY']}"
    return Upstream(f"https://api.openai.com/{path}{suffix}", out)
  raise LoginEnded("codex")


def login_refused(provider: str, status: int) -> LoginEnded | None:
  """The provider itself refused the sign-in added to a request."""
  return LoginEnded(provider) if status == 401 and provider in _SIGN_INS else None


async def told_in_chat(key: AgentKey, ended: LoginEnded) -> GatewayError:
  """``ended`` as this chat's reader can act on it. A guest's chat that uses
  this Möbius's sign-in belongs to one who joined by link (any other relays)."""
  def guests_chat() -> bool:
    from app.database import SessionLocal
    from app import project_guest_chats

    with SessionLocal() as db:
      return project_guest_chats.member_of(db, key.chat) is not None

  if key.chat and await asyncio.to_thread(guests_chat):
    return GatewayError(ended.status, OWNER_AI_NOT_CONNECTED)
  return ended


# One relay ticket per run, asked of the guest's Möbius once and reused for
# every model request of that run.
_relay_tickets: dict[str, str] = {}
_relay_tickets_lock = asyncio.Lock()


def _relay_member(chat: str):
  """The relay address and secret of the guest whose chat this is, or None
  when the host's subscription carries the run (not a guest's chat, or a
  guest who joined by link). Refuses a guest who must pay with their own
  subscription but has no relay, rather than adding the owner's login."""
  if not chat:
    return None
  from app.database import SessionLocal
  from app import agent_relay, project_guest_chats

  with SessionLocal() as db:
    member = project_guest_chats.member_of(db, chat)
    if member is None:
      return None
    try:
      return agent_relay.guest_relay(member)
    except agent_relay.RelayNotConnected as exc:
      raise GatewayError(403, str(exc)) from exc


RELAY_UNREACHABLE = "The guest's Möbius is unreachable."
RELAY_BUSY = (
  "Too many of your runs started here recently, so your own Möbius is "
  "pausing new ones. Try again shortly."
)
RELAY_IDLE = (
  "Your own Möbius did not let this run use your AI login. It allows that "
  "only within 12 hours of your last message in this chat: send a message "
  "here to continue."
)
RELAY_REFUSED = (
  "Your own Möbius did not let this run use your AI login: it no longer "
  "has current access to this project."
)


def plain_refusal(text: str) -> str | None:
  """The sentence of this module that a provider CLI's error text carries, for
  the chat to show without the CLI's codes and addresses around it."""
  sentences = [RELAY_IDLE, RELAY_REFUSED, OWNER_AI_NOT_CONNECTED, *(
    _login_ended(provider, relayed=relayed) for provider in _SIGN_INS for relayed in (True, False)
  )]
  return next((sentence for sentence in sentences if sentence in text), None)


def _refused_as_idle(response: httpx.Response) -> bool:
  from app.agent_relay import OWNER_INACTIVE

  try:
    detail = response.json().get("detail")
  except (ValueError, AttributeError):
    return False
  return isinstance(detail, dict) and detail.get("code") == OWNER_INACTIVE


async def _relay_ticket(url: str, secret: str, run: str, provider: str, chat: str) -> str | None:
  """This run's ticket on the guest's Möbius, asked for once per run of the
  guest's ``chat``. Passes the guest's limit on how fast runs start through
  as a 429 of its own, and its refusal as a 403: one the guest lifts by
  sending in the chat (``RELAY_IDLE``) when the guest's Möbius says so, any
  other (an unknown or ended grant, or an older guest) as no access."""
  cache_key = f"{url}|{run}"
  async with _relay_tickets_lock:
    cached = _relay_tickets.get(cache_key)
  if cached:
    return cached
  from app.federation_transport import FederationTransportError, federation_request

  try:
    response = await federation_request(
      "POST", f"{url}/api/agent-relay/ticket",
      json={"run": run, "provider": provider, "chat": chat},
      headers={"X-Mobius-Relay": secret}, timeout_seconds=15.0,
    )
  except (FederationTransportError, ValueError, httpx.HTTPError, HTTPException):
    return None
  if response.status_code == 429:
    raise GatewayError(429, RELAY_BUSY)
  if response.status_code == 403:
    raise GatewayError(403, RELAY_IDLE if _refused_as_idle(response) else RELAY_REFUSED)
  if response.status_code != 200:
    return None
  try:
    ticket = response.json().get("ticket")
  except ValueError:
    return None
  if not isinstance(ticket, str) or not ticket:
    return None
  async with _relay_tickets_lock:
    if len(_relay_tickets) > 2000:
      _relay_tickets.clear()
    _relay_tickets[cache_key] = ticket
  return ticket


async def _guest_relay(
  key: AgentKey, path: str, query: str, headers: dict[str, str]
) -> Upstream | None:
  """The guest's own Möbius as this run's relay, or None when the host's
  subscription carries the run."""
  member = await asyncio.to_thread(_relay_member, key.chat)
  if member is None:
    return None
  url, secret = member
  ticket = await _relay_ticket(url, secret, key.run or key.chat, key.provider, key.chat)
  if ticket is None:
    raise GatewayError(
      503, "The guest's Möbius could not start this run's relay."
    )
  suffix = f"?{query}" if query else ""
  # The address was checked when the guest registered it, but its name could
  # point anywhere since: check it again and connect to the address checked,
  # as every other call to a peer does. A refusal says no more than an
  # unreachable relay, so it cannot be used to probe internal addresses.
  try:
    pinned_url, host_header, sni_host = await asyncio.to_thread(
      validate_url_safe, f"{url}/api/agent-relay/{ticket}/{path}{suffix}"
    )
  except HTTPException as exc:
    raise GatewayError(502, RELAY_UNREACHABLE) from exc
  return Upstream(
    pinned_url, _forwarded(headers), host_header=host_header, sni_hostname=sni_host,
  )


async def summary_relay(chat_id: str, provider: str) -> str | None:
  """Where a summary of this chat reaches the model (``compaction``) when its
  author pays with their own subscription: a base URL on their Möbius that
  takes the provider's own paths and adds their login. None when this
  Möbius's own login carries the chat."""
  member = await asyncio.to_thread(_relay_member, chat_id)
  if member is None:
    return None
  url, secret = member
  # The summary's provider CLI connects to this address itself, so it cannot
  # be pinned the way ``_guest_relay`` pins a run's requests. Check where the
  # name points now, as a run does, so a relay name moved onto an internal
  # address is refused here too, saying no more than an unreachable relay.
  try:
    await asyncio.to_thread(validate_url_safe, url)
  except HTTPException as exc:
    raise GatewayError(502, RELAY_UNREACHABLE) from exc
  ticket = await _relay_ticket(url, secret, f"summary:{uuid.uuid4()}", provider, chat_id)
  if ticket is None:
    raise GatewayError(503, "The guest's Möbius could not start this summary's relay.")
  return f"{url}/api/agent-relay/{ticket}"


async def upstream(
  key: AgentKey, path: str, query: str, headers: dict[str, str], *, data_dir: str
) -> Upstream:
  """Where this run's request goes: the guest's own Möbius when the run is a
  guest's, else the provider with the owner's login added."""
  relay = await _guest_relay(key, path, query, headers)
  if relay is not None:
    return relay
  return await provider_upstream(key.provider, path, query, headers, data_dir=data_dir)
