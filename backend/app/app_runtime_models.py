"""Models an app adds to its accepted model provider while it is installed.

An app's ``model_provider`` declaration is reviewed once: its name, endpoint,
protocol, vault key and default model are what the owner accepted, and only an
update or Apply changes them. A declaration that also says
``"runtime_models": true`` lets the app list further models *of that same
provider* without an update: a fine-tune that just finished, or a model the
owner typed into the app. Those rows are platform-owned state on the app row
(``App.runtime_models``), not app source, and only the app's own credentials
or the owner's session change them (``routes/auth.py``).

Added rows follow the manifest's row rules exactly
(``manifest_contract.validate_model_rows``) and never replace or shadow a
declared model. The provider registry (``providers._apply_app_model_declarations``)
serves them after the declared ones, so the picker, chats, helpers and
background agents see one catalogue. A removed model behaves like one an update
dropped: chats that chose it keep the choice and are asked to pick a current
model before their next turn.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app import app_consent, models
from app.config import get_settings
from app.manifest_contract import ManifestContractError, validate_model_rows

log = logging.getLogger(__name__)

# Per provider. The picker shows every row, and the registry re-checks them on
# each refresh (about once a second), so the set stays small.
RUNTIME_MODELS_MAX = 64


class RuntimeModelsRefused(Exception):
  """A change the platform will not store; ``status`` is its HTTP meaning."""

  def __init__(self, status: int, message: str):
    super().__init__(message)
    self.status = status
    self.message = message


def opted_in(declaration: Any) -> bool:
  return isinstance(declaration, dict) and declaration.get("runtime_models") is True


def servable_rows(declaration: dict, stored: Any) -> list[dict]:
  """The stored rows this accepted declaration serves now.

  Re-checked on every registry load rather than trusted from the write: an
  update can drop the opt-in or change the protocol (and with it the allowed
  efforts) after rows were saved. A row that no longer passes is skipped
  alone, never its provider.
  """
  if not opted_in(declaration) or not isinstance(stored, list):
    return []
  taken = {row["id"] for row in declaration["models"]}
  served: list[dict] = []
  for row in stored[:RUNTIME_MODELS_MAX]:
    try:
      validate_model_rows(
        [row], protocol=declaration.get("protocol", "responses"),
        subject="Added model", reserved=frozenset(taken),
      )
    except ManifestContractError as exc:
      log.warning("skipping a stored added model: %s", exc)
      continue
    taken.add(row["id"])
    served.append(row)
  return served


def read_runtime_models(db: Session, app_id: int) -> list[dict]:
  """The app's served added rows; refuses an app with no opted-in provider."""
  app = db.get(models.App, app_id)
  return servable_rows(_opted_in_declaration(app), app.runtime_models)


def change_runtime_models(
  db: Session, app_id: int, change: Callable[[list[dict]], list[Any]],
) -> list[dict]:
  """Replace the app's added rows with ``change(current rows)``, atomically.

  The read, check and write share SQLite's write lock
  (``app_consent.locked_app``), so two writers (the app's service and its
  frame, say) apply one after the other instead of losing one's change.
  Refuses (``RuntimeModelsRefused``) without writing when the result breaks a
  row rule, exceeds the bound, or reuses an id another provider declares.
  The registry is refreshed before returning, so the next model list has it.
  """
  from app import providers

  app = app_consent.locked_app(db, app_id)
  try:
    declaration = _opted_in_declaration(app)
    rows = change(servable_rows(declaration, app.runtime_models))
    if not isinstance(rows, list) or len(rows) > RUNTIME_MODELS_MAX:
      raise RuntimeModelsRefused(422, f"An app can add at most {RUNTIME_MODELS_MAX} models.")
    try:
      ids = validate_model_rows(
        rows, protocol=declaration.get("protocol", "responses"), subject="Added models",
        reserved=frozenset(row["id"] for row in declaration["models"]),
      )
    except ManifestContractError as exc:
      raise RuntimeModelsRefused(422, str(exc)) from exc
    # The registry's collision rule, checked before storing so the app hears
    # it now; the registry also skips any row that collides later.
    providers.sync_app_model_providers(get_settings().data_dir)
    own = f"app-{app_id}"
    taken = providers._declared_model_ids(pid for pid in providers.PROVIDERS if pid != own)
    if clash := sorted(ids & taken):
      raise RuntimeModelsRefused(409, f"Another model provider already offers {', '.join(clash)}.")
    rows = [dict(row) for row in rows]
    # Not an app change: keep ``updated_at``, which versions the app's bundle
    # and would otherwise reload its open frames.
    db.execute(
      update(models.App).where(models.App.id == app_id)
      .values(runtime_models=rows or None, updated_at=models.App.updated_at)
    )
    db.commit()
  except BaseException:
    db.rollback()
    raise
  providers.sync_app_model_providers(get_settings().data_dir, force=True)
  return rows


def _opted_in_declaration(app: models.App | None) -> dict:
  declaration = (
    app.capability_contract.get("model_provider")
    if app is not None and app.deleted_at is None and isinstance(app.capability_contract, dict)
    else None
  )
  if not isinstance(declaration, dict) or app_consent.dormant(app):
    raise RuntimeModelsRefused(404, "This app model connection is not installed.")
  if not opted_in(declaration):
    raise RuntimeModelsRefused(
      409, "This app's model_provider does not declare `runtime_models: true`.",
    )
  return declaration
