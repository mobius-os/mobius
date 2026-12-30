/* Where each Settings page was scrolled to. Every page shares one scroller, so
   opening a page starts at its top, and going back returns to where the owner
   left the page behind it (the overview, or a page one step above). */
import { useCallback, useLayoutEffect, useRef } from 'react'

/** `page` is the page shown now (null: the overview). Returns `leaveFor(next)`,
 *  called before a page is opened; going back needs no call. */
export function useSettingsScroll(scrollerRef, page) {
  const places = useRef(new Map())

  // Before paint, so a page is never seen at the other one's place.
  useLayoutEffect(() => {
    scrollerRef.current?.scrollTo({ top: places.current.get(page) ?? 0 })
  }, [page, scrollerRef])

  return useCallback((next) => {
    const scroller = scrollerRef.current
    if (next === page) {
      scroller?.scrollTo({ top: 0 })
      return
    }
    // A new visit from the overview forgets the pages of the last one.
    if (page === null) places.current.clear()
    places.current.set(page, scroller?.scrollTop ?? 0)
    places.current.delete(next)
  }, [page, scrollerRef])
}
