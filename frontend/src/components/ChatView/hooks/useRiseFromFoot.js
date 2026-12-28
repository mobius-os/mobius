/* Places a preview that rises from the card above the composer: the well it
   grows in ends at that card's top edge and is exactly as wide. When the rows
   opened leave it too little room it draws over them, so nothing in the foot
   moves for it. */
import { useLayoutEffect, useState } from 'react'

const visible = node => (node?.offsetHeight ? node : null)

// Where the preview ends at the least, as shares of the pane: the second only
// for keeping the row it rose from in view.
const SHARE = 0.45
const LEAST_SHARE = 0.3

/** The well's box in the chat pane, from layout offsets only: the foot rows
 *  move by transform while the reader scrolls, and the well must not follow.
 *  `openerTop` and `composerTop` are in the pane. */
function riseBox({ hostHeight, footTop, footLeft, cardTop, cardLeft, cardWidth, openerTop = Infinity, composerTop = Infinity }) {
  const standing = footTop + cardTop
  const least = Math.min(hostHeight * SHARE, Math.max(hostHeight * LEAST_SHARE, openerTop), composerTop)
  const end = Math.max(standing, least)
  return { left: footLeft + cardLeft, width: cardWidth, bottom: hostHeight - end, covers: end > standing + 1 }
}

/** Returns whether the preview covers rows, which may include the one that closes it. */
export default function useRiseFromFoot(host, wellRef, active, opener) {
  const [covers, setCovers] = useState(false)
  useLayoutEffect(() => {
    const foot = active ? host?.querySelector('.chat__foot') : null
    if (!foot) return undefined
    const place = () => {
      const well = wellRef.current
      const composer = visible(foot.querySelector('.chat__input-row'))
      // The last row may leave while its preview stays open; the preview then
      // stands on the composer.
      const card = visible(foot.querySelector('.chat__foot-handoffs')) || composer
      if (!well || !card) return
      const row = visible(opener?.current)
      const { covers: over, ...box } = riseBox({ hostHeight: host.clientHeight, footTop: foot.offsetTop, footLeft: foot.offsetLeft,
        cardTop: card.offsetTop, cardLeft: card.offsetLeft, cardWidth: card.offsetWidth,
        openerTop: row ? row.getBoundingClientRect().top - host.getBoundingClientRect().top : undefined,
        composerTop: composer ? foot.offsetTop + composer.offsetTop : undefined })
      for (const [side, value] of Object.entries(box)) well.style.setProperty(`--rise-${side}`, `${value}px`)
      setCovers(over)
    }
    place()
    if (typeof ResizeObserver === 'undefined') return undefined
    const observer = new ResizeObserver(place)
    observer.observe(host)
    observer.observe(foot)
    return () => observer.disconnect()
  }, [host, wellRef, active, opener])
  return covers
}
