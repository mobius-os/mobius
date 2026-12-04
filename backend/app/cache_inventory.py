"""Sizes of the server's long-lived in-process caches.

The web server's resident memory climbs for hours after boot. Before anything
is bounded or cleared, this says which known cache holds how many entries (and,
for the few that hold blobs, roughly how many bytes), next to the loaded-module
count that lazy imports raise and the interpreter's own block and thread counts,
which separate "something holds objects" from allocator fragmentation: a heap
that grows while the block count does not is the allocator's, not a cache's. It is a table of ``module:attribute`` locations
resolved against modules that are already imported, so reading it neither
imports anything nor touches a cache's contents beyond measuring them.

Add a cache here when it can outlive a request and grows with chats, apps,
projects or requests. ``test_cache_inventory`` fails when a location stops
resolving, so a rename cannot silently blind the readout.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Sized
from typing import Any, NamedTuple

from app.memory_observability import estimate_payload_bytes


class KnownCache(NamedTuple):
  name: str
  location: str  # "module:attribute"
  holds_blobs: bool = False  # also estimate payload bytes; entries are large


KNOWN_CACHES: tuple[KnownCache, ...] = (
  # Blobs.
  KnownCache("icons", "app.icon_cache:_lru", True),
  KnownCache("normalized_icons", "app.icon_assets:_normalized", True),
  KnownCache("github_avatars", "app.routes.github_access:_avatar_cache", True),
  # Keyed by chat, app, project or request.
  KnownCache("activity_debounce", "app.activity:_debounce"),
  KnownCache("activity_error_debounce", "app.activity:_error_debounce"),
  KnownCache("activity_request_error_buckets", "app.activity:_request_error_buckets"),
  KnownCache("agent_writable_probes", "app.agent_readiness:_WRITABLE_PROBE_CACHE"),
  KnownCache("agent_run_grants", "app.agent_roles:_run_grants"),
  KnownCache("chat_clear_after_terminal", "app.chat:_clear_after_terminal_generation"),
  KnownCache("chat_park_handoffs", "app.chat:_park_handoffs"),
  KnownCache("chat_wait_check_pids", "app.chat_waits:_ACTIVE_CHECK_PIDS"),
  KnownCache("chat_wait_cancelled_checks", "app.chat_waits:_CANCELLED_CHECK_IDS"),
  KnownCache("helper_activity", "app.delegations:_HELPER_ACTIVITY"),
  KnownCache("helper_parents", "app.delegations:_HELPER_PARENT"),
  KnownCache("parent_activity_published", "app.delegations:_PARENT_ACTIVITY_PUBLISHED"),
  KnownCache("client_signal_recent", "app.routes.client_signal:_recent_by_app"),
  KnownCache("client_signal_seen_ids", "app.routes.client_signal:_seen_ids_by_app"),
  KnownCache("live_copy_revision_caches", "app.routes.live_copy_source:_caches"),
  KnownCache("live_copy_runtimes", "app.live_copy_sync:_runtimes"),
  KnownCache("project_write_locks", "app.project_writes:_locks"),
  KnownCache("service_preload_hosts", "app.service_preload:_hosts"),
  KnownCache("public_app_usage", "app.public_app_transport:_usage"),
  KnownCache("login_failures", "app.routes.auth:_login_failures"),
  # Keyed by lookup, refreshed on a clock or a version.
  KnownCache("app_discovered_commits", "app.routes.apps:_discovered_commits"),
  KnownCache("install_file_sizes", "app.install:_FILE_SIZE_CACHE"),
  KnownCache("frontend_asset_paths", "app.frontend_assets:_memo"),
  KnownCache("effective_theme", "app.theme:_EFFECTIVE_THEME_MEMO"),
  KnownCache("provider_usage", "app.provider_usage:_provider_usage_cache"),
  KnownCache("model_registry", "app.providers:_model_registry_cache"),
  KnownCache("update_overlay_summary", "app.platform_update:_overlay_summary_cache"),
  KnownCache("update_restart_blockers", "app.platform_update:_RESTART_BLOCKER_CACHE"),
  # functools caches: ``cache_info`` carries the entries and the hit rate.
  KnownCache("settings", "app.config:get_settings"),
  KnownCache("app_passive_admission", "app.app_capabilities:_applied_passive_admission"),
  KnownCache("app_env_declared_keys", "app.app_python_env:declared_key"),
  KnownCache("vault_secret_echoes", "app.key_vault:_secret_echoes_of"),
  KnownCache("vault_rules", "app.key_vault:_vault_rules"),
  KnownCache("licence_texts", "app.store_licenses:_shipped_text"),
  KnownCache("cli_release_dates", "app.routes.settings:_cli_release_dates"),
)


def cache_inventory() -> dict[str, Any]:
  """Entries (and blob bytes) per known cache, plus interpreter-level counts."""
  return {
    "loaded_modules": len(sys.modules),
    "python_allocated_blocks": sys.getallocatedblocks(),
    "threads": threading.active_count(),
    "caches": {cache.name: _measure(cache) for cache in KNOWN_CACHES},
  }


def resolve_cache(location: str) -> Any:
  """The object at ``module:attribute`` if its module is loaded, else ``None``."""
  module_name, _, attribute = location.partition(":")
  module = sys.modules.get(module_name)
  return getattr(module, attribute, None)


def _measure(cache: KnownCache) -> dict[str, Any]:
  target = resolve_cache(cache.location)
  if target is None:
    return {"loaded": False}
  if hasattr(target, "cache_info"):
    info = target.cache_info()
    return {
      "entries": info.currsize, "max": info.maxsize,
      "hits": info.hits, "misses": info.misses,
    }
  if not isinstance(target, Sized):
    return {"loaded": False}
  result: dict[str, Any] = {"entries": len(target)}
  if cache.holds_blobs:
    # A copy, because request threads mutate the cache while this iterates it.
    result["payload_bytes"] = estimate_payload_bytes(
      dict(target) if hasattr(target, "items") else list(target),
    )
  return result
