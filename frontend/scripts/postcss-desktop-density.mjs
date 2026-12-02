/**
 * Desktop density at whole pixels.
 *
 * The desktop shell used to run under a document-level `zoom: 0.9`, which put
 * every size on fractional pixels (14px text painted at 12.6px, 1px edges at
 * 0.9px) and read softer than other desktop apps. This build step keeps that
 * density without the zoom: after every rule that sets a px length it emits a
 * desktop-only copy (min-width 1024px) with those lengths scaled by 0.9 and
 * rounded to whole pixels. Lengths of at least 1px never round below 1px, so
 * hairlines survive; sub-pixel lengths and 0 stay as written.
 *
 * The copy follows its source rule directly, so a later rule that overrides it
 * at the same specificity still wins on desktop exactly as it does elsewhere.
 */
export const DESKTOP_DENSITY = 0.9
export const DESKTOP_MEDIA = '(min-width: 1024px)'

// One pass over px and rem lengths (rem is relative to the 16px root, which
// the old zoom scaled too), so a converted rem is never scaled twice.
const LENGTH = /(-?\d*\.?\d+)(px|rem)\b/g
const ROOT_PX = 16
const SKIP_AT_RULES = new Set(['keyframes', '-webkit-keyframes', 'font-face', 'page', 'property'])
// Device-geometry thresholds, not layout lengths.
const SKIP_PROPS = new Set(['scroll-margin', 'scroll-padding'])
// Box sizes round to even pixels. The source sizes are almost all even, which
// is what keeps a glyph centred in its button (28 in 40 leaves 6 a side); an
// odd result (28 -> 25 inside 40 -> 36) would leave a half pixel and the glyph
// would sit visibly off-centre.
const EVEN_PROPS = new Set([
  'width', 'height', 'min-width', 'min-height', 'inline-size', 'block-size',
  'min-inline-size', 'min-block-size', 'flex-basis', 'flex',
])

export function scalePx(value, factor = DESKTOP_DENSITY, { even = false } = {}) {
  return value.replace(LENGTH, (whole, raw, unit) => {
    const px = Number(raw) * (unit === 'rem' ? ROOT_PX : 1)
    if (!Number.isFinite(px) || px === 0 || Math.abs(px) < 1) return whole
    const exact = Math.abs(px) * factor
    let scaled = even && Math.abs(px) % 2 === 0 ? 2 * Math.round(exact / 2) : Math.round(exact)
    if (scaled < 1) scaled = 1
    return `${px < 0 ? -scaled : scaled}px`
  })
}

function insideSkippedAtRule(node) {
  for (let parent = node.parent; parent; parent = parent.parent) {
    if (parent.type === 'atrule') {
      const name = parent.name.toLowerCase()
      if (SKIP_AT_RULES.has(name)) return true
      // Already desktop-scaled output, or a max-width-only rule desktop never matches.
      if (name === 'media' && parent.params === DESKTOP_MEDIA && parent.raws.mobiusDensity) return true
    }
  }
  return false
}

function neverDesktop(node) {
  for (let parent = node.parent; parent; parent = parent.parent) {
    if (parent.type !== 'atrule' || parent.name.toLowerCase() !== 'media') continue
    const max = /max-width:\s*(\d+(?:\.\d+)?)px/.exec(parent.params)
    if (max && Number(max[1]) < 1024 && !/,/.test(parent.params)) return true
    if (/\(\s*hover:\s*none\s*\)|pointer:\s*coarse/.test(parent.params) && !/,/.test(parent.params)) return true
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
        const scaled = []
        rule.each((node) => {
          if (node.type !== 'decl' || SKIP_PROPS.has(node.prop)) return
          if (!/px|rem/.test(node.value)) return
          const value = scalePx(node.value, factor, { even: EVEN_PROPS.has(node.prop) })
          if (value !== node.value) scaled.push(node.clone({ value }))
        })
        if (!scaled.length) continue
        const media = new AtRule({ name: 'media', params: DESKTOP_MEDIA })
        media.raws.mobiusDensity = true
        const copy = rule.clone({ nodes: [] })
        for (const decl of scaled) copy.append(decl)
        media.append(copy)
        rule.after(media)
      }
    },
  }
}
desktopDensity.postcss = true
