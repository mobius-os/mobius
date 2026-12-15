/* Pure parts of the pane-overlay check (check-pane-overlays.mjs), kept free of
   file access so they can be unit tested. */

/** Selectors of the CSS rules that declare `position: fixed`. Nested at-rule
 *  blocks are searched too; a selector list is reported as written. */
export function fixedPositionSelectors(css) {
  const source = css.replace(/\/\*[\s\S]*?\*\//g, '')
  const selectors = []
  for (const match of source.matchAll(/([^{};]+)\{([^{}]*)\}/g)) {
    if (!/(^|[;\s])position\s*:\s*fixed\s*(!important\s*)?(;|$)/.test(match[2])) continue
    selectors.push(match[1].trim().replace(/\s+/g, ' '))
  }
  return selectors
}

/** How many `createPortal(…)` calls in a module mount straight into
 *  `document.body` instead of a pane host. */
export function bodyPortalCount(source) {
  let count = 0
  let from = 0
  for (;;) {
    const start = source.indexOf('createPortal(', from)
    if (start === -1) return count
    let depth = 0
    let end = start + 'createPortal'.length
    for (; end < source.length; end += 1) {
      const char = source[end]
      if (char === '(') depth += 1
      else if (char === ')') { depth -= 1; if (depth === 0) break }
    }
    if (/,\s*document\.body\s*,?\s*$/.test(source.slice(start, end))) count += 1
    from = end
  }
}

/** Compare what the sources contain with the allowlist. Every finding needs
 *  an entry with a reason; every entry must still match something. */
export function paneOverlayFailures({ fixed, portals }, allowlist) {
  const failures = []
  const allowedFixed = allowlist.fixed || {}
  for (const [file, selectors] of Object.entries(fixed)) {
    for (const selector of selectors) {
      if (!allowedFixed[file]?.[selector]) {
        failures.push(`${file}: \`${selector}\` uses position: fixed. Pane overlays use the pane host (PaneHost.jsx); a window-scoped surface needs an allowlist entry saying why.`)
      }
    }
  }
  for (const [file, entries] of Object.entries(allowedFixed)) {
    for (const [selector, reason] of Object.entries(entries)) {
      if (!String(reason || '').trim()) failures.push(`${file}: \`${selector}\` has no reason`)
      if (!fixed[file]?.includes(selector)) failures.push(`${file}: obsolete entry \`${selector}\``)
    }
  }
  for (const [file, count] of Object.entries(portals)) {
    if (count > 0) failures.push(`${file}: createPortal into document.body. Use useOverlayHost() (pane) or useOverlayHost('window') (PaneHost.jsx).`)
  }
  return failures
}
