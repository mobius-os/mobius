/* What the chat already holds when it opens is simply there: the rows and
   buttons above the composer ease in only when they arrive in an open chat.

   Their entrances are CSS animations that start when the element mounts, which
   on opening is just before the transcript shows, so they would still be
   moving beside text that is already still. Ending them in the commit that
   shows the transcript keeps the first visible frame at rest. Endless
   animations (a working helper's) and presses in progress are left alone. */
import { useLayoutEffect } from 'react'

export function endEntrances(foot) {
  for (const animation of foot.getAnimations({ subtree: true })) {
    if (animation.animationName && Number.isFinite(animation.effect.getComputedTiming().endTime)) {
      animation.finish()
    }
  }
}

export default function useStillOpening(footRef, shown) {
  useLayoutEffect(() => {
    if (shown && footRef.current) endEntrances(footRef.current)
  }, [footRef, shown])
}
