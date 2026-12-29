/* Shared geometry, disclosure, and tile labels for horizontal icon strips. */
import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import './IconStrip.css'
import { dpx } from '../../lib/desktopDensity.js'

// Keep in step with the shared grid and row in IconStrip.css.
export const ICON_STRIP_TILE = 48
export const ICON_STRIP_GAP = 8
const ICON_STRIP_FADE = 40

export function updateIconStripEdges(row) {
  const fade = dpx(ICON_STRIP_FADE)
  const start = Math.max(0, Math.min(fade, row.scrollLeft))
  const end = Math.max(0, Math.min(fade, row.scrollWidth - row.clientWidth - row.scrollLeft))
  row.style.setProperty('--fade-start', `${start}px`)
  row.style.setProperty('--fade-end', `${end}px`)
}

// `itemsLabel` names what the strip holds ("installed apps", "artifacts") so
// the accessible name says what Show all reveals. The visible "Show less" fits
// both strips: the Artifacts toggle also appears when every icon already fits,
// so collapsing does not always show fewer items.
export function IconStripToggle({ expanded, controls, itemsLabel, onToggle }) {
  return (
    <button
      type="button"
      className="icon-strip__toggle"
      aria-expanded={expanded}
      aria-controls={controls}
      aria-label={!expanded && itemsLabel ? `Show all ${itemsLabel}` : undefined}
      onClick={onToggle}
    >
      {expanded ? 'Show less' : 'Show all'}
      <ChevronDown
        className={`icon-strip__chevron${expanded ? ' icon-strip__chevron--open' : ''}`}
        width={14}
        height={14}
        aria-hidden="true"
      />
    </button>
  )
}

export function useIconStripTooltip(sectionRef, rowRef) {
  const tipRef = useRef(null)
  const [tip, setTip] = useState(null)
  const showTip = useCallback((target, name) => {
    // Use layout coordinates so a scaled drawer or chat stays aligned.
    const item = target.closest('li')
    const row = rowRef.current
    if (!item || !row) return
    setTip({
      name,
      center: item.offsetLeft - row.scrollLeft + item.offsetWidth / 2,
      top: item.offsetTop - row.scrollTop - 6,
    })
  }, [rowRef])
  const hideTip = useCallback(() => setTip(null), [])
  useLayoutEffect(() => {
    const el = tipRef.current
    const section = sectionRef.current
    if (!el || !section || !tip) return
    const max = section.clientWidth - el.offsetWidth
    el.style.left = `${Math.max(0, Math.min(max, tip.center - el.offsetWidth / 2))}px`
    el.style.top = `${tip.top - el.offsetHeight}px`
  }, [sectionRef, tip])

  return {
    showTip,
    hideTip,
    tooltip: tip && <div ref={tipRef} className="icon-strip__tip" role="tooltip">{tip.name}</div>,
  }
}
