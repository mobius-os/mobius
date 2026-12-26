"""What an app may add to Möbius's screens and change in them, which code that
runs, and what a Möbius update makes worth checking."""

import asyncio
from pathlib import Path

import pytest

from app import app_consent, app_contributions, app_page_code, app_part_checks, models
from app.app_capabilities import (
  block_module_digest, contract_and_digest, diff_contracts, passive_block_module_digest,
)
from app.app_page_code import page_version
from app.applied_app_runtime import prune_runtime, runtime_parent
from app.compiler import app_bundle_digest
from app.config import get_settings
from test_app_fixtures import create_local_app


SAVER = {"id": "saver", "title": "Save to Notes"}
SAVE = {"id": "save", "title": "Save to Notes", "in": ["message"], "opens": "saver"}
BOX = {"part": "composer", "file": "ui/box.jsx"}
BOX_JSX = """
import { useState } from 'react'
import { Button } from 'mobius/page'
import { label } from './label.js'
export default function Box({ Original, app, ...props }) {
  const [open] = useState(false)
  return <><Button>{open ? label : 'Read'}</Button><Original {...props} /></>
}
"""


def _manifest(*components, actions=(), **extra):
  return {"contributes": {"actions": list(actions), "components": list(components)}, **extra}


def _part_app(client, auth, name="Part app", source=BOX_JSX, **contributes):
  root = Path(get_settings().data_dir) / "apps" / name.lower().replace(" ", "-")
  (root / "ui").mkdir(parents=True)
  (root / "ui" / "box.jsx").write_text(source)
  (root / "ui" / "label.js").write_text("export const label = 'box-label'\n")
  return create_local_app(client, auth, name=name, source_dir=root, manifest_extra={
    "source_files": ["ui/box.jsx", "ui/label.js"],
    "contributes": {"parts": [BOX], **contributes},
  })


def test_an_app_that_adds_nothing_keeps_its_accepted_contract():
  before = contract_and_digest({})
  assert "contributes" not in before[0]
  assert contract_and_digest({"contributes": {}}) == before


def test_places_and_parts_this_mobius_does_not_know_are_left_out():
  found = app_contributions.normalize({
    "source_files": ["ui/box.jsx"],
    "contributes": {
      "actions": [{**SAVE, "in": ["message", "calendar"]}],
      "components": [{**SAVER, "in": ["reply", "new-chat", "map-pin"]}],
      "parts": [BOX, {**BOX, "part": "wallpaper"}],
    },
  })
  assert found["actions"][0]["in"] == ["message"]
  assert found["components"][0]["in"] == ["new-chat", "reply"]
  assert found["parts"] == [{**BOX, "replaces": False}]


@pytest.mark.parametrize("manifest, says", [
  (_manifest({**SAVER, "height": 5000}), "must be 24 to 640"),
  (_manifest({**SAVER, "title": ""}), "1 to 40 characters"),
  (_manifest(actions=[SAVE]), "one of its components"),
  (_manifest(SAVER, actions=[{**SAVE, "opens": ["saver"]}]), "one of its components"),
  (_manifest(SAVER, SAVER), "twice"),
  ({"contributes": {"parts": [BOX]}}, "must name one of `source_files`"),
  ({"contributes": {"parts": [{**BOX, "replaces": "yes"}]}, "source_files": ["ui/box.jsx"]}, "true or false"),
])
def test_a_mistake_is_named(manifest, says):
  with pytest.raises(app_contributions.ContributionError, match=says):
    app_contributions.normalize(manifest)


def test_what_an_app_adds_is_never_a_question_of_its_own():
  """The owner's first answer to a Store app covers it (``dormant``)."""
  base, _ = contract_and_digest({})
  adds, _ = contract_and_digest(_manifest({**SAVER, "in": ["reply"]}, actions=[SAVE]))
  assert diff_contracts(base, adds)["widens"] is False
  assert app_consent.rows_from_contract(adds) == app_consent.rows_from_contract(base)


def test_reading_a_new_chats_words_is_a_question_of_its_own():
  sky = _manifest({**SAVER, "in": ["new-chat"]})
  draws, _ = contract_and_digest(sky)
  reads, _ = contract_and_digest({**sky, "capabilities": {"chat.draft.read": {"version": 1}}})
  assert diff_contracts(contract_and_digest({})[0], draws)["widens"] is False
  assert diff_contracts(draws, reads)["widens"] is True
  assert app_consent.rows_from_contract(reads) != app_consent.rows_from_contract(draws)


def test_frame_components_run_only_the_applied_bundle_and_nothing_passive(client, auth, db):
  created = create_local_app(client, auth, name="Framed",
                             manifest_extra=_manifest(SAVER, actions=[SAVE]))
  app = db.get(models.App, created["id"])
  digest = app_bundle_digest(app.id, app.compiled_path)
  assert created["contributes"]["frame_digest"] == digest
  assert created["contributes"]["page_version"] is None
  assert created["contributes"]["actions"] == [SAVE]
  assert f'var _FRAME_PASSIVE_BLOCK_DIGEST = "{digest}"' in client.get(f"/api/apps/{app.id}/frame").text
  assert passive_block_module_digest(app) is None

  app.capability_contract = {k: v for k, v in app.capability_contract.items() if k != "contributes"}
  db.commit()
  assert block_module_digest(app) is None


def test_parts_compile_into_one_script_that_shares_the_pages_react(client, auth, db):
  created = _part_app(client, auth)
  assert created["contributes"]["parts"] == [{**BOX, "replaces": False}]
  assert created["contributes"]["page_version"]
  response = client.get(f"/api/apps/{created['id']}/page-code", headers=auth)
  assert response.status_code == 200, response.text
  script = response.text
  assert "box-label" in script and "__mobiusPage" in script
  assert "react.production" not in script and len(script) < 4000
  # It would run as the owner, so an app's own session cannot fetch it.
  app = db.get(models.App, created["id"])
  token = client.post("/api/auth/app-token", headers=auth, json={"app_id": app.id}).json()["token"]
  assert client.get(
    f"/api/apps/{app.id}/page-code", headers={"Authorization": f"Bearer {token}"},
  ).status_code == 403

  # The file is a cache of the applied source, and old ones go with their revision.
  parent = runtime_parent(app.id)
  current = parent / f"{page_version(app)}.js"
  current.unlink()
  assert client.get(f"/api/apps/{app.id}/page-code", headers=auth).text == script
  stale = parent / f"{'0' * 64}.page-1.js"
  stale.write_text("old")
  prune_runtime(app)
  assert current.is_file() and not stale.exists()


def test_a_mistake_in_a_part_fails_apply(client, auth):
  with pytest.raises(AssertionError, match="mobius/nothing"):
    _part_app(client, auth, name="Broken part", source="import x from 'mobius/nothing'\nexport default x\n")


def test_a_store_app_draws_no_part_and_waits_for_its_approval(client, auth, db, monkeypatch):
  created = _part_app(client, auth, name="Store part", components=[SAVER], actions=[SAVE])
  app = db.get(models.App, created["id"])
  app.manifest_url = "https://example.test/store-part/mobius.json"
  db.commit()
  active = app_contributions.active(app)
  assert [action["id"] for action in active["actions"]] == ["save"]
  assert active["parts"] == [] and page_version(app) is None
  assert client.get(f"/api/apps/{app.id}/page-code", headers=auth).status_code == 404
  # Until the owner has answered its permissions, it adds nothing at all.
  monkeypatch.setattr(app_consent, "dormant", lambda app: True)
  assert not any(app_contributions.active(app).values())
  [listed] = [item for item in client.get("/api/apps/", headers=auth).json() if item["id"] == app.id]
  assert listed["contributes"] is None


def test_every_part_has_an_original_whose_props_are_known():
  for part in app_contributions.PARTS:
    source = app_page_code.original(part)
    assert source, part
    assert app_part_checks.props(source.read_text(), part), part
  composer = app_part_checks.props(app_page_code.original("composer").read_text(), "composer")
  assert {"chatId", "input", "onSubmit", "leftButtons"} <= composer


COMPOSER = "function Box({ input, onSend = () => {}, files = { a: [1, 2] } }) {}\nexport default part('composer', Box)\n"


def _at_apply(app, source):
  app_page_code.original_at_apply(app, "composer").write_text(source)


@pytest.mark.parametrize("replaces, before, says", [
  (False, COMPOSER, None),
  # What a wrap does not use may change freely; a prop that is gone may be used.
  (False, COMPOSER.replace("input, ", ""), None),
  (False, COMPOSER.replace("input, ", "input, onSteer, "), "no longer takes: onSteer"),
  (True, COMPOSER.replace("1, 2", "1"), "it replaces that part"),
])
def test_an_update_flags_only_what_a_part_relies_on(
  client, auth, db, monkeypatch, tmp_path, replaces, before, says,
):
  created = _part_app(client, auth, parts=[{**BOX, "replaces": replaces}])
  app = db.get(models.App, created["id"])
  now = tmp_path / "now.jsx"
  now.write_text(COMPOSER)
  monkeypatch.setattr(app_page_code, "original", lambda part: now)
  _at_apply(app, before)
  found = app_part_checks.outdated(app)
  assert bool(found) is bool(says)
  if says:
    assert says in app_part_checks.message([(app, found[0])])


def test_an_agent_is_asked_once_and_applying_again_settles_it(client, auth, db, monkeypatch):
  created = _part_app(client, auth)
  app = db.get(models.App, created["id"])
  assert app_part_checks.outdated(app) == [], "a fresh Apply stands on what is there now"
  _at_apply(app, COMPOSER.replace("input, ", "gone, "))
  started, takes = [], [False, True]

  async def start(**turn):
    started.append(turn)
    return takes.pop(0)

  monkeypatch.setattr("app.chat_start.start_programmatic_chat_turn", start)
  assert asyncio.run(app_part_checks.ask_agent(db)) is None, "could not start"
  chat_id = asyncio.run(app_part_checks.ask_agent(db))
  assert [turn["chat_id"] for turn in started] == [chat_id] * 2, "tried again in the same chat"
  assert db.get(models.Chat, chat_id) and "gone" in started[0]["content"]
  before = app_page_code.original_at_apply(app, "composer").with_suffix(".before.jsx")
  assert str(before) in started[0]["content"]
  assert asyncio.run(app_part_checks.ask_agent(db)) is None

  again = client.post("/api/apps/apply", headers=auth, json={"source_dir": app.source_dir})
  assert again.json()["mode"] == "unchanged"
  db.expire_all()
  assert app_part_checks.outdated(app) == []
  assert "gone" in before.read_text(), "the agent can still compare after its Apply"


def test_neither_a_note_nor_a_check_that_fails_stops_anything(client, auth, db, monkeypatch):
  def full(*_args, **_kwargs):
    raise OSError("disk full")

  monkeypatch.setattr("app.storage_io.atomic_write", full)
  created = _part_app(client, auth)
  app = db.get(models.App, created["id"])
  assert created["contributes"]["page_version"], "the app is live"
  assert app_part_checks.outdated(app) == []

  monkeypatch.setattr(app_part_checks, "ask_agent", full)
  asyncio.run(app_part_checks.check())
