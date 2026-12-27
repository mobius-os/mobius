/* Places a preview that rises from the card above the composer: the well it
   grows in ends at that card's top edge and is exactly as wide. */
import { useLayoutEffect } from 'react'
import { makeRoomForPreview } from '../footHeight.js'

const visible = node => (node?.offsetHeight ? node : null)

/** The well's box in the chat pane, from layout offsets only: the foot rows
 *  move by transform while the reader scrolls, and the well must not follow. */
function riseBox({ hostHeight, footTop, footLeft, cardTop, cardLeft, cardWidth }) {
  return { left: footLeft + cardLeft, width: cardWidth, bottom: hostHeight - footTop - cardTop }
}

export default function useRiseFromFoot(host, wellRef, active, opener) {
  useLayoutEffect(() => {
    const foot = active ? host?.querySelector('.chat__foot') : null
    if (!foot) return undefined
    const place = () => {
      const well = wellRef.current
      // The last row may leave while its preview stays open; the preview then
      // stands on the composer.
      const card = visible(foot.querySelector('.chat__foot-handoffs')) || visible(foot.querySelector('.chat__input-row'))
      if (!well || !card) return
      const box = riseBox({ hostHeight: host.clientHeight, footTop: foot.offsetTop, footLeft: foot.offsetLeft,
        cardTop: card.offsetTop, cardLeft: card.offsetLeft, cardWidth: card.offsetWidth })
      for (const [side, value] of Object.entries(box)) well.style.setProperty(`--rise-${side}`, `${value}px`)
    }
    const release = makeRoomForPreview(foot, opener?.current)
    place()
    if (typeof ResizeObserver === 'undefined') return release
    const observer = new ResizeObserver(place)
    observer.observe(host)
    observer.observe(foot)
    return () => {
      observer.disconnect()
      release()
    }
  }, [host, wellRef, active, opener])
}
