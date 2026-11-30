/* Recents grouped by date: Today, Yesterday, This week, Earlier.
 *
 * The grouping is a device preference ("Group recents by date" in Settings),
 * on by default; off keeps the flat newest-first list. Headings are inserted
 * into the windowed list as ordinary entries of one row height, so the
 * drawer's fixed-row virtual scrolling stays exact.
 *
 * A heading is also a toggle: a collapsed group keeps its heading and leaves
 * its rows out of the list entirely, so no space is reserved for them. Which
 * groups are collapsed is remembered on this device. */
import { useMemo, useSyncExternalStore } from 'react'
import { ownerStore } from '../../lib/workspaceStorage.js'

export const GROUP_RECENTS_STORAGE_KEY = 'mobius:drawer:group-recents-by-date:v1'
export const COLLAPSED_RECENTS_GROUPS_STORAGE_KEY = 'mobius:drawer:recents-collapsed-groups:v1'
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

function readCollapsedRaw(storage) {
  try {
    return storage?.getItem(COLLAPSED_RECENTS_GROUPS_STORAGE_KEY) || ''
  } catch (_) {
    return ''
  }
}

function parseCollapsed(raw) {
  const stored = String(raw || '').split(',')
  return new Set(RECENTS_DATE_GROUPS.map(g => g.id).filter(id => stored.includes(id)))
}

/** The ids of the date groups this device has collapsed (none by default). */
export function readCollapsedRecentsGroups(storage = ownerStore()) {
  return parseCollapsed(readCollapsedRaw(storage))
}

export function setRecentsGroupCollapsed(group, collapsed, storage = ownerStore()) {
  const next = readCollapsedRecentsGroups(storage)
  if (next.has(group) === !!collapsed) return
  if (collapsed) next.add(group)
  else next.delete(group)
  try {
    storage?.setItem(COLLAPSED_RECENTS_GROUPS_STORAGE_KEY, [...next].join(','))
  } catch (_) { /* a private-mode write failure keeps the current choice */ }
  globalThis.dispatchEvent?.(new Event(CHANGE_EVENT))
}

export function useCollapsedRecentsGroups() {
  // The stored string is the snapshot: it is stable between changes, unlike a
  // freshly built Set.
  const raw = useSyncExternalStore(subscribe, () => readCollapsedRaw(ownerStore()), () => '')
  return useMemo(() => parseCollapsed(raw), [raw])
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

/** The date group of the first entry that `matches`, or null when none does. */
export function recentsDateGroupContaining(entries, stampOf, matches, now = Date.now()) {
  const entry = entries.find(matches)
  return entry ? recentsDateGroup(stampOf(entry), now) : null
}

const NO_GROUPS = new Set()

/** Insert a heading entry before the first row of each non-empty group.
 * Rows keep their newest-first order; `stampOf` returns a row's recency.
 * A group named in `collapsed` contributes its heading only. */
export function withRecentsDateHeadings(entries, stampOf, now = Date.now(), collapsed = NO_GROUPS) {
  const out = []
  let current = null
  let hidden = false
  for (const entry of entries) {
    const group = recentsDateGroup(stampOf(entry), now)
    if (group !== current) {
      current = group
      hidden = collapsed.has(group)
      const meta = RECENTS_DATE_GROUPS.find(g => g.id === group)
      out.push({ kind: 'heading', item: { id: group, label: meta.label, collapsed: hidden } })
    }
    if (!hidden) out.push(entry)
  }
  return out
}
