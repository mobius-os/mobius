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
  .m-app { container: m-app / inline-size; }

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

  /* ---------- Focus, shared ---------- */
  :where(.m-app) :where(button, [href], input, select, textarea, [tabindex], summary):focus-visible {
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

  /* ---------- Feedback ---------- */
  .m-spinner { display: inline-block; flex: none; width: var(--m-spinner, 20px); height: var(--m-spinner, 20px); border-radius: 50%;
    border: 2px solid color-mix(in srgb, currentColor 22%, transparent); border-top-color: var(--accent); animation: m-spin 0.8s linear infinite; color: var(--accent); }

  @keyframes m-spin { to { transform: rotate(360deg); } }

  @media (prefers-reduced-motion: reduce) {
    .m-app * { animation-duration: 1ms !important; animation-iteration-count: 1 !important; transition-duration: 1ms !important; }
    .m-spinner { animation: m-spin 1.6s linear infinite !important; }
    .m-btn:active:not(:disabled):not([aria-disabled="true"]) { transform: none; }
  }
  @media (forced-colors: active) {
    .m-btn { border-color: ButtonText; }
    .m-btn:disabled, .m-btn[aria-disabled="true"] { border-color: GrayText; color: GrayText; opacity: 1; }
  }
`
