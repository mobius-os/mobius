/**
 * Times each chat opening in the owner's browser, from the request to open it
 * (a navigation including Back and Forward, the page load that restored it, or
 * else the moment its pane started loading it) to the first frame that shows
 * its transcript, and reports an opening slower than SLOW_CHAT_OPEN_MS to the
 * server's chat log (`POST /api/debug/slow-chat-open`).
 *
 * The server sees only its own share of an opening. A slow open whose
 * requests were all answered quickly (shell code still downloading after a
 * rebuild, a busy main thread, a request queued behind others) otherwise
 * leaves no trace anywhere, so the report splits the wait into those parts.
 *
 * Sidecar telemetry: it never changes what opens or when, reports each
 * opening at most once, skips openings the page was hidden during (a hidden
 * page's frames are throttled, so its timings say nothing about speed), and
 * swallows every failure.
 */

import { ownerStore } from './workspaceStorage.js'

export const SLOW_CHAT_OPEN_MS = 2000
// Openings are timed for at most a minute. A start older than that (a view
// that failed or was left, a navigation no opening followed) is far likelier
// a leftover than the beginning of the opening now being shown, and forgetting
// it keeps the bookkeeping bounded.
const OPENING_MAX_MS = 60_000
// Resource and long-task entries older than this cannot belong to an opening
// that is still being measured.
const ENTRY_RETENTION_MS = 120_000
const ENTRY_LIMIT = 200

const BASE = (import.meta.env?.BASE_URL || '/').replace(/\/$/, '')
const CODE_ASSET = /\/assets\/[^?#]+\.(?:js|css)(?:[?#]|$)/

const round = value => Math.max(0, Math.round(value))

/**
 * The timer with its browser surfaces injected, so tests drive the clock,
 * frames, visibility and performance entries directly.
 *
 * - `now()` — milliseconds on the performance timeline (0 is navigation start)
 * - `isHidden()` — whether the page is hidden right now
 * - `afterPaint(callback)` — runs once the next frame has been painted
 * - `navigationTiming()` — the page-load navigation entry, if any
 * - `send(report)` — delivers one report; may throw or reject
 * - `takePendingEntries()` — hands over performance entries the browser has
 *   recorded but not yet delivered (a long task in the frame just painted)
 *
 * The caller feeds `noteVisibility`, `noteLongTask` and `noteResource` from
 * the page's own observers.
 */
export function createChatOpenTimer({
  now, isHidden, afterPaint, navigationTiming, send, takePendingEntries = () => {},
}) {
  // The latest route change in each pane, while it waits for the chat it
  // opens to start loading. Keyed by pane so openings in two panes overlap.
  const intents = new Map()
  // Chats whose view is loading but has not shown its transcript yet, each with
  // the moment its opening began. One timed view per chat: the workspace keeps
  // a chat in one pane at a time.
  const openings = new Map()
  // Chats whose transcript is on screen now (a fresh token per showing): a
  // navigation to one opens nothing, and a report waiting for its frame is
  // dropped if the transcript leaves before that frame is painted.
  const showing = new Map()
  // Chats the page load itself put on screen: their openings are timed from
  // navigation start. Known once the shell's startup routing is done (chat
  // panes mount only after it); route changes before then are that routing
  // (a deep link, crash recovery), not the owner's.
  let startupRouted = false
  const bootChats = new Set()
  // Where the page load's openings start: navigation start, or the moment the
  // shell was asked for after a sign-in or setup screen (the owner's time).
  let pageStart = 0
  let lastHiddenAt = isHidden() ? 0 : -1
  let longTasksSupported = false
  let longTasks = []
  let resources = []

  const trim = (entries, at) => {
    const kept = entries.filter(entry => entry.end >= at - ENTRY_RETENTION_MS)
    return kept.length > ENTRY_LIMIT ? kept.slice(-ENTRY_LIMIT) : kept
  }

  function chatRequest(chatId, start, end) {
    const marker = `/api/chats/${encodeURIComponent(chatId)}?`
    const first = resources
      .filter(entry => entry.kind === 'chat' && entry.name.includes(marker)
        && entry.start >= start - 50 && entry.end <= end)
      .sort((a, b) => a.start - b.start)[0]
    if (!first) return null
    const answeredAt = first.responseStart > 0 ? first.responseStart : first.end
    return {
      sent_ms: round(first.start - start),
      wait_ms: round(answeredAt - first.start),
      download_ms: round(first.end - answeredAt),
      kb: round(first.bytes / 1024),
    }
  }

  function codeDownloads(start, end) {
    const files = resources.filter(entry => (
      entry.kind === 'code' && entry.end >= start && entry.start <= end
    ))
    const fetched = files.filter(entry => entry.transferred > 0)
    return {
      code_files: fetched.length,
      code_kb: round(fetched.reduce((sum, entry) => sum + entry.transferred, 0) / 1024),
      code_done_ms: fetched.length
        ? round(Math.max(...fetched.map(entry => entry.end)) - start)
        : null,
    }
  }

  function busyMs(start, end) {
    if (!longTasksSupported) return null
    return round(longTasks.reduce((sum, task) => (
      sum + Math.max(0, Math.min(task.end, end) - Math.max(task.start, start))
    ), 0))
  }

  function forgetStaleStarts(at) {
    if (at - pageStart > OPENING_MAX_MS) bootChats.clear()
    for (const [pane, intent] of intents) {
      if (at - intent.at > OPENING_MAX_MS) intents.delete(pane)
    }
    for (const [chatId, opening] of openings) {
      if (at - opening.start > OPENING_MAX_MS) openings.delete(chatId)
    }
  }

  // Consumes every pane's pending navigation to `chatId` and returns the
  // latest one's time, or null.
  function takeIntent(chatId) {
    let requestedAt = null
    for (const [pane, intent] of intents) {
      if (intent.chatId !== chatId) continue
      intents.delete(pane)
      if (requestedAt == null || intent.at > requestedAt) requestedAt = intent.at
    }
    return requestedAt
  }

  function report(chatId, opening, end, fromSavedCopy) {
    const { start, opened_by: openedBy, viewStartedAt } = opening
    const shownMs = end - start
    if (shownMs < SLOW_CHAT_OPEN_MS) return
    if (isHidden() || lastHiddenAt >= start) return
    const nav = openedBy === 'page load' && start === 0 ? navigationTiming() : null
    const body = {
      chat_id: chatId,
      opened_by: openedBy,
      shown_ms: round(shownMs),
      view_started_ms: viewStartedAt == null ? null : round(viewStartedAt - start),
      from_saved_copy: !!fromSavedCopy,
      chat_request: chatRequest(chatId, start, end),
      ...codeDownloads(start, end),
      busy_ms: busyMs(start, end),
      page_ready_ms: nav?.domContentLoadedEventEnd ? round(nav.domContentLoadedEventEnd) : null,
    }
    // Sent at once; a throw or a rejection must never disturb the opening it
    // describes (the executor runs synchronously and turns a throw into one).
    new Promise(resolve => resolve(send(body))).catch(() => {})
  }

  return {
    /**
     * The page showed a sign-in or setup screen and now asks for the shell:
     * its openings are timed from here rather than from navigation start.
     */
    shellRequested() {
      if (!startupRouted) pageStart = now()
    },

    /**
     * The shell's startup routing is done and put `chatIds` on screen. Only
     * the first call counts.
     */
    pageRestored(chatIds) {
      if (startupRouted) return
      startupRouted = true
      for (const chatId of chatIds) bootChats.add(String(chatId))
    },

    /**
     * The shell changed the route of pane `paneId` (a navigation, or Back and
     * Forward). `chatId` is the chat that route opens, or null for anything
     * else; either way it supersedes the pane's earlier pending navigation.
     */
    routeChanged(paneId, chatId) {
      if (!startupRouted) return
      // The owner has moved on: a restored chat not loading yet now opens by
      // this route or its own pane, not by the page load.
      bootChats.clear()
      const pane = String(paneId ?? '')
      const id = chatId == null ? null : String(chatId)
      intents.delete(pane)
      if (id != null && !showing.has(id)) intents.set(pane, { chatId: id, at: now() })
    },

    /** A view became responsible for loading `chatId` (visible and active). */
    viewStarted(chatId) {
      const id = String(chatId)
      const at = now()
      forgetStaleStarts(at)
      const requestedAt = takeIntent(id)
      if (showing.has(id) || openings.has(id)) return
      let opening
      if (requestedAt != null) opening = { start: requestedAt, opened_by: 'navigation' }
      else if (bootChats.delete(id)) opening = { start: pageStart, opened_by: 'page load' }
      else opening = { start: at, opened_by: 'pane' }
      openings.set(id, { ...opening, viewStartedAt: at })
    },

    /** The view stopped loading `chatId` (hidden, switched or unmounted). */
    viewStopped(chatId) {
      openings.delete(String(chatId))
    },

    /**
     * `chatId` settled on a screen that is not its transcript (the empty
     * screen, or a load error no retry is working on), possibly without its
     * view ever starting (a saved blank chat shows at once). Whatever was
     * waiting to open it is over: a message or a Retry later starts afresh.
     */
    openingSettled(chatId) {
      const id = String(chatId)
      takeIntent(id)
      bootChats.delete(id)
      openings.delete(id)
    },

    /**
     * The view made `chatId`'s transcript visible. Measures to the end of the
     * frame that paints it, then reports the opening if it was slow.
     */
    transcriptShown(chatId, { fromSavedCopy = false } = {}) {
      const id = String(chatId)
      forgetStaleStarts(now())
      const token = {}
      showing.set(id, token)
      // A navigation to a chat whose view was already loading joins that
      // opening, which began earlier.
      const requestedAt = takeIntent(id)
      const opening = openings.get(id)
        ?? (requestedAt == null ? null
          : { start: requestedAt, opened_by: 'navigation', viewStartedAt: null })
      openings.delete(id)
      if (!opening) return
      afterPaint(() => {
        try {
          if (showing.get(id) !== token) return
          takePendingEntries()
          report(id, opening, now(), fromSavedCopy)
        } catch { /* telemetry only */ }
      })
    },

    /** `chatId`'s transcript left the screen (hidden, replaced or unmounted). */
    transcriptGone(chatId) {
      showing.delete(String(chatId))
    },

    /** The page became hidden or visible (`at` defaults to now). */
    noteVisibility(hidden, at = now()) {
      if (hidden) lastHiddenAt = Math.max(lastHiddenAt, at)
    },

    noteLongTask({ startTime, duration }) {
      longTasks = trim([...longTasks, { start: startTime, end: startTime + duration }], now())
    },

    noteResource(entry) {
      const name = String(entry?.name || '')
      const kind = name.includes('/api/chats/') ? 'chat' : CODE_ASSET.test(name) ? 'code' : null
      if (!kind) return
      resources = trim([...resources, {
        kind,
        name,
        start: entry.startTime,
        responseStart: entry.responseStart || 0,
        end: entry.responseEnd || entry.startTime + entry.duration,
        bytes: entry.encodedBodySize || 0,
        transferred: entry.transferSize || 0,
      }], now())
    },

    /**
     * The browser accepted the long-task observer, so a quiet main thread is
     * a real zero rather than unknown (Safari has no long-task timing).
     */
    markLongTasksSupported() {
      longTasksSupported = true
    },
  }
}

function postSlowChatOpen(report) {
  let token
  try { token = ownerStore()?.getItem('token') } catch { token = null }
  // A shared-browser guest or a signed-out page has no owner log to write to.
  if (!token) return undefined
  return fetch(`${BASE}/api/debug/slow-chat-open`, {
    method: 'POST',
    keepalive: true,
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify(report),
  })
}

/**
 * Observes entries of `type`, or returns null where the browser does not
 * record them. Observing an unsupported type does not throw (the spec only
 * warns), so `supportedEntryTypes` decides: Safari and Firefox have no long
 * tasks, and an observer there would make a busy page read as idle.
 */
export function observeEntries(type, onEntry, Observer = globalThis.PerformanceObserver) {
  if (!Observer?.supportedEntryTypes?.includes(type)) return null
  try {
    const observer = new Observer(list => {
      for (const entry of list.getEntries()) onEntry(entry)
    })
    observer.observe({ type, buffered: true })
    return observer
  } catch {
    return null
  }
}

// Any page without the surfaces it reads (a server render, a test's stand-in
// window, an old browser) simply has no timer: timing must never be the reason
// a shell module fails to load.
function createBrowserTimer() {
  if (typeof window === 'undefined' || typeof document === 'undefined'
    || typeof document.addEventListener !== 'function'
    || typeof performance?.now !== 'function'
    || typeof requestAnimationFrame !== 'function') return null
  const observers = []
  const timer = createChatOpenTimer({
    now: () => performance.now(),
    isHidden: () => document.visibilityState === 'hidden',
    afterPaint: callback => requestAnimationFrame(() => setTimeout(callback, 0)),
    navigationTiming: () => performance.getEntriesByType?.('navigation')?.[0] || null,
    send: postSlowChatOpen,
    takePendingEntries: () => {
      for (const { observer, onEntry } of observers) observer.takeRecords().forEach(onEntry)
    },
  })
  document.addEventListener('visibilitychange', () => {
    timer.noteVisibility(document.visibilityState === 'hidden')
  })
  // Chrome keeps the page's visibility history, including any hidden spell
  // before this module ran.
  for (const entry of performance.getEntriesByType?.('visibility-state') || []) {
    if (entry.name === 'hidden') timer.noteVisibility(true, entry.startTime)
  }
  const watch = (type, onEntry) => {
    const observer = observeEntries(type, onEntry)
    if (observer) observers.push({ observer, onEntry })
    return observer
  }
  watch('resource', entry => timer.noteResource(entry))
  if (watch('longtask', entry => timer.noteLongTask(entry))) timer.markLongTasksSupported()
  return timer
}

let browserTimer = null
try { browserTimer = createBrowserTimer() } catch { browserTimer = null }

function withTimer(note) {
  if (!browserTimer) return
  try { note(browserTimer) } catch { /* telemetry only */ }
}

export function noteChatShellRequested() {
  withTimer(timer => timer.shellRequested())
}

// `listChatIds` is read only when there is a timer, inside its guard.
export function noteChatPageRestored(listChatIds) {
  withTimer(timer => timer.pageRestored(listChatIds()))
}

export function noteChatRouteChanged(paneId, chatId) {
  withTimer(timer => timer.routeChanged(paneId, chatId))
}

export function noteChatViewStarted(chatId) {
  withTimer(timer => timer.viewStarted(chatId))
}

export function noteChatViewStopped(chatId) {
  withTimer(timer => timer.viewStopped(chatId))
}

export function noteChatOpeningSettled(chatId) {
  withTimer(timer => timer.openingSettled(chatId))
}

export function noteChatTranscriptShown(chatId, details) {
  withTimer(timer => timer.transcriptShown(chatId, details))
}

export function noteChatTranscriptGone(chatId) {
  withTimer(timer => timer.transcriptGone(chatId))
}
