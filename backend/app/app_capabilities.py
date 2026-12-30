"""Canonical, owner-reviewable capability contracts for app manifests.

The manifest is the author's declaration; this module turns it into one small,
versioned object that every install surface can render and bind to the eventual
install.  Keeping the contract server-derived prevents the App Store and the
installer from slowly learning different meanings for privileged fields.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from app import app_contributions
from app.manifest_contract import (
  MANIFEST_MAX_BYTES, PUBLIC_SERVICE_REQUESTS_PER_MINUTE, SERVICE_REQUEST_MAX_BYTES,
  accepted_service_max_bytes, accepted_service_route_limits,
)


CONTRACT_SCHEMA = 6

_PUBLIC_NETWORK_RULE_LIMIT = 16
_PUBLIC_QUERY_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# Keyword default for local-contract projections whose absence (None) is a
# meaningful removal: omit the argument to keep the currently accepted value.
_PRESERVE_ACCEPTED = object()


def _normalize_public_query(value: Any, *, rule_index: int) -> dict[str, Any]:
  if value is None:
    return {}
  if not isinstance(value, dict) or set(value) - {"allow", "exact", "sha256"}:
    raise ValueError(
      f"Manifest public network rule {rule_index} query must contain only "
      "`allow`, `exact`, and `sha256`."
    )
  allow = value.get("allow", [])
  exact = value.get("exact", {})
  digests = value.get("sha256", {})
  if not isinstance(allow, list) or not all(
    isinstance(name, str) and _PUBLIC_QUERY_NAME.fullmatch(name)
    for name in allow
  ):
    raise ValueError(
      f"Manifest public network rule {rule_index} query.allow must be an "
      "array of bounded parameter names."
    )
  if len(set(allow)) != len(allow):
    raise ValueError(
      f"Manifest public network rule {rule_index} query.allow contains duplicates."
    )

  def normalized_map(raw: Any, *, field: str, digest: bool) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
      raise ValueError(
        f"Manifest public network rule {rule_index} query.{field} must be an object."
      )
    result: dict[str, list[str]] = {}
    for name in sorted(raw):
      accepted = raw[name]
      valid_name = isinstance(name, str) and _PUBLIC_QUERY_NAME.fullmatch(name)
      valid_values = (
        isinstance(accepted, list)
        and 1 <= len(accepted) <= 8
        and all(isinstance(item, str) for item in accepted)
      )
      if not valid_name or not valid_values:
        raise ValueError(
          f"Manifest public network rule {rule_index} query.{field} entries "
          "must map bounded parameter names to 1-8 strings."
        )
      if digest:
        if not all(re.fullmatch(r"[0-9a-f]{64}", item) for item in accepted):
          raise ValueError(
            f"Manifest public network rule {rule_index} query.sha256 values "
            "must be lowercase SHA-256 digests."
          )
      elif not all(len(item) <= 4096 for item in accepted):
        raise ValueError(
          f"Manifest public network rule {rule_index} query.exact values may "
          "contain at most 4096 characters."
        )
      result[name] = sorted(set(accepted))
    return result

  normalized_exact = normalized_map(exact, field="exact", digest=False)
  normalized_digests = normalized_map(digests, field="sha256", digest=True)
  names = set(allow) | set(normalized_exact) | set(normalized_digests)
  if len(names) > 16:
    raise ValueError(
      f"Manifest public network rule {rule_index} may constrain at most 16 "
      "query parameters."
    )
  if len(names) != len(allow) + len(normalized_exact) + len(normalized_digests):
    raise ValueError(
      f"Manifest public network rule {rule_index} query parameter names must "
      "belong to exactly one constraint."
    )
  normalized: dict[str, Any] = {}
  if allow:
    normalized["allow"] = sorted(allow)
  if normalized_exact:
    normalized["exact"] = normalized_exact
  if normalized_digests:
    normalized["sha256"] = normalized_digests
  return normalized


_PUBLIC_STORAGE_ROOT = "public/"
# Public storage paths share the same shape mini-app storage keys already use
# (see routes/storage.py `_SAFE_RE`): word chars, dot, dash, slash only.
_PUBLIC_WRITE_PREFIX_RE = re.compile(r"^[A-Za-z0-9._\-/]+$")


def storage_grant(value: Any) -> dict[str, Any]:
  """The anonymous storage grant `{read, write_prefix}` from any stored shape.

  Anything other than a well-formed object is the closed default: no read, no
  write.
  """
  if not isinstance(value, dict):
    return {"read": False, "write_prefix": None}
  write_prefix = value.get("write_prefix")
  return {
    "read": bool(value.get("read")),
    "write_prefix": write_prefix if isinstance(write_prefix, str) else None,
  }


def _normalize_public_storage(raw: Any) -> dict[str, Any]:
  """Validate the opt-in anonymous storage declaration.

  Reads, when enabled, expose ONLY the app's `public/` folder — never its
  private storage. Writes are confined to one declared sub-prefix of `public/`
  so admin-authored data (config, moderated messages) stays owner-writable
  while visitor submissions land in a narrow, world-writable inbox.
  """
  if raw is None:
    return storage_grant(None)
  if not isinstance(raw, dict) or set(raw) - {"read", "write_prefix"}:
    raise ValueError(
      "Manifest `public_access.storage` must be an object with only "
      "`read` and `write_prefix`."
    )
  read = raw.get("read", False)
  if not isinstance(read, bool):
    raise ValueError(
      "Manifest `public_access.storage.read` must be true or false."
    )
  raw_prefix = raw.get("write_prefix")
  write_prefix = None
  if raw_prefix is not None:
    if not isinstance(raw_prefix, str):
      raise ValueError(
        "Manifest `public_access.storage.write_prefix` must be a string."
      )
    prefix = raw_prefix.strip()
    normalized = prefix if prefix.endswith("/") else prefix + "/"
    if (
      not normalized.startswith(_PUBLIC_STORAGE_ROOT)
      or normalized == _PUBLIC_STORAGE_ROOT
      or normalized.startswith("/")
      or "//" in normalized
      or {".", ".."} & set(normalized.split("/"))
      or len(normalized) > 256
      or not _PUBLIC_WRITE_PREFIX_RE.match(normalized)
    ):
      raise ValueError(
        "Manifest `public_access.storage.write_prefix` must be a plain path "
        "strictly under `public/` (for example `public/submissions/`)."
      )
    write_prefix = normalized
  return {"read": read, "write_prefix": write_prefix}


def normalize_public_access(manifest: dict[str, Any]) -> dict[str, Any]:
  """Normalize the network + storage surface for anonymous app sessions.

  Publication itself is owner state and deliberately does not live in the
  manifest. The package may only declare a bounded set of exact HTTPS origins
  and path prefixes that the public, GET-only fetch capability may reach, plus
  an opt-in bounded storage surface (see `_normalize_public_storage`).
  """
  raw = manifest.get("public_access")
  if raw is None:
    return {"network": [], "storage": storage_grant(None)}
  if not isinstance(raw, dict) or set(raw) - {"network", "storage"}:
    raise ValueError(
      "Manifest `public_access` must be an object containing only `network` "
      "and `storage`."
    )
  network = raw.get("network", [])
  if not isinstance(network, list):
    raise ValueError("Manifest `public_access.network` must be an array.")
  if len(network) > _PUBLIC_NETWORK_RULE_LIMIT:
    raise ValueError(
      f"Manifest `public_access.network` may contain at most "
      f"{_PUBLIC_NETWORK_RULE_LIMIT} rules."
    )

  normalized: list[dict[str, Any]] = []
  seen: set[tuple[str, str, str]] = set()
  for index, rule in enumerate(network):
    if (
      not isinstance(rule, dict)
      or set(rule) - {"origin", "path_prefix", "query"}
      or not {"origin", "path_prefix"}.issubset(rule)
    ):
      raise ValueError(
        "Each `public_access.network` rule must contain `origin` and "
        "`path_prefix`, with only an optional `query` contract."
      )
    origin = rule.get("origin")
    prefix = rule.get("path_prefix")
    if not isinstance(origin, str) or not isinstance(prefix, str):
      raise ValueError(
        f"Manifest public network rule {index + 1} must use string values."
      )
    try:
      parsed = urlsplit(origin.strip())
      port = parsed.port
    except ValueError as exc:
      raise ValueError(
        f"Manifest public network rule {index + 1} has an invalid origin."
      ) from exc
    if (
      parsed.scheme != "https"
      or not parsed.hostname
      or parsed.username is not None
      or parsed.password is not None
      or parsed.path not in ("", "/")
      or parsed.query
      or parsed.fragment
    ):
      raise ValueError(
        f"Manifest public network rule {index + 1} origin must be an exact "
        "HTTPS origin."
      )
    host = parsed.hostname.lower()
    authority = host if port in (None, 443) else f"{host}:{port}"
    normalized_origin = f"https://{authority}"
    if (
      not prefix.startswith("/")
      or "?" in prefix
      or "#" in prefix
      or len(prefix) > 512
    ):
      raise ValueError(
        f"Manifest public network rule {index + 1} path_prefix must be a "
        "plain absolute path."
      )
    query = _normalize_public_query(rule.get("query"), rule_index=index + 1)
    key = (
      normalized_origin,
      prefix,
      json.dumps(query, sort_keys=True, separators=(",", ":")),
    )
    if key not in seen:
      seen.add(key)
      normalized_rule: dict[str, Any] = {
        "origin": normalized_origin,
        "path_prefix": prefix,
      }
      if query:
        normalized_rule["query"] = query
      normalized.append(normalized_rule)
  storage = _normalize_public_storage(raw.get("storage"))
  return {"network": normalized, "storage": storage}


def public_access_declaration_from_contract(
  contract: dict[str, Any] | None,
) -> dict[str, Any]:
  """Recover the normalized public declaration from a stored contract."""
  value = contract.get("public") if isinstance(contract, dict) else None
  network = value.get("network") if isinstance(value, dict) else None
  if not isinstance(network, list):
    network = []
  storage = storage_grant(value.get("storage") if isinstance(value, dict) else None)
  return {"network": deepcopy(network), "storage": storage}


# Host-mediated browser capabilities. These are deliberately separate from
# server API permissions: a runtime capability crosses the opaque iframe
# boundary through the shell, while a server permission gates an authenticated
# HTTP route. Both appear in the same install-review contract below.
#
# Capability ids are stable names. Each capability evolves independently via
# its own integer version, so adding (say) camera v2 never forces every storage
# or microphone consumer onto a new global runtime version.
NETWORK_DIRECT_CAPABILITY = "network.direct"
DEVICE_ASSET_CAPABILITY = "device.asset-cache"
_ASSET_ORIGINS_KEY = "download_origins"
_DIRECT_ORIGIN_LIMIT = 8
_ICE_SERVER_LIMIT = 4
_PUBLIC_HOST = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
_ICE_SERVER = re.compile(
  rf"(stuns?|turns?):({_PUBLIC_HOST})(?::([0-9]{{1,5}}))?(?:\?transport=(udp|tcp))?",
)
# Top-level names that never name a public site: the IANA special-use registry
# (RFC 6761 localhost/test/invalid/example, RFC 6762 local, RFC 7686 onion,
# RFC 9476 alt), ICANN's permanently reserved private-use `internal`, and the
# `arpa` infrastructure zone (home.arpa, reverse-lookup names). example.com and
# its siblings resolve publicly and stay accepted. Not a network boundary: a
# public name may still resolve to a private address (CAPABILITIES.md).
_NON_PUBLIC_TLDS = frozenset({
  "alt", "arpa", "example", "internal", "invalid", "local", "localhost",
  "onion", "test",
})

RUNTIME_CAPABILITY_DEFINITIONS: dict[str, dict[str, Any]] = {
  # Runs accepted app code in a hidden frame while one of its chat blocks is
  # near the viewport. See CAPABILITIES.md "Passive transcript sessions".
  "chat.blocks.passive": {
    "version": 1,
    "kind": "session",
    "title": "Run in its chat blocks",
    "description": (
      "Run this app's code, without showing it, while one of its blocks is "
      "near the visible part of a chat, so the block can show current status. "
      "After you press the block's Confirm, the app can act on your behalf, "
      "for example publish a change."
    ),
    "risk": "execution",
    "lifecycle": "passive_frame",
    "default_limits": {},
    "hard_limits": {},
  },
  # Lets a passive chat block offer a host-drawn "Fix in chat" button that
  # sends a host-written request naming what the app flagged into that chat
  # as the owner's own message. Only for an app also admitted to
  # chat.blocks.passive.
  "chat.blocks.ask": {
    "version": 1,
    "kind": "session",
    "title": "Ask this chat's agent from its chat blocks",
    "description": (
      "Show a Fix in chat button on this app's chat blocks. When you press "
      "it, Möbius sends your message to that chat asking its agent to fix "
      "the items the block names. The app cannot choose the wording, and you "
      "see the exact message in the chat."
    ),
    "risk": "messages",
    "lifecycle": "passive_frame",
    "default_limits": {},
    "hard_limits": {},
  },
  # Lets the app ask the owner's own shell to show one open question or
  # approval of another chat on that chat's own card, in a sheet over the
  # app. Only the owner's tap there answers it, through the chat's ordinary
  # answer route and the owner's session; the app learns only how the sheet
  # ended. Restarts and secrets are refused. See CAPABILITIES.md "Answering a
  # chat's request from an app".
  "chat.owner-requests.answer": {
    "version": 1,
    "kind": "invoke",
    "title": "Show your chats' questions to answer here",
    "description": (
      "When you tap in this app, show a question or approval one of your "
      "chats is waiting on, as that chat shows it, so you can answer it "
      "without leaving the app. Only your own tap answers; the app may "
      "mark an option it suggests, and learns only whether you answered."
    ),
    "risk": "messages",
    "lifecycle": "active_frame",
    "default_limits": {},
    "hard_limits": {},
  },
  # The words themselves, for a component drawn over a new chat; without it
  # one is told only that something was typed (`appExtras.js` layers).
  "chat.draft.read": {
    "version": 1,
    "kind": "session",
    "title": "Read what you type in a new chat",
    "description": (
      "See the words of a new chat's first message while you write it, so "
      "what this app draws there can react to them."
    ),
    "risk": "messages",
    "lifecycle": "active_frame",
    "default_limits": {},
    "hard_limits": {},
  },
  "device.storage": {
    "version": 1,
    "kind": "invoke",
    "title": "Remember data on this device",
    "description": (
      "Keep a small app-owned JSON value in this browser profile."
    ),
    "risk": "storage",
    "lifecycle": "active_frame",
    "default_limits": {"max_bytes": 64 * 1024},
    "hard_limits": {"max_bytes": (1024, 1024 * 1024)},
  },
  # The server fetches each file for the shell, so the sites it may contact are
  # the grant, like `network.direct`'s: the manifest's `origins` names them
  # (every redirect hop must stay on one), and an omitted list falls back to
  # the app's own `network.direct` origins, read when needed (see
  # `device_asset_origins`) so nothing is reachable that was not reviewed.
  DEVICE_ASSET_CAPABILITY: {
    "version": 1,
    "kind": "session",
    "title": "Store large files on this device",
    "description": (
      "Download verified app assets into this browser's private storage."
    ),
    "risk": "storage",
    "lifecycle": "active_frame",
    "default_limits": {
      "max_bytes": 256 * 1024 * 1024,
      "max_asset_bytes": 256 * 1024 * 1024,
      "max_chunk_bytes": 8 * 1024 * 1024,
    },
    "hard_limits": {
      "max_bytes": (1 * 1024 * 1024, 2 * 1024 * 1024 * 1024),
      "max_asset_bytes": (1 * 1024 * 1024, 1 * 1024 * 1024 * 1024),
      "max_chunk_bytes": (256 * 1024, 16 * 1024 * 1024),
    },
    # Exact HTTPS origins (`_normalize_direct_origins`); see the note above.
    # Stored in the contract as `download_origins`, not `origins`: a release
    # that predates this grant re-parses every stored contract on a metadata
    # edit and refuses an `origins` list on this capability, which would stop
    # the owner renaming the app after a rollback. It ignores unknown keys.
    "origins": "https",
    "origins_optional": True,
    "origins_key": _ASSET_ORIGINS_KEY,
  },
  "device.speech-models": {
    "version": 1,
    "kind": "session",
    "title": "Manage local speech models",
    "description": (
      "Download and select verified speech models shared by apps on this device."
    ),
    "risk": "storage",
    "lifecycle": "active_frame",
    "default_limits": {
      "max_bytes": 256 * 1024 * 1024,
      "max_asset_bytes": 256 * 1024 * 1024,
      "max_chunk_bytes": 8 * 1024 * 1024,
    },
    "hard_limits": {
      "max_bytes": (1 * 1024 * 1024, 2 * 1024 * 1024 * 1024),
      "max_asset_bytes": (1 * 1024 * 1024, 1 * 1024 * 1024 * 1024),
      "max_chunk_bytes": (256 * 1024, 16 * 1024 * 1024),
    },
  },
  "media.speech": {
    "version": 1,
    "kind": "session",
    "title": "Generate speech",
    "description": "Turn text into audio with a speech model saved on this device.",
    "risk": "device",
    "lifecycle": "background",
    "default_limits": {"max_text_chars": 50_000},
    "hard_limits": {"max_text_chars": (1, 250_000)},
  },
  # Controls tracking in the M\u00f6bius phone app. The app can ask only while
  # it is visible; once started, the phone keeps recording in the background
  # (under the OS location indicator) until stopped from a visible app again.
  # Reading the recorded history is the separate `location_history_read`
  # server permission.
  "location.tracking": {
    "version": 1,
    "kind": "invoke",
    "title": "Track your phone's location",
    "description": (
      "See, start, stop, or change location tracking in the M\u00f6bius phone app. "
      "Once started, the phone keeps recording in the background until you "
      "stop it."
    ),
    "risk": "device",
    "lifecycle": "active_frame",
    "default_limits": {},
    "hard_limits": {},
  },
  "media.microphone.capture": {
    "version": 1,
    "kind": "session",
    "title": "Record audio",
    "description": "Use the device microphone while this app is visible.",
    "risk": "device",
    "lifecycle": "active_frame",
    "default_limits": {"max_duration_ms": 30_000},
    # Above 60 seconds applies to live sound only: a finished recording ends
    # there anyway (microphoneCapture.js). The app hears live sound as it
    # arrives and can keep it, so the declared duration is the real limit.
    "hard_limits": {"max_duration_ms": (100, 4 * 60 * 60_000)},
  },
  "media.camera.capture": {
    "version": 1,
    "kind": "session",
    "title": "Record video",
    "description": (
      "Use a device camera, and optionally its microphone, while this app is visible."
    ),
    "risk": "device",
    "lifecycle": "active_frame",
    "default_limits": {
      "max_duration_ms": 60_000,
      "max_bytes": 128 * 1024 * 1024,
    },
    "hard_limits": {
      "max_duration_ms": (100, 300_000),
      "max_bytes": (64 * 1024, 256 * 1024 * 1024),
    },
  },
  # Adds the declared exact HTTPS origins to this app's own frame policy, so
  # its screen can load images from and send requests to those sites directly
  # (a provider whose terms require end-user-client delivery, for example).
  # The origins are the grant: adding one asks the owner again.
  NETWORK_DIRECT_CAPABILITY: {
    "version": 1,
    "kind": "frame_policy",
    "title": "Connect to outside sites",
    "description": (
      "Let this app's screen load images from, and send requests to, the "
      "sites listed here. Those sites see your device's internet address and "
      "what the app asks them for."
    ),
    "risk": "network",
    "lifecycle": "active_frame",
    "default_limits": {},
    "hard_limits": {},
    # Exact HTTPS origins (`_normalize_direct_origins`).
    "origins": "https",
  },
  # The shell owns the devices, peer connections, playback, and painted video
  # tiles; the app only relays opaque signalling and steers volume and tile
  # rectangles. The app chooses the peers and can be one itself, so the copy
  # says what is sent may reach the app's own service. A call starts, and a
  # device turns on, only from the owner's Start or Allow on the shell's own
  # prompt; the shell shows its own indicator with End while it runs.
  # `max_peers` bounds the full-mesh fan-out of one participant and
  # `max_call_minutes` how long one call may run before it ends by itself.
  # Its `origins` are the STUN/TURN servers a call may use: the owner's device
  # contacts them, so like network.direct's sites they are the grant, named in
  # the review, and adding one asks again.
  "media.call": {
    "version": 1,
    "kind": "session",
    "title": "Join live calls",
    "description": (
      "Use the microphone and camera, and share a screen you pick, in live "
      "calls this app sets up. Whoever the app connects you with, which can "
      "be the app's own service, receives what you send and can see your "
      "network address, as can any call servers listed here, which help "
      "connect you. A call, and the first use of each device in it, "
      "waits for you to press Start or Allow in M\u00f6bius; after that the app "
      "can mute and unmute that device. An End button shows while the call "
      "runs, and it ends when you leave the app."
    ),
    "risk": "device",
    "lifecycle": "active_frame",
    "default_limits": {"max_peers": 8, "max_call_minutes": 60},
    # A full mesh sends one stream per peer, so 16 is already heavy on a phone.
    "hard_limits": {"max_peers": (1, 16), "max_call_minutes": (1, 240)},
    # Exact STUN/TURN servers (`_normalize_ice_servers`); none means the call
    # finds only direct routes.
    "origins": "ice",
  },
  "workspace.screen-control": {
    "version": 1,
    "kind": "session",
    "title": "Control this M\u00f6bius screen",
    "description": (
      "Let this app's support chat inspect and control the current M\u00f6bius tab."
    ),
    "risk": "device",
    # The owner may navigate away from the control app while the exact app-owned
    # support chat continues investigating. The browser's capture indicator and
    # M\u00f6bius's active-session stop affordance remain authoritative.
    "lifecycle": "background",
    "default_limits": {},
    "hard_limits": {},
  },
}


def normalize_runtime_capabilities(manifest: dict[str, Any]) -> dict[str, Any]:
  """Validate and normalize manifest-declared host capabilities.

  Unknown names or versions fail closed: an install surface cannot honestly
  review a capability whose semantics this platform does not know. Optional
  provider/plugin capability catalogs can extend this registry in the future;
  they must supply the same stable definition shape before install review.
  """
  requested = manifest.get("capabilities")
  if requested is None:
    requested = {}
  if not isinstance(requested, dict):
    raise ValueError("Manifest `capabilities` must be an object.")

  normalized: dict[str, Any] = {}
  for capability_id in sorted(requested):
    raw = requested[capability_id]
    definition = RUNTIME_CAPABILITY_DEFINITIONS.get(capability_id)
    if definition is None:
      raise ValueError(f"Unknown capability `{capability_id}`.")
    if not isinstance(raw, dict):
      raise ValueError(
        f"Manifest capability `{capability_id}` must be an object."
      )

    version = raw.get("version")
    if version != definition["version"]:
      raise ValueError(
        f"Capability `{capability_id}` requires version "
        f"{definition['version']}."
      )
    reason = raw.get("reason")
    if reason is not None and (
      not isinstance(reason, str) or not reason.strip() or len(reason) > 240
    ):
      raise ValueError(
        f"Capability `{capability_id}` reason must be 1-240 characters."
      )

    raw_limits = raw.get("limits") or {}
    if not isinstance(raw_limits, dict):
      raise ValueError(
        f"Capability `{capability_id}` limits must be an object."
      )
    unknown_limits = set(raw_limits) - set(definition["hard_limits"])
    if unknown_limits:
      raise ValueError(
        f"Capability `{capability_id}` has unknown limits: "
        + ", ".join(sorted(unknown_limits))
        + "."
      )
    limits = dict(definition["default_limits"])
    for key, value in raw_limits.items():
      if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
          f"Capability `{capability_id}` limit `{key}` must be a number."
        )
      low, high = definition["hard_limits"][key]
      if value < low or value > high:
        raise ValueError(
          f"Capability `{capability_id}` limit `{key}` must be between "
          f"{low} and {high}."
        )
      limits[key] = int(value)

    entry = {
      "version": definition["version"],
      "kind": definition["kind"],
      "title": definition["title"],
      "description": definition["description"],
      "risk": definition["risk"],
      "lifecycle": definition["lifecycle"],
      "reason": reason.strip() if isinstance(reason, str) else None,
      "limits": limits,
    }
    if definition.get("origins"):
      omitted = raw.get("origins") is None and definition.get("origins_optional")
      if not omitted:
        normalize_origins = _ORIGIN_NORMALIZERS[definition["origins"]]
        entry[definition.get("origins_key", "origins")] = normalize_origins(
          capability_id, raw.get("origins"),
        )
    elif "origins" in raw:
      raise ValueError(f"Capability `{capability_id}` does not take origins.")
    normalized[capability_id] = entry
  return normalized


def _normalize_direct_origins(capability_id: str, raw: Any) -> list[str]:
  """Exact, distinct HTTPS origins: no wildcard, path, credential or port games."""
  if not isinstance(raw, list) or not raw or len(raw) > _DIRECT_ORIGIN_LIMIT:
    raise ValueError(
      f"Capability `{capability_id}` origins must list 1-{_DIRECT_ORIGIN_LIMIT} "
      "HTTPS origins."
    )
  origins: list[str] = []
  for value in raw:
    try:
      parsed = urlsplit(value.strip()) if isinstance(value, str) else None
      port = parsed.port if parsed else None
    except ValueError:
      parsed = None
    host = (parsed.hostname or "").lower() if parsed else ""
    if (
      parsed is None
      or parsed.scheme != "https"
      or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
      or parsed.username is not None
      or parsed.password is not None
      or parsed.path not in ("", "/")
      or parsed.query
      or parsed.fragment
    ):
      raise ValueError(
        f"Capability `{capability_id}` origin `{value}` must be an exact "
        "HTTPS origin such as https://media.example.com."
      )
    if host.rsplit(".", 1)[-1] in _NON_PUBLIC_TLDS or port == 0:
      raise ValueError(
        f"Capability `{capability_id}` origin `{value}` must name a public site: "
        "local, private-use and special-use names, and port 0, are refused."
      )
    origins.append(f"https://{host}" if port in (None, 443) else f"https://{host}:{port}")
  if len(set(origins)) != len(origins):
    raise ValueError(f"Capability `{capability_id}` origins contain duplicates.")
  return sorted(origins)


def _normalize_ice_servers(capability_id: str, raw: Any) -> list[str]:
  """Exact, distinct STUN/TURN server URLs, checked for their shape only.

  Each is ``scheme:host[:port]``, with ``?transport=udp|tcp`` allowed on a TURN
  server, in the lower-case form the shell compares an app's runtime
  ``iceServers`` against. Credentials never appear here: TURN usernames and
  passwords stay runtime values.
  """
  if raw is None:
    return []
  if not isinstance(raw, list) or len(raw) > _ICE_SERVER_LIMIT:
    raise ValueError(
      f"Capability `{capability_id}` origins must list at most {_ICE_SERVER_LIMIT} "
      "STUN or TURN servers."
    )
  servers: list[str] = []
  for value in raw:
    match = _ICE_SERVER.fullmatch(value.strip().lower()) if isinstance(value, str) else None
    port = int(match.group(3)) if match and match.group(3) else None
    if (
      match is None
      or (port is not None and not 1 <= port <= 65535)
      or (match.group(4) and not match.group(1).startswith("turn"))
    ):
      raise ValueError(
        f"Capability `{capability_id}` origin `{value}` must be an exact STUN or "
        "TURN server such as stun:stun.example.com:3478 or "
        "turns:turn.example.com:443?transport=tcp."
      )
    scheme, host, _port, transport = match.groups()
    servers.append(
      f"{scheme}:{host}" + (f":{port}" if port is not None else "")
      + (f"?transport={transport}" if transport else "")
    )
  if len(set(servers)) != len(servers):
    raise ValueError(f"Capability `{capability_id}` origins contain duplicates.")
  return sorted(servers)


_ORIGIN_NORMALIZERS = {"https": _normalize_direct_origins, "ice": _normalize_ice_servers}


def local_manifest_runtime_fields(manifest: dict[str, Any]) -> dict[str, Any]:
  """Return the local-manifest fields owned by the live app runtime.

  Explicit local apply consumes this projection for both creation and updates,
  so one parser prevents those paths interpreting the same declaration
  differently.
  """
  if not isinstance(manifest, dict):
    raise ValueError("mobius.json must contain a JSON object.")
  capabilities = manifest.get("capabilities")
  if capabilities is None:
    capabilities = {}
  if not isinstance(capabilities, dict):
    raise ValueError("mobius.json `capabilities` must be an object.")
  # Validate names, versions, reasons, and limits now; callers still need the
  # author declaration rather than the host-enriched normalized contract.
  normalize_runtime_capabilities(manifest)
  fields: dict[str, Any] = {
    "capabilities": capabilities,
    "public_access": normalize_public_access(manifest),
  }
  if "offline_capable" in manifest:
    offline_capable = manifest["offline_capable"]
    if not isinstance(offline_capable, bool):
      raise ValueError(
        "mobius.json `offline_capable` must be true or false."
      )
    fields["offline_capable"] = offline_capable
  return fields


def contract_from_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
  """Return the normalized capability contract for a validated manifest."""
  perms = manifest.get("permissions") or {}
  schedule = manifest.get("schedule") or {}
  requested_logs = perms.get("chat_log_access", "none")
  # Both readable tiers use structural redaction. The higher tier widens only
  # the lifecycle scope to recoverable soft-deleted chats; there is no raw/full
  # transcript capability.
  effective_logs = (
    requested_logs
    if requested_logs in ("summary", "summary_with_deleted")
    else "none"
  )
  job = schedule.get("job")
  cron = schedule.get("default")
  system_prompt = manifest.get("system_prompt")
  contract = {
    "schema": CONTRACT_SCHEMA,
    "agent": {
      "system_prompt": (
        {
          "file": system_prompt,
          "scope": "chats_started_while_installed",
          "activation": "chat_start",
        }
        if system_prompt else None
      ),
      "skills": sorted(set(manifest.get("skills") or [])),
      "embeds_agent": bool(manifest.get("embeds_agent", False)),
      # Complete declarations, not just names: the reviewed contract is what
      # agent runs list, so an update that rewords a tool is visible in review.
      "tools": deepcopy(list(manifest.get("tools") or [])),
    },
    "data": {
      "chat_logs": {
        "requested": requested_logs,
        "effective": effective_logs,
        "redaction": "structural" if effective_logs != "none" else "none",
      },
      "filesystem_api": bool(perms.get("filesystem_access", False)),
      "shared_memory": perms.get("shared_memory", "none"),
      "cross_app_access": perms.get("cross_app_access", "none"),
      "share_with_apps": perms.get("share_with_apps", "none"),
      "manage_apps": bool(perms.get("manage_apps", False)),
      "manage_skills": bool(perms.get("manage_skills", False)),
      "github_access": bool(perms.get("github_access", False)),
      "github_connect": bool(perms.get("github_connect", False)),
      "connections_manage": bool(perms.get("connections_manage", False)),
      "connect_manage": bool(perms.get("connect_manage", False)),
      "identity_manage": bool(perms.get("identity_manage", False)),
      "credits_manage": bool(perms.get("credits_manage", False)),
      "railway_manage": bool(perms.get("railway_manage", False)),
      "channels_manage": bool(perms.get("channels_manage", False)),
      "store_review": bool(perms.get("store_review", False)),
      "helper_activity_read": bool(perms.get("helper_activity_read", False)),
      "use_devices": bool(perms.get("use_devices", False)),
      "location_history_read": bool(perms.get("location_history_read", False)),
    },
    "background": (
      {
        "job": job,
        "mode": "scheduled" if cron else "on_demand",
        "cron": cron,
        "user_configurable": bool(schedule.get("user_configurable", False)),
        "initialize_on_install": bool(schedule.get("initialize_on_install", False)),
      }
      if job else None
    ),
    "offline": {
      "capable": bool(manifest.get("offline_capable", False)),
      "contract": manifest.get("offline") or None,
    },
    "runtime": normalize_runtime_capabilities(manifest),
    "public": normalize_public_access(manifest),
  }
  contributes = app_contributions.normalize(manifest)
  if contributes is not None:
    contract["contributes"] = contributes
  if perms.get("spend_credits"):
    contract["data"]["spend_credits"] = sorted(perms["spend_credits"])
  if perms.get("check_credits_charges"):
    contract["data"]["check_credits_charges"] = sorted(perms["check_credits_charges"])
  if manifest.get("agent") is not None:
    # Present only when declared, so the contracts (and digests) of apps that
    # declare no access scope are unchanged. See app.agent_roles.
    from app.agent_roles import normalize_declaration
    contract["agent"]["access"] = normalize_declaration(manifest["agent"])
  service = manifest.get("service")
  if isinstance(manifest.get("model_provider"), dict):
    # Freeze the reviewed declaration; editable source is never consulted by
    # the model picker or a running agent.
    contract["model_provider"] = deepcopy(manifest["model_provider"])
  setup = {
    key: list(items) for key, items in (manifest.get("setup") or {}).items() if items
  }
  if setup:
    # Present only when declared, so other apps keep their review digest.
    contract["setup"] = setup
  if isinstance(service, dict):
    accepted_service = {
      "id": service.get("id", manifest.get("id")),
      "entry": service["entry"],
      "access": service.get("access", "self"),
      "protocol": "json-v1",
      "max_request_bytes": service.get("max_bytes", SERVICE_REQUEST_MAX_BYTES),
      "max_response_bytes": service.get("max_bytes", SERVICE_REQUEST_MAX_BYTES),
    }
    aliases = list(service.get("aliases") or [])
    if aliases:
      accepted_service["aliases"] = aliases
    if "public_requests_per_minute" in service:
      accepted_service["public_requests_per_minute"] = service["public_requests_per_minute"]
    # Omitted when empty so services without route ceilings keep their
    # existing review digest. A sorted list, not a path-keyed object, so
    # update review compares it as one value instead of splitting slashes.
    route_limits = sorted(
      (
        {
          "method": limit["method"],
          "path": limit["path"],
          "max_request_bytes": limit["max_bytes"],
          "max_response_bytes": limit["max_bytes"],
        }
        for limit in service.get("route_limits") or []
      ),
      key=lambda limit: (limit["path"], limit["method"]),
    )
    if route_limits:
      accepted_service["route_limits"] = route_limits
    contract["service"] = accepted_service
  return contract


def runtime_declaration_from_contract(
  contract: dict[str, Any] | None,
) -> dict[str, Any]:
  """Recover the author-controlled part of a normalized runtime contract.

  Normalized contracts contain host copy and lifecycle metadata in addition to
  the declaration.  Local app metadata updates must not feed that host-owned
  material back through the public declaration parser, so retain only the
  version, reason, and reviewed limits.
  """
  runtime = contract.get("runtime", {}) if isinstance(contract, dict) else {}
  if not isinstance(runtime, dict):
    return {}
  declaration: dict[str, Any] = {}
  for capability_id, value in runtime.items():
    if not isinstance(value, dict):
      continue
    declaration[capability_id] = {
      "version": value.get("version"),
      "reason": value.get("reason"),
      "limits": dict(value.get("limits") or {}),
    }
    if isinstance(value.get("origins"), list):
      origins = list(value["origins"])
      if capability_id == NETWORK_DIRECT_CAPABILITY:
        # A stored grant whose origin list no longer validates (a refused site,
        # duplicates, an empty or oversized list) already reaches no header:
        # direct_network_origins checks the same whole list. Rebuilding drops
        # it the same way rather than failing every later edit; re-applying
        # restores it.
        try:
          _normalize_direct_origins(capability_id, origins)
        except ValueError:
          del declaration[capability_id]
          continue
      declaration[capability_id]["origins"] = origins
  # A grant's origins stored under another key are the manifest's `origins`
  # again when the declaration is rebuilt.
  cache_origins = _granted_origins(contract, DEVICE_ASSET_CAPABILITY, _ASSET_ORIGINS_KEY)
  if cache_origins and DEVICE_ASSET_CAPABILITY in declaration:
    declaration[DEVICE_ASSET_CAPABILITY]["origins"] = cache_origins
  return declaration


def _granted_origins(
  contract: dict[str, Any] | None, capability_id: str, key: str = "origins",
) -> list[str]:
  """The HTTPS origins a contract's grant for ``capability_id`` names under
  ``key``, if any."""
  runtime = contract.get("runtime") if isinstance(contract, dict) else None
  grant = runtime.get(capability_id) if isinstance(runtime, dict) else None
  if not isinstance(grant, dict) or grant.get("version") != 1:
    return []
  origins = grant.get(key)
  if not isinstance(origins, list):
    return []
  # Re-validate: a stored contract is data, and this feeds a CSP header or the
  # device-asset relay's host check.
  try:
    return _normalize_direct_origins(capability_id, origins)
  except ValueError:
    return []


def direct_network_origins(contract: dict[str, Any] | None) -> list[str]:
  """The outside origins a contract's ``network.direct`` grant names, if any."""
  return _granted_origins(contract, NETWORK_DIRECT_CAPABILITY)


def named_asset_origins(contract: dict[str, Any] | None) -> list[str]:
  """The download sites a contract's asset grant names itself, if any."""
  return _granted_origins(contract, DEVICE_ASSET_CAPABILITY, _ASSET_ORIGINS_KEY)


def device_asset_origins(contract: dict[str, Any] | None) -> list[str]:
  """The origins the device-asset relay may fetch for this contract's app.

  A grant that names none falls back to its reviewed ``network.direct``
  sites, read here rather than copied into the contract; with neither,
  nothing is reachable.
  """
  return named_asset_origins(contract) or direct_network_origins(contract)


def agent_tools_from_contract(contract: dict[str, Any] | None) -> list[dict[str, Any]]:
  """Return the reviewed agent-tool declarations from an accepted contract."""
  agent = contract.get("agent") if isinstance(contract, dict) else None
  tools = agent.get("tools") if isinstance(agent, dict) else None
  if not isinstance(tools, list):
    return []
  return [deepcopy(tool) for tool in tools if isinstance(tool, dict)]


def contract_from_app_state(
  app: Any,
  *,
  capabilities: dict[str, Any] | None = None,
  public_access: dict[str, Any] | None = None,
  contract_permissions: dict[str, Any] | None = None,
  service: dict[str, Any] | None | object = _PRESERVE_ACCEPTED,
  tools: list[dict[str, Any]] | None = None,
  model_provider: dict[str, Any] | None | object = _PRESERVE_ACCEPTED,
  agent_access: dict[str, Any] | None | object = _PRESERVE_ACCEPTED,
  setup: dict[str, Any] | None | object = _PRESERVE_ACCEPTED,
  contributes: dict[str, Any] | None | object = _PRESERVE_ACCEPTED,
) -> dict[str, Any]:
  """Build an accurate contract for an owner-authored local app.

  Store installs derive their complete contract from the reviewed manifest.
  Local apps are created and edited directly by their owner, so their durable
  database state is authoritative for server permissions while ``mobius.json``
  is authoritative for host-mediated runtime capabilities — including a
  vault-key model provider, which reaches no turn until the owner approves its
  key request in Settings › Keys.
  """
  if capabilities is None:
    capabilities = runtime_declaration_from_contract(
      getattr(app, "capability_contract", None),
    )
  if public_access is None:
    public_access = public_access_declaration_from_contract(
      getattr(app, "capability_contract", None),
    )
  if tools is None:
    tools = agent_tools_from_contract(getattr(app, "capability_contract", None))
  # Contract-only grants have no App column. An explicit mapping (manifest
  # apply) is authoritative; otherwise keep what the stored contract accepted.
  contract_grants = contract_permissions
  if contract_grants is None:
    stored = getattr(app, "capability_contract", None)
    stored_data = stored.get("data") if isinstance(stored, dict) else None
    contract_grants = stored_data if isinstance(stored_data, dict) else {}
  manifest = {
    "system_prompt": getattr(app, "system_prompt_file", None),
    "embeds_agent": bool(getattr(app, "embeds_agent", False)),
    "permissions": {
      "chat_log_access": getattr(app, "chat_log_access", "none"),
      "filesystem_access": bool(getattr(app, "filesystem_access", False)),
      "cross_app_access": getattr(app, "cross_app_access", "none"),
      "share_with_apps": getattr(app, "share_with_apps", "none"),
      "manage_apps": bool(getattr(app, "manage_apps", False)),
      "manage_skills": bool(getattr(app, "manage_skills", False)),
      "github_access": bool(getattr(app, "github_access", False)),
      "github_connect": bool(getattr(app, "github_connect", False)),
      "connections_manage": bool(getattr(app, "connections_manage", False)),
      "connect_manage": bool(getattr(app, "connect_manage", False)),
      # Manifest apply passes an explicit mapping: omission revokes. An
      # unrelated row projection (no mapping, e.g. a PATCH of pinned or
      # chat_log_access) retains every contract-only grant the owner accepted.
      "identity_manage": bool(contract_grants.get("identity_manage", False)),
      "credits_manage": bool(contract_grants.get("credits_manage", False)),
      "railway_manage": bool(contract_grants.get("railway_manage", False)),
      "channels_manage": bool(contract_grants.get("channels_manage", False)),
      "store_review": bool(contract_grants.get("store_review", False)),
      "helper_activity_read": bool(
        contract_grants.get("helper_activity_read", False)
      ),
      "use_devices": bool(contract_grants.get("use_devices", False)),
      "location_history_read": bool(
        contract_grants.get("location_history_read", False)
      ),
      "spend_credits": contract_grants.get("spend_credits", []),
      "check_credits_charges": contract_grants.get("check_credits_charges", []),
    },
    "offline_capable": bool(getattr(app, "offline_capable", False)),
    "offline": getattr(app, "offline_contract", None),
    "capabilities": capabilities,
    "public_access": public_access,
    "tools": tools,
  }
  accepted_transfer: dict[str, Any] | None = None
  if service is _PRESERVE_ACCEPTED and isinstance(
    getattr(app, "capability_contract", None), dict,
  ):
    accepted_service = app.capability_contract.get("service")
    if isinstance(accepted_service, dict):
      service = {
        "id": accepted_service.get("id"),
        "entry": accepted_service.get("entry"),
        "access": accepted_service.get("access", "self"),
      }
      if accepted_service.get("aliases"):
        service["aliases"] = list(accepted_service["aliases"])
      if "public_requests_per_minute" in accepted_service:
        service["public_requests_per_minute"] = accepted_service["public_requests_per_minute"]
      # Re-deriving transfer limits through manifest form could repair a
      # grant the runtime refuses (re-enabling a disabled service) or drop a
      # reviewed route ceiling (widening that route to the whole grant). Keep
      # each accepted field verbatim, including an absent legacy whole grant
      # and its 8 MiB default, so the runtime reads exactly what was accepted.
      accepted_transfer = {
        key: deepcopy(accepted_service[key])
        for key in _TRANSFER_LIMIT_FIELDS if key in accepted_service
      }
  if isinstance(service, dict):
    manifest["service"] = service
  if model_provider is _PRESERVE_ACCEPTED:
    accepted = getattr(app, "capability_contract", None)
    model_provider = accepted.get("model_provider") if isinstance(accepted, dict) else None
  if isinstance(model_provider, dict):
    manifest["model_provider"] = model_provider
  if agent_access is _PRESERVE_ACCEPTED:
    accepted = getattr(app, "capability_contract", None)
    accepted_agent = accepted.get("agent") if isinstance(accepted, dict) else None
    agent_access = (
      accepted_agent.get("access") if isinstance(accepted_agent, dict) else None
    )
  if isinstance(agent_access, dict):
    manifest["agent"] = agent_access
  if setup is _PRESERVE_ACCEPTED:
    accepted = getattr(app, "capability_contract", None)
    setup = accepted.get("setup") if isinstance(accepted, dict) else None
  if isinstance(setup, dict):
    manifest["setup"] = setup
  contract = contract_from_manifest(manifest)
  if contributes is _PRESERVE_ACCEPTED:
    accepted = getattr(app, "capability_contract", None)
    contributes = accepted.get("contributes") if isinstance(accepted, dict) else None
  if isinstance(contributes, dict):
    contract["contributes"] = deepcopy(contributes)
  if accepted_transfer is not None:
    for key in _TRANSFER_LIMIT_FIELDS:
      contract["service"].pop(key, None)
    contract["service"].update(accepted_transfer)
  return contract


def contract_with_chat_log_access(
  contract: dict[str, Any] | None,
  access: str,
) -> dict[str, Any] | None:
  """Update only the accepted chat-log scope in a reviewed contract.

  Store contracts contain package-owned facts (skills, background work,
  runtime limits, and more) that an owner permission change must preserve.
  Rebuilding one from the App row would silently discard those facts.  This
  narrow immutable projection keeps the complete reviewed contract intact
  while recording the owner's explicit requested/effective scope choice.
  """
  if not isinstance(contract, dict):
    return None
  updated = deepcopy(contract)
  data = updated.get("data")
  if not isinstance(data, dict):
    data = {}
    updated["data"] = data
  chat_logs = data.get("chat_logs")
  if not isinstance(chat_logs, dict):
    chat_logs = {}
    data["chat_logs"] = chat_logs
  chat_logs["requested"] = access
  chat_logs["effective"] = access
  chat_logs["redaction"] = "structural" if access != "none" else "none"
  return updated


def contract_with_runtime_capabilities(
  contract: dict[str, Any] | None,
  manifest: dict[str, Any],
) -> dict[str, Any] | None:
  """Replace only the runtime capabilities in a reviewed contract.

  Store-installed apps keep package-owned background, data, agent, and offline
  facts when an owner explicitly accepts capabilities from a local source
  revision.  The caller binds that acceptance to a digest; this projection
  merely owns the narrow immutable replacement.
  """
  if not isinstance(contract, dict):
    return None
  updated = deepcopy(contract)
  updated["runtime"] = normalize_runtime_capabilities(manifest)
  return updated


def canonical_contract_json(contract: dict[str, Any]) -> str:
  return json.dumps(
    contract, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
  )


def capability_digest(contract: dict[str, Any]) -> str:
  return hashlib.sha256(canonical_contract_json(contract).encode("utf-8")).hexdigest()


def access_review_digest(contract: dict[str, Any], *, project_builders: bool) -> str:
  """The digest an install or update review binds to.

  Shipping ``project_templates`` asks for the critical ``project_builders``
  access row, but templates are not part of the contract, so the contract
  digest alone would let a manifest gain that row after review. Without
  templates this is exactly ``capability_digest(contract)``, so reviews of
  every other manifest keep their digest.
  """
  if not project_builders:
    return capability_digest(contract)
  return capability_digest({"contract": contract, "project_builders": True})


def contract_and_digest(manifest: dict[str, Any]) -> tuple[dict[str, Any], str]:
  contract = contract_from_manifest(manifest)
  return contract, access_review_digest(
    contract, project_builders=bool(manifest.get("project_templates")),
  )


def _semantic_contract(contract: dict[str, Any]) -> dict[str, Any]:
  """Project a contract onto what it grants, for access comparison.

  Older accepted contracts omit capabilities that did not exist at the time.
  Omission has always meant no grant; it must compare equal to the explicit
  ``false``/empty representation emitted by the current schema.  This is a
  comparison projection only: stored receipts and their review digests remain
  immutable evidence of what the owner accepted.
  """
  normalized = deepcopy(contract)
  normalized.pop("schema", None)
  normalized.pop("offline", None)
  # Buttons and frames the app adds to Möbius's screens reach nothing its other
  # grants do not, and it gets what a button is on only when the owner uses it.
  normalized.pop("contributes", None)

  data = normalized.get("data")
  chat_logs = data.get("chat_logs") if isinstance(data, dict) else None
  if isinstance(chat_logs, dict):
    # Redaction is derived from effective access, not an independent grant.
    chat_logs.pop("redaction", None)

  provider = normalized.get("model_provider")
  if isinstance(provider, dict):
    # Access is where requests go and how they authenticate. The provider's
    # label, model catalog, and default model describe what it offers; the
    # frozen contract still carries them for the model picker.
    normalized["model_provider"] = {
      key: provider[key]
      for key in ("base_url", "transport", "secret_name")
      if key in provider
    }
    if "secret_name" in provider:
      # An app-secret provider that omits its protocol has always meant Responses.
      normalized["model_provider"]["protocol"] = provider.get("protocol", "responses")

  public = normalized.get("public")
  if isinstance(public, dict) and "storage" in public:
    public["storage"] = storage_grant(public.get("storage"))

  # Compare the sites asset downloads may reach, not just the ones the grant
  # names: dropping an explicit list falls back to `network.direct`'s sites,
  # which can be wider.
  runtime = normalized.get("runtime")
  cache = runtime.get(DEVICE_ASSET_CAPABILITY) if isinstance(runtime, dict) else None
  if isinstance(cache, dict):
    cache[_ASSET_ORIGINS_KEY] = device_asset_origins(normalized)

  def prune_closed(value: Any) -> Any:
    if isinstance(value, dict):
      kept = {
        key: child
        for key, item in value.items()
        if (child := prune_closed(item)) is not None
      }
      return kept or None
    if value is False or value is None or value == []:
      return None
    return value

  return prune_closed(normalized) or {}


def diff_contracts(
  installed: dict[str, Any] | None,
  candidate: dict[str, Any],
) -> dict[str, list[str] | bool]:
  """Return stable changed capability paths for update review.

  Values are compared at leaf paths.  The UI owns copy; the backend reports
  precise semantic changes and a fail-closed ``widens`` decision for the
  update-review gate, including when the prior contract is unavailable.
  """
  if not isinstance(installed, dict):
    return {
      "unknown_previous": True, "widens": True,
      "added": [], "removed": [], "changed": [],
    }

  def leaves(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
      out: dict[str, Any] = {}
      for key in sorted(value):
        path = f"{prefix}.{key}" if prefix else key
        out.update(leaves(value[key], path))
      return out
    if isinstance(value, list):
      return {prefix: value}
    return {prefix: value}

  before = leaves(_semantic_contract(installed))
  after = leaves(_semantic_contract(candidate))
  added = sorted(k for k in after.keys() - before.keys())
  removed = sorted(k for k in before.keys() - after.keys())
  changed = sorted(
    k for k in before.keys() & after.keys()
    if before[k] != after[k] or (
      # Python equates 1, True and 1.0; only the integer is a valid ceiling.
      k in _EXACT_CEILING_PATHS and _exact_json(before[k]) != _exact_json(after[k])
    )
  )
  paths = [*added, *removed, *changed]
  widens = any(
    _widens(path, before.get(path), after.get(path), after)
    for path in paths if not path.startswith("agent.access.")
  ) or (
    any(path.startswith("agent.access.") for path in paths)
    and _agent_role_widens(installed, candidate)
  ) or (
    # Transfer limits the runtime refuses disable the service, so they cannot
    # be ranked against anything, even when they compare equal or pruning made
    # them look absent. While the service stays granted, either side being
    # unreadable needs review. "Granted" is the same semantic test as complete
    # revocation in _widens: an omitted or all-closed service has no leaf.
    any(key.startswith("service.") for key in after)
    and (_unreadable_transfer_limits(installed) or _unreadable_transfer_limits(candidate))
  )
  return {
    "unknown_previous": False,
    "widens": widens,
    "added": added,
    "removed": removed,
    "changed": changed,
  }


def earlier_review_covers(
  reviewed_digest: str,
  *,
  reviewed: dict[str, Any] | None,
  reviewed_project_builders: bool,
  candidate: dict[str, Any],
  candidate_project_builders: bool,
) -> bool:
  """Whether a review whose digest no longer matches still covers ``candidate``.

  A review digest hashes the contract as the release that showed it serialized
  it. A later release that spells out capabilities added since (as explicit
  no-grants) changes that hash without changing what the app may do, which
  would otherwise strand every review taken before it, such as a parked
  update's. A digest can be recognised but never inverted: ``reviewed`` is a
  claimed reviewed contract (the one a pending-update receipt saved, or the
  app's accepted contract), and it counts only when it is exactly what the
  digest hashes and the candidate grants exactly that access.
  """
  if (
    not isinstance(reviewed, dict)
    or reviewed_project_builders != candidate_project_builders
    or access_review_digest(
      reviewed, project_builders=reviewed_project_builders,
    ) != reviewed_digest
  ):
    return False
  difference = diff_contracts(reviewed, candidate)
  return not (
    difference["widens"]
    or any(difference[key] for key in ("added", "removed", "changed"))
  )


def _agent_role_widens(installed: dict[str, Any], candidate: dict[str, Any]) -> bool:
  """Whether the app's agents reach more. Dropping the scope is full access; its
  reason is explanatory copy and grants nothing."""
  from app.agent_roles import role_from_contract

  old, new = role_from_contract(installed), role_from_contract(candidate)
  return old is None or new is None or not old.covers(new)


# Only these known contract paths have ordered grants. An unfamiliar field is
# reviewable even if it happens to reuse one of the same string values.
_ACCESS_RANKS = {
  "data.cross_app_access": ("none", "read", "write"),
  "data.share_with_apps": ("none", "read", "write"),
  "data.shared_memory": ("none", "read", "write"),
  "data.chat_logs.requested": ("none", "summary", "summary_with_deleted"),
  "data.chat_logs.effective": ("none", "summary", "summary_with_deleted"),
}

_BOOLEAN_GRANTS = {
  "agent.embeds_agent", "data.filesystem_api", "data.manage_apps",
  "data.manage_skills", "data.github_access", "data.github_connect",
  "data.connections_manage", "data.connect_manage", "data.identity_manage",
  "data.credits_manage", "data.railway_manage", "data.channels_manage",
  "data.store_review", "data.helper_activity_read", "data.use_devices",
  "data.location_history_read", "public.storage.read",
}

_LIST_GRANTS = {
  "agent.skills", "agent.tools", "data.spend_credits",
  "data.check_credits_charges", "public.network", "setup.steps", "setup.apt",
}


_ROUTE_LIMITS_PATH = "service.route_limits"
# The accepted service fields the runtime reads to bound every exchange.
_TRANSFER_LIMIT_FIELDS = ("max_request_bytes", "max_response_bytes", "route_limits")
_TRANSFER_LIMIT_PATHS = {f"service.{field}" for field in _TRANSFER_LIMIT_FIELDS}
# Integer ceilings review compares by exact JSON, so 60 and 60.0 differ.
_EXACT_CEILING_PATHS = _TRANSFER_LIMIT_PATHS | {"service.public_requests_per_minute"}


def _exact_json(value: Any) -> str:
  return json.dumps(value, sort_keys=True, separators=(",", ":"), default=repr)


def _unreadable_transfer_limits(contract: dict[str, Any]) -> bool:
  """Whether a stored service carries transfer limits the runtime would refuse.

  The same shared readings the runtime enforces: the whole per-direction
  grant (absent fields are the legacy 8 MiB default), then route ceilings
  bounded by it, where absence and an empty list mean no ceilings. The
  runtime disables a service when either is not exactly well formed, so such
  a service is never ranked as narrower than one it actually serves.
  """
  service = contract.get("service")
  if not isinstance(service, dict):
    return False
  ceiling = accepted_service_max_bytes(service)
  return ceiling is None or accepted_service_route_limits(
    service.get("route_limits", []), ceiling,
  ) is None


def _route_ceilings(value: Any) -> dict[tuple[str, str], int] | None:
  """Accepted route ceilings by (method, path), or None when malformed.

  A pruned (absent or empty) list has no ceilings. Everything else must pass
  the same reading the runtime enforces, so a shape it would refuse is never
  ranked as a narrower grant.
  """
  return {} if value is None else accepted_service_route_limits(value)


def _route_limits_widen(before: Any, after: Any) -> bool:
  """Whether a service that stays granted loses or raises a route ceiling.

  A route ceiling only narrows its service's whole grant, so introducing or
  lowering one narrows. Removing or renaming one returns that route to the
  whole grant and raising one enlarges it; both need review, as does any
  shape this cannot read.
  """
  old, new = _route_ceilings(before), _route_ceilings(after)
  if old is None or new is None:
    return True
  return any(key not in new or new[key] > ceiling for key, ceiling in old.items())


def _widens(path: str, before: Any, after: Any, after_leaves: dict) -> bool:
  """Whether one semantic leaf change grants the app more than it had.

  Update review asks the owner only for widening changes, so anything this
  cannot rank is treated as widening. Closed values are already pruned, so a
  missing leaf means "no grant" — except a limit, where a missing leaf means
  "no ceiling" while its capability is still granted.
  """
  ranks = _ACCESS_RANKS.get(path)
  if ranks:
    old = "none" if before is None else before
    new = "none" if after is None else after
    return old not in ranks or new not in ranks or ranks.index(new) > ranks.index(old)
  if path in _BOOLEAN_GRANTS:
    return not (before is True and after is None)
  if path in _LIST_GRANTS:
    if after is None:
      return not isinstance(before, list)
    if before is None:
      return True
    return not isinstance(before, list) or not isinstance(after, list) or any(
      item not in before for item in after
    )
  if path in {"service.max_request_bytes", "service.max_response_bytes"}:
    if not any(key.startswith("service.") for key in after_leaves):
      return False  # Complete revocation cannot restore a transfer allowance.
    # Service transfer is a reviewed ceiling, not an unordered declaration.
    # A legacy accepted service without these fields had the 8 MiB default.
    old = SERVICE_REQUEST_MAX_BYTES if before is None else before
    new = SERVICE_REQUEST_MAX_BYTES if after is None else after
    return type(old) is not int or type(new) is not int or new > old
  if path == "service.public_requests_per_minute":
    if not any(key.startswith("service.") for key in after_leaves):
      return False  # Complete revocation cannot restore a request allowance.
    # A public allowance is a reviewed ceiling; omitted means the default.
    old = PUBLIC_SERVICE_REQUESTS_PER_MINUTE if before is None else before
    new = PUBLIC_SERVICE_REQUESTS_PER_MINUTE if after is None else after
    return type(old) is not int or type(new) is not int or new > old
  if path == _ROUTE_LIMITS_PATH:
    if not any(key.startswith("service.") for key in after_leaves):
      return False  # Complete revocation cannot restore a route allowance.
    return _route_limits_widen(before, after)
  for capability_id, definition in RUNTIME_CAPABILITY_DEFINITIONS.items():
    prefix = f"runtime.{capability_id}."
    if not path.startswith(prefix):
      continue
    if not any(key.startswith(prefix) for key in after_leaves):
      return False  # The entire capability was revoked.
    suffix = path.removeprefix(prefix)
    if suffix == "reason":
      return False  # Explanatory copy grants no additional access.
    if suffix == definition.get("origins_key", "origins"):
      # Dropping a site narrows the grant, down to none (media.call may name no
      # call server); any new site widens it.
      if after is None or after == []:
        return False
      return not isinstance(before, list) or not isinstance(after, list) or any(
        item not in before for item in after
      )
    limit_key = suffix.removeprefix("limits.")
    if suffix.startswith("limits.") and limit_key in definition["hard_limits"]:
      if after is None:
        return True  # Removed ceiling on a still-granted capability.
      if before is None:
        return False  # New ceiling.
      if type(before) in (int, float) and type(after) in (int, float):
        return after > before
    return True
  if path == "public.storage.write_prefix" and after is None:
    return False
  if after is None and path.startswith(("background.", "service.")):
    group = path.split(".", 1)[0]
    return any(key.startswith(f"{group}.") for key in after_leaves)
  return True


PASSIVE_BLOCK_CAPABILITY = "chat.blocks.passive"
PASSIVE_ASK_CAPABILITY = "chat.blocks.ask"


class _RuntimeManifestUnavailable(Exception):
  """The frozen runtime tree is absent; never cache that answer."""


@lru_cache(maxsize=512)
def _applied_block_admission(
  app_id: int, runtime_revision: str, compiled_path: str,
) -> tuple[str | None, frozenset[str]]:
  """Digest of one immutable (runtime revision, compiled bundle) pair, and
  which ways of running in a chat block that revision declares.

  Both inputs are content addressed, so the answer can never change for this
  key: a new Apply produces a new revision and bundle name. The editable source
  manifest is never consulted, and a missing runtime cache is not rebuilt from
  a serializer; it simply stays unadmitted until the frame is next served.
  """
  from app.applied_app_runtime import AppliedRuntimeUnavailable, runtime_parent
  from app.compiler import app_bundle_digest

  digest = app_bundle_digest(app_id, compiled_path)
  if digest is None:
    return None, frozenset()
  try:
    root = runtime_parent(app_id) / runtime_revision
    if not root.is_dir():
      raise _RuntimeManifestUnavailable
    manifest_path = root / "mobius.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
      return None, frozenset()
    with manifest_path.open("rb") as handle:
      raw = handle.read(MANIFEST_MAX_BYTES + 1)
    if len(raw) > MANIFEST_MAX_BYTES:
      return None, frozenset()
    manifest = json.loads(raw)
    runtime = normalize_runtime_capabilities(manifest)
    components = app_contributions.normalize(manifest)
  except (AppliedRuntimeUnavailable, OSError) as exc:
    raise _RuntimeManifestUnavailable from exc
  except (ValueError, TypeError, AttributeError):
    return None, frozenset()
  declared = {
    name for name in (PASSIVE_BLOCK_CAPABILITY, PASSIVE_ASK_CAPABILITY)
    if runtime.get(name, {}).get("version") == 1
  }
  if _has_frame_component(components):
    declared.add(FRAME_COMPONENTS)
  return digest, frozenset(declared)


# How a chat block may run an app, beside the runtime capabilities above.
FRAME_COMPONENTS = "contributes.frame"


def _has_frame_component(contributes: dict[str, Any] | None) -> bool:
  return bool((contributes or {}).get("components"))


def _granted(app: Any, name: str) -> bool:
  contract = getattr(app, "capability_contract", None)
  if name == FRAME_COMPONENTS:
    return _has_frame_component(app_contributions.from_contract(contract))
  runtime = contract.get("runtime") if isinstance(contract, dict) else None
  grant = runtime.get(name) if isinstance(runtime, dict) else None
  return isinstance(grant, dict) and type(grant.get("version")) is int and grant["version"] == 1


def _block_admission(app: Any) -> tuple[str | None, frozenset[str]]:
  """The bundle a chat block may run for this app, and in which ways: both the
  owner's live grant and the applied revision's own declaration are needed."""
  revision = getattr(app, "runtime_revision", None)
  compiled = getattr(app, "compiled_path", None)
  wanted = {
    name for name in (PASSIVE_BLOCK_CAPABILITY, PASSIVE_ASK_CAPABILITY, FRAME_COMPONENTS)
    if _granted(app, name)
  }
  if not wanted or not isinstance(revision, str) \
      or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) \
      or not isinstance(compiled, str) or not compiled:
    return None, frozenset()
  try:
    digest, declared = _applied_block_admission(int(app.id), revision, compiled)
  except _RuntimeManifestUnavailable:
    return None, frozenset()
  allowed = declared & wanted
  if PASSIVE_BLOCK_CAPABILITY not in allowed:
    allowed -= {PASSIVE_ASK_CAPABILITY}
  return (digest, allowed) if allowed else (None, frozenset())


def block_module_digest(app: Any) -> str | None:
  """The compiled code a chat block's frame may run, or None for none.

  Local Store capability acceptance may precede source Apply, so neither that
  acceptance nor the editable manifest alone proves the served revision opted
  in. Require the owner's live grant (read on every call, so revocation is
  immediate) and the immutable applied declaration, and return the compiled
  content address the frame verifies before evaluating module bytes.
  """
  return _block_admission(app)[0]


def passive_block_module_digest(app: Any) -> str | None:
  """Admit passive execution (``chat.blocks.passive``) of that bundle."""
  digest, allowed = _block_admission(app)
  return digest if PASSIVE_BLOCK_CAPABILITY in allowed else None


def passive_block_ask(app: Any) -> bool:
  """Admit host-drawn asks on this app's passive blocks."""
  return PASSIVE_ASK_CAPABILITY in _block_admission(app)[1]


def frame_component_digest(app: Any) -> str | None:
  """Admit the app's own frame components (``app_contributions``)."""
  digest, allowed = _block_admission(app)
  return digest if FRAME_COMPONENTS in allowed else None
