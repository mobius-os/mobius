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
  .m-app-icon { flex: none; display: inline-grid; place-items: center; width: var(--m-app-icon, 40px); height: var(--m-app-icon, 40px); border-radius: 22%; overflow: hidden; background: var(--surface-2); line-height: 1; font-size: calc(var(--m-app-icon, 40px) * 0.35); font-weight: var(--m-weight-semibold, 600); }
  .m-app-icon:has(img) { background: none; }
  .m-app-icon img { width: 100%; height: 100%; object-fit: cover; }

  .m-badge { display: inline-flex; width: fit-content; align-items: center; gap: 4px; min-height: 20px; padding: 2px 8px; border-radius: var(--m-radius-pill, 999px);
    background: var(--surface-2); color: var(--text); font-size: var(--m-text-secondary, 12px); line-height: var(--m-leading-secondary, 16px); font-weight: var(--m-weight-medium, 500); white-space: nowrap; }
  /* A chosen row or card may have the same fill as these, so they step off it. */
  :is(.m-row:is([aria-current="true"], [aria-selected="true"], [data-selected]), .m-card[data-selected]) :is(.m-app-icon:not(:has(img)), .m-badge:not([data-tone])) { background: color-mix(in srgb, var(--surface-2) 88%, var(--text)); }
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

  /* ---------- Feedback ---------- */
  .m-alert { display: flex; align-items: flex-start; gap: var(--m-space-3, 12px); padding: var(--m-space-3, 12px) var(--m-space-4, 16px);
    border: 1px solid var(--border-light); border-radius: var(--m-radius-card, 12px); background: var(--surface); font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }
  .m-alert__mark { flex: none; width: 8px; height: 8px; margin-top: 6px; border-radius: 50%; background: var(--accent); }
  .m-alert[data-tone="danger"] .m-alert__mark { background: var(--danger); }
  .m-alert[data-tone="success"] .m-alert__mark { background: var(--green); }
  .m-alert[data-tone="warning"] .m-alert__mark { background: var(--warning-fill, var(--warning)); }
  .m-alert[data-tone="danger"] { border-color: color-mix(in srgb, var(--danger) 40%, var(--border)); }
  .m-alert__text { flex: 1; min-width: 0; }
  .m-alert__title { margin: 0; font-weight: var(--m-weight-semibold, 600); font-size: var(--m-text-body, 14px); }
  .m-alert__body { margin: 2px 0 0; color: var(--muted); }
  .m-alert__actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }

  .m-spinner { display: inline-block; flex: none; width: var(--m-spinner, 20px); height: var(--m-spinner, 20px); border-radius: 50%;
    border: 2px solid color-mix(in srgb, currentColor 22%, transparent); border-top-color: var(--accent); animation: m-spin 0.8s linear infinite; color: var(--accent); }

  .m-state { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: var(--m-space-2, 8px); min-height: 220px; padding: var(--m-space-8, 32px) var(--m-space-4, 16px); text-align: center; }
  .m-state__mark { display: grid; place-items: center; width: 48px; height: 48px; margin-bottom: var(--m-space-2, 8px); border-radius: 50%; background: var(--surface-2); color: var(--muted); }
  .m-state__mark svg { width: 24px; height: 24px; }
  .m-state[data-tone="danger"] .m-state__mark { background: color-mix(in srgb, var(--danger) 14%, transparent); color: var(--danger-text, var(--danger)); }
  .m-state__title { margin: 0; font-size: var(--m-text-read, 15px); line-height: var(--m-leading-read, 24px); font-weight: var(--m-weight-semibold, 600); }
  .m-state__body { margin: 0; max-width: 340px; color: var(--muted); font-size: var(--m-text-row, 13px); line-height: var(--m-leading-row, 20px); }
  .m-state__actions { display: flex; flex-wrap: wrap; justify-content: center; gap: var(--m-space-2, 8px); margin-top: var(--m-space-3, 12px); }
  @container m-app (max-height: 360px) { .m-state { min-height: 0; padding-block: var(--m-space-4, 16px); } .m-state__mark { display: none; } }

  @keyframes m-spin { to { transform: rotate(360deg); } }
  @keyframes m-pulse { 50% { opacity: .45; } }

  @media (prefers-reduced-motion: reduce) {
    .m-app * { animation-duration: 1ms !important; animation-iteration-count: 1 !important; transition-duration: 1ms !important; }
    .m-spinner { animation: m-spin 1.6s linear infinite !important; }
    .m-btn:active:not(:disabled):not([aria-disabled="true"]) { transform: none; }
  }
  @media (forced-colors: active) {
    .m-btn, .m-card { border-color: ButtonText; }
    .m-btn:disabled, .m-btn[aria-disabled="true"] { border-color: GrayText; color: GrayText; opacity: 1; }
  }
`
