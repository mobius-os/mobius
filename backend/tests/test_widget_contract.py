"""The widget spec v1 contract: schema, shared runtime and test-run CLI.

Phones copy spec-v1.schema.json and runtime.js, so these tests pin the
behaviour every renderer relies on: the examples are valid, the schema and the
runtime agree on what a spec is, limits hold after expansion, and a step is
reproducible and time-boxed.
"""

import copy
import json
import shutil
import subprocess
from pathlib import Path

import jsonschema
import pytest

WIDGETS = Path(__file__).resolve().parents[1] / "app" / "widgets"
SCHEMA = json.loads((WIDGETS / "spec-v1.schema.json").read_text())
EXAMPLES = sorted((WIDGETS / "examples").glob("*.json"))
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required to run the widget runtime")


def cli(mode, payload, *flags):
  proc = subprocess.run(
    [NODE, str(WIDGETS / "cli.js"), mode, *flags], input=json.dumps(payload),
    capture_output=True, text=True, timeout=60,
  )
  return proc.returncode, (proc.stdout if "--text" in flags else json.loads(proc.stdout))


def runtime(fn, *args):
  script = (
    "const rt = require(process.argv[1]);"
    "const args = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
    f"process.stdout.write(JSON.stringify(rt.{fn}(...args)));"
  )
  proc = subprocess.run([NODE, "-e", script, str(WIDGETS / "runtime.js")], input=json.dumps(list(args)),
                        capture_output=True, text=True, timeout=30, check=True)
  return json.loads(proc.stdout)


def minimal(layout=None, script=None, **extra):
  spec = {"spec": "mobius-widget/1", "id": "probe", "title": "Probe",
          "layouts": {"medium": layout or {"type": "text", "text": "hi"}}, **extra}
  if script is not None:
    spec["script"] = script
  return spec


def schema_errors(spec):
  return list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(spec))


def test_schema_is_a_valid_draft_2020_12_schema():
  jsonschema.Draft202012Validator.check_schema(SCHEMA)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_examples_match_the_schema_and_pass_the_test_run(path):
  spec = json.loads(path.read_text())
  assert schema_errors(spec) == []
  code, report = cli("check", spec)
  assert code == 0, report
  assert report["ok"] and report["sizes"]


BAD_SPECS = {
  "wrong version": lambda s: s.update(spec="mobius-widget/2"),
  "bad id": lambda s: s.update(id="Has Spaces"),
  "unknown top-level field": lambda s: s.update(extra=1),
  "unknown size": lambda s: s["layouts"].update(huge={"type": "spacer"}),
  "unknown node type": lambda s: s["layouts"].update(medium={"type": "image"}),
  "field of another node type": lambda s: s["layouts"].update(medium={"type": "text", "text": "x", "label": "y"}),
  "eleven children": lambda s: s["layouts"].update(medium={"type": "row", "children": [{"type": "spacer"}] * 11}),
  "button without action": lambda s: s["layouts"].update(medium={"type": "button", "label": "Go"}),
  "unknown colour": lambda s: s["layouts"].update(medium={"type": "text", "text": "x", "color": "pink"}),
  "expression in binding": lambda s: s["layouts"].update(medium={"type": "grid", "cells": "{{a + b}}", "cell": {"type": "spacer"}}),
  "open outside the workspace": lambda s: s.update(open="https://example.com"),
  "open to another host": lambda s: s.update(open="//example.com/x"),
  "open with a backslash": lambda s: s.update(open="/\\example.com"),
  "both children and each": lambda s: s["layouts"].update(medium={
    "type": "column", "children": [], "each": "{{xs}}", "template": {"type": "spacer"}}),
  "data that never refreshes": lambda s: s.update(data={"source": "agent-usage"}),
  "data without a source": lambda s: s.update(data={"params": {}}, refresh="hourly"),
  "data with a nested parameter": lambda s: s.update(data={"source": "agent-usage", "params": {"a": {"b": 1}}},
                                                     refresh="hourly"),
}


@pytest.mark.parametrize("name", BAD_SPECS)
def test_schema_and_runtime_reject_the_same_specs(name):
  spec = minimal()
  BAD_SPECS[name](spec)
  assert schema_errors(spec), f"schema accepted: {name}"
  assert runtime("check", spec)["ok"] is False, f"runtime accepted: {name}"


def test_bindings_resolve_whole_values_and_interpolate_text():
  layout = {"type": "column", "children": [
    {"type": "text", "text": "{{n}} of {{total}} {{missing}}!"},
    {"type": "progress", "value": "{{share}}"},
    {"type": "text", "if": "{{hidden}}", "text": "never"},
    {"type": "row", "each": "{{items}}", "template": {
      "type": "button", "label": "{{item.name}}", "color": "{{item.tone}}",
      "action": {"name": "pick", "args": {"at": "{{index}}", "name": "{{item.name}}", "note": "#{{index}}"}}}},
  ]}
  script = ("function view() { return { n: 3, total: 4, share: 0.75, hidden: 0,"
            " items: [{name: 'a', tone: 'danger'}, {name: 'b', tone: 'nonsense'}] } }")
  out = runtime("step", minimal(layout, script), None, None, {"size": "medium"})
  assert out["ok"], out
  text, progress, row = out["tree"]["children"]
  assert text["text"] == "3 of 4 !"
  assert progress["value"] == 0.75
  assert [b["action"] for b in row["children"]] == [
    {"name": "pick", "args": {"at": 0, "name": "a", "note": "#0"}},
    {"name": "pick", "args": {"at": 1, "name": "b", "note": "#1"}},
  ]
  assert [b["color"] for b in row["children"]] == ["danger", "accent"]  # unknown token -> default


def test_reduce_receives_the_tapped_action_and_its_state_persists():
  script = ("function init() { return { n: 0 } }"
            "function reduce(s, a) { return { n: s.n + a.args.by } }"
            "function view(s) { return { label: 'n=' + s.n } }")
  layout = {"type": "button", "label": "{{label}}", "action": {"name": "add", "args": {"by": 2}}}
  spec = minimal(layout, script)
  first = runtime("step", spec, None, None, {})
  second = runtime("step", spec, first["state"], first["tree"]["action"], {})
  assert second["state"] == {"n": 2} and second["tree"]["label"] == "n=2"


def test_failing_reduce_keeps_the_previous_state():
  script = "function init() { return { n: 1 } } function reduce() { throw new Error('nope') }"
  out = runtime("step", minimal(None, script), {"n": 5}, {"name": "x"}, {})
  assert out["ok"] is False and out["state"] == {"n": 5}
  assert out["errors"][0]["path"] == "script.reduce" and "nope" in out["errors"][0]["message"]
  assert out["tree"] is not None  # the view still draws the kept state


def test_limits_after_expansion_depend_on_the_widget_size():
  script = "function view() { return { rows: Array(5).fill(Array(5).fill(1)) } }"
  grid = {"type": "grid", "cells": "{{rows}}", "cell": {"type": "button", "label": "", "action": {"name": "t"}}}
  spec = minimal(grid, script)
  spec["layouts"] = {"small": grid, "large": grid}
  assert runtime("step", spec, None, None, {"size": "large"})["ok"] is True
  small = runtime("step", spec, None, None, {"size": "small"})
  assert small["ok"] is False and "at most 4" in small["errors"][0]["message"]

  many = minimal({"type": "row", "each": "{{xs}}", "template": {"type": "spacer"}},
                 "function view() { return { xs: [1,2,3,4,5,6,7,8,9,10,11] } }")
  assert "at most 10" in runtime("step", many, None, None, {})["errors"][0]["message"]


def test_tap_limit_counts_only_enabled_buttons():
  script = "function view() { return { rows: Array(8).fill(Array(8).fill(0)), on: true } }"
  cell = {"type": "button", "label": "", "enabled": "{{on}}", "action": {"name": "t"}}
  spec = minimal(None, script)
  spec["layouts"] = {"large": {"type": "column", "children": [
    {"type": "grid", "cells": "{{rows}}", "cell": cell},
    {"type": "row", "children": [{"type": "button", "label": str(i), "action": {"name": "x"}} for i in range(9)]},
  ]}}
  out = runtime("step", spec, None, None, {"size": "large"})
  assert out["ok"] is False and "tappable" in out["errors"][0]["message"]  # 64 + 9 > 72
  spec["script"] = script.replace("on: true", "on: false")
  assert runtime("step", spec, None, None, {"size": "large"})["ok"] is True


def test_steps_are_reproducible_from_ctx():
  script = ("function init(ctx) { return { r: Math.random(), now: Date.now(), d: new Date().getTime(), today: ctx.today } }")
  spec = minimal(None, script)
  ctx = {"now": 1_800_000_000_000, "seed": 42, "tzOffset": 120}
  a = runtime("step", spec, None, None, ctx)["state"]
  b = runtime("step", spec, None, None, ctx)["state"]
  c = runtime("step", spec, None, None, {**ctx, "seed": 43})["state"]
  assert a == b and a["r"] != c["r"]
  assert a["now"] == a["d"] == ctx["now"]
  assert a["today"] == "2027-01-15"  # local date: now + 120 minutes


def test_scripts_see_no_host_objects():
  script = ("function view() { return { kinds: [typeof fetch, typeof process, typeof require,"
            " typeof setTimeout, typeof MobiusWidgetRuntime, typeof globalThis].join(',') } }")
  spec = minimal({"type": "text", "text": "{{kinds}}"}, script)
  out = runtime("step", spec, None, None, {})
  assert out["tree"]["text"] == "undefined,undefined,undefined,undefined,undefined,undefined"


def test_state_must_be_small_json():
  out = runtime("step", minimal(None, "function init() { return { big: 'x'.repeat(20000) } }"), None, None, {})
  assert out["ok"] is False and "16384" in out["errors"][0]["message"]


def test_cli_cuts_off_a_runaway_script():
  spec = minimal(None, "function init() { while (true) {} }")
  code, report = cli("check", spec)
  assert code == 1
  assert any("took over" in e["message"] for e in report["sizes"]["medium"]["errors"])


def test_cli_run_taps_grid_cells_by_position_and_buttons_by_label():
  spec = json.loads((WIDGETS / "examples" / "tic-tac-toe.json").read_text())
  code, report = cli("run", {"spec": spec, "steps": [{"tap": "r1c1"}, {"tap": "New game"}]})
  assert code == 0, report
  played = report["results"][1]["state"]["board"]
  assert played[4] == "X" and played.count("O") == 1
  assert report["results"][2]["state"]["board"] == [""] * 9


def test_text_report_draws_the_layout():
  spec = json.loads((WIDGETS / "examples" / "minesweeper.json").read_text())
  code, text = cli("check", spec, "--text")
  assert code == 0
  assert "10 mines left" in text and "□  □  □  □  □  □  □  □" in text


def test_a_spec_never_changes_when_stepped():
  spec = json.loads((WIDGETS / "examples" / "habit-streak.json").read_text())
  before = copy.deepcopy(spec)
  runtime("step", spec, None, {"name": "done"}, {"size": "small"})
  assert spec == before


def test_cli_run_carries_ctx_over_and_treats_a_missing_target_as_no_tap():
  spec = json.loads((WIDGETS / "examples" / "habit-streak.json").read_text())
  day = 86_400_000
  start = 1_800_000_000_000
  code, report = cli("run", {"spec": spec, "ctx": {"now": start, "tzOffset": -300, "size": "medium"}, "steps": [
    {"tap": "Done today"},
    {"tap": "Done today"},  # already done: nothing to tap
    {"ctx": {"now": start + day}},
    {"tap": "Done today"},  # found in the next day's view
  ]})
  assert code == 0, report
  results = report["results"]
  assert "medium" in results[1]["step"] and "nothing happens" in results[2]["note"]
  assert results[2]["state"] == results[1]["state"]
  assert len(results[4]["state"]["days"]) == 2 and "medium" in results[4]["step"]


LIVE_SCRIPT = (
  "function view(s, ctx) { return { n: ctx.data ? ctx.data.n : 'none', at: ctx.dataAt,"
  " frozen: ctx.data ? Object.isFrozen(ctx.data.list) : null } }"
)


def live(**extra):
  return minimal({"type": "text", "text": "{{n}} at {{at}} frozen {{frozen}}"}, LIVE_SCRIPT,
                 data={"source": "agent-usage", "params": {"days": 7}}, refresh="hourly", **extra)


def test_a_live_data_spec_is_valid_for_both_schema_and_runtime():
  assert not schema_errors(live())
  assert runtime("check", live())["ok"] is True


def test_scripts_read_live_data_from_ctx_and_cannot_change_it():
  out = runtime("step", live(), None, None, {"data": {"n": 5, "list": [1]}, "dataAt": 42})
  assert out["ok"] and out["tree"]["text"] == "5 at 42 frozen true"
  # Before the first fetch, data and its time are null.
  out = runtime("step", live(), None, None, {"dataAt": 42})
  assert out["ok"] and out["tree"]["text"] == "none at  frozen "


def test_live_data_is_bounded():
  out = runtime("step", live(), None, None, {"data": {"n": "x" * 20000}})
  assert not out["ok"] and out["errors"][0]["path"] == "data"


def test_check_plays_with_the_data_file_and_draws_the_widget_without_data(tmp_path):
  data = tmp_path / "data.json"
  data.write_text(json.dumps({"n": 7, "list": []}))
  code, text = cli("check", live(), "--text", f"--data-file={data}", "--now=1000")
  assert code == 0, text
  assert "7 at 1000 frozen true" in text
  assert "without data" in text and "none at  frozen" in text
  code, text = cli("check", live(), "--text")
  assert code == 0 and "No --data-file given" in text


def test_a_view_that_needs_data_fails_the_check_without_it(tmp_path):
  spec = live()
  spec["script"] = "function view(s, ctx) { return { n: ctx.data.n } }"
  data = tmp_path / "data.json"
  data.write_text(json.dumps({"n": 1}))
  code, report = cli("check", spec, f"--data-file={data}")
  assert code == 1 and any("without data" in e["path"] for e in report["sizes"]["medium"]["errors"])
