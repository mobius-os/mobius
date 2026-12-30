import { parseApiTimestamp } from '../../lib/dateTimeFormat.js'
import { isGeneratedTouchClick } from '../../lib/drawerLifecycle.js'
import { itemDisplayName } from '../../lib/itemDisplayName.js'

// Normalize to a bare UTC wall-clock string so values from different sources
// compare consistently: optimistic client stamps are ISO-with-`Z`, while the
// server serializes naive-UTC without a suffix. Both denote UTC, so dropping a
// trailing `Z`/`+00:00` lets a plain lexicographic compare order them right
// even when a refetch has replaced only one kind (chats OR apps).
function normalizedStamp(value) {
  return (value || '').replace(/(?:Z|\+00:00)$/, '')
}

function pinnedAt(item) {
  return normalizedStamp(item?.pinned_at)
}

function pinnedAtMillis(item) {
  return parseApiTimestamp(item?.pinned_at)
}

/**
 * Give an in-flight pin a temporary rank that is guaranteed to append.
 *
 * The server remains authoritative after the write, but using Date.now()
 * alone makes a slow or incorrectly-set device clock place a new pin above an
 * existing one until the refetch finishes. Include every currently visible
 * rank and the last optimistic rank so rapid pins are monotonic too.
 */
export function nextPendingPinnedAt(
  chats = [],
  apps = [],
  projects = [],
  { now = Date.now(), previous = null } = {},
) {
  let next = Number.isFinite(Number(now)) ? Number(now) : Date.now()
  for (const item of [...(chats || []), ...(apps || []), ...(projects || [])]) {
    const millis = pinnedAtMillis(item)
    if (Number.isFinite(millis)) next = Math.max(next, millis + 1)
  }
  const previousMillis = pinnedAtMillis({ pinned_at: previous })
  if (Number.isFinite(previousMillis)) next = Math.max(next, previousMillis + 1)
  return new Date(next).toISOString()
}

// Oldest pin first, newest pin last. Pinning stamps pinned_at = now (the
// largest value), so a freshly pinned item lands at the BOTTOM of the pinned
// list, and drag-to-reorder re-stamps timestamps in this same ascending order.
function oldestPinnedFirst(a, b) {
  return pinnedAt(a.item).localeCompare(pinnedAt(b.item))
}

export function recentAt({ kind, item }) {
  if (kind === 'chat' || kind === 'remote-chat') {
    return item?.activity_at || item?.updated_at || item?.created_at || ''
  }
  return item?.last_opened_at || item?.updated_at || item?.created_at || ''
}

export function newestRecentFirst(a, b) {
  return normalizedStamp(recentAt(b)).localeCompare(normalizedStamp(recentAt(a)))
}

/**
 * Keep an owner's pin/unpin choice visible while the server write settles.
 *
 * The query cache remains server-owned. A focus/reconnect read that began
 * before the mutation may still briefly publish its older snapshot, so the
 * drawer projects the pending choice over whichever list revision is current.
 * This is one shared boundary for chats, apps, and projects rather than three
 * ad-hoc optimistic caches that can each be overwritten independently.
 */
export function projectPendingDrawerPins(
  chats = [],
  apps = [],
  projects = [],
  pendingPins = new Map(),
) {
  const project = (kind, items) => (items || []).map(item => {
    const pending = pendingPins.get(`${kind}:${item.id}`)
    if (!pending) return item
    return {
      ...item,
      pinned_at: pending.pinned ? pending.pinnedAt : null,
    }
  })

  return {
    chats: project('chat', chats),
    apps: project('app', apps),
    projects: project('project', projects),
  }
}

/**
 * Build the drawer's navigation projection without mutating query-cache arrays.
 *
 * Pinned chats and apps share one stable section ordered
 * oldest-pin-first, so a
 * new pin appends at the bottom and manual drag-to-reorder owns the rest.
 * Unpinned chats outside any project share one newest-first Recents section
 * (project chats are reached from their project), shared ones a Shared
 * section beside it, and every installed
 * app appears in its own newest-first Apps strip; archived
 * chats leave both for the Archived section, newest archive first. Projects
 * never appear in the drawer: a project pin only lifts it to the top of the
 * Projects screen. Their built artifacts list inside the project folder.
 * Chat activity follows owner conversation activity; app activity follows
 * explicit opens, falling back to bundle update/creation time until the first
 * open. The searchable apps grid keeps its own stable ordering.
 *
 * `received` are the rows of chats other people shared with the owner
 * (lib/receivedChats.js). Each lists among Recents by the owner's own activity
 * in it, and again, on its own, for the Shared list's "Shared with you".
 */
export function buildDrawerSections(chats = [], apps = [], received = []) {
  const conversationRows = chats.filter(chat => chat.has_messages)
  // Archived chats leave Pinned and Recents for their own section, most
  // recently archived first. The server clears a pin when it archives. One
  // waiting on its owner stays there too: the owner filed it away, and the
  // Archived tab's needs-you marker (Drawer.jsx) keeps its question findable.
  const archived = conversationRows
    .filter(chat => chat.archived_at)
    .sort((a, b) => (
      normalizedStamp(b.archived_at).localeCompare(normalizedStamp(a.archived_at))
    ))
    .map(item => ({ kind: 'chat', item }))
  const chatRows = conversationRows
    .filter(chat => !chat.archived_at)
    .sort((a, b) => (
      ((b.activity_at || b.updated_at) || '')
        .localeCompare((a.activity_at || a.updated_at) || '')
    ))

  const appRows = apps
    .slice()
    .sort((a, b) => {
      const ap = pinnedAt(a)
      const bp = pinnedAt(b)
      if (ap && !bp) return -1
      if (!ap && bp) return 1
      if (ap && bp) return ap.localeCompare(bp)
      return (a.created_at || '').localeCompare(b.created_at || '')
    })

  const pinned = [
    ...chatRows
      .filter(chat => chat.pinned_at)
      .map(item => ({ kind: 'chat', item })),
    ...appRows
      .filter(app => app.pinned_at)
      .map(item => ({ kind: 'app', item })),
  ].sort(oldestPinnedFirst)

  // A chat linked to a project lives inside that project's workspace, so it
  // stays out of Recents. An explicit pin still lifts it into Pinned.
  // A chat with people or a live public link (`shared`, from the server) is
  // listed under Shared instead of Chats; it returns to Chats when sharing
  // stops. Archiving wins (it left `chatRows` above) and a pin keeps it pinned.
  const unpinned = chatRows
    .filter(chat => !chat.pinned_at && !chat.project)
    .map(item => ({ kind: 'chat', item }))
  const receivedRows = received
    .map(item => ({ kind: 'remote-chat', item }))
    .sort(newestRecentFirst)
  const recents = [...unpinned.filter(({ item }) => !item.shared), ...receivedRows].sort(newestRecentFirst)
  const shared = unpinned.filter(({ item }) => item.shared).sort(newestRecentFirst)

  // Every installed app, pinned or not, lives in the drawer's Apps strip rather
  // than Recents, most recently opened first. Pinning adds a Pinned shortcut;
  // it never removes the app from the strip.
  const recentApps = appRows
    .map(item => ({ kind: 'app', item }))
    .sort(newestRecentFirst)
    .map(({ item }) => item)

  return {
    pinned,
    recents,
    shared,
    received: receivedRows,
    recentApps,
    archived,
    apps: appRows,
  }
}

/**
 * The row's own stable order. Newly installed apps join at the front and
 * removed ones drop out. When an app becomes the most recently opened
 * (`promote`), it moves to the front only if it sat beyond the icons visible
 * without scrolling (`visibleCount`); an app already in view keeps its place,
 * so opening it never reshuffles what the owner is looking at.
 */
export function reconcileStripOrder(previous, recentIds, promote, visibleCount) {
  const ids = recentIds.map(String)
  // Lists still loading: keep the remembered order untouched.
  if (!ids.length) return (previous || []).map(String)
  const known = new Set(ids)
  const kept = (previous || []).map(String).filter(id => known.has(id))
  const keptSet = new Set(kept)
  const next = [...ids.filter(id => !keptSet.has(id)), ...kept]
  if (promote != null) {
    const at = next.indexOf(String(promote))
    if (at >= visibleCount) {
      next.splice(at, 1)
      next.unshift(String(promote))
    }
  }
  return next
}

/**
 * How many collapsed-strip tiles sit clear of the faded edge, given the row's
 * available `width` and the rendered `tile`/`gap`/`fade` sizes. `padding`
 * locates the first tile; `overflow` is the row's measured scrollable excess
 * when available (the expanded grid cannot supply that measurement).
 *
 * The fade only hides a tile when the row actually overflows: if every tile
 * already fits the width there is nothing to scroll to, no fade is drawn, and
 * all of them are visible. Subtracting the fade unconditionally (the previous
 * behaviour) made a row whose tiles fit exactly report one fewer visible tile,
 * so opening that last, fully visible icon reordered it to the front and
 * persisted the move. Only an overflowing row loses the fade's width.
 */
export function visibleStripCount({ width, tile, gap, fade = 0, padding = 0, overflow, total }) {
  const count = Number(total) || 0
  if (count <= 0) return 0
  if (tile <= 0) return count
  const contentWidth = 2 * padding + count * tile + Math.max(0, count - 1) * gap
  const excess = Math.max(0, overflow ?? contentWidth - width)
  // The mask grows only as far as the row can scroll. A small overflow must
  // not reserve the entire maximum fade and hide an otherwise clear tile.
  const clearEdge = width - Math.min(fade, excess)
  const whole = Math.floor((clearEdge - padding + gap) / (tile + gap))
  return Math.min(count, Math.max(1, whole))
}

/**
 * Whether a collapsed-row mouse drag session has gone stale on this move.
 *
 * A mouse pan captures the pointer only once it starts moving. Until then the
 * button can lift anywhere off the row, and that release never reaches the
 * row's own pointerup. A later move without the primary button would otherwise
 * scroll the row, including when secondary remains held after a captured pan.
 * The caller drops either stale mouse session.
 */
export function mouseDragWentStale(drag, event) {
  return !!drag
    && event?.pointerType === 'mouse'
    && (Number(event?.buttons) & 1) === 0
}

// Chromium can emit a primary click as left lifts while right still holds the
// pointer stream, before pointerup or mouseup reaches a session observer. Make
// app admission from the click itself; keyboard and ordinary clicks stay live.
export function isPrimaryChordClick(event) {
  return event?.detail !== 0 && event?.button === 0
    && typeof event.buttons === 'number' && !(event.buttons & 1)
    && event.buttons !== 0
}

// Drawer and its Apps row share one release-click guard. A mouse pan may end
// as a click on another tile; a keyboard/assistive click never ends that pan.
export function shouldSuppressReleaseClick(pointerType, event) {
  if (pointerType === 'touch') return isGeneratedTouchClick(event)
  return pointerType === 'mouse' && Number(event?.detail) > 0
    && event?.pointerType !== 'touch'
    && event?.sourceCapabilities?.firesTouchEvents !== true
}

export function filterInstalledApps(apps = [], query = '') {
  const needle = String(query).trim().toLocaleLowerCase()
  if (!needle) return apps
  return apps.filter(app => (
    `${app.name || ''} ${app.description || ''} ${app.slug || ''}`
      .toLocaleLowerCase()
      .includes(needle)
  ))
}

// The shared menu names a row by identity, so it must survive that row
// disappearing mid-render (deleted, filtered, or refreshed away) as ordinary
// absence rather than a crash.
export function findDrawerMenuItem(menu, chats = [], apps = [], received = []) {
  if (!menu) return null
  const items = menu.kind === 'chat' ? chats : menu.kind === 'remote-chat' ? received : apps
  return (items || []).find(item => item?.id === menu.id) || null
}

// The one status marker an Apps-row icon shows, most important first:
// needs you, then building, then new. Null when the icon is idle.
export function appTileMarker({ needsYou = false, fresh = false, building = false } = {}) {
  if (needsYou) return 'needs'
  if (building) return 'building'
  return fresh ? 'new' : null
}

// What a screen reader hears for an Apps-row icon: its name plus its status.
// "Needs you" outranks "New"; building is announced alongside either, since
// the label has room for both even where the icon shows only one marker.
export function appTileLabel(name, { needsYou = false, fresh = false, building = false } = {}) {
  const parts = [itemDisplayName('app', name)]
  if (needsYou) parts.push('needs you')
  else if (fresh) parts.push('new')
  if (building) parts.push('building')
  return parts.join(', ')
}

// How far a mouse wheel turn should scroll the collapsed Apps row sideways,
// or 0 to leave the event to the browser. Sideways input (trackpads,
// Shift+wheel) and pinch-zoom stay native, and so does a turn the row can no
// longer follow, so the wheel scrolls the sidebar again at either end.
const WHEEL_LINE_PX = 16
export function rowCanScrollInDirection(row, delta, endTolerance = 0) {
  if (!row || !delta) return false
  const max = row.scrollWidth - row.clientWidth
  if (max <= 0) return false
  return delta < 0 ? row.scrollLeft > 0 : row.scrollLeft < max - endTolerance
}

export function wheelRowScrollDelta(event, row) {
  if (!event || !row || event.ctrlKey || event.shiftKey) return 0
  const { deltaX = 0, deltaY = 0, deltaMode = 0 } = event
  if (!deltaY || Math.abs(deltaX) >= Math.abs(deltaY)) return 0
  const unit = deltaMode === 1 ? WHEEL_LINE_PX : deltaMode === 2 ? row.clientWidth : 1
  const delta = deltaY * unit
  if (!rowCanScrollInDirection(row, delta, 1)) return 0
  return delta
}
