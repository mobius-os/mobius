/* What the chat already holds when it opens is simply there: the rows and
   buttons above the composer ease in only when they arrive in an open chat.

   Their entrances are CSS animations that start when the element mounts, which
   on opening is just before the transcript shows, so they would still be
   moving beside text that is already still. Ending them in the commit that
   shows the transcript keeps the first visible frame at rest. Only these
   entrances end: other finite animations here mean something (the composer's
   icon for an app that changed) and must run in full. */
import { useLayoutEffect } from 'react'

const ENTRANCES = new Set(['chat-foot-rise', 'progress-rail-in'])

export function endEntrances(foot) {
  for (const animation of foot.getAnimations?.({ subtree: true }) || []) {
    if (ENTRANCES.has(animation.animationName)) animation.finish()
  }
}

export default function useStillOpening(footRef, shown) {
  useLayoutEffect(() => {
    if (shown && footRef.current) endEntrances(footRef.current)
  }, [footRef, shown])
}
