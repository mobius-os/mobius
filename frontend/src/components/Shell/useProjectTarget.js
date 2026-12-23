import { useCallback, useEffect, useLayoutEffect, useState } from 'react'

// Opens a project named by a link, a notice, or an app launch. The target can
// arrive before the project list does, so it is held until the list has the
// project or is known not to (then Projects opens). Navigating elsewhere
// meanwhile drops it, and so does a later target.
export default function useProjectTarget({
  initialId, findProject, projects, listSettled, bootRouteApplied, navigationEpochRef, open, openList,
}) {
  const [held, setHeld] = useState(() => (initialId ? { id: initialId } : null))

  // The boot route changes the navigation epoch by itself, so only what
  // happens after it counts as going elsewhere.
  useLayoutEffect(() => {
    if (held && bootRouteApplied) held.epoch ??= navigationEpochRef.current
  }, [held, bootRouteApplied, navigationEpochRef])

  useEffect(() => {
    if (!held || !bootRouteApplied) return
    const moved = held.epoch !== navigationEpochRef.current
    const project = findProject(held.id)
    if (!moved && !project && !listSettled) return
    setHeld(null)
    if (moved) return
    if (project) open(project)
    else openList()
  // The callbacks read live refs; the list and its state decide when to look.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [held, projects, listSettled, bootRouteApplied])

  return useCallback(id => setHeld(id ? { id } : null), [])
}
