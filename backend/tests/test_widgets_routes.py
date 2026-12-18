"""The owner's widget store: a spec is saved only after its test run passes."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

WIDGETS = Path(__file__).resolve().parents[1] / "app" / "widgets"
EXAMPLES = WIDGETS / "examples"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node runs the widget test run")


@pytest.fixture(autouse=True)
def _fresh_data_key_limit():
  """Each test starts with an unused per-minute budget on the data-key route."""
  from app.routes.widgets import _limiter
  _limiter.reset()
  yield
  _limiter.reset()


def _example(name):
  return json.loads((EXAMPLES / f"{name}.json").read_text())


def test_save_list_read_and_revise_a_widget(client, auth):
  spec = _example("tic-tac-toe")
  r = client.put("/api/widgets/tic-tac-toe", headers=auth, json=spec)
  assert r.status_code == 200, r.text
  body = r.json()
  assert body["revision"] == 1 and body["sizes"] == ["small", "large"]
  assert body["report"]["ok"] and body["report"]["sizes"]["small"]["taps"] == 9

  spec["title"] = "Noughts and crosses"
  assert client.put("/api/widgets/tic-tac-toe", headers=auth, json=spec).json()["revision"] == 2

  listed = client.get("/api/widgets", headers=auth).json()["widgets"]
  assert [(w["id"], w["title"], w["revision"]) for w in listed] == [("tic-tac-toe", "Noughts and crosses", 2)]
  got = client.get("/api/widgets/tic-tac-toe", headers=auth).json()
  assert got["spec"] == spec


def test_a_spec_that_fails_its_test_run_is_refused_with_the_report(client, auth):
  spec = _example("habit-streak")
  spec["script"] = spec["script"].replace("function reduce(state, action, ctx) {",
                                          "function reduce(state, action, ctx) {\n  state.nope.boom = 1")
  r = client.put("/api/widgets/habit-streak", headers=auth, json=spec)
  assert r.status_code == 422
  report = r.json()["detail"]["report"]
  assert not report["ok"]
  assert any("script.reduce" in failure for size in report["sizes"].values() for failure in size["walk_failures"])
  assert client.get("/api/widgets/habit-streak", headers=auth).status_code == 404


def test_the_address_must_match_the_spec_id(client, auth):
  r = client.put("/api/widgets/other", headers=auth, json=_example("minesweeper"))
  assert r.status_code == 422


def test_delete_forgets_a_widget(client, auth):
  client.put("/api/widgets/new-year-countdown", headers=auth, json=_example("new-year-countdown"))
  assert client.delete("/api/widgets/new-year-countdown", headers=auth).status_code == 204
  assert client.get("/api/widgets/new-year-countdown", headers=auth).status_code == 404
  assert client.delete("/api/widgets/new-year-countdown", headers=auth).status_code == 404


def test_the_preview_frame_is_an_opaque_sandbox_with_no_network(client):
  # An iframe src carries no owner token, and the frame holds no owner data.
  r = client.get("/api/widgets/frame.html")
  assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
  runtime = (WIDGETS / "runtime.js").read_text(encoding="utf-8")
  assert runtime in r.text and "/*MOBIUS_WIDGET_RUNTIME*/" not in r.text
  policy = r.headers["content-security-policy"]
  directives = {d.split()[0]: d.split()[1:] for d in policy.split("; ")}
  # No allow-same-origin: the frame never runs as the owner's origin, so the
  # eval its runtime needs stays inside this document.
  assert directives["sandbox"] == ["allow-scripts"]
  assert directives["default-src"] == ["'none'"]
  assert "'unsafe-eval'" in directives["script-src"]
  assert directives["worker-src"] == ["blob:"]
  assert directives["frame-ancestors"] == ["'self'"]
  assert not any(s.startswith(("http", "'self'")) for d, v in directives.items() if d != "frame-ancestors" for s in v)
  # The shell's own policy is untouched: it still forbids eval.
  assert "'unsafe-eval'" not in client.get("/").headers.get("content-security-policy", "")


def test_apps_and_strangers_cannot_reach_widgets(client, auth, db):
  from app import models
  from app.auth import create_app_token

  app = models.App(
    slug="widgets-probe", source_dir="/tmp/mobius-tests/widgets-probe", name="Probe",
    description="", jsx_source="export default function App(){}", compiled_path="/tmp/app.js",
  )
  db.add(app)
  db.commit()
  db.refresh(app)
  owner = db.query(models.Owner).first()
  app_auth = {"Authorization": "Bearer " + create_app_token(app.id, owner.username, owner.token_epoch, app.token_nonce)}
  assert client.get("/api/widgets", headers=app_auth).status_code in (401, 403)
  assert client.put("/api/widgets/minesweeper", headers=app_auth, json=_example("minesweeper")).status_code in (401, 403)
  assert client.get("/api/widgets").status_code == 401


def _usage_widget():
  return {
    "spec": "mobius-widget/1", "id": "usage", "title": "Usage", "refresh": "hourly",
    "data": {"source": "agent-usage", "params": {"days": 3, "provider": "claude"}},
    "layouts": {"small": {"type": "text", "text": "{{label}}"}},
    "script": "function view(s, ctx) { var d = ctx.data;"
              " return { label: d ? d.totals.turns + ' turns ' + d.totals.costUsd : 'waiting' } }",
  }


def _run(db, run_id, provider, started, cost, tokens):
  from app import models
  chat = db.query(models.Chat).first()
  if chat is None:
    chat = models.Chat(id="usage-chat", title="Usage")
    db.add(chat)
    db.flush()
  db.add(models.ChatRun(id=run_id, chat_id=chat.id, provider=provider, status="completed",
                        started_at=started, cost_usd=cost, total_tokens=tokens, output_tokens=tokens // 10))
  db.commit()


def test_agent_usage_counts_turns_tokens_and_cost_per_day_in_the_owners_zone(client, auth, db):
  from datetime import timedelta
  from app.timeutil import now_naive_utc
  from app import models
  owner = db.query(models.Owner).first()
  owner.timezone = "Asia/Tokyo"
  db.commit()
  now = now_naive_utc()
  _run(db, "r1", "claude", now - timedelta(seconds=1), 1.25, 1000)
  _run(db, "r2", "claude", now - timedelta(days=1), 2.0, 500)
  _run(db, "r3", "codex", now - timedelta(seconds=1), 9.0, 7000)
  _run(db, "r4", "claude", now - timedelta(days=10), 50.0, 1)  # outside the window

  r = client.get("/api/widget-sources/agent-usage?days=3&provider=claude", headers=auth)
  assert r.status_code == 200, r.text
  body = r.json()
  data = body["data"]
  assert isinstance(body["at"], int) and data["timezone"] == "Asia/Tokyo"
  assert [d["turns"] for d in data["days"]] == [0, 1, 1]
  assert data["days"][-1] == {**data["days"][-1], "tokens": 1000, "outputTokens": 100, "costUsd": 1.25}
  assert data["totals"]["turns"] == 2 and data["totals"]["costUsd"] == 3.25
  everyone = client.get("/api/widget-sources/agent-usage?days=3", headers=auth).json()["data"]
  assert everyone["totals"]["turns"] == 3

  assert client.get("/api/widget-sources/agent-usage?days=99", headers=auth).status_code == 422
  for days in ("inf", "1e400", "nan", "2.5"):
    assert client.get(f"/api/widget-sources/agent-usage?days={days}", headers=auth).status_code == 422, days
  assert client.get("/api/widget-sources/agent-usage?colour=red", headers=auth).status_code == 422
  assert client.get("/api/widget-sources/nope", headers=auth).status_code == 422
  names = [s["name"] for s in client.get("/api/widget-sources", headers=auth).json()["sources"]]
  assert "agent-usage" in names


def test_a_live_widget_is_test_run_with_its_data_and_serves_it(client, auth, db):
  from app.timeutil import now_naive_utc
  _run(db, "r1", "claude", now_naive_utc(), 1.5, 10)
  r = client.put("/api/widgets/usage", headers=auth, json=_usage_widget())
  assert r.status_code == 200, r.text
  assert r.json()["report"]["ok"]
  data = client.get("/api/widgets/usage/data", headers=auth)
  assert data.status_code == 200 and data.json()["data"]["totals"]["turns"] == 1

  # A widget without data has none to serve; a wrong source is refused at save.
  client.put("/api/widgets/minesweeper", headers=auth, json=_example("minesweeper"))
  assert client.get("/api/widgets/minesweeper/data", headers=auth).status_code == 404
  bad = _usage_widget()
  bad["data"]["source"] = "weather"
  r = client.put("/api/widgets/usage", headers=auth, json=bad)
  assert r.status_code == 422 and "no widget data source" in r.text
  # Malformed data reads plainly too: it is checked before the spec's test run.
  for data in ({"source": ["agent-usage"]}, {"source": "agent-usage", "params": [{}]}):
    r = client.put("/api/widgets/usage", headers=auth, json={**_usage_widget(), "data": data})
    assert r.status_code == 422, (data, r.text)


def test_a_live_view_that_breaks_with_the_real_data_is_refused(client, auth, db):
  from app.timeutil import now_naive_utc
  _run(db, "r1", "claude", now_naive_utc(), 1.5, 10)
  spec = _usage_widget()
  spec["script"] = "function view(s, ctx) { if (ctx.data) throw new Error('boom'); return { label: 'x' } }"
  r = client.put("/api/widgets/usage", headers=auth, json=spec)
  assert r.status_code == 422 and "boom" in r.text


def test_apps_cannot_read_widget_data(client, auth, db):
  from app import models
  from app.auth import create_app_token

  app = models.App(
    slug="widgets-data-probe", source_dir="/tmp/mobius-tests/widgets-data-probe", name="Probe",
    description="", jsx_source="export default function App(){}", compiled_path="/tmp/app.js",
  )
  db.add(app)
  db.commit()
  db.refresh(app)
  owner = db.query(models.Owner).first()
  app_auth = {"Authorization": "Bearer " + create_app_token(app.id, owner.username, owner.token_epoch, app.token_nonce)}
  assert client.get("/api/widget-sources/agent-usage", headers=app_auth).status_code in (401, 403)
  assert client.get("/api/widget-sources").status_code == 401
  assert client.get("/api/widgets/usage/data", headers=app_auth).status_code in (401, 403)


def test_a_data_key_reads_only_its_widgets_data_until_revoked(client, auth, db):
  from app import models
  from app.timeutil import now_naive_utc
  _run(db, "r1", "claude", now_naive_utc(), 1.5, 10)
  client.put("/api/widgets/usage", headers=auth, json=_usage_widget())
  r = client.post("/api/widgets/usage/data-key", headers=auth)
  assert r.status_code == 200, r.text
  key, path = r.json()["key"], r.json()["path"]
  assert key.startswith("mwk_") and path == "/api/widget-data/usage"
  # Only its hash is kept.
  assert db.query(models.WidgetDataKey).filter(models.WidgetDataKey.key_hash == key).count() == 0

  read = client.get(path, headers={"X-Widget-Key": key})
  assert read.status_code == 200 and read.json()["data"]["totals"]["turns"] == 1
  assert db.query(models.WidgetDataKey).one().last_used_at is not None
  # It is no owner sign-in, and opens no other widget or route.
  assert client.get(path).status_code == 401
  assert client.get(path, headers={"X-Widget-Key": key + "x"}).status_code == 401
  assert client.get("/api/widgets", headers={"Authorization": f"Bearer {key}"}).status_code == 401
  client.put("/api/widgets/usage2", headers=auth, json={**_usage_widget(), "id": "usage2"})
  assert client.get("/api/widget-data/usage2", headers={"X-Widget-Key": key}).status_code == 401
  # A widget without data gets no key.
  client.put("/api/widgets/minesweeper", headers=auth, json=_example("minesweeper"))
  assert client.post("/api/widgets/minesweeper/data-key", headers=auth).status_code == 404

  assert client.delete("/api/widgets/usage/data-keys", headers=auth).status_code == 204
  assert client.get(path, headers={"X-Widget-Key": key}).status_code == 401
  # Deleting the widget revokes keys minted since.
  again = client.post("/api/widgets/usage/data-key", headers=auth).json()["key"]
  client.delete("/api/widgets/usage", headers=auth)
  assert client.get(path, headers={"X-Widget-Key": again}).status_code == 401
  assert db.query(models.WidgetDataKey).count() == 0


def test_only_the_owner_mints_data_keys(client, auth, db):
  from app import models
  from app.auth import create_app_token
  client.put("/api/widgets/usage", headers=auth, json=_usage_widget())
  app = models.App(
    slug="widgets-key-probe", source_dir="/tmp/mobius-tests/widgets-key-probe", name="Probe",
    description="", jsx_source="export default function App(){}", compiled_path="/tmp/app.js",
  )
  db.add(app)
  db.commit()
  db.refresh(app)
  owner = db.query(models.Owner).first()
  app_auth = {"Authorization": "Bearer " + create_app_token(app.id, owner.username, owner.token_epoch, app.token_nonce)}
  assert client.post("/api/widgets/usage/data-key", headers=app_auth).status_code in (401, 403)
  assert client.post("/api/widgets/usage/data-key").status_code == 401


def test_each_widget_keeps_its_most_recently_used_data_keys(client, auth, db):
  from app import models
  from app.routes.widgets import MAX_DATA_KEYS
  client.put("/api/widgets/usage", headers=auth, json=_usage_widget())
  read = lambda key: client.get("/api/widget-data/usage", headers={"X-Widget-Key": key}).status_code
  keys = [client.post("/api/widgets/usage/data-key", headers=auth).json()["key"] for _ in range(MAX_DATA_KEYS)]
  assert read(keys[0]) == 200  # the first phone refreshes
  client.post("/api/widgets/usage/data-key", headers=auth)
  assert db.query(models.WidgetDataKey).count() == MAX_DATA_KEYS
  # The key a phone keeps using survives; the oldest idle one went instead.
  assert read(keys[0]) == 200 and read(keys[1]) == 401 and read(keys[2]) == 200


def test_a_data_key_is_rate_limited(client, auth, db):
  client.put("/api/widgets/usage", headers=auth, json=_usage_widget())
  key = client.post("/api/widgets/usage/data-key", headers=auth).json()["key"]
  codes = [client.get("/api/widget-data/usage", headers={"X-Widget-Key": key}).status_code for _ in range(61)]
  assert codes[:60] == [200] * 60 and codes[60] == 429

