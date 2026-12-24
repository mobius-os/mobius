"""Settings → Customization: accent and corners over any theme, and back."""

import os
from pathlib import Path

import pytest

from app import theme_custom

LOOK = ":root { --bg: #101010; --text: #fafafa; --accent: #ff0000; }\n"


@pytest.fixture
def shared():
  path = Path(os.environ["DATA_DIR"]) / "shared"
  path.mkdir(parents=True, exist_ok=True)

  def clean():
    for name in ("theme.css", "theme-mode", "customization.json"):
      (path / name).unlink(missing_ok=True)
    for extra in path.glob("theme.css.*"):
      extra.unlink()

  clean()
  yield path
  clean()


def test_saved_accent_and_corners_are_served_and_theme_css_is_untouched(client, auth, shared):
  own = ":root { --bg: #0d0f14; --text: #fafafa; }\n"
  (shared / "theme.css").write_text(own)
  res = client.put("/api/theme/customization", headers=auth,
                   json={"accent": "#46A758", "corners": "round"})
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["customization"] == {"accent": "#46a758", "corners": "round"}
  assert "--accent: #46a758" in body["css"]
  assert "--m-radius-dialog: 22px" in body["css"]
  # The light/dark switch preview carries the same choices.
  assert "--accent: #46a758" in body["toggle"]["css"]
  assert (shared / "theme.css").read_text() == own
  assert "--accent: #46a758" in client.get("/api/theme", headers=auth).json()["css"]


def test_accent_roles_are_readable_for_a_light_accent(client, auth, shared):
  css = client.post("/api/theme/customization/preview", headers=auth,
                    json={"accent": "#ebbcba"}).json()["css"]
  rule = css[css.index("Möbius customization"):]
  fill = rule.split("--accent-fill:")[1].split(";")[0].strip()
  label = rule.split("--accent-fg:")[1].split(";")[0].strip()
  assert fill.startswith("#") and label.startswith("#")
  assert fill != "#ebbcba" or label != "#ffffff"


def test_preview_saves_nothing(client, auth, shared):
  client.post("/api/theme/customization/preview", headers=auth, json={"accent": "#0091ff"})
  assert not (shared / "customization.json").exists()
  assert "Möbius customization" not in client.get("/api/theme", headers=auth).json()["css"]


def test_customization_stays_over_the_owner_theme_and_reset_keeps_it(client, auth, shared):
  (shared / "theme.css").write_text(LOOK)
  res = client.put("/api/theme/customization", headers=auth, json={"accent": "#0091ff"})
  assert res.status_code == 200, res.text
  css = res.json()["css"]
  # The customization rule comes after the owner's theme, with a stronger selector.
  assert css.index("--accent: #ff0000") < css.index("--accent: #0091ff")
  res = client.delete("/api/theme/customization", headers=auth)
  assert res.json()["customization"] == {}
  assert "--accent: #0091ff" not in res.json()["css"]
  assert (shared / "theme.css").read_text() == LOOK


def test_unknown_values_are_refused(client, auth, shared):
  assert client.put("/api/theme/customization", headers=auth,
                    json={"accent": "red; } body { display: none"}).status_code == 422
  assert client.put("/api/theme/customization", headers=auth,
                    json={"corners": "huge"}).status_code == 422
  assert not (shared / "customization.json").exists()


def test_default_choices_remove_the_file(client, auth, shared):
  client.put("/api/theme/customization", headers=auth, json={"corners": "sharp"})
  assert (shared / "customization.json").exists()
  client.put("/api/theme/customization", headers=auth, json={"corners": "default"})
  assert not (shared / "customization.json").exists()


def test_the_default_accent_is_the_one_the_theme_has(client, auth, shared):
  read = lambda: client.get("/api/theme/customization", headers=auth).json()
  assert read()["theme_accent"] == "#8b6cf7"
  (shared / "theme.css").write_text(LOOK)
  assert read()["theme_accent"] == "#ff0000"
  # A choice laid over the theme never changes what its default is.
  client.put("/api/theme/customization", headers=auth, json={"accent": "#8e8e93"})
  assert read()["theme_accent"] == "#ff0000"


@pytest.mark.parametrize("css, accent", [
  (":root { --text: #111111; }", "#8b6cf7"),
  (":root { --accent: oklch(0.7 0.2 40); }", None),
  ("html { --accent: #ff0000; }", None),
  ("@media (prefers-color-scheme: light) { :root { --accent: #ff0000; } }", None),
  (":root { --accent: #ff0000;", None),
])
def test_an_accent_it_cannot_read_is_never_passed_off_as_the_default(css, accent):
  assert theme_custom.theme_accent(css, "dark") == accent


def test_gray_is_an_accent_of_its_own(client, auth, shared):
  res = client.put("/api/theme/customization", headers=auth, json={"accent": "#8e8e93"})
  assert res.status_code == 200, res.text
  assert "--accent: #8e8e93" in res.json()["css"]


def test_offered_choices():
  assert list(theme_custom.ACCENTS)[0] == "#8b6cf7"
  assert set(theme_custom.choices()["corners"]) == {"sharp", "default", "round"}
  assert theme_custom.choices()["sidebar"] == ["shown", "icons", "hidden", "auto"]


def test_layout_choices_become_scales_and_shell_preferences(client, auth, shared):
  res = client.put("/api/theme/customization", headers=auth, json={
    "sidebar": "auto", "text": "large", "density": "compact", "chat_width": "wide"})
  assert res.status_code == 200, res.text
  assert res.json()["customization"] == {
    "sidebar": "auto", "text": "large", "density": "compact", "chat_width": "wide"}
  css = res.json()["css"]
  for line in ("--m-chat-text-scale: 1.15", "--m-chat-width-scale: 1.3",
               "--m-pref-sidebar: auto", "--m-pref-density: compact"):
    assert line in css
  # Defaults write nothing, so a default-only save removes the file.
  client.put("/api/theme/customization", headers=auth, json={
    "sidebar": "shown", "text": "default", "density": "comfortable", "chat_width": "normal"})
  assert not (shared / "customization.json").exists()
  assert client.put("/api/theme/customization", headers=auth,
                    json={"sidebar": "floating"}).status_code == 422


@pytest.mark.parametrize("saved", [
  '{"corners": []}', '{"accent": 5}', '{"sidebar": {"x": 1}}', '["round"]', '{not json',
])
def test_an_unusable_saved_file_falls_back_to_the_plain_theme(client, auth, shared, saved):
  """A damaged customization.json is ignored at the read boundary: the theme,
  its settings page and the web manifest (an effective-theme consumer) still load."""
  from app.main import _resolve_static_dir
  (shared / "customization.json").write_text(saved)
  assert theme_custom.read(os.environ["DATA_DIR"]) == {}
  res = client.get("/api/theme", headers=auth)
  assert res.status_code == 200, res.text
  assert "Möbius customization" not in res.json()["css"]
  page = client.get("/api/theme/customization", headers=auth)
  assert page.status_code == 200, page.text
  assert page.json()["customization"] == {}
  manifest_path = _resolve_static_dir() / "manifest.webmanifest"
  created = not manifest_path.is_file()
  if created:
    manifest_path.write_text('{"name":"Mobius"}', encoding="utf-8")
  try:
    assert client.get("/manifest.webmanifest").status_code == 200
  finally:
    if created:
      manifest_path.unlink()


@pytest.mark.parametrize("mode", ["dark", "light"])
@pytest.mark.parametrize("accent", list(theme_custom.ACCENTS))
def test_status_fills_keep_their_own_label_under_any_offered_accent(client, auth, shared, mode, accent):
  """A light accent turns --accent-fg dark; danger and green buttons keep the
  label their fill was derived for, at 4.5:1 or better."""
  from app import theme
  (shared / "theme-mode").write_text(mode)
  css = client.post("/api/theme/customization/preview", headers=auth,
                    json={"accent": accent}).json()["css"]
  rule = css[css.index("Möbius customization"):]

  def last(name, text):
    return text.rsplit(f"{name}:", 1)[1].split(";")[0].strip()

  for status in ("danger", "green"):
    label = theme._parse_css_rgb(last(f"--{status}-fg", rule))
    fill = theme._parse_css_rgb(last(f"--{status}-fill", css))
    assert label and fill, (status, rule)
    assert theme._rgb_contrast(label, fill) >= 4.5, (status, accent, mode)


# A light theme whose variables sit in a stronger `:root:root` block: pale
# status fills paired with a dark label, as a theme author may write them.
PALE_STATUS = (":root { --bg: #ffffff; --surface: #f6f6f6; --surface-2: #eeeeee; --text: #111111; }\n"
               ":root:root { --accent-fg: #111111; --danger-fill: #fecaca; --green-fill: #bbf7d0; }\n")


def _effective(name, css):
  """What `name` resolves to across the plain and doubled root blocks of `css`."""
  value = None
  for head in (":root {", ":root:root {", ":root:root:root:root:root {"):
    for block in css.split(head)[1:]:
      body = block.split("}", 1)[0]
      if f"{name}:" in body:
        value = body.rsplit(f"{name}:", 1)[1].split(";")[0].strip()
  return value


@pytest.mark.parametrize("own_label", [False, True])
@pytest.mark.parametrize("accent", list(theme_custom.ACCENTS))
def test_status_labels_follow_a_custom_theme_cascade(client, auth, shared, accent, own_label):
  """The status label the theme paints on its own fills survives any accent,
  whether it comes from the theme's --accent-fg in a stronger root block or
  from the theme's own --danger-fg / --green-fg (which is then left alone)."""
  from app import theme
  own = PALE_STATUS
  if own_label:
    own = own.replace("--accent-fg: #111111;", "--danger-fg: #1f1f1f; --green-fg: #1f1f1f;")
  (shared / "theme.css").write_text(own)
  (shared / "theme-mode").write_text("light")
  css = client.post("/api/theme/customization/preview", headers=auth,
                    json={"accent": accent}).json()["css"]
  rule = css[css.index("Möbius customization"):]
  for status in ("danger", "green"):
    if own_label:
      assert f"--{status}-fg" not in rule, (status, rule)
    label = theme._parse_css_rgb(_effective(f"--{status}-fg", css) or "")
    fill = theme._parse_css_rgb(_effective(f"--{status}-fill", css) or "")
    assert label and fill, (status, rule)
    assert theme._rgb_contrast(label, fill) >= 4.5, (status, accent, theme._to_hex(label))


def test_root_values_weigh_stronger_root_selectors():
  values, anywhere = theme_custom._root_values(
    ":root { --a: #111111; --b: #222222 !important; }\n"
    ":root:root { --a: #333333; --b: #444444; }\n"
    ':root[data-theme="dark"] { --c: #555555; }\n'
    "@media (min-width: 1px) { :root { --d: #666666; } }\n", "light")
  assert values == {"--a": "#333333", "--b": "#222222"}
  assert {"--c", "--d"} <= anywhere


# Round three (Review Bot, PR #2683): a theme's status labels declared only
# under one mode's root. In the other mode they do not apply, so the buttons
# fall back to --status-fg, the theme's own label, never the new accent's.
_SCOPED = {
  # light theme, pale fills, dark labels written only for dark mode
  "light": (":root { --bg: #ffffff; --surface: #f6f6f6; --surface-2: #eeeeee; --text: #111111;"
            " --accent-fg: #111111; --danger-fill: #fecaca; --green-fill: #bbf7d0; }\n"
            ':root[data-theme="{scope}"] { --danger-fg: #1f1f1f; --green-fg: #1f1f1f; }\n'),
  # dark theme, deep fills, white labels written only for light mode
  "dark": (":root { --bg: #000000; --surface: #111111; --surface-2: #1a1a1a; --text: #f5f5f5;"
           " --accent-fg: #ffffff; --danger-fill: #7f1d1d; --green-fill: #14532d; }\n"
           ':root[data-theme="{scope}"] { --danger-fg: #fafafa; --green-fg: #fafafa; }\n'),
}


def _label_in_page(status, theme_css, mode, rule):
  """The label a status button gets: the theme's own --x-fg where it applies
  in `mode`, else the overlay's --x-fg, else the overlay's --status-fg (the
  fallback chain in SecureInputCard.css and the other status buttons)."""
  values, _ = theme_custom._root_values(theme_css, mode)
  overlay = {}
  for line in rule.split("{", 1)[1].split("}", 1)[0].split(";"):
    if ":" in line:
      name, value = line.split(":", 1)
      overlay[name.strip()] = value.strip()
  return overlay.get(f"--{status}-fg") or values.get(f"--{status}-fg") or overlay.get("--status-fg")


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("mode", ["light", "dark"])
@pytest.mark.parametrize("accent", list(theme_custom.ACCENTS))
def test_status_labels_scoped_to_one_mode_keep_the_theme_label(client, auth, shared, mode, accent, active):
  """Inactive scope: the labels are for the other mode, the fallback is the
  theme's own --accent-fg. Active scope: the theme's labels apply and are
  left alone. Either way the label keeps 4.5:1 on the theme's fill."""
  from app import theme
  scope = mode if active else ("dark" if mode == "light" else "light")
  own = _SCOPED[mode].replace("{scope}", scope)
  (shared / "theme.css").write_text(own)
  (shared / "theme-mode").write_text(mode)
  css = client.post("/api/theme/customization/preview", headers=auth,
                    json={"accent": accent}).json()["css"]
  rule = css[css.index("Möbius customization"):]
  values, _ = theme_custom._root_values(own, mode)
  assert "--status-fg" in rule
  for status in ("danger", "green"):
    assert f"--{status}-fg" not in rule, (status, rule)  # the theme's own label is never overwritten
    label = theme._parse_css_rgb(_label_in_page(status, own, mode, rule) or "")
    fill = theme._parse_css_rgb(values[f"--{status}-fill"])
    assert label and fill, (status, rule)
    assert theme._rgb_contrast(label, fill) >= 4.5, (status, accent, mode, active, theme._to_hex(label))


def test_every_status_button_falls_back_to_the_status_label():
  """No status button reads the accent's label directly: each goes through
  --status-fg first, so a customized accent never paints a status fill."""
  import re
  from pathlib import Path
  src = Path(__file__).resolve().parents[2] / "frontend" / "src"
  uses = []
  for path in src.rglob("*.css"):
    if "__tests__" in path.parts:
      continue
    for m in re.finditer(r"var\(--(?:danger|green)-fg,\s*([^;]+)", path.read_text()):
      uses.append((path.name, m.group(1)))
  assert uses
  for name, fallback in uses:
    assert fallback.startswith("var(--status-fg"), (name, fallback)


def _hex_rgb(value):
  value = value.lstrip("#")
  return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _contrast(a, b):
  from app import theme
  return theme._rgb_contrast(_hex_rgb(a), _hex_rgb(b))


def _rule_value(css, name):
  rule = css[css.index("Möbius customization"):]
  return rule.split(f"{name}:")[1].split(";")[0].strip()


@pytest.mark.parametrize("mode", ["dark", "light"])
@pytest.mark.parametrize("key", list(theme_custom.BACKGROUNDS))
def test_every_background_keeps_letters_and_links_readable(key, mode):
  surfaces = theme_custom.background_vars(key, mode)
  css = theme_custom.css_for({"background": key}, "", mode)
  for name in ("--bg", "--surface", "--surface-2"):
    assert _contrast(surfaces["--text"], surfaces[name]) >= 4.5, (key, mode, name)
    assert _contrast(surfaces["--muted"], surfaces[name]) >= 4.5, (key, mode, name)
  for role in ("--accent-text", "--danger-text", "--green-text", "--warning-text"):
    value = _rule_value(css, role)
    assert value.startswith("#"), (key, mode, role, value)
    for name in ("--bg", "--surface", "--surface-2"):
      assert _contrast(value, surfaces[name]) >= 4.5, (key, mode, role, name)


def test_background_follows_the_mode_and_the_served_page_colour(client, auth, shared):
  res = client.put("/api/theme/customization", headers=auth, json={"background": "warm"})
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["customization"] == {"background": "warm"}
  assert "--bg: #12100e" in body["css"] and body["bg"] == "#12100e"
  # The light/dark switch preview takes the same background's light page.
  assert "--bg: #fdfbf8" in body["toggle"]["css"]
  assert client.put("/api/theme/customization", headers=auth,
                    json={"background": "lime"}).status_code == 422
  client.put("/api/theme/customization", headers=auth, json={"background": "theme"})
  assert not (shared / "customization.json").exists()


def test_background_with_an_accent_reads_the_accent_on_the_new_page():
  css = theme_custom.css_for({"background": "forest", "accent": "#8b6cf7"}, "", "dark")
  page = theme_custom.background_vars("forest", "dark")
  assert _contrast(_rule_value(css, "--accent-text"), page["--surface-2"]) >= 4.5
  assert css.count("--accent-text:") == 1


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_high_contrast_is_written_after_the_background(mode):
  css = theme_custom.css_for({"background": "pastel", "contrast": "high"}, "", mode)
  rule = css[css.index("Möbius customization"):]
  assert rule.index("--text: #") < rule.rindex("--text: ")  # the palette's, then the strong one
  assert f"--text: {'#000000' if mode == 'light' else '#ffffff'}" in rule
  page = theme_custom.background_vars("pastel", mode)
  assert _contrast(_last_value(css, "--muted"), page["--bg"]) > _contrast(page["--muted"], page["--bg"])
  assert theme_custom.clean({"contrast": "default"}) == {}
  with pytest.raises(theme_custom.InvalidCustomization):
    theme_custom.clean({"contrast": "max"})


def test_offered_backgrounds_carry_their_swatch_colours():
  offered = theme_custom.choices()["backgrounds"]
  assert [b["value"] for b in offered] == list(theme_custom.BACKGROUNDS)
  assert all(b["dark"].startswith("#") and b["light_panel"].startswith("#") for b in offered)
  assert theme_custom.choices()["contrast"] == ["default", "high"]


@pytest.mark.parametrize("mode", ["dark", "light"])
@pytest.mark.parametrize("accent", list(theme_custom.ACCENTS))
def test_a_picked_accent_gives_switches_a_white_knob_that_reads(accent, mode):
  css = theme_custom.css_for({"accent": accent}, "", mode)
  track = _rule_value(css, "--m-switch-on")
  assert _rule_value(css, "--m-switch-thumb") == "#ffffff"
  page = "#ffffff" if mode == "light" else "#000000"
  assert _contrast(track, "#ffffff") >= 3 and _contrast(track, page) >= 3


SURFACES = ("--bg", "--surface", "--surface-2")


def _last_value(css, name):
  """What the rule leaves `name` at: its last declaration, or None."""
  import re
  rule = css[css.index("Möbius customization"):] if css else ""
  found = re.findall(rf"(?<![\w-]){name}: ([^;]+);", rule)
  return found[-1] if found else None


def _page(background, mode):
  from app import theme
  return {**theme._shipped_palette(mode), **theme_custom.background_vars(background, mode)}


@pytest.mark.parametrize("own,label", [
  (":root { --bg: #ffffff; --surface: #ffffff; --text: #1c1b1a; --muted: #56524e; }", "dark"),
  (":root { --bg: #ffffff; }", "dark"),
  (":root { --bg: #0d0f14; --surface: #161922; --text: #e8e8ea; --muted: #a0a3ab; }", "light"),
  (":root { --page: #ffffff; --bg: var(--page); --surface: var(--page); --surface-2: #f2f2f2; --text: #1c1b1a; }", "dark"),
])
def test_high_contrast_reads_the_painted_page_not_the_saved_mode(client, auth, shared, own, label):
  from app import theme
  (shared / "theme.css").write_text(own + "\n")
  if label == "light":
    (shared / "theme-mode").write_text('"light"')
  res = client.post("/api/theme/customization/preview", headers=auth, json={"contrast": "high"})
  assert res.status_code == 200 and res.json()["mode"] == label
  painted, _ = theme_custom._painted(own, label, {})
  for name, least in (("--text", 7), ("--muted", 4.5), ("--border", 3)):
    value = _last_value(res.json()["css"], name)
    for surface in SURFACES:
      rgb = theme._parse_css_rgb(painted[surface])
      assert theme._rgb_contrast(theme._parse_css_rgb(value), rgb) >= least, (name, surface, value)


@pytest.mark.parametrize("own", [
  ":root { --bg: color-mix(in srgb, red, blue); --text: #fafafa; }",
  ":root { --bg: #101010; } @media (min-width: 600px) { :root { --bg: #ffffff; } }",
  ":root { --bg: var(--nowhere); }",
])
def test_high_contrast_keeps_the_theme_where_the_page_cannot_be_told(own):
  css = theme_custom.css_for({"contrast": "high"}, own, "dark")
  assert all(_last_value(css, name) is None for name in ("--text", "--muted", "--border", "--border-light"))


@pytest.mark.parametrize("mode", ["dark", "light"])
@pytest.mark.parametrize("key", [None, *theme_custom.BACKGROUNDS])
def test_high_contrast_never_weakens_a_colour(key, mode):
  page = _page(key, mode)
  css = theme_custom.css_for({"contrast": "high", **({"background": key} if key else {})}, "", mode)
  for name in ("--text", "--muted", "--border", "--border-light"):
    value = _last_value(css, name) or page[name]
    for surface in SURFACES:
      new, old = _contrast(value, page[surface]), _contrast(page[name], page[surface])
      assert new >= old, (key, mode, name, surface, old, new)
      if name == "--border":  # also the "off" track of a switch
        assert new >= 3, (key, mode, surface, new)


def test_high_contrast_keeps_an_edge_that_is_already_stronger():
  own = ":root { --bg: #000000; --surface: #111111; --surface-2: #1c1c1c; --text: #ffffff; --border: #f0f0f0; }"
  css = theme_custom.css_for({"contrast": "high"}, own, "dark")
  value = _last_value(css, "--border") or "#f0f0f0"
  assert _contrast(value, "#111111") >= _contrast("#f0f0f0", "#111111")


@pytest.mark.parametrize("base,role,value", [
  ("--warning", "--warning-text", "#ffd890"),
  ("--accent", "--accent-text", "#c9bcff"),
  ("--danger", "--danger-text", "#ffb4b4"),
  ("--green", "--green-text", "#9be7c4"),
])
def test_a_background_never_swaps_a_readable_role_for_an_unread_base(base, role, value):
  page = theme_custom.background_vars("forest", "dark")
  for source in ("var(--own)", "color-mix(in srgb, #555555, #555555)"):
    own = f":root {{ --own: #555555; {base}: {source}; {role}: {value}; }}"
    css = theme_custom.css_for({"background": "forest"}, own, "dark")
    painted = _last_value(css, role) or value
    assert painted.startswith("#")
    assert all(_contrast(painted, page[s]) >= 4.5 for s in SURFACES), (role, source, painted)


@pytest.mark.parametrize("mode", ["dark", "light"])
@pytest.mark.parametrize("key", [None, *theme_custom.BACKGROUNDS])
def test_a_switch_that_is_on_reads_on_the_page_the_card_and_under_its_knob(key, mode):
  page = _page(key, mode)
  picked = {"background": key} if key else {}
  for accent in theme_custom.ACCENTS:
    css = theme_custom.css_for({**picked, "accent": accent}, "", mode)
    track = _last_value(css, "--m-switch-on")
    for other in (page["--bg"], page["--surface"], _last_value(css, "--m-switch-thumb")):
      assert _contrast(track, other) >= 3, (key, mode, accent, track, other)
  if key:  # the theme's own accent on a new page
    track = _last_value(theme_custom.css_for(picked, "", mode), "--m-switch-on") or page["--accent-fill"]
    assert all(_contrast(track, page[s]) >= 3 for s in SURFACES[:2]), (key, mode, track)
