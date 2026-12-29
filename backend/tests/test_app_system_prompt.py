"""Installed-app system-prompt composition and uninstall boundary."""
from app.chat_writer import create_chat
from test_app_fixtures import accept_app_consent

from datetime import datetime, UTC
import json
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
import pytest

from app import app_git, models
from app.config import get_settings
from app.install import _validate_manifest
from app.system_prompts import (
  backfill_started_chat_prompt_snapshots,
  compose_system_prompt,
  prompt_for_chat,
)
from tests.test_apps_install import (  # noqa: F401
  JSX,
  _bypass_cron_scaffold,
  _fake_async_client,
  _stub_resolver_run_chat,
  bypass_url_validation,
)


def _publish(source: Path) -> str:
  """Commit the worktree as an accepted revision, as install/apply would."""
  app_git.ensure_repo(source)
  app_git.commit_local(source, "apply app source")
  return app_git.head_sha(source, app_git.LOCAL_BRANCH)


def _manifest(**over):
  value = {
    "id": "memory",
    "name": "Memory",
    "version": "2.0.0",
    "description": "System memory",
    "entry": "index.jsx",
    "source_files": ["memory-core.md"],
    "system_prompt": "memory-core.md",
  }
  value.update(over)
  return value


@pytest.mark.parametrize("value", ["../x.md", "dir/x.md", ".hidden.md", "x.txt", 7])
def test_system_prompt_manifest_requires_bare_markdown(value):
  with pytest.raises(HTTPException, match="system_prompt"):
    _validate_manifest(_manifest(system_prompt=value))


def test_system_prompt_must_be_a_declared_source_file():
  with pytest.raises(HTTPException, match="source_files"):
    _validate_manifest(_manifest(source_files=[]))


def test_no_fragments_returns_base_bytes_verbatim(db):
  base = "base prompt\n"
  assert compose_system_prompt(base, db) == base


def test_only_live_app_fragments_are_composed_in_stable_order(db, tmp_path):
  apps = Path(get_settings().data_dir) / "apps"
  first = apps / "one"
  second = apps / "two"
  gone = apps / "gone"
  for path, text in ((first, "FIRST"), (second, "SECOND"), (gone, "GONE")):
    path.mkdir(parents=True)
    (path / "fragment.md").write_text(text, encoding="utf-8")
  db.add_all([
    models.App(
      id=20, name="two", slug="two", source_dir=str(second),
      system_prompt_file="fragment.md", source_commit=_publish(second),
    ),
    models.App(
      id=10, name="one", slug="one", source_dir=str(first),
      system_prompt_file="fragment.md", source_commit=_publish(first),
    ),
    models.App(
      id=5, name="gone", slug="gone", source_dir=str(gone),
      system_prompt_file="fragment.md", source_commit=_publish(gone),
      deleted_at=datetime.now(UTC),
    ),
  ])
  db.commit()

  prompt = compose_system_prompt("BASE\n", db)
  assert prompt.startswith("BASE\n")
  assert prompt.index("FIRST") < prompt.index("SECOND")
  assert f"source_dir: {first}" in prompt
  assert "GONE" not in prompt


def test_lingering_fragment_is_inert_after_soft_uninstall(db, tmp_path):
  source = Path(get_settings().data_dir) / "apps" / "memory"
  source.mkdir(parents=True)
  (source / "memory-core.md").write_text("GRAPH INSTRUCTIONS", encoding="utf-8")
  app = models.App(
    name="Memory", slug="memory", source_dir=str(source),
    system_prompt_file="memory-core.md", source_commit=_publish(source),
  )
  db.add(app)
  db.commit()
  assert "GRAPH INSTRUCTIONS" in compose_system_prompt("BASE", db)

  app.deleted_at = datetime.now(UTC)
  db.commit()
  assert compose_system_prompt("BASE", db) == "BASE"
  assert (source / "memory-core.md").is_file()


def test_install_persists_system_prompt_capability(
  client, auth, db, bypass_url_validation,
):
  base = "https://system-prompt.test/memory/"
  manifest = _manifest()
  responses = {
    base + "mobius.json": (200, json.dumps(manifest).encode()),
    base + "index.jsx": (200, JSX.encode()),
    base + "memory-core.md": (200, b"RETRIEVE ON DEMAND"),
  }
  with patch(
    "app.install.httpx.AsyncClient",
    side_effect=_fake_async_client(responses),
  ):
    response = client.post("/api/apps/install", headers=auth, json={
      "manifest_url": base + "mobius.json",
    })

  assert response.status_code == 201, response.text
  app = db.query(models.App).filter(models.App.slug == "memory").one()
  assert app.system_prompt_file == "memory-core.md"
  assert response.json()["system_prompt_file"] == "memory-core.md"
  # A Store app's instructions reach agents only after the owner accepted it.
  assert "RETRIEVE ON DEMAND" not in compose_system_prompt("BASE", db)
  accept_app_consent(client, auth, app.id)
  db.expire_all()
  assert "RETRIEVE ON DEMAND" in compose_system_prompt("BASE", db)


def test_installed_app_suffix_also_applies_to_custom_chat_prompts(monkeypatch, db):
  monkeypatch.setattr(
    "app.system_prompts.compose_system_prompt",
    lambda base, db, **_: base + "\n\n<!-- installed app: memory -->\nRECALL\n",
  )
  row = create_chat(id="custom", title="Custom", messages=[])
  db.add(row)
  db.commit()

  assert prompt_for_chat(row, "CUSTOM", db, persist=True) == (
    "CUSTOM\n\n<!-- installed app: memory -->\nRECALL\n"
  )


def test_chat_prompt_is_content_addressed_and_stable_after_uninstall(db):
  source = Path(get_settings().data_dir) / "apps" / "memory"
  source.mkdir(parents=True)
  fragment = source / "memory-core.md"
  fragment.write_text("MEMORY V1", encoding="utf-8")
  app = models.App(
    name="Memory", slug="memory", source_dir=str(source),
    system_prompt_file="memory-core.md", source_commit=_publish(source),
  )
  first = create_chat(id="first", title="First", messages=[])
  second = create_chat(id="second", title="Second", messages=[])
  db.add_all([app, first, second])
  db.commit()

  captured = prompt_for_chat(first, "BASE", db, persist=True)
  db.commit()
  assert "MEMORY V1" in captured
  digest = first.system_prompt_snapshot_id
  assert digest

  fragment.write_text("MEMORY V2", encoding="utf-8")
  app.source_commit = _publish(source)
  app.deleted_at = datetime.now(UTC)
  db.commit()

  # Existing chat resolves the immutable bytes; a chat starting after the
  # uninstall sees only the base prompt.
  assert prompt_for_chat(first, "CHANGED BASE", db, persist=True) == captured
  assert first.system_prompt_snapshot_id == digest
  assert prompt_for_chat(second, "BASE", db, persist=True) == "BASE"
  db.commit()


def test_app_update_changes_only_chats_started_after_update(db):
  source = Path(get_settings().data_dir) / "apps" / "updated-memory"
  source.mkdir(parents=True)
  fragment = source / "memory-core.md"
  fragment.write_text("MEMORY V1", encoding="utf-8")
  app = models.App(
    name="Memory", slug="updated-memory", source_dir=str(source),
    system_prompt_file="memory-core.md", source_commit=_publish(source),
  )
  first = create_chat(id="before-update", title="Before", messages=[])
  second = create_chat(id="after-update", title="After", messages=[])
  db.add_all([app, first, second])
  db.commit()

  before = prompt_for_chat(first, "BASE", db, persist=True)
  db.commit()
  fragment.write_text("MEMORY V2", encoding="utf-8")
  app.source_commit = _publish(source)
  db.commit()

  after = prompt_for_chat(second, "BASE", db, persist=True)
  db.commit()

  assert "MEMORY V1" in before and "MEMORY V2" not in before
  assert "MEMORY V2" in after and "MEMORY V1" not in after
  assert prompt_for_chat(first, "CHANGED", db, persist=False) == before
  assert first.system_prompt_snapshot_id != second.system_prompt_snapshot_id


def test_identical_chat_prompts_share_one_snapshot_row(db):
  first = create_chat(id="first-shared", title="First", messages=[])
  second = create_chat(id="second-shared", title="Second", messages=[])
  db.add_all([first, second])
  db.commit()

  assert prompt_for_chat(first, "BASE", db, persist=True) == "BASE"
  assert prompt_for_chat(second, "BASE", db, persist=True) == "BASE"
  db.commit()

  assert first.system_prompt_snapshot_id == second.system_prompt_snapshot_id
  assert db.query(models.SystemPromptSnapshot).count() == 1


def test_unstarted_chat_context_preview_does_not_freeze_live_fragments(db):
  source = Path(get_settings().data_dir) / "apps" / "preview-memory"
  source.mkdir(parents=True)
  fragment = source / "memory-core.md"
  fragment.write_text("V1", encoding="utf-8")
  app = models.App(
    name="Memory", slug="preview-memory", source_dir=str(source),
    system_prompt_file="memory-core.md", source_commit=_publish(source),
  )
  row = create_chat(id="preview", title="Preview", messages=[])
  db.add_all([app, row])
  db.commit()

  assert "V1" in prompt_for_chat(row, "BASE", db, persist=False)
  assert row.system_prompt_snapshot_id is None
  fragment.write_text("V2", encoding="utf-8")
  app.source_commit = _publish(source)
  db.commit()
  assert "V2" in prompt_for_chat(row, "BASE", db, persist=False)


def test_rollout_backfill_freezes_started_chats_but_not_empty_drafts(db):
  started = create_chat(
    id="legacy-started", title="Started", messages=[{"role": "user", "text": "hi"}],
  )
  empty = create_chat(id="legacy-empty", title="Empty", messages=[])
  db.add_all([started, empty])
  db.commit()

  count = backfill_started_chat_prompt_snapshots(
    db, lambda row: "CUSTOM" if row.id == "legacy-started" else "BASE",
  )
  db.commit()

  assert count == 1
  assert started.system_prompt_snapshot_id
  assert prompt_for_chat(started, "CHANGED", db, persist=False) == "CUSTOM"
  assert empty.system_prompt_snapshot_id is None


def test_any_installed_app_may_contribute_a_fragment(db):
  """No app class gates prompt authority: the install review is the consent."""
  source = Path(get_settings().data_dir) / "apps" / "ordinary"
  source.mkdir(parents=True)
  (source / "fragment.md").write_text("ORDINARY RULE", encoding="utf-8")
  db.add(models.App(
    name="Ordinary", slug="ordinary", source_dir=str(source),
    system_prompt_file="fragment.md", source_commit=_publish(source),
  ))
  db.commit()

  composed = compose_system_prompt("BASE", db)
  assert composed.startswith("BASE\n\n<!-- installed app: ordinary; source_dir: ")
  assert composed.endswith("ORDINARY RULE\n")


def test_manifest_prompt_no_longer_needs_a_system_flag():
  _validate_manifest(_manifest())


@pytest.mark.parametrize("filename", [
  "rules[1].md", "rules*.md", ":(glob)rules*.md",
  ":(literal)rules.md",
])
def test_accepted_prompt_filename_is_literal_not_a_git_pathspec(db, filename):
  _validate_manifest(_manifest(system_prompt=filename, source_files=[filename]))
  source = Path(get_settings().data_dir) / "apps" / "literalprompt"
  source.mkdir(parents=True)
  (source / filename).write_text("LITERAL RULE", encoding="utf-8")
  (source / "rules1.md").write_text("OTHER RULE", encoding="utf-8")
  (source / "rules.md").write_text("OTHER RULE", encoding="utf-8")
  db.add(models.App(
    name="Literal prompt", slug="literalprompt", source_dir=str(source),
    system_prompt_file=filename, source_commit=_publish(source),
  ))
  db.commit()

  composed = compose_system_prompt("BASE", db)
  assert "LITERAL RULE" in composed
  assert "OTHER RULE" not in composed


def test_symlink_fragment_is_never_read(db, tmp_path):
  secret = tmp_path / "secret.md"
  secret.write_text("HOST SECRET", encoding="utf-8")
  source = Path(get_settings().data_dir) / "apps" / "memory"
  source.mkdir(parents=True)
  (source / "fragment.md").symlink_to(secret)
  db.add(models.App(
    name="Memory", slug="memory", source_dir=str(source),
    system_prompt_file="fragment.md", source_commit=_publish(source),
  ))
  db.commit()

  # Git records the link itself, never the target's bytes; a non-regular tree
  # entry contributes nothing, not even its target path.
  assert compose_system_prompt("BASE", db) == "BASE"


def test_unapplied_fragment_edit_never_reaches_new_chats(db):
  """An interrupted worktree edit stays inert until an explicit apply."""
  source = Path(get_settings().data_dir) / "apps" / "reflection"
  source.mkdir(parents=True)
  fragment = source / "reflection-core.md"
  fragment.write_text("COMPLETE RULE.", encoding="utf-8")
  app = models.App(
    name="Reflection", slug="reflection", source_dir=str(source),
    system_prompt_file="reflection-core.md", source_commit=_publish(source),
  )
  db.add(app)
  db.commit()

  fragment.write_text("HALF-WRITTEN RU", encoding="utf-8")
  draft = compose_system_prompt("BASE", db)
  assert "COMPLETE RULE." in draft
  assert "HALF-WRITTEN" not in draft

  fragment.write_text("REVISED RULE.", encoding="utf-8")
  app.source_commit = _publish(source)
  db.commit()
  applied = compose_system_prompt("BASE", db)
  assert "REVISED RULE." in applied
  assert "COMPLETE RULE." not in applied


def test_app_without_accepted_revision_contributes_no_fragment(db):
  source = Path(get_settings().data_dir) / "apps" / "unapplied"
  source.mkdir(parents=True)
  (source / "fragment.md").write_text("NEVER APPLIED", encoding="utf-8")
  db.add(models.App(
    name="Unapplied", slug="unapplied", source_dir=str(source),
    system_prompt_file="fragment.md",
  ))
  db.commit()

  assert compose_system_prompt("BASE", db) == "BASE"


def test_oversized_accepted_fragment_is_skipped(db):
  source = Path(get_settings().data_dir) / "apps" / "huge"
  source.mkdir(parents=True)
  (source / "fragment.md").write_text("x" * (256 * 1024 + 1), encoding="utf-8")
  db.add(models.App(
    name="Huge", slug="huge", source_dir=str(source),
    system_prompt_file="fragment.md", source_commit=_publish(source),
  ))
  db.commit()

  assert compose_system_prompt("BASE", db) == "BASE"


def test_fragment_added_after_the_last_apply_contributes_nothing(db):
  source = Path(get_settings().data_dir) / "apps" / "newfragment"
  source.mkdir(parents=True)
  (source / "index.jsx").write_text("export default () => null\n", encoding="utf-8")
  accepted = _publish(source)
  (source / "fragment.md").write_text("NOT YET APPLIED", encoding="utf-8")
  db.add(models.App(
    name="New fragment", slug="newfragment", source_dir=str(source),
    system_prompt_file="fragment.md", source_commit=accepted,
  ))
  db.commit()

  assert compose_system_prompt("BASE", db) == "BASE"


@pytest.mark.parametrize("revision", ["HEAD", "short"])
def test_accepted_revision_must_be_an_exact_commit_id(db, revision):
  source = Path(get_settings().data_dir) / "apps" / "movingref"
  source.mkdir(parents=True)
  (source / "fragment.md").write_text("PINNED ONLY", encoding="utf-8")
  accepted = _publish(source)
  db.add(models.App(
    name="Moving ref", slug="movingref", source_dir=str(source),
    system_prompt_file="fragment.md",
    source_commit=accepted[:7] if revision == "short" else revision,
  ))
  db.commit()

  assert compose_system_prompt("BASE", db) == "BASE"
