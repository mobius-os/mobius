"""Strict, capped filesystem primitives for shared artifact JSON values."""

import hashlib
import json
import os
import re
import stat
import unicodedata
from pathlib import Path
from urllib.parse import quote

_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ARTIFACT_KEY_RE = re.compile(r"^[a-z0-9._-]{1,64}$")

MAX_ARTIFACT_VALUE_BYTES = 64 * 1024
MAX_ARTIFACT_TOTAL_BYTES = 1024 * 1024
MAX_ARTIFACT_KEYS = 100
MAX_ARTIFACT_READ_BYTES = 1024 * 1024
# Enumeration stops after this many directory entries. Comfortably above the
# 100-key cap so a legitimate artifact always lists in full, while bounding the
# work an unauthenticated published-site listing can cost.
MAX_ARTIFACT_SCAN_ENTRIES = 1000


class ArtifactDataError(ValueError):
  """Artifact storage is invalid, unsafe, missing, or over a read cap."""


def validate_artifact_id(artifact_id: str) -> bool:
  return bool(_ARTIFACT_ID_RE.fullmatch(artifact_id or ""))


def validate_artifact_key(key: str) -> bool:
  return bool(_ARTIFACT_KEY_RE.fullmatch(key or ""))


def canonical_json(value) -> bytes:
  try:
    return json.dumps(
      value,
      ensure_ascii=False,
      sort_keys=True,
      separators=(",", ":"),
      allow_nan=False,
    ).encode("utf-8")
  except (TypeError, ValueError) as exc:
    raise ArtifactDataError("Value must be canonical JSON.") from exc


def parse_json(raw: bytes):
  def _reject_constant(value: str):
    raise ValueError(f"invalid JSON constant: {value}")

  try:
    return json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
  except (UnicodeDecodeError, ValueError) as exc:
    raise ArtifactDataError("Value must be valid JSON.") from exc
  except RecursionError as exc:
    # Deeply nested input exhausts the decoder's stack. RecursionError is a
    # RuntimeError, so without this it escapes as an unhandled 500 instead of
    # the 400 every other malformed body gets.
    raise ArtifactDataError("Value is nested too deeply.") from exc


def artifact_dir_path(settings, app_id: int, artifact_id: str) -> Path:
  """Return the artifact's directory after literal confinement.

  App-controlled storage may never redirect any literal component through a
  symlink.  The strict one-segment identifiers also make browser/path
  normalization unable to change the target artifact before validation.
  """
  if type(app_id) is not int or app_id <= 0:
    raise ArtifactDataError("Invalid app id.")
  if not validate_artifact_id(artifact_id):
    raise ArtifactDataError("Invalid artifact id.")
  data_root = Path(settings.data_dir)
  apps_root = data_root / "apps"
  app_root = apps_root / str(app_id)
  artifact_data_root = app_root / "artifact-data"
  artifact_root = artifact_data_root / artifact_id
  for component in (apps_root, app_root, artifact_data_root, artifact_root):
    if component.is_symlink():
      raise ArtifactDataError("Symlinks are not allowed in artifact storage.")
  return artifact_root


def artifact_file_path(
  settings,
  app_id: int,
  artifact_id: str,
  key: str,
) -> tuple[Path, Path]:
  """Return the artifact directory and key file after literal confinement."""
  return artifact_key_path(artifact_dir_path(settings, app_id, artifact_id), key)


def project_artifact_data_dir(project_root: Path, artifact_id: str) -> Path:
  """Return one Project result's saved-data directory after confinement.

  The data lives beside the build output (``artifacts/<id>/data``) inside the
  project's reserved build area, which project commits ignore, so saves never
  enter the project's history. A rebuild replaces only ``output``; deleting the
  result removes its data with it.
  """
  if not validate_artifact_id(artifact_id):
    raise ArtifactDataError("Invalid artifact id.")
  artifacts_root = project_root / "artifacts"
  artifact_root = artifacts_root / artifact_id
  data_root = artifact_root / "data"
  for component in (artifacts_root, artifact_root, data_root):
    if component.is_symlink():
      raise ArtifactDataError("Symlinks are not allowed in artifact storage.")
  return data_root


def artifact_key_path(artifact_root: Path, key: str) -> tuple[Path, Path]:
  """Return the artifact directory and one key's file after confinement."""
  if not validate_artifact_key(key):
    raise ArtifactDataError("Invalid artifact id or key.")
  file_path = artifact_root / f"{key}.json"
  if file_path.is_symlink():
    raise ArtifactDataError("Symlinks are not allowed in artifact storage.")
  expected = artifact_root.resolve()
  resolved = file_path.resolve()
  if expected != resolved.parent:
    raise ArtifactDataError("Artifact storage path escaped its scope.")
  return artifact_root, file_path


def read_json_file(file_path: Path, cap: int = MAX_ARTIFACT_READ_BYTES):
  flags = os.O_RDONLY
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  try:
    fd = os.open(file_path, flags)
  except OSError as exc:
    raise ArtifactDataError("Artifact value not found.") from exc
  try:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > cap:
      raise ArtifactDataError("Artifact value not found.")
    raw = os.read(fd, cap + 1)
    if len(raw) != info.st_size or len(raw) > cap:
      raise ArtifactDataError("Artifact value not found.")
  except OSError as exc:
    # An fstat/read fault (EIO, EINTR) must fail closed as "not found" like
    # every other unreadable value, not escape as an unhandled 500.
    raise ArtifactDataError("Artifact value not found.") from exc
  finally:
    try:
      os.close(fd)
    except OSError:
      pass
  return parse_json(raw)


def _iter_artifact_entries(artifact_root: Path):
  """Yield ``(name, stat_result)`` for the artifact directory, no symlinks.

  The single scan mechanics both readers of this tree need: reject a symlinked
  or non-directory root, wrap scandir/stat errors as ArtifactDataError, and
  lstat each entry once. Callers apply their own policy — the lenient/bounded
  listing vs. the strict/exact usage accounting — on top.
  """
  if not artifact_root.exists():
    return
  if artifact_root.is_symlink() or not artifact_root.is_dir():
    raise ArtifactDataError("Invalid artifact storage directory.")
  try:
    with os.scandir(artifact_root) as entries:
      for entry in entries:
        try:
          info = entry.stat(follow_symlinks=False)
        except OSError as exc:
          raise ArtifactDataError(
            "Artifact storage changed while scanning."
          ) from exc
        yield entry.name, info
  except OSError as exc:
    raise ArtifactDataError("Artifact storage is unreadable.") from exc


def list_artifact_keys(artifact_root: Path) -> list[str]:
  """Return the artifact's stored keys, derived from the directory itself.

  Enumeration belongs here rather than in a client-maintained index file: two
  browser tabs writing different keys would each read the old index, write their
  own value, and the second index write would drop the first key — leaving a
  value that exists but cannot be discovered. The directory is the only thing
  that cannot disagree with itself.

  Lenient and BOUNDED: this is reachable UNAUTHENTICATED through a published
  site, and the per-artifact key cap is only enforced by the artifact-data
  route — the generic app-storage API can drop arbitrarily many .json files
  into the same directory. Stop after a fixed entry budget so no published page
  can force an unbounded scan, skip anything that is not a validly-named .json
  value, and skip a value larger than the read cap (the per-key read would 404
  on it, so listing it would advertise a key that cannot be fetched).
  """
  keys = []
  examined = 0
  for name, info in _iter_artifact_entries(artifact_root):
    examined += 1
    if examined > MAX_ARTIFACT_SCAN_ENTRIES or len(keys) >= MAX_ARTIFACT_KEYS:
      break
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARTIFACT_READ_BYTES:
      continue
    if name.endswith(".json") and validate_artifact_key(name[:-5]):
      keys.append(name[:-5])
  return sorted(keys)


def artifact_usage(artifact_root: Path, is_key=None) -> tuple[int, int]:
  """Return regular-file bytes and JSON-key count.

  Strict and EXACT: this feeds the write path's quota check under the app lock,
  so an unexpected entry (symlink, subdir, device) is an error rather than a
  silently-skipped row. The tree it accounts for is owner-capped, so exhausting
  the scan is fine. ``is_key`` says which file names count as keys (default:
  the strict ``<key>.json`` names).
  """
  if is_key is None:
    is_key = lambda name: name.endswith(".json") and validate_artifact_key(name[:-5])  # noqa: E731
  total = 0
  keys = 0
  for name, info in _iter_artifact_entries(artifact_root):
    if not stat.S_ISREG(info.st_mode):
      raise ArtifactDataError("Artifact storage contains a non-file entry.")
    total += info.st_size
    if is_key(name):
      keys += 1
  return total, keys


class ArtifactQuotaError(ArtifactDataError):
  """A write would exceed one artifact's key or byte cap."""

  def __init__(self, status_code: int, message: str):
    super().__init__(message)
    self.status_code = status_code


def check_artifact_write(
  artifact_root: Path, file_path: Path, new_size: int, is_key=None,
) -> int:
  """Enforce one artifact's 100-key and 1 MB caps for a pending write.

  Returns the size of the value being replaced (0 for a new key) so callers
  with a wider backstop can charge only the difference.
  """
  total, key_count = artifact_usage(artifact_root, is_key)
  try:
    old_size = file_path.stat().st_size if file_path.is_file() else 0
  except OSError:
    old_size = 0
  if not file_path.is_file() and key_count >= MAX_ARTIFACT_KEYS:
    raise ArtifactQuotaError(400, "Artifact data is limited to 100 keys.")
  if total - old_size + new_size > MAX_ARTIFACT_TOTAL_BYTES:
    raise ArtifactQuotaError(413, "Artifact data exceeds the 1 MB quota.")
  return old_size


# A Project result's saves use the same path grammar as the browser-private
# preview store (frontend ``validProjectPreviewPath``), so one page saves the
# same way whether its data stays in this browser or with the project: up to
# 200 UTF-16 units of letters, numbers, spaces and ``. _ / @ + -``, not
# starting with ``/`` and with no ``..`` segment. ``slots/one.json`` is one
# path, not a folder: each path is one flat file whose name is the path
# percent-encoded (a sha256 when that would be long), and whose body holds the
# exact path beside the value, so no path can name a folder or leave ``data``.
MAX_PROJECT_SAVE_PATH_LENGTH = 200
_PROJECT_SAVE_PUNCTUATION = frozenset("._/@+ -")
_PROJECT_SAVE_NAME_BYTES = 200


def validate_project_save_path(path) -> bool:
  if not isinstance(path, str) or not path:
    return False
  if not all(
    ch in _PROJECT_SAVE_PUNCTUATION or unicodedata.category(ch)[0] in "LN"
    for ch in path
  ):
    return False
  if len(path.encode("utf-16-le")) // 2 > MAX_PROJECT_SAVE_PATH_LENGTH:
    return False
  return not path.startswith("/") and ".." not in path.split("/")


def project_save_file_name(path: str) -> str:
  """The one file name a valid save path is stored under.

  Encoded names only use ``A-Za-z0-9._-%`` and never start with a dot (a
  leading one is ``%2E``, so no save is a hidden or temporary file); the
  grammar has no ``~``, so a hashed ``~<sha256>`` name never equals an encoded
  one.
  """
  encoded = quote(path, safe="")
  if encoded.startswith("."):
    encoded = "%2E" + encoded[1:]
  if len(encoded) <= _PROJECT_SAVE_NAME_BYTES:
    return f"{encoded}.json"
  return f"~{hashlib.sha256(path.encode('utf-8')).hexdigest()}.json"


def is_project_save_file(name: str) -> bool:
  return name.endswith(".json") and not name.startswith(".")


def project_save_file(data_root: Path, path: str) -> Path:
  """One save path's file inside the result's data folder, after confinement."""
  if not validate_project_save_path(path):
    raise ArtifactDataError("Invalid save path.")
  file_path = data_root / project_save_file_name(path)
  if file_path.is_symlink():
    raise ArtifactDataError("Symlinks are not allowed in artifact storage.")
  return file_path


def project_save_bytes(path: str, value) -> tuple[bytes, int]:
  """The stored record for one save and the size of its value alone."""
  value_bytes = canonical_json(value)
  return canonical_json({"path": path, "value": value}), len(value_bytes)


def read_project_saves(data_root: Path) -> dict:
  """Every readable save, keyed by its exact path.

  Lenient and bounded like ``list_artifact_keys``: a file that is not a
  well-formed record stored under its own path's name is skipped.
  """
  values = {}
  examined = 0
  for name, info in _iter_artifact_entries(data_root):
    examined += 1
    if examined > MAX_ARTIFACT_SCAN_ENTRIES or len(values) >= MAX_ARTIFACT_KEYS:
      break
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARTIFACT_READ_BYTES:
      continue
    if not is_project_save_file(name):
      continue
    try:
      record = read_json_file(data_root / name)
    except ArtifactDataError:
      continue
    if not isinstance(record, dict) or set(record) != {"path", "value"}:
      continue
    path = record["path"]
    if validate_project_save_path(path) and project_save_file_name(path) == name:
      values[path] = record["value"]
  return values


def check_project_save_write(data_root: Path, file_path: Path, new_size: int) -> int:
  """The per-result 100-save and 1 MB caps for one pending save."""
  return check_artifact_write(data_root, file_path, new_size, is_project_save_file)


def check_project_save_batch(data_root: Path, writes: list[tuple[Path, int]]) -> None:
  """The per-result caps for several saves written together.

  ``writes`` is ``[(file_path, new_size)]`` for distinct save files. Each
  replaced save's size is charged back, so the set fits exactly when all of it
  together ends within 100 saves and 1 MB.
  """
  total, key_count = artifact_usage(data_root, is_project_save_file)
  for file_path, new_size in writes:
    try:
      existing = file_path.is_file()
      old_size = file_path.stat().st_size if existing else 0
    except OSError:
      existing, old_size = False, 0
    if not existing:
      key_count += 1
    total += new_size - old_size
  if key_count > MAX_ARTIFACT_KEYS:
    raise ArtifactQuotaError(400, f"The shared saves hold at most {MAX_ARTIFACT_KEYS} saves.")
  if total > MAX_ARTIFACT_TOTAL_BYTES:
    raise ArtifactQuotaError(413, "These saves would take the shared saves past their 1 MB limit.")
