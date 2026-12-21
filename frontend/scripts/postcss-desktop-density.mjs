/**
 * Desktop density at whole pixels.
 *
 * The desktop shell used to run under a document-level `zoom: 0.9`, which put
 * every size on fractional pixels (14px text painted at 12.6px, 1px edges at
 * 0.9px) and read softer than other desktop apps. This build step keeps that
 * density without the zoom: after every rule that sets a px or rem length it
 * emits a desktop copy (min-width 1024px, inside the shell only) with those
 * lengths scaled by 0.9 and rounded to whole pixels.
 *
 * - The copy repeats the rule's declarations from the first scaled one to the
 *   end, in their original order, so a later declaration that refines an
 *   earlier one (`border: 1.5px solid` then `border-top: 0`, `font:` then
 *   `font-variant-numeric`) still wins on desktop.
 * - The copy follows its source rule directly and its selectors keep their
 *   specificity (the shell gate is a zero-specificity `:where()`), so later
 *   rules override it exactly as they override the source.
 * - px rounds to whole pixels, box sizes to even pixels (a glyph centred in
 *   its button stays centred: 28 in 40 becomes 26 in 36, not 25 in 36), and
 *   anything of at least 1px stays at least 1px. rem stays rem-relative, so
 *   the reader's browser font size still applies, rounded with CSS round().
 * - Rules desktop never matches (max-width below 1024px) and keyframes,
 *   @font-face and the like are left alone. Touch-only rules are scaled too:
 *   a landscape iPad is 1024px wide and the old zoom covered it whole.
 */
import {
  densityRound,
  DESKTOP_DENSITY,
  DESKTOP_DENSITY_CLASS,
  DESKTOP_DENSITY_MEDIA,
} from '../src/lib/desktopDensity.js'

export { DESKTOP_DENSITY, DESKTOP_DENSITY_CLASS, DESKTOP_DENSITY_MEDIA }

const LENGTH = /(-?\d*\.?\d+)(px|rem)\b/g
const SKIP_AT_RULES = new Set(['keyframes', '-webkit-keyframes', 'font-face', 'page', 'property'])
const SKIP_PROPS = new Set(['scroll-margin', 'scroll-padding'])
const EVEN_PROPS = new Set([
  'grid-template-columns', 'grid-template-rows', 'grid-auto-columns', 'grid-auto-rows',
  'width', 'height', 'min-width', 'min-height', 'inline-size', 'block-size',
  'min-inline-size', 'min-block-size', 'flex-basis', 'flex',
])
const GATE = `:where(html.${DESKTOP_DENSITY_CLASS})`
// Text never drops below the smallest step of the type scale (11px):
// 11px stays 11px and 12px becomes 11px, instead of 10px and 11px.
const TEXT_PROPS = new Set(['font-size', 'font'])
export const TEXT_FLOOR_PX = 11

function trim(n) {
  return String(Number(n.toFixed(4)))
}

// Value pieces that are never lengths: url(...) (quoted or not), quoted
// strings, and custom-property names such as var(--gap-10px).
const NOT_A_LENGTH = /(url\(\s*(?:"[^"]*"|'[^']*'|[^)]*)\s*\)|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|--[\w-]+)/

export function scalePx(value, factor = DESKTOP_DENSITY, options = {}) {
  return value.split(NOT_A_LENGTH).map((part, i) => (i % 2
    ? part
    : scaleLengths(part, factor, options))).join('')
}

function scaleLengths(value, factor, { even = false, custom = false, floor = 0 } = {}) {
  return value.replace(LENGTH, (whole, raw, unit) => {
    const n = Number(raw)
    if (!Number.isFinite(n) || n === 0) return whole
    if (unit === 'rem') {
      // Custom properties are building blocks (Tailwind's --spacing is
      // multiplied before use) and must stay valid where round() is unknown:
      // they scale unrounded. Plain declarations round to whole pixels at the
      // reader's own root size; a browser without round() drops the copy and
      // keeps the phone size.
      if (custom) return `${trim(n * factor)}rem`
      const step = even && Math.abs(n * 16) % 2 === 0 ? '2px' : '1px'
      return `round(${trim(n * factor)}rem, ${step})`
    }
    if (Math.abs(n) < 1) return whole
    const scaled = densityRound(n, factor, { even })
    if (floor && n >= floor && scaled < floor) return `${floor}px`
    return `${scaled}px`
  })
}

// Where the first compound of a selector ends, and where its pseudo-element
// (which must stay last) begins.
function firstCompoundInsertAt(selector) {
  let depth = 0
  for (let i = 0; i < selector.length; i += 1) {
    const ch = selector[i]
    if (ch === '(' || ch === '[') depth += 1
    else if (ch === ')' || ch === ']') depth -= 1
    else if (ch === '\\') i += 1 // an escaped character belongs to the name
    else if (depth === 0) {
      if (/[\s>+~]/.test(ch)) return i
      if (ch === ':' && (selector[i + 1] === ':'
        || /^:(before|after|first-line|first-letter)\b/i.test(selector.slice(i)))) return i
    }
  }
  return selector.length
}

/**
 * One selector, gated on a class of <html> without changing specificity. The
 * zero-specificity condition joins the selector's first compound, so it holds
 * whether that compound is <html> itself (`[data-theme=light] .x`, `:root`)
 * or any element inside it.
 */
export function gateSelector(selector, cls = DESKTOP_DENSITY_CLASS, { negate = false } = {}) {
  const s = selector.trim()
  const html = negate ? `html:not(.${cls})` : `html.${cls}`
  const at = firstCompoundInsertAt(s)
  return `${s.slice(0, at)}:where(${html}, ${html} *)${s.slice(at)}`
}

function insideSkippedAtRule(node) {
  for (let parent = node.parent; parent; parent = parent.parent) {
    if (parent.type !== 'atrule') continue
    if (SKIP_AT_RULES.has(parent.name.toLowerCase())) return true
    if (parent.raws.mobiusDensity) return true
  }
  return false
}

function neverDesktop(node) {
  for (let parent = node.parent; parent; parent = parent.parent) {
    if (parent.type !== 'atrule' || parent.name.toLowerCase() !== 'media') continue
    if (/,/.test(parent.params)) continue
    const max = /max-width:\s*(\d+(?:\.\d+)?)(px|rem|em)/.exec(parent.params)
    if (max && Number(max[1]) * (max[2] === 'px' ? 1 : 16) < 1024) return true
  }
  return false
}

export default function desktopDensity({ factor = DESKTOP_DENSITY } = {}) {
  return {
    postcssPlugin: 'mobius-desktop-density',
    OnceExit(root, { AtRule }) {
      const rules = []
      root.walkRules((rule) => {
        if (insideSkippedAtRule(rule) || neverDesktop(rule)) return
        rules.push(rule)
      })
      for (const rule of rules) {
        const decls = rule.nodes.filter(node => node.type === 'decl')
        const first = decls.findIndex(decl => !SKIP_PROPS.has(decl.prop)
          && scalePx(decl.value, factor) !== decl.value)
        if (first < 0) continue
        const media = new AtRule({ name: 'media', params: DESKTOP_DENSITY_MEDIA })
        media.raws.mobiusDensity = true
        const copy = rule.clone({ nodes: [], selectors: rule.selectors.map(sel => gateSelector(sel)) })
        for (const decl of decls.slice(first)) {
          const value = SKIP_PROPS.has(decl.prop)
            ? decl.value
            : scalePx(decl.value, factor, {
              even: EVEN_PROPS.has(decl.prop),
              custom: decl.prop.startsWith('--'),
              floor: TEXT_PROPS.has(decl.prop) ? TEXT_FLOOR_PX : 0,
            })
          copy.append(decl.clone({ value }))
        }
        media.append(copy)
        rule.after(media)
      }
      // Container thresholds were met in the old zoomed layout space, so in
      // the dense shell they apply at 0.9 of their written width. Phones keep
      // the written query; desktop pages outside the shell keep it too.
      const containers = []
      root.walkAtRules('container', (atRule) => {
        if (insideSkippedAtRule(atRule) || neverDesktop(atRule)) return
        const params = atRule.params.replace(CONTAINER_LENGTH, (whole, raw, unit) => (
          `${trim(Number(raw) * (unit === 'rem' ? 16 : 1) * factor)}px`))
        if (params !== atRule.params) containers.push([atRule, params])
      })
      for (const [atRule, params] of containers) {
        const gateRules = (node, negate) => node.walkRules((rule) => {
          if (insideDensityCopy(rule, node)) return
          rule.selectors = rule.selectors.map(sel => gateSelector(sel, DESKTOP_DENSITY_CLASS, { negate }))
        })
        const shell = atRule.clone({ params })
        gateRules(shell, false)
        const elsewhere = atRule.clone()
        elsewhere.walkAtRules('media', (m) => { if (m.raws.mobiusDensity) m.remove() })
        gateRules(elsewhere, true)
        const desktop = new AtRule({ name: 'media', params: DESKTOP_DENSITY_MEDIA })
        desktop.raws.mobiusDensity = true
        desktop.append(elsewhere, shell)
        const phone = new AtRule({ name: 'media', params: `not all and ${DESKTOP_DENSITY_MEDIA}` })
        phone.raws.mobiusDensity = true
        atRule.replaceWith(phone)
        phone.append(atRule)
        phone.after(desktop)
      }
    },
  }
}

const CONTAINER_LENGTH = /(\d*\.?\d+)(px|rem)\b/g

function insideDensityCopy(rule, stop) {
  for (let parent = rule.parent; parent && parent !== stop; parent = parent.parent) {
    if (parent.type === 'atrule' && parent.raws.mobiusDensity) return true
  }
  return false
}
desktopDensity.postcss = true
