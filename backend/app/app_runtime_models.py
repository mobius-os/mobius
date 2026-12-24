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
from typing import TYPE_CHECKING, Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app import app_consent, models
from app.config import get_settings
from app.manifest_contract import (
  ManifestContractError, canonical_model_row, validate_model_rows,
)

if TYPE_CHECKING:
  from app.deps import Principal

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
  """The app's stored added rows; refuses an app with no opted-in provider.

  The rows as the app wrote them, including any its provider does not serve
  now: one the current declaration no longer allows (``servable_rows``) or
  whose id another provider has since claimed (the registry skips it).
  """
  app = db.get(models.App, app_id)
  _opted_in_declaration(app)
  return _stored_rows(app.runtime_models)


def change_runtime_models(
  db: Session, app_id: int, change: Callable[[list[dict]], list[Any]], caller: Principal,
) -> list[dict]:
  """Replace the app's stored added rows with ``change(stored rows)``, atomically.

  The read, check and write share SQLite's write lock
  (``app_consent.locked_app``), so two writers (the app's service and its
  frame, or two apps) apply one after the other instead of losing one's
  change or both claiming one id. ``change`` edits what is stored, not what
  is served: a stored row carried over unchanged stays even while the
  declaration does not serve it. Each new or changed row must pass the row
  rules, and an id the app did not hold before must not be one another
  provider owns now. Otherwise this refuses (``RuntimeModelsRefused``)
  without writing. The registry is refreshed before returning, so the next
  model list has the change.
  """
  from app import providers

  app = app_consent.locked_app(db, app_id)
  try:
    declaration = _opted_in_declaration(app)
    _require_admitted_app_caller(app, caller)
    stored = _stored_rows(app.runtime_models)
    rows = change(list(stored))
    if not isinstance(rows, list) or len(rows) > RUNTIME_MODELS_MAX:
      raise RuntimeModelsRefused(422, f"An app can add at most {RUNTIME_MODELS_MAX} models.")
    kept_ids = [row["id"] for row in rows if row in stored]
    fresh = [row for row in rows if row not in stored]
    if len(set(kept_ids)) != len(kept_ids):
      raise RuntimeModelsRefused(422, "Added models ids must be unique, bounded wire IDs.")
    try:
      fresh_ids = validate_model_rows(
        fresh, protocol=declaration.get("protocol", "responses"), subject="Added models",
        reserved=frozenset(row["id"] for row in declaration["models"]) | frozenset(kept_ids),
      )
    except ManifestContractError as exc:
      raise RuntimeModelsRefused(422, str(exc)) from exc
    claimed = fresh_ids - {row["id"] for row in stored}
    if claimed and (clash := sorted(claimed & _ids_owned_elsewhere(db, app_id))):
      raise RuntimeModelsRefused(409, f"Another model provider already holds {', '.join(clash)}.")
    rows = [row if row in stored else canonical_model_row(row) for row in rows]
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


def _stored_rows(value: Any) -> list[dict]:
  return value if isinstance(value, list) else []


def _require_admitted_app_caller(app: models.App, caller: Principal) -> None:
  """An app credential writes only for the installation and acceptance it was
  admitted under, re-read on the locked row: a reinstall, a reset (new token
  nonce) or a new acceptance between admission and the write refuses it."""
  if caller.app_id is None:
    return
  if ((caller.app_instance_id is not None and caller.app_instance_id != app.token_nonce)
      or (caller.app_install_id is not None and caller.app_install_id != app.install_id)
      or not app_consent.session_valid(app, caller.app_consent)):
    raise RuntimeModelsRefused(401, "App token no longer valid.")


def _ids_owned_elsewhere(db: Session, app_id: int) -> set[str]:
  """Model ids another provider owns now, read inside the write's transaction.

  Built-in and Möbius ids come from the registry. Every other app's declared
  and stored added ids are read from its row here, not from the throttled
  registry, so of two apps adding one id the second is refused. An owner's
  chosen list counts only when the registry would serve it: a list set aside
  for one colliding id holds none of its others.
  """
  from app import providers

  owned = providers._declared_model_ids(("claude", "codex", "mobius", "gemini"))
  declarations = providers._with_chosen_models(providers._usable_app_model_declarations(db))
  admitted, _claimed = providers._admit_app_models(declarations)
  for entry in declarations:
    if entry.app_id != app_id:
      owned.update(row["id"] for row in entry.declaration["models"])
  for entry, chosen in admitted:
    if entry.app_id != app_id and chosen:
      owned.update(row["id"] for row in chosen["models"])
  for holder, ids in reserved_ids(db).items():
    if holder != app_id:
      owned |= ids
  return owned


def reserved_ids(db: Session) -> dict[int, set[str]]:
  """The model ids each app holds through its stored added rows.

  Unlike declarations, added ids remain reserved while hidden, even during a
  reversible uninstall. Restoring an app must not evict a model another app
  successfully registered in the meantime.
  """
  retained = db.query(models.App.id, models.App.runtime_models).filter(
    models.App.runtime_models.is_not(None),
  )
  return {
    app_id: {
      row["id"] for row in _stored_rows(stored)
      if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    for app_id, stored in retained
  }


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
