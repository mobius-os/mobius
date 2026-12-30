/* The text of the line above a shared chat naming who else is in it
   (SharedChatPeopleLine, which loads only in a shared chat). */
import { OWNER_VIEWER } from './chatPeople.js'

/** `handles` with each person once, whatever the case of their handle. */
export function uniquePeople(handles) {
  const seen = new Set()
  return (handles || []).filter(handle => {
    const key = String(handle || '').toLowerCase()
    if (!key || seen.has(key)) return false
    seen.add(key)
    return true
  })
}

/** The short line naming the other people in a chat: "With @alice and @bob".
 * `handles` are everyone else (not the viewer); repeats are named once. */
export function peopleLineText(handles) {
  const others = uniquePeople(handles)
  if (others.length === 0) return ''
  if (others.length === 1) return `With ${others[0]}`
  if (others.length === 2) return `With ${others[0]} and ${others[1]}`
  return `With ${others[0]}, ${others[1]} and ${others.length - 2} more`
}

/** Everyone in `handles` but the viewer: the people a people line names. */
export function otherPeople(handles, viewer = OWNER_VIEWER, ownerHandle = '') {
  const own = String(viewer?.role === 'guest' ? viewer.handle || '' : ownerHandle).toLowerCase()
  return (handles || []).filter(handle => String(handle || '').toLowerCase() !== own || !own)
}
