"""Theme endpoint.

Exposes the effective theme (user override OR built-in default).
The frontend's `useTheme` hook fetches this rather than reading
`/api/storage/shared/theme.css` directly, so:

  - Reverting the theme is just `DELETE /api/storage/shared/theme.css`.
    The platform falls back to defaults automatically (single source
    of truth lives in `theme.py:DEFAULT_THEME`).
  - The frontend never needs to know what defaults look like, so
    server-side defaults can change without a coordinated frontend
    update.
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app import models
from app.broadcast import publish_system_event
from app.config import Settings, get_settings
from app.deps import get_current_owner, reject_cross_site
from app.theme import (
  UnreadableThemeCss, reset_theme_override, set_theme_mode, theme_with_toggle,
)
from app import theme_custom
from app.theme import (
  DEFAULT_THEME, _effective_css, _theme_bg, _theme_mode_for, _theme_source,
)


router = APIRouter(prefix="/api/theme", tags=["theme"])


@router.get("")
def get_theme(
  _: models.Owner = Depends(get_current_owner),
  settings: Settings = Depends(get_settings),
):
  """Returns the effective theme: user's `theme.css` if non-empty,
  otherwise the built-in default. Always returns valid CSS. `toggle` is
  the theme the light/dark switch would save, painted on tap."""
  # Include `mode` so the client paints data-theme/color-scheme from the
  # AUTHORITATIVE persisted mode, not inferMode(bg). Without it, a stale
  # while-revalidate /api/theme body repaints a mode inferred from the (stale)
  # bg, which diverges from — and sticks against — the toggle knob's separate
  # theme-mode source.
  return theme_with_toggle(settings.data_dir)


class ThemeModeBody(BaseModel):
  mode: Literal["dark", "light"]


@router.post("/mode", dependencies=[Depends(reject_cross_site)])
def save_theme_mode(
  body: ThemeModeBody,
  _: models.Owner = Depends(get_current_owner),
  settings: Settings = Depends(get_settings),
):
  """The light/dark switch: rewrites theme.css for `mode` from what is on
  disk now (so an edit the shell has not loaded yet is kept), saves the
  mode, tells open views, and returns the new theme as `GET` does."""
  try:
    changed = set_theme_mode(settings.data_dir, body.mode)
  except UnreadableThemeCss as exc:
    raise HTTPException(409, detail=str(exc)) from None
  if changed:
    publish_system_event({"type": "theme_updated"})
  return theme_with_toggle(settings.data_dir)


@router.post("/reset", dependencies=[Depends(reject_cross_site)])
def reset_theme(
  _: models.Owner = Depends(get_current_owner),
  settings: Settings = Depends(get_settings),
):
  """Moves `/data/shared/theme.css` aside so DEFAULT_THEME paints
  again, preserving the previous theme as
  `theme.css.reset-bak-<unix-ts>`.

  This is the JSON endpoint used by the shell's `?reset-theme=1`
  URL-parameter reset flow.

  Idempotent: with no override present, returns
  `{"reset": false, "reason": "no override"}`.
  """
  return reset_theme_override(settings.data_dir)


class CustomizationBody(BaseModel):
  accent: str | None = Field(default=None, max_length=16)
  corners: Literal["sharp", "default", "round"] | None = None
  sidebar: Literal["shown", "icons", "hidden", "auto"] | None = None
  text: Literal["default", "large"] | None = None
  density: Literal["comfortable", "compact"] | None = None
  chat_width: Literal["normal", "wide"] | None = None
  background: str | None = Field(default=None, max_length=16)
  contrast: Literal["default", "high"] | None = None


def _with_customization(settings: Settings) -> dict:
  return {**theme_with_toggle(settings.data_dir),
          "customization": theme_custom.read(settings.data_dir)}


@router.get("/customization")
def get_customization(
  _: models.Owner = Depends(get_current_owner),
  settings: Settings = Depends(get_settings),
):
  """Settings → Customization: the saved choices, what can be chosen, and the
  accent the theme itself has, which is the default."""
  source = _theme_source(settings.data_dir)
  mode = _theme_mode_for(settings.data_dir, source)
  base = source if source is not None else DEFAULT_THEME
  return {"customization": theme_custom.read(settings.data_dir),
          "theme_accent": theme_custom.theme_accent(base, mode), **theme_custom.choices()}


@router.post("/customization/preview", dependencies=[Depends(reject_cross_site)])
def preview_customization(
  body: CustomizationBody,
  _: models.Owner = Depends(get_current_owner),
  settings: Settings = Depends(get_settings),
):
  """The theme as it would look with these choices, `{css, bg, mode}`.
  Nothing is saved: the page paints it while the owner decides."""
  try:
    values = theme_custom.clean(body.model_dump())
  except theme_custom.InvalidCustomization as exc:
    raise HTTPException(422, detail=str(exc)) from None
  source = _theme_source(settings.data_dir)
  mode = _theme_mode_for(settings.data_dir, source)
  base = source if source is not None else DEFAULT_THEME
  css = _effective_css(source, theme_custom.css_for(values, base, mode) if values else "")
  return {"css": css, "bg": _theme_bg(css), "mode": mode}


@router.put("/customization", dependencies=[Depends(reject_cross_site)])
def save_customization(
  body: CustomizationBody,
  _: models.Owner = Depends(get_current_owner),
  settings: Settings = Depends(get_settings),
):
  """Saves the choices over every theme. Returns the new theme as
  `GET /api/theme` does, with `customization`."""
  try:
    theme_custom.save(settings.data_dir, body.model_dump())
  except theme_custom.InvalidCustomization as exc:
    raise HTTPException(422, detail=str(exc)) from None
  publish_system_event({"type": "theme_updated"})
  return _with_customization(settings)


@router.delete("/customization", dependencies=[Depends(reject_cross_site)])
def reset_customization(
  _: models.Owner = Depends(get_current_owner),
  settings: Settings = Depends(get_settings),
):
  """Reset to default: drops the choices; the theme underneath stays."""
  if theme_custom.clear(settings.data_dir):
    publish_system_event({"type": "theme_updated"})
  return _with_customization(settings)
