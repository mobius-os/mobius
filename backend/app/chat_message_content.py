"""Pure helpers for server-added chat message content."""

from __future__ import annotations

import re
from collections.abc import Collection
from pathlib import Path


# The send path appends this trusted block so providers can inspect uploads.
# Product logic must reason about the owner's text without treating that hidden
# transport context as part of a command or control word.
_UPLOAD_AUGMENTATION_RE = re.compile(
  r"\n*\[Files in this session:\n.*\]\s*$", re.DOTALL
)
# Each of the blocks in messages combined into one.
_UPLOAD_MANIFESTS_RE = re.compile(
  r"\n*\[Files in this session:\n(- .*(?:\n- .*)*)\]"
)


def strip_upload_augmentation(content: str) -> str:
  """Return stored user content without its server-added upload manifest."""
  if not content:
    return content
  return _UPLOAD_AUGMENTATION_RE.sub("", content).rstrip()


def with_upload_list(content: str, names: Collection[str], folder: Path) -> str:
  """The content with only ``names`` in its upload manifests, as files in ``folder``."""
  def kept(manifest: re.Match) -> str:
    lines = []
    for line in manifest[1].splitlines():
      name, _, entry = line.removeprefix("- ").partition(" → ")
      if name in names:
        lines.append(f"- {name} → {folder / name} (" + entry.partition(f"/{name} (")[2])
    return "\n\n[Files in this session:\n" + "\n".join(lines) + "]" if lines else ""
  return _UPLOAD_MANIFESTS_RE.sub(kept, content)
