"""The installed-app icons take their ground from the theme background."""

import io
from pathlib import Path

from PIL import Image

import app.shell_icon as shell_icon
from app.shell_icon import MARK_PATH, icon_version, themed_icon_png

PUBLIC = Path(__file__).resolve().parents[2] / "frontend" / "public"
MARK = PUBLIC / MARK_PATH


def _png(data: bytes) -> Image.Image:
  return Image.open(io.BytesIO(data)).convert("RGB")


def test_icon_ground_is_the_theme_background_at_every_served_size():
  for path, size in (
    ("icons/icon-192.png", 192),
    ("icons/icon-512.png", 512),
    ("apple-touch-icon.png", 180),
  ):
    for bg, rgb in (("#000000", (0, 0, 0)), ("#ffffff", (255, 255, 255))):
      icon = _png(themed_icon_png(MARK, path, bg))
      assert icon.size == (size, size)
      # Corners and the hole in the middle of the ring are ground.
      assert icon.getpixel((0, 0)) == rgb
      assert icon.getpixel((size - 1, size - 1)) == rgb
      assert icon.getpixel((size // 2, size // 2)) == rgb


def test_the_artwork_survives_on_a_light_background():
  icon = _png(themed_icon_png(MARK, "icons/icon-512.png", "#ffffff"))
  # The hand's skin tone is still painted, and its dark outline still frames it.
  colours = {c for _, c in icon.getcolors(512 * 512)}
  assert any(r > 240 and 170 < g < 200 and 130 < b < 155 for r, g, b in colours)
  assert any(max(c) < 40 for c in colours)


def test_unknown_paths_and_unparseable_backgrounds_fall_back_to_files(tmp_path):
  assert themed_icon_png(MARK, "icons/notification-badge.png", "#000000") is None
  assert themed_icon_png(MARK, "icons/icon-192.png", "var(--bg)") is None
  # An older build without the transparent mark serves its static PNGs.
  assert themed_icon_png(tmp_path / MARK_PATH, "icons/icon-192.png", "#000000") is None


def test_corrupt_mark_falls_back_to_static_icon(tmp_path):
  icons = tmp_path / "icons"
  icons.mkdir()
  (icons / "mark-512.png").write_bytes(b"not a PNG")
  assert themed_icon_png(icons / "mark-512.png", "icons/icon-192.png", "#000000") is None


def test_mark_removed_after_stat_falls_back_to_static_icon(monkeypatch):
  def missing_mark(*_args):
    raise FileNotFoundError("mark removed during live build swap")

  monkeypatch.setattr(shell_icon, "_render", missing_mark)
  assert themed_icon_png(MARK, "icons/icon-192.png", "#000000") is None


def test_rejected_mark_lookup_uses_static_icon(client, monkeypatch, tmp_path):
  from app import main

  icons = tmp_path / "icons"
  icons.mkdir()
  fallback = icons / "icon-192.png"
  fallback.write_bytes(b"static icon")
  monkeypatch.setattr(main, "_resolve_static_dir", lambda: tmp_path)
  contained_file = main._contained_file
  monkeypatch.setattr(main, "_contained_file", lambda root, path: (
    None if path == MARK_PATH else contained_file(root, path)
  ))

  response = client.get("/icons/icon-192.png")
  assert response.status_code == 200
  assert response.content == b"static icon"


def test_icon_urls_are_versioned_by_background():
  assert icon_version("#0C0F14") == "0c0f14"
  assert icon_version("#000000") != icon_version("#ffffff")
