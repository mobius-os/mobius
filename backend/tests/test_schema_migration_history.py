"""Build-time contracts for self-contained, append-only migration history."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest


def _migration_guard():
  script = Path(__file__).parents[1] / "scripts" / "check-schema-migrations.py"
  spec = importlib.util.spec_from_file_location("migration_guard", script)
  assert spec and spec.loader
  guard = importlib.util.module_from_spec(spec)
  sys.modules[spec.name] = guard
  spec.loader.exec_module(guard)
  return guard


def test_checkout_schema_migration_history_matches_committed_ledger():
  """No-target checks catch one-sided checkout drift, not ledger co-edits."""
  script = Path(__file__).parents[1] / "scripts" / "check-schema-migrations.py"
  completed = subprocess.run(
    [sys.executable, str(script)],
    text=True,
    capture_output=True,
    check=False,
  )
  assert completed.returncode == 0, completed.stderr
  assert "migration hashes match migration_history.json" in (
    completed.stdout
  )


def test_published_history_cannot_be_rehashed_in_place():
  """Changing a published function remains a rewrite without a manifest."""
  guard = _migration_guard()
  published = guard.inspect_history(
    "def initial(db):\n  return db\n"
    "_SCHEMA_MIGRATIONS = ((\"0001_initial\", initial),)\n",
    source="published.py",
  )
  rewritten = guard.inspect_history(
    "def initial(db):\n  return str(db)\n"
    "_SCHEMA_MIGRATIONS = ((\"0001_initial\", initial),)\n",
    source="rewritten.py",
  )
  appended = guard.inspect_history(
    "def initial(db):\n  return db\n"
    "def next_step(db):\n  return db\n"
    "_SCHEMA_MIGRATIONS = ("
    "(\"0001_initial\", initial), (\"0002_next\", next_step))\n",
    source="appended.py",
  )

  assert guard.append_only_error(published, rewritten) == (
    "published migration 0001_initial changed"
  )
  assert guard.append_only_error(published, appended) is None


def test_published_history_cannot_be_removed_or_reordered():
  guard = _migration_guard()

  published = {"0001_initial": "one", "0002_next": "two"}
  removed = guard.append_only_error(published, {"0001_initial": "one"})
  reordered = guard.append_only_error(published, {
    "0002_next": "two",
    "0001_initial": "one",
  })
  assert removed == "published migration 0002_next was removed"
  assert reordered == (
    "published migration 0001_initial was reordered, removed, or renamed "
    "to 0002_next"
  )


def test_committed_history_rejects_one_sided_registry_or_code_drift():
  guard = _migration_guard()
  candidate = {
    "0001_initial": ("initial", "a" * 64),
    "0002_next": ("next_step", "b" * 64),
  }

  assert guard.committed_history_error({
    "0001_initial": "a" * 64,
  }, candidate) == (
    "registry and migration_history.json differ; append the new version and "
    "its hash without editing or renumbering prior entries"
  )
  assert guard.committed_history_error({
    "0002_next": "b" * 64,
    "0001_initial": "a" * 64,
  }, candidate) == (
    "registry and migration_history.json differ; append the new version and "
    "its hash without editing or renumbering prior entries"
  )
  assert guard.committed_history_error({
    "0001_initial": "c" * 64,
    "0002_next": "b" * 64,
  }, candidate) == (
    "migration code differs from migration_history.json for 0001_initial; "
    "restore the matching entry and append a new migration"
  )


def test_new_migration_cannot_import_mutable_runtime_helpers():
  """Published migrations own their behavior instead of freezing app code."""
  guard = _migration_guard()
  source = (
    "def migrate(db):\n"
    "  from app.helper import normalize\n"
    "  return normalize(db)\n"
    "_SCHEMA_MIGRATIONS = ((\"0016_new\", migrate),)\n"
  )

  with pytest.raises(SystemExit):
    guard.inspect_history(source, source="candidate.py")


def test_migration_hash_includes_migration_owned_helpers():
  guard = _migration_guard()
  first = guard.inspect_history(
    "def normalize(value):\n"
    "  return value\n"
    "def migrate(db):\n"
    "  return normalize(db)\n"
    "_SCHEMA_MIGRATIONS = ((\"0016_new\", migrate),)\n",
    source="first.py",
  )
  second = guard.inspect_history(
    "def normalize(value):\n"
    "  return str(value)\n"
    "def migrate(db):\n"
    "  return normalize(db)\n"
    "_SCHEMA_MIGRATIONS = ((\"0016_new\", migrate),)\n",
    source="second.py",
  )

  assert first["0016_new"] != second["0016_new"]


def test_full_identity_not_numeric_prefix_owns_a_shipped_migration():
  guard = _migration_guard()
  history = guard.inspect_history(
    'def first(db):\n  return db\n'
    'def second(db):\n  return db\n'
    'def third(db):\n  return db\n'
    '_SCHEMA_MIGRATIONS = (("0042_first", first), '
    '("0042_second", second), ("0016_third", third))\n',
    source='reconciled.py',
  )
  assert list(history) == ['0042_first', '0042_second', '0016_third']
  with pytest.raises(SystemExit):
    guard.inspect_history(
      'def first(db):\n  return db\n'
      'def second(db):\n  return db\n'
      '_SCHEMA_MIGRATIONS = (("0042_same", first), ("0042_same", second))\n',
      source='duplicate.py',
    )


def test_published_migrations_at_the_floor_may_be_deleted_and_the_rest_stay_frozen():
  guard = _migration_guard()
  published = {"0001_initial": "one", "0002_floor": "two", "0003_above": "three"}
  floor = frozenset({"0001_initial", "0002_floor"})

  assert guard.append_only_error(published, {"0003_above": "three"}, floor) is None
  assert guard.append_only_error(
    published, {"0002_floor": "two", "0003_above": "three", "0004_new": "four"}, floor,
  ) is None
  assert guard.append_only_error(published, {}, floor) == (
    "published migration 0003_above was removed"
  )
  assert guard.append_only_error(published, {"0003_above": "changed"}, floor) == (
    "published migration 0003_above changed"
  )
  # A floor entry that is kept is still frozen.
  assert guard.append_only_error(
    published, {"0002_floor": "changed", "0003_above": "three"}, floor,
  ) == "published migration 0002_floor changed"
  # Without a published floor nothing may go.
  assert guard.append_only_error(published, {"0003_above": "three"}) == (
    "published migration 0001_initial was reordered, removed, or renamed to 0003_above"
  )


def test_a_release_may_bring_a_raised_floor_and_its_deletions_together():
  guard = _migration_guard()
  raised = frozenset({"0001_initial", "0002_floor"})
  # Stable before it had a floor, and with an older one. What it has above the
  # raised floor stays frozen.
  assert guard.deletable_ids(
    {"0001_initial": "one", "0002_floor": "two", "0003_above": "three"}, frozenset(), raised,
  ) == raised
  assert guard.deletable_ids({"0002_floor": "two"}, frozenset({"0001_initial"}), raised) == raised
  # A stable branch still below the raised floor has databases it would refuse.
  assert guard.deletable_ids({"0001_initial": "one"}, frozenset(), raised) == frozenset()
  older = frozenset({"0001_initial"})
  assert guard.deletable_ids({}, older, raised) == older


def test_this_checkout_can_be_released_over_the_floor_release():
  """The next release replaces the floor release or a later one."""
  from app.data_floor import FLOOR_COMMIT

  guard = _migration_guard()
  if subprocess.run(
    ["git", "cat-file", "-e", f"{FLOOR_COMMIT}^{{commit}}"], cwd=guard.ROOT, capture_output=True,
  ).returncode:
    pytest.skip("the floor release is not in this checkout")
  completed = subprocess.run(
    [sys.executable, str(guard.ROOT / "backend/scripts/check-schema-migrations.py"), "--against", FLOOR_COMMIT],
    text=True, capture_output=True,
  )
  assert completed.returncode == 0, completed.stderr


def test_the_floor_only_grows():
  guard = _migration_guard()
  assert guard.floor_error(frozenset({"a"}), frozenset({"a", "b"})) is None
  assert guard.floor_error(frozenset({"a", "b"}), frozenset({"b"})) == (
    "FLOOR_MIGRATIONS lost published ID(s) a; the floor only grows"
  )


def test_the_floor_is_read_from_data_floor():
  from app.data_floor import FLOOR_MIGRATIONS

  guard = _migration_guard()
  assert guard.floor_ids(guard.FLOOR.read_text(encoding="utf-8"), source="data_floor.py") == (
    FLOOR_MIGRATIONS
  )
  for source in (
    "FLOOR_MIGRATIONS = frozenset(compute())\n",
    'FLOOR_MIGRATIONS = frozenset({"a", "b"})\nFLOOR_MIGRATIONS = FLOOR_MIGRATIONS - {"b"}\n',
    'FLOOR_MIGRATIONS = frozenset({"a", "b"})\nFLOOR_MIGRATIONS -= {"b"}\n',
    'FLOOR_MIGRATIONS = set({"a", "b"})\nFLOOR_MIGRATIONS.remove("b")\n',
  ):
    with pytest.raises(SystemExit):
      guard.floor_ids(source, source="unreadable.py")


def test_the_registry_is_bound_once():
  guard = _migration_guard()
  registry = 'def _one(eng): pass\n_SCHEMA_MIGRATIONS = (("0001_one", _one),)\n'
  assert list(guard.inspect_history(registry, source="one.py")) == ["0001_one"]
  for second in ("_SCHEMA_MIGRATIONS = ()\n", "_SCHEMA_MIGRATIONS += ()\n"):
    with pytest.raises(SystemExit):
      guard.inspect_history(registry + second, source="two.py")
  with pytest.raises(SystemExit):  # A list could still change after the literal.
    guard.inspect_history(
      'def _one(eng): pass\n_SCHEMA_MIGRATIONS = [("0001_one", _one)]\n', source="list.py",
    )


def test_a_floor_id_is_never_registered_again():
  guard = _migration_guard()
  floor = frozenset({"0001_initial"})
  assert guard.floor_entry_error({"0002_above": "two"}, {"0002_above": "two"}, floor) is None
  # Raising the floor over migrations still registered is the first step.
  assert guard.floor_entry_error({"0001_initial": "one"}, {"0001_initial": "one"}, floor) is None
  assert "0001_initial is at the upgrade floor" in guard.floor_entry_error(
    {"0002_above": "two"}, {"0002_above": "two", "0001_initial": "new"}, floor,
  )
