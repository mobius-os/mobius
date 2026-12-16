"""Run the previous release's own code against a database this release upgraded.

  python3 scripts/test-transcript-previous-code.py <previous-git-ref>

A Docker-free companion to scripts/test-transcript-rollback.sh for a checkout
that has the previous release in its history. It exports that release's
backend (release 1 of per-message transcript storage: rows plus the
``chats.messages`` mirror), then alternates processes running each release's
code on one disposable SQLite file; the previous release reads and writes
through scripts/transcript_rollback_probe.py, as in the image proofs:

1. the previous release creates its schema and seeds typed and bulk chats,
   then the database is left as a rollback can leave it: one chat written
   last by a release without rows (no conversion marker) and one damaged
   legacy value, neither converted yet; it records what it reads;
2. this release boots its schema (create_all, every migration): 0123 converts
   those chats, keeps the damaged bytes and retires the column; every chat
   must read exactly as the previous release read it (the damaged one as its
   recovery placeholder);
3. the previous release boots its own ``_init_db`` (create_all, migration
   ledger, mapped-schema check) and must find the database serviceable, read
   every chat exactly as this release does, then write: an append, a new
   chat, a rename and a purge;
4. this release must read everything the previous release wrote, exactly,
   and nothing of the purged chat may remain.

Prints one JSON report and exits non-zero on the first broken contract.
"""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "scripts" / "transcript_rollback_probe.py"

PREVIOUS_SEED = r'''
import json, sqlite3
from app.database import Base, engine, SessionLocal
from app.schema_migrations import run_migrations
from app.chat_writer import create_chat
from app import models, transcript_rows as rows
Base.metadata.create_all(bind=engine)
run_migrations(engine)
typed = [{"role": "user", "content": "héllo", "ts": 1, "cid": "c1"},
         {"role": "assistant", "id": "a1", "content": "x", "ts": 2,
          "v": [1.0, -0.0, 2**63 + 1, float("nan"), float("inf"), float("-inf")]},
         "bare", 7, None]
with SessionLocal() as db:
  db.add(create_chat(id="typed", title="Typed", messages=typed))
  # The probe's first round appends to, renames and purges bulk-0013..0015.
  for i in range(30):
    db.add(create_chat(id=f"bulk-{i:04d}", title=f"Bulk {i}",
                       messages=[{"role": "user", "content": f"q{i}", "ts": i}]))
  db.add(create_chat(id="damaged", title="Damaged", messages=[]))
  db.commit()
  rows.append(db, "typed", {"role": "assistant", "id": "a2", "content": "appended", "ts": 3})
  db.commit()
with sqlite3.connect(engine.url.database) as conn:
  # A release without rows wrote these last; the trigger drops their markers.
  conn.execute("UPDATE chats SET messages = ? WHERE id = 'bulk-0000'",
               (json.dumps([{"role": "user", "content": "written without rows"}]),))
  conn.execute("UPDATE chats SET messages = ? WHERE id = 'damaged'", (b"{broken",))
with SessionLocal() as db:
  view = {c.id: {"title": c.title, "messages": rows.read_all(db, c)} for c in db.query(models.Chat)}
print(json.dumps({"unconverted": rows.unconverted_count(SessionLocal()), "view": view}))
'''

THIS_UPGRADE = r'''
import json, sqlite3
from app.database import Base, engine, SessionLocal
from app.schema_migrations import mapped_schema_gaps, run_migrations
from app import models, transcript_rows as rows
Base.metadata.create_all(bind=engine)
run_migrations(engine)
with sqlite3.connect(engine.url.database) as conn:
  columns = [row[1] for row in conn.execute("PRAGMA table_info(chats)")]
  damage = {chat_id: bytes(raw).decode("latin-1")
            for chat_id, raw in conn.execute("SELECT chat_id, raw FROM chat_transcript_damage")}
with SessionLocal() as db:
  view = {c.id: {"title": c.title, "messages": rows.read_all(db, c)} for c in db.query(models.Chat)}
print(json.dumps({"legacy_column": "messages" in columns, "gaps": mapped_schema_gaps(engine),
                  "damage": damage, "view": view}))
'''

PREVIOUS_BOOT = r'''
import json
from app.main import _init_db
boot = _init_db()
assert boot.serviceable, boot
print(json.dumps({"serviceable": True, "schema_gaps": list(boot.schema_gaps)}))
'''

THIS_VIEW = r'''
import json, sys
from app.database import SessionLocal
from app import models, transcript_rows as rows
from sqlalchemy import text
with SessionLocal() as db:
  leftovers = {t: db.execute(text(f"SELECT COUNT(*) FROM {t} WHERE chat_id = :id"), {"id": sys.argv[1]}).scalar()
               for t in ("chat_messages", "chat_search_entries", "chat_transcript_damage")}
  view = {c.id: {"title": c.title, "messages": rows.read_all(db, c)} for c in db.query(models.Chat)}
print(json.dumps({"leftovers": leftovers, "view": view}))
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


def main(previous_ref: str) -> dict:
  work = Path(tempfile.mkdtemp(prefix="transcript-previous-"))
  try:
    return _run(previous_ref, work)
  finally:
    shutil.rmtree(work, ignore_errors=True)


def _run(previous_ref: str, work: Path) -> dict:
  previous = work / "previous"
  previous.mkdir()
  archive = subprocess.run(["git", "-C", str(ROOT), "archive", previous_ref, "backend"],
                           capture_output=True, check=True).stdout
  subprocess.run(["tar", "-x", "-C", str(previous)], input=archive, check=True)
  env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST")}
  env.update(DATABASE_URL=f"sqlite:///{work / 'shared.db'}", DATA_DIR=str(work / "data"),
             SECRET_KEY=secrets.token_hex(32), MOEBIUS_SKIP_BOOTSTRAP="1", PROBE_ROUND="1")
  (work / "data").mkdir()
  this_backend, previous_backend = ROOT / "backend", previous / "backend"
  report = {"previous_ref": previous_ref}

  seeded = run(previous_backend, env, "-c", PREVIOUS_SEED)
  report["unconverted_before_upgrade"] = seeded["unconverted"]
  upgraded = run(this_backend, env, "-c", THIS_UPGRADE)
  report["legacy_column_after_upgrade"] = upgraded["legacy_column"]
  report["schema_gaps_after_upgrade"] = upgraded["gaps"]
  report["damage_kept"] = upgraded["damage"]
  expected = dict(seeded["view"])
  placeholder = upgraded["view"].get("damaged", {}).get("messages") or [{}]
  expected["damaged"] = upgraded["view"].get("damaged")
  report["damaged_reads_as_placeholder"] = placeholder[0].get("transcript_damage") is True
  upgrade_mismatched = sorted(k for k, v in canonical(expected).items()
                              if canonical(upgraded["view"]).get(k) != v)
  report["upgrade_reads_every_chat_exactly"] = not upgrade_mismatched

  report["previous_boot"] = run(previous_backend, env, "-c", PREVIOUS_BOOT)
  previous_view = run(previous_backend, env, str(PROBE), "dump")
  previous_mismatched = sorted(k for k, v in canonical(upgraded["view"]).items()
                               if canonical(previous_view).get(k) != v)
  report["previous_reads_every_chat_exactly"] = not previous_mismatched
  wrote = run(previous_backend, env, str(PROBE), "write-old")
  report["previous_wrote"] = wrote
  previous_after = run(previous_backend, env, str(PROBE), "dump")
  returned = run(this_backend, env, "-c", THIS_VIEW, wrote["purged"])
  report["purge_leftovers"] = returned["leftovers"]
  report["nothing_lost"] = canonical(returned["view"]) == canonical(previous_after)
  ok = (seeded["unconverted"] == 2 and not upgraded["legacy_column"] and not upgraded["gaps"]
        and upgraded["damage"] == {"damaged": "{broken"} and report["damaged_reads_as_placeholder"]
        and not upgrade_mismatched and not report["previous_boot"]["schema_gaps"]
        and not previous_mismatched and wrote["expect_unconverted"] == []
        and set(returned["leftovers"].values()) == {0} and report["nothing_lost"])
  report["ok"] = ok
  if upgrade_mismatched or previous_mismatched:
    report["mismatched"] = (upgrade_mismatched + previous_mismatched)[:5]
  return report


if __name__ == "__main__":
  outcome = main(sys.argv[1])
  print(json.dumps(outcome, indent=2))
  sys.exit(0 if outcome["ok"] else 1)
