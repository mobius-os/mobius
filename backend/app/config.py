"""Application settings loaded from environment variables.

Served from the editable platform checkout. main.py imports this at module load;
if a local edit breaks it, normal boot falls back to the baked platform and
preserves the checkout for operator repair.

Use /data/shared/agent-settings.json for per-instance settings that do not need
code changes. Source edits require a restart and should be committed in the
platform checkout for rollback.
"""

import json
import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse, urlunsplit

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


log = logging.getLogger("mobius.config")


def _read_build_info() -> dict:
  """Reads optional Docker-baked build metadata.

  deploy-prod.sh still passes BUILD_SHA/BUILD_DATE directly. Managed Docker
  builders (Railway) may expose their own build args without our compose
  wrapper, so the Dockerfile also writes a tiny fallback JSON file.
  """
  path = Path(os.environ.get("MOBIUS_BUILD_INFO_PATH", "/app/build-info.json"))
  try:
    data = json.loads(path.read_text(encoding="utf-8"))
  except Exception:
    return {}
  return data if isinstance(data, dict) else {}


def _validated_origin(value: str, setting_name: str) -> str:
  """Return a normalized HTTPS origin (HTTP is allowed only on loopback)."""
  normalized = value.strip().rstrip("/")
  parsed = urlparse(normalized)
  is_local_http = (
    parsed.scheme == "http"
    and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
  )
  try:
    parsed.port
  except ValueError as exc:
    raise ValueError(f"{setting_name} must be an HTTPS origin.") from exc
  if (
    (parsed.scheme != "https" and not is_local_http)
    or not parsed.hostname
    or parsed.username is not None
    or parsed.password is not None
    or parsed.path not in {"", "/"}
    or parsed.params
    or parsed.query
    or parsed.fragment
  ):
    raise ValueError(f"{setting_name} must be an HTTPS origin.")
  return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), "", "", ""))


def _persisted_secret_key() -> str:
  """The key the entrypoint persists, for processes started without it.

  The server withholds SECRET_KEY from its children's environment (see
  withhold_server_secrets_from_children), so a Möbius process started by the
  server or an agent reads the same persisted key the entrypoint uses. Empty
  when absent, which the length validator reports.
  """
  path = Path(os.environ.get("DATA_DIR", "/data")) / ".secret-key"
  try:
    return path.read_text().strip()
  except OSError:
    return ""


class Settings(BaseSettings):
  """Application settings."""

  secret_key: str = Field(default_factory=_persisted_secret_key)
  domain: str = "localhost"
  database_url: str = "sqlite:////data/db/ultimate.db"
  data_dir: str = "/data"
  # Root the owner-facing /api/fs viewer is confined to (reads). Empty falls
  # back to data_dir; ships narrow (`/data`) and can widen later without code.
  # Writes are always pinned to data_dir regardless (the mobius process can
  # only write /data).
  fs_view_root: str = ""
  frontend_origin: str = "http://localhost:5173"
  api_base_url: str = f"http://localhost:{os.environ.get('PORT', '8000')}"
  # Git commit the running image was built from, baked at `docker build` time
  # via the BUILD_SHA build-arg (Dockerfile + deploy-prod.sh). "unknown" for a
  # local `docker compose up` that didn't pass it. Surfaced at GET /api/version
  # so a deploy can verify the SERVED backend matches the intended commit.
  build_sha: str = "unknown"
  # Commit date (YYYY-MM-DD) of build_sha, baked via the BUILD_DATE build-arg.
  # Surfaced at GET /api/version so Settings can show "version · date".
  build_date: str = "unknown"

  # GitHub OAuth app client id (env GITHUB_OAUTH_CLIENT_ID) for the device
  # flow in routes/github_access.py. Device flow needs only the client id — no
  # secret — and a client id is public by design, so the Möbius OAuth
  # app's id ships as the default: every instance gets one-tap GitHub
  # sign-in out of the box. Self-hosters can point at their own OAuth app
  # via the env var; empty disables the device flow (classic-PAT connect
  # still works). GitHub caps device-code submissions at 50/hour per
  # client id, shared across every instance using it — a future scaling
  # concern, not a today one.
  github_oauth_client_id: str = "Ov23liMpOLS6qp5YV8Vk"

  # The unprivileged app receives only managed deployment identity. Its
  # credential stays in the root-owned identity broker. When this pair is
  # absent, Möbius is an ordinary self-hosted installation and keeps the local
  # username/password setup flow.
  mobius_sso_issuer: str = ""
  mobius_sso_instance_id: str = ""
  # Authoritative account service used by ordinary self-hosted installations
  # when their owner links a mobius.you identity. Keep this independent from
  # the managed-deployment SSO issuer so the account service can move hosts
  # without a code change or an implicit coupling between the two protocols.
  mobius_account_origin: str = "https://www.mobius.you"
  # Public origin of this installation, bound into self-hosted account grants.
  # Empty derives from FRONTEND_ORIGIN when that is HTTPS or loopback HTTP.
  mobius_account_client_origin: str = ""
  # The paired credits service must explicitly support listing-bound payments.
  # This only selects that protocol; it never enables a creator market or Stripe.
  credits_listing_binding: bool = False

  model_config = SettingsConfigDict(env_file=".env")

  @model_validator(mode="after")
  def _validate_and_derive(self) -> "Settings":
    """Validates secret_key strength and derives frontend_origin from
    DOMAIN on managed platforms (Railway) or when only DOMAIN is set."""
    build_info = _read_build_info()
    if (self.build_sha or "").strip() in ("", "unknown"):
      railway_sha = (os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "").strip()
      baked_sha = str(build_info.get("sha") or "").strip()
      if railway_sha:
        self.build_sha = railway_sha
      elif baked_sha and baked_sha != "unknown":
        self.build_sha = baked_sha
    if (self.build_date or "").strip() in ("", "unknown"):
      baked_date = str(build_info.get("build_date") or "").strip()
      if baked_date and baked_date != "unknown":
        self.build_date = baked_date

    if len(self.secret_key) < 32:
      raise ValueError(
        "SECRET_KEY must be at least 32 characters long. "
        "Generate one with: "
        'python3 -c "import secrets; print(secrets.token_hex(32))"'
      )

    # Railway: auto-derive domain + origin when running on their platform.
    railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN")
    if railway_domain and self.domain == "localhost":
      self.domain = railway_domain
      self.frontend_origin = f"https://{railway_domain}"
    # Self-hosted: derive origin from domain when not explicitly set.
    elif self.domain != "localhost" and self.frontend_origin == (
      "http://localhost:5173"
    ):
      self.frontend_origin = f"https://{self.domain}"

    # Catch the common mistake of leaving DOMAIN blank.
    if self.frontend_origin in (
      "https://", "http://", "https:///", "http:///",
    ):
      raise ValueError(
        f"FRONTEND_ORIGIN is invalid (got {self.frontend_origin!r}). "
        "Set DOMAIN=your-domain.com in .env, or set FRONTEND_ORIGIN "
        "explicitly for HTTP-only deployments."
      )
    sso_values = (self.mobius_sso_issuer.strip(), self.mobius_sso_instance_id.strip())
    if any(sso_values) and not all(sso_values):
      raise ValueError(
        "MOBIUS_SSO_ISSUER and MOBIUS_SSO_INSTANCE_ID must be configured together."
      )
    if all(sso_values):
      self.mobius_sso_issuer = _validated_origin(
        sso_values[0], "MOBIUS_SSO_ISSUER",
      )
      if not re.fullmatch(r"mob_[A-Za-z0-9_-]{3,80}", sso_values[1]):
        raise ValueError("MOBIUS_SSO_INSTANCE_ID is invalid.")
      self.mobius_sso_instance_id = sso_values[1]
    self.mobius_account_origin = _validated_origin(
      self.mobius_account_origin, "MOBIUS_ACCOUNT_ORIGIN",
    )
    client_origin = self.mobius_account_client_origin.strip()
    if client_origin:
      self.mobius_account_client_origin = _validated_origin(
        client_origin, "MOBIUS_ACCOUNT_CLIENT_ORIGIN",
      )
    else:
      # Derive the cross-origin account origin without any manual setup. Prefer
      # the frontend origin (which already reflects a custom DOMAIN or the
      # Railway domain when DOMAIN was left at its default), then fall back to
      # Railway's injected public domain directly so a fresh Railway deploy can
      # link an identity even when the frontend origin was left non-HTTPS.
      # Non-loopback HTTP remains supported for an entirely local Möbius, but it
      # cannot be entrusted with a cross-origin account grant, so it resolves to
      # empty rather than being silently trusted.
      candidates = [(self.frontend_origin, "FRONTEND_ORIGIN")]
      if railway_domain:
        candidates.append(
          (f"https://{railway_domain}", "RAILWAY_PUBLIC_DOMAIN"),
        )
      self.mobius_account_client_origin = ""
      for candidate, label in candidates:
        try:
          self.mobius_account_client_origin = _validated_origin(candidate, label)
          break
        except ValueError:
          continue
    if not self.mobius_sso_enabled and not self.mobius_account_client_origin:
      log.warning(
        "New mobius.you account linking is unavailable because no safe "
        "client origin could be derived from FRONTEND_ORIGIN. Existing "
        "local sign-in and linked accounts are unaffected. Set DOMAIN to the "
        "bare public hostname, set FRONTEND_ORIGIN to the browser's HTTPS or "
        "loopback origin, or set MOBIUS_ACCOUNT_CLIENT_ORIGIN explicitly when "
        "a reverse proxy exposes a different browser origin.",
      )
    return self

  @property
  def mobius_sso_enabled(self) -> bool:
    return bool(self.mobius_sso_issuer and self.mobius_sso_instance_id)


@lru_cache
def get_settings() -> Settings:
  """Returns the cached application settings singleton."""
  # The settings read the launcher address, so the side must be settled first.
  from app.launcher_side import boot_side
  boot_side()
  return Settings()


def loopback_listener_url(path: str) -> str:
  """``path`` on this backend's own listener, reached over direct loopback.

  Agents use this for platform capabilities that must not cross a proxy.
  uvicorn binds ``${PORT:-8000}``, so PORT comes first; a loopback
  ``API_BASE_URL`` names the listener when PORT is unset. A public API_BASE_URL is a proxy, never the
  listener.
  """
  env_port = os.environ.get("PORT", "")
  try:
    # Only a numeric PORT is what uvicorn was given; anything else is ignored.
    if env_port.isdigit():
      port = int(env_port)
    else:
      parsed = urlparse(get_settings().api_base_url)
      loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
      port = (parsed.port or (443 if parsed.scheme == "https" else 80)) if loopback else 8000
  except ValueError as exc:
    raise ValueError("The configured Möbius API port is invalid.") from exc
  if not 1 <= port <= 65535:
    raise ValueError("The configured Möbius API port is invalid.")
  return f"http://127.0.0.1:{port}{path}"


# Server-only secrets the process needs exactly once, at settings load. Every
# child the server starts (agents, their commands, tools) inherits the
# server's environment — the provider SDKs merge it underneath whatever env
# Möbius passes — so a secret left in os.environ reaches every agent even when
# the agent env is built from an allowlist. SECRET_KEY signs login tokens and
# derives the keys for stored secrets; no child needs it.
SERVER_ONLY_ENV = ("SECRET_KEY",)


def withhold_server_secrets_from_children() -> None:
  """Drop server-only secrets from this process's environment once loaded.

  The cached settings keep the values in memory. A restart starts a fresh
  process from the launcher, whose environment still holds them.
  """
  get_settings()
  for name in SERVER_ONLY_ENV:
    os.environ.pop(name, None)


def import_probe_env(env: dict[str, str]) -> dict[str, str]:
  """Complete the environment of a child that only proves the source imports.

  Such a child has neither the withheld key nor, when the install pins
  SECRET_KEY in its environment, a persisted key file. It gets a valid
  placeholder instead of the real signing key.
  """
  env.setdefault("SECRET_KEY", "import-probe-placeholder-" + "0" * 32)
  return env


def agent_scratch_root() -> Path:
  """Root under which each chat gets its own agent scratch directory.

  On the data volume rather than the container's /tmp, because an overlay
  upperdir has no size of its own: statvfs there reports host capacity, no
  quota applies, and it is not a tmpfs so nothing clears it on restart.
  data_dir is a fixed-size volume, so the same bytes land against a limit
  the platform owns and can measure.

  That ceiling is shared with the database, so per-chat directories and their
  removal are what keep scratch from taking durable data down with it;
  `agent_scratch` owns that lifecycle.
  """
  return Path(get_settings().data_dir) / "agent-scratch"
