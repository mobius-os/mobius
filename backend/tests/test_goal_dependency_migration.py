"""Legacy work interests remain readable, non-waking history on upgrade."""

import pytest

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from app import models, schema_migrations
from app.chat_writer import create_chat


def test_fresh_dependency_table_keeps_columns_previous_releases_map(tmp_path):
  # create_all runs before migrations. A table it creates must still carry
  # every column a previous release maps, or rolling back reports a schema gap.
  eng = create_engine(f"sqlite:///{tmp_path / 'fresh-dependencies.db'}")
  models.Base.metadata.create_all(eng)
  assert 'task_id' in {col['name'] for col in inspect(eng).get_columns('goal_dependencies')}
  assert schema_migrations.mapped_schema_gaps(eng) == []
  eng.dispose()


@pytest.mark.parametrize("foreign_keys", [False, True])
def test_retired_audit_rows_have_no_guarantee_beyond_chat_purge(tmp_path, foreign_keys):
  """Keep the existing FK policy; retained rows never become runtime follows."""
  eng = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
  models.Base.metadata.create_all(eng)
  with Session(eng) as db:
    db.add(models.Owner(id=1, username="owner", hashed_password="unused"))
    db.add(create_chat(id="audit-chat", title="Old", messages=[]))
    db.add(models.AgentWorkClaim(id="audit-claim", owner_id=1,
      work_key="audit:work", summary="Work", owner_run_id="old-run"))
    db.commit()
    db.add(models.AgentWorkInterest(id="audit-row", claim_id="audit-claim",
      chat_id="audit-chat", goal_id="old-goal"))
    db.commit()
  with eng.connect() as conn:
    conn.exec_driver_sql(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
    assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == int(foreign_keys)
    conn.execute(text("DELETE FROM chats WHERE id='audit-chat'"))
    assert conn.execute(text("SELECT count(*) FROM agent_work_interests")).scalar_one() == (0 if foreign_keys else 1)
    assert conn.execute(text("SELECT count(*) FROM goal_dependencies")).scalar_one() == 0
    conn.commit()
  eng.dispose()
