"""What an app may add to Möbius's screens, and which code that runs."""

import pytest

from app import app_consent, app_contributions, models
from app.app_capabilities import (
  block_module_digest, contract_and_digest, diff_contracts, passive_block_module_digest,
)
from app.compiler import app_bundle_digest
from test_app_fixtures import create_local_app


SAVER = {"id": "saver", "title": "Save to Notes"}
SAVE = {"id": "save", "title": "Save to Notes", "in": ["message"], "opens": "saver"}


def _manifest(*components, actions=(), **extra):
  return {"contributes": {"actions": list(actions), "components": list(components)}, **extra}


def test_an_app_that_adds_nothing_keeps_its_accepted_contract():
  before = contract_and_digest({})
  assert "contributes" not in before[0]
  assert contract_and_digest({"contributes": {}}) == before


def test_places_this_mobius_does_not_know_are_left_out():
  found = app_contributions.normalize({
    "contributes": {
      "actions": [{**SAVE, "in": ["message", "calendar"]}],
      "components": [{**SAVER, "in": ["reply", "new-chat", "map-pin"]}],
    },
  })
  assert found["actions"][0]["in"] == ["message"]
  assert found["components"][0]["in"] == ["new-chat", "reply"]


@pytest.mark.parametrize("manifest, says", [
  (_manifest({**SAVER, "height": 5000}), "must be 24 to 640"),
  (_manifest({**SAVER, "title": ""}), "1 to 40 characters"),
  (_manifest(actions=[SAVE]), "one of its components"),
  (_manifest(SAVER, actions=[{**SAVE, "opens": ["saver"]}]), "one of its components"),
  (_manifest(SAVER, SAVER), "twice"),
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
  assert created["contributes"]["actions"] == [SAVE]
  assert f'var _FRAME_PASSIVE_BLOCK_DIGEST = "{digest}"' in client.get(f"/api/apps/{app.id}/frame").text
  assert passive_block_module_digest(app) is None

  app.capability_contract = {k: v for k, v in app.capability_contract.items() if k != "contributes"}
  db.commit()
  assert block_module_digest(app) is None


def test_a_store_app_adds_nothing_until_its_approval(client, auth, db, monkeypatch):
  created = create_local_app(client, auth, name="Store app",
                             manifest_extra=_manifest(SAVER, actions=[SAVE]))
  app = db.get(models.App, created["id"])
  assert [action["id"] for action in app_contributions.active(app)["actions"]] == ["save"]
  monkeypatch.setattr(app_consent, "dormant", lambda app: True)
  assert not any(app_contributions.active(app).values())
  [listed] = [item for item in client.get("/api/apps/", headers=auth).json() if item["id"] == app.id]
  assert listed["contributes"] is None
