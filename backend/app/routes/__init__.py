"""Route registry — crash-tolerant import scaffold.

`main.py` does a single `from app.routes import (...)` for its router names.
A `SyntaxError` (or any other ImportError) in any one of those unprotected route
modules would otherwise kill uvicorn at boot.

The defense lives here, in the one place that decides what gets
exposed. Each router is loaded through `_load(name)`: on success we return the
requested router; on failure we record it and return an empty `APIRouter` so
`main.py` can finish importing. The entrypoint then calls
`require_all_routers_loaded()` and selects the baked platform floor if anything
failed. The empty fallback is deliberate: if source changes in the tiny window
between probe and serve, one broken module must not install a global catch-all
that shadows `/api/health` and every healthy router.

Keep this registry deliberately small. If the editable copy itself breaks, the
root-owned entrypoint's import probe selects the baked platform fallback.
"""

import logging

from fastapi import APIRouter

log = logging.getLogger(__name__)
_ROUTER_IMPORT_FAILURES: set[str] = set()


def _load(name: str, attr: str = "router") -> APIRouter:
  """Return one router attribute, recording and isolating import failures."""
  key = name if attr == "router" else f"{name}.{attr}"
  try:
    mod = __import__(f"app.routes.{name}", fromlist=[attr])
    return getattr(mod, attr)
  except Exception as exc:
    log.error(
      "Failed to import app.routes.%s: %s",
      key, exc, exc_info=True,
    )
    _ROUTER_IMPORT_FAILURES.add(key)
    return APIRouter()


def router_import_failures() -> tuple[str, ...]:
  """Stable public boot verdict shared by the entrypoint and diagnostics."""
  return tuple(sorted(_ROUTER_IMPORT_FAILURES))


def require_all_routers_loaded() -> None:
  """Fail the boot probe when `_load` had to isolate any broken router."""
  failures = router_import_failures()
  if failures:
    raise RuntimeError(f"Router imports failed: {', '.join(failures)}")


admin_router = _load("admin")
agent_coordination_router = _load("agent_coordination")
apps_router = _load("apps")
app_services_router = _load("app_services")
app_consent_router = _load("app_consent")
app_devices_router = _load("app_devices")
app_tools_router = _load("app_tools")
agent_gateway_router = _load("agent_gateway")
app_agent_router = _load("agent_gateway", "app_agent_router")
agent_relay_router = _load("agent_relay")
auth_router = _load("auth")
chat_router = _load("chat")
chat_continuity_router = _load("chat_continuity")
chat_embed_router = _load("chat_embed")
chat_shares_router = _load("chat_shares")
chat_public_router = _load("chat_public")
chat_invites_router = _load("chat_invites")
chats_router = _load("chats")
app_chat_router = _load("chats", "app_chat_router")
chats_stream_router = _load("chats_stream")
secure_inputs_router = _load("secure_inputs")
model_relay_router = _load("model_relay")
chat_logs_router = _load("chat_logs")
connectors_router = _load("connectors")
connectors_public_router = _load("connectors", "public_router")
google_connection_router = _load("google_connection")
google_email_style_router = _load("google_email_style")
connector_confirmations_router = _load("connector_confirmations")
proxy_router = _load("proxy")
public_apps_router = _load("public_apps")
public_storage_router = _load("public_storage")
live_rooms_router = _load("live_rooms")
local_services_router = _load("local_services")
location_router = _load("location")
notify_router = _load("notify")
screen_control_router = _load("screen_control")
shared_folders_router = _load("shared_folders")
settings_router = _load("settings")
storage_router = _load("storage")
fs_router = _load("fs")
uploads_router = _load("uploads")
generated_files_router = _load("generated_files")
media_router = _load("media")
github_router = _load("github")
github_access_router = _load("github_access")
contribution_reviews_router = _load("contribution_reviews")
owner_grants_router = _load("contribution_owner_grants")
pull_snapshot_router = _load("contribution_pull_snapshot")
identity_router = _load("identity")
credits_router = _load("credits")
push_router = _load("push")
channels_router = _load("channels")
notifications_router = _load("notifications")
debug_router = _load("debug")
memory_router = _load("memory")
delegations_router = _load("delegations")
chat_waits_router = _load("chat_waits")
shared_tasks_router = _load("shared_tasks")
goal_plans_router = _load("goal_plans")
turn_end_router = _load("turn_end")
key_requests_router = _load("key_requests")
owner_input_requests_router = _load("owner_input_requests")
theme_router = _load("theme")
self_reminders_router = _load("self_reminders")
skills_router = _load("skills")
standalone_router = _load("standalone")
client_error_router = _load("client_error")
client_signal_router = _load("client_signal")
community_router = _load("community")
private_shares_router = _load("private_shares")
private_invites_router = _load("private_shares", "invites_router")
contribution_relay_router = _load("contribution_relay")
platform_router = _load("platform")
published_router = _load("published")
connect_router = _load("connect")
connect_offers_router = _load("connect_offers")
keys_router = _load("keys")
app_secrets_compat_router = _load("app_secrets_compat")
browser_access_router = _load("browser_access")
projects_router = _load("projects")
project_copies_router = _load("project_copies")
project_handle_invites_router = _load("project_handle_invites")
project_clashes_router = _load("project_clashes")
project_facts_router = _load("project_facts")
project_agent_router = _load("project_agent")
project_agent_relay_router = _load("project_agent_relay")
project_member_access_router = _load("project_member_access")
remote_projects_router = _load("remote_projects")
remote_project_chats_router = _load("remote_project_chats")
project_change_stream_router = _load("project_change_stream")
project_documents_router = _load("project_documents")
project_guest_chats_router = _load("project_guest_chats")
shared_apps_router = _load("shared_apps")

__all__ = [
  "admin_router",
  "agent_coordination_router",
  "auth_router",
  "apps_router",
  "app_services_router",
  "app_consent_router",
  "app_devices_router",
  "app_tools_router",
  "agent_gateway_router",
  "agent_relay_router",
  "app_agent_router",
  "storage_router",
  "fs_router",
  "chat_router",
  "chat_embed_router",
  "chat_shares_router",
  "chat_public_router",
  "chat_invites_router",
  "chats_router",
  "app_chat_router",
  "chats_stream_router",
  "secure_inputs_router",
  "model_relay_router",
  "chat_logs_router",
  "connectors_router",
  "connectors_public_router",
  "google_connection_router",
  "google_email_style_router",
  "connector_confirmations_router",
  "proxy_router",
  "public_apps_router",
  "public_storage_router",
  "live_rooms_router",
  "local_services_router",
  "location_router",
  "notify_router",
  "screen_control_router",
  "shared_folders_router",
  "settings_router",
  "uploads_router",
  "generated_files_router",
  "media_router",
  "github_router",
  "github_access_router",
  "contribution_reviews_router",
  "owner_grants_router",
  "pull_snapshot_router",
  "identity_router",
  "credits_router",
  "push_router",
  "channels_router",
  "notifications_router",
  "debug_router",
  "memory_router",
  "delegations_router",
  "chat_waits_router",
  "shared_tasks_router",
  "goal_plans_router",
  "turn_end_router",
  "key_requests_router",
  "owner_input_requests_router",
  "theme_router",
  "self_reminders_router",
  "skills_router",
  "standalone_router",
  "client_error_router",
  "client_signal_router",
  "community_router",
  "private_shares_router",
  "private_invites_router",
  "contribution_relay_router",
  "platform_router",
  "published_router",
  "connect_router",
  "keys_router",
  "app_secrets_compat_router",
  "browser_access_router",
  "projects_router",
  "project_copies_router",
  "project_handle_invites_router",
  "project_clashes_router",
  "project_facts_router",
  "project_agent_router",
  "project_agent_relay_router",
  "project_member_access_router",
  "remote_projects_router",
  "remote_project_chats_router",
  "project_change_stream_router",
  "project_documents_router",
  "project_guest_chats_router",
  "connect_offers_router",
  "shared_apps_router",
]
