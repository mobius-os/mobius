/* The shell's dismissible history (useNavigation openHistoryDismiss /
   closeHistoryDismiss), modelled for mounted tests: opening pushes an entry;
   an explicit close dismisses at once and consumes the entry when it is on
   top, or else retires it; Back pops the top entry, dismisses whatever still
   owns it, and steps over retired entries it exposes. Any other entry nobody
   owns is a dead Back; Back with no entry left leaves. The real contract is
   tested in hooks/__tests__/navigationDismissible.test.js. */
import { act } from 'react'

export function shellHistory() {
  const entries = []
  const owners = new Map()
  const retired = new Set()
  let nextId = 0
  const history = {
    entries,
    left: 0,
    deadBacks: 0,
    open(onDismiss) {
      const id = `entry-${++nextId}`
      entries.push(id)
      owners.set(id, onDismiss)
      return id
    },
    close(id) {
      const onDismiss = owners.get(id)
      if (!onDismiss) return false
      owners.delete(id)
      onDismiss()
      if (entries.at(-1) === id) {
        entries.pop()
        history.stepOverRetired()
      } else {
        retired.add(id)
      }
      return true
    },
    unregister(id) { owners.delete(id) },
    back() {
      act(() => {
        const id = entries.pop()
        if (!id) { history.left += 1; return }
        const onDismiss = owners.get(id)
        owners.delete(id)
        if (onDismiss) onDismiss()
        else history.deadBacks += 1
        history.stepOverRetired()
      })
    },
    stepOverRetired() {
      while (retired.has(entries.at(-1))) retired.delete(entries.pop())
    },
  }
  return history
}
