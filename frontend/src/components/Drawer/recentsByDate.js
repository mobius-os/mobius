/* Recents grouped by date: Today, Yesterday, This week, Earlier.
 *
 * The grouping is a device preference ("Group recents by date" in Settings),
 * on by default; off keeps the flat newest-first list. Headings are inserted
 * into the windowed list as ordinary entries of one row height, so the
 * drawer's fixed-row virtual scrolling stays exact. */
import { useSyncExternalStore } from 'react'
import { ownerStore } from '../../lib/workspaceStorage.js'

export const GROUP_RECENTS_STORAGE_KEY = 'mobius:drawer:group-recents-by-date:v1'
const CHANGE_EVENT = 'mobius:group-recents-by-date'

export const RECENTS_DATE_GROUPS = [
  { id: 'today', label: 'Today' },
  { id: 'yesterday', label: 'Yesterday' },
  { id: 'week', label: 'This week' },
  { id: 'earlier', label: 'Earlier' },
]

export function readGroupRecentsByDate(storage = ownerStore()) {
  try {
    return storage?.getItem(GROUP_RECENTS_STORAGE_KEY) !== 'off'
  } catch (_) {
    return true
  }
}

export function setGroupRecentsByDate(on, storage = ownerStore()) {
  try {
    storage?.setItem(GROUP_RECENTS_STORAGE_KEY, on ? 'on' : 'off')
  } catch (_) { /* a private-mode write failure keeps the current choice */ }
  globalThis.dispatchEvent?.(new Event(CHANGE_EVENT))
}

function subscribe(onChange) {
  globalThis.addEventListener?.(CHANGE_EVENT, onChange)
  globalThis.addEventListener?.('storage', onChange)
  return () => {
    globalThis.removeEventListener?.(CHANGE_EVENT, onChange)
    globalThis.removeEventListener?.('storage', onChange)
  }
}

export function useGroupRecentsByDate() {
  return useSyncExternalStore(subscribe, () => readGroupRecentsByDate(), () => true)
}

function stampMillis(value) {
  if (!value) return Number.NaN
  const zoned = /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : `${value}Z`
  return Date.parse(zoned)
}

function startOfLocalDay(millis) {
  const day = new Date(millis)
  day.setHours(0, 0, 0, 0)
  return day.getTime()
}

/** Which date group a timestamp falls in, by the viewer's local calendar day.
 * "This week" is the five days before yesterday; an unknown time is Earlier. */
export function recentsDateGroup(stamp, now = Date.now()) {
  const millis = stampMillis(stamp)
  if (!Number.isFinite(millis)) return 'earlier'
  const today = startOfLocalDay(now)
  const day = startOfLocalDay(millis)
  const daysAgo = Math.round((today - day) / 86400000)
  if (daysAgo <= 0) return 'today'
  if (daysAgo === 1) return 'yesterday'
  if (daysAgo < 7) return 'week'
  return 'earlier'
}

/** Insert a heading entry before the first row of each non-empty group.
 * Rows keep their newest-first order; `stampOf` returns a row's recency. */
export function withRecentsDateHeadings(entries, stampOf, now = Date.now()) {
  const out = []
  let current = null
  for (const entry of entries) {
    const group = recentsDateGroup(stampOf(entry), now)
    if (group !== current) {
      current = group
      const meta = RECENTS_DATE_GROUPS.find(g => g.id === group)
      out.push({ kind: 'heading', item: { id: group, label: meta.label } })
    }
    out.push(entry)
  }
  return out
}
