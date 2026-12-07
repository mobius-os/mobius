"""Run the earlier releases' own code against databases release 2 touched.

  python3 scripts/test-transcript-previous-code.py <previous-git-ref> [<before-rows-git-ref>]

A Docker-free companion to scripts/test-transcript-rollback.sh for a checkout
that has the earlier releases in its history. ``previous-git-ref`` is the
release before this one (release 1: message rows, with ``chats.messages`` kept
as their mirror). ``before-rows-git-ref`` is the release before message rows
(release 0); by default it is the parent of the commit that introduced
``transcript_rows.py``, and the check is skipped when history does not reach it.
Each release's backend is exported, then processes running each release's code
alternate on disposable SQLite files; releases 0 and 1 read and write through
scripts/transcript_rollback_probe.py, as in the image proofs:

1. release 1 creates the schema, seeds typed chats (a damaged one converted to
   its placeholder) and leaves every chat converted.
2. A copy has one chat written by release 0 afterwards, so it lives only in
   ``chats.messages``. This release refuses to boot it (``transcript_conversion_
   incomplete``) and changes nothing in the file; once release 1 converts the
   chat, this release boots it.
3. On the first database, this release migrates (``chats.messages`` and its
   markers and triggers are gone), every transcript equals release 1's, and it
   writes through writer commands.
4. Release 1 boots that database (its own schema check passes), reads every
   chat exactly as this release left it, and writes: an append, a new chat, a
   rename and a purge, none of which leave anything behind.
5. This release boots it again and reads exactly what release 1 left.
6. Release 0 refuses it by its own schema check (the missing ``chats.messages``)
   and changes nothing in the file.

Prints one JSON report and exits non-zero on the first broken contract.
"""

import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "transcript_rollback_probe.py"

SEED = r'''
import json
from app.main import _init_db
boot = _init_db()
assert boot.serviceable, boot
print(json.dumps({"serviceable": True}))
'''

BOOT = r'''
import json
from app.main import _init_db
boot = _init_db()
print(json.dumps({"serviceable": boot.serviceable, "reason": boot.reason,
                  "schema_gaps": list(boot.schema_gaps)}))
'''


def run(backend: Path, env: dict, *argv: str) -> dict:
  """Run one release's code (``-c`` source, or the probe and its command)."""
  result = subprocess.run([sys.executable, *argv], cwd=backend, env={**env, "PYTHONPATH": str(backend)},
                          capture_output=True, text=True)
  if result.returncode:
    sys.exit(f"{backend}: {result.stderr[-4000:]}")
  return json.loads(result.stdout.strip().splitlines()[-1])


def canonical(view: dict) -> dict:
  """Text form, so 1 / 1.0 / True, -0.0 / 0.0 and NaN are all distinguished."""
  return {k: json.dumps(v, sort_keys=True) for k, v in view.items()}


def snapshot(path: Path) -> dict:
  """Everything in the database a refused boot must leave exactly as it was."""
  with sqlite3.connect(path) as conn:
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {
      "schema": conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall(),
      "data": {table: sorted(conn.execute(f'SELECT * FROM "{table}"').fetchall(), key=repr)
               for table in tables if not table.startswith("chat_search_entries_fts")},
    }


def export(ref: str, destination: Path) -> Path:
  destination.mkdir()
  archive = subprocess.run(["git", "-C", str(ROOT), "archive", ref, "backend"],
                           capture_output=True, check=True).stdout
  subprocess.run(["tar", "-x", "-C", str(destination)], input=archive, check=True)
  return destination / "backend"


def release_before_rows() -> str | None:
  """The parent of the commit that introduced message rows, when history has it."""
  added = subprocess.run(
    ["git", "-C", str(ROOT), "log", "--first-parent", "--diff-filter=A", "--format=%H", "--",
     "backend/app/transcript_rows.py"], capture_output=True, text=True).stdout.split()
  if not added:
    return None
  parent = subprocess.run(["git", "-C", str(ROOT), "rev-parse", f"{added[-1]}^"],
                          capture_output=True, text=True)
  return parent.stdout.strip() if parent.returncode == 0 else None


def main(previous_ref: str, before_rows_ref: str | None) -> dict:
  work = Path(tempfile.mkdtemp(prefix="transcript-previous-"))
  try:
    return _run_rounds(previous_ref, before_rows_ref or release_before_rows(), work)
  finally:
    shutil.rmtree(work, ignore_errors=True)


def _run_rounds(previous_ref: str, before_rows_ref: str | None, work: Path) -> dict:
  one = export(previous_ref, work / "release-1")
  zero = export(before_rows_ref, work / "release-0") if before_rows_ref else None
  two = ROOT / "backend"
  env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST")}
  env.update(DATABASE_URL=f"sqlite:///{work / 'shared.db'}", DATA_DIR=str(work / "data"),
             SECRET_KEY=secrets.token_hex(32), MOEBIUS_SKIP_BOOTSTRAP="1", PROBE_ROUND="1",
             MOBIUS_TEST_DATABASE_ISOLATED="1")
  (work / "data").mkdir()
  report = {"previous_ref": previous_ref, "before_rows_ref": before_rows_ref}
  probe = lambda backend, command: run(backend, env, str(PROBE), command)

  # 1. Release 1 seeds and converts everything.
  run(one, env, "-c", SEED)
  probe(one, "seed")
  report["release_1_converted"] = probe(one, "convert")["converted"]
  seeded = probe(one, "dump")
  assert probe(one, "pending") == {"pending": 0}
  assert probe(one, "mirror-exact") == {"differ": []}

  # 2. A chat release 0 wrote after conversion: refused, and untouched.
  refused_db = work / "refused.db"
  shutil.copy(work / "shared.db", refused_db)
  with sqlite3.connect(refused_db) as conn:
    conn.execute("UPDATE chats SET messages = ? WHERE id = 'bulk-0000'",
                 (json.dumps([{"role": "user", "content": "written by release 0"}]),))
  refused_env = {**env, "DATABASE_URL": f"sqlite:///{refused_db}"}
  before = snapshot(refused_db)
  refusal = run(two, refused_env, "-c", BOOT)
  report["unconverted_refused"] = {"serviceable": refusal["serviceable"], "reason": refusal["reason"]}
  report["refusal_changed_nothing"] = snapshot(refused_db) == before
  run(one, refused_env, str(PROBE), "convert")
  report["converted_database_boots"] = run(two, refused_env, "-c", BOOT)["serviceable"]
  report["release_0_write_survived"] = run(two, refused_env, str(PROBE), "dump")["bulk-0000"]["messages"] == [
    {"role": "user", "content": "written by release 0"}]

  # 3. Release 2 migrates the first database and keeps every transcript.
  boot = run(two, env, "-c", BOOT)
  report["migrated"] = boot["serviceable"]
  schema = probe(two, "schema")
  report["column_dropped"] = not schema["legacy_column"]
  report["old_tables_gone"] = not {"chat_transcript_state", "chat_search_docs", "chat_search_state",
                                   "chat_search_fts"} & set(schema["tables"])
  report["mirror_trigger_gone"] = "chats_messages_written" not in schema["triggers"]
  migrated = probe(two, "dump")
  report["every_transcript_exact_after_migration"] = canonical(migrated) == canonical(seeded)
  probe(two, "write-new")
  candidate = probe(two, "dump")

  # 4. Release 1 runs on the migrated database.
  report["release_1_boots_migrated_database"] = run(one, env, "-c", BOOT)["serviceable"]
  report["release_1_reads_every_chat_exactly"] = canonical(probe(one, "dump")) == canonical(candidate)
  wrote = probe(one, "write-old")
  previous_after = probe(one, "dump")
  leftovers = probe(one, "unconverted")
  report["release_1_wrote"] = wrote
  report["release_1_purge_leftovers"] = leftovers["purged_leftovers"]

  # 5. Release 2 returns and reads exactly what release 1 left.
  report["release_2_returns"] = run(two, env, "-c", BOOT)["serviceable"]
  report["nothing_lost"] = canonical(probe(two, "dump")) == canonical(previous_after)
  with sqlite3.connect(work / "shared.db") as conn:
    # Release 1's create_all recreates its marker table; nothing reads it.
    stray = conn.execute("SELECT name FROM sqlite_master WHERE name = 'chat_transcript_state'").fetchall()
    report["release_1_recreated_its_marker_table"] = bool(stray)
    report["stray_marker_table_empty"] = not stray or conn.execute(
      "SELECT COUNT(*) FROM chat_transcript_state").fetchone()[0] == 0

  # 6. Release 0 refuses the database by its own schema check.
  if zero is not None:
    before = snapshot(work / "shared.db")
    refused = run(zero, env, "-c", BOOT)
    report["release_0"] = {"serviceable": refused["serviceable"], "reason": refused["reason"],
                           "schema_gaps": refused["schema_gaps"]}
    report["release_0_changed_nothing"] = snapshot(work / "shared.db") == before

  expected_ok = [
    report["unconverted_refused"] == {"serviceable": False, "reason": "transcript_conversion_incomplete"},
    report["refusal_changed_nothing"], report["converted_database_boots"],
    report["release_0_write_survived"], report["migrated"], report["column_dropped"],
    report["old_tables_gone"], report["mirror_trigger_gone"],
    report["every_transcript_exact_after_migration"], report["release_1_boots_migrated_database"],
    report["release_1_reads_every_chat_exactly"], set(report["release_1_purge_leftovers"].values()) == {0},
    report["release_2_returns"], report["nothing_lost"], report["stray_marker_table_empty"],
  ]
  if zero is not None:
    expected_ok += [report["release_0"]["serviceable"] is False,
                    "chats.messages" in report["release_0"]["schema_gaps"],
                    report["release_0_changed_nothing"]]
  report["ok"] = all(expected_ok)
  return report


if __name__ == "__main__":
  outcome = main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
  print(json.dumps(outcome, indent=2))
  sys.exit(0 if outcome["ok"] else 1)
