"""Boot backfills that would read every chat row stay off the boot path.

Historical session-link seeding was a one-time migration (0120). The
prompt-snapshot sweep stays per boot (it composes live prompts) but reads only
the partial index ``ix_chats_prompt_unsnapshotted`` instead of every chat row.
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.schema_migrations as migrations
import app.startup as startup
from app import models
from app.schema_migrations import run_migrations, schema_migration_history


PROMPT_INDEX = "0121_chat_unsnapshotted_prompt_index"


def test_boot_plan_no_longer_rescans_every_chat_for_session_links():
  names = {task.name for task in startup.DATABASE_STARTUP_TASKS}
  assert "backfill session links" not in names
  assert "backfill prompt snapshots" in names


def _prompt_backfill_plan(eng) -> str:
  # Plan on fresh connections: a pooled one may keep this statement as it was
  # planned before the index existed, depending on how many connections the
  # migrations happened to use.
  eng.dispose()
  with Session(eng) as db:
    query = (
      db.query(models.Chat.id)  # not columns a later migration adds
      .filter(models.Chat.system_prompt_snapshot_id.is_(None))
      .order_by(models.Chat.created_at.asc(), models.Chat.id.asc())
    )
    sql = str(query.statement.compile(eng, compile_kwargs={"literal_binds": True}))
  with eng.connect() as conn:
    return " ".join(row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql))


def test_prompt_snapshot_sweep_reads_the_unsnapshotted_index_not_every_chat(tmp_path, monkeypatch):
  monkeypatch.setenv("DATA_DIR", str(tmp_path))
  eng = create_engine(f"sqlite:///{tmp_path / 'prompt-index.db'}")
  try:
    models.Base.metadata.create_all(bind=eng)
    run_migrations(eng)

    plan = _prompt_backfill_plan(eng)
    assert "ix_chats_prompt_unsnapshotted" in plan
    assert "TEMP B-TREE" not in plan
    assert PROMPT_INDEX in {row["version"] for row in schema_migration_history(eng)}
    assert migrations.mapped_schema_gaps(eng) == []
  finally:
    eng.dispose()
