import os
import re
from pathlib import Path

import pytest
os.environ.setdefault("SECRET_KEY", "test-secret-key-exactly-32-chars!!")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/mobius_test/test.db")
os.environ.setdefault("DATA_DIR", "/tmp/mobius_test")
os.environ.setdefault("FRONTEND_ORIGIN", "http://localhost:5173")

from app.theme import (
  theme_data,
  _ensure_core_vars,
  get_theme_css,
  snapshot_theme_if_present,
  reset_theme_override,
  EffectiveTheme,
)


def _chromium_dump_dom(chromium, page):
  """The JSON a test page writes into its <body>, read with headless Chromium.

  A cold headless start can take well over 30 s on a loaded CI runner, so
  allow 90 s and retry once on a timeout: a hung launch is the runner, not
  the theme. Every assertion stays with the caller.
  """
  import json
  import subprocess
  command = [chromium, "--headless=new", "--no-sandbox", "--disable-gpu",
             "--disable-dev-shm-usage", "--dump-dom", page.as_uri()]
  for attempt in range(2):
    try:
      result = subprocess.run(command, capture_output=True, text=True,
                              timeout=90, check=True)
      break
    except subprocess.TimeoutExpired:
      if attempt:
        raise
  match = re.search(r"<body[^>]*>(\{.*?\})</body>", result.stdout)
  assert match, result.stdout
  return json.loads(match.group(1))


def _chromium_probe_each_stylesheet(chromium, page, stylesheets, probe):
  """Run the JS function `probe(document, getComputedStyle)` once per stylesheet,
  each in its own fresh standards-mode document, in a single Chromium launch.

  Each stylesheet is assigned to a new style element's textContent, as a whole
  page of its own would do, so a leading FEFF stays part of the string. One
  launch per stylesheet is what made these the slowest theme tests.
  """
  import json
  page.write_text(
    "<!doctype html><meta charset=utf-8><body><script>"
    "document.addEventListener('DOMContentLoaded',()=>{"
    f"const probe={probe};"
    f"const results={json.dumps(stylesheets)}.map(css=>{{"
    "const frame=document.createElement('iframe');document.body.append(frame);"
    "const doc=frame.contentDocument;"
    "doc.open();doc.write('<!doctype html><meta charset=utf-8><body>');doc.close();"
    "const style=doc.createElement('style');style.textContent=css;doc.head.append(style);"
    "return probe(doc,element=>frame.contentWindow.getComputedStyle(element));});"
    "document.body.textContent=JSON.stringify({results});"
    "})</script>", encoding="utf-8")
  results = _chromium_dump_dom(chromium, page)["results"]
  assert len(results) == len(stylesheets)
  return results


def test_ensure_core_vars_injects_missing():
  """If the theme defines only some variables, missing core
  variables get filled in from DEFAULT_THEME so the shell can't
  fall back to an invisible hardcoded literal like #111."""
  css = ":root { --accent: #ff00aa; }"
  out = _ensure_core_vars(css)
  # Original kept verbatim.
  assert "--accent: #ff00aa" in out
  # Missing variables injected.
  assert "--bg:" in out
  assert "--text:" in out
  assert "--surface:" in out


def test_ensure_core_vars_keeps_a_complete_theme_verbatim_after_the_defaults():
  """A complete theme is served byte-for-byte after the one generated
  defaults block, so every one of its declarations wins by cascade."""
  css = """\
:root {
  --bg: #000;
  --surface: #111;
  --surface-2: #222;
  --text: #fff;
  --muted: #999;
  --accent: #f0f;
  --accent-hover: #faf;
  --accent-dim: rgba(255, 0, 255, 0.1);
  --accent-fg: #ffffff;
  --border: #333;
  --border-light: #444;
  --danger: #f00;
  --green: #0f0;
  --warning: #fa0;
  --accent-text: #f6f;
  --accent-fill: #a0a;
  --accent-fill-hover: #909;
  --danger-text: #f66;
  --danger-fill: #b00;
  --green-text: #6f6;
  --green-fill: #060;
  --warning-text: #fa0;
  --font: sans-serif;
  --mono: monospace;
}
"""
  out = _ensure_core_vars(css)
  assert out.endswith(css)
  assert out.startswith("@layer mobius-defaults;\n/* Möbius: injected defaults")
  assert out.count(":where(:root)") == 1


def test_ensure_core_vars_leaves_creative_css_alone():
  """Anything other than variable injection is a no-op: blur,
  translucent surfaces, fixed-position overlays, global focus
  rules, animations — all preserved. The agent has creative
  freedom; readability is a documentation concern, not a
  server-side rewrite."""
  css = """\
:root {
  --bg: #082015;
  --surface: rgba(20, 60, 38, 0.78);
  --surface-2: rgba(28, 78, 50, 0.88);
  --text: #f0e6c8;
  --muted: #9bb3a3;
  --accent: #d4a437;
  --accent-hover: #f0c451;
  --accent-dim: rgba(212, 164, 55, 0.14);
  --accent-fg: #1a1206;
  --border: #2d6e47;
  --border-light: #1a4d2e;
  --danger: #c4554e;
  --green: #1a8c4a;
  --warning: #e0b04a;
  --accent-text: #e2b955;
  --accent-fill: #d4a437;
  --accent-fill-hover: #c8992c;
  --danger-text: #e07a73;
  --danger-fill: #a8433d;
  --green-text: #3fbf73;
  --green-fill: #1a8c4a;
  --warning-text: #e0b04a;
  --font: 'Inter', sans-serif;
  --mono: monospace;
}
.sidenav { backdrop-filter: blur(8px); }
.hero { filter: blur(4px); }
body::before { position: fixed; inset: 0; z-index: 10; }
input:focus-visible { outline: 2px solid red; }
"""
  out = _ensure_core_vars(css)
  # The owner's CSS follows the generated defaults untouched.
  assert out.endswith(css)


# /api/theme endpoint tests --------------------------------------------------
# The endpoint returns the *effective* theme — user override if present,
# DEFAULT_THEME otherwise. Lets the agent reset to defaults via DELETE on
# the storage URL without writing a complete default block in JS.

def test_api_theme_returns_default_when_no_override(client, auth):
  """No theme.css → endpoint returns DEFAULT_THEME and default --bg."""
  from app.theme import DEFAULT_THEME
  res = client.get("/api/theme", headers=auth)
  assert res.status_code == 200
  body = res.json()
  assert body["css"] == DEFAULT_THEME
  # DEFAULT_THEME has --bg: #000000 (true black, 2026-11).
  assert body["bg"] == "#000000"


def test_api_theme_returns_user_override_augmented(client, auth):
  """User-written theme.css → endpoint returns it, AUGMENTED with any
  core vars it omitted. The effective theme is always complete so the
  SPA's last-wins client re-apply can't drop accents (the "light mode
  completely broken" regression). The override is preserved verbatim
  inside the augmented CSS."""
  import os
  data_dir = os.environ["DATA_DIR"]
  shared = os.path.join(data_dir, "shared")
  os.makedirs(shared, exist_ok=True)
  custom = ":root { --bg: #ff0000; --accent: #00ff00; }"
  with open(os.path.join(shared, "theme.css"), "w") as f:
    f.write(custom)
  try:
    res = client.get("/api/theme", headers=auth)
    assert res.status_code == 200
    body = res.json()
    # The override is preserved verbatim...
    assert "--bg: #ff0000" in body["css"]
    assert "--accent: #00ff00" in body["css"]
    # ...and the omitted core vars are filled so nothing renders invisibly.
    assert "--surface:" in body["css"]
    assert "--text:" in body["css"]
    assert "--danger:" in body["css"]
    assert body["bg"] == "#ff0000"
  finally:
    os.remove(os.path.join(shared, "theme.css"))


def test_get_theme_css_augments_accent_stripped_override(tmp_path):
  """The "light mode completely broken" regression: a theme.css that a
  prior light/dark toggle stripped down to ONLY structural tokens (no
  --accent/--accent-hover/--accent-dim/--danger/--green) must come back
  from get_theme_css with those filled. Otherwise the SPA fetches the
  raw incomplete CSS from /api/theme, applies it last in the cascade,
  and every `var(--accent)` reference resolves to nothing."""
  shared = tmp_path / "shared"
  shared.mkdir()
  (shared / "theme.css").write_text(
    ":root {\n"
    "  --bg: #f0eeeb;\n  --surface: #ffffff;\n  --surface-2: #e8e6e2;\n"
    "  --border: #d4d1cc;\n  --border-light: #e2dfdb;\n"
    "  --text: #1c1b1a;\n  --muted: #6b6864;\n"
    "  color-scheme: light;\n}\n"
  )
  out = get_theme_css(str(tmp_path))
  assert "--bg: #f0eeeb" in out  # the override's structural tokens survive
  for token in (
    "--accent:", "--accent-hover:", "--accent-dim:", "--danger:", "--green:",
  ):
    assert token in out, f"{token} must be filled by get_theme_css; got:\n{out}"


def test_ensure_core_vars_fills_light_theme_with_light_defaults():
  """A partial LIGHT theme.css (light --bg, but missing structural
  tokens) must be gap-filled with LIGHT defaults, not the DARK palette
  from DEFAULT_THEME. The bug: _ensure_core_vars sourced every default
  from DEFAULT_THEME (dark), so a hand-written / toggle-stripped light
  theme got --surface-2:#212121 + --border-light:#1f1f1f injected in a
  cascade-winning :root block — dark surfaces in light mode."""
  # Light --bg + --text only; every other structural token is missing
  # and must be filled from the LIGHT palette.
  css = ":root {\n  --bg: #f0eeeb;\n  --text: #1c1b1a;\n}\n"
  out = _ensure_core_vars(css)
  # Mode-dependent structural defaults must be the LIGHT values.
  assert "--surface: #f6f5f3" in out
  assert "--surface-2: #e8e6e2" in out
  assert "--border: #d4d1cc" in out
  assert "--border-light: #e2dfdb" in out
  assert "--muted: #6b6864" in out
  # The DARK structural literals must NOT leak in.
  assert "#212121" not in out  # dark --surface-2
  assert "#1f1f1f" not in out  # dark --border-light
  assert "#171717" not in out  # dark --surface
  # Mode-agnostic brand accent stays the shared purple in either mode.
  assert "--accent: #8b6cf7" in out


def test_ensure_core_vars_dark_theme_unchanged_by_mode_awareness():
  """A partial DARK theme still gets DARK defaults — the mode-aware
  branch must not regress the original behavior. A dark --bg infers
  'dark', so missing structural vars come from DEFAULT_THEME."""
  css = ":root {\n  --bg: #0d0d0d;\n  --text: #ececec;\n}\n"
  out = _ensure_core_vars(css)
  assert "--surface: #171717" in out
  assert "--surface-2: #212121" in out
  assert "--border-light: #1f1f1f" in out
  # No light-mode value leaked into a dark theme.
  # Assert the LIGHT --surface value specifically, not a bare "#ffffff"
  # substring: --accent-fg is legitimately #ffffff in both modes (white on
  # the purple accent fill), so the loose form fails for the wrong reason.
  assert "--surface: #f6f5f3" not in out
  assert "#e8e6e2" not in out  # light --surface-2


def test_ensure_core_vars_light_4digit_rgba_bg():
  """A 4-digit #RGBA light --bg (#ffff = opaque white) must infer LIGHT.
  The previous _infer_theme_mode only expanded 3-digit hex, so a valid
  4-digit value parsed as garbage, fell to the dark default, and injected
  the DARK palette into a light theme — diverging from the frontend, which
  classifies #ffff as light."""
  css = ":root {\n  --bg: #ffff;\n  --text: #1c1b1a;\n}\n"
  out = _ensure_core_vars(css)
  # LIGHT structural defaults must be injected.
  assert "--surface: #f6f5f3" in out
  assert "--surface-2: #e8e6e2" in out
  # The DARK structural literals must NOT leak in.
  assert "#212121" not in out  # dark --surface-2
  assert "#171717" not in out  # dark --surface


def test_ensure_core_vars_light_8digit_rrggbbaa_bg():
  """An 8-digit #RRGGBBAA light --bg (#ffffffff = opaque white) must infer
  LIGHT — the leading six hex chars are RGB and the trailing alpha byte is
  dropped, matching the frontend's slice(0, 6)."""
  css = ":root {\n  --bg: #ffffffff;\n  --text: #1c1b1a;\n}\n"
  out = _ensure_core_vars(css)
  assert "--surface: #f6f5f3" in out
  assert "--surface-2: #e8e6e2" in out
  assert "#212121" not in out  # dark --surface-2
  assert "#171717" not in out  # dark --surface


def test_ensure_core_vars_dark_4digit_rgba_bg():
  """A 4-digit #RGBA DARK --bg (#000f = opaque black) must still infer
  DARK — the alpha nibble is dropped and the RGB nibbles read as black."""
  css = ":root {\n  --bg: #000f;\n  --text: #ececec;\n}\n"
  out = _ensure_core_vars(css)
  assert "--surface: #171717" in out
  assert "--surface-2: #212121" in out
  # No light-mode value leaked into a dark theme.
  # Assert the LIGHT --surface value specifically, not a bare "#ffffff"
  # substring: --accent-fg is legitimately #ffffff in both modes (white on
  # the purple accent fill), so the loose form fails for the wrong reason.
  assert "--surface: #f6f5f3" not in out
  assert "#e8e6e2" not in out  # light --surface-2


def test_ensure_core_vars_missing_bg_defaults_to_dark():
  """A theme with no --bg at all (can't infer mode) defaults to DARK
  defaults — the historical behavior, preserved so existing themes are
  unaffected."""
  css = ":root {\n  --accent: #ff00aa;\n}\n"
  out = _ensure_core_vars(css)
  assert "--surface-2: #212121" in out  # dark default
  assert "--bg: #000000" in out


def test_api_theme_returns_default_when_override_is_empty(client, auth):
  """Empty theme.css → endpoint falls back to DEFAULT_THEME."""
  import os
  from app.theme import DEFAULT_THEME
  data_dir = os.environ["DATA_DIR"]
  shared = os.path.join(data_dir, "shared")
  os.makedirs(shared, exist_ok=True)
  with open(os.path.join(shared, "theme.css"), "w") as f:
    f.write("")
  try:
    res = client.get("/api/theme", headers=auth)
    assert res.status_code == 200
    assert res.json()["css"] == DEFAULT_THEME
  finally:
    os.remove(os.path.join(shared, "theme.css"))


def test_api_theme_reset_via_delete(client, auth):
  """Agent's reset path: DELETE the storage URL → /api/theme returns
  defaults. End-to-end verification that the architecture works."""
  from app.theme import DEFAULT_THEME

  # Set a custom theme via the storage API.
  custom = ":root { --bg: #123456; }"
  res = client.put(
    "/api/storage/shared/theme.css",
    headers=auth,
    json={"content": custom},
  )
  assert res.status_code in (200, 201, 204)

  # Verify endpoint returns the override (augmented; preserved verbatim).
  body = client.get("/api/theme", headers=auth).json()
  assert "--bg: #123456" in body["css"]

  # Reset by deleting.
  res = client.delete("/api/storage/shared/theme.css", headers=auth)
  assert res.status_code in (200, 204)

  # Endpoint now returns defaults.
  body = client.get("/api/theme", headers=auth).json()
  assert body["css"] == DEFAULT_THEME


def test_api_theme_requires_auth(client):
  """Unauth requests return 401 — theme isn't a public endpoint."""
  res = client.get("/api/theme")
  assert res.status_code == 401


# theme_data() — the theme-as-data bundle the JSON slot serializes -----------
# Replaces the old inject_theme_into_html <style> path. theme_data returns
# the effective {css, bg, mode}; main.py serializes it into the page's
# __mobius-theme__ slot (slot-XSS escaping is covered in
# test_index_theme_slot.py against the real GET / path).

def test_theme_data_returns_default_bundle(tmp_path):
  """No theme.css → theme_data returns DEFAULT_THEME css, default --bg, dark."""
  from app.theme import DEFAULT_THEME
  shared = tmp_path / "shared"
  shared.mkdir()
  d = theme_data(str(tmp_path))
  assert d == {"css": DEFAULT_THEME, "bg": "#000000", "mode": "dark"}


def test_theme_data_returns_light_override(tmp_path):
  """A light theme.css → theme_data reports its --bg and infers light mode
  (no theme-mode file needed; get_theme_mode falls back to dark, but the
  bundle's mode comes from theme-mode while bg comes from the css). Here we
  assert the css is augmented + the bg is the override's --bg."""
  shared = tmp_path / "shared"
  shared.mkdir()
  (shared / "theme.css").write_text(":root { --bg: #f0eeeb; --text: #1c1b1a; }")
  d = theme_data(str(tmp_path))
  assert d["bg"] == "#f0eeeb"
  assert "--bg: #f0eeeb" in d["css"]
  # mode comes from the theme-mode file (absent → dark default); bg-derived
  # mode is the client's job. Server bundle mode is dark when no theme-mode.
  assert d["mode"] == "dark"


def test_theme_data_mode_from_theme_mode_file(tmp_path):
  """theme_data's mode reflects /data/shared/theme-mode (light)."""
  import json as _json
  shared = tmp_path / "shared"
  shared.mkdir()
  (shared / "theme.css").write_text(":root { --bg: #f0eeeb; }")
  (shared / "theme-mode").write_text(_json.dumps("light"))
  d = theme_data(str(tmp_path))
  assert d["mode"] == "light"
  assert d["bg"] == "#f0eeeb"


def test_theme_data_accepts_precomputed_bundle(tmp_path):
  """Passing a bundle skips the file reads and returns its fields verbatim."""
  bundle = EffectiveTheme(css=":root{--bg:#123456;}", bg="#123456", mode="dark", rev="x")
  d = theme_data(str(tmp_path), bundle=bundle)
  assert d == {"css": ":root{--bg:#123456;}", "bg": "#123456", "mode": "dark"}


def test_theme_data_passes_css_verbatim_no_style_escape(tmp_path):
  """Unlike the old injection, theme_data does NOT </style>-escape the css —
  the client injects it via <style>.textContent (never reparsed), so the css
  is the effective css verbatim. (The slot's own </script> breakout is
  escaped by main.py's serializer, covered in test_index_theme_slot.py.)"""
  shared = tmp_path / "shared"
  shared.mkdir()
  css = ":root { --bg: #0d0d0d; content: '</style>'; }"
  (shared / "theme.css").write_text(css)
  d = theme_data(str(tmp_path))
  # The </style> survives verbatim in the css value (augment may append vars).
  assert "</style>" in d["css"]


# Recovery affordance tests ------------------------------------------------
# Three changes ship together: auto-snapshot on theme write,
# `reset_theme_override` helper, and `POST /api/theme/reset`. Each
# is verified independently so a regression in one doesn't mask
# breakage in another.

def test_snapshot_theme_creates_backup_when_present(tmp_path):
  """An existing theme.css produces a theme.css.bak-<ts> sibling."""
  shared = tmp_path / "shared"
  shared.mkdir()
  src = shared / "theme.css"
  src.write_text(":root { --bg: #ff0000; }")
  backup = snapshot_theme_if_present(str(tmp_path))
  assert backup is not None
  bp = type(src)(backup)
  assert bp.exists()
  assert bp.name.startswith("theme.css.bak-")
  # Backup contains the same bytes as the source pre-snapshot.
  assert bp.read_text() == ":root { --bg: #ff0000; }"
  # Source is left untouched — snapshot is copy, not move.
  assert src.exists()
  assert src.read_text() == ":root { --bg: #ff0000; }"


def test_snapshot_theme_no_op_when_missing(tmp_path):
  """A missing theme.css returns None without raising."""
  (tmp_path / "shared").mkdir()
  assert snapshot_theme_if_present(str(tmp_path)) is None


def test_reset_theme_renames_to_reset_bak(tmp_path):
  """reset_theme_override moves theme.css aside, returns the backup path."""
  shared = tmp_path / "shared"
  shared.mkdir()
  src = shared / "theme.css"
  src.write_text(":root { --bg: #00ff00; }")
  result = reset_theme_override(str(tmp_path))
  assert result["reset"] is True
  backup_path = type(src)(result["backup"])
  assert backup_path.exists()
  assert backup_path.name.startswith("theme.css.reset-bak-")
  assert backup_path.read_text() == ":root { --bg: #00ff00; }"
  # Source is gone — DEFAULT_THEME would paint on next read.
  assert not src.exists()


def test_reset_theme_idempotent_when_no_override(tmp_path):
  """reset_theme_override with no theme.css reports no-op."""
  (tmp_path / "shared").mkdir()
  result = reset_theme_override(str(tmp_path))
  assert result == {"reset": False, "reason": "no override"}


def test_reset_after_a_light_switch_serves_dark_mode(tmp_path):
  """The reset theme is DEFAULT_THEME, the dark palette, so its mode must be
  dark too rather than the light mode the switch saved."""
  from app.theme import set_theme_mode, theme_with_toggle
  (tmp_path / "shared").mkdir()
  assert set_theme_mode(str(tmp_path), "light") is True
  assert reset_theme_override(str(tmp_path))["reset"] is True
  data = theme_with_toggle(str(tmp_path))
  assert (data["bg"], data["mode"]) == ("#000000", "dark")
  assert data["toggle"]["mode"] == "light"


@pytest.mark.parametrize("unusable", [
  pytest.param(None, id="removed"),
  pytest.param(b"", id="empty"),
  pytest.param(b"\xef\xbb\xbf \r\n", id="bom-and-whitespace-only"),
  pytest.param(b"/* \xa9 */ :root { --bg: #ffffff; }", id="not-utf8"),
])
def test_default_theme_is_served_as_dark_after_a_light_switch(tmp_path, unusable):
  """Whenever DEFAULT_THEME paints in place of theme.css, its mode is dark,
  whatever an earlier light switch saved, so the toggle offers light."""
  from app.theme import get_theme_mode, set_theme_mode, theme_with_toggle
  (tmp_path / "shared").mkdir()
  assert set_theme_mode(str(tmp_path), "light") is True
  theme_css = tmp_path / "shared" / "theme.css"
  if unusable is None:
    theme_css.unlink()
  else:
    theme_css.write_bytes(unusable)
  data = theme_with_toggle(str(tmp_path))
  assert (data["bg"], data["mode"]) == ("#000000", "dark")
  assert data["toggle"]["mode"] == "light"
  assert get_theme_mode(str(tmp_path)) == "dark"


def test_switch_refuses_a_non_utf8_theme_css_and_keeps_it(tmp_path):
  """The switch cannot read a theme.css that is not UTF-8, so, as for other
  unreadable CSS, it refuses instead of replacing the owner's file."""
  from app.theme import UnreadableThemeCss, set_theme_mode
  (tmp_path / "shared").mkdir()
  latin1 = b"/* \xa9 */\n:root { --bg: #ffffff; --accent: #ff0066; }\n"
  theme_css = tmp_path / "shared" / "theme.css"
  theme_css.write_bytes(latin1)
  with pytest.raises(UnreadableThemeCss, match="not UTF-8"):
    set_theme_mode(str(tmp_path), "light")
  assert theme_css.read_bytes() == latin1
  assert not (tmp_path / "shared" / "theme-mode").exists()
  assert not list((tmp_path / "shared").glob("theme.css.bak-*"))


def test_theme_migrations_skip_a_non_utf8_theme_css(tmp_path):
  """Boot migrations leave a theme.css that is not UTF-8 alone, not crash."""
  from app.theme import migrate_retired_default_palette, migrate_theme_surface2_token
  (tmp_path / "shared").mkdir()
  latin1 = b"/* \xa9 */ :root { --bg: #0d0d0d; --surface: #171717; --surface-2: #212121; --surface2: #111; }"
  (tmp_path / "shared" / "theme.css").write_bytes(latin1)
  assert migrate_theme_surface2_token(str(tmp_path)) is False
  assert migrate_retired_default_palette(str(tmp_path)) is False
  assert (tmp_path / "shared" / "theme.css").read_bytes() == latin1


def test_delete_after_a_light_switch_serves_dark_mode(client, auth):
  """DELETE of the storage theme.css serves the dark default as dark."""
  assert client.post("/api/theme/mode", headers=auth, json={"mode": "light"}).status_code == 200
  try:
    assert client.delete("/api/storage/shared/theme.css", headers=auth).status_code == 204
    body = client.get("/api/theme", headers=auth).json()
    assert (body["bg"], body["mode"]) == ("#000000", "dark")
  finally:
    from app.config import get_settings
    (Path(get_settings().data_dir) / "shared" / "theme-mode").unlink(missing_ok=True)


def test_api_theme_reset_endpoint_idempotent(client, auth):
  """POST /api/theme/reset with no override returns reset=False."""
  res = client.post("/api/theme/reset", headers=auth)
  assert res.status_code == 200
  body = res.json()
  assert body["reset"] is False
  assert "reason" in body


def test_theme_reset_rejects_cross_site_request(client, auth):
  cross = client.post(
    "/api/theme/reset",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_api_theme_reset_endpoint_creates_backup(client, auth):
  """POST /api/theme/reset moves the override to a reset-bak file
  and subsequent GET /api/theme returns DEFAULT_THEME."""
  import os
  from app.theme import DEFAULT_THEME
  data_dir = os.environ["DATA_DIR"]
  shared = os.path.join(data_dir, "shared")
  os.makedirs(shared, exist_ok=True)
  custom = ":root { --bg: #abcdef; }"
  with open(os.path.join(shared, "theme.css"), "w") as f:
    f.write(custom)
  try:
    res = client.post("/api/theme/reset", headers=auth)
    assert res.status_code == 200
    body = res.json()
    assert body["reset"] is True
    assert "reset-bak-" in body["backup"]
    # Backup file actually exists on disk.
    assert os.path.exists(body["backup"])
    # The override is gone — GET /api/theme falls back to defaults.
    assert client.get("/api/theme", headers=auth).json()["css"] == DEFAULT_THEME
  finally:
    # Cleanup: remove backup + any stale source.
    for entry in os.listdir(shared):
      if entry.startswith("theme.css"):
        os.remove(os.path.join(shared, entry))


def test_api_theme_reset_requires_auth(client):
  """Unauth POST to /api/theme/reset returns 401."""
  res = client.post("/api/theme/reset")
  assert res.status_code == 401


def test_storage_write_theme_css_auto_snapshots(client, auth):
  """Writing to /api/storage/shared/theme.css snapshots the prior
  version automatically. First write has no prior — no backup; the
  SECOND write produces theme.css.bak-<ts>."""
  import os
  data_dir = os.environ["DATA_DIR"]
  shared = os.path.join(data_dir, "shared")
  os.makedirs(shared, exist_ok=True)
  # Clear any leftover bak files from prior tests.
  for entry in list(os.listdir(shared)):
    if entry.startswith("theme.css"):
      os.remove(os.path.join(shared, entry))
  try:
    # First write: no prior, no backup expected.
    res = client.put(
      "/api/storage/shared/theme.css",
      headers=auth,
      json={"content": ":root { --bg: #111111; }"},
    )
    assert res.status_code in (200, 204)
    baks = [
      e for e in os.listdir(shared)
      if e.startswith("theme.css.bak-")
    ]
    assert baks == []
    # Second write: prior exists, snapshot must fire.
    res = client.put(
      "/api/storage/shared/theme.css",
      headers=auth,
      json={"content": ":root { --bg: #222222; }"},
    )
    assert res.status_code in (200, 204)
    baks = [
      e for e in os.listdir(shared)
      if e.startswith("theme.css.bak-")
    ]
    assert len(baks) == 1
    # Backup contains the FIRST write's contents — the snapshot
    # fires before the new write lands.
    bak_path = os.path.join(shared, baks[0])
    with open(bak_path) as f:
      assert f.read() == ":root { --bg: #111111; }"
  finally:
    for entry in list(os.listdir(shared)):
      if entry.startswith("theme.css"):
        os.remove(os.path.join(shared, entry))



def test_snapshot_theme_prunes_old_backups(tmp_path):
  """Only the newest THEME_SNAPSHOT_KEEP snapshots survive.

  Ordering must come from the filename timestamp, not mtime — copy2
  preserves the source mtime, which reflects when the theme was
  edited, not when it was snapshot.
  """
  from app.theme import THEME_SNAPSHOT_KEEP

  shared = tmp_path / "shared"
  shared.mkdir()
  src = shared / "theme.css"
  src.write_text(":root {}")
  for ts in range(1000, 1000 + THEME_SNAPSHOT_KEEP + 3):
    (shared / f"theme.css.bak-{ts}").write_text("old")
  # A hand-made backup with a non-numeric suffix is never pruned.
  keeper = shared / "theme.css.bak-manual"
  keeper.write_text("mine")

  snapshot_theme_if_present(str(tmp_path))

  numeric = sorted(
    p.name for p in shared.glob("theme.css.bak-*") if p != keeper
  )
  assert len(numeric) == THEME_SNAPSHOT_KEEP
  # The oldest seeded snapshots are gone; the newest survive.
  assert "theme.css.bak-1000" not in numeric
  assert keeper.exists()


def test_injected_accent_fg_follows_the_theme_accent():
  """The one core var whose default depends on another var the theme supplied.

  A fixed #ffffff is right for Möbius's dark accent, but a theme that sets a
  light --accent and omits --accent-fg would paint white on white on every
  control pairing the two.
  """
  from app.theme import _ensure_core_vars

  def injected_accent_fg(accent):
    css = f":root {{ --bg: #ffffff; --fg: #111111; --accent: {accent}; }}"
    match = re.search(r"--accent-fg:\s*([^;]+);", _ensure_core_vars(css))
    return match.group(1).strip() if match else None

  # The shipped accent is dark enough for white, and must keep it.
  assert injected_accent_fg("#8b6cf7") == "#ffffff"
  assert injected_accent_fg("#1a237e") == "#ffffff"
  # A light accent must not inherit the white default.
  assert injected_accent_fg("#ffffff") == "#000000"
  assert injected_accent_fg("rgb(255, 250, 205)") == "#000000"


def test_theme_that_declares_accent_fg_is_left_alone():
  from app.theme import _ensure_core_vars

  css = ":root { --bg: #fff; --fg: #111; --accent: #ffffff; --accent-fg: #123456; }"
  out = _ensure_core_vars(css)
  # The owner's own label follows the generated block, so it wins.
  assert out.endswith(css)
  assert out.index("--accent-fg: #123456") > out.index(":where(:root)")


# ---------------------------------------------------------------------------
# --surface2 -> --surface-2 rename migration (fix-forward, no alias)
# ---------------------------------------------------------------------------


def _write_theme(tmp_path, css):
  shared = tmp_path / "shared"
  shared.mkdir(exist_ok=True)
  (shared / "theme.css").write_text(css, encoding="utf-8")
  return shared / "theme.css"


def test_migrate_theme_surface2_rewrites_custom_value(tmp_path):
  """A saved theme.css's custom --surface2 value is rewritten to --surface-2
  in place, keeping the owner's value and every other byte."""
  from app.theme import migrate_theme_surface2_token

  path = _write_theme(
    tmp_path,
    ":root {\n"
    "  --bg: #101014;\n"
    "  --surface: #1b1b22;\n"
    "  --surface2: #2b2b33;\n"  # owner's custom value
    "  --text: #eeeeee;\n"
    "}\n"
    ".panel { background: var(--surface2); }\n",
  )
  assert migrate_theme_surface2_token(str(tmp_path)) is True
  out = path.read_text(encoding="utf-8")
  # Declaration and var() use both renamed, value preserved.
  assert "--surface-2: #2b2b33;" in out
  assert "var(--surface-2)" in out
  assert "--surface2" not in out
  # Untouched bytes stay exactly as written.
  assert "--bg: #101014;" in out
  assert "--surface: #1b1b22;" in out


def test_migrate_theme_surface2_is_noop_when_already_migrated(tmp_path):
  """An already-migrated theme.css is left byte-for-byte unchanged and the
  migration reports it did nothing."""
  from app.theme import migrate_theme_surface2_token

  css = ":root {\n  --surface-2: #2b2b33;\n}\n.x { background: var(--surface-2); }\n"
  path = _write_theme(tmp_path, css)
  assert migrate_theme_surface2_token(str(tmp_path)) is False
  assert path.read_text(encoding="utf-8") == css
  # No snapshot is created when nothing changed.
  assert list((tmp_path / "shared").glob("theme.css.bak-*")) == []


def test_migrate_theme_surface2_missing_file_is_fine(tmp_path):
  """No theme.css (fresh install on DEFAULT_THEME) is a safe no-op."""
  from app.theme import migrate_theme_surface2_token

  (tmp_path / "shared").mkdir()
  assert migrate_theme_surface2_token(str(tmp_path)) is False


def test_migrate_theme_surface2_snapshots_before_rewrite(tmp_path):
  """The prior theme.css is snapshotted before the in-place rewrite, so the
  change is recoverable — mirroring the storage write path."""
  from app.theme import migrate_theme_surface2_token

  original = ":root {\n  --surface2: #2b2b33;\n}\n"
  _write_theme(tmp_path, original)
  assert migrate_theme_surface2_token(str(tmp_path)) is True
  backups = list((tmp_path / "shared").glob("theme.css.bak-*"))
  assert len(backups) == 1
  assert backups[0].read_text(encoding="utf-8") == original


def test_migrate_theme_surface2_leaves_longer_names_untouched(tmp_path):
  """Word-boundary safety: a token that merely starts with the same letters
  is not corrupted by the rename."""
  from app.theme import migrate_theme_surface2_token

  css = ":root {\n  --surface2x: #111;\n  --surface2-alt: #222;\n}\n"
  path = _write_theme(tmp_path, css)
  assert migrate_theme_surface2_token(str(tmp_path)) is False
  assert path.read_text(encoding="utf-8") == css


def test_served_theme_uses_surface_2_and_custom_value_wins(tmp_path):
  """After the boot migration, the augmented theme served to the shell and
  frames contains --surface-2 and never --surface2, and the owner's saved value
  wins over the injected default."""
  from app.theme import migrate_theme_surface2_token

  shared = tmp_path / "shared"
  shared.mkdir()
  # Legacy token on disk (pre-migration), with a custom dark value that differs
  # from the DEFAULT_THEME --surface-2 (#212121).
  (shared / "theme.css").write_text(
    ":root {\n  --bg: #0d0d0d;\n  --text: #ececec;\n  --surface2: #333333;\n}\n",
    encoding="utf-8",
  )
  assert migrate_theme_surface2_token(str(tmp_path)) is True
  css = get_theme_css(str(tmp_path))
  assert "--surface2" not in css
  # The owner's value follows the generated default, so it wins the cascade.
  assert css.index("--surface-2: #333333") > css.index("--surface-2: #212121")
  # theme_data (the shell + frame handoff) carries the same effective CSS.
  bundle = theme_data(str(tmp_path))
  assert "--surface2" not in bundle["css"]
  assert "--surface-2: #333333" in bundle["css"]


def test_default_cards_and_highlights_stand_apart_from_the_page_in_both_modes():
  """Hover, pressed and active states paint --surface onto the page, so a
  default palette whose --surface equals its --bg makes them invisible."""
  from app.theme import _LIGHT_DEFAULTS
  light = _ensure_core_vars(":root { --bg: #ffffff; }\n")
  dark = _ensure_core_vars(":root { --bg: #000000; }\n")
  assert _LIGHT_DEFAULTS["--surface"].lower() != _LIGHT_DEFAULTS["--bg"].lower()
  assert "--surface: #f6f5f3" in light
  assert "--surface: #171717" in dark


_SAVED_DARK = (":root {\n  color-scheme: dark;\n  --bg: #0d0d0d;\n  --surface: #171717;\n"
               "  --surface-2: #212121;\n  --accent: #ff00aa;\n}\n.x { background: var(--surface); }\n")
_SAVED_LIGHT = (":root {\n  --bg: #F0EEEB;\n  --surface: #ffffff;\n  --surface-2: #e8e6e2;\n"
                "  --text: #1c1b1a;\n}\n")


def test_retired_default_page_palettes_move_to_the_current_defaults(tmp_path):
  """An install that toggled light/dark saved the old default page colours;
  they move to the new ones and everything else, the owner's accent included,
  stays byte for byte."""
  from app.theme import migrate_retired_default_palette

  path = _write_theme(tmp_path, _SAVED_DARK)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == _SAVED_DARK.replace("--bg: #0d0d0d", "--bg: #000000")
  assert len(list((tmp_path / "shared").glob("theme.css.bak-*"))) == 1
  assert migrate_retired_default_palette(str(tmp_path)) is False  # once only

  path = _write_theme(tmp_path, _SAVED_LIGHT)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  out = path.read_text(encoding="utf-8")
  assert "--bg: #ffffff;" in out and "--surface: #f6f5f3;" in out
  assert "--surface-2: #e8e6e2;" in out and "--text: #1c1b1a;" in out


def test_a_palette_the_owner_changed_is_never_migrated(tmp_path):
  """Any base colour off the retired set, or a second declaration of one, means
  the owner made the palette their own: the file is left untouched."""
  from app.theme import migrate_retired_default_palette

  for css in (
    _SAVED_DARK.replace("--surface: #171717", "--surface: #181818"),
    _SAVED_LIGHT.replace("--surface: #ffffff", "--surface: #fafafa"),
    _SAVED_DARK + ".panel { --bg: #0d0d0d; }\n",
    _SAVED_DARK + ".panel { --surface: rgb(24, 24, 24); }\n",
    ":root { --bg: #0d0d0d; }\n",
  ):
    path = _write_theme(tmp_path, css)
    assert migrate_retired_default_palette(str(tmp_path)) is False, css
    assert path.read_text(encoding="utf-8") == css
  (tmp_path / "shared" / "theme.css").unlink()
  assert migrate_retired_default_palette(str(tmp_path)) is False


def test_the_retired_dark_text_default_moves_and_nothing_else_does(tmp_path):
  """A saved dark theme holding the old default text colour moves to the new
  one; an install with the old page palette too moves both in one pass; a
  customized surface, text colour, or doubled declaration stays put."""
  from app.theme import DEFAULT_THEME, migrate_retired_default_palette

  assert "--text: #f5f5f5;" in DEFAULT_THEME
  saved = (":root {\n  color-scheme: dark;\n  --bg: #000000;\n"
           "  --surface: #171717;\n  --surface-2: #212121;\n  --text: #ececec;\n"
           "  --muted: #a8a8a8;\n}\n.x { color: var(--text); }\n")
  path = _write_theme(tmp_path, saved)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == saved.replace("--text: #ececec", "--text: #f5f5f5")
  assert migrate_retired_default_palette(str(tmp_path)) is False  # once only

  both = _SAVED_DARK.replace("--surface-2: #212121;", "--surface-2: #212121;\n  --text: #ECECEC;")
  path = _write_theme(tmp_path, both)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == (
    both.replace("--bg: #0d0d0d", "--bg: #000000").replace("--text: #ECECEC", "--text: #f5f5f5"))

  for css in (
    saved.replace("--text: #ececec", "--text: #eeeeee"),
    ":root {\n  color-scheme: light;\n  --bg: #ffffff;\n  --text: #1c1b1a;\n}\n",
    ":root {\n  color-scheme: light;\n  --bg: #ffffff;\n  --text: #ececec;\n}\n",
    saved.replace("--bg: #000000", "--bg: #101010"),
    saved.replace("--surface: #171717", "--surface: #181818"),
    saved.replace("--surface-2: #212121", "--surface-2: #222222"),
    saved.replace("--surface: #171717", "--surface: rgb(23, 23, 23)"),
    saved + ".panel { --surface: rgb(24, 24, 24); }\n",
    saved + ".panel { --text: rgb(236, 236, 236); }\n",
    saved + ".panel { --text: #ececec; }\n",
    ":root { --accent-text: #ececec; }\n",
  ):
    path = _write_theme(tmp_path, css)
    assert migrate_retired_default_palette(str(tmp_path)) is False, css
    assert path.read_text(encoding="utf-8") == css


def test_a_colour_outside_the_plain_root_is_never_a_default(tmp_path):
  """Regression: the migrator must read genuine defaults from the plain
  :root rule with the CSS parser, not match declaration-like text anywhere.

  When :root carries the three default dark surfaces but no --text, the dark
  text set must NOT complete from a --text declared somewhere else. The old
  whole-file regex rewrote that stray declaration -- a `--text` inside another
  rule or even inside a visible `content:` string -- and corrupted bytes the
  owner never meant as a page default. Every case below is left untouched.
  """
  from app.theme import migrate_retired_default_palette

  surfaces = (":root {\n  --bg: #000000;\n  --surface: #171717;\n"
              "  --surface-2: #212121;\n}\n")
  for css in (
    # --text only in a different rule: not a page default.
    surfaces + ".badge { --text: #ececec; }\n",
    # --text only inside a string the shell renders as content.
    surfaces + '.note::before { content: "--text: #ececec;"; }\n',
    # The retired page set split across two plain :root rules: a default
    # palette ships as one block, so a split set is ambiguous and skipped.
    # (The old whole-file regex ignored rule boundaries and would migrate it.)
    (":root {\n  --bg: #0d0d0d;\n  --surface: #171717;\n}\n"
     ":root {\n  --surface-2: #212121;\n  --accent: #ff00aa;\n}\n"),
  ):
    path = _write_theme(tmp_path, css)
    assert migrate_retired_default_palette(str(tmp_path)) is False, css
    assert path.read_text(encoding="utf-8") == css
    # No snapshot is written when nothing changed.
    assert list((tmp_path / "shared").glob("theme.css.bak-*")) == [], css
    path.unlink()


def test_the_migration_edits_only_the_value_token_and_keeps_every_other_byte(tmp_path):
  """Regression: the rewrite must touch only the declaration's hex value
  token, read from the parser, not a raw regex over the declaration's source.

  The old regex rewrote the FIRST `--name: #hex;` it matched inside the
  declaration span -- an example colour written in a comment -- and its
  `;`/`}` lookahead skipped a rule's final declaration when it carried no
  trailing semicolon. Both are byte-exact here: the comment's example colour
  survives untouched while the real value moves, and the unterminated final
  declaration still migrates.
  """
  from app.theme import migrate_retired_default_palette

  # A comment before the real value holds a full `--bg: #hex;` example.
  commented = (":root {\n"
               "  --bg: /* default was --bg: #ffffff; */ #0d0d0d;\n"
               "  --surface: #171717;\n  --surface-2: #212121;\n}\n")
  path = _write_theme(tmp_path, commented)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == commented.replace(
    "#0d0d0d;", "#000000;")  # the comment's #ffffff is preserved verbatim

  # The dark-text set as the rule's last declaration, with no trailing `;`.
  no_semi = (":root {\n  --bg: #000000;\n  --surface: #171717;\n"
             "  --surface-2: #212121;\n  --text: #ececec\n}\n")
  path = _write_theme(tmp_path, no_semi)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == no_semi.replace(
    "#ececec", "#f5f5f5")


def test_the_migration_preserves_crlf_line_endings_byte_for_byte(tmp_path):
  """Regression: reading theme.css must not normalise newlines. A Windows
  owner's CRLF file would otherwise be read with universal-newline
  translation and rewritten LF-only, changing every line ending the migration
  never meant to touch. Compared on raw bytes."""
  from app.theme import migrate_retired_default_palette

  shared = tmp_path / "shared"
  shared.mkdir(exist_ok=True)
  path = shared / "theme.css"
  crlf = (":root {\r\n  --bg: #0d0d0d;\r\n  --surface: #171717;\r\n"
          "  --surface-2: #212121;\r\n}\r\n")
  path.write_bytes(crlf.encode("utf-8"))
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_bytes() == crlf.replace("#0d0d0d", "#000000").encode("utf-8")
  # Exactly one newline style survives: no LF was introduced beside the CRLFs.
  raw = path.read_bytes()
  assert raw.count(b"\n") == raw.count(b"\r\n")


def test_a_value_split_by_a_comment_is_never_joined_and_rewritten(tmp_path):
  """Regression: the value must be ONE whole hex token, not the result of
  joining fragments across a comment or whitespace.

  `--bg: #0d0/* */d0d` reads, once the comment is blanked, as `#0d0d0d` -- the
  retired dark page --bg. Confirming the set from that joined value but
  rewriting only the first `#0d0` fragment would corrupt the declaration
  (`#000000/* */d0d`). The split value is ambiguous, so the whole file is left
  byte-for-byte alone and nothing migrates.
  """
  from app.theme import migrate_retired_default_palette

  split = (":root {\n  --bg: #0d0/* */d0d;\n  --surface: #171717;\n"
           "  --surface-2: #212121;\n}\n")
  path = _write_theme(tmp_path, split)
  assert migrate_retired_default_palette(str(tmp_path)) is False
  assert path.read_text(encoding="utf-8") == split
  assert list((tmp_path / "shared").glob("theme.css.bak-*")) == []


def test_an_escaped_duplicate_name_makes_the_palette_ambiguous(tmp_path):
  """Regression: a custom property named with a CSS escape is invisible to the
  plain-name counts, so an escaped second declaration of a retired base could
  slip past the "declared exactly once" guard.

  Every spelling below is another `--bg` -- `--b\\67`, and the two forms whose
  leading hyphens are themselves escaped (`\\2d-bg`, `-\\2d bg`), which do NOT
  literally start with `--`. In each the owner set --bg twice, so the dark page
  set is NOT a genuine default. An escape in a name cannot be counted without
  decoding it (a CSS parser), so the file is treated as ambiguous and left
  byte-for-byte alone rather than migrated on a false unique count.
  """
  from app.theme import migrate_retired_default_palette

  surfaces = (":root {\n  --bg: #0d0d0d;\n  --surface: #171717;\n"
              "  --surface-2: #212121;\n}\n")
  for second in (r".x { --b\67: #ff0000; }",      # --b\67   == --bg
                 r".x { \2d-bg: #ff0000; }",       # \2d-bg   == --bg
                 r".x { -\2d bg: #ff0000; }"):     # -\2d bg  == --bg
    escaped = surfaces + second + "\n"
    path = _write_theme(tmp_path, escaped)
    assert migrate_retired_default_palette(str(tmp_path)) is False, escaped
    assert path.read_text(encoding="utf-8") == escaped
    assert list((tmp_path / "shared").glob("theme.css.bak-*")) == [], escaped
    path.unlink()


_DARK_TEXT = (":root {\n  --bg: #0d0d0d;\n  --surface: #171717;\n"
              "  --surface-2: #212121;\n  --text: #ececec;\n}\n")


def test_an_escaped_brace_valued_duplicate_text_is_not_rewritten(tmp_path):
  """Regression (reviewer counterexample): the genuine dark set plus an escaped
  second `--text` whose value is a `{...}` block. The escaped `--te\\78 t:`
  prelude does not match the plain value-brace regex, so the parser reads it as
  a RULE; a leaf-only escaped-name guard missed it and the dark text default
  was rewritten #ececec -> #f5f5f5 with a snapshot left behind. The owner chose
  --text (a second spelling of it), so the escape makes the whole file
  ambiguous and it stays byte-for-byte alone -- --text intact, no backup. Both
  hex-escape spellings (with and without the terminating space) are covered."""
  from app.theme import migrate_retired_default_palette

  for second in (r"--te\78 t", r"--te\78t"):
    css = _DARK_TEXT + ":root { " + second + ": {owner:yes}; }\n"
    path = _write_theme(tmp_path, css)
    assert migrate_retired_default_palette(str(tmp_path)) is False, second
    assert path.read_text(encoding="utf-8") == css, second
    assert "#f5f5f5" not in path.read_text(encoding="utf-8"), second
    assert list((tmp_path / "shared").glob("theme.css.bak-*")) == [], second
    path.unlink()


def test_escaped_and_literal_brace_valued_duplicates_are_caught_alike(tmp_path):
  """Paired: a second declaration of a PAGE base with a `{...}` value, written
  literally and in three escaped spellings. The literal one (`--bg: {..}`) is a
  plain duplicate the count catches; the escaped ones (`--b\\67`, and the
  hyphen-escaped `\\2d-bg`, `-\\2d bg`, which do not literally start with `--`)
  are each parsed as a rule and caught only once the guard reads a rule's
  prelude. All make the page set ambiguous, so the file -- the page colours
  included -- stays byte-for-byte alone with no backup."""
  from app.theme import migrate_retired_default_palette

  for second in ("--bg", r"--b\67", r"\2d-bg", r"-\2d bg"):
    css = _DARK_TEXT + ":root { " + second + ": {owner:yes}; }\n"
    path = _write_theme(tmp_path, css)
    assert migrate_retired_default_palette(str(tmp_path)) is False, second
    assert path.read_text(encoding="utf-8") == css, second
    assert list((tmp_path / "shared").glob("theme.css.bak-*")) == [], second
    path.unlink()


def test_a_genuine_default_migrates_beside_ordinary_rules_and_values(tmp_path):
  """Control for the rule-prelude escaped-name guard: ordinary selectors (a
  pseudo-class, an attribute selector), a nested at-rule, and brace/paren
  values that carry NO escaped name must not be read as ambiguous -- the
  genuine dark page default still moves to black, and only --bg changes."""
  from app.theme import migrate_retired_default_palette

  css = (":root {\n  --bg: #0d0d0d;\n  --surface: #171717;\n  --surface-2: #212121;\n"
         "  --mix: fn({a; b});\n  @media (min-width: 1px) { color-scheme: dark; }\n}\n"
         ".btn:hover { color: red; }\na[data-x='y'] { color: blue; }\n")
  path = _write_theme(tmp_path, css)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == css.replace(
    "--bg: #0d0d0d", "--bg: #000000")


def test_an_unescaped_duplicate_custom_name_still_migrates_the_genuine_default(tmp_path):
  """Control: a second custom property with an ordinary (unescaped) name that
  is NOT a retired base does not make the file ambiguous -- the genuine dark
  page default still moves. The escaped-name guard must key on escapes in the
  NAME, not on the mere presence of an extra declaration or a stray backslash
  in a value or comment."""
  from app.theme import migrate_retired_default_palette

  surfaces = (":root {\n  --bg: #0d0d0d;\n  --surface: #171717;\n"
              "  --surface-2: #212121;\n}\n")
  # A plain extra custom prop, a backslash in a VALUE, and one in a comment:
  # none is an escaped name, so the migration still runs.
  css = surfaces + '.x { --brand: #ff0000; content: "\\2014"; /* \\ */ }\n'
  path = _write_theme(tmp_path, css)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == css.replace(
    "--bg: #0d0d0d", "--bg: #000000")


def test_a_genuine_default_still_migrates_beside_the_new_guards(tmp_path):
  """The split-hex and escaped-name guards must not stop a clean, genuine
  default: a plain dark page set with ordinary single-token hex values still
  moves to the current colours."""
  from app.theme import migrate_retired_default_palette

  path = _write_theme(tmp_path, _SAVED_DARK)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == _SAVED_DARK.replace(
    "--bg: #0d0d0d", "--bg: #000000")


# A `;`, `{`, `}`, `)` or `]` inside a value's (), [] or {} is value text, not
# a declaration terminator or nested rule. The parser first tracked only brace
# depth inside a custom property value (so `color-mix(in srgb, red; blue)` was
# split at the inner `;`), then counted () and [] on a SEPARATE model from the
# braces -- which desynced: a `{` opened inside `()` went untracked, so `fn({a)`
# let the `)` "close" with the `{` still open and the rest of the file leaked
# out as structure. The fix tracks (), [] and value {} on ONE matched stack.
# These pin the parser contract and the migration's byte-safety on the
# originally reported bracket/paren inputs, on the cross-kind desync, on
# mismatched/stray/unbalanced delimiters, and on valid nested values, and
# confirm a genuine default still migrates beside them.
_DARK_HEAD = (":root {\n  --bg: #0d0d0d;\n  --surface: #171717;\n"
              "  --surface-2: #212121;\n")


def test_a_semicolon_inside_parentheses_is_not_a_declaration_boundary():
  """A `;` inside `()` stays in the value: the declaration is read whole and
  the scanner resolves the one custom property, not two broken fragments."""
  from app.theme import scan_root_declarations, _parse_css

  css = (":root {\n  --bg: #0d0d0d;\n  --chip: color-mix(in srgb, red; blue);\n"
         "  --list: var(--a, fn(1; 2));\n  --accent: #00ffff;\n}\n")
  nodes, exact = _parse_css(css)
  assert exact and [n.head for n in nodes] == [":root"]
  assert scan_root_declarations(css) == {
    "--bg": "#0d0d0d", "--chip": "color-mix(in srgb, red; blue)",
    "--list": "var(--a, fn(1; 2))", "--accent": "#00ffff"}


def test_a_semicolon_inside_brackets_is_not_a_declaration_boundary():
  """The same guard covers `[]`, including `()`/`[]` nested together."""
  from app.theme import scan_root_declarations, _parse_css

  css = ":root { --bg: #ffffff; --sel: fn([a; b], (c; d)); --bar: 1px; }\n"
  _nodes, exact = _parse_css(css)
  assert exact
  assert scan_root_declarations(css) == {
    "--bg": "#ffffff", "--sel": "fn([a; b], (c; d))", "--bar": "1px"}


def test_one_matched_stack_tracks_every_bracket_kind_together():
  """A single matched stack across (), [] and value {}, not independent
  per-kind models: a `{` opened inside `()` must close before that `)`. A
  closer that does not match the innermost opener (`[a)` or `fn({a)`), a stray
  closer (`fn(a))`), or any bracket left open makes the parse inexact, so the
  ambiguous input is refused rather than split on a `;` that leaked past a
  closer the other model never saw. Valid nested values and balanced selectors
  stay exact."""
  from app.theme import _parse_css

  for bad in (":root { --x: [a); b]; --bg: #0d0d0d; }\n",   # ] vs ) mismatch
              ":root { --x: (a; b]; }\n",                     # ) vs ] mismatch
              ":root { --x: fn({a); --text: #ececec; }",      # { still open at )
              ":root { --x: fn(a)) ; --bg: #000; }\n",        # stray closer
              ":root { --x: fn(a; --bg: #0d0d0d; }\n"):       # unclosed (
    assert _parse_css(bad)[1] is False, bad
  for good in (":root { --x: fn({a; b}); --y: 1; }\n",        # {} nested in ()
               ":root { --x: calc(fn[{a; b}]); --y: 1; }\n",  # all three nested
               "a:not(.x) { color: red; }\n:root { --bg: #000; }\n",
               "a[data-x='y'] { color: red; }\n:root { --bg: #000; }\n"):
    assert _parse_css(good)[1] is True, good


def test_a_parenthesised_semicolon_value_keeps_whole_while_a_default_migrates(tmp_path):
  """Regression: the inner `;` of a function or bracket value must not be read
  as a second `--bg` declaration -- a false duplicate that would hide the
  genuine dark page default and skip the migration. The default still moves to
  black and the parenthesised/bracketed value survives byte-for-byte."""
  from app.theme import migrate_retired_default_palette

  # A function value, a bracket value, and a {} block nested inside a function
  # value (the cross-kind case) -- each kept byte-for-byte while --bg migrates.
  for value in ("fn(a; --bg: #999999)", "fn([a; b], (c; d))", "fn({a; b}, [c; d])"):
    css = _DARK_HEAD + f"  --note: {value};\n}}\n"
    path = _write_theme(tmp_path, css)
    assert migrate_retired_default_palette(str(tmp_path)) is True, value
    assert path.read_text(encoding="utf-8") == css.replace(
      "--bg: #0d0d0d", "--bg: #000000"), value
    for p in (tmp_path / "shared").glob("theme.css.bak-*"):
      p.unlink()
    path.unlink()


def test_a_palette_only_inside_a_value_or_malformed_css_never_migrates(tmp_path):
  """Regression + no-backup: a retired palette that appears only inside a
  function value is value text, and malformed delimiters are ambiguous -- both
  leave the file byte-for-byte alone and write NO snapshot.

  Two independent delimiter models desynced: a `{` opened inside `()` went
  untracked, so `fn({a)` let the `)` close with the `{` still open and the
  rest of the rule leaked out as real declarations -- `--text: #ececec` was
  then rewritten to #f5f5f5 inside the owner's value, with a theme.css.bak-*
  left behind. With one matched stack that value is unterminated (inexact), the
  palette-in-value holds no declarations, and the mismatched/stray/unclosed
  cases are inexact too, so the migration is a pure no-op."""
  from app.theme import migrate_retired_default_palette

  cases = (
    # whole dark set only inside one function value: not a top-level default
    ":root {\n  --wrap: fn(x; --bg: #0d0d0d; --surface: #171717;"
    " --surface-2: #212121; );\n}\n",
    # cross-kind desync: a `{` opened inside `()` that never closes before `)`
    ":root { --bg: #0d0d0d; --surface: #171717; --surface-2: #212121; "
    "--payload: fn({a); --text: #ececec; tail; }",
    _DARK_HEAD + "  --x: [a); b];\n}\n",       # mismatched ] vs )
    _DARK_HEAD + "  --x: fn(a)) ;\n}\n",        # stray closer
    _DARK_HEAD + "  --x: fn(a; --bg: #000;\n}\n",  # unclosed (
  )
  for css in cases:
    path = _write_theme(tmp_path, css)
    assert migrate_retired_default_palette(str(tmp_path)) is False, css
    assert path.read_text(encoding="utf-8") == css, css
    assert list((tmp_path / "shared").glob("theme.css.bak-*")) == [], css
    path.unlink()


def test_migrate_theme_surface2_preserves_crlf_line_endings_byte_for_byte(tmp_path):
  """Regression: the --surface2 rename must not normalise newlines either. A
  CRLF file carrying the legacy token would otherwise be read with
  universal-newline translation and rewritten LF-only, flattening every line
  ending the rename never meant to touch. Compared on raw bytes."""
  from app.theme import migrate_theme_surface2_token

  shared = tmp_path / "shared"
  shared.mkdir(exist_ok=True)
  path = shared / "theme.css"
  crlf = (":root {\r\n  --surface2: #2b2b33;\r\n}\r\n"
          ".panel { background: var(--surface2); }\r\n")
  path.write_bytes(crlf.encode("utf-8"))
  assert migrate_theme_surface2_token(str(tmp_path)) is True
  assert path.read_bytes() == crlf.replace(
    "--surface2", "--surface-2").encode("utf-8")
  raw = path.read_bytes()
  assert raw.count(b"\n") == raw.count(b"\r\n")


def test_combined_startup_migration_preserves_crlf_through_both_steps(tmp_path):
  """The boot pipeline runs the --surface2 rename and then the retired-palette
  move over the same file (`startup._migrate_saved_theme`). A CRLF file that
  needs BOTH must come out with both applied and every CRLF intact -- no step
  may flatten the newlines the other preserved."""
  import logging
  import types

  from app.startup import _migrate_saved_theme

  shared = tmp_path / "shared"
  shared.mkdir(exist_ok=True)
  path = shared / "theme.css"
  # Legacy --surface2 token AND the retired dark page palette, so both steps fire.
  crlf = (":root {\r\n  color-scheme: dark;\r\n  --bg: #0d0d0d;\r\n"
          "  --surface: #171717;\r\n  --surface2: #212121;\r\n}\r\n")
  path.write_bytes(crlf.encode("utf-8"))

  context = types.SimpleNamespace(
    settings=types.SimpleNamespace(data_dir=str(tmp_path)),
    logger=logging.getLogger("test_combined_startup_migration"),
  )
  _migrate_saved_theme(context)

  # After the rename, --surface-2 holds the retired default, which then moves:
  # --surface2 -> --surface-2 (step 1), then --bg #0d0d0d -> #000000 (step 2).
  expected = crlf.replace("--surface2", "--surface-2").replace(
    "--bg: #0d0d0d", "--bg: #000000")
  assert path.read_bytes() == expected.encode("utf-8")
  raw = path.read_bytes()
  assert raw.count(b"\n") == raw.count(b"\r\n")


def test_combined_startup_migrates_leading_utf8_bom_and_restores_exact_snapshot(
    tmp_path, monkeypatch):
  """The file signature is not part of the :root selector. Both boot steps
  must run without shifting source spans or normalising the owner's bytes."""
  import logging
  import types

  from app.startup import _migrate_saved_theme

  shared = tmp_path / "shared"
  shared.mkdir()
  path = shared / "theme.css"
  original = ("\ufeff:root {\r\n  --bg: #0d0d0d;\r\n  --surface: #171717;\r\n"
              "  --surface2: #212121;\r\n  --text: #ececec;\r\n}\r\n")
  path.write_bytes(original.encode("utf-8"))
  seconds = iter((1000, 1001))
  monkeypatch.setattr("app.theme.time", types.SimpleNamespace(time=lambda: next(seconds)))
  context = types.SimpleNamespace(
    settings=types.SimpleNamespace(data_dir=str(tmp_path)),
    logger=logging.getLogger("test_bom_startup_migration"),
  )
  _migrate_saved_theme(context)
  after_rename = original.replace("--surface2", "--surface-2")
  expected = (after_rename.replace("--bg: #0d0d0d", "--bg: #000000")
              .replace("--text: #ececec", "--text: #f5f5f5"))
  assert path.read_bytes() == expected.encode("utf-8")
  assert (shared / "theme.css.bak-1001").read_bytes() == after_rename.encode("utf-8")
  assert (shared / "theme.css.bak-1000").read_bytes() == original.encode("utf-8")
  backups = {p.name: p.read_bytes() for p in shared.glob("theme.css.bak-*")}
  _migrate_saved_theme(context)  # restart: no write and no new snapshot
  assert path.read_bytes() == expected.encode("utf-8")
  assert {p.name: p.read_bytes() for p in shared.glob("theme.css.bak-*")} == backups


def test_bom_migration_serves_owner_accent_and_toggle_in_chromium(tmp_path, monkeypatch):
  """The saved signature survives, but effective CSS is a Unicode string
  assigned to style.textContent, where a leading FEFF is not a file BOM."""
  import logging
  import shutil
  import types

  from app.startup import _migrate_saved_theme
  from app.theme import load_effective_theme, set_theme_mode

  chromium = os.environ.get("CHROMIUM_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
  if not chromium:
    pytest.skip("Chromium unavailable (set CHROMIUM_BIN to run computed-style regression)")

  shared = tmp_path / "shared"
  shared.mkdir()
  path = shared / "theme.css"
  original = ("\ufeff:root {\r\n  --bg: #0d0d0d;\r\n  --surface: #171717;\r\n"
              "  --surface2: #212121;\r\n  --text: #ececec;\r\n"
              "  --accent: #ff00aa;\r\n}\r\n"
              ".badge { content: '\ufeff'; }\r\n")
  path.write_bytes(original.encode("utf-8"))
  seconds = iter((1000, 1001, 1002, 1003))
  monkeypatch.setattr("app.theme.time", types.SimpleNamespace(time=lambda: next(seconds)))
  context = types.SimpleNamespace(
    settings=types.SimpleNamespace(data_dir=str(tmp_path)),
    logger=logging.getLogger("test_bom_browser_migration"),
  )
  _migrate_saved_theme(context)
  expected = (original.replace("--surface2", "--surface-2")
              .replace("--bg: #0d0d0d", "--bg: #000000")
              .replace("--text: #ececec", "--text: #f5f5f5"))
  assert path.read_bytes() == expected.encode("utf-8")
  assert (shared / "theme.css.bak-1000").read_bytes() == original.encode("utf-8")
  assert (shared / "theme.css.bak-1001").read_bytes() == original.replace(
    "--surface2", "--surface-2").encode("utf-8")

  def effective_css():
    css = load_effective_theme(str(tmp_path)).css
    assert not css.startswith("\ufeff")
    assert css.count("\ufeff") == 1  # owner's interior string remains
    return css

  # Each state's effective CSS is kept, and all are read in one Chromium launch.
  dark_css = effective_css()
  assert set_theme_mode(str(tmp_path), "light") is True
  assert (shared / "theme.css.bak-1002").read_bytes() == expected.encode("utf-8")
  assert path.read_bytes().count(b"\xef\xbb\xbf") == 2
  light_css = effective_css()
  assert set_theme_mode(str(tmp_path), "dark") is True
  assert path.read_bytes().count(b"\xef\xbb\xbf") == 2
  dark_again_css = effective_css()
  snapshots = {p.name: p.read_bytes() for p in shared.glob("theme.css.bak-*")}
  _migrate_saved_theme(context)  # restart leaves saved bytes and snapshots alone
  assert {p.name: p.read_bytes() for p in shared.glob("theme.css.bak-*")} == snapshots
  restarted_css = effective_css()

  dark, light, dark_again, restarted = _chromium_probe_each_stylesheet(
    chromium, tmp_path / "computed.html", [dark_css, light_css, dark_again_css, restarted_css],
    "(document,getComputedStyle)=>{"
    "document.body.style.cssText='color:var(--accent-text);background:var(--bg)';"
    "const badge=document.createElement('span');"
    "badge.style.background='var(--accent-fill)';document.body.append(badge);"
    "let s=getComputedStyle(document.documentElement),b=getComputedStyle(document.body);"
    "const paintFill=getComputedStyle(badge).backgroundColor;"
    "return {accent:s.getPropertyValue('--accent').trim(),"
    "bg:s.getPropertyValue('--bg').trim(),text:s.getPropertyValue('--accent-text').trim(),"
    "fill:s.getPropertyValue('--accent-fill').trim(),"
    "paintText:b.color,paintBg:b.backgroundColor,"
    "paintFill,scheme:s.colorScheme};}",
  )
  assert dark["accent"] == "#ff00aa"
  assert dark["bg"] == "#000000"
  assert dark["text"] and dark["paintText"] != "rgb(0, 0, 0)"
  assert dark["paintBg"] == "rgb(0, 0, 0)"
  assert dark["fill"] and dark["paintFill"] != "rgba(0, 0, 0, 0)"
  assert dark["scheme"] == "normal"
  assert light["accent"] == "#ff00aa"
  assert light["bg"] == "#ffffff"
  assert light["text"] and light["paintText"] != "rgb(0, 0, 0)"
  assert light["paintBg"] == "rgb(255, 255, 255)"
  assert light["fill"] and light["paintFill"] != "rgba(0, 0, 0, 0)"
  assert light["scheme"] == "light"
  assert dark_again["accent"] == "#ff00aa"
  assert restarted["bg"] == "#000000"


def test_rootless_signed_theme_preview_save_reload_restart_and_chromium(tmp_path, monkeypatch):
  """The disk signature is not a selector prefix or an interior CSS token."""
  import json
  import shutil
  import types

  from app import theme

  chromium = os.environ.get("CHROMIUM_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
  if not chromium:
    pytest.skip("Chromium unavailable (set CHROMIUM_BIN)")
  shared = tmp_path / "shared"
  shared.mkdir()
  path = shared / "theme.css"
  source = "\ufeff.badge { color: #123456; content: '\ufeff'; }\n"
  path.write_bytes(source.encode())
  seconds = iter((1000, 1001))
  monkeypatch.setattr(theme, "time", types.SimpleNamespace(time=lambda: next(seconds)))

  def computed(css):
    assert not css.startswith("\ufeff") and css.count("\ufeff") == 1
    page = tmp_path / "rootless.html"
    page.write_text(
      "<!doctype html><meta charset=utf-8><body>"
      "<span class=badge>badge</span><script>document.addEventListener('DOMContentLoaded',()=>{"
      "const style=document.createElement('style');"
      f"style.textContent={json.dumps(css)};document.head.append(style);"
      "const root=getComputedStyle(document.documentElement);"
      "const badge=getComputedStyle(document.querySelector('.badge'));"
      "document.body.textContent=JSON.stringify({"
      "bg:root.getPropertyValue('--bg').trim(),"
      "text:root.getPropertyValue('--text').trim(),"
      "accent:root.getPropertyValue('--accent').trim(),"
      "badge:badge.color})"
      "})</script>", encoding="utf-8")
    return _chromium_dump_dom(chromium, page)

  data_dir = str(tmp_path)
  dark = computed(theme.load_effective_theme(data_dir).css)
  assert dark == {"bg": "#000000", "text": "#f5f5f5", "accent": "#8b6cf7",
                  "badge": "rgb(18, 52, 86)"}
  preview = theme.theme_with_toggle(data_dir)["toggle"]
  assert preview["mode"] == "light"
  light = computed(preview["css"])
  assert light == {"bg": "#ffffff", "text": "#1c1b1a", "accent": "#8b6cf7",
                   "badge": "rgb(18, 52, 86)"}
  for mode, expected in (("light", light), ("dark", dark)):
    assert theme.set_theme_mode(data_dir, mode)
    saved = path.read_bytes()
    assert saved.startswith(b"\xef\xbb\xbf") and saved.count(b"\xef\xbb\xbf") == 2
    assert saved.decode().count("\ufeff") == 2
    assert computed(theme.load_effective_theme(data_dir).css) == expected
    theme._EFFECTIVE_THEME_MEMO.clear()  # process restart with the saved file
    assert computed(theme.load_effective_theme(data_dir).css) == expected
  assert (shared / "theme.css.bak-1000").read_bytes() == source.encode()
  assert (shared / "theme.css.bak-1001").read_bytes().startswith(b"\xef\xbb\xbf")


def test_interior_feff_is_not_treated_as_a_file_signature(tmp_path):
  from app.theme import migrate_retired_default_palette

  path = _write_theme(tmp_path, " \ufeff" + _SAVED_DARK)
  original = path.read_bytes()
  assert migrate_retired_default_palette(str(tmp_path)) is False
  assert path.read_bytes() == original
  assert list((tmp_path / "shared").glob("theme.css.bak-*")) == []


def test_space_before_feff_never_becomes_a_signature_on_serve_preview_or_save(tmp_path):
  """Only byte-zero FEFF is a signature; trimming the file before parsing
  incorrectly promoted an interior selector character to one."""
  from app import theme

  path = _write_theme(tmp_path, " \ufeff:root {--accent:#ff00aa};\n")
  source = path.read_bytes()
  data_dir = str(tmp_path)

  served = theme.load_effective_theme(data_dir).css
  assert " \ufeff:root {--accent:#ff00aa}" in served
  assert theme._scan_theme_css(served)[0].get("--accent") is None
  preview = theme.theme_with_toggle(data_dir)["toggle"]
  assert preview["mode"] == "light"
  assert theme._scan_theme_css(preview["css"])[0].get("--accent") is None
  assert path.read_bytes() == source

  assert theme.set_theme_mode(data_dir, "light")
  saved = path.read_bytes()
  assert not saved.startswith(b"\xef\xbb\xbf")
  assert saved.count(b"\xef\xbb\xbf") == 1
  assert theme._scan_theme_css(theme.load_effective_theme(data_dir).css)[0].get("--accent") is None
  theme._EFFECTIVE_THEME_MEMO.clear()  # simulated restart
  assert theme._scan_theme_css(theme.load_effective_theme(data_dir).css)[0].get("--accent") is None
  assert theme.set_theme_mode(data_dir, "dark")
  assert not path.read_bytes().startswith(b"\xef\xbb\xbf")


def test_signature_source_and_raw_inline_feff_are_distinct(tmp_path):
  from app import theme

  data_dir = str(tmp_path)
  path = _write_theme(tmp_path, "\ufeff\ufeff:root {--accent:#ff00aa}\n")
  assert theme.get_theme_css(data_dir).count("\ufeff") == 1
  assert theme._scan_theme_css(theme.get_theme_css(data_dir))[0].get("--accent") is None
  assert theme._served_theme(" \ufeff:root {--accent:#ff00aa}")["css"].count("\ufeff") == 1
  assert path.read_bytes().startswith(b"\xef\xbb\xbf\xef\xbb\xbf")

  path.write_text("  \n", encoding="utf-8")
  assert theme.get_theme_css(data_dir) == theme.DEFAULT_THEME
  path.unlink()
  assert theme.get_theme_css(data_dir) == theme.DEFAULT_THEME


@pytest.mark.parametrize("source, expected_accent, signature_count", [
  ("\u00a0:root {--accent:#ff00aa}\n", None, 0),
  ("\ufeff\ufeff:root {--accent:#ff00aa}\n", None, 2),
  ("\ufeff:root {--accent:#ff00aa}\n", "#ff00aa", 1),
  (":root {--accent:#ff00aa}\n", "#ff00aa", 0),
  ("\ufeff \t\r\n", "#8b6cf7", 0),
])
def test_file_source_preview_save_reload_agree(
    tmp_path, source, expected_accent, signature_count):
  """The preview and writer toggle the same source, not generated inline CSS.

  NBSP and the second FEFF are selector content; only a file-leading FEFF is
  a signature. Empty CSS whitespace (after an optional signature) falls back.
  """
  from app import theme

  path = _write_theme(tmp_path, source)
  data_dir = str(tmp_path)
  before = path.read_bytes()
  preview = theme.theme_with_toggle(data_dir)["toggle"]
  assert path.read_bytes() == before
  assert theme.set_theme_mode(data_dir, "light")
  assert path.read_bytes().count(b"\xef\xbb\xbf") == signature_count
  theme._EFFECTIVE_THEME_MEMO.clear()
  loaded = theme.load_effective_theme(data_dir)
  assert (loaded.css, loaded.bg, loaded.mode) == (
    preview["css"], preview["bg"], preview["mode"])
  assert theme._scan_theme_css(loaded.css)[0].get("--accent") == expected_accent


def test_toggle_preserves_non_css_whitespace_around_rules():
  from app import theme

  source = "\u00a0.a { color: red } :root { --accent: #ff00aa }\u00a0"
  toggled = theme.toggled_theme_css(source, "dark", "light")
  assert "\u00a0.a { color: red }" in toggled
  assert toggled.endswith("}\n\n\u00a0\n")


def test_space_before_feff_file_backed_chromium_parity(tmp_path):
  """Browser paint agrees with the untrimmed disk source across a switch."""
  import json
  import shutil

  from app import theme

  chromium = os.environ.get("CHROMIUM_BIN") or shutil.which("chromium")
  if not chromium:
    pytest.skip("Chromium unavailable (set CHROMIUM_BIN)")

  def paint(css):
    page = tmp_path / "paint.html"
    page.write_text(
      "<!doctype html><meta charset=utf-8><body><script>"
      "document.addEventListener('DOMContentLoaded',()=>{"
      "const style=document.createElement('style');"
      f"style.textContent={json.dumps(css)};document.head.append(style);"
      "document.body.textContent=JSON.stringify({"
      "accent:getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()"
      "})})</script>", encoding="utf-8")
    return _chromium_dump_dom(chromium, page)["accent"]

  path = _write_theme(tmp_path, " \ufeff:root {--accent:#ff00aa};\n")
  data_dir = str(tmp_path)
  assert paint(theme.get_theme_css(data_dir)) == "#8b6cf7"
  assert paint(theme.theme_with_toggle(data_dir)["toggle"]["css"]) == "#8b6cf7"
  assert theme.set_theme_mode(data_dir, "light")
  assert not path.read_bytes().startswith(b"\xef\xbb\xbf")
  assert paint(theme.get_theme_css(data_dir)) == "#8b6cf7"
  theme._EFFECTIVE_THEME_MEMO.clear()
  assert paint(theme.get_theme_css(data_dir)) == "#8b6cf7"

  # Genuine disk signature and ordinary selector are positive controls.
  path.write_bytes(b"\xef\xbb\xbf:root {--accent:#ff00aa}\n")
  assert paint(theme.get_theme_css(data_dir)) == "#ff00aa"
  path.write_bytes(b"\xef\xbb\xbf\xef\xbb\xbf:root {--accent:#ff00aa}\n")
  assert paint(theme.get_theme_css(data_dir)) == "#8b6cf7"
  # A second FEFF is content, even after the saved signature is removed.
  assert theme.set_theme_mode(data_dir, "dark")
  assert path.read_bytes().startswith(b"\xef\xbb\xbf")
  assert path.read_bytes().count(b"\xef\xbb\xbf") == 2
  assert paint(theme.get_theme_css(data_dir)) == "#8b6cf7"
  path.write_text(":root {--accent:#ff00aa}\n", encoding="utf-8")
  assert paint(theme.get_theme_css(data_dir)) == "#ff00aa"
  # The raw inline form never had a disk signature to peel.
  assert paint(theme._served_theme(" \ufeff:root {--accent:#ff00aa}")["css"]) == "#8b6cf7"


def test_feff_selector_boundary_and_generated_prefix_in_chromium(tmp_path):
  """The switch and generated-layer cleanup cannot turn selector content
  into a file signature. Ordinary selectors and a real BOM remain controls."""
  import shutil

  from app import theme

  chromium = os.environ.get("CHROMIUM_BIN") or shutil.which("chromium")
  if not chromium:
    pytest.skip("Chromium unavailable (set CHROMIUM_BIN)")

  # Every stylesheet the steps below produce is collected with the colour its
  # badge must have, then all are read in one Chromium launch.
  checks = []

  def color_is(css, expected, label):
    checks.append((css, expected, label))

  path = tmp_path / "shared" / "theme.css"
  path.parent.mkdir()
  cases = [
    (" \ufeff.badge { color: red }\n:root { --accent: #ff00aa }", False),
    ("\u00a0.badge { color: red }\n:root { --accent: #ff00aa }", False),
    ("\ufeff\ufeff.badge { color: red }\n:root { --accent: #ff00aa }", False),
    ("\ufeff.badge { color: red }\n:root { --accent: #ff00aa }", True),
    (".badge { color: red }\n:root { --accent: #ff00aa }", True),
  ]
  for source, active in cases:
    path.write_bytes(source.encode("utf-8"))
    theme._EFFECTIVE_THEME_MEMO.clear()
    expected = "rgb(255, 0, 0)" if active else "rgb(0, 0, 0)"
    color_is(theme.get_theme_css(str(tmp_path)), expected, (source, "served"))
    preview = theme.theme_with_toggle(str(tmp_path))["toggle"]["css"]
    color_is(preview, expected, (source, "toggle preview"))
    assert theme.set_theme_mode(str(tmp_path), "light")
    color_is(theme.get_theme_css(str(tmp_path)), expected, (source, "light"))
    theme._EFFECTIVE_THEME_MEMO.clear()
    color_is(theme.get_theme_css(str(tmp_path)), expected, (source, "light, reloaded"))
    assert theme.set_theme_mode(str(tmp_path), "dark")

  # This is not a disk signature: dropping an old generated layer statement
  # from a caller's CSS must leave the following FEFF inside the stylesheet.
  prefixed = "@layer mobius-defaults;\n\ufeff.badge { color: red }\n:root {}"
  color_is(theme._ensure_core_vars(prefixed), "rgb(0, 0, 0)", "generated prefix")
  toggled = theme.toggled_theme_css(prefixed, "dark", "light")
  assert not toggled.startswith("\ufeff")
  color_is(theme._ensure_core_vars(toggled), "rgb(0, 0, 0)", "generated prefix, toggled")

  colors = _chromium_probe_each_stylesheet(
    chromium, tmp_path / "badge.html", [css for css, _, _ in checks],
    "(document,getComputedStyle)=>{const badge=document.createElement('div');badge.className='badge';"
    "badge.textContent='badge';document.body.append(badge);return getComputedStyle(badge).color;}",
  )
  assert [(label, got) for (_, _, label), got in zip(checks, colors)] == [
    (label, expected) for _, expected, label in checks]


def test_theme_source_preserves_line_endings_on_mode_switch(tmp_path):
  from app import theme

  path = _write_theme(tmp_path, " \ufeff.badge { color: red }\r\n:root { --accent: #ff00aa }\r\n")
  assert "\r\n" in theme._theme_source(str(tmp_path))
  assert theme.set_theme_mode(str(tmp_path), "light")
  assert not path.read_bytes().startswith(b"\xef\xbb\xbf")
  assert b" \xef\xbb\xbf.badge" in path.read_bytes()


@pytest.mark.parametrize("snapshot_seconds", [(1000, 1000), (1000, 1001)])
def test_combined_startup_migration_accepts_escaped_crlf_string(
    tmp_path, monkeypatch, snapshot_seconds):
  """A string continuation consumes CRLF as one CSS newline, without changing
  either byte or losing the old dark page/text migration after the rename.
  Both writes may share a backup name or land in consecutive seconds."""
  import logging
  import types

  from app.startup import _migrate_saved_theme
  from app.theme import _lex_theme_css, _parse_css, migrate_retired_default_palette

  shared = tmp_path / "shared"
  shared.mkdir()
  path = shared / "theme.css"
  css = (":root {\r\n  --bg: #0d0d0d;\r\n  --surface: #171717;\r\n"
         "  --surface2: #212121;\r\n  --text: #ececec;\r\n"
         "  --note: \"before\\\r\nafter;{still text}\";\r\n}\r\n")
  path.write_bytes(css.encode())
  text, mask, exact = _lex_theme_css(css)
  assert exact and len(text) == len(mask) == len(css)
  assert _parse_css(css.replace("--surface2", "--surface-2"))[1]
  seconds = iter(snapshot_seconds)
  monkeypatch.setattr("app.theme.time", types.SimpleNamespace(time=lambda: next(seconds)))
  context = types.SimpleNamespace(
    settings=types.SimpleNamespace(data_dir=str(tmp_path)),
    logger=logging.getLogger("test_escaped_crlf_startup_migration"),
  )
  _migrate_saved_theme(context)
  expected = (css.replace("--surface2", "--surface-2")
              .replace("--bg: #0d0d0d", "--bg: #000000")
              .replace("--text: #ececec", "--text: #f5f5f5"))
  assert path.read_bytes() == expected.encode()
  assert path.read_bytes().count(b"\n") == path.read_bytes().count(b"\r\n")
  backups = {backup.name: backup.read_bytes()
             for backup in shared.glob("theme.css.bak-*")}
  assert backups[f"theme.css.bak-{snapshot_seconds[1]}"] == (
    css.replace("--surface2", "--surface-2").encode())
  if snapshot_seconds[0] != snapshot_seconds[1]:
    assert backups[f"theme.css.bak-{snapshot_seconds[0]}"] == css.encode()
  assert migrate_retired_default_palette(str(tmp_path)) is False
  assert path.read_bytes() == expected.encode()
  assert {backup.name: backup.read_bytes()
          for backup in shared.glob("theme.css.bak-*")} == backups


@pytest.mark.parametrize("newline", ["\n", "\r", "\f", "\r\n"])
def test_escaped_css_newline_in_string_is_valid_and_offset_preserving(newline):
  from app.theme import _lex_theme_css, _parse_css

  css = ':root { --note: "before\\' + newline + 'after;{text}"; --bg: #000000; }'
  text, mask, exact = _lex_theme_css(css)
  assert text == css and exact and len(mask) == len(css)
  assert _parse_css(css)[1]


@pytest.mark.parametrize("newline", ["\n", "\r", "\f", "\r\n"])
def test_bare_css_newline_in_string_still_refuses_migration(tmp_path, newline):
  from app.theme import _parse_css, migrate_retired_default_palette

  css = (':root { --bg: #0d0d0d; --surface: #171717; '
         '--surface-2: #212121; --note: "before' + newline + 'after"; }')
  path = _write_theme(tmp_path, css)
  assert not _parse_css(css)[1]
  assert migrate_retired_default_palette(str(tmp_path)) is False
  assert path.read_bytes() == css.encode()
  assert list(path.parent.glob("theme.css.bak-*")) == []


@pytest.mark.parametrize("newline", ["\n", "\r", "\f", "\r\n"])
def test_newline_after_backslash_is_not_an_identifier_or_url_escape(newline):
  from app.theme import _consume_escape, _scan_unquoted_url

  escaped = "\\" + newline + "x"
  assert _consume_escape(escaped, 0, len(escaped)) is None
  url = "a" + escaped + ")"
  assert not _scan_unquoted_url(url, 0, len(url))[1]


def test_quoted_string_trailing_backslash_at_eof_keeps_mask_length_and_no_write(tmp_path):
  from app.theme import _lex_theme_css, _parse_css, migrate_retired_default_palette

  css = (':root { --bg: #0d0d0d; --surface: #171717; '
         '--surface-2: #212121; --note: "' + "\\")
  text, mask, exact = _lex_theme_css(css)
  assert text == css and len(text) == len(mask) == len(css)
  assert not exact and not _parse_css(css)[1]
  path = _write_theme(tmp_path, css)
  assert migrate_retired_default_palette(str(tmp_path)) is False
  assert path.read_bytes() == css.encode()
  assert list(path.parent.glob("theme.css.bak-*")) == []


# =============================================================
# url() TOKEN BOUNDARY (core #2386)
# =============================================================
# `url` only opens a url() token when it is its own identifier. A longer name
# ending in `url` -- `--asset-url(var(--path))` -- is a function call on that
# custom property, not a url() token: its `(` is structural and its contents
# are ordinary value syntax. The shared lexer used to match `url(` anywhere,
# neutralising the call's bytes and unbalancing the mask's parentheses, so the
# parse turned inexact and the mode preview, switch and role scan all fell
# back to defaults on a theme the base had accepted. These controls pin the
# fix across the preview/switch, save and migration surfaces, and confirm a
# genuine url() token (even mixed-delimiter, with an escaped `)`) still
# suppresses its contents.

# A :root declaration whose value is a function call on a `-url`-suffixed
# custom property -- the construct the base accepted but the candidate broke.
_URL_SUFFIX_DECL = "  --asset: --asset-url(var(--path));\n"


def test_lexer_url_suffix_name_is_not_a_url_token_but_a_real_url_is():
  """The lexer must open a url() token only when `url` is its own identifier.
  A `-url(` suffix stays structural (its parens balance, nothing neutralised),
  while a genuine `url(...)` -- here with an escaped `)` and a `;` inside --
  is still one token whose contents are masked out."""
  from app.theme import _lex_theme_css, _parse_css

  suffix = ":root {\n" + _URL_SUFFIX_DECL + "  --bg: #000000;\n}\n"
  _text, mask, ok = _lex_theme_css(suffix)
  assert ok and _parse_css(suffix)[1] is True
  # The call's own bytes survive in the mask: nothing was neutralised to 'x'.
  assert "--asset-url(var(--path))" in mask

  genuine = ':root {\n  --bg: #000000;\n  background: url(a\\);b.png);\n}\n'
  _t2, m2, ok2 = _lex_theme_css(genuine)
  assert ok2 and _parse_css(genuine)[1] is True
  # The url() contents are neutralised to 'x': the token spans from `url(` to
  # the first UNescaped `)`, so the escaped `)` and the `;` inside never read
  # as structure (the real page bytes are still in the lexer's text output).
  open_at = m2.index("url(") + 4
  close_at = m2.index(")", open_at)
  assert m2[open_at:close_at] == "x" * (close_at - open_at)
  assert "a\\);b.png" in _lex_theme_css(genuine)[0]


@pytest.mark.parametrize("value", [
  # `url` is spelled into a longer identifier by an escape, so the WHOLE
  # decoded name is `--asset-url`/`--asset!url`/`--asset url`, not `url`: a
  # function call on that custom property, its parens balanced.
  r"--asset\2d url(var(--path))",   # hex escape -> `-`, one trailing space eaten
  r"--asset\!url(var(--path))",     # identity escape of `!`
  r"--asset\ url(var(--path))",     # identity escape of a space
])
def test_an_escaped_spelling_of_a_longer_name_is_not_a_url_token(value):
  """Recognition happens at CSS identifier consumption: the escape is decoded
  and the whole name compared to `url`, so a `-url`/`!url`/` url` tail spelled
  with an escape stays a custom-property function call. Its `(` is structural,
  so the parse stays exact and the switch can rewrite the file."""
  from app.theme import _parse_css, scan_root_declarations, toggled_theme_css

  css = ":root {\n  --bg: #000000;\n  --asset: " + value + ";\n}\n"
  assert _parse_css(css)[1] is True
  assert scan_root_declarations(css) is not None
  # The switch rewrites rather than refusing, and the declaration survives.
  assert value in toggled_theme_css(css, "dark", "light")


def test_a_hex_escaped_url_identifier_is_a_genuine_url_token():
  """The decode runs the other way too: `\\75 rl(` is `url(` once the hex
  escape resolves, so it IS a url() token. Its unquoted contents -- here a `]`
  and a `;` -- are neutralised, so they never read as structure and the parse
  stays exact. On the old literal-byte matcher this url() went unrecognised and
  its delimiters broke the parse."""
  from app.theme import _lex_theme_css, _parse_css

  css = ":root {\n  --bg: #000000;\n  background: \\75 rl(a];b);\n}\n"
  text, mask, ok = _lex_theme_css(css)
  assert ok and _parse_css(css)[1] is True
  # The `]` and `;` inside the decoded url() are masked out.
  open_paren = mask.index("(", mask.index("rl"))
  close_paren = mask.index(")", open_paren)
  assert ";" not in mask[open_paren:close_paren]
  assert "]" not in mask[open_paren:close_paren]
  # Byte preservation: the lexer's text reproduces every source byte.
  assert len(text) == len(css) == len(mask)
  assert "\\75 rl(a];b)" in text


def test_one_vs_two_spaces_after_a_hex_escape_split_the_identifier():
  """A hex escape eats exactly ONE trailing whitespace. With one space,
  `--asset\\2d url` decodes to the single name `--asset-url` (a balanced
  function call). With two spaces the escape eats one, the other ends the
  name at `--asset-`, and `url(` begins a SEPARATE token -- so a clean
  `url(foo.png)` is a real url() token, while a nested-paren `url(var(--x))`
  is a CSS bad-url that is conservatively refused with the bytes left alone."""
  from app.theme import _parse_css

  one = ":root { --bg:#000000; --a: --asset\\2d url(var(--path)); }"
  assert _parse_css(one)[1] is True  # single name --asset-url, parens balance

  two_clean = ":root { --bg:#000000; --a: --asset\\2d  url(foo.png); }"
  assert _parse_css(two_clean)[1] is True  # --asset- then a real url() token

  two_nested = ":root { --bg:#000000; --a: --asset\\2d  url(var(--path)); }"
  # A separate url() whose unquoted content has a `(` is a bad-url: refuse.
  assert _parse_css(two_nested)[1] is False


def test_an_escaped_structural_byte_in_a_name_is_not_read_as_structure():
  """An identity escape can spell a structural byte -- `\\7b` is `{`, `\\3b`
  is `;` -- whose RAW bytes must never read as a rule or a declaration
  terminator. The lexer neutralises every escape in a name, so a `:root` with
  such a name parses as one rule with its declarations intact."""
  from app.theme import _parse_css, scan_root_declarations

  css = ":root {\n  --a\\7b b: #123456;\n  --bg: #000000;\n}\n"
  nodes, exact = _parse_css(css)
  assert exact is True
  assert len(nodes) == 1 and nodes[0].body is not None  # one :root rule
  assert scan_root_declarations(css).get("--bg") == "#000000"


@pytest.mark.parametrize("prefix", ["#", "@"])
def test_a_hash_or_at_keyword_absorbs_url_so_the_block_is_not_a_url_token(prefix):
  """A hash-token (`#url`) and an at-keyword (`@url`) each consume their
  trailing identifier, so the `url` belongs to that token and the following
  `(var(--path))` is an ordinary simple block whose parens balance -- exactly
  as Chromium and the base tokenize it. The old literal-byte url() matcher saw
  `url(` and refused the toggle; recognition at identifier consumption keeps
  the parse exact and lets the switch rewrite the file."""
  from app.theme import _parse_css, scan_root_declarations, toggled_theme_css

  value = prefix + "url(var(--path))"
  css = ":root {\n  color-scheme: dark;\n  --bg: #000000;\n  --a: " + value + ";\n}\n"
  assert _parse_css(css)[1] is True
  assert scan_root_declarations(css) is not None
  assert value in toggled_theme_css(css, "dark", "light")


def test_at_import_url_is_still_a_url_token_after_the_at_keyword():
  """The at-keyword ends at its whitespace, so a later standalone `url(...)`
  -- the common `@import url(...)` -- is still a genuine url() token whose
  contents are neutralised and whose statement stays whole."""
  from app.theme import _lex_theme_css, _parse_css

  css = "@import url(https://fonts.example.test/a.css);\n:root { --bg: #000000; }\n"
  _text, mask, ok = _lex_theme_css(css)
  assert ok and _parse_css(css)[1] is True
  # The `:` and `/` inside the url() are neutralised, never read as structure.
  open_paren = mask.index("url(") + 4
  close_paren = mask.index(")", open_paren)
  assert mask[open_paren:close_paren] == "x" * (close_paren - open_paren)


@pytest.mark.parametrize("bad", [
  'url(a"x)',    # an unescaped double quote
  "url(a'x)",    # an unescaped single quote
  "url(a(b)",    # a nested open paren
  "url(a b)",    # interior whitespace
])
def test_a_malformed_unquoted_url_makes_the_parse_inexact(bad):
  """A CSS bad-url -- an unquoted url() whose contents carry a `"`, `'`, `(`,
  interior whitespace or a non-printable byte -- is recognised as malformed in
  the owning lexer (not via a per-character string exception). The parse turns
  inexact, so the file is treated as unreadable rather than rewritten."""
  from app.theme import _parse_css

  css = ":root { --bg:#000000; --a: " + bad + "; }"
  assert _parse_css(css)[1] is False


def test_a_malformed_url_leaves_the_file_alone_with_no_backup(tmp_path):
  """Malformed no-op: a retired dark page palette beside a bad-url is NOT
  migrated -- the file stays byte-for-byte and no recovery snapshot is made --
  and the light/dark switch refuses it rather than rewrite broken CSS."""
  from app.theme import migrate_retired_default_palette, toggled_theme_css, UnreadableThemeCss

  css = (":root {\n  --bg: #0d0d0d;\n  --surface: #171717;\n"
         "  --surface-2: #212121;\n  --a: url(a\"x);\n}\n")
  path = _write_theme(tmp_path, css)
  assert migrate_retired_default_palette(str(tmp_path)) is False
  assert path.read_text(encoding="utf-8") == css
  assert list((tmp_path / "shared").glob("theme.css.bak-*")) == []
  with pytest.raises(UnreadableThemeCss):
    toggled_theme_css(css, "dark", "light")


def test_url_suffix_name_resolves_the_mode_preview_and_survives_a_switch():
  """Preview/switch control: a theme with a `-url(` function call in :root is
  followed by the scanner (not refused as unreadable), its mode preview
  resolves, and a light/dark toggle keeps the owner's declaration verbatim
  rather than raising `UnreadableThemeCss`."""
  from app.theme import (
    scan_root_declarations,
    theme_defaults_for_css,
    toggled_theme_css,
  )

  css = (":root {\n  color-scheme: dark;\n  --bg: #000000;\n"
         + _URL_SUFFIX_DECL + "  --accent: #ff00aa;\n}\n")
  root = scan_root_declarations(css)
  assert root is not None
  assert root["--asset"] == "--asset-url(var(--path))"
  assert root["--accent"] == "#ff00aa"
  # The role/mode preview resolves a complete palette instead of defaulting.
  defaults = theme_defaults_for_css(css)
  assert defaults["--bg"] == "#000000"
  # The switch rewrites the file instead of refusing, and the call survives.
  toggled = toggled_theme_css(css, "dark", "light")
  assert _URL_SUFFIX_DECL.strip() in toggled
  assert "--accent: #ff00aa;" in toggled


def test_url_suffix_name_is_served_verbatim_with_defaults_injected(tmp_path):
  """Save control: a saved theme with a `-url(` function call round-trips
  through the effective-theme getter -- the declaration is kept verbatim and
  the generated defaults block is still injected (the parse stayed exact)."""
  from app.theme import save_theme_css, get_theme_css, INJECTED_DEFAULTS_MARKER

  css = ":root {\n  --bg: #000000;\n" + _URL_SUFFIX_DECL + "}\n"
  (tmp_path / "shared").mkdir()
  save_theme_css(str(tmp_path), css)
  served = get_theme_css(str(tmp_path))
  assert _URL_SUFFIX_DECL.strip() in served
  assert served.count(INJECTED_DEFAULTS_MARKER) == 1


def test_a_genuine_default_migrates_beside_a_url_suffix_function_call(tmp_path):
  """Migration control: a `-url(` function call in the plain :root is ordinary
  value syntax, not a url() token, so it does not turn the parse inexact. The
  genuine dark page default still moves to black and every other byte,
  the call included, is preserved."""
  from app.theme import migrate_retired_default_palette

  css = (":root {\n  --bg: #0d0d0d;\n  --surface: #171717;\n"
         "  --surface-2: #212121;\n" + _URL_SUFFIX_DECL + "}\n")
  path = _write_theme(tmp_path, css)
  assert migrate_retired_default_palette(str(tmp_path)) is True
  assert path.read_text(encoding="utf-8") == css.replace(
    "--bg: #0d0d0d", "--bg: #000000")
