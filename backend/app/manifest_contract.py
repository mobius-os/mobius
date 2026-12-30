"""Dependency-free manifest contract shared by install and preflight."""

from collections.abc import Callable, Iterator, Mapping
import json
from pathlib import Path
from urllib.parse import unquote, urlparse
import posixpath
import re
import shlex
from typing import Any, Literal

# One Store listing image (icon, banner or screenshot). Small enough that a
# full listing upload (icon, banner and every screenshot, base64-encoded)
# stays below the API's request body cap.
STORE_LISTING_IMAGE_MAX_BYTES = 6 * 1024 * 1024
MAX_STORE_SCREENSHOTS = 5
# A Store category id (store.category), a slug the Store app defines. The
# listing editor shows and saves only this shape.
STORE_CATEGORY = re.compile(r"[a-z][a-z0-9-]{0,39}")

REQUIRED_STRING_FIELDS = ("id", "name", "version", "description", "entry")
BOOLEAN_PERMISSIONS = (
  "manage_apps",
  "manage_skills",
  "github_access",
  "github_connect",
  "filesystem_access",
  "connections_manage",
  "connect_manage",
  "identity_manage",
  "credits_manage",
  "railway_manage",
  "channels_manage",
  "store_review",
  "helper_activity_read",
  "use_devices",
  "location_history_read",
)
# What an app's service may pay for from the owner's credits, as
# ``"<seller handle>/<app>"`` entries naming the creators' priced apps.
# ``"*/<app>"`` names every creator's app of that name: a marketplace pays
# whichever creator listed what its buyer chose, so it cannot name them.
# ``"seller:<authority>.<id>/<app>"`` names one creator by its durable id at one
# credits service, so listing-bound Pay keeps paying them across a rename.
SPEND_CREDITS_TARGET = re.compile(
  r"(?:\*|[a-z0-9][a-z0-9_-]{0,39}|seller:[0-9a-f]{32}\.[0-9a-f]{8}-[0-9a-f]{4}-"
  r"[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/[A-Za-z0-9][A-Za-z0-9_.-]{0,79}"
)
SPEND_CREDITS_MAX = 16
# The owner's own priced apps whose sales an app's service may check by charge
# id: read-only, so it is its own permission rather than a spend grant.
CHECK_CREDITS_CHARGES_APP = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}")
CHECK_CREDITS_CHARGES_MAX = 16
# Names an app may list in `requires`, so a Möbius without one refuses that app
# version (needs_newer_mobius). Beyond the permissions: `publish_confirm`, the
# owner's confirm sheet and chat card for every pull request a GitHub app
# publishes under the owner's account (routes/github.PublishApproval);
# `store_confirm`, the sheet for Store publishing and private sharing
# (store_owner_grants).
RECOGNIZED_CAPABILITIES = (*BOOLEAN_PERMISSIONS, "spend_credits", "check_credits_charges", "publish_confirm",
                           "store_confirm")
SKILLS_COUNT_MAX = 5
# Wire protocols an app-secret model provider may declare. `responses` runs on
# the Codex engine; `anthropic_messages` runs on the Claude engine through the
# local model relay (see MODEL-PROVIDERS.md).
MODEL_PROVIDER_PROTOCOLS = ("responses", "anthropic_messages", "gemini")
# Bound on a provider's manifest `models`, and on the owner's chosen list that
# replaces it (`model_provider.chosen_models`). Rows an opted-in app adds at runtime
# (`model_provider.runtime_models`) have their own bound in
# app.app_runtime_models and pass the same row rules (`validate_model_rows`).
MANIFEST_MODELS_MAX = 32
MANIFEST_MAX_BYTES = 64 * 1024
# The one size bound for an app package: every file its manifest declares
# (entry, job, source files, static assets, storage seeds, icon), summed per
# declaration by `package_bytes`. Install holds a whole package from an
# untrusted host in memory to review, digest and write it, so the total is the
# real safety bound, and no single file or file kind has its own cap. Store
# publication bounds both its whole tree and this declared sum by the same
# number, so every app the Store accepts is installable. The Store host
# preserves releases up to 64 MiB too. What the shell can load is a separate,
# smaller bound on the compiled module
# (`app_compile_contract.COMPILED_MODULE_MAX_BYTES`): large data belongs in
# `static_assets`, fetched at runtime, rather than imported into the bundle.
PACKAGE_MAX_BYTES = 64 * 1024 * 1024
SKILL_MAX_BYTES = 256 * 1024
SYSTEM_PROMPT_MAX_BYTES = 256 * 1024
PROJECT_TEMPLATES_COUNT_MAX = 12
PROJECT_TEMPLATE_FILES_COUNT_MAX = 64
PROJECT_ARTIFACT_TYPES_COUNT_MAX = 12
PROJECT_ARTIFACT_EXTENSIONS_COUNT_MAX = 16
AGENT_ACTIVITIES_COUNT_MAX = 16
SERVICE_REQUEST_MAX_BYTES = 8 * 1024 * 1024
# Anonymous requests a minute one public app service accepts from all its
# visitors together. A public service may declare more, up to the cap, when its
# product needs a faster cadence; the owner accepts it on apply, so the reviewed
# number is the service's ceiling.
PUBLIC_SERVICE_REQUESTS_PER_MINUTE = 60
PUBLIC_SERVICE_REQUESTS_PER_MINUTE_MAX = 600
# One visitor may spend at most this fraction (1/N) of a service's allowance,
# never less than the default, so one visitor cannot spend every other's share.
PUBLIC_SERVICE_VISITOR_SHARES = 4
SERVICE_TRANSFER_MAX_BYTES = 60 * 1024 * 1024
SERVICE_ALIASES_MAX = 4
SERVICE_ROUTE_LIMITS_MAX = 16
SERVICE_ROUTE_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
SERVICE_ROUTE_PATH_MAX = 512
# A declared route is already in its one matched form: never percent-encoded
# (exchanges match the once-decoded path), never a query or fragment, and no
# whitespace or control characters that render ambiguously in review.
_SERVICE_ROUTE_PATH_FORBIDDEN = re.compile(r"[%?#\s\x00-\x1f\x7f-\x9f]")
AGENT_TOOLS_MAX = 16
AGENT_TOOL_DESCRIPTION_MAX = 2000
AGENT_TOOL_SCHEMA_MAX_BYTES = 8 * 1024
MAX_JOB_SHEBANG_BYTES = 256
_SLUG_OK = "abcdefghijklmnopqrstuvwxyz0123456789-_"
_SOURCE_FILES_MANAGED_PREFIXES = (
  "static/", "dist/", ".build/", "node_modules/",
)
_SOURCE_FILES_MANAGED_EXACT = frozenset((
  "index.jsx", ".gitignore", "init-cron.sh", ".mobius-static-assets.json",
))
_CRON_FIELD_OK = re.compile(r"[0-9\*/,\- ]+", re.ASCII)
# Debian cron's get_number reads each number into a MAX_TEMPSTR (1000) buffer
# and refuses the whole crontab install at 1000 digits; shorter zero-padded
# numbers such as `005` install fine.
_CRON_NUMBER_MAX_DIGITS = 999
_SKILL_FILENAME_OK = re.compile(r"^[a-z0-9][a-z0-9._-]*\.md$")
# A folder skill is `<id>/`: `<id>/SKILL.md` plus sibling markdown the entry
# links to relatively, mirroring installed ecosystem skills so progressive
# disclosure travels with the skill instead of pointing into app source.
_SKILL_FOLDER_OK = re.compile(r"^([a-z0-9][a-z0-9._-]*)/$")
FOLDER_SKILL_ENTRY = "SKILL.md"
_PACKAGE_ID_OK = re.compile(r"^[a-z0-9][a-z0-9._:-]{2,127}$")
_PYTHON_PROGRAM = re.compile(r"python(?:[0-9]+(?:\.[0-9]+)?)?")
_AGENT_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


class ManifestContractError(ValueError):
  pass


class MobiusMismatchError(ManifestContractError):
  """A sound manifest this Möbius cannot honour, because one side is behind.

  ``code`` says which side has to act, for a surface to offer the right step:
  ``needs_newer_mobius`` (the owner updates Möbius) or ``app_outdated`` (the
  app's maker updates it). The App Store reads these codes; a Möbius without
  them sent only the messages, whose openings it still recognizes.
  """

  def __init__(
    self, code: Literal["needs_newer_mobius", "app_outdated"], message: str,
  ):
    super().__init__(message)
    self.code = code


def mobius_mismatch(manifest: Mapping[str, Any]) -> MobiusMismatchError | None:
  """The mismatch install would refuse ``manifest`` for, or None.

  Another fault in the manifest is not a mismatch; install reports it itself.
  """
  try:
    validate_manifest_contract(manifest)
  except MobiusMismatchError as exc:
    return exc
  except (ValueError, TypeError, RecursionError):
    pass
  return None


def is_folder_skill_member(name: str) -> bool:
  """Whether a file directly inside a `<id>/` folder skill may ship with it."""
  return name == FOLDER_SKILL_ENTRY or _SKILL_FILENAME_OK.fullmatch(name) is not None


def folder_skill_id(entry: str) -> str | None:
  """The `<id>` of a `<id>/` folder-skill manifest entry, else None."""
  match = _SKILL_FOLDER_OK.fullmatch(entry)
  return match.group(1) if match else None


def skill_member_paths(manifest: dict) -> list[str]:
  """Every source file a validated manifest's `skills` materializes, in order.

  A root `<id>.md` entry is itself; a `<id>/` folder entry is `<id>/SKILL.md`
  followed by the other `source_files` directly inside that folder.
  """
  declared = [
    path for path in (manifest.get("source_files") or [])
    if isinstance(path, str)
  ]
  members: list[str] = []
  for entry in manifest.get("skills") or []:
    if not isinstance(entry, str):
      continue
    if _SKILL_FOLDER_OK.fullmatch(entry) is None:
      members.append(entry)
      continue
    members.append(entry + FOLDER_SKILL_ENTRY)
    members.extend(
      path for path in declared
      if path.startswith(entry) and path != entry + FOLDER_SKILL_ENTRY
    )
  return list(dict.fromkeys(members))


def _fail(message: str) -> None:
  raise ManifestContractError(message)


def job_interpreter(job: bytes) -> tuple[str, ...]:
  """Return the interpreter declared by one accepted scheduled job.

  Runtime choice belongs to the app package. Keeping the byte-level contract
  here lets Store install, local Apply, and execution reject the same invalid
  declaration instead of discovering it only when cron fires.
  """
  first_line = job.splitlines(keepends=True)[:1]
  line = first_line[0] if first_line else b""
  if len(line) > MAX_JOB_SHEBANG_BYTES:
    _fail(f"Schedule job shebang exceeds {MAX_JOB_SHEBANG_BYTES} bytes.")
  if not line.startswith(b"#!"):
    _fail("Schedule job is missing a shebang.")
  try:
    interpreter = tuple(shlex.split(line[2:].decode("utf-8").strip()))
  except (UnicodeDecodeError, ValueError) as exc:
    raise ManifestContractError("Schedule job has an invalid shebang.") from exc
  if not interpreter or not interpreter[0].startswith("/"):
    _fail("Schedule job shebang must name an absolute interpreter.")
  return interpreter


def python_lock(manifest) -> str | None:
  """The dependency lock a manifest declares for its own Python, or None.

  The one reading of ``python`` shared by validation and by the runtime
  lookup in ``app_python_env``, so the two cannot disagree.
  """
  python = manifest.get("python")
  if python is None:
    return None
  if not isinstance(python, Mapping) or set(python) != {"lock"}:
    _fail("Manifest `python` must contain only `lock`.")
  validate_repo_relative_path(python["lock"], "python.lock")
  return python["lock"]


def validate_setup(manifest) -> None:
  """Validate optional setup steps and native Debian dependency strings."""
  if not isinstance(manifest, Mapping):
    _fail("Manifest must be an object.")
  if "setup" not in manifest:
    return
  setup = manifest["setup"]
  if not isinstance(setup, Mapping) or set(setup) - {"steps", "apt"}:
    _fail("Manifest `setup` must be an object with only `steps` and `apt`.")
  steps = setup.get("steps", [])
  if not isinstance(steps, list):
    _fail("Manifest `setup.steps` must be an array.")
  for index, path in enumerate(steps):
    validate_repo_relative_path(path, f"setup.steps[{index}]")
  apt = setup.get("apt", [])
  if not isinstance(apt, list) or any(
    not isinstance(dependency, str) or not dependency.strip()
    or dependency.startswith("-") or "\x00" in dependency
    or "\n" in dependency or "\r" in dependency
    for dependency in apt
  ):
    _fail("Manifest `setup.apt` must be an array of Debian dependency strings.")


def python_job_arguments(interpreter: tuple[str, ...]) -> tuple[str, ...] | None:
  """The interpreter arguments of a Python job shebang, or None for another program.

  Supported forms are ``/path/to/pythonX[.Y] [args]`` and
  ``/usr/bin/env [-S] pythonX[.Y] [args]``. Anything else that names Python
  is rejected: in an app with its own environment it would otherwise run on
  the platform interpreter.
  """
  program, rest = interpreter[0], interpreter[1:]
  if posixpath.basename(program) == "env":
    if rest[:1] == ("-S",):
      rest = rest[1:]
    if rest and _PYTHON_PROGRAM.fullmatch(rest[0]):
      return rest[1:]
  elif _PYTHON_PROGRAM.fullmatch(posixpath.basename(program)):
    return rest
  if any("python" in posixpath.basename(token) for token in interpreter):
    _fail(
      "Schedule job shebang names Python in an unsupported form. In an app "
      "with a Python lock, use `#!/usr/bin/env python3` or an absolute Python "
      "path so the job runs with the app's environment."
    )
  return None


def validate_schedule_job(manifest, job: bytes) -> tuple[str, ...]:
  """Validate one app's job declaration against that app's manifest."""
  interpreter = job_interpreter(job)
  if python_lock(manifest) is not None:
    python_job_arguments(interpreter)
  return interpreter


def validate_slug_field(value, field: str) -> None:
  if not isinstance(value, str) or not value:
    _fail(f"Manifest `{field}` must be a non-empty string.")
  if any(ch not in _SLUG_OK for ch in value):
    _fail(
      f"Manifest `{field}` {value!r} contains invalid chars "
      "(allow a-z, 0-9, -, _)."
    )
  if value[0] in "-_":
    _fail(f"Manifest `{field}` must not start with '-' or '_', got {value!r}")
  if value.isdigit():
    _fail(
      f"Manifest `{field}` {value!r} must not be purely numeric — bare "
      "integers are reserved for the per-app storage path /data/apps/<id>."
    )


def validate_repo_relative_path(path: str, field: str) -> None:
  seed_hint = (
    " For storage_seeds, a string value is a repo-relative path that the"
    " installer fetches, not inline content. To seed literal text, put it in"
    " a repo file and point this key at that path; to store an inline JSON"
    " value, use a non-string (object/array/number/bool/null)."
  ) if field.startswith("storage_seeds.") else ""
  if not isinstance(path, str) or not path:
    _fail(f"Manifest `{field}` must be a non-empty string.{seed_hint}")
  parsed = urlparse(path)
  if (
    parsed.scheme or parsed.netloc or parsed.query or parsed.fragment
    or path.startswith("/") or "\\" in path
  ):
    _fail(
      f"Manifest `{field}` must be a relative path inside the app repo."
      f"{seed_hint}"
    )
  parts = [unquote(part) for part in path.split("/")]
  if any(part in ("", ".", "..") for part in parts):
    _fail(
      f"Manifest `{field}` must not contain empty, '.', or '..' segments."
      f"{seed_hint}"
    )
  if any("/" in part or "\\" in part for part in parts):
    _fail(
      f"Manifest `{field}` must not contain encoded path separators."
      f"{seed_hint}"
    )
  # Git owns its metadata directory and refuses to track any path inside it,
  # so a package naming one could never install; say so instead of failing
  # later inside Git with an unexplained server error.
  if any(part.lower() == ".git" for part in parts):
    _fail(
      f"Manifest `{field}` must not point inside a `.git` directory."
      f"{seed_hint}"
    )


def validate_storage_destination(path: str) -> None:
  """Validate a manifest storage destination using the runtime path rules."""
  if not isinstance(path, str) or not path:
    _fail("Manifest `storage_seeds` keys must be paths.")
  if ".." in path or path.startswith("/"):
    _fail(f"Invalid storage path: {path}")
  for character in path:
    if not (character.isalnum() or character in "._-/"):
      _fail(f"Invalid storage path char: {path}")


def validate_cron_expr(expr: str) -> None:
  if not isinstance(expr, str):
    _fail("schedule.default must be a string.")
  if not expr or expr[0] == "-":
    _fail(f"schedule.default must not be empty or start with '-': {expr!r}")
  if not _CRON_FIELD_OK.fullmatch(expr):
    _fail(
      f"schedule.default contains disallowed characters: {expr!r}. "
      "Allowed: digits, *, /, ,, -, whitespace."
    )
  fields = expr.split()
  if len(fields) != 5:
    _fail(f"schedule.default must have exactly 5 cron fields, got {expr!r}")
  bounds = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of month", 1, 31),
    ("month", 1, 12),
    ("day of week", 0, 7),
  )
  for field, (label, lower, upper) in zip(fields, bounds, strict=True):
    for item in field.split(","):
      if not item:
        _fail(f"schedule.default has an empty {label} item: {expr!r}")
      base, separator, step_text = item.partition("/")
      if separator:
        if (
          "/" in step_text or not step_text.isdigit()
          or len(step_text) > _CRON_NUMBER_MAX_DIGITS
        ):
          _fail(f"schedule.default has an invalid {label} step: {expr!r}")
        # Debian cron accepts a step only after `*` or `a-b`; `5/15` makes
        # it refuse the whole crontab install.
        if base != "*" and "-" not in base:
          _fail(
            f"schedule.default has a {label} step without `*` or a range "
            f"(use e.g. `5-59/15`): {expr!r}"
          )
        try:
          step = int(step_text)
        except ValueError:
          _fail(f"schedule.default has an invalid {label} step: {expr!r}")
        if not 1 <= step <= upper - lower + 1:
          _fail(f"schedule.default has an out-of-range {label} step: {expr!r}")
      if base == "*":
        continue
      start_text, dash, end_text = base.partition("-")
      if (
        not start_text.isdigit() or (dash and not end_text.isdigit())
        or "-" in end_text or len(start_text) > _CRON_NUMBER_MAX_DIGITS
        or len(end_text) > _CRON_NUMBER_MAX_DIGITS
      ):
        _fail(f"schedule.default has an invalid {label} value: {expr!r}")
      try:
        start = int(start_text)
        end = int(end_text) if dash else start
      except ValueError:
        _fail(f"schedule.default has an invalid {label} value: {expr!r}")
      if not lower <= start <= end <= upper:
        _fail(f"schedule.default has an out-of-range {label} value: {expr!r}")


def validate_manifest_offline(offline) -> None:
  if offline is None:
    return
  if not isinstance(offline, Mapping):
    _fail("Manifest `offline` must be an object.")
  if "reads" in offline and not isinstance(offline["reads"], bool):
    _fail("Manifest `offline.reads` must be a boolean.")
  if "writes" in offline and offline["writes"] not in ("queued", "none"):
    _fail("Manifest `offline.writes` must be one of queued/none.")
  if (
    "execution" in offline
    and offline["execution"] not in ("full", "partial", "none")
  ):
    _fail("Manifest `offline.execution` must be one of full/partial/none.")
  precache = offline.get("precache")
  if precache is not None:
    if not isinstance(precache, list):
      _fail("Manifest `offline.precache` must be an array.")
    for index, path in enumerate(precache):
      validate_repo_relative_path(path, f"offline.precache[{index}]")


def static_asset_entries(value) -> dict[str, str]:
  if not value:
    return {}
  if isinstance(value, list):
    entries = {}
    for index, path in enumerate(value):
      if not isinstance(path, str):
        _fail(f"Manifest `static_assets[{index}]` must be a path.")
      entries[path] = path
    return entries
  if isinstance(value, Mapping):
    entries = {}
    for dest, src in value.items():
      if not isinstance(dest, str) or not isinstance(src, str):
        _fail("Manifest `static_assets` entries must map paths to paths.")
      entries[dest] = src
    return entries
  _fail("Manifest `static_assets` must be an object or array.")


# These runtime features can load dependencies beyond the JavaScript
# bundle. The contract requires executable entries to be declared, so those
# files are protected by package_input_paths/source_files. Keep a denylist:
# an allowlist would reject inert Store metadata without improving the proof.
# Unknown fields are inert because the platform never reads them; when adding
# a runtime feature, include it here if it can load undeclared dependencies.
EXECUTABLE_MANIFEST_FIELDS = frozenset({
  "service", "setup", "schedule", "python", "agent_activities", "tools",
  "project_templates", "model_provider",
})


def package_input_paths(manifest: Mapping) -> Iterator[str]:
  """Yield every repo-relative file declared by a validated manifest.

  Order is entry, icon, schedule job, source_files, static-asset sources, then
  file seeds. Collections keep declaration order; separate destinations using
  the same source each count. List-form static assets count each path once.
  Static destinations and inline JSON seeds are not source files. mobius.json
  itself is excluded: its bytes have a separate manifest cap. Other file-backed
  features (services, setup, prompts, skills) must appear in source_files.
  """
  schedule = manifest.get("schedule")
  static_sources = static_asset_entries(manifest.get("static_assets") or {}).values()
  declared = (
    manifest.get("entry"),
    manifest.get("icon"),
    schedule.get("job") if isinstance(schedule, Mapping) else None,
    *(manifest.get("source_files") or []),
    *static_sources,
    *(manifest.get("storage_seeds") or {}).values(),
  )
  for rel in declared:
    if isinstance(rel, str) and rel:
      yield rel


def package_bytes(manifest: Mapping, size_of: Callable[[str], int]) -> int:
  """Sum declared inputs per written destination, including source aliases.

  Each alias consumes the budget again because each destination is written
  separately. Install, local apply, validation and publication use this same
  sum. Inline seeds are bounded by the manifest cap. `size_of` returns 0 for a
  missing file; the caller's content validation reports that missing input.
  """
  return sum(size_of(rel) for rel in package_input_paths(manifest))


def size_on_disk(root: Path, rel: str) -> int:
  """A declared file's size from its metadata, or 0 when it is not a file."""
  path = root / rel
  return path.stat().st_size if path.is_file() else 0


def package_bytes_on_disk(root: Path, manifest: Mapping) -> int:
  """`package_bytes` for a source tree, from file metadata before any read."""
  return package_bytes(manifest, lambda rel: size_on_disk(root, rel))


def package_limit_message(declared: int) -> str:
  """The one refusal every path gives for a package over the bound."""
  return (
    f"This app declares {declared} bytes of files, more than the "
    f"{PACKAGE_MAX_BYTES // (1024 * 1024)} MiB app package limit."
  )


def service_route_key(path: str) -> str:
  """The canonical route an exchange path is matched by: `/` plus its non-empty segments.

  HTTP routes deliver the once-decoded path without a leading slash, tool calls
  use `/tools/<name>` and platform policies a bare relative path; all three
  name the same route through this one form. It never decodes again, resolves
  dot segments, or folds case: the app owns its route identity.
  """
  return "/" + "/".join(segment for segment in path.split("/") if segment)


def is_service_route_path(path) -> bool:
  """Whether a declared route-limit path is already exactly its canonical key."""
  return (
    isinstance(path, str)
    and 1 < len(path) <= SERVICE_ROUTE_PATH_MAX
    and service_route_key(path) == path
    and not any(segment in (".", "..") for segment in path.split("/"))
    and _SERVICE_ROUTE_PATH_FORBIDDEN.search(path) is None
  )


def accepted_service_max_bytes(service: Mapping) -> int | None:
  """A stored service's whole per-direction ceiling, or None when not exactly well formed.

  The one reading of an accepted `max_request_bytes`/`max_response_bytes`
  pair, shared by runtime enforcement and update review. Both directions must
  be the same integer (not a bool or float that merely compares equal) within
  the platform maximum. A service accepted before these fields existed had the
  8 MiB default.
  """
  request_bytes = service.get("max_request_bytes", SERVICE_REQUEST_MAX_BYTES)
  response_bytes = service.get("max_response_bytes", SERVICE_REQUEST_MAX_BYTES)
  if (
    type(request_bytes) is not int or type(response_bytes) is not int
    or request_bytes != response_bytes
    or not 1 <= request_bytes <= SERVICE_TRANSFER_MAX_BYTES
  ):
    return None
  return request_bytes


def accepted_service_route_limits(
  route_limits, max_bytes: int | None = None,
) -> dict[tuple[str, str], int] | None:
  """Accepted route ceilings by (method, path), or None when not exactly well formed.

  The one reading of a stored contract's `service.route_limits`, shared by
  runtime enforcement and update review so neither can accept a shape the
  other refuses. An accepted contract is not trusted: every entry must be
  exactly what `contract_from_manifest` emits. `max_bytes` additionally
  bounds each ceiling by the service's whole grant.
  """
  if not isinstance(route_limits, list) or len(route_limits) > SERVICE_ROUTE_LIMITS_MAX:
    return None
  routes: dict[tuple[str, str], int] = {}
  for limit in route_limits:
    if not isinstance(limit, dict) or set(limit) != {
      "method", "path", "max_request_bytes", "max_response_bytes",
    }:
      return None
    method, path = limit["method"], limit["path"]
    request_bytes, response_bytes = limit["max_request_bytes"], limit["max_response_bytes"]
    # Validate both selectors before using them as a key: an unhashable or
    # non-canonical stored value is malformed, never an exception.
    if not isinstance(method, str) or method not in SERVICE_ROUTE_METHODS:
      return None
    if not is_service_route_path(path):
      return None
    if (
      type(request_bytes) is not int or type(response_bytes) is not int
      or request_bytes != response_bytes or request_bytes < 1
      or (max_bytes is not None and request_bytes > max_bytes)
      or (method, path) in routes
    ):
      return None
    routes[(method, path)] = request_bytes
  return routes


def validate_service_route_limits(route_limits, max_bytes: int) -> None:
  """Validate the reviewed per-route ceilings that narrow a service's grant."""
  if not isinstance(route_limits, list) or len(route_limits) > SERVICE_ROUTE_LIMITS_MAX:
    _fail(
      "Manifest `service.route_limits` must be an array with at most "
      f"{SERVICE_ROUTE_LIMITS_MAX} entries."
    )
  seen: set[tuple[str, str]] = set()
  for index, limit in enumerate(route_limits):
    field = f"service.route_limits[{index}]"
    if not isinstance(limit, Mapping) or set(limit) != {"method", "path", "max_bytes"}:
      _fail(f"Manifest `{field}` must contain exactly `method`, `path`, and `max_bytes`.")
    method = limit["method"]
    if not isinstance(method, str) or method not in SERVICE_ROUTE_METHODS:
      _fail(f"Manifest `{field}.method` must be one of GET, POST, PUT, PATCH, or DELETE.")
    path = limit["path"]
    if not is_service_route_path(path):
      _fail(
        f"Manifest `{field}.path` must be an absolute canonical path of non-empty "
        f"segments, at most {SERVICE_ROUTE_PATH_MAX} characters, without a "
        "trailing slash, dot segments, percent-encoding, query, fragment, "
        "whitespace, or control characters."
      )
    route_bytes = limit["max_bytes"]
    if type(route_bytes) is not int or not 1 <= route_bytes <= max_bytes:
      _fail(
        f"Manifest `{field}.max_bytes` must be an integer from 1 byte to the "
        "service's `max_bytes`."
      )
    if (method, path) in seen:
      _fail(f"Manifest `service.route_limits` repeats {method} {path}.")
    seen.add((method, path))


def _validate_running_label(running_label, field: str) -> None:
  if (
    not isinstance(running_label, str)
    or not running_label.strip()
    or len(running_label) > 160
  ):
    _fail(f"Manifest `{field}.running_label` must be 1-160 characters.")


def validate_agent_tools(tools, *, has_service: bool) -> None:
  """Validate the tools an app contributes to every agent run.

  A tool is only a declaration: the platform calls it through the app's own
  reviewed `service`, so there is no second execution path to review.
  """
  if not has_service:
    _fail(
      "Manifest `tools` requires a `service`: the platform calls each tool "
      "through the app's service."
    )
  if not isinstance(tools, list) or len(tools) > AGENT_TOOLS_MAX:
    _fail(f"Manifest `tools` must be an array with at most {AGENT_TOOLS_MAX} entries.")
  names: set[str] = set()
  for index, tool in enumerate(tools):
    field = f"tools[{index}]"
    if not isinstance(tool, Mapping) or not (
      {"name", "description", "input_schema"} <= set(tool)
      <= {
        "name", "description", "input_schema", "always_load", "routine",
        "owner_approval", "result_independent",
      }
    ):
      _fail(
        f"Manifest `{field}` must contain `name`, `description`, and "
        "`input_schema`, and optionally `always_load`, `routine` and "
        "`owner_approval`."
      )
    for flag in ("always_load", "routine", "owner_approval"):
      if not isinstance(tool.get(flag, False), bool):
        _fail(f"Manifest `{field}.{flag}` must be true or false.")
    # Retired: `result_independent` once routed calls through a hidden reply
    # channel. Published manifests may still carry it, so it stays valid and
    # has no effect; every tool call is an ordinary result-bearing call.
    if not isinstance(tool.get("result_independent", False), bool):
      _fail(f"Manifest `{field}.result_independent` must be true or false.")
    name = tool["name"]
    if not isinstance(name, str) or _AGENT_TOOL_NAME.fullmatch(name) is None:
      _fail(f"Manifest `{field}.name` must match `^[a-z][a-z0-9_]{{0,39}}$`.")
    if name in names:
      _fail(f"Manifest `tools` repeats the name {name!r}.")
    names.add(name)
    description = tool["description"]
    if (
      not isinstance(description, str)
      or not description.strip()
      or len(description) > AGENT_TOOL_DESCRIPTION_MAX
    ):
      _fail(
        f"Manifest `{field}.description` must be 1-"
        f"{AGENT_TOOL_DESCRIPTION_MAX} characters."
      )
    schema = tool["input_schema"]
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
      _fail(f"Manifest `{field}.input_schema` must be a JSON Schema object type.")
    try:
      encoded = json.dumps(schema, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
      raise ManifestContractError(
        f"Manifest `{field}.input_schema` must be plain JSON."
      ) from exc
    if len(encoded) > AGENT_TOOL_SCHEMA_MAX_BYTES:
      _fail(
        f"Manifest `{field}.input_schema` exceeds "
        f"{AGENT_TOOL_SCHEMA_MAX_BYTES} bytes."
      )


# An owner-chosen model list lives in one file at the top of the app's storage.
CHOSEN_MODELS_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.json")


def validate_model_rows(
  entries: list, *, protocol: str, subject: str, reserved: frozenset[str] = frozenset(),
) -> set[str]:
  """Validate a provider's model rows; return their ids.

  The one row contract for manifest-declared models, the owner's chosen list
  and the rows an opted-in app adds at runtime. ``reserved`` ids (the
  manifest's own models, for runtime rows) count as already taken. Counting
  rows is the caller's: the sources have different bounds.
  """
  # A declared effort must survive every launch path on the protocol's
  # engine: Responses-only values cannot be sent to Claude or dropped by
  # its helper/compaction dispatchers.
  messages = protocol == "anthropic_messages"
  allowed_efforts = (
    {"low", "medium", "high", "max"}
    if messages
    else {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}
  )
  ids: set[str] = set()
  for index, entry in enumerate(entries):
    if not isinstance(entry, Mapping) or set(entry) - {"id", "label", "effort_levels", "context_window", "input_modalities", "auto_compact_token_limit"} or not {"id", "label"}.issubset(entry):
      _fail(f"{subject}[{index}] has invalid fields.")
    model_id = entry["id"]
    if not isinstance(model_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model_id) or model_id in ids or model_id in reserved:
      _fail(f"{subject} ids must be unique, bounded wire IDs.")
    ids.add(model_id)
    if not isinstance(entry["label"], str) or not 1 <= len(entry["label"].strip()) <= 100:
      _fail(f"{subject} labels must be 1–100 characters.")
    efforts = entry.get("effort_levels")
    # On the Claude engine an empty list means the model takes no effort,
    # so the owner's default effort is not sent (Responses has `none`).
    # Unique values from the protocol's vocabulary bound the list's length.
    if efforts is not None and (not isinstance(efforts, list) or (not efforts and not messages)
        or not all(isinstance(value, str) and value in allowed_efforts for value in efforts)
        or len(set(efforts)) != len(efforts)):
      _fail(f"{subject} effort_levels contains unsupported or duplicate values.")
    window = entry.get("context_window")
    if window is not None and (isinstance(window, bool) or not isinstance(window, int) or not 1024 <= window <= 10_000_000):
      _fail(f"{subject} context_window must be an integer between 1024 and 10000000.")
    modalities = entry.get("input_modalities")
    if modalities is not None and (not isinstance(modalities, list)
        or modalities not in (["text"], ["text", "image"])):
      _fail(f"{subject} input_modalities must be text or text and image.")
    compact = entry.get("auto_compact_token_limit")
    if compact is not None and (isinstance(compact, bool) or not isinstance(compact, int)
        or not 1024 <= compact <= (window or 10_000_000)):
      _fail(f"{subject} auto_compact_token_limit must fit its context window.")
  return ids


def validate_provider_models(
  entries: object, default_model: object, protocol: str,
  *, subject: str = "Manifest `model_provider.models`",
) -> None:
  """One rule set for a provider's whole model list, wherever it comes from.

  The reviewed manifest and the owner's chosen list (read at runtime from app
  storage) replace each other in the same pickers, engine catalogues and
  relay, so they share the manifest's bound, row rules and default check.
  Raises ManifestContractError.
  """
  if not isinstance(entries, list) or not 1 <= len(entries) <= MANIFEST_MODELS_MAX:
    _fail(f"{subject} must contain 1–{MANIFEST_MODELS_MAX} models.")
  ids = validate_model_rows(entries, protocol=protocol, subject=subject)
  if default_model not in ids:
    _fail("Manifest `model_provider.default_model` must name a declared model.")


def canonical_model_row(entry: Mapping) -> dict:
  """A valid model row with each optional field given as ``null`` left out.

  The row rules accept ``null`` for an optional field, but every reader takes
  its default only for a missing key (``row.get("effort_levels", ...)``), so
  a stored or served ``null`` would reach them as a value. Claude's explicit
  empty ``effort_levels`` (no effort) is a value and stays.
  """
  return {key: value for key, value in entry.items() if value is not None}


def _refuse_mobius_mismatch(manifest: Mapping) -> None:
  """Refuse a manifest that this Möbius is too old, or too new, to honour.

  Runs before the feature validators: a release built for a newer Möbius is the
  likeliest to use a value they do not know, and their message would hide that
  Möbius is what has to change. A removed permission goes first, because
  updating Möbius does not help an app that uses one.
  """
  permissions = manifest.get("permissions", {})
  if not isinstance(permissions, Mapping):
    _fail("Manifest `permissions` must be an object.")
  removed_job_permissions = {
    "background_agent", "job_authority",
  }.intersection(permissions)
  if removed_job_permissions:
    names = ", ".join(
      f"`permissions.{name}`" for name in sorted(removed_job_permissions)
    )
    raise MobiusMismatchError(
      "app_outdated",
      f"Manifest permission {names} has been removed; server-side app jobs "
      "run as ordinary Möbius processes.",
    )
  if "job_secret_read" in permissions:
    raise MobiusMismatchError(
      "app_outdated",
      "Manifest permission `permissions.job_secret_read` has been removed; apps "
      "never read key values. Ask for a key with POST /api/keys/requests and "
      "use it through /api/keys/use (see 'Keys' in the building-apps guide).",
    )

  # Required platform capabilities fail loudly on older Möbius builds rather
  # than installing an app whose essential grant can never become effective.
  requires = manifest.get("requires", [])
  if not isinstance(requires, list) or not all(
    isinstance(name, str) for name in requires
  ):
    _fail("Manifest `requires` must be a list of capability names.")
  unmet = [name for name in requires if name not in RECOGNIZED_CAPABILITIES]
  if unmet:
    raise MobiusMismatchError(
      "needs_newer_mobius",
      "This app requires capabilities this Möbius build does not provide: "
      + ", ".join(sorted(set(unmet)))
      + ". Update Möbius, then install.",
    )

  from app.app_capabilities import RUNTIME_CAPABILITY_DEFINITIONS
  declared = manifest.get("capabilities")
  if not isinstance(declared, Mapping):
    return
  for name in sorted(declared):
    definition = RUNTIME_CAPABILITY_DEFINITIONS.get(name)
    if definition is None:
      raise MobiusMismatchError(
        "needs_newer_mobius",
        f"Unknown capability `{name}`. An app that uses it needs a newer "
        "Möbius.",
      )
    asked = declared[name]
    version = asked.get("version") if isinstance(asked, Mapping) else None
    if type(version) is int and version > definition["version"]:
      raise MobiusMismatchError(
        "needs_newer_mobius",
        f"Capability `{name}` version {version} needs a newer Möbius.",
      )


def validate_manifest_contract(manifest) -> None:
  """Validate every manifest shape/path rule enforced before installation."""
  if not isinstance(manifest, Mapping):
    _fail("Manifest must be a JSON object.")
  invalid_required = [
    field for field in REQUIRED_STRING_FIELDS
    if not isinstance(manifest.get(field), str) or not manifest[field].strip()
  ]
  if invalid_required:
    _fail(
      "Manifest required fields must be non-empty strings: "
      + ", ".join(invalid_required)
      + "."
    )

  mid = manifest["id"]
  validate_slug_field(mid, "id")
  _refuse_mobius_mismatch(manifest)
  model_provider = manifest.get("model_provider")
  if model_provider is not None:
    if not isinstance(model_provider, Mapping):
      _fail("Manifest `model_provider` must be an object.")
    # The identity_broker transport is inert: the platform owns the Möbius
    # service-discovered catalogue and the registry skips this declaration.
    # It stays valid, and reserved to the reviewed `identity` app, so
    # installed copies and the published Möbius · You package keep applying.
    broker = model_provider.get("transport") == "identity_broker"
    expected = {"name", "base_url", "models", "default_model"}
    expected |= {"transport"} if broker else {"secret_name"}
    # App-secret providers may name their wire protocol; omission means the
    # original OpenAI Responses contract. `runtime_models: true` lets the app
    # add and remove further models of this same provider while installed.
    # `chosen_models` names the app-storage file holding the owner's own pick
    # from the provider's catalogue (MODEL-PROVIDERS.md, Owner-chosen models).
    optional = set() if broker else {"protocol", "runtime_models", "chosen_models"}
    if not expected <= set(model_provider) <= expected | optional:
      _fail("Manifest `model_provider` has invalid fields for its transport.")
    if not isinstance(model_provider.get("runtime_models", False), bool):
      _fail("Manifest `model_provider.runtime_models` must be true or false.")
    if model_provider.get("protocol", "responses") not in MODEL_PROVIDER_PROTOCOLS:
      _fail("Manifest `model_provider.protocol` must be `responses`, `anthropic_messages` or `gemini`.")
    if not isinstance(model_provider["name"], str) or not 1 <= len(model_provider["name"].strip()) <= 80:
      _fail("Manifest `model_provider.name` must be 1–80 characters.")
    url = urlparse(model_provider["base_url"] if isinstance(model_provider["base_url"], str) else "")
    if broker:
      if (manifest.get("id") != "identity"
          or (manifest.get("permissions") or {}).get("identity_manage") is not True
          or model_provider["base_url"] != "http://127.0.0.1:8765/v1"):
        _fail("The protected identity broker is only available to the Möbius · You integration.")
    else:
      if (url.scheme != "https" or not url.hostname or url.username or url.password
          or url.query or url.fragment or url.params):
        _fail("Manifest `model_provider.base_url` must be an HTTPS API base URL without credentials or query.")
      secret_name = model_provider["secret_name"]
      if not isinstance(secret_name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", secret_name):
        _fail("Manifest `model_provider.secret_name` must name the key the app asks for.")
    chosen = model_provider.get("chosen_models")
    if chosen is not None and (not isinstance(chosen, str) or not CHOSEN_MODELS_FILE.fullmatch(chosen)):
      _fail("Manifest `model_provider.chosen_models` must name a `.json` file at the top of the app's storage.")
    validate_provider_models(
      model_provider["models"], model_provider["default_model"],
      model_provider.get("protocol", "responses"),
    )
  package_id = manifest.get("package_id")
  if package_id is not None and (
    not isinstance(package_id, str)
    or _PACKAGE_ID_OK.fullmatch(package_id) is None
  ):
    _fail(
      "Manifest `package_id` must be 3-128 lowercase letters, digits, or "
      "the characters '.', '_', ':', and '-', starting with a letter or digit."
    )
  moved_to = manifest.get("moved_to")
  if moved_to is not None:
    if package_id is None:
      _fail("Manifest `moved_to` requires `package_id`.")
    if not isinstance(moved_to, Mapping) or set(moved_to) != {"manifest_url"}:
      _fail("Manifest `moved_to` must contain only `manifest_url`.")
    moved_url = moved_to.get("manifest_url")
    if not isinstance(moved_url, str) or not moved_url:
      _fail("Manifest `moved_to.manifest_url` must be a non-empty string.")
    parsed_moved = urlparse(moved_url)
    if (
      parsed_moved.scheme != "https"
      or not parsed_moved.netloc
      or parsed_moved.username is not None
      or parsed_moved.password is not None
      or parsed_moved.query
      or parsed_moved.fragment
    ):
      _fail(
        "Manifest `moved_to.manifest_url` must be an absolute HTTPS URL "
        "without credentials, query, or fragment."
      )
  previous_id = manifest.get("previous_id")
  if previous_id is not None:
    validate_slug_field(previous_id, "previous_id")
    if previous_id == mid:
      _fail("Manifest `previous_id` must differ from `id`.")
  previous_manifest_url = manifest.get("previous_manifest_url")
  if previous_manifest_url is not None:
    if previous_id is None:
      _fail("Manifest `previous_manifest_url` requires `previous_id`.")
    if not isinstance(previous_manifest_url, str) or not previous_manifest_url:
      _fail("Manifest `previous_manifest_url` must be a non-empty string.")
    parsed_previous = urlparse(previous_manifest_url)
    if (
      parsed_previous.scheme != "https"
      or not parsed_previous.netloc
      or parsed_previous.username is not None
      or parsed_previous.password is not None
      or parsed_previous.query
      or parsed_previous.fragment
    ):
      _fail(
        "Manifest `previous_manifest_url` must be an absolute HTTPS URL "
        "without credentials, query, or fragment."
      )

  validate_repo_relative_path(manifest["entry"], "entry")
  if manifest["entry"] != "index.jsx":
    _fail(
      "Manifest `entry` must be `index.jsx`; the editor and explicit "
      "app-apply lifecycle use that canonical entrypoint."
    )
  if manifest.get("icon") is not None:
    validate_repo_relative_path(manifest["icon"], "icon")

  for field in ("offline_capable", "embeds_agent", "shell_shortcuts", "owner_confirm"):
    if field in manifest and not isinstance(manifest[field], bool):
      _fail(f"Manifest `{field}` must be a boolean.")
  if "agent_role" in manifest:
    # Ignoring it would leave the app undeclared, which is full access.
    _fail(
      "Manifest `agent_role` is now `agent`: "
      '{"scope": "tools|read|edit|admin", "allow_tools": [...], "reason": "..."}.'
    )
  if manifest.get("agent") is not None:
    from app.agent_roles import normalize_declaration
    try:
      normalize_declaration(manifest["agent"])
    except ValueError as exc:
      _fail(str(exc))

  from app import app_contributions
  try:
    app_contributions.normalize(manifest)
  except app_contributions.ContributionError as exc:
    _fail(str(exc))

  permissions = manifest.get("permissions", {})
  for field in ("cross_app_access", "share_with_apps", "shared_memory"):
    if permissions.get(field, "none") not in ("none", "read", "write"):
      _fail(f"Manifest `permissions.{field}` must be one of none/read/write.")
  if permissions.get("chat_log_access", "none") not in (
    "none", "summary", "summary_with_deleted",
  ):
    _fail(
      "Manifest `permissions.chat_log_access` must be one of "
      "none/summary/summary_with_deleted."
    )
  targets = permissions.get("spend_credits", [])
  if (
    not isinstance(targets, list) or len(targets) > SPEND_CREDITS_MAX
    or any(not isinstance(target, str) or not SPEND_CREDITS_TARGET.fullmatch(target)
           for target in targets)
    or len(set(targets)) != len(targets)
  ):
    _fail(
      "Manifest `permissions.spend_credits` must list up to "
      f"{SPEND_CREDITS_MAX} unique \"<seller>/<app>\" or \"*/<app>\" entries it may pay for."
    )
  checked_apps = permissions.get("check_credits_charges", [])
  if (
    not isinstance(checked_apps, list) or len(checked_apps) > CHECK_CREDITS_CHARGES_MAX
    or any(not isinstance(app, str) or not CHECK_CREDITS_CHARGES_APP.fullmatch(app)
           for app in checked_apps)
    or len(set(checked_apps)) != len(checked_apps)
  ):
    _fail(
      "Manifest `permissions.check_credits_charges` must list up to "
      f"{CHECK_CREDITS_CHARGES_MAX} unique priced app names whose charges it checks."
    )
  for field in BOOLEAN_PERMISSIONS:
    if field in permissions and not isinstance(permissions[field], bool):
      _fail(f"Manifest `permissions.{field}` must be a boolean.")

  project_templates = manifest.get("project_templates")
  if project_templates is not None:
    if not isinstance(project_templates, list):
      _fail("Manifest `project_templates` must be an array.")
    if len(project_templates) > PROJECT_TEMPLATES_COUNT_MAX:
      _fail(
        "Manifest has too many project_templates "
        f"(max {PROJECT_TEMPLATES_COUNT_MAX})."
      )
    seen_template_ids = set()
    for index, template in enumerate(project_templates):
      field = f"project_templates[{index}]"
      if not isinstance(template, Mapping):
        _fail(f"Manifest `{field}` must be an object.")
      template_id = template.get("id")
      validate_slug_field(template_id, f"{field}.id")
      if template_id in seen_template_ids:
        _fail(f"Manifest `{field}.id` duplicates {template_id!r}.")
      seen_template_ids.add(template_id)
      if not isinstance(template.get("name"), str) or not template["name"].strip():
        _fail(f"Manifest `{field}.name` must be a non-empty string.")
      if "retired" in template and not isinstance(template["retired"], bool):
        _fail(f"Manifest `{field}.retired` must be a boolean.")
      for text_field in ("description", "guidance", "kind"):
        value = template.get(text_field)
        if value is not None and not isinstance(value, str):
          _fail(f"Manifest `{field}.{text_field}` must be a string.")
      for list_field in ("skills", "dependencies"):
        values = template.get(list_field, [])
        if not isinstance(values, list) or any(
          not isinstance(value, str) or not value.strip() for value in values
        ):
          _fail(f"Manifest `{field}.{list_field}` must be an array of strings.")
      previews = template.get("previews", [])
      if not isinstance(previews, list) or len(previews) > 8:
        _fail(f"Manifest `{field}.previews` must be an array with at most 8 entries.")
      seen_preview_ids = set()
      raw_artifact_types = template.get("artifact_types", [])
      declared_artifact_type_ids = {
        value.get("id") for value in raw_artifact_types
        if isinstance(value, Mapping)
      } if isinstance(raw_artifact_types, list) else set()
      for preview_index, preview in enumerate(previews):
        preview_field = f"{field}.previews[{preview_index}]"
        if not isinstance(preview, Mapping):
          _fail(f"Manifest `{preview_field}` must be an object.")
        preview_id = preview.get("id")
        validate_slug_field(preview_id, f"{preview_field}.id")
        if preview_id in seen_preview_ids:
          _fail(f"Manifest `{preview_field}.id` duplicates {preview_id!r}.")
        seen_preview_ids.add(preview_id)
        if not isinstance(preview.get("name"), str) or not preview["name"].strip():
          _fail(f"Manifest `{preview_field}.name` must be a non-empty string.")
        validate_repo_relative_path(preview.get("source"), f"{preview_field}.source")
        builder = preview.get("builder")
        validate_slug_field(builder, f"{preview_field}.builder")
        if builder not in declared_artifact_type_ids:
          _fail(
            f"Manifest `{preview_field}.builder` must name one of this "
            "template's artifact_types."
          )
      actions = template.get("actions", [])
      if not isinstance(actions, list) or len(actions) > 8:
        _fail(f"Manifest `{field}.actions` must be an array with at most 8 entries.")
      seen_action_ids = set()
      for action_index, action in enumerate(actions):
        action_field = f"{field}.actions[{action_index}]"
        if not isinstance(action, Mapping):
          _fail(f"Manifest `{action_field}` must be an object.")
        action_id = action.get("id")
        validate_slug_field(action_id, f"{action_field}.id")
        if action_id in seen_action_ids:
          _fail(f"Manifest `{action_field}.id` duplicates {action_id!r}.")
        seen_action_ids.add(action_id)
        if not isinstance(action.get("name"), str) or not action["name"].strip():
          _fail(f"Manifest `{action_field}.name` must be a non-empty string.")
        prompt = action.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
          _fail(f"Manifest `{action_field}.prompt` must be 1-4000 characters.")
      files = template.get("files", {})
      if not isinstance(files, Mapping):
        _fail(f"Manifest `{field}.files` must be an object.")
      if len(files) > PROJECT_TEMPLATE_FILES_COUNT_MAX:
        _fail(
          f"Manifest `{field}.files` has too many entries "
          f"(max {PROJECT_TEMPLATE_FILES_COUNT_MAX})."
        )
      for destination, source in files.items():
        validate_repo_relative_path(destination, f"{field}.files.{destination}")
        validate_repo_relative_path(source, f"{field}.files.{destination}")

      artifact_types = template.get("artifact_types", [])
      if (
        not isinstance(artifact_types, list)
        or len(artifact_types) > PROJECT_ARTIFACT_TYPES_COUNT_MAX
      ):
        _fail(
          f"Manifest `{field}.artifact_types` must be an array with at most "
          f"{PROJECT_ARTIFACT_TYPES_COUNT_MAX} entries."
        )
      seen_artifact_type_ids = set()
      for artifact_index, artifact_type in enumerate(artifact_types):
        artifact_field = f"{field}.artifact_types[{artifact_index}]"
        if not isinstance(artifact_type, Mapping):
          _fail(f"Manifest `{artifact_field}` must be an object.")
        artifact_type_id = artifact_type.get("id")
        validate_slug_field(artifact_type_id, f"{artifact_field}.id")
        if artifact_type_id in seen_artifact_type_ids:
          _fail(f"Manifest `{artifact_field}.id` duplicates {artifact_type_id!r}.")
        seen_artifact_type_ids.add(artifact_type_id)
        if (
          not isinstance(artifact_type.get("name"), str)
          or not artifact_type["name"].strip()
        ):
          _fail(f"Manifest `{artifact_field}.name` must be a non-empty string.")
        extensions = artifact_type.get("extensions")
        if (
          not isinstance(extensions, list)
          or not extensions
          or len(extensions) > PROJECT_ARTIFACT_EXTENSIONS_COUNT_MAX
          or any(
            not isinstance(extension, str)
            or re.fullmatch(r"[a-z0-9]{1,16}", extension) is None
            for extension in extensions
          )
        ):
          _fail(
            f"Manifest `{artifact_field}.extensions` must be 1-"
            f"{PROJECT_ARTIFACT_EXTENSIONS_COUNT_MAX} lowercase file extensions."
          )
        if artifact_type.get("preview") not in {"html", "pdf", "image"}:
          _fail(f"Manifest `{artifact_field}.preview` must be html, pdf, or image.")
        script = artifact_type.get("script")
        validate_repo_relative_path(script, f"{artifact_field}.script")
        if not script.endswith(".sh"):
          _fail(
            f"Manifest `{artifact_field}.script` must be a .sh source file."
          )
        declared_sources = manifest.get("source_files")
        if not isinstance(declared_sources, list) or script not in declared_sources:
          _fail(
            f"Manifest `{artifact_field}.script` must also be listed in "
            "`source_files` so every install contains the reviewed builder."
          )
        output = artifact_type.get("output")
        if not isinstance(output, str) or not output or len(output) > 256:
          _fail(f"Manifest `{artifact_field}.output` must be a non-empty string.")
        placeholders = set(re.findall(r"\{([^{}]+)\}", output))
        if placeholders - {"source", "stem"}:
          _fail(
            f"Manifest `{artifact_field}.output` uses unsupported placeholders."
          )
        rendered_output = output.replace("{source}", "source/index.html").replace(
          "{stem}", "index",
        )
        validate_repo_relative_path(rendered_output, f"{artifact_field}.output")

  # Runtime capabilities are normalized by the same canonical registry used
  # to build the owner-reviewable install contract. Keep a single definition
  # of names, versions, limits, and failure semantics.
  from app.app_capabilities import (
    normalize_public_access, normalize_runtime_capabilities,
  )
  try:
    normalize_public_access(dict(manifest))
  except ValueError as exc:
    _fail(str(exc))
  try:
    normalize_runtime_capabilities(dict(manifest))
  except ValueError as exc:
    _fail(str(exc))

  validate_manifest_offline(manifest.get("offline"))

  seeds = manifest.get("storage_seeds", {})
  if seeds is not None and not isinstance(seeds, Mapping):
    _fail("Manifest `storage_seeds` must be an object.")
  for sub, value in (seeds or {}).items():
    validate_storage_destination(sub)
    if isinstance(value, str):
      validate_repo_relative_path(value, f"storage_seeds.{sub}")

  static_assets = manifest.get("static_assets", {})
  # No file-count caps for static assets, seeds, or source files: the manifest
  # byte cap bounds how many paths can be listed, and PACKAGE_MAX_BYTES bounds
  # what they add up to.
  static_assets_entries = static_asset_entries(static_assets)
  for dest, src in static_assets_entries.items():
    validate_repo_relative_path(dest, f"static_assets.{dest}")
    validate_repo_relative_path(src, f"static_assets.{dest}")
    if dest == "store" or dest.startswith("store/"):
      _fail(
        f"Manifest `static_assets.{dest}` collides with the author-owned "
        "static/store listing-media tree."
      )

  source_files = manifest.get("source_files")
  if source_files is not None:
    if not isinstance(source_files, list):
      _fail("Manifest `source_files` must be an array.")
    schedule = manifest.get("schedule")
    declared_job = schedule.get("job") if isinstance(schedule, Mapping) else None
    seen_sources: set[str] = set()
    for index, path in enumerate(source_files):
      validate_repo_relative_path(path, f"source_files[{index}]")
      if path in seen_sources:
        _fail(f"Manifest `source_files[{index}]` repeats {path!r}.")
      seen_sources.add(path)
      if (
        path in _SOURCE_FILES_MANAGED_EXACT
        or path == declared_job
        or path.endswith(".bak")
        or path[0].isdigit()
        or any(path.startswith(prefix) for prefix in _SOURCE_FILES_MANAGED_PREFIXES)
      ):
        _fail(
          f"Manifest `source_files[{index}]` {path!r} collides with an "
          "install-managed path (entry, .gitignore, static/, dist/, .build/, "
          "node_modules/, the cron/job scripts, .bak snapshots, or the "
          "numeric-id storage tree)."
        )

  validate_setup(manifest)
  for index, path in enumerate(manifest.get("setup", {}).get("steps", [])):
    if path not in (source_files or []):
      _fail(f"Manifest `setup.steps[{index}]` must be listed in `source_files`.")

  tools = manifest.get("tools")
  if tools is not None:
    validate_agent_tools(tools, has_service=manifest.get("service") is not None)

  agent_activities = manifest.get("agent_activities", {})
  if not isinstance(agent_activities, Mapping):
    _fail("Manifest `agent_activities` must be an object.")
  if len(agent_activities) > AGENT_ACTIVITIES_COUNT_MAX:
    _fail(
      "Manifest has too many agent_activities "
      f"(max {AGENT_ACTIVITIES_COUNT_MAX})."
    )
  declared_sources = set(source_files or []) if isinstance(source_files, list) else set()
  declared_tools = {tool["name"] for tool in tools or []}
  activity_entries: set[str] = set()
  activity_tools: set[str] = set()
  for activity_id, activity in agent_activities.items():
    validate_slug_field(activity_id, f"agent_activities.{activity_id}")
    field = f"agent_activities.{activity_id}"
    # An activity card is triggered either by one of the app's agent tools or
    # by a simple shell invocation of one of its source files.
    if isinstance(activity, Mapping) and set(activity) == {"tool", "running_label"}:
      tool = activity.get("tool")
      if not isinstance(tool, str) or tool not in declared_tools:
        _fail(f"Manifest `{field}.tool` must name one of the app's `tools`.")
      if tool in activity_tools:
        _fail("Manifest agent_activities must use distinct tools.")
      activity_tools.add(tool)
      _validate_running_label(activity.get("running_label"), field)
      continue
    if not isinstance(activity, Mapping) or set(activity) != {
      "entry", "arguments", "running_label",
    }:
      _fail(
        f"Manifest `{field}` must contain either `tool` and `running_label`, "
        "or `entry`, `arguments`, and `running_label`."
      )
    entry = activity.get("entry")
    validate_repo_relative_path(entry, f"{field}.entry")
    if entry not in declared_sources:
      _fail(
        f"Manifest `{field}.entry` must also be listed in source_files."
      )
    if entry in activity_entries:
      _fail("Manifest agent_activities must use distinct entry paths.")
    activity_entries.add(entry)
    arguments = activity.get("arguments")
    if (
      isinstance(arguments, bool)
      or not isinstance(arguments, int)
      or not 0 <= arguments <= 16
    ):
      _fail(f"Manifest `{field}.arguments` must be an integer from 0 to 16.")
    _validate_running_label(activity.get("running_label"), field)

  service = manifest.get("service")
  if service is not None:
    if not isinstance(service, Mapping) or set(service) - {
      "id", "aliases", "entry", "access", "max_bytes", "route_limits",
      "public_requests_per_minute",
    }:
      _fail(
        "Manifest `service` must contain only `id`, `aliases`, `entry`, "
        "`access`, `max_bytes`, `route_limits`, and `public_requests_per_minute`."
      )
    if package_id is not None and "id" not in service:
      _fail("Manifest `service.id` is required when `package_id` is declared.")
    service_id = service.get("id", mid)
    validate_slug_field(service_id, "service.id")
    aliases = service.get("aliases", [])
    if not isinstance(aliases, list) or len(aliases) > SERVICE_ALIASES_MAX:
      _fail(
        f"Manifest `service.aliases` must be an array with at most "
        f"{SERVICE_ALIASES_MAX} entries."
      )
    if aliases and "id" not in service:
      _fail("Manifest `service.aliases` requires an explicit `service.id`.")
    seen_aliases = set()
    for index, alias in enumerate(aliases):
      validate_slug_field(alias, f"service.aliases[{index}]")
      if alias == service_id:
        _fail("Manifest `service.aliases` must not repeat `service.id`.")
      if alias in seen_aliases:
        _fail(f"Manifest `service.aliases` duplicates {alias!r}.")
      seen_aliases.add(alias)
    entry = service.get("entry")
    if not isinstance(entry, str):
      _fail("Manifest `service.entry` must be a string.")
    if "/" in entry or "\\" in entry:
      _fail("Manifest `service.entry` must be a bare filename.")
    validate_repo_relative_path(entry, "service.entry")
    if not entry.endswith(".py"):
      _fail("Manifest `service.entry` must be a Python file.")
    if not isinstance(source_files, list) or entry not in source_files:
      _fail(
        "Manifest `service.entry` must also be listed in `source_files` so "
        "every install contains the reviewed service."
      )
    if service.get("access", "self") not in {"self", "apps", "public"}:
      _fail("Manifest `service.access` must be `self`, `apps`, or `public`.")
    if "public_requests_per_minute" in service:
      allowance = service["public_requests_per_minute"]
      if service.get("access", "self") != "public":
        _fail(
          "Manifest `service.public_requests_per_minute` applies only to a "
          "service with `access: public`."
        )
      if (
        isinstance(allowance, bool) or not isinstance(allowance, int)
        or not PUBLIC_SERVICE_REQUESTS_PER_MINUTE
        <= allowance <= PUBLIC_SERVICE_REQUESTS_PER_MINUTE_MAX
      ):
        _fail(
          "Manifest `service.public_requests_per_minute` must be an integer "
          f"from {PUBLIC_SERVICE_REQUESTS_PER_MINUTE} to "
          f"{PUBLIC_SERVICE_REQUESTS_PER_MINUTE_MAX}."
        )
    max_bytes = service["max_bytes"] if "max_bytes" in service else SERVICE_REQUEST_MAX_BYTES
    if type(max_bytes) is not int or not 1 <= max_bytes <= SERVICE_TRANSFER_MAX_BYTES:
      _fail(
        "Manifest `service.max_bytes` must be an integer from 1 byte to 60 MiB."
      )
    validate_service_route_limits(service.get("route_limits", []), max_bytes)

  # The app's own Python environment (app_python_env). Apply and install
  # check that the listed file exists in the accepted tree.
  lock = python_lock(manifest)
  if lock is not None:
    if not isinstance(source_files, list) or lock not in source_files:
      _fail(
        "Manifest `python.lock` must also be listed in `source_files` so "
        "every install contains the reviewed dependency lock."
      )

  skills = manifest.get("skills")
  if skills is not None:
    if not isinstance(skills, list):
      _fail("Manifest `skills` must be an array.")
    if len(skills) > SKILLS_COUNT_MAX:
      _fail(f"Manifest has too many skills (max {SKILLS_COUNT_MAX}).")
    declared = [path for path in (source_files or []) if isinstance(path, str)]
    skill_ids: set[str] = set()
    for index, entry in enumerate(skills):
      folder = (
        _SKILL_FOLDER_OK.fullmatch(entry) if isinstance(entry, str) else None
      )
      if folder is None and (
        not isinstance(entry, str) or _SKILL_FILENAME_OK.fullmatch(entry) is None
      ):
        _fail(
          f"Manifest `skills[{index}]` must be a root `<id>.md` file "
          "(`^[a-z0-9][a-z0-9._-]*\\.md$`) or a `<id>/` folder skill."
        )
      skill_id = folder.group(1) if folder else entry[:-len(".md")]
      if skill_id in skill_ids:
        _fail(f"Manifest `skills[{index}]` repeats skill id {skill_id!r}.")
      skill_ids.add(skill_id)
      if folder is None:
        if entry not in declared:
          _fail(
            f"Manifest `skills[{index}]` {entry!r} must also be listed in "
            "`source_files` as a root-level file — the installer reads skill "
            "bytes from the installed source tree, so a skill that is not a "
            "source file has nothing to install."
          )
        continue
      for path in declared:
        if not path.startswith(entry):
          continue
        member = path[len(entry):]
        if not is_folder_skill_member(member):
          _fail(
            f"Manifest folder skill {entry!r} may contain only `SKILL.md` and "
            f"lowercase `.md` files directly inside it; got {path!r}."
          )
      if entry + FOLDER_SKILL_ENTRY not in declared:
        _fail(
          f"Manifest `skills[{index}]` {entry!r} must list "
          f"`{entry}{FOLDER_SKILL_ENTRY}` in `source_files`."
        )

  system_prompt = manifest.get("system_prompt")
  if system_prompt is not None:
    if (
      not isinstance(system_prompt, str)
      or not system_prompt.endswith(".md")
      or system_prompt == ".md"
      or "/" in system_prompt
      or "\\" in system_prompt
      or ".." in system_prompt
      or system_prompt.startswith(".")
    ):
      _fail(
        "Manifest `system_prompt` must be a bare `<name>.md` filename — "
        "no directories, traversal, or dotfiles."
      )
    root_sources = {
      path for path in (source_files or [])
      if isinstance(path, str) and "/" not in path
    }
    if system_prompt not in root_sources:
      _fail(
        "Manifest `system_prompt` must also be listed in `source_files` as "
        "a root-level file."
      )

  schedule = manifest.get("schedule")
  if schedule is not None:
    if not isinstance(schedule, Mapping):
      _fail("Manifest `schedule` must be an object.")
    expression = schedule.get("default")
    if expression is not None:
      validate_cron_expr(expression)
    job = schedule.get("job")
    if job is not None and (
      not isinstance(job, str) or "/" in job or ".." in job
    ):
      _fail(
        "Manifest `schedule.job` must be a bare filename (no path "
        "separators): cron registration and the run-job endpoint both use "
        "only the basename, so a nested path would silently register/run a "
        "different file than the manifest names."
      )
    if job is not None:
      validate_repo_relative_path(job, "schedule.job")
    for field in ("user_configurable", "initialize_on_install"):
      if field in schedule and not isinstance(schedule[field], bool):
        _fail(f"Manifest `schedule.{field}` must be a boolean.")
    if schedule.get("initialize_on_install") is True and job is None:
      _fail(
        "Manifest `schedule.initialize_on_install` requires `schedule.job`."
      )
