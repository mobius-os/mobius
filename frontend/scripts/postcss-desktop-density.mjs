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
  DESKTOP_DENSITY,
  DESKTOP_DENSITY_CLASS,
  DESKTOP_DENSITY_MEDIA,
} from '../src/lib/desktopDensity.js'

export { DESKTOP_DENSITY, DESKTOP_DENSITY_CLASS, DESKTOP_DENSITY_MEDIA }

const LENGTH = /(-?\d*\.?\d+)(px|rem)\b/g
const SKIP_AT_RULES = new Set(['keyframes', '-webkit-keyframes', 'font-face', 'page', 'property'])
const SKIP_PROPS = new Set(['scroll-margin', 'scroll-padding'])
const EVEN_PROPS = new Set([
  'width', 'height', 'min-width', 'min-height', 'inline-size', 'block-size',
  'min-inline-size', 'min-block-size', 'flex-basis', 'flex',
])
const GATE = `:where(html.${DESKTOP_DENSITY_CLASS})`

function trim(n) {
  return String(Number(n.toFixed(4)))
}

export function scalePx(value, factor = DESKTOP_DENSITY, { even = false, custom = false } = {}) {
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
    const exact = Math.abs(n) * factor
    let scaled = even && Math.abs(n) % 2 === 0 ? 2 * Math.round(exact / 2) : Math.round(exact)
    if (scaled < 1) scaled = 1
    return `${n < 0 ? -scaled : scaled}px`
  })
}

/** One selector, gated to the shell document without changing specificity. */
export function gateSelector(selector) {
  const s = selector.trim()
  const root = /^(:root|html)(?=$|[\s.:#[>+~])/.exec(s)
  if (root) return `${root[1]}:where(.${DESKTOP_DENSITY_CLASS})${s.slice(root[1].length)}`
  return `${GATE} ${s}`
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
        const copy = rule.clone({ nodes: [], selectors: rule.selectors.map(gateSelector) })
        for (const decl of decls.slice(first)) {
          const value = SKIP_PROPS.has(decl.prop)
            ? decl.value
            : scalePx(decl.value, factor, {
              even: EVEN_PROPS.has(decl.prop),
              custom: decl.prop.startsWith('--'),
            })
          copy.append(decl.clone({ value }))
        }
        media.append(copy)
        rule.after(media)
      }
    },
  }
}
desktopDensity.postcss = true
