#!/usr/bin/env python3
"""Render the agent tool contract snapshot (backend/app/tool_contract.json).

The snapshot is the language-neutral form of ``app/tool_contract.py`` plus
which tools each agent role is offered (``app/platform_tools.py``). It is what
other tooling and reviewers read; the test suite fails when it is stale
or when the contract changed without a new ``CONTRACT_REVISION``.

  python3 backend/scripts/render_tool_contract.py           # print the digest
  python3 backend/scripts/render_tool_contract.py --write   # refresh the file
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = BACKEND / "app" / "tool_contract.json"
if str(BACKEND) not in sys.path:
  sys.path.insert(0, str(BACKEND))

from app import platform_tools, tool_contract  # noqa: E402

# A confined app agent's tools are whatever its app declares, so it has no
# fixed role row here.
ROLES = {
  "owner": {"top_level": True},
  "owner_in_project": {"top_level": True, "in_project": True},
  "owner_without_coordination": {"top_level": True, "coordination_enabled": False},
  "helper": {"top_level": False},
}


def render_contract() -> dict:
  """The contract content whose digest each revision pins."""
  return {
    "tools": list(tool_contract.TOOL_DEFINITIONS.values()),
    "roles": {
      role: list(platform_tools.expected_control_tool_names(**flags))
      for role, flags in ROLES.items()
    },
    # A role's own view of a tool it is offered under the same name.
    "role_tools": tool_contract.ROLE_DEFINITIONS,
    "retired": tool_contract.RETIRED_TOOLS,
  }


def contract_digest(content: dict) -> str:
  canonical = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def render_snapshot() -> str:
  content = render_contract()
  snapshot = {
    "revision": tool_contract.CONTRACT_REVISION,
    "digest": contract_digest(content),
    **content,
  }
  return json.dumps(snapshot, ensure_ascii=False, indent=1) + "\n"


def main(argv: list[str]) -> int:
  if argv not in ([], ["--write"]):
    print(__doc__.strip(), file=sys.stderr)
    return 2
  if argv:
    SNAPSHOT_PATH.write_text(render_snapshot(), encoding="utf-8")
  print(contract_digest(render_contract()))
  return 0


if __name__ == "__main__":
  raise SystemExit(main(sys.argv[1:]))
