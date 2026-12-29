"""Any app can list the items it keeps (``contributes.creations``) and hand its
own over to Projects; Möbius knows no particular app or folder layout."""

import json
import os
from pathlib import Path

import pytest

from app import app_consent, app_contributions, models
from app.app_capabilities import contract_and_digest, diff_contracts
from app.timeutil import now_naive_utc
from test_app_fixtures import create_local_app

CREATIONS = {"version": 1, "records": "items", "sources": "sources", "open": "item"}
TEX = "\\documentclass{article}\\begin{document}Hello\\end{document}"


def _declared(creations=CREATIONS):
  return {"contributes": {"creations": creations}}


def test_a_declaration_is_kept_and_an_unknown_version_left_out():
  assert app_contributions.normalize(_declared())["creations"] == CREATIONS
  without_sources = {key: value for key, value in CREATIONS.items() if key != "sources"}
  assert app_contributions.normalize(_declared(without_sources))["creations"] == without_sources
  # A newer record format installs on this Möbius; it just lists nothing.
  assert app_contributions.normalize(_declared({**CREATIONS, "version": 2})) is None


@pytest.mark.parametrize("creations, says", [
  ("items", "must be an object"),
  ({**CREATIONS, "version": True}, "whole number"),
  ({**CREATIONS, "version": 1.0}, "whole number"),
  ({**CREATIONS, "records": "../items"}, "one folder name"),
  ({**CREATIONS, "records": "a/b"}, "one folder name"),
  ({**CREATIONS, "records": ".hidden"}, "one folder name"),
  ({**CREATIONS, "sources": "items"}, "other than `records`"),
  ({**CREATIONS, "sources": "/abs"}, "other than `records`"),
  ({**CREATIONS, "open": "Item:x"}, "intent kind"),
])
def test_a_mistake_in_the_declaration_is_named(creations, says):
  with pytest.raises(app_contributions.ContributionError, match=says):
    app_contributions.normalize(_declared(creations))


def test_declaring_creations_changes_no_other_app_and_asks_nothing():
  plain, _ = contract_and_digest({"contributes": {"actions": [], "components": [
    {"id": "saver", "title": "Save"},
  ]}})
  assert "creations" not in plain["contributes"]
  declared, _ = contract_and_digest(_declared())
  assert declared["contributes"]["creations"] == CREATIONS
  assert diff_contracts(contract_and_digest({})[0], declared)["widens"] is False
  assert app_consent.rows_from_contract(declared) == app_consent.rows_from_contract(
    contract_and_digest({})[0],
  )


def test_the_shell_sees_a_declaration_only_while_the_app_may_act(client, auth, db, monkeypatch):
  created = create_local_app(client, auth, name="Boards", manifest_extra=_declared())
  [listed] = [row for row in client.get("/api/apps/", headers=auth).json() if row["id"] == created["id"]]
  assert listed["contributes"]["creations"] == CREATIONS
  monkeypatch.setattr(app_consent, "dormant", lambda app: True)
  [listed] = [row for row in client.get("/api/apps/", headers=auth).json() if row["id"] == created["id"]]
  assert listed["contributes"] is None


def _app(db, data_root, slug, contract):
  source = data_root / "apps" / slug
  source.mkdir(parents=True)
  (source / "index.jsx").write_text("export default function App() {}")
  app = models.App(
    name=slug, description="", jsx_source="", slug=slug, source_dir=str(source),
    capability_contract=contract,
  )
  db.add(app)
  db.commit()
  db.refresh(app)
  return app


def _item(storage, item_id, *, records="items", sources="sources", template="document-builder:document",
          updated="2026-01-01T00:00:00Z"):
  (storage / records).mkdir(parents=True, exist_ok=True)
  (storage / sources / item_id).mkdir(parents=True, exist_ok=True)
  (storage / sources / item_id / "main.tex").write_text(TEX)
  record = storage / records / f"{item_id}.json"
  record.write_text(json.dumps({
    "id": item_id, "title": f"Item {item_id}", "current_version": 1,
    "created_at": updated, "updated_at": updated,
    "project_import": {"template_id": template, "files": [
      {"storage_path": f"{sources}/{item_id}/main.tex", "path": "main.tex"},
    ]},
  }))
  return record


@pytest.fixture
def builder(db):
  data_root = Path(os.environ["DATA_DIR"])
  source = data_root / "apps" / "latex-package"
  source.mkdir(parents=True)
  (source / "index.jsx").write_text("export default function App() {}")
  app = models.App(
    name="LaTeX", description="", jsx_source="", slug="document-builder",
    source_dir=str(source), project_templates_json=[{
      "id": "document", "name": "Document", "kind": "document", "files": {},
      "previews": [{"id": "document", "name": "Document", "source": "main.tex", "builder": "latex"}],
      "artifact_types": [{
        "id": "latex", "name": "PDF", "extensions": ["tex"], "preview": "pdf",
        "script": "project-builder.sh", "output": "{stem}.pdf",
      }],
    }],
  )
  db.add(app)
  db.commit()
  return app


def _storage(data_root, app):
  return data_root / "apps" / str(app.id)


def test_each_app_lists_and_hands_over_only_its_own_items(client, auth, db, builder):
  data_root = Path(os.environ["DATA_DIR"])
  boards = _app(db, data_root, "boards", _declared())
  notes = _app(db, data_root, "notes", _declared({**CREATIONS, "records": "notes", "sources": "drafts"}))
  # The same layout without a declaration, even under the old slug, is not read.
  undeclared = _app(db, data_root, "pages", None)
  _item(_storage(data_root, boards), "doc", updated="2026-01-02T00:00:00Z")
  _item(_storage(data_root, notes), "doc", records="notes", sources="drafts")
  _item(_storage(data_root, undeclared), "doc")
  _item(_storage(data_root, undeclared), "doc", records="artifacts")

  listed = client.get("/api/projects/import-sources", headers=auth).json()["artifacts"]
  assert [(row["catalog_app_id"], row["id"]) for row in listed] == [(boards.id, "doc"), (notes.id, "doc")]

  refused = client.post("/api/projects/import", headers=auth, json={
    "kind": "artifact", "source_id": "doc", "catalog_app_id": undeclared.id,
  })
  assert refused.status_code == 404, refused.text
  assert client.post("/api/projects/import", headers=auth, json={
    "kind": "artifact", "source_id": "doc",
  }).status_code == 422

  imported = client.post("/api/projects/import", headers=auth, json={
    "kind": "artifact", "source_id": "doc", "catalog_app_id": notes.id,
  })
  assert imported.status_code == 200, imported.text
  project = db.get(models.Project, imported.json()["id"])
  assert data_root / project.root_path == _storage(data_root, notes) / "drafts" / "doc"
  assert imported.json()["template"]["imported_from"]["app_id"] == notes.id
  # The other app's item with the same id is still its own, unmanaged work.
  listed = client.get("/api/projects/import-sources", headers=auth).json()["artifacts"]
  assert [(row["catalog_app_id"], row["id"]) for row in listed] == [(boards.id, "doc")]
  second = client.post("/api/projects/import", headers=auth, json={
    "kind": "artifact", "source_id": "doc", "catalog_app_id": boards.id,
  })
  assert second.status_code == 200 and second.json()["id"] != project.id


def test_records_that_could_reach_elsewhere_are_never_read(client, auth, db, builder):
  data_root = Path(os.environ["DATA_DIR"])
  boards = _app(db, data_root, "boards", _declared())
  storage = _storage(data_root, boards)
  _item(storage, "kept")
  # A record whose id is not its file name, an oversized one and a symlinked
  # one are skipped; a record cannot point the source folder elsewhere.
  record = _item(storage, "renamed")
  record.write_text(record.read_text().replace('"id": "renamed"', '"id": "../kept"'))
  big = _item(storage, "big")
  big.write_text(big.read_text()[:-1] + ', "pad": "' + "x" * (1024 * 1024) + '"}')
  outside = data_root / "outside.json"
  outside.write_text((storage / "items" / "kept.json").read_text().replace("kept", "linked"))
  (storage / "items" / "linked.json").symlink_to(outside)
  escaping = _item(storage, "escaping")
  escaping.write_text(escaping.read_text().replace("sources/escaping/main.tex", "../outside.tex"))
  listed = client.get("/api/projects/import-sources", headers=auth).json()["artifacts"]
  assert [row["id"] for row in listed] == ["kept"]


def test_a_symlinked_records_folder_lists_nothing(client, auth, db, builder):
  data_root = Path(os.environ["DATA_DIR"])
  boards = _app(db, data_root, "boards", _declared())
  elsewhere = data_root / "elsewhere"
  _item(elsewhere, "doc")
  storage = _storage(data_root, boards)
  storage.mkdir(parents=True)
  (storage / "items").symlink_to(elsewhere / "items")
  assert client.get("/api/projects/import-sources", headers=auth).json()["artifacts"] == []


def test_a_sources_folder_linked_into_another_app_reaches_none_of_its_projects(client, auth, db, builder):
  data_root = Path(os.environ["DATA_DIR"])
  notes = _app(db, data_root, "notes", _declared())
  _item(_storage(data_root, notes), "doc")
  owned = client.post("/api/projects/import", headers=auth, json={
    "kind": "artifact", "source_id": "doc", "catalog_app_id": notes.id,
  })
  assert owned.status_code == 200, owned.text
  boards = _app(db, data_root, "boards", _declared())
  storage = _storage(data_root, boards)
  _item(storage, "doc", sources="unused")
  (storage / "sources").symlink_to(_storage(data_root, notes) / "sources")
  reached = client.post("/api/projects/import", headers=auth, json={
    "kind": "artifact", "source_id": "doc", "catalog_app_id": boards.id,
  })
  assert reached.status_code == 409 and "id" not in reached.json()
  # A link that loops hides only this app's items, not everyone's.
  (storage / "sources").unlink()
  (storage / "sources").symlink_to(storage / "sources")
  _item(_storage(data_root, notes), "second")
  listed = client.get("/api/projects/import-sources", headers=auth).json()["artifacts"]
  assert [(row["catalog_app_id"], row["id"]) for row in listed] == [(notes.id, "second")]


def test_a_page_added_to_projects_before_the_declaration_stays_its_project(client, auth, db, builder):
  """Projects made from Pages before this change carry no app id; the source
  folder still identifies them, so nothing is offered or imported twice."""
  data_root = Path(os.environ["DATA_DIR"])
  pages = _app(db, data_root, "pages", _declared({**CREATIONS, "records": "artifacts", "open": "artifact"}))
  storage = _storage(data_root, pages)
  _item(storage, "paper", records="artifacts")
  root = storage / "sources" / "paper"
  legacy = models.Project(
    id="legacy-page-project", name="Paper", project_type="document-builder:document",
    root_path=root.relative_to(data_root).as_posix(),
    template_snapshot_json={"imported_from": {
      "kind": "artifact", "id": "paper", "version": 1, "title": "Paper", "management": "linked",
    }},
  )
  db.add(legacy)
  db.commit()
  assert client.get("/api/projects/import-sources", headers=auth).json()["artifacts"] == []
  again = client.post("/api/projects/import", headers=auth, json={
    "kind": "artifact", "source_id": "paper", "catalog_app_id": pages.id,
  })
  assert again.status_code == 200, again.text
  assert again.json()["id"] == legacy.id
  legacy.deleted_at = now_naive_utc()
  db.commit()
  recover = client.post("/api/projects/import", headers=auth, json={
    "kind": "artifact", "source_id": "paper", "catalog_app_id": pages.id,
  })
  assert recover.status_code == 409 and "recover it first" in recover.text
  assert db.query(models.Project).count() == 1
