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

import { receiveChatOpenNotes } from './chatOpenNotes.js'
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
 * The shell feeds it the steps below through chatOpenNotes.js; `noteLongTask`
 * and `noteResource` come from the page's own observers.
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
  // What the view of each chat on screen shows ({ stage }, a new object per
  // change; see viewChanged). A report waiting for its frame is dropped if the
  // transcript leaves before that frame is painted.
  const views = new Map()
  // Chats the page load itself put on screen: their openings are timed from
  // navigation start. Known once the shell's startup routing is done (chat
  // panes mount only after it); route changes before then are that routing
  // (a deep link, crash recovery), not the owner's.
  let startupRouted = false
  const bootChats = new Set()
  // Where the page load's openings start: navigation start, or the moment
  // sign-in, setup or a notice (the owner's time) let the shell through.
  let pageStart = 0
  let shellWasHeld = false
  // The latest moment the page was hidden, or came back: an opening that spans
  // it is not timed (a hidden page's frames are throttled, and a transcript
  // shown while hidden waits for the owner's return to paint).
  let lastVisibilityChangeAt = isHidden() ? 0 : -1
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
    if (shownMs < SLOW_CHAT_OPEN_MS || shownMs >= OPENING_MAX_MS) return
    if (isHidden() || lastVisibilityChangeAt >= start) return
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

  // `id`'s view has nothing on screen yet and is waiting for its transcript.
  function startOpening(id) {
    const at = now()
    const requestedAt = takeIntent(id)
    let opening
    if (requestedAt != null) opening = { start: requestedAt, opened_by: 'navigation' }
    else if (bootChats.delete(id)) opening = { start: pageStart, opened_by: 'page load' }
    else opening = { start: at, opened_by: 'pane' }
    openings.set(id, { ...opening, viewStartedAt: at })
  }

  // `id`'s transcript became visible. Measures to the end of the frame that
  // paints it, then reports the opening if it was slow.
  function finishOpening(id, view, fromSavedCopy) {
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
        if (views.get(id) !== view) return
        takePendingEntries()
        report(id, opening, now(), fromSavedCopy)
      } catch { /* telemetry only */ }
    })
  }

  return {
    /**
     * Whether sign-in, setup or a notice keeps the shell from the page. The
     * page load's openings that have not begun are timed from when that ends.
     */
    shellHeld(held) {
      if (shellWasHeld && !held) pageStart = now()
      shellWasHeld = held
    },

    /**
     * The shell's startup routing is done and put `chatIds` on screen (null
     * for a screen without a chat). Only the first call counts.
     */
    pageRestored(chatIds) {
      if (startupRouted) return
      startupRouted = true
      for (const chatId of chatIds) if (chatId != null) bootChats.add(String(chatId))
    },

    /**
     * The shell changed a pane's route (a navigation, or Back and Forward).
     * Whatever it opens, it supersedes the pane's earlier pending navigation.
     */
    routeChanged({ paneId, view, chatId }) {
      if (!startupRouted) return
      // The owner has moved on: a restored chat not loading yet now opens by
      // this route or its own pane, not by the page load.
      bootChats.clear()
      const pane = String(paneId ?? '')
      intents.delete(pane)
      if (view !== 'chat' || chatId == null) return
      // Going to a chat already on screen opens nothing.
      const id = String(chatId)
      const stage = views.get(id)?.stage
      if (stage !== 'shown' && stage !== 'settled') intents.set(pane, { chatId: id, at: now() })
    },

    /**
     * What the owner sees in `chatId`'s view changed:
     * - `waiting`: its transcript is still loading
     * - `shown`: its transcript, `fromSavedCopy` when that needed no download
     * - `settled`: a screen that waits for the owner instead (the empty screen,
     *   a load error). Whatever was waiting to open the chat is over: a message
     *   or a Retry later starts afresh.
     * - null: nothing; the view was hidden, switched or unmounted
     */
    viewChanged(chatId, stage, fromSavedCopy = false) {
      const id = String(chatId)
      const before = views.get(id)?.stage
      if (stage === before) return
      forgetStaleStarts(now())
      const view = { stage }
      if (stage == null) views.delete(id)
      else views.set(id, view)
      if (stage === 'waiting' || stage === 'shown') {
        // A transcript that is briefly covered and shown again is one opening.
        if (before == null || before === 'settled') startOpening(id)
        if (stage === 'shown') finishOpening(id, view, fromSavedCopy)
        return
      }
      openings.delete(id)
      if (stage === 'settled') {
        takeIntent(id)
        bootChats.delete(id)
      }
    },

    /** The page became hidden or visible at `at` (default now). */
    visibilityChanged(at = now()) {
      lastVisibilityChangeAt = Math.max(lastVisibilityChangeAt, at)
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

/**
 * createChatOpenTimer fed by the shell's notes (chatOpenNotes.js): `take(note)`
 * for one just made, `replay(notes)` for those made before the timer existed,
 * each taken as if it happened at its `at`. A transcript shown back then was
 * painted long ago, so that opening's end is unknown and it is not reported.
 */
export function createNotedTimer({ now, afterPaint, ...surfaces }) {
  let replayingAt = null
  const timer = createChatOpenTimer({
    ...surfaces,
    now: () => replayingAt ?? now(),
    afterPaint: callback => { if (replayingAt == null) afterPaint(callback) },
  })
  const take = ({ step, args }) => {
    try { timer[step](...args) } catch { /* telemetry only */ }
  }
  return {
    ...timer,
    take,
    replay(notes) {
      for (const note of notes) {
        replayingAt = note.at
        take(note)
      }
      replayingAt = null
    },
  }
}

/** Starts the page's timer. main.jsx loads it after the first-paint code. */
export function startChatOpenTimer() {
  const observers = []
  const timer = createNotedTimer({
    now: () => performance.now(),
    isHidden: () => document.visibilityState === 'hidden',
    afterPaint: callback => requestAnimationFrame(() => setTimeout(callback, 0)),
    navigationTiming: () => performance.getEntriesByType('navigation')[0] || null,
    send: postSlowChatOpen,
    takePendingEntries: () => {
      for (const { observer, onEntry } of observers) observer.takeRecords().forEach(onEntry)
    },
  })
  // Chrome keeps the page's visibility history, including any hidden spell
  // before the shell's entry code ran (main.jsx notes the changes after it).
  for (const entry of performance.getEntriesByType('visibility-state')) {
    if (entry.name === 'hidden') timer.visibilityChanged(entry.startTime)
  }
  const watch = (type, onEntry) => {
    const observer = observeEntries(type, onEntry)
    if (observer) observers.push({ observer, onEntry })
    return observer
  }
  watch('resource', entry => timer.noteResource(entry))
  if (watch('longtask', entry => timer.noteLongTask(entry))) timer.markLongTasksSupported()
  timer.replay(receiveChatOpenNotes(timer.take))
}
