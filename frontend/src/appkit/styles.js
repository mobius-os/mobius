/* The stylesheet every @mobius/ui component draws with.
   It is not in a cascade layer: the frame's own unlayered reset
   (`* { margin: 0; padding: 0 }`) would beat any layered rule. It is placed
   before the app's styles instead, so an app rule of the same weight still
   wins by coming later. The theme still owns every
   colour: the rules read the frame's role variables (--bg, --surface,
   --text, --btn-fill, --accent, …) and the --m- shape, space and type tokens,
   each with today's Möbius value as fallback. A theme change in Möbius
   re-writes those variables in the open frame, so a kit app follows it live.
   Class names match the shell's own (.m-btn, .m-menu, .m-dialog), so an app
   button and a Settings button are the same button. */

const css = String.raw

export const KIT_CSS = css`
  /* ---------- Layout ---------- */
  .m-app {
    box-sizing: border-box; position: relative;
    display: flex; flex-direction: column;
    height: 100%; min-height: 100dvh; width: 100%;
    overflow: hidden;
    background: var(--bg); color: var(--text);
    font-family: var(--font); font-size: var(--m-text-body, 14px); line-height: var(--m-leading-body, 20px);
    -webkit-font-smoothing: antialiased;
  }
  .m-app *, .m-app *::before, .m-app *::after { box-sizing: border-box; }
  .m-app__body {
    flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden;
    overflow-wrap: anywhere;
    scroll-padding-bottom: calc(var(--m-bottom-nav-h, 0px) + var(--m-space-4, 16px));
  }
  .m-app__body > * { flex-shrink: 0; }
  .m-app[data-bottom-nav] { --m-bottom-nav-h: 56px; }
  .m-app[data-bottom-nav] .m-app__body { padding-bottom: calc(56px + var(--mobius-safe-bottom, 0px)); }

  .m-app-header {
    position: sticky; top: 0; z-index: var(--m-z-sticky, 5);
    display: flex; flex-wrap: wrap; align-items: center;
    column-gap: var(--m-space-3, 12px); row-gap: var(--m-space-2, 8px);
    min-height: 56px;
    padding: var(--m-space-2, 8px) var(--m-pad-page, 16px);
    padding-top: calc(var(--m-space-2, 8px) + var(--mobius-safe-top, 0px));
    background: var(--bg);
  }
  /* From a zero basis, so a long title is cut short instead of pushing the
     actions to a second row. */
  .m-app-header__lead { display: flex; align-items: center; gap: var(--m-space-3, 12px); flex: 1 1 0; min-width: min(120px, 100%); }
  /* Back: the arrow itself, not its button, sits on the content's line. */
  .m-app-header__lead > .m-btn[data-icon-only]:first-child { margin-left: -9px; }
  .m-app-header__icon { flex: none; width: 34px; height: 34px; display: grid; place-items: center; }
  .m-app-header__titles { min-width: 0; flex: 1 1 auto; }
  .m-app-header__title {
    margin: 0; font-size: 18px; line-height: 24px; font-weight: var(--m-weight-semibold, 600);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .m-app-header__subtitle { margin: 0; color: var(--muted); font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  /* The chevron itself, not its box, lines up with the content's edge. */
  .m-back {
    display: inline-flex; align-items: center; gap: 2px; flex: 0 1 auto; min-width: 0;
    min-height: 44px; margin: -2px 0 -2px -6px; padding: 0 10px 0 0;
    border: 0; border-radius: var(--m-radius-control, 8px); background: none; color: var(--muted);
    font: inherit; font-size: var(--m-text-read, 15px); cursor: pointer; -webkit-tap-highlight-color: transparent;
  }
  .m-back svg { flex: none; width: 20px; height: 20px; }
  .m-back span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .m-back:active { color: var(--text); }
  @media (hover: hover) and (pointer: fine) { .m-back:hover { color: var(--text); } }
  .m-back:focus-visible { outline: var(--m-focus-ring-width, 2px) solid var(--accent); outline-offset: -2px; }
  .m-app-header[data-back] + .m-app__body > .m-container { padding-top: 0; }
  .m-app-header__actions { display: flex; align-items: center; gap: var(--m-space-2, 8px); flex: none; margin-left: auto; }
  .m-app-header__below { flex: 1 0 100%; min-width: 0; padding-top: var(--m-space-2, 8px); }
  /* A narrow frame keeps the title readable: the actions take their own row. */
  @container m-app (max-width: 359px) {
    .m-app-header__actions { flex-basis: 100%; justify-content: flex-end; }
  }
  .m-app { container: m-app / size; }

  .m-page-header { display: flex; flex-wrap: wrap; align-items: flex-end; gap: var(--m-space-3, 12px); margin: 0 0 var(--m-space-4, 16px); }
  .m-page-header__titles { flex: 1 1 220px; min-width: 0; }
  .m-page-header__title { margin: 0; font-size: var(--m-text-page-title, 20px); line-height: var(--m-leading-page-title, 28px); font-weight: var(--m-weight-semibold, 600); overflow-wrap: anywhere; }
  .m-page-header__description { margin: var(--m-space-1, 4px) 0 0; color: var(--muted); font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }
  .m-page-header[data-large] { margin-bottom: var(--m-space-5, 20px); }
  .m-page-header[data-large] .m-page-header__title { display: flex; align-items: center; gap: var(--m-space-3, 12px); font-size: var(--m-text-large-title, 28px); line-height: var(--m-leading-large-title, 34px); letter-spacing: -0.02em; }
  .m-page-header[data-large] .m-page-header__description { font-size: var(--m-text-body, 14px); }
  .m-page-header__icon { flex: none; display: grid; }
  .m-page-header__actions { display: flex; flex-wrap: wrap; gap: var(--m-space-2, 8px); }

  /* Header and content share one column, so the title, the list and the
     buttons start on the same line at every width. */
  .m-container[data-width="read"] { --m-container-max: 760px; }
  .m-app[data-width="wide"], .m-container[data-width="wide"] { --m-container-max: 1100px; }
  .m-app[data-width="full"], .m-container[data-width="full"] { --m-container-max: 100%; }
  .m-container, .m-app-header { --m-edge: var(--m-pad-page, 16px); }
  @container m-app (min-width: 521px) { .m-container, .m-app-header { --m-edge: var(--m-space-6, 24px); } }
  .m-container { width: 100%; max-width: var(--m-container-max, 760px); margin-inline: auto; padding: var(--m-space-4, 16px) var(--m-edge) var(--m-space-8, 32px); }
  .m-app-header { padding-inline: calc(max(0px, (100% - var(--m-container-max, 760px)) / 2) + var(--m-edge)); }

  .m-section { display: flex; flex-direction: column; gap: var(--m-space-3, 12px); }
  .m-section + .m-section { margin-top: var(--m-space-6, 24px); }
  .m-stack > .m-section { margin-top: 0; }
  .m-section__head { display: flex; align-items: baseline; justify-content: space-between; gap: var(--m-space-3, 12px); }
  .m-section__titles { flex: 1; min-width: 0; }
  .m-section__actions { display: flex; align-items: center; gap: var(--m-space-2, 8px); flex: none; }
  .m-section__title { margin: 0; font-size: var(--m-text-read, 15px); line-height: var(--m-leading-read, 24px); font-weight: var(--m-weight-semibold, 600); }
  .m-section__description { margin: 0; color: var(--muted); font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }

  .m-stack { display: flex; flex-direction: column; gap: var(--m-stack-gap, var(--m-space-3, 12px)); min-width: 0; }
  .m-stack[data-direction="row"] { flex-direction: row; align-items: center; flex-wrap: wrap; }
  .m-grid { display: grid; gap: var(--m-grid-gap, var(--m-space-3, 12px)); grid-template-columns: repeat(auto-fill, minmax(min(var(--m-grid-min, 160px), 100%), 1fr)); }

  .m-split { display: grid; grid-template-columns: minmax(220px, var(--m-split-side, 320px)) minmax(0, 1fr); height: 100%; min-height: 0; }
  .m-split > * { min-height: 0; overflow: auto; }
  .m-split__side { border-right: 1px solid var(--border-light); }
  @container m-app (max-width: 640px) {
    .m-split { grid-template-columns: minmax(0, 1fr); }
    .m-split[data-show="main"] > .m-split__side, .m-split[data-show="side"] > .m-split__main { display: none; }
    .m-split__side { border-right: 0; }
  }

  .m-toolbar { display: flex; align-items: center; flex-wrap: wrap; gap: var(--m-space-2, 8px); min-height: 44px; }
  .m-toolbar__spacer { flex: 1; }

  .m-bottom-nav {
    position: absolute; left: 0; right: 0; bottom: 0; z-index: var(--m-z-sticky, 5);
    display: flex; justify-content: space-around;
    padding: var(--m-space-1, 4px) var(--m-space-2, 8px) calc(var(--m-space-1, 4px) + var(--mobius-safe-bottom, 0px));
    background: var(--bg); border-top: 1px solid var(--border-light);
  }
  .m-bottom-nav__item {
    flex: 1 1 0; min-width: 0; max-width: 120px; min-height: 47px; padding: 0 2px;
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 2px;
    border: 0; border-radius: var(--m-radius-control, 8px); background: transparent; color: var(--muted);
    font: inherit; font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); cursor: pointer;
  }
  .m-bottom-nav__item[aria-current="page"] { color: var(--text); font-weight: var(--m-weight-semibold, 600); }
  @media (hover: hover) { .m-bottom-nav__item:hover { color: var(--text); } }
  .m-bottom-nav__item:active { background: var(--hover-wash, var(--surface-2)); color: var(--text); }
  /* One line, so the bar keeps the 56px the page and the toasts leave for it. */
  .m-bottom-nav__item span { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .m-bottom-nav__item svg { width: var(--m-icon, 20px); height: var(--m-icon, 20px); }

  /* ---------- Focus, shared ---------- */
  :where(.m-app, .m-toasts) :where(button, [href], input, select, textarea, [tabindex], summary):focus-visible {
    outline: var(--m-focus-ring, 2px solid var(--accent)); outline-offset: var(--m-focus-gap, 2px);
  }

  /* ---------- Buttons (same rules as the shell's ui/Button.css) ----------
     Variant, size, tone and state sit in :where(), so each rule weighs one
     class and the order below decides: loading last, over every colour. */
  .m-btn {
    position: relative; display: inline-flex; align-items: center; justify-content: center;
    gap: var(--m-gap, 8px); min-height: var(--m-control-md, 36px); padding: 6px 16px;
    border: 1px solid var(--btn-edge, color-mix(in srgb, var(--text) 12%, transparent));
    border-radius: var(--m-radius-control, 8px);
    background: var(--btn-fill, var(--surface-2)); color: var(--btn-ink, var(--text));
    font: inherit; font-size: 14px; font-weight: 600; line-height: 1.4;
    text-align: center; text-decoration: none; cursor: pointer;
    transition: background-color var(--m-dur-micro, 160ms) var(--m-ease-out, ease-out), border-color var(--m-dur-micro, 160ms) var(--m-ease-out, ease-out), transform var(--m-dur-micro, 160ms) var(--m-ease-out, ease-out);
  }
  .m-btn svg { flex: none; width: 18px; height: 18px; }
  .m-btn:active:not(:disabled):not([aria-disabled="true"]) { transform: scale(0.97); }
  .m-btn:disabled, .m-btn[aria-disabled="true"] { opacity: var(--m-disabled-opacity, 0.6); cursor: not-allowed; }
  .m-btn:where([data-size="sm"]) { min-height: var(--m-control-sm, 32px); padding: 5px 12px; font-size: 13px; }
  .m-btn:where([data-size="lg"]) { min-height: var(--m-control-h, 44px); padding: 10px 18px; }
  .m-btn:where([data-block]) { display: flex; width: 100%; }
  .m-btn:where([data-icon-only]) { padding: 0; width: var(--m-control-md, 36px); }
  .m-btn:where([data-icon-only][data-size="sm"]) { width: var(--m-control-sm, 32px); }
  .m-btn:where([data-icon-only][data-size="lg"]) { width: var(--m-control-h, 44px); }
  .m-btn:where([data-variant="outline"]) { border-color: var(--border); background: transparent; color: var(--text); font-weight: 500; }
  .m-btn:where([data-variant="ghost"]) { border-color: transparent; background: transparent; color: var(--text); font-weight: 500; }
  .m-btn:where([data-variant="ghost"][data-icon-only]) { color: var(--muted); }
  .m-btn:where([data-variant="strong"]) { border-color: transparent; background: var(--strong-fill, var(--text)); color: var(--strong-fg, var(--bg)); }
  .m-btn:where([data-color="danger"]) { border-color: color-mix(in srgb, var(--danger) 45%, var(--border)); background: transparent; color: var(--danger-text, var(--danger)); }
  .m-btn:where([data-color="danger"][data-variant="ghost"]) { border-color: transparent; }
  @media (hover: hover) and (pointer: fine) {
    .m-btn:where(:hover:not(:disabled):not([aria-disabled="true"])) { background: var(--btn-fill-hover, color-mix(in srgb, var(--surface-2) 88%, var(--text))); }
    .m-btn:where([data-variant="outline"], [data-variant="ghost"]):where(:hover:not(:disabled):not([aria-disabled="true"])) { background: var(--hover-wash, var(--surface-2)); }
    .m-btn:where([data-variant="ghost"][data-icon-only]:not([data-color])):where(:hover:not(:disabled):not([aria-disabled="true"])) { color: var(--text); }
    .m-btn:where([data-variant="strong"]):where(:hover:not(:disabled):not([aria-disabled="true"])) { background: color-mix(in srgb, var(--strong-fill, var(--text)) 88%, var(--bg)); }
    .m-btn:where([data-color="danger"]):where(:hover:not(:disabled):not([aria-disabled="true"])) { background: color-mix(in srgb, var(--danger) 10%, transparent); }
  }
  .m-btn:where([data-loading]) { color: transparent; }
  .m-btn > .m-spinner { position: absolute; inset: 0; margin: auto; color: var(--text); }
  .m-btn:where([data-variant="strong"]) > .m-spinner { color: var(--strong-fg, var(--bg)); }
  /* A thumb gets 44px without a taller drawn button. The inset is measured
     from inside the 1px border, so it reaches one pixel further. */
  @media (pointer: coarse) {
    .m-btn:where(:not([data-size="lg"]))::after { position: absolute; inset: -5px 0; content: ""; }
    .m-btn:where([data-size="sm"])::after { inset: -7px 0; }
    .m-btn:where([data-icon-only])::after { inset: min(0px, calc((var(--m-touch-min, 44px) - 100%) / -2)); }
  }

  /* ---------- Fields ---------- */
  .m-field { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
  .m-field__label { font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); font-weight: var(--m-weight-medium, 500); }
  .m-field__hint { margin: 0; color: var(--muted); font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); }
  .m-field__error { margin: 0; color: var(--danger-text, var(--danger)); font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); }
  .m-input, .m-textarea, .m-select {
    width: 100%; min-height: var(--m-control-h, 44px); padding: 10px 12px;
    border: 1px solid var(--border); border-radius: var(--m-radius-control, 8px);
    background: var(--surface); color: var(--text);
    font: inherit; font-size: var(--m-text-body, 14px); line-height: var(--m-leading-body, 20px);
    transition: border-color var(--m-dur-micro, 160ms) ease;
  }
  .m-textarea { min-height: 88px; resize: vertical; }
  .m-input::placeholder, .m-textarea::placeholder { color: var(--muted); opacity: 1; }
  .m-input:focus-visible, .m-textarea:focus-visible, .m-select:focus-visible { outline: none; border-color: var(--focus-edge, var(--accent)); box-shadow: 0 0 0 1px var(--focus-edge, var(--accent)); }
  .m-input[aria-invalid="true"], .m-textarea[aria-invalid="true"], .m-select[aria-invalid="true"] { border-color: var(--danger); }
  .m-input:disabled, .m-textarea:disabled, .m-select:disabled { opacity: var(--m-disabled-opacity, 0.6); cursor: not-allowed; }
  .m-select { appearance: none; padding-right: 36px; cursor: pointer;
    background-image: linear-gradient(45deg, transparent 50%, var(--muted) 50%), linear-gradient(135deg, var(--muted) 50%, transparent 50%);
    background-position: calc(100% - 18px) 50%, calc(100% - 13px) 50%; background-size: 5px 5px; background-repeat: no-repeat; }

  /* Search: one control. The ring follows the field; × keeps its own focus. */
  .m-search { position: relative; display: flex; align-items: center; width: 100%; min-width: 0;
    min-height: var(--m-control-h, 44px); border: 1px solid var(--border); border-radius: var(--m-radius-pill, 999px); background: var(--surface); }
  .m-search:focus-within { border-color: var(--focus-edge, var(--accent)); box-shadow: 0 0 0 1px var(--focus-edge, var(--accent)); }
  .m-search:has([aria-invalid="true"]), .m-seg[aria-invalid="true"] { border-color: var(--danger); }
  .m-search:has(.m-search__input:disabled) { opacity: var(--m-disabled-opacity, 0.6); }
  .m-search__input:disabled { cursor: not-allowed; }
  .m-search__icon { flex: none; width: var(--m-icon-sm, 16px); height: var(--m-icon-sm, 16px); margin-left: 14px; color: var(--muted); pointer-events: none; }
  .m-search__input { flex: 1; min-width: 0; height: 100%; min-height: 42px; padding: 0 8px 0 10px; border: 0; background: transparent; color: var(--text); font: inherit; font-size: var(--m-text-body, 14px); }
  .m-search__input:focus, .m-search__input:focus-visible { outline: none; }
  .m-search__input::placeholder { color: var(--muted); opacity: 1; }
  .m-search__input::-webkit-search-cancel-button { display: none; }
  .m-search__clear { flex: none; display: grid; place-items: center; width: 36px; height: 36px; margin-right: 4px; border: 0; border-radius: 50%; background: transparent; color: var(--muted); cursor: pointer; }
  .m-search__clear svg { width: 16px; height: 16px; }
  @media (pointer: coarse) { .m-search__clear { width: 44px; height: 42px; margin-right: 0; } }
  @media (hover: hover) { .m-search__clear:hover { background: var(--hover-wash, var(--surface-2)); color: var(--text); } }

  /* A phone keeps 16px in fields so iOS does not zoom the frame. After every
     field rule above, which it has to beat at the same weight. */
  @media (pointer: coarse) { .m-input, .m-textarea, .m-select, .m-search__input { font-size: var(--m-text-input-touch, 16px); } }

  /* Check, radio, switch, slider */
  .m-check { display: inline-flex; align-items: flex-start; gap: 10px; min-height: var(--m-touch-min, 44px); padding: 12px 0; cursor: pointer; font-size: var(--m-text-body, 14px); line-height: var(--m-leading-body, 20px); }
  .m-check input { flex: none; width: 18px; height: 18px; margin: 1px 0 0; accent-color: var(--accent-fill, var(--accent)); cursor: inherit; }
  .m-check:has(:disabled) { opacity: var(--m-disabled-opacity, 0.6); cursor: not-allowed; }
  .m-radio-group { display: flex; flex-direction: column; border: 0; margin: 0; padding: 0; min-width: 0; }
  .m-radio-group > legend { padding: 0; margin-bottom: 4px; font-size: var(--m-text-row, 13px); font-weight: var(--m-weight-medium, 500); }

  .m-switch { position: relative; flex: none; width: 36px; height: 22px; padding: 0; border: 0; border-radius: 999px; background: var(--border); cursor: pointer; transition: background-color var(--m-dur-micro, 160ms) ease; }
  .m-switch::before { content: ""; position: absolute; top: 3px; left: 3px; width: 16px; height: 16px; border-radius: 50%; background: var(--text); transition: transform var(--m-dur-micro, 160ms) var(--m-ease-out, ease-out); }
  .m-switch[aria-checked="true"] { background: var(--accent-fill, var(--accent)); }
  .m-switch[aria-checked="true"]::before { transform: translateX(14px); background: var(--accent-fg, #fff); }
  .m-switch:disabled { background: color-mix(in srgb, var(--border) 70%, transparent); cursor: not-allowed; }
  .m-switch:disabled::before { background: var(--muted); }
  .m-switch[aria-checked="true"]:disabled { background: color-mix(in srgb, var(--accent-fill, var(--accent)) 40%, var(--bg)); }
  .m-switch::after { content: ""; position: absolute; inset: -11px -4px; }
  .m-switch-row { display: flex; align-items: center; justify-content: space-between; gap: var(--m-space-3, 12px); min-height: var(--m-touch-min, 44px); cursor: pointer; }
  .m-switch-row__text { min-width: 0; }
  .m-switch-row:has(.m-switch:disabled) { cursor: not-allowed; }
  .m-switch-row:has(.m-switch:disabled) .m-switch-row__text { opacity: var(--m-disabled-opacity, 0.6); }

  .m-slider { width: 100%; min-height: var(--m-touch-min, 44px); accent-color: var(--accent-fill, var(--accent)); background: transparent; cursor: pointer; }
  .m-slider:disabled { opacity: var(--m-disabled-opacity, 0.6); cursor: not-allowed; }

  /* Segmented control and tabs */
  .m-seg { display: inline-flex; gap: 2px; padding: var(--m-seg-pad, 3px); max-width: 100%; overflow: auto hidden; scrollbar-width: none;
    border: 1px solid var(--m-seg-line, var(--border)); border-radius: var(--m-radius-seg, 8px); background: var(--m-seg-fill, var(--bg)); }
  .m-seg[data-block] { display: flex; width: 100%; }
  .m-seg__item { flex: 1 0 auto; min-height: 32px; padding: 4px 12px; border: 0; border-radius: var(--m-radius-seg-thumb, 5px); background: transparent; color: var(--muted);
    font: inherit; font-size: var(--m-text-row, 13px); font-weight: var(--m-weight-medium, 500); white-space: nowrap; cursor: pointer; position: relative; }
  .m-seg__item[aria-checked="true"], .m-seg__item[aria-selected="true"] { background: var(--m-seg-thumb, var(--surface-2)); color: var(--text); font-weight: var(--m-weight-semibold, 600); }
  @media (pointer: coarse) { .m-seg__item::after { content: ""; position: absolute; inset: calc(-1 * var(--m-seg-pad, 3px)) 0; } }

  .m-tabs__list { display: flex; gap: var(--m-space-1, 4px); overflow: auto hidden; scrollbar-width: none; box-shadow: inset 0 -1px 0 var(--border-light); }
  .m-tabs__tab { position: relative; flex: none; min-height: var(--m-touch-min, 44px); padding: 0 12px; border: 0; background: transparent; color: var(--muted);
    font: inherit; font-size: var(--m-text-body, 14px); font-weight: var(--m-weight-medium, 500); cursor: pointer; }
  .m-tabs__tab[aria-selected="true"] { color: var(--text); font-weight: var(--m-weight-semibold, 600); }
  .m-tabs__tab[aria-selected="true"]::after { content: ""; position: absolute; left: 12px; right: 12px; bottom: 0; height: 2px; border-radius: 2px; background: var(--text); }
  .m-tabs__tab:focus-visible { outline-offset: -2px; }
  .m-tabs__list.m-seg { box-shadow: none; }
  .m-tabs__list.m-seg:not([data-block]) { width: fit-content; }
  .m-seg__item:disabled, .m-tabs__tab:disabled { opacity: var(--m-disabled-opacity, 0.6); cursor: not-allowed; }
  .m-tabs__panel { padding-top: var(--m-space-4, 16px); }
  @media (hover: hover) { .m-tabs__tab:hover:not(:disabled) { color: var(--text); } }

  /* ---------- Content ---------- */
  .m-card { display: flex; flex-direction: column; gap: var(--m-space-2, 8px); padding: var(--m-space-4, 16px); border: 1px solid var(--border-light); border-radius: var(--m-radius-card, 12px); background: var(--surface); color: inherit; text-align: left; min-width: 0; }
  .m-card[data-variant="plain"] { border-color: transparent; background: transparent; padding: 0; }
  .m-card[data-interactive] { cursor: pointer; font: inherit; width: 100%; transition: background-color var(--m-dur-micro, 160ms) ease; }
  .m-card[data-selected] { background: var(--sel-fill, var(--surface-2)); border-color: var(--focus-edge, var(--border)); }
  @media (hover: hover) { .m-card[data-interactive]:hover:not(:disabled, [data-selected], [aria-disabled="true"]) { background: color-mix(in srgb, var(--surface) 92%, var(--text)); } }
  .m-card[data-interactive]:active:not(:disabled, [aria-disabled="true"]) { background: color-mix(in srgb, var(--surface) 86%, var(--text)); }
  .m-card:disabled, .m-card[aria-disabled="true"] { opacity: var(--m-disabled-opacity, 0.6); cursor: not-allowed; }
  .m-card__title { margin: 0; font-size: var(--m-text-read, 15px); line-height: var(--m-leading-read, 24px); font-weight: var(--m-weight-semibold, 600); }
  .m-card__body { margin: 0; color: var(--muted); font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }

  .m-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; }
  .m-list[data-inset] { border: 1px solid var(--border-light); border-radius: var(--m-radius-card, 12px); background: var(--surface); overflow: hidden; }
  .m-row { position: relative; display: flex; align-items: center; gap: var(--m-space-3, 12px); width: 100%; min-height: 52px; padding: var(--m-space-2, 8px) var(--m-space-3, 12px);
    border: 0; border-radius: var(--m-radius-row, 8px); background: transparent; color: inherit; font: inherit; text-align: left; text-decoration: none; }
  .m-list[data-inset] .m-row { border-radius: 0; }
  .m-list[data-inset] > li + li > .m-row::before { content: ""; position: absolute; top: 0; left: var(--m-space-3, 12px); right: 0; border-top: 1px solid var(--border-light); }
  .m-list > li[data-action] { position: relative; display: flex; align-items: center; }
  .m-list > li[data-action] > .m-row { flex: 1; min-width: 0; }
  .m-list[data-inset] > li + li[data-action] > .m-row::before { right: auto; width: 100vw; pointer-events: none; }
  .m-row__action { flex: none; display: flex; align-items: center; padding-right: var(--m-space-3, 12px); }
  .m-row[data-interactive] { cursor: pointer; }
  .m-row[aria-current="true"], .m-row[aria-selected="true"], .m-row[data-selected] { background: var(--sel-fill, var(--surface-2)); }
  .m-row:disabled, .m-row[aria-disabled="true"] { opacity: var(--m-disabled-opacity, 0.6); cursor: not-allowed; }
  @media (hover: hover) { .m-row[data-interactive]:hover:not(:disabled, [data-selected], [aria-current="true"], [aria-selected="true"]) { background: var(--hover-wash, var(--surface-2)); } }
  .m-row[data-interactive]:active:not(:disabled) { background: color-mix(in srgb, var(--surface-2) 88%, var(--text)); }
  .m-row:focus-visible { outline-offset: -2px; }
  .m-row__lead { flex: none; display: grid; place-items: center; }
  .m-row__text { flex: 1; min-width: 0; display: flex; flex-direction: column; }
  .m-row__title { font-size: var(--m-text-body, 14px); line-height: var(--m-leading-body, 20px); font-weight: var(--m-weight-medium, 500); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .m-row:is([aria-current="true"], [aria-selected="true"], [data-selected]) .m-row__title { font-weight: var(--m-weight-semibold, 600); }
  .m-row__subtitle { color: var(--muted); font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  /* A state inside the subtitle is part of that line of text. */
  .m-row__subtitle .m-status { gap: 7px; font: inherit; }
  .m-row[data-wrap] .m-row__title, .m-row[data-wrap] .m-row__subtitle { white-space: normal; }
  .m-row__trail { flex: 0 1 auto; min-width: min-content; max-width: 50%; display: flex; align-items: center; gap: var(--m-space-2, 8px); color: var(--muted); font-size: var(--m-text-row, 13px); }
  .m-row__trail .m-status { overflow-wrap: break-word; }
  .m-row__chevron { flex: none; width: 16px; height: 16px; color: var(--muted); }

  .m-avatar { flex: none; display: inline-grid; place-items: center; width: var(--m-avatar, 32px); height: var(--m-avatar, 32px); border-radius: 50%; overflow: hidden;
    background: var(--surface-2); color: var(--text); font-size: calc(var(--m-avatar, 32px) * 0.4); font-weight: var(--m-weight-semibold, 600); }
  .m-avatar img { width: 100%; height: 100%; object-fit: cover; }
  .m-app-icon { flex: none; display: inline-grid; place-items: center; width: var(--m-app-icon, 40px); height: var(--m-app-icon, 40px); border-radius: 22%; overflow: hidden; background: var(--surface-2); line-height: 1; font-size: calc(var(--m-app-icon, 40px) * 0.35); font-weight: var(--m-weight-semibold, 600); }
  .m-app-icon:has(img) { background: none; }
  .m-app-icon img { width: 100%; height: 100%; object-fit: cover; }

  .m-badge { display: inline-flex; width: fit-content; align-items: center; gap: 4px; min-height: 20px; padding: 2px 8px; border-radius: var(--m-radius-pill, 999px);
    background: var(--surface-2); color: var(--text); font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); font-weight: var(--m-weight-medium, 500); white-space: nowrap; }
  /* A chosen row or card may have the same fill as these, so they step off it. */
  :is(.m-row:is([aria-current="true"], [aria-selected="true"], [data-selected]), .m-card[data-selected]) :is(:is(.m-app-icon, .m-avatar):not(:has(img)), .m-badge:not([data-tone])) { background: color-mix(in srgb, var(--surface-2) 88%, var(--text)); }
  .m-badge[data-tone="count"] { min-width: 20px; justify-content: center; padding: 2px 6px; background: var(--accent-fill, var(--accent)); color: var(--accent-fg, #fff); font-weight: var(--m-weight-semibold, 600); }
  .m-badge[data-tone="danger"] { background: color-mix(in srgb, var(--danger) 14%, transparent); color: var(--danger-text, var(--danger)); }
  .m-badge[data-tone="success"] { background: color-mix(in srgb, var(--green) 14%, transparent); color: var(--green-text, var(--green)); }
  .m-badge[data-tone="warning"] { background: color-mix(in srgb, var(--warning-fill, var(--warning)) 16%, transparent); color: var(--warning-text, var(--warning)); }

  .m-status { display: inline-flex; align-items: center; gap: 8px; padding-left: var(--m-dot-ring, 3px); color: var(--muted); font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }
  .m-status__dot { flex: none; width: 8px; height: 8px; border-radius: 50%; color: var(--muted); background: currentColor;
    box-shadow: 0 0 0 var(--m-dot-ring, 3px) color-mix(in srgb, currentColor var(--m-dot-ring-mix, 22%), transparent); }
  .m-status[data-state="running"] .m-status__dot { color: var(--m-dot-accent, var(--accent)); }
  .m-status[data-state="success"] .m-status__dot { color: var(--m-dot-green, var(--green)); }
  .m-status[data-state="waiting"] .m-status__dot { color: var(--m-dot-warning, var(--warning-fill, var(--warning))); }
  .m-status[data-state="error"] .m-status__dot { color: var(--m-dot-danger, var(--danger)); }
  .m-status[data-state="running"] .m-status__dot { animation: m-pulse 1.4s ease-in-out infinite; }

  .m-divider { border: 0; border-top: 1px solid var(--border-light); margin: var(--m-space-3, 12px) 0; width: 100%; }
  .m-divider[data-orientation="vertical"] { border-top: 0; border-left: 1px solid var(--border-light); width: auto; height: auto; align-self: stretch; margin: 0 var(--m-space-2, 8px); }

  /* Positioned, so a hidden caption stays in here and cannot make the app scroll. */
  .m-table-wrap { position: relative; width: 100%; overflow-x: auto; border: 1px solid var(--border-light); border-radius: var(--m-radius-card, 12px); }
  .m-table { width: 100%; border-collapse: collapse; overflow-wrap: break-word; font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }
  .m-table th { background: var(--surface); color: var(--muted); font-weight: var(--m-weight-medium, 500); text-align: left; white-space: nowrap; }
  .m-table th, .m-table td { padding: 10px 12px; border-bottom: 1px solid var(--border-light); vertical-align: top; }
  .m-table tr:last-child td { border-bottom: 0; }
  .m-table td[data-numeric], .m-table th[data-numeric] { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }

  .m-code { position: relative; margin: 0; border: 1px solid var(--border-light); border-radius: var(--m-radius-card, 12px); background: var(--surface); overflow: hidden; }
  .m-code__head { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-height: 36px; padding: 4px 4px 4px 12px; border-bottom: 1px solid var(--border-light); color: var(--muted); font-size: var(--m-text-secondary, 12px); }
  .m-code__head > span { min-width: 0; overflow-wrap: anywhere; }
  .m-code__head > .m-btn { flex: none; }
  .m-code pre { margin: 0; padding: 12px; overflow: auto; font-family: var(--mono); font-size: 13px; line-height: 20px; white-space: pre; tab-size: 2; }
  .m-code pre:focus-visible { outline-offset: -2px; }

  .m-file { display: flex; flex-wrap: wrap; align-items: center; gap: var(--m-space-2, 8px) var(--m-space-3, 12px); min-height: 56px; padding: var(--m-space-2, 8px) var(--m-space-3, 12px); border: 1px solid var(--border-light); border-radius: var(--m-radius-card, 12px); background: var(--surface); min-width: 0; }
  .m-file__thumb { flex: none; width: 40px; height: 40px; border-radius: var(--m-radius-control, 8px); background: var(--surface-2); display: grid; place-items: center; overflow: hidden; color: var(--muted); font-size: var(--m-fs-12, 12px); font-weight: 600; text-transform: uppercase; }
  .m-file__thumb svg { width: var(--m-icon, 20px); height: var(--m-icon, 20px); }
  .m-file__thumb img { width: 100%; height: 100%; object-fit: cover; }
  .m-file__text { flex: 1 1 180px; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
  .m-file__actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: var(--m-space-1, 4px); margin-left: auto; }
  .m-file__name { display: block; font-size: var(--m-text-body, 14px); line-height: var(--m-leading-body, 20px); font-weight: var(--m-weight-medium, 500); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .m-file__meta { color: var(--muted); font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); }

  /* ---------- Overlays ---------- */
  .m-dialog-root { border: 0; padding: 0; margin: auto; max-width: none; max-height: none; background: transparent; color: var(--text); overflow: visible; }
  .m-dialog-root::backdrop { background: var(--m-backdrop, rgba(0, 0, 0, .4)); }
  .m-dialog {
    display: flex; flex-direction: column; width: min(var(--m-dialog-w, 440px), calc(100vw - 32px)); max-height: calc(100dvh - 32px);
    background: var(--m-dialog-fill, var(--surface)); border: 1px solid var(--m-dialog-line, var(--border));
    border-radius: var(--m-radius-dialog, 16px); box-shadow: var(--m-dialog-shadow, 0 30px 80px -24px rgba(0, 0, 0, .6));
    font-family: var(--font); color: var(--text); overflow: hidden;
  }
  .m-dialog__head { display: flex; align-items: flex-start; gap: var(--m-space-3, 12px); padding: var(--m-space-4, 16px) var(--m-space-4, 16px) var(--m-space-2, 8px); }
  .m-dialog__title { flex: 1; margin: 0; padding-top: 6px; font-size: var(--m-text-sheet-title, 18px); line-height: var(--m-leading-sheet-title, 24px); font-weight: var(--m-weight-semibold, 600); }
  .m-dialog__body { flex: 1; min-height: 0; overflow-y: auto; padding: 0 var(--m-space-4, 16px) var(--m-space-4, 16px); color: var(--text); font-size: var(--m-text-body, 14px); line-height: var(--m-leading-body, 20px); }
  .m-dialog__body > p { margin: 0 0 var(--m-space-3, 12px); color: var(--muted); }
  .m-dialog__foot { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: var(--m-space-2, 8px); padding: var(--m-space-3, 12px) var(--m-space-4, 16px) var(--m-space-4, 16px); }
  .m-dialog__foot > .m-btn { flex: 1 1 120px; }
  @container m-app (min-width: 521px) { .m-dialog__foot > .m-btn { flex: 0 0 auto; } }
  /* A sheet: the bottom of the frame on a phone, the same window elsewhere. */
  .m-dialog-root[data-placement="bottom"], .m-dialog-root[data-placement="auto"][data-narrow] { margin: auto 0 0; width: 100%; }
  .m-dialog-root[data-placement="bottom"] .m-dialog, .m-dialog-root[data-placement="auto"][data-narrow] .m-dialog {
    width: 100%; max-height: calc(100dvh - 24px); border-bottom: 0; border-radius: var(--m-radius-sheet, 16px) var(--m-radius-sheet, 16px) 0 0;
    padding-bottom: var(--mobius-safe-bottom, 0px);
  }
  .m-dialog-root[open] .m-dialog { animation: m-rise var(--m-dur-ui, 320ms) var(--m-ease-out, ease-out); }

  .m-popover {
    position: fixed; z-index: var(--m-z-popover, 100); min-width: 180px; max-width: min(320px, calc(100vw - 16px)); max-height: min(360px, calc(100dvh - 16px)); overflow-y: auto;
    padding: 4px; background: var(--m-menu-fill, var(--surface)); border: 1px solid var(--m-menu-line, var(--border-light));
    border-radius: var(--m-radius-menu, 12px); box-shadow: var(--m-menu-shadow, 0 14px 38px rgba(0, 0, 0, .38)); color: var(--text);
    font-family: var(--font); font-size: var(--m-text-body, 14px);
  }
  .m-popover[data-plain] { padding: var(--m-space-3, 12px); }
  .m-menu__row { display: flex; align-items: center; gap: 10px; width: 100%; min-height: 36px; padding: 8px 10px; border: 0; border-radius: var(--m-radius-menu-row, 8px);
    background: transparent; color: var(--text); font: inherit; font-size: var(--m-text-body, 14px); text-align: left; cursor: pointer; }
  .m-menu__row svg { flex: none; width: 18px; height: 18px; color: var(--muted); }
  .m-menu__row[data-danger] { color: var(--danger-text, var(--danger)); }
  .m-menu__row[data-danger] svg { color: currentColor; }
  .m-menu__row:disabled, .m-menu__row[aria-disabled="true"] { opacity: var(--m-disabled-opacity, 0.6); cursor: not-allowed; }
  .m-menu__row:focus-visible { outline: none; background: var(--hover-wash, var(--surface-2)); }
  @media (hover: hover) { .m-menu__row:hover:not(:disabled) { background: var(--hover-wash, var(--surface-2)); } }
  @media (pointer: coarse) { .m-menu__row { min-height: var(--m-touch-min, 44px); } }
  .m-menu__sep { height: 1px; margin: 4px 6px; background: var(--border-light); }

  .m-tooltip { position: fixed; z-index: var(--m-z-toast, 1100); max-width: 240px; padding: 6px 8px; border-radius: 6px; background: var(--strong-fill, var(--text)); color: var(--strong-fg, var(--bg));
    font-family: var(--font); font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); pointer-events: none; }

  /* ---------- Feedback ---------- */
  .m-toasts { position: fixed; left: 50%; bottom: calc(var(--m-space-4, 16px) + var(--m-bottom-nav-h, 0px) + var(--mobius-safe-bottom, 0px)); z-index: var(--m-z-toast, 1100);
    display: flex; flex-direction: column; align-items: center; gap: 8px; width: min(420px, calc(100vw - 32px)); transform: translateX(-50%); pointer-events: none;
    font-family: var(--font); line-height: var(--m-leading-body, 20px); overflow-wrap: anywhere; }
  /* The region stands beside the app's root, so it takes the bar's height here. */
  .m-app[data-bottom-nav] ~ .m-toasts { --m-bottom-nav-h: 56px; }
  .m-toast { display: flex; align-items: center; gap: var(--m-space-3, 12px); width: 100%; min-height: 44px; padding: 8px 8px 8px 14px; pointer-events: auto;
    border: 1px solid var(--border); border-radius: var(--m-radius-card, 12px); background: var(--surface); color: var(--text); box-shadow: 0 12px 32px rgba(0, 0, 0, .28);
    font-size: var(--m-text-body, 14px); animation: m-rise var(--m-dur-ui, 320ms) var(--m-ease-out, ease-out); }
  .m-toast__text { flex: 1; min-width: 0; }
  .m-toast[data-tone="danger"] { border-color: color-mix(in srgb, var(--danger) 45%, var(--border)); }
  .m-toast[data-tone="success"] .m-toast__mark { background: var(--green); }
  .m-toast[data-tone="danger"] .m-toast__mark { background: var(--danger); }
  .m-toast__mark { flex: none; width: 8px; height: 8px; border-radius: 50%; background: var(--accent); }

  .m-banner, .m-alert { display: flex; align-items: flex-start; gap: var(--m-space-3, 12px); padding: var(--m-space-3, 12px) var(--m-space-4, 16px);
    border: 1px solid var(--border-light); border-radius: var(--m-radius-card, 12px); background: var(--surface); font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }
  .m-banner { align-items: center; border-radius: 0; border-width: 0 0 1px; }
  .m-banner .m-alert__mark { margin-top: 0; }
  .m-alert__mark { flex: none; width: 8px; height: 8px; margin-top: 6px; border-radius: 50%; background: var(--accent); }
  .m-alert[data-tone="danger"] .m-alert__mark, .m-banner[data-tone="danger"] .m-alert__mark { background: var(--danger); }
  .m-alert[data-tone="success"] .m-alert__mark, .m-banner[data-tone="success"] .m-alert__mark { background: var(--green); }
  .m-alert[data-tone="warning"] .m-alert__mark, .m-banner[data-tone="warning"] .m-alert__mark { background: var(--warning-fill, var(--warning)); }
  .m-alert[data-tone="danger"] { border-color: color-mix(in srgb, var(--danger) 40%, var(--border)); }
  .m-alert__text { flex: 1; min-width: 0; }
  .m-alert__title { margin: 0; font-weight: var(--m-weight-semibold, 600); font-size: var(--m-text-body, 14px); }
  .m-alert__body { margin: 2px 0 0; color: var(--muted); }
  .m-alert__actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }

  .m-spinner { display: inline-block; flex: none; width: var(--m-spinner, 20px); height: var(--m-spinner, 20px); border-radius: 50%;
    border: 2px solid color-mix(in srgb, currentColor 22%, transparent); border-top-color: var(--accent); animation: m-spin 0.8s linear infinite; color: var(--accent); }
  .m-skeleton { display: block; border-radius: var(--m-radius-control, 8px); background: linear-gradient(90deg, var(--surface) 0%, var(--surface-2) 50%, var(--surface) 100%); background-size: 200% 100%; animation: m-shimmer 1.4s ease-in-out infinite; }
  .m-progress { width: 100%; height: 6px; border-radius: 999px; background: color-mix(in srgb, var(--text) 10%, transparent); overflow: hidden; }
  .m-progress__bar { height: 100%; border-radius: inherit; background: var(--accent); transition: width var(--m-dur-ui, 320ms) var(--m-ease-out, ease-out); }
  .m-progress[data-indeterminate] .m-progress__bar { width: 40% !important; animation: m-indeterminate 1.2s ease-in-out infinite; }

  .m-state { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: var(--m-space-2, 8px); min-height: 220px; padding: var(--m-space-8, 32px) var(--m-space-4, 16px); text-align: center; }
  .m-state__mark { display: grid; place-items: center; width: 48px; height: 48px; margin-bottom: var(--m-space-2, 8px); border-radius: 50%; background: var(--surface-2); color: var(--muted); }
  .m-state__mark svg { width: 24px; height: 24px; }
  .m-state[data-tone="danger"] .m-state__mark { background: color-mix(in srgb, var(--danger) 14%, transparent); color: var(--danger-text, var(--danger)); }
  .m-state__title { margin: 0; font-size: var(--m-text-read, 15px); line-height: var(--m-leading-read, 24px); font-weight: var(--m-weight-semibold, 600); }
  .m-state__body { margin: 0; max-width: 340px; color: var(--muted); font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }
  .m-state__actions { display: flex; flex-wrap: wrap; justify-content: center; gap: var(--m-space-2, 8px); margin-top: var(--m-space-3, 12px); }
  @container m-app (max-height: 360px) { .m-state { min-height: 0; padding-block: var(--m-space-4, 16px); } .m-state__mark { display: none; } }

  .m-visually-hidden { position: absolute !important; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; border: 0; }

  @keyframes m-spin { to { transform: rotate(360deg); } }
  @keyframes m-pulse { 50% { opacity: .45; } }
  @keyframes m-shimmer { from { background-position: 100% 0; } to { background-position: -100% 0; } }
  @keyframes m-indeterminate { from { transform: translateX(-100%); } to { transform: translateX(250%); } }
  @keyframes m-rise { from { opacity: 0; transform: translateY(8px); } }

  @media (prefers-reduced-motion: reduce) {
    .m-app *, .m-dialog, .m-toast, .m-popover { animation-duration: 1ms !important; animation-iteration-count: 1 !important; transition-duration: 1ms !important; }
    .m-spinner { animation: m-spin 1.6s linear infinite !important; }
    .m-progress[data-indeterminate] .m-progress__bar { animation: m-indeterminate 2.4s ease-in-out infinite !important; }
    .m-btn:active:not(:disabled):not([aria-disabled="true"]) { transform: none; }
  }
  @media (forced-colors: active) {
    .m-btn, .m-input, .m-textarea, .m-select, .m-search, .m-card, .m-seg { border-color: ButtonText; }
    .m-btn:disabled, .m-btn[aria-disabled="true"] { border-color: GrayText; color: GrayText; opacity: 1; }
    .m-switch { border: 1px solid ButtonText; }
    .m-switch::before { top: 2px; left: 2px; background: ButtonText; }
    .m-switch[aria-checked="true"] { background: Highlight; }
    .m-switch[aria-checked="true"]::before { background: HighlightText; }
    .m-seg__item:is([aria-checked="true"], [aria-selected="true"]) { background: Highlight; color: HighlightText; }
    .m-tabs__tab[aria-selected="true"]::after { background: Highlight; }
    .m-menu__row:focus-visible { outline: 2px solid Highlight; outline-offset: -2px; }
    .m-progress { border: 1px solid ButtonText; }
    .m-progress__bar { background: Highlight; }
  }
`
