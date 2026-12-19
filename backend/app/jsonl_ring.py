"""Capped JSONL rings: best-effort appends, trimmed at a high-water mark.

Capacity history, OOM diagnostics and boot timings all keep a bounded record
file under ``{data_dir}/logs`` that must never become the failure it observes:
a write error is swallowed, and the file is rewritten to its newest records
only after it grows past a high-water line, so the cost of trimming is
amortized over many appends.
"""

from __future__ import annotations

import json
import os
from collections import deque
from pathlib import Path
from typing import Any


def append_capped_jsonl(
  path: Path,
  record: dict[str, Any],
  *,
  high_water: int,
  trim_target: int,
) -> bool:
  """Append one record; trim to ``trim_target`` lines past ``high_water``.

  Returns False when the append itself failed (the caller keeps running). A
  failed trim only leaves the file longer until the next append retries it.
  """
  line = json.dumps(record, separators=(",", ":"), default=str)
  try:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
      # An interrupted append may leave a partial line. Separate it without
      # discarding a complete record that merely lacks its final newline.
      separator = b""
      if handle.tell():
        handle.seek(-1, os.SEEK_END)
        if handle.read(1) != b"\n":
          separator = b"\n"
      handle.write(separator + line.encode("utf-8") + b"\n")
  except OSError:
    return False
  try:
    if _line_count(path) > high_water:
      _trim(path, trim_target)
  except OSError:
    pass
  return True


def read_jsonl_records(path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
  """Newest ``limit`` readable records, oldest first; empty on any read error."""
  records: list[dict[str, Any]] = []
  try:
    with open(path, "rb") as handle:
      for line in handle:
        line = line.strip()
        if not line:
          continue
        try:
          record = json.loads(line.decode("utf-8"))
        except ValueError:
          continue
        if isinstance(record, dict):
          records.append(record)
  except OSError:
    return []
  return records[-limit:] if limit else records


def _line_count(path: Path) -> int:
  with open(path, "rb") as handle:
    return sum(1 for _ in handle)


def _trim(path: Path, keep: int) -> None:
  with open(path, "rb") as handle:
    retained = deque(handle, maxlen=keep)
  staging = path.with_name(f".{path.name}.tmp")
  with open(staging, "wb") as handle:
    handle.writelines(retained)
  os.replace(staging, path)
