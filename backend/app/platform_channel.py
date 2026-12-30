"""The release channel this instance follows: Main or Stable.

Main follows every commit of ``main``, as Möbius always has. Stable follows
finished releases only: a version tag on the protected ``stable`` branch that
``.github/workflows/stable-release.yml`` published as a GitHub Release with
its release file, after the image for that commit passed its launcher proof.

This module owns the saved choice and the read of that release file.
``platform_update`` decides which release the choice means for this clone
(``_followed_release``) and writes the owner's choice
(``set_release_channel``): choosing a channel records it and nothing else.
A new official install starts on Stable (``start_new_install``).

The image's boot transaction reads the choice too, so this is one of its
baked modules (``platform_activation.IMAGE_PLATFORM_BOOT_MODULES``): keep its
imports to the standard library and other boot modules.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
from pathlib import Path
import re
import subprocess
from typing import NamedTuple
import urllib.error
import urllib.request

from app import platform_activation
from app.app_git import PLATFORM_RELEASE_REPO, origin_url, same_origin

log = logging.getLogger("mobius.platform.channel")

# ``scripts/request-container-upgrade.py`` reads this record with its own
# copy of ``read_channel``'s rule (it cannot import this module), which
# ``test_request_container_upgrade`` pins.
STATE_PATH = Path("/data/.platform-channel.json")

MAIN = "main"
STABLE = "stable"
CHANNELS = (MAIN, STABLE)

# Set by mobius.you on a new hosted instance that it starts from the Stable
# image. Read once, when the first owner is created; the saved record is the
# choice from then on.
NEW_INSTALL_CHANNEL_ENV = "MOBIUS_NEW_INSTALL_CHANNEL"

# GitHub serves this address only for the newest published release: a draft
# (a release still in progress) and a tag without a release never answer here.
RELEASE_FILE_URL = (
  f"https://github.com/{PLATFORM_RELEASE_REPO}/releases/latest/download/release.json"
)
_LOOKUP_TIMEOUT = 20
# The release file is a few short fields; anything larger is not one.
_RELEASE_FILE_LIMIT = 16 * 1024
# The version is fetched as a tag name, so only a plain version tag is accepted.
_VERSION = re.compile(r"v[0-9]+(?:\.[0-9A-Za-z-]+)*")
_COMMIT = re.compile(r"[0-9a-f]{40}")
# The release file names the image the release proved as ``<image>@<digest>``.
# Only the digest is kept: it is what the helper pulls and checks.
_IMAGE = re.compile(rf"ghcr\.io/{re.escape(PLATFORM_RELEASE_REPO)}@(sha256:[0-9a-f]{{64}})")


class FinishedRelease(NamedTuple):
  """What a published release file names: its version tag, that tag's commit,
  and the digest of the image that passed its launcher proof."""

  version: str
  commit: str
  image_digest: str


class ReleaseLookupError(Exception):
  """GitHub could not be asked for the newest release; nothing is known."""


# ── record ────────────────────────────────────────────────────────────────

def read_channel(path: Path | None = None) -> str | None:
  """The saved channel. No record means Main: an instance that never chose
  keeps following ``main``.

  A record that cannot be read names no channel (None). Which releases the
  owner wants is then unknown, and guessing Main could move an instance that
  chose Stable onto unreleased code, so the caller offers nothing until the
  owner chooses again, which rewrites the record.
  """
  try:
    raw = json.loads((path or STATE_PATH).read_text())
  except FileNotFoundError:
    return MAIN
  except (OSError, ValueError):
    return None
  channel = raw.get("channel") if isinstance(raw, dict) else None
  return channel if channel in CHANNELS else None


def write_channel(channel: str, path: Path | None = None) -> None:
  # Only the running server writes the choice; the boot transaction never
  # does, so the server's storage helper stays out of the baked boot modules.
  from app.storage_io import atomic_write

  if channel not in CHANNELS:
    raise ValueError(f"unknown release channel: {channel!r}")
  atomic_write(path or STATE_PATH, json.dumps({"channel": channel}, indent=2), mode=0o600)


def installed_repo() -> Path:
  """This install's own Möbius clone, whose origin says what it follows."""
  from app.config import get_settings

  return Path(get_settings().data_dir) / "platform"


def start_new_install() -> None:
  """A new install of official Möbius follows Stable. Called once its first
  owner exists. A choice already saved is kept.

  A hosted instance follows it when its launcher says it started it from the
  Stable image (``NEW_INSTALL_CHANNEL_ENV``). One started from main's image is
  newer than the last release, and on Stable would be offered nothing until a
  release contains it, so it stays on Main. So does an install whose origin is
  a fork or mirror, which may carry no releases, and one whose origin cannot
  be read or whose write fails, rather than failing the owner's creation."""
  if STATE_PATH.exists():
    return
  if (platform_activation.deployment_kind() == "railway"
      and os.environ.get(NEW_INSTALL_CHANNEL_ENV, "").strip() != STABLE):
    return
  try:
    if same_origin(origin_url(installed_repo()), f"https://github.com/{PLATFORM_RELEASE_REPO}"):
      write_channel(STABLE)
  except (OSError, subprocess.SubprocessError) as exc:
    log.warning("Could not start the new install on Stable: %s", exc)


# ── the newest finished release ───────────────────────────────────────────

def _download_release_file() -> bytes | None:
  """The newest published release's file, or None when GitHub has none."""
  request = urllib.request.Request(RELEASE_FILE_URL, headers={
    "User-Agent": f"Mobius/1.0 (+https://github.com/{PLATFORM_RELEASE_REPO})",
  })
  try:
    with urllib.request.urlopen(request, timeout=_LOOKUP_TIMEOUT) as response:
      return response.read(_RELEASE_FILE_LIMIT + 1)
  except urllib.error.HTTPError as exc:
    if exc.code == 404:
      return None
    raise ReleaseLookupError(f"release file answered {exc.code}") from exc
  except (OSError, http.client.HTTPException) as exc:
    raise ReleaseLookupError(str(exc)) from exc


def _parse_release_file(raw: bytes) -> FinishedRelease | None:
  if len(raw) > _RELEASE_FILE_LIMIT:
    return None
  try:
    record = json.loads(raw)
  except ValueError:
    return None
  if not isinstance(record, dict):
    return None
  version, commit, image = record.get("version"), record.get("commit"), record.get("image")
  if not (isinstance(version, str) and _VERSION.fullmatch(version)):
    return None
  if not (isinstance(commit, str) and _COMMIT.fullmatch(commit)):
    return None
  named = _IMAGE.fullmatch(image) if isinstance(image, str) else None
  if not named:
    return None
  return FinishedRelease(version, commit, named.group(1))


def latest_finished_release() -> FinishedRelease | None:
  """The newest finished Stable release, or None when there is none yet.

  One network read of the published release file. A published release that
  carries no readable release file was not made by the release workflow, so
  it is no finished release either. The answer only names a release: the
  caller still proves its commit with git before following it.
  """
  raw = _download_release_file()
  if raw is None:
    return None
  release = _parse_release_file(raw)
  if release is None:
    log.warning("the newest published release has no readable release file")
  return release
