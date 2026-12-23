/* Recents grouped by date: Today, Yesterday, This week, Earlier.
 *
 * The grouping is a device preference ("Group recents by date" in Settings),
 * on by default; off keeps the flat newest-first list. Headings are inserted
 * into the windowed list as ordinary entries of one row height, so the
 * drawer's fixed-row virtual scrolling stays exact.
 *
 * A heading is also a toggle: a collapsed group keeps its heading and leaves
 * its rows out of the list entirely, so no space is reserved for them. Which
 * groups are collapsed is remembered on this device.
 *
 * Both choices also work in a shared browser, where they are kept with that
 * guest's grant and never touch the owner's. */
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { localStore } from '../../lib/workspaceStorage.js'
import { recentAt } from './drawerInformationArchitecture.js'

export const GROUP_RECENTS_STORAGE_KEY = 'mobius:drawer:group-recents-by-date:v1'
export const COLLAPSED_RECENTS_GROUPS_STORAGE_KEY = 'mobius:drawer:recents-collapsed-groups:v1'
const CHANGE_EVENT = 'mobius:group-recents-by-date'

export const RECENTS_DATE_GROUPS = [
  { id: 'today', label: 'Today' },
  { id: 'yesterday', label: 'Yesterday' },
  { id: 'week', label: 'This week' },
  { id: 'earlier', label: 'Earlier' },
]

export function readGroupRecentsByDate(storage = localStore()) {
  try {
    return storage?.getItem(GROUP_RECENTS_STORAGE_KEY) !== 'off'
  } catch (_) {
    return true
  }
}

export function setGroupRecentsByDate(on, storage = localStore()) {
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

function readCollapsedRaw(storage, key) {
  try {
    return storage?.getItem(key) || ''
  } catch (_) {
    return ''
  }
}

function parseCollapsed(raw) {
  const stored = String(raw || '').split(',')
  return new Set(RECENTS_DATE_GROUPS.map(g => g.id).filter(id => stored.includes(id)))
}

/** The ids of the date groups this device has collapsed (none by default). */
export function readCollapsedRecentsGroups(storage = localStore(), key = COLLAPSED_RECENTS_GROUPS_STORAGE_KEY) {
  return parseCollapsed(readCollapsedRaw(storage, key))
}

export function setRecentsGroupCollapsed(group, collapsed, storage = localStore(), key = COLLAPSED_RECENTS_GROUPS_STORAGE_KEY) {
  const next = readCollapsedRecentsGroups(storage, key)
  if (next.has(group) === !!collapsed) return
  if (collapsed) next.add(group)
  else next.delete(group)
  try {
    storage?.setItem(key, [...next].join(','))
  } catch (_) { /* a private-mode write failure keeps the current choice */ }
  globalThis.dispatchEvent?.(new Event(CHANGE_EVENT))
}

export function useCollapsedRecentsGroups(key = COLLAPSED_RECENTS_GROUPS_STORAGE_KEY) {
  // The stored string is the snapshot: it is stable between changes, unlike a
  // freshly built Set.
  const raw = useSyncExternalStore(subscribe, () => readCollapsedRaw(localStore(), key), () => '')
  return useMemo(() => parseCollapsed(raw), [raw])
}

function stampMillis(value) {
  if (!value) return Number.NaN
  const zoned = /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : `${value}Z`
  return Date.parse(zoned)
}

export function startOfLocalDay(millis) {
  const day = new Date(millis)
  day.setHours(0, 0, 0, 0)
  return day.getTime()
}

/** Milliseconds from `now` to the next local midnight (DST-safe: the next
 * calendar day's start, not now + 24 h). */
export function msUntilNextLocalDay(now = Date.now()) {
  const next = new Date(now)
  next.setHours(24, 0, 0, 0)
  return next.getTime() - now
}

/** The start of the viewer's local day, updated at local midnight and when the
 * page becomes visible again (a timer can be held back while a laptop sleeps),
 * so Today and Yesterday roll over without any chat changing. */
export function useLocalDayStart() {
  const [day, setDay] = useState(() => startOfLocalDay(Date.now()))
  useEffect(() => {
    const refresh = () => setDay(startOfLocalDay(Date.now()))
    const timer = setTimeout(refresh, msUntilNextLocalDay() + 50)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [day])
  return day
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

/** A newest-first list of `{ kind, item }` rows with its date headings, as the
 * owner has them in Settings (off returns the rows as they are), and `toggle`
 * for a heading's press. The local day is an input too, so the groups roll over
 * at midnight even when no row changes.
 *
 * Arriving at a chat opens its group if that group was collapsed, so the active
 * row is never hidden. It runs once per arrival: collapsing the group again
 * while the chat stays open is the owner's choice and is kept. */
export function useRecentsByDate(entries, activeChatId, key = COLLAPSED_RECENTS_GROUPS_STORAGE_KEY) {
  const grouped = useGroupRecentsByDate()
  const collapsed = useCollapsedRecentsGroups(key)
  const localDay = useLocalDayStart()
  const items = useMemo(() => (
    grouped ? withRecentsDateHeadings(entries, recentAt, localDay, collapsed) : entries
  ), [entries, collapsed, grouped, localDay])
  const toggle = ({ id, collapsed: was }) => setRecentsGroupCollapsed(id, !was, undefined, key)

  const openedActiveGroupRef = useRef(null)
  useEffect(() => {
    if (!grouped) return
    const chatId = activeChatId == null ? null : String(activeChatId)
    const group = chatId && recentsDateGroupContaining(entries, recentAt, ({ kind, item }) => (
      kind === 'chat' && String(item.id) === chatId
    ), localDay)
    if (!group) {
      // No chat of this list is open, so opening one is a new arrival.
      openedActiveGroupRef.current = null
      return
    }
    const arrival = `${chatId}:${group}`
    if (openedActiveGroupRef.current === arrival) return
    openedActiveGroupRef.current = arrival
    if (collapsed.has(group)) setRecentsGroupCollapsed(group, false, undefined, key)
  }, [activeChatId, entries, collapsed, grouped, key, localDay])
  return { items, toggle }
}
