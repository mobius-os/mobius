"""Pydantic request and response schemas."""

from datetime import UTC, datetime
from pathlib import PurePath
import re
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit

from pydantic import (
  BaseModel, ConfigDict, Field, PrivateAttr, StrictBool, computed_field,
  field_validator, model_validator,
)

from app.app_badge import BadgeKind
from app.manifest_contract import (
  MAX_STORE_SCREENSHOTS,
  STORE_CATEGORY,
  STORE_LISTING_IMAGE_MAX_BYTES,
)
from app.manifest_identity import requested_manifest_source
from app.providers import (
  CLAUDE_COMPACT_WINDOW_MAX,
  CLAUDE_COMPACT_WINDOW_MIN,
  PROVIDERS,
  _model_belongs_to_other_provider,
)
from app.update_chat import UpdateAgentChoice


class SetupRequest(BaseModel):
  username: str = Field(min_length=1, max_length=64)
  # Generous enough for long passphrases while bounding accidental or hostile
  # setup payloads before password hashing work. bcrypt receives a fixed-width
  # digest, so every character remains significant.
  password: str = Field(min_length=1, max_length=1024)
  # One-time code from the server log / <data_dir>/setup-code (setup_code.py).
  setup_code: str = Field(default="", max_length=64)

  @field_validator("username", mode="before")
  @classmethod
  def normalize_username(cls, value):
    """Store the visible username, not accidental surrounding whitespace."""
    return value.strip() if isinstance(value, str) else value

  @field_validator("password")
  @classmethod
  def reject_blank_password(cls, value: str) -> str:
    if not value.strip():
      raise ValueError("Password cannot be blank.")
    return value

class SetupStatus(BaseModel):
  configured: bool
  auth_mode: Literal["local", "mobius"] = "local"


class TokenResponse(BaseModel):
  access_token: str
  token_type: str = "bearer"


class AppSourceManifest(BaseModel):
  """Fetchable manifest identity for a Store-managed installed app."""

  id: str
  url: str


class AppDistributionManifest(AppSourceManifest):
  """Install/remix handoff and the lifecycle that owns it."""

  kind: Literal["published", "source"]


class AppHostedPublication(BaseModel):
  """Owner-visible state for one exact anonymous hosted snapshot."""

  path: str
  revision: str
  published_at: datetime
  has_unpublished_changes: bool


# A one-time sign-in pass handed to a mini-app being installed to the iOS home
# screen, where the new web app gets its own empty storage container.
class InstallPassRequest(BaseModel):
  slug: str = Field(min_length=1, max_length=128)


class InstallPassResponse(BaseModel):
  install_pass: str


class InstallPassRedeemRequest(BaseModel):
  install_pass: str = Field(min_length=1, max_length=512)
  slug: str = Field(min_length=1, max_length=128)


class DesktopSignInRedeemRequest(BaseModel):
  # The opaque one-use pass the desktop app carries into the workspace window.
  # ``pass`` is a Python keyword, so the field is ``pass_`` behind that alias.
  model_config = ConfigDict(populate_by_name=True)
  pass_: str = Field(min_length=1, max_length=512, alias="pass")


# Declared storage-access level. Used on two sides of the same coin:
#   cross_app_access  — what THIS app's token can do against others
#   share_with_apps   — what others can do against THIS app
# Cross-app traffic passes only when BOTH sides permit. Defaults to
# 'none' on both; the agent opts an app in when the partner asks.
ShareLevel = Literal["none", "read", "write"]
ChatLogAccess = Literal["none", "summary", "summary_with_deleted"]


class AppApply(BaseModel):
  model_config = ConfigDict(extra="forbid")

  source_dir: str = Field(min_length=1, max_length=512)
  chat_id: str | None = Field(default=None, max_length=64)
  # Store-installed apps normally preserve reviewed package metadata while
  # accepting local UI source. This explicit opt-in accepts the local manifest
  # as the package authority for this revision without discarding provenance.
  accept_local_package: bool = False
  # The exact source tree the owner saw and confirmed, when a shared project
  # works on this source (``source_review_required``).
  reviewed_tree: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


class StoreListingImageIn(BaseModel):
  """Keep a tracked source image (``path``) or upload new bytes."""

  model_config = ConfigDict(extra="forbid")

  path: str | None = Field(default=None, max_length=512)
  data_base64: str | None = None

  @field_validator("data_base64")
  @classmethod
  def _bounded_upload(cls, value: str | None) -> str | None:
    # Checked here, before decoding, so a too-large image gets a clear
    # message; the bound also keeps a full listing under the body cap.
    if value is not None and len(value) > -(-STORE_LISTING_IMAGE_MAX_BYTES // 3) * 4:
      raise ValueError(
        f"Each image must be at most {STORE_LISTING_IMAGE_MAX_BYTES // (1024 * 1024)} MB.",
      )
    return value

  @model_validator(mode="after")
  def _one_source(self):
    if (self.path is None) == (self.data_base64 is None):
      raise ValueError("Give either path or data_base64.")
    return self


class StoreListingScreenshotIn(StoreListingImageIn):
  alt: str = Field(default="", max_length=2000)
  label: str | None = Field(default=None, max_length=1000)


class StoreListingIn(BaseModel):
  """The whole Store listing as the owner wants it saved.

  ``icon`` and ``hero`` differ on null because one is required and the other
  optional: a null ``icon`` keeps the app's current icon, while a null
  ``hero`` removes the banner.
  """

  model_config = ConfigDict(extra="forbid")

  tagline: str = Field(default="", max_length=1000)
  description: str = Field(default="", max_length=20_000)
  icon: StoreListingImageIn | None = None
  hero: StoreListingImageIn | None = None
  screenshots: list[StoreListingScreenshotIn] = Field(
    default_factory=list, max_length=MAX_STORE_SCREENSHOTS,
  )
  # A Store category slug the Store app defines. Omitted keeps the current one;
  # an empty string removes it.
  category: str | None = Field(default=None, pattern=rf"^(?:{STORE_CATEGORY.pattern})?$")
  # An SPDX id from store_licenses.OFFERED_LICENSES. Omitted keeps the
  # current license; the save refuses any other value.
  license: str | None = Field(default=None, max_length=40)


class AppResolveUpdate(BaseModel):
  model_config = ConfigDict(extra="forbid")

  source_dir: str = Field(min_length=1, max_length=512)


class AppUpdate(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # Drawer rename uses `name`; 500-char cap matches ChatPatch.title
  # so a runaway agent can't bloat the apps list response.
  name: str | None = Field(default=None, max_length=500)
  description: str | None = None
  # None means "omit from update" (the field is not changed).
  # To explicitly clear chat_id, pass an empty string ("").
  chat_id: str | None = None
  # Drawer pin toggle. True sets pinned_at = now, False clears it.
  pinned: bool | None = None
  pin_intent_client: str | None = Field(default=None, min_length=1, max_length=64)
  pin_intent_version: int | None = Field(default=None, ge=1)
  cross_app_access: ShareLevel | None = None
  share_with_apps: ShareLevel | None = None
  # Owner-approved requested/effective scope. Source apply never grants this
  # implicitly, especially for Store apps; the owner accepts it explicitly.
  chat_log_access: ChatLogAccess | None = None
  # Public install manifest attached after a local app is published. Empty
  # string clears it; None means omitted. This is deliberately separate from
  # App.manifest_url, which controls Store install/update identity.
  published_manifest_url: str | None = Field(default=None, max_length=1024)
  # Owner-only DOWNGRADE of skills authority: False revokes immediately (the
  # request gate reads the live row, so already-minted app JWTs lose access on
  # their next call). Granting (True) is rejected — that path stays with the
  # reviewed manifest install.
  manage_skills: bool | None = None

  @field_validator("published_manifest_url")
  @classmethod
  def validate_published_manifest_url(cls, value: str | None) -> str | None:
    if value is None:
      return None
    value = value.strip()
    if not value:
      return ""
    parsed = urlsplit(value)
    if (
      parsed.scheme != "https"
      or not parsed.hostname
      or parsed.username is not None
      or parsed.password is not None
    ):
      raise ValueError("Published manifest URL must be a public HTTPS URL.")
    return value


class UninstalledAppOut(BaseModel):
  """An app in its recovery window: uninstalled, not yet deleted for good."""

  id: int
  name: str
  slug: str
  version: str | None = None
  deleted_at: datetime
  expires_at: datetime
  # Time left in the window, measured on the server. A countdown runs from this
  # rather than from expires_at so a device clock that is off cannot end it early.
  seconds_left: float
  # A small copy of the app's icon, sent here because the public icon route
  # hides uninstalled apps on purpose.
  icon_data_url: str | None = None
  background_color: str | None = None
  theme_color: str | None = None
  # Where the app came from, so the Store can tell which of its pages is this app.
  manifest_url: str | None = None
  package_id: str | None = None

  @computed_field
  @property
  def source_manifest(self) -> AppSourceManifest | None:
    if not self.manifest_url:
      return None
    url, manifest_id = requested_manifest_source(self.manifest_url)
    return None if manifest_id is None else AppSourceManifest(id=manifest_id, url=url)


class AppOut(BaseModel):
  id: int
  name: str
  description: str
  compiled_path: str
  chat_id: str | None = None
  source_dir: str
  pinned_at: datetime | None = None
  # Owner navigation recency. Kept separate from updated_at so opening an app
  # never rotates its executable-bundle cache key.
  last_opened_at: datetime | None = None
  # A durable app-attributed notification landed since this app was last
  # opened. The shell renders the same quiet activity dot used for chats.
  has_unseen_activity: bool = False
  unseen_activity_version: int | None = None
  # Count the app itself reports for its sidebar row; 0 shows nothing.
  badge_count: int = 0
  badge_kind: BadgeKind = "unread"
  cross_app_access: ShareLevel = "none"
  share_with_apps: ShareLevel = "none"
  offline_capable: bool = False
  # The app embeds an agent chat — surfaced as a badge. See models.App.
  embeds_agent: bool = False
  # Shell shortcuts reach this app's frame. See models.App.shell_shortcuts.
  shell_shortcuts: bool = True
  # Install authority — see models.App.manage_apps for the contract.
  manage_apps: bool = False
  # GitHub data/reviewed-submit access — see models.App.github_access.
  github_access: bool = False
  # Skills lifecycle authority (install/uninstall/catalog refresh) — see
  # models.App.manage_skills.
  manage_skills: bool = False
  # GitHub credential management — see models.App.github_connect.
  github_connect: bool = False
  # Guarded owner-filesystem access — see models.App.filesystem_access.
  filesystem_access: bool = False
  # Stable URL slug for the standalone PWA install at /apps/<slug>/.
  slug: str
  # URL the app was installed from (manifest URL passed to
  # POST /api/apps/install). Null for user-built apps. The install
  # endpoint matches by this for update-vs-install discrimination.
  manifest_url: str | None = None
  # Stable package and service identities. Repository/name changes do not
  # change either value; the Store consumes package_id rather than re-deriving
  # installation state from mutable URLs.
  package_id: str | None = None
  service_id: str | None = None
  # Internal publication inputs. Clients receive the typed projections below,
  # never the nullable persistence fields or executable path.
  published_manifest_url: str | None = Field(default=None, exclude=True)
  # Consent inputs to the frame reload key (granted direct sites).
  accepted_consent: dict | None = Field(default=None, exclude=True)
  project_templates_json: Any = Field(default=None, exclude=True)
  public_name: str | None = Field(default=None, exclude=True)
  public_bundle_path: str | None = Field(default=None, exclude=True)
  public_bundle_digest: str | None = Field(default=None, exclude=True)
  public_source_commit: str | None = Field(default=None, exclude=True)
  public_access_contract: dict | None = Field(default=None, exclude=True)
  public_access_digest: str | None = Field(default=None, exclude=True)
  public_published_at: datetime | None = Field(default=None, exclude=True)
  # Internal source for frame and storage-generation projections. App-scoped
  # JWTs separately carry this nonce as app_nonce.
  token_nonce: str | None = Field(default=None, exclude=True)
  # The installation, never reused (models.App.install_id). An app grant in a
  # key save (PUT /api/keys/<name>) names it beside the id; it is no credential.
  install_id: str | None = None
  runtime_revision: str | None = Field(default=None, exclude=True)
  # The manifest version currently installed (e.g. "1.7.0"). Null for
  # user-built apps and for rows installed before the column existed
  # (they backfill on their next update). The store reads this to show
  # "Installed · vX.Y.Z" and to detect when the catalog ships a newer
  # version — see models.App.version.
  version: str | None = None
  # Optional standalone PWA colors persisted from installed app manifests.
  theme_color: str | None = None
  background_color: str | None = None
  # Internal projection of the canonical stored-asset state. It is consumed
  # while validating ORM rows but deliberately excluded from the wire; callers
  # receive the usable reference below rather than a second fact to interpret.
  has_icon: bool = Field(default=False, exclude=True)
  # Optional PWA display mode (web-manifest `display`). Null → "standalone".
  display: str | None = None
  # Offline contract from the manifest `offline` block (P1-D). None when no
  # block was declared; otherwise the raw validated JSON object. Informational
  # for the agent + future store badge — no server-side enforcement.
  offline_contract: dict | None = None
  # Root-level manifest file composed into the agent prompt while this app is
  # live. Informational so install UIs can surface the privileged declaration.
  system_prompt_file: str | None = None
  chat_log_access: ChatLogAccess = "none"
  capability_contract: dict | None = None
  created_at: datetime
  updated_at: datetime

  @computed_field
  @property
  def passive_block_module_digest(self) -> str | None:
    """Pre-execution admission for this accepted applied bundle, or None."""
    from app.app_capabilities import passive_block_module_digest

    return passive_block_module_digest(self)

  @computed_field
  @property
  def passive_block_ask(self) -> bool:
    """Whether this app's passive blocks may offer a host-drawn ask."""
    from app.app_capabilities import passive_block_ask

    return passive_block_ask(self)

  @computed_field
  @property
  def contributes(self) -> dict | None:
    """What this app adds to Möbius's screens and changes in them now, with the
    compiled code that draws each."""
    from app import app_contributions, app_page_code
    from app.app_capabilities import frame_component_digest

    active = app_contributions.active(self)
    if not (active["components"] or active["parts"] or active["creations"]):
      return None
    return {
      **active,
      "frame_digest": frame_component_digest(self),
      "page_version": app_page_code.page_version(self),
    }

  @computed_field
  @property
  def frame_version(self) -> str:
    """The app frame's reload key; see app_compile_contract.app_frame_version."""
    from app.app_compile_contract import app_frame_version

    return app_frame_version(self)

  @computed_field
  @property
  def storage_generation(self) -> str:
    """Stable across app updates; rotates when app data is wiped."""
    from app.app_compile_contract import app_storage_generation

    return app_storage_generation(self.token_nonce)

  @computed_field
  @property
  def icon_url(self) -> str | None:
    """Versioned public reference to the effective accepted icon asset."""
    if not self.has_icon:
      return None
    version = quote(self.updated_at.isoformat(), safe="")
    return f"/api/apps/{self.id}/icon?v={version}"

  @computed_field
  @property
  def source_manifest(self) -> AppSourceManifest | None:
    """Return the public source contract without exposing identity parsing."""
    if not self.manifest_url:
      return None
    url, manifest_id = requested_manifest_source(self.manifest_url)
    if manifest_id is None:
      return None
    return AppSourceManifest(id=manifest_id, url=url)

  @computed_field
  @property
  def distribution_manifest(self) -> AppDistributionManifest | None:
    """Return one install/remix handoff without leaking persistence identity."""
    if self.published_manifest_url:
      return AppDistributionManifest(
        id=self.slug,
        url=self.published_manifest_url,
        kind="published",
      )
    source = self.source_manifest
    if source is None:
      return None
    return AppDistributionManifest(**source.model_dump(), kind="source")

  @computed_field
  @property
  def hosted_publication(self) -> AppHostedPublication | None:
    """Project the active snapshot and whether a newer private draft exists."""
    if (
      not self.public_name
      or not self.public_bundle_path
      or not self.public_bundle_digest
      or self.public_published_at is None
    ):
      return None
    current_match = re.fullmatch(
      rf"app-{self.id}-(?P<digest>[0-9a-f]{{64}})\.js",
      PurePath(self.compiled_path).name,
    )
    current_bundle_digest = (
      current_match.group("digest") if current_match is not None else None
    )
    from app.app_capabilities import (
      capability_digest,
      public_access_declaration_from_contract,
    )
    current_access_digest = capability_digest(
      public_access_declaration_from_contract(self.capability_contract),
    )
    return AppHostedPublication(
      path=f"/{quote(self.slug, safe='')}",
      revision=self.public_bundle_digest[:12],
      published_at=self.public_published_at,
      has_unpublished_changes=(
        self.name != self.public_name
        or current_bundle_digest != self.public_bundle_digest
        or current_access_digest != self.public_access_digest
      ),
    )

  model_config = {"from_attributes": True}


class ChatAppArtifactOut(BaseModel):
  """A live app related to one chat and its durable update cursor."""

  app: AppOut
  touched_at: datetime
  seen_at: datetime | None = None


class ChatAppArtifactSeenCursor(BaseModel):
  """One exact app touch that was visible when the Brain was opened."""

  app_id: int = Field(gt=0)
  touched_at: datetime


class ChatAppArtifactsSeenRequest(BaseModel):
  """Exact cursors acknowledged by opening one chat's Brain."""

  touches: list[ChatAppArtifactSeenCursor] = Field(default_factory=list)


class AppApplyOut(BaseModel):
  mode: Literal["created", "updated", "unchanged"]
  app: AppOut
  warnings: list[str] = Field(default_factory=list)


class AppInstall(BaseModel):
  """Body for POST /api/apps/install — atomic install from a manifest.

  Exactly one of `manifest_url` or `manifest` must be set:
    - `manifest_url`: the installer GETs the manifest, derives raw_base
      from the URL (everything before the trailing filename), and
      fetches the entry JSX + icon + storage_seed files relative to it.
    - `manifest`: an inline manifest object. The caller must also pass
      `raw_base` so the installer knows where to fetch referenced files
      from. Useful for tests + future "install from local tarball".
  """
  manifest_url: str | None = None
  manifest: dict | None = None
  raw_base: str | None = None
  # Optional review binding supplied by an install UI. Direct owner/agent
  # installs may omit it; when present, install must apply the exact capability
  # contract the owner just reviewed or fail with 409 before mutating state.
  reviewed_capability_digest: str | None = Field(
    default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
  )
  # Optional binding for a pre-update source review. If the manifest or any
  # executable source byte changes before Apply, install rejects before writes.
  reviewed_source_digest: str | None = Field(
    default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
  )
  # Updates bind Apply to the exact app and Git commit returned by preview.
  # Fresh installs omit both fields and keep the ordinary manifest flow.
  update_app_id: int | None = Field(default=None, gt=0)
  reviewed_upstream_commit: str | None = Field(
    default=None,
    min_length=40,
    max_length=64,
    pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
  )
  # The owner's explicit choice to adopt a release whose publisher restarted
  # the app's history (install's ``upstream_history_restarted`` refusal).
  # Honoured only for this exact reviewed update; local edits are then
  # replayed with the previously installed upstream as the merge base.
  accept_history_restart: bool = False

  @model_validator(mode="after")
  def history_restart_needs_reviewed_commit(self):
    if self.accept_history_restart and (
      self.update_app_id is None or self.reviewed_upstream_commit is None
    ):
      raise ValueError(
        "accept_history_restart needs update_app_id and reviewed_upstream_commit.",
      )
    return self


class AppPreviewOut(BaseModel):
  manifest: dict
  capability_contract: dict
  capability_digest: str
  installed_contract: dict | None = None
  # Whether the installed version ships project templates; with the contract it
  # fixes the installed side's rows (a templates change is an access change).
  installed_project_templates: bool = False
  capability_diff: dict
  # What a fresh install would download; None when any declared file's size is
  # unknown, and for update previews, which arrive as a Git transfer instead.
  download_bytes: int | None = None

  # The owner-facing rows (app_consent.py): the one source of wording that the
  # install dialog, the first-open popup and the Store's reviews all show.
  @computed_field
  @property
  def access_rows(self) -> list[dict]:
    from app import app_consent

    return app_consent.rows_for_manifest(self.manifest, self.capability_contract)

  @computed_field
  @property
  def installed_access_rows(self) -> list[dict]:
    from app import app_consent

    return app_consent.rows_from_contract(
      self.installed_contract,
      project_builders=self.installed_project_templates,
    )


class ReconciliationReceiptOut(BaseModel):
  kept_local_paths: list[str] = Field(default_factory=list)
  proven_present: list[str] = Field(default_factory=list)
  local_only_paths: list[str] = Field(default_factory=list)
  new_upstream_paths: list[str] = Field(default_factory=list)
  compatible_paths: list[str] = Field(default_factory=list)
  unresolved_conflict_paths: list[str] = Field(default_factory=list)
  provenance_refs_used: list[str] = Field(default_factory=list)


class AppResolveUpdateOut(BaseModel):
  mode: Literal["updated", "conflict"]
  app: AppOut
  warnings: list[str] = Field(default_factory=list)
  conflict_paths: list[str] = Field(default_factory=list)
  reconciliation: ReconciliationReceiptOut = Field(
    default_factory=ReconciliationReceiptOut,
  )


class AppInstallOut(AppOut):
  """Install endpoint response — AppOut plus install-only fields."""
  # 'install' for a fresh row, 'update' if a same-manifest app already
  # existed and got its jsx_source / seeds / cron refreshed in place,
  # 'conflict' if the per-app git model is enabled and merging the new
  # upstream into local edits conflicted (feature 084). On 'conflict'
  # the served app is UNCHANGED — local edits are preserved and the
  # conflicting files are named in `conflict_paths` for an agent to
  # resolve. 'conflict' never occurs while the flag is explicitly off.
  mode: Literal["install", "update", "conflict"]
  # The version currently installed after the call. On `conflict`, the served
  # app is unchanged, so this remains the pre-conflict version.
  version: str
  # The manifest version that was fetched but could not be applied yet. Only
  # present on `mode == "conflict"`.
  upstream_version: str | None = None
  # Steps that were skipped because mini-app permissions could only
  # take them so far — e.g. "icon: 404 in source repo", "schedule:
  # no shell access (manual agent step)". Empty list = full success.
  warnings: list[str] = Field(default_factory=list)
  # Files that conflicted when merging the new upstream into local
  # edits. Non-empty only when `mode == "conflict"`. The store surfaces
  # these so the owner can ask the agent to resolve them.
  conflict_paths: list[str] = Field(default_factory=list)
  # How the local working branch related to the upstream this update
  # carried. Meaningful only when per-app git is enabled; conflicts are
  # carried by `mode == "conflict"`, not this field.
  divergence: Literal["none", "fast_forward", "clean_merge"] = "none"
  reconciliation: ReconciliationReceiptOut = Field(
    default_factory=ReconciliationReceiptOut,
  )


class AppScheduleUpdate(BaseModel):
  """Body for updating one installed app's cron schedule.

  When ``timezone`` (an IANA identifier) is set, ``cron`` is a fixed wall
  time (daily or on listed weekdays) owned in that zone; the platform stores that identity durably
  and materializes an every-minute gate that resolves the real wall-clock
  occurrence. Ambiguous times run once at their first occurrence; nonexistent
  times run at the first valid minute after the gap. Without ``timezone``,
  ``cron`` is interpreted in the server's local timezone as before.
  Send only ``paused`` to keep the current cadence and change whether it runs.
  A cadence edit that omits ``paused`` leaves the current pause state alone.
  """

  cron: str | None = None
  job: str | None = None
  timezone: str | None = None
  paused: StrictBool | None = None

  @model_validator(mode="after")
  def require_cadence_or_pause_change(self):
    if self.cron is None and (
      self.paused is None or self.job is not None or self.timezone is not None
    ):
      raise ValueError("Provide a cron expression, or only the paused state.")
    return self


class AppScheduleOut(BaseModel):
  """Read-only metadata for an installed app's recurring cron job.

  ``cron`` is the declared crontab cadence (not installed when paused). For an
  IANA-owned schedule it is the every-minute gate; ``timezone``/``zone_cron``
  carry the durable wall clock identity. ``server_timezone`` is the server
  clock's own IANA identity.
  """

  id: int
  name: str
  slug: str | None = None
  cron: str
  job: str
  next_run: datetime | None = None
  timezone: str | None = None
  zone_cron: str | None = None
  server_timezone: str = "UTC"
  paused: bool = False


class HistoryRestartOut(BaseModel):
  """A publisher's restart of an app's history, as an update shows it."""

  declared: bool
  reason: str | None = None


class UpdateCandidatePreviewOut(BaseModel):
  """One candidate owns both executable-source and capability review."""

  capability_preview: AppPreviewOut
  app_id: int
  upstream_version: str | None = None
  # The exact candidate commit reviewed by the owner and later supplied to
  # Apply. Git-backed Store updates never refetch a second package transport.
  upstream_commit: str | None = None
  upstream_diff: str | None = None
  source_digest: str = Field(
    min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
  )
  # Mirrors update-check's pending_update_state so the Store can surface a
  # conflict warning during review rather than letting the install attempt
  # fail or silently re-create the resolver.
  pending_update_state: Literal[
    "none", "needs_resolution", "replay_pending", "unknown",
  ] = "none"
  # Set when the candidate does not continue the recorded upstream history:
  # Apply then refuses with ``upstream_history_restarted`` unless the owner
  # accepts the restart (``AppInstall.accept_history_restart``).
  history_restart: HistoryRestartOut | None = None


class UpdateCandidateRejection(BaseModel):
  """Why install would refuse a discovered update candidate for this app.

  ``identity_mismatch``: the candidate is not this installed package under
  install's identity rule (another or no installed row, a changed permanent
  ``package_id``, or a rename install does not accept).
  ``repository_moved``: the candidate lives in another repository than the
  app's Git origin, so discovery does not fetch it; reinstalling from the
  Store follows a move the new repository proves.
  ``needs_newer_mobius``, ``app_outdated``: this Möbius cannot run the release
  (``manifest_contract.MobiusMismatchError``).
  """
  code: Literal[
    "identity_mismatch", "repository_moved", "needs_newer_mobius",
    "app_outdated",
  ]
  message: str


class UpdateResolverOut(BaseModel):
  """The chat fitting a pending update around the owner's changes, live now.

  ``handoff`` is the chat list's word for what moves the chat next: "working",
  "automatic" (it goes on by itself, after a helper, a wait or a limit),
  "owner_input", "recovery" (the owner has to press Resume there), "blocked",
  "on_hold", or "none" when nothing will. The flags read as in an app's chat
  list: ``running`` is a live turn, ``awaiting_owner`` a question the owner
  has not answered, and ``needs_owner`` one they have not set aside either."""
  chat_id: str
  handoff: str
  running: bool
  awaiting_owner: bool
  needs_owner: bool


class UpdateCheckOut(BaseModel):
  """Git-native update detection: fetched upstream source vs recorded upstream.

  `update_available` is null (unknown) when a content compare can't run — no
  manifest_url, no git repo, no recorded upstream branch, or the upstream fetch
  failed. It is a real true/false only when a byte-level compare actually ran,
  so a push that changed code WITHOUT bumping the version still reads as an
  update. Versions are display labels only; consumers must not turn a version
  comparison into an update decision.

  A durable conflict receipt has two materially different states. In
  `needs_resolution`, the private resolution checkout has not yet committed an
  answer that contains upstream. In `replay_pending`, it has, and only the
  canonical installer's bundle/metadata promotion remains. Only the former
  should open a resolver chat.
  `needs_resolution` remains as a derived rolling-deploy compatibility field;
  new consumers should use `pending_update_state`. `unknown` means a receipt
  proves an update is pending but Git could not safely classify its resolution
  phase. The version strings are display-only, never the detection signal."""
  update_available: bool | None = None
  pending_update_state: Literal[
    "none", "needs_resolution", "replay_pending", "unknown",
  ] = "none"
  needs_resolution: bool = False
  # The chat bound to this pending update; null when none was opened for it.
  # Only the owner and an app manager are told.
  resolver: UpdateResolverOut | None = None
  upstream_version: str | None = None
  local_version: str | None = None
  # The recorded pristine source base. This is a real upstream Git commit for
  # clone-backed installs and an installer-created snapshot commit otherwise.
  # Keep the generic name: callers must not present every SHA as GitHub data.
  installed_source_revision: str | None = None
  # SHA-256 of the fetched manifest plus executable source used for this
  # check. It is an inspectable candidate identity, not a replacement for the
  # comparison result (the recorded upstream tree remains the authority).
  candidate_source_digest: str | None = Field(
    default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
  )
  # Informational only; the candidate still requires review. Null means
  # the previous contract or final candidate could not be compared.
  access_change: Literal["widens", "changed", "unchanged"] | None = None
  # Set, with `update_available` null, when the fetched candidate is one that
  # install would refuse for this app; null for every other unknown.
  candidate_rejected: UpdateCandidateRejection | None = None
  # "removed", with `update_available` null, when the app came from someone's
  # private share (`private_shares`) and GitHub now refuses its source to the
  # owner: the sharer removed them or stopped sharing. Null otherwise.
  source_access: Literal["removed"] | None = None
  checked_at: datetime


class AppConflictResolverChatOut(BaseModel):
  chat_id: str
  created: bool
  started: bool


class AppConflictResolverChatRequest(BaseModel):
  agent: UpdateAgentChoice | None = None
  # Accepted for compatibility with the published Store's request.
  resolution_policy: Literal["preserve_local"] | None = None


class AppConflictResolverBatchChatRequest(BaseModel):
  """One owner-approved resolver turn for a complete Store issue set."""

  model_config = ConfigDict(extra="forbid")

  app_ids: list[int] = Field(min_length=1, max_length=50)
  agent: UpdateAgentChoice | None = None
  # Accepted for compatibility with the published Store's request.
  resolution_policy: Literal["preserve_local"] | None = None


class ProviderCodeRequest(BaseModel):
  code: str


class AppTokenRequest(BaseModel):
  app_id: int


class ChatMessage(BaseModel):
  # Request-side only. This is the shape a client POSTs in ChatRequest.messages,
  # not the persisted or returned message shape. Chat transcripts are stored as
  # dicts inside the Chat.messages JSON column; see the message-shape and
  # single-writer rules in ARCHITECTURE.md (Chat persistence — single-writer actor).
  role: str
  content: str
  # Set by the chat writer on the message a run starts with: the cid of its
  # first stored row (of a resumed turn, the first row it carries again), since
  # the row's position can change while the turn loads.
  cid: str | None = None


class ChatRequest(BaseModel):
  messages: list[ChatMessage]
  chat_id: str = ""


class ChatStopRequest(BaseModel):
  chat_id: str = ""


# One effort vocabulary for owner and app-attributed chat configuration.
AgentEffort = Literal[
  "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra",
  "persistent", "ultracode",
]


class AgentSettingsOverride(BaseModel):
  """Per-chat agent settings override. Unknown fields are rejected
  (422) so a typo'd or experimental key can't silently land in the
  persisted chat row + every GET response. To add a new field,
  declare it explicitly below."""

  model_config = ConfigDict(extra="forbid")

  model: str | None = None
  # Union of both SDKs' effort enums:
  #   Codex `ReasoningEffort` (openai-codex): none, minimal, low,
  #     medium, high, xhigh — and, since rust-v0.145.0-alpha.13, a
  #     forgiving `str` enum that also accepts the efforts newer models
  #     advertise (gpt-5.6-sol: max, ultra; gpt-6.3-astra: persistent)
  #     instead of rejecting them.
  #     The picker scopes which values it actually offers per model.
  #   Claude `EffortLevel` (claude-agent-sdk): low, medium, high,
  #     xhigh, max (xhigh + max are Opus-tier only).
  # Plus one Möbius-only Claude tier: `ultracode` — the Claude Code
  # CLI's ultracode mode (xhigh effort + dynamic multi-agent Workflow
  # orchestration). It is NOT an SDK EffortLevel; `claude_sdk_runner`
  # translates it to `--effort xhigh` + the CLI's ultracode keyword
  # trigger. Accepted here so the PATCH round-trips; the runner owns
  # the translation.
  # The picker enforces per-provider scoping. Runners forward the
  # value as-is to the SDK; a model/effort mismatch (e.g. `max` on a
  # non-Opus Claude) surfaces as a 400 at turn time, not at PATCH.
  # Acceptable per the platform's "reversibility over prevention"
  # philosophy.
  effort: AgentEffort | None = None
  # Per-provider memory of the last-picked effort. The enums are
  # NOT comparable across providers — Codex `medium` is roughly
  # Claude `low`, not Claude `medium` — so the picker has to
  # remember each provider's last value separately and swap
  # `effort` to that value when the user switches providers.
  # Frontend writes the full dict each PATCH; backend stores it
  # verbatim under this key.
  effort_by_provider: dict[str, str] | None = None


class ChatPatch(BaseModel):
  """Partial-update payload for chat runtime settings."""

  agent_settings_json: AgentSettingsOverride | None = None
  clear_agent_settings: bool = False
  # Optional for older clients. A picker or copy can require the exact
  # installation it saw; the server always supplies the persisted value.
  expected_model_installation: str | None = None
  provider: str | None = None
  # Drawer rename uses this. Empty string is rejected so a misfired
  # blur on an empty input can't blank the title in the sidebar.
  # 500-char cap defends against runaway-agent megabyte payloads
  # bloating the chats list response on every refresh.
  title: str | None = Field(default=None, max_length=500)
  # Drawer pin toggle. True sets pinned_at = now, False clears it.
  pinned: bool | None = None
  pin_intent_client: str | None = Field(default=None, min_length=1, max_length=64)
  pin_intent_version: int | None = Field(default=None, ge=1)
  # Per-chat automatic continuation after a paid provider limit.
  auto_resume_on_limit: bool | None = None
  # Naming precedence. by_agent marks an AGENT title-sync — it fills the name
  # only when the owner hasn't locked it via a manual rename. clear_title resets
  # the name (unlock + drop to the first-message default; re-derived next turn).
  by_agent: bool = False
  clear_title: bool = False

  @field_validator("provider")
  @classmethod
  def validate_provider(cls, value: str | None) -> str | None:
    """Reject unknown provider IDs at request-deserialize time."""
    if value is not None and value not in PROVIDERS:
      raise ValueError(f"unknown provider: {value}")
    return value


class ChatCompactRequest(BaseModel):
  """Optional owner guidance for one manual chat compaction."""

  instructions: str | None = Field(default=None, max_length=4000)
  # An explicit request identity opts into manual, resumable batches. Old
  # bodyless clients retain their bounded one-request compaction contract.
  batch_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
  recovery_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")

  @field_validator("instructions")
  @classmethod
  def normalize_instructions(cls, value: str | None) -> str | None:
    if value is None:
      return None
    normalized = value.strip()
    return normalized or None


class ChatProviderSwitch(BaseModel):
  """Atomic cross-provider switch, handed over from saved chat state."""

  provider: str

  @field_validator("provider")
  @classmethod
  def validate_provider(cls, value: str) -> str:
    if value not in PROVIDERS:
      raise ValueError(f"unknown provider: {value}")
    return value

  agent_settings_json: AgentSettingsOverride
  expected_model_installation: str | None = None
  # Stable across a network retry so the writer can return the already-stored
  # switch instead of appending a duplicate compaction marker.
  switch_id: str = Field(min_length=1, max_length=128)

  @model_validator(mode="after")
  def validate_target_settings(self):
    """Require a coherent target runtime instead of preserving old settings."""
    model = (self.agent_settings_json.model or "").strip()
    effort = self.agent_settings_json.effort
    if not model or len(model) > 200:
      raise ValueError("provider switches require a valid target model")
    if _model_belongs_to_other_provider(model, self.provider):
      raise ValueError("target model does not belong to target provider")
    self.agent_settings_json.model = model
    if self.provider == "mobius":
      if not PROVIDERS["mobius"].validate_model_effort(model, effort):
        raise ValueError("target effort does not belong to target model")
    elif effort not in PROVIDERS[self.provider].switch_efforts:
      raise ValueError("target effort does not belong to target provider")
    return self


class OwnerRequestAnswer(BaseModel):
  """One answer to an open request: the revision the owner was shown, the
  option ids picked (never labels) and any typed text, kept apart."""

  model_config = ConfigDict(extra="forbid")
  request_id: str = Field(min_length=1, max_length=64)
  revision: int
  selected: list[str] = Field(default_factory=list, max_length=8)
  text: str | None = None
  # A set card's answer: the ids of the pull requests left ticked (pull_set_approval).
  rows: list[str] | None = Field(default=None, max_length=20)


class OwnerRequestAnswers(BaseModel):
  model_config = ConfigDict(extra="forbid")
  answers: list[OwnerRequestAnswer] = Field(min_length=1, max_length=20)
  attachments: list[dict] | None = None
  cid: str | None = Field(default=None, max_length=128)
  answer_site_run_id: str | None = Field(default=None, min_length=1, max_length=128)


class RestartRequestPress(BaseModel):
  model_config = ConfigDict(extra="forbid")
  revision: int
  # The reply the block is pinned at, sent only while pinned; validated like
  # an answer's (`validated_answer_site`).
  answer_site_run_id: str | None = Field(default=None, min_length=1, max_length=128)


class OwnerRequestShown(BaseModel):
  model_config = ConfigDict(extra="forbid")
  request_id: str = Field(min_length=1, max_length=64)
  revision: int


class OwnerRequestsMute(BaseModel):
  """Mute (or unmute) the open requests the owner was shown, at those revisions."""

  model_config = ConfigDict(extra="forbid")
  muted: bool
  requests: list[OwnerRequestShown] = Field(min_length=1, max_length=20)


class SendMessage(BaseModel):
  content: str
  # Exact physical run shown by Resume; stale recovery controls cannot start
  # a new continuation after automatic recovery has already advanced it.
  resume_run_id: str | None = None
  # Explicit, warned Continue anyway control for one storage- or
  # process-waiting run. The name predates the process floor.
  allow_low_storage: bool = False
  # Goal Resume names the durable obligation, not an unrelated chat tail.
  resume_goal_id: str | None = Field(default=None, min_length=1, max_length=64)
  resume_goal_revision: int | None = Field(default=None, ge=0)
  attachments: list[dict] | None = None
  timezone: str | None = None
  viewport: dict | None = None
  hidden: bool = False
  # Client-minted stable identity for the user message, minted once at
  # compose time and carried across the wire. It is the canonical row
  # identity (React key, DOM pin target, queue cancel key, steer dedup
  # key); `ts` is display/ordering metadata only. Untrusted client input:
  # never an auth boundary — a duplicate cid is treated as a duplicate
  # POST retry, not a security event.
  cid: str | None = None
  # Internal UI hint: the queue's Steer control asks the backend to steer
  # already-queued messages into the live turn even when the chat's normal
  # send-while-running behavior is queueing.
  force_steer: bool = False
  # A new composer message that should be durably reserved and steered in one
  # request. Unlike force_steer, this does not name an existing queued row:
  # the route first appends this message to pending_messages, then converts
  # that exact cid into the live turn. If delivery cannot be accepted, the
  # reserved row remains queued and the response exposes that fallback.
  direct_steer: bool = False
  # Which already-queued rows a force-steer should pull into the live
  # turn, selected by their stable `cid` (the server still reconstructs
  # the durable rows from Chat.pending_messages so the browser cannot
  # forge transcript entries).
  consume_pending_cids: list[str] | None = None
  # Optional UI hint for force-steering multiple already-queued messages.
  # The server still reconstructs the durable rows from Chat.pending_messages
  # so the browser cannot forge transcript entries; this only lets newer
  # clients declare that they expect separate ordered rows rather than one
  # joined row.
  steered_messages: list[dict] | None = None
  # When `hidden=True` and the user is answering an AskUserQuestion,
  # frontend includes the resolved answers here. Backend either resolves the
  # live parked future or persists the answer with a recovered hidden
  # continuation — eliminating the POST /question-answers + POST /messages
  # race that left answers missing on mid-stream remounts.
  answers: dict | None = None
  # Exact option selections from saved cards; free text never implies consent
  # to close without a reply, even when it equals an option label.
  selected_options: dict[str, list[str]] | None = None
  # Optional identity of the question being answered (the runner-
  # published PendingQuestion id). When supplied, the backend writes
  # the answers into the question block with this exact `question_id`
  # instead of the latest assistant message's question block — fixing
  # the wrong-block bug when two questions are open at once. Optional
  # so older clients that omit it keep working via the latest-question
  # fallback (no behaviour change when absent).
  question_id: str | None = None
  # The shell's one-tap Resume is a product action, not owner-authored prose.
  # The provider still needs a short prompt to open a new turn after the old
  # process has gone away, but persistence/rendering attribute that prompt as
  # a continuation marker rather than a user bubble. "queue" is an empty send:
  # it starts the next turn from the queued messages a Stop held.
  continuation: Literal["manual", "queue"] | None = None
  # The owner gives this message to every agent in a shared chat to work on
  # together (shared_task_seats); her own answers it first.
  together: bool = False
  # (app_id, scope) when POST /api/app-chats/start sends this first turn. A
  # private attribute, so request JSON can never set it; the send carries it
  # onto the writer command that accepts the message (app_chat_scopes).
  _scoped_start: tuple[int, str] | None = PrivateAttr(default=None)
  # Set only by send_owner_message_to_helper (routes/chats_stream.py): the
  # owner is messaging a helper's own chat directly. Private for the same
  # reason, so request JSON can never claim owner authorship.
  _helper_owner_message: bool = PrivateAttr(default=False)

  @model_validator(mode="after")
  def validate_continuation(self):
    if self.allow_low_storage and (
      self.continuation != "manual" or not self.resume_run_id
    ):
      raise ValueError("Continue anyway requires the exact waiting run")
    goal_target = self.resume_goal_id is not None or self.resume_goal_revision is not None
    if goal_target and (
      self.resume_goal_id is None or self.resume_goal_revision is None
      or self.continuation != "manual" or self.resume_run_id is not None
    ):
      raise ValueError("Goal Resume requires one exact Goal id and revision")
    if (
      self.continuation == "manual"
      and self.content.strip()
      and self.content.strip().lower() != "continue"
    ):
      raise ValueError("manual continuation does not accept message content")
    if self.continuation == "queue" and (self.content.strip() or self.attachments):
      raise ValueError("sending the queue does not accept message content")
    return self


class PendingMessageUpdate(BaseModel):
  # Additions name uploads in this chat and removals name files already on the
  # message; metadata and every other existing attachment are taken from the
  # server. Identity and ordering belong to the queue.
  content: str
  add_attachments: list[str] = Field(default_factory=list)
  remove_attachments: list[str] = Field(default_factory=list)


class PushKeys(BaseModel):
  p256dh: str
  auth: str


class PushSubscribeRequest(BaseModel):
  endpoint: str
  keys: PushKeys

  @field_validator("endpoint")
  @classmethod
  def _https_push_service(cls, value: str) -> str:
    """Browser push services are always HTTPS URLs."""
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname:
      raise ValueError("Push endpoint must be an https URL.")
    return value


class PushUnsubscribeRequest(BaseModel):
  endpoint: str


class PushDeviceRequest(BaseModel):
  """The FCM token from the mobile app's ``MobiusNative.registerPush()``.

  FCM tokens are printable ASCII without spaces; this bounds what the relay is
  handed without encoding today's token format. Other fields the app returns
  (``platform``, APNs details) are ignored: the relay delivers through FCM.
  """

  token: str = Field(pattern=r"^[\x21-\x7e]{1,4096}$")


class NotificationAction(BaseModel):
  model_config = ConfigDict(extra="forbid")

  action: str = Field(max_length=64)
  title: str = Field(max_length=200)
  target: str | None = Field(default=None, max_length=2048)
  resource_type: Literal["chat", "app", "project"] | None = None
  resource_id: str | None = Field(default=None, min_length=1, max_length=128)
  resource_generation: str | None = Field(
    default=None, min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$",
  )
  completed_at: datetime | None = None
  deleted_at: datetime | None = None
  expires_at: datetime | None = None
  # What recovering the project did with the people who joined it by link.
  link_access: Literal["keep", "end"] | None = None

  @model_validator(mode="after")
  def require_coherent_action(self):
    recovery_type = {
      "recover_chat": "chat",
      "recover_app": "app",
      "recover_project": "project",
    }.get(self.action)
    if self.link_access is not None and recovery_type != "project":
      raise ValueError("only recovering a project settles link access")
    has_recovery_fields = any(value is not None for value in (
      self.resource_type, self.resource_id, self.resource_generation,
    ))
    if recovery_type is None:
      if has_recovery_fields or any(value is not None for value in (
        self.completed_at, self.deleted_at, self.expires_at,
      )):
        raise ValueError("recovery fields require a recover_* action")
      return self
    if (
      self.resource_type != recovery_type
      or not self.resource_id
      or self.resource_generation is None
    ):
      raise ValueError("recovery action must match its resource identity")
    if self.deleted_at is None or self.expires_at is None:
      raise ValueError("recovery actions require the deletion and expiry timestamps")
    if any(value.tzinfo is None for value in (
      self.deleted_at, self.expires_at,
    )):
      raise ValueError("recovery timestamps must include a timezone")
    if self.expires_at <= self.deleted_at:
      raise ValueError("recovery expiry must follow deletion")
    if self.target is not None:
      raise ValueError("recovery actions cannot navigate to a target")
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", self.resource_id):
      raise ValueError("invalid recovery resource id")
    return self

  @field_validator("target")
  @classmethod
  def require_current_target(cls, value: str | None) -> str | None:
    if value and (
      value.startswith("/app/")
      or value.startswith("/chat/")
      or value == "/shell/?app=artifacts"
      or value.startswith("/shell/?app=artifacts&")
    ):
      raise ValueError("use the current /shell/ notification target")
    return value


class NotificationProgress(BaseModel):
  """Where running work stands: every step's name, and the one it is on."""

  model_config = ConfigDict(extra="forbid")

  steps: list[Annotated[str, Field(min_length=1, max_length=24)]] = Field(
    min_length=2, max_length=5,
  )
  current: int = Field(ge=1)

  @model_validator(mode="after")
  def require_known_step(self):
    if self.current > len(self.steps):
      raise ValueError("current must name one of the steps")
    return self


class NotificationSendRequest(BaseModel):
  # Mini-apps (untrusted code) and public app services can send notifications,
  # and every row is kept in the owner's history, so each field is bounded.
  # The limits sit far above a readable notification; they only stop a sender
  # from storing megabytes per call.
  title: str = Field(max_length=500)
  body: str | None = Field(default=None, max_length=8000)
  # The push service worker shows this image on the owner's device, which then
  # fetches it. Only same-origin paths are accepted so a sender cannot make the
  # device contact a server of its choosing.
  icon: str | None = Field(default=None, max_length=512)
  target: str | None = Field(default=None, max_length=2048)
  actions: list[NotificationAction] | None = Field(default=None, max_length=4)
  # Defaults to 'agent' so the common agent-authored curl works
  # with just {title, body}. Apps should pass 'app' + their id.
  source_type: str = "agent"
  source_id: str | None = None
  # Groups this notification with earlier ones carrying the same tag (e.g. one
  # conversation): a newer push replaces the older OS notification instead of
  # stacking beside it. push.py namespaces it by source before delivery, so a
  # sender can only ever replace its own notifications. Same shape as a shell
  # app intent (sw-push.js _safeTarget), so an app can reuse its target intent.
  tag: str | None = Field(
    default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$",
  )
  # For work still running: the next send with the same tag updates this
  # notification in history too, and one without progress is its result.
  progress: NotificationProgress | None = None
  # A sender that may retry (its own timeout is shorter than delivery) names
  # the send: while that notification is still in history, repeating a key,
  # per sender, returns the first send's id without a second row or push.
  # Dismissing or clearing the row ends that, so the key de-duplicates retries
  # of one send, not what was ever sent.
  idempotency_key: str | None = Field(
    default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$",
  )

  @model_validator(mode="after")
  def require_tag_for_progress(self):
    if self.progress is not None and self.tag is None:
      raise ValueError("progress needs a tag, so a later send can update it")
    return self

  @field_validator("icon")
  @classmethod
  def require_same_origin_icon(cls, value: str | None) -> str | None:
    if value is not None and (
      not value.startswith("/") or value.startswith("//") or "\\" in value
      or any(char in value for char in "\t\r\n")
    ):
      raise ValueError("icon must be a same-origin path such as /icons/icon-192.png")
    return value

  @field_validator("target")
  @classmethod
  def require_current_target(cls, value: str | None) -> str | None:
    if value and (
      value.startswith("/app/")
      or value.startswith("/chat/")
      or value == "/shell/?app=artifacts"
      or value.startswith("/shell/?app=artifacts&")
    ):
      raise ValueError("use the current /shell/ notification target")
    return value


class RecoveryRequest(BaseModel):
  model_config = ConfigDict(extra="forbid")

  notification_id: str = Field(min_length=1, max_length=64)


class BackgroundAgentChoice(BaseModel):
  """One provider/model choice for unattended background work."""

  provider: str | None = None
  model: str | None = Field(default=None, max_length=256)
  effort: str | None = Field(default=None, max_length=32)
  enabled: bool | None = True

  @field_validator("provider")
  @classmethod
  def validate_provider(cls, value: str | None) -> str | None:
    if value is not None and value not in PROVIDERS:
      raise ValueError(f"unknown provider: {value}")
    return value


class BackgroundAgentsUpdate(BaseModel):
  """System-level provider choices for scheduled app agents."""

  model_config = ConfigDict(extra="forbid")

  providers: list[BackgroundAgentChoice] | None = None


class HelperAgentChoice(BaseModel):
  """One provider's defaults for helpers; null model or effort follows the chat."""

  model_config = ConfigDict(extra="forbid")

  enabled: bool = True
  model: str | None = Field(default=None, max_length=256)
  effort: str | None = Field(default=None, max_length=32)


class SettingsUpdate(BaseModel):
  """Owner-level settings updates."""

  # Settings used to include a global auto-resume flag. Reject stale cached
  # clients (and typos) instead of returning {ok: true} for an ignored field.
  model_config = ConfigDict(extra="forbid")

  provider: str | None = None
  # Legacy owner-level agent settings. Live chat surfaces should write
  # per-chat choices through ChatPatch.agent_settings_json.
  agent_settings: AgentSettingsOverride | None = None
  background_agents: BackgroundAgentsUpdate | None = None
  # Keyed by provider; providers and fields left out keep what is saved.
  helper_agents: dict[str, HelperAgentChoice] | None = None
  # Opt-in to offering SDK skills to the Claude agent. Behavior-
  # shifting and default-off (see providers.skills_enabled); persisted
  # to the shared agent-settings.json rather than the frozen Owner
  # model. None means "leave unchanged".
  skills_enabled: bool | None = None
  # Tokens at which Claude chats compact. Unlike the fields above, an explicit
  # null is a choice: it returns to Anthropic's default. Omitted leaves it.
  claude_compact_window: int | None = Field(
    default=None, ge=CLAUDE_COMPACT_WINDOW_MIN, le=CLAUDE_COMPACT_WINDOW_MAX,
  )

  @field_validator("helper_agents")
  @classmethod
  def validate_helper_providers(cls, value: dict | None) -> dict | None:
    unknown = sorted(set(value or {}) - set(PROVIDERS))
    if unknown:
      raise ValueError(f"unknown provider: {unknown[0]}")
    return value

  @field_validator("provider")
  @classmethod
  def validate_provider(cls, value: str | None) -> str | None:
    """Reject unknown provider IDs at request-deserialize time."""
    if value is not None and value not in PROVIDERS:
      raise ValueError(f"unknown provider: {value}")
    return value


class ModelEntry(BaseModel):
  """One row in the model registry — what the picker renders."""

  id: str
  label: str
  provider: str
  model_installation: str | None = Field(default=None, exclude_if=lambda value: value is None)
  # True for rows returned by a successful live fetch or by the
  # fallback registry. Kept in the response shape for compatibility
  # with older clients that already read this field.
  available: bool = True
  # Optional per-model capability metadata. Absent means "use the provider's
  # default scale" so older registry producers and newly-discovered models keep
  # working. A future model with a narrower/different scale can declare it here
  # without teaching every picker about that model id. An empty list means the
  # model takes no effort setting.
  effort_levels: list[str] | None = None
  # Live model default, used when a picker changes to a different effort scale.
  default_effort: str | None = None
  # Effective pre-compaction capacity for this exact model. The composer uses
  # it before a chat has a run, so a new chat can show `0 / N` immediately
  # rather than waiting for the first provider event to establish the limit.
  context_window: int | None = None
  # Where the provider compacts this model's chats now, when that is a setting
  # of its own rather than the model's window (Claude). A finished run that
  # recorded a smaller window wins over it.
  compact_window: int | None = Field(default=None, exclude_if=lambda value: value is None)


class ModelRegistryResponse(BaseModel):
  """`GET /api/models` response shape."""

  # Map provider id → ordered list of models.
  providers: dict[str, list[ModelEntry]]
  defaults: dict[str, str] = Field(default_factory=dict)
  replacements: dict[str, dict[str, str]] = Field(default_factory=dict)


class ModelPrefsUpdate(BaseModel):
  """`PATCH /api/owner/model-prefs` body: only the models being changed.

  `hidden` maps a model id to true (hide it from the picker) or false (show
  it). Models not named keep their current visibility. Unknown ids are
  tolerated; they no-op until/unless the registry surfaces them again.
  """

  model_config = ConfigDict(extra="forbid")

  # One Save of the picker modal names at most the whole registry.
  hidden: dict[str, StrictBool] = Field(max_length=500)


class NotificationOut(BaseModel):
  id: str
  source_type: str
  source_id: str | None
  title: str
  body: str | None
  icon: str | None
  target: str | None
  # History may contain legacy/app-authored action shapes. Keep the read path
  # tolerant; clients parse executable actions fail-closed.
  actions: list | None
  progress: dict | None = None
  sent_at: datetime
  clicked_at: datetime | None
  # Null = not yet marked read (shows the panel's unread dot). Owner-only
  # surfaces return this schema, so it never reaches
  # app-scoped tokens.
  read_at: datetime | None

  @field_validator("sent_at", "clicked_at", "read_at", mode="before")
  @classmethod
  def restore_utc_offset(cls, value: datetime | None) -> datetime | None:
    """Make SQLite's naive notification datetimes honest at the API edge.

    Notification timestamps are written in UTC, but SQLite drops timezone
    metadata when reading them back. Without restoring it, JSON contains no
    offset and browsers reinterpret UTC wall time as local time.
    """
    if value is None:
      return None
    if value.tzinfo is None:
      return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)

  model_config = {"from_attributes": True}
