"""The owner's home-screen widgets, kept as spec v1 documents.

A widget is data (``app/widgets/spec-v1.schema.json``): the Möbius phone app
ships one generic renderer and one widget slot, and draws whatever spec it is
handed, so new widgets never need an app update. This store keeps each spec so
the chat preview can show it, the owner can add it to another phone, and an
agent can revise it in place. Each save first runs the shared runtime's test run
(``app/widgets/cli.js check``: validation, every layout, random taps), and a
spec that fails is refused with that report, so a stored spec always renders.

Widget state (a game in progress, a streak) lives on the phone that shows it.
A spec may name a live data source (``app/widget_data.py``); its value is
computed here on request and never stored.

Endpoints (owner only, app tokens refused, except the frame, which holds no data):
  GET    /api/widgets                   the saved widgets, newest first
  GET    /api/widgets/frame.html        the chat preview's sandboxed renderer, runtime inlined
  GET    /api/widgets/{widget_id}       one spec with its revision
  GET    /api/widgets/{widget_id}/data  {data, at}: its source's value now (hosts pass it as ctx.data)
  PUT    /api/widgets/{widget_id}       test-run (with live data, if any) and save a spec (its id must match)
  DELETE /api/widgets/{widget_id}       forget a spec (phones keep the copy they have)
  POST   /api/widgets/{widget_id}/data-key   {key, path}: a new read-only key for a phone showing it
                                        (at most MAX_DATA_KEYS; the least recently used goes)
  DELETE /api/widgets/{widget_id}/data-keys  revoke every key for it (deleting the widget does too)
  GET    /api/widget-sources            the data sources a spec may name, with their parameters
  GET    /api/widget-sources/{name}     {data, at} for ?params, to write and test a spec against
                                        (a separate prefix, so no widget id can shadow it)

And one route with no owner sign-in, for a phone's widget refreshing in the background:
  GET    /api/widget-data/{widget_id}   {data, at}, with header X-Widget-Key: a key minted above.
                                        It reads that one widget's data and nothing else.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request, Response
from slowapi import Limiter
from sqlalchemy.orm import Session

from app import models, widget_data
from app.database import get_db
from app.deps import get_current_owner, reject_cross_site
from app.net_utils import rate_limit_client
from app.timeutil import now_naive_utc

router = APIRouter(prefix="/api/widgets", tags=["widgets"])
sources_router = APIRouter(prefix="/api/widget-sources", tags=["widgets"])
data_router = APIRouter(prefix="/api/widget-data", tags=["widgets"])
_limiter = Limiter(key_func=rate_limit_client)
DATA_KEY_PREFIX = "mwk_"

log = logging.getLogger(__name__)

WIDGETS_DIR = Path(__file__).resolve().parent.parent / "widgets"
RUNTIME_PATH = WIDGETS_DIR / "runtime.js"
FRAME_PATH = WIDGETS_DIR / "preview-frame.html"
RUNTIME_MARKER = "/*MOBIUS_WIDGET_RUNTIME*/"
CLI_PATH = WIDGETS_DIR / "cli.js"
# The CLI bounds each runtime call itself; this bounds the whole test run.
TEST_RUN_SECONDS = 60
SIZE_ORDER = ("small", "medium", "large")
MAX_SPEC_BYTES = 65536
# Data keys kept per widget (one per phone it was added to); a new one drops the least recently used.
MAX_DATA_KEYS = 10


def test_run(spec: dict[str, Any], live: dict[str, Any] | None = None, zone: tzinfo | None = None) -> dict[str, Any]:
  """The CLI's check report for ``spec``; ``ok`` is False when anything failed.

  ``live`` is a data source's ``{data, at}``: the run plays with that data at
  that moment, and also draws the widget without data. ``zone`` is the owner's
  time zone, so the script's ``ctx.today`` is the day the data was made for.
  """
  node = shutil.which("node")
  if node is None:
    raise HTTPException(503, "Widgets can't be checked here: Node.js is missing.")
  args = [node, str(CLI_PATH), "check"]
  if zone is not None:
    at = datetime.fromtimestamp(live["at"] / 1000, timezone.utc) if live else datetime.now(timezone.utc)
    offset = at.astimezone(zone).utcoffset() or timedelta(0)
    args.append(f"--tz={int(offset.total_seconds() // 60)}")
  if live is None:
    return _run_cli(args, spec)
  with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as data_file:
    json.dump(live["data"], data_file)
    data_file.flush()
    return _run_cli(args + [f"--data-file={data_file.name}", f"--now={live['at']}"], spec)


def _run_cli(args: list[str], spec: dict[str, Any]) -> dict[str, Any]:
  try:
    proc = subprocess.run(
      args, input=json.dumps(spec), capture_output=True,
      text=True, timeout=TEST_RUN_SECONDS, cwd=str(WIDGETS_DIR), env={"PATH": "/usr/bin:/bin"},
    )
  except subprocess.TimeoutExpired:
    return {"ok": False, "errors": [{"path": "script", "message": "The test run took too long."}], "sizes": {}}
  try:
    return json.loads(proc.stdout)
  except json.JSONDecodeError:
    log.warning("widget test run produced no report: %s", proc.stderr[-2000:])
    raise HTTPException(500, "The widget test run failed to report.")


def _summary(report: dict[str, Any]) -> dict[str, Any]:
  """The test run without its trees: what a caller needs to fix or trust a spec."""
  sizes = {}
  for size, entry in (report.get("sizes") or {}).items():
    walk = [f"after {json.dumps(f.get('action'))}: " + "; ".join(f"{e['path']}: {e['message']}" for e in f.get("errors", []))
            for f in entry.get("walk", [])]
    sizes[size] = {"taps": entry.get("taps", 0), "errors": entry.get("errors", []),
                   "warnings": entry.get("warnings", []), "walk_failures": walk}
  return {"ok": bool(report.get("ok")), "errors": report.get("errors", []),
          "warnings": report.get("warnings", []), "sizes": sizes}


def _row(row: models.Widget) -> dict[str, Any]:
  spec = row.spec_json or {}
  return {
    "id": row.widget_id,
    "title": row.title,
    "description": spec.get("description", ""),
    "sizes": [s for s in SIZE_ORDER if s in (spec.get("layouts") or {})],
    "revision": row.revision,
    "updated_at": row.updated_at.isoformat() + "Z",
  }


def _find(db: Session, owner: models.Owner, widget_id: str) -> models.Widget | None:
  return db.get(models.Widget, (owner.id, widget_id))


@router.get("")
def list_widgets(owner: models.Owner = Depends(get_current_owner), db: Session = Depends(get_db)):
  rows = (db.query(models.Widget).filter(models.Widget.owner_id == owner.id)
          .order_by(models.Widget.updated_at.desc()).all())
  return {"widgets": [_row(r) for r in rows]}


def preview_frame_document() -> str:
  """The preview frame with the runtime inlined as its first script."""
  runtime = RUNTIME_PATH.read_text(encoding="utf-8")
  if "</script" in runtime.lower():
    raise RuntimeError("runtime.js must not contain '</script': it is inlined into the preview frame")
  return FRAME_PATH.read_text(encoding="utf-8").replace(RUNTIME_MARKER, runtime, 1)


# Platform code with no owner data: the spec arrives by postMessage from the
# chat. Its policy (an opaque sandbox with no network, where the runtime may
# compile widget scripts) is set by the security-headers middleware for this
# exact path; an id can't contain a dot, so no widget shadows it.
@router.get("/frame.html")
def preview_frame():
  return Response(preview_frame_document(), media_type="text/html; charset=utf-8",
                  headers={"Cache-Control": "no-cache"})


@router.get("/{widget_id}")
def get_widget(widget_id: str, owner: models.Owner = Depends(get_current_owner), db: Session = Depends(get_db)):
  row = _find(db, owner, widget_id)
  if row is None:
    raise HTTPException(404, "No widget with that id.")
  return {**_row(row), "spec": row.spec_json}


def _live_data(db: Session, owner: models.Owner, data: dict[str, Any]) -> dict[str, Any]:
  try:
    return widget_data.compute(db, owner, data.get("source", ""), data.get("params"))
  except widget_data.DataSourceError as error:
    raise HTTPException(422, str(error)) from None


@router.get("/{widget_id}/data")
def get_widget_data(widget_id: str, owner: models.Owner = Depends(get_current_owner), db: Session = Depends(get_db)):
  """The saved widget's live data now, for its host to pass in as ctx.data."""
  row = _find(db, owner, widget_id)
  if row is None:
    raise HTTPException(404, "No widget with that id.")
  data = (row.spec_json or {}).get("data")
  if not isinstance(data, dict):
    raise HTTPException(404, "This widget has no live data.")
  return _live_data(db, owner, data)


def _key_hash(key: str) -> str:
  return hashlib.sha256(key.encode("utf-8")).hexdigest()


@router.post("/{widget_id}/data-key", dependencies=[Depends(reject_cross_site)])
def mint_data_key(widget_id: str, owner: models.Owner = Depends(get_current_owner), db: Session = Depends(get_db)):
  """A new key that reads only this widget's live data, for the phone it is being added to."""
  row = _find(db, owner, widget_id)
  if row is None:
    raise HTTPException(404, "No widget with that id.")
  if not isinstance((row.spec_json or {}).get("data"), dict):
    raise HTTPException(404, "This widget has no live data.")
  # Each Add to home screen mints a key; keep the most recently used few.
  keys = (db.query(models.WidgetDataKey)
          .filter(models.WidgetDataKey.owner_id == owner.id, models.WidgetDataKey.widget_id == widget_id)
          .all())
  keys.sort(key=lambda k: k.last_used_at or k.created_at or datetime.min, reverse=True)
  for stale in keys[MAX_DATA_KEYS - 1:]:
    db.delete(stale)
  key = DATA_KEY_PREFIX + secrets.token_urlsafe(32)
  db.add(models.WidgetDataKey(owner_id=owner.id, widget_id=widget_id, key_hash=_key_hash(key),
                              created_at=now_naive_utc()))
  db.commit()
  return {"key": key, "path": f"/api/widget-data/{widget_id}"}


@router.delete("/{widget_id}/data-keys", status_code=204, dependencies=[Depends(reject_cross_site)])
def revoke_data_keys(widget_id: str, owner: models.Owner = Depends(get_current_owner), db: Session = Depends(get_db)):
  _revoke_keys(db, owner, widget_id)
  db.commit()
  return Response(status_code=204)


def _revoke_keys(db: Session, owner: models.Owner, widget_id: str) -> None:
  (db.query(models.WidgetDataKey)
   .filter(models.WidgetDataKey.owner_id == owner.id, models.WidgetDataKey.widget_id == widget_id)
   .delete(synchronize_session=False))


@router.put("/{widget_id}", dependencies=[Depends(reject_cross_site)])
def save_widget(
  widget_id: str,
  spec: dict[str, Any] = Body(...),
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  if spec.get("id") != widget_id:
    raise HTTPException(422, "The spec's id must match the address.")
  if len(json.dumps(spec, ensure_ascii=False).encode("utf-8")) > MAX_SPEC_BYTES:
    raise HTTPException(413, f"A widget spec is at most {MAX_SPEC_BYTES} bytes.")
  # Check the source before the test run, so a wrong name or parameter reads plainly.
  live = _live_data(db, owner, spec["data"]) if isinstance(spec.get("data"), dict) else None
  report = _summary(test_run(spec, live, widget_data.owner_zone(owner)))
  if not report["ok"]:
    raise HTTPException(422, {"message": "The widget did not pass its test run.", "report": report})
  now = now_naive_utc()
  row = _find(db, owner, widget_id)
  if row is None:
    row = models.Widget(owner_id=owner.id, widget_id=widget_id, revision=1, created_at=now)
    db.add(row)
  else:
    row.revision = (row.revision or 0) + 1
  row.title = spec["title"]
  row.spec_json = spec
  row.updated_at = now
  db.commit()
  return {**_row(row), "report": report}


@router.delete("/{widget_id}", status_code=204, dependencies=[Depends(reject_cross_site)])
def delete_widget(widget_id: str, owner: models.Owner = Depends(get_current_owner), db: Session = Depends(get_db)):
  row = _find(db, owner, widget_id)
  if row is None:
    raise HTTPException(404, "No widget with that id.")
  db.delete(row)
  _revoke_keys(db, owner, widget_id)
  db.commit()
  return Response(status_code=204)


@sources_router.get("")
def list_sources(_: models.Owner = Depends(get_current_owner)):
  return {"sources": [source.describe() for source in widget_data.SOURCES.values()]}


@sources_router.get("/{name}")
def preview_source(name: str, request: Request, owner: models.Owner = Depends(get_current_owner),
                   db: Session = Depends(get_db)):
  """A source's value for the given query parameters, as a widget naming it would receive."""
  return _live_data(db, owner, {"source": name, "params": dict(request.query_params)})


@data_router.get("/{widget_id}")
@_limiter.limit("60/minute")
def read_widget_data(request: Request, widget_id: str, x_widget_key: str = Header(default=""),
                     db: Session = Depends(get_db)):
  """One widget's live data for a phone holding its key; the key opens nothing else."""
  key = None
  if x_widget_key.startswith(DATA_KEY_PREFIX):
    key = db.query(models.WidgetDataKey).filter(models.WidgetDataKey.key_hash == _key_hash(x_widget_key)).first()
  # The lookup was by the key's hash, so a plain comparison leaks nothing.
  if key is None or key.widget_id != widget_id:
    raise HTTPException(401, "This widget key isn't valid.")
  owner = db.get(models.Owner, key.owner_id)
  row = _find(db, owner, widget_id) if owner is not None else None
  data = (row.spec_json or {}).get("data") if row is not None else None
  if not isinstance(data, dict):
    raise HTTPException(404, "This widget has no live data.")
  key.last_used_at = now_naive_utc()
  db.commit()
  return _live_data(db, owner, data)
