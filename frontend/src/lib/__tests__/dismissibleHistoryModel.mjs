/* The shell's dismissible history (useNavigation openHistoryDismiss /
   closeHistoryDismiss), modelled for mounted tests: opening pushes an entry;
   an explicit close dismisses at once and consumes the entry only when it is
   on top; Back pops the top entry and dismisses whatever still owns it. An
   entry nobody owns any more is a dead Back; Back with no entry left leaves. */
import { act } from 'react'

export function shellHistory() {
  const entries = []
  const owners = new Map()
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
      if (entries.at(-1) === id) entries.pop()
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
      })
    },
  }
  return history
}
