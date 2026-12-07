"""Candidate-owned, offline startup smoke: ``python -m app.startup_selftest``.

Updaters may invoke this stable entry point across versions; internal calls
belong to this tree and can change together. ``main`` imports the server itself
(without running lifespan), so the module is self-contained, then exercises
local provider registry and settings resolution using configured DATA_DIR /
DATABASE_URL. ``sync_app_model_providers`` swallows its own database read
errors, so this is offline configuration resolution, not a database check,
except one read-only question: whether the database can take this release
yet (``require_converted_transcripts``), so an update that boot would refuse
is refused while the running release can still finish what it needs.
This is not full startup or chat validation: no credentials, authentication,
model discovery, SDK turns or network calls. Absent credentials or an
unselected model are normal, not update failures.

``restart_util.run_candidate_startup_check`` documents which gates run this
module. A tree without it gets import-only validation, so deleting it silently
downgrades those gates; that is accepted.
"""


# Leads the failure text when the database, not the source, is why this tree
# cannot start yet. The updater that runs this check frames every failure as a
# source to repair, and it is the running release's code (restart_util is
# image-owned, so this release cannot reword it), so the text says so itself.
DATABASE_NOT_READY = "the source needs no repair, but the database cannot take this release yet"


def require_database_can_take_this_release() -> None:
  """Refuse a database that boot would refuse; read-only.

  Release 2 of transcript storage drops ``chats.messages`` and refuses to
  start while a chat still lives only there. Checking that here makes a
  planned update fail its startup check, with the reason, while the running
  release keeps converting. A busy or unreadable database says nothing: the
  boot check and the migration repeat this one and own the verdict.
  """
  from sqlalchemy.exc import OperationalError

  from app.database import engine
  from app.schema_migrations import require_converted_transcripts

  try:
    with engine.connect() as conn:
      require_converted_transcripts(conn)
  except OperationalError:
    return


def main() -> None:
  import app.main  # noqa: F401
  from app.config import get_settings
  from app import providers

  from app.schema_migrations import TranscriptConversionIncomplete

  try:
    require_database_can_take_this_release()
  except TranscriptConversionIncomplete as exc:
    raise SystemExit(f"{DATABASE_NOT_READY}: {exc}") from None
  data_dir = get_settings().data_dir
  providers.sync_app_model_providers(data_dir)
  for provider_id in tuple(providers.PROVIDERS):
    providers.get_provider(provider_id, data_dir=data_dir)
    providers.effective_agent_settings(data_dir, provider=provider_id)
  providers.background_agent_settings(data_dir)


if __name__ == "__main__":
  main()
