import assert from 'node:assert/strict'
import test from 'node:test'

import {
  SLOW_CHAT_OPEN_MS, createChatOpenTimer, createReplayableTimer, observeEntries,
} from '../chatOpenTiming.js'

// `restored` lists the chats the page load put on screen; null leaves the
// shell's startup routing unfinished.
function harness({ hidden = false, navigation = null, restored = [] } = {}) {
  let clock = 0
  let pageHidden = hidden
  const paints = []
  const sent = []
  // Long tasks the browser has recorded but not yet delivered.
  const undelivered = []
  const timer = createChatOpenTimer({
    now: () => clock,
    isHidden: () => pageHidden,
    afterPaint: callback => paints.push(callback),
    navigationTiming: () => navigation,
    send: report => { sent.push(report) },
    takePendingEntries: () => undelivered.splice(0).forEach(task => timer.noteLongTask(task)),
  })
  if (restored) timer.pageRestored(restored)
  return {
    timer,
    sent,
    undelivered,
    at(ms) { clock = ms },
    paint(ms) {
      clock = ms
      paints.splice(0).forEach(callback => callback())
    },
    setHidden(value) {
      pageHidden = value
      timer.noteVisibilityChange()
    },
  }
}

test('a fast opening sends nothing', () => {
  const h = harness()
  h.at(100)
  h.timer.viewStarted('a')
  h.timer.transcriptShown('a')
  h.paint(300)
  h.at(5000)
  h.timer.routeChanged('p1', 'b')
  h.timer.viewStarted('b')
  h.at(5000 + SLOW_CHAT_OPEN_MS - 10)
  h.timer.transcriptShown('b')
  h.paint(5000 + SLOW_CHAT_OPEN_MS - 1)
  assert.deepEqual(h.sent, [])
})

test('a slow navigation reports each part of the wait once', () => {
  const h = harness()
  h.at(50)
  h.timer.viewStarted('boot')
  h.timer.transcriptShown('boot')
  h.paint(80)
  h.timer.markLongTasksSupported()

  h.at(1000)
  h.timer.routeChanged('p1', 'slow')
  h.timer.noteResource({ name: 'https://x/assets/ChatView-abc.js', startTime: 1100, responseStart: 1200, responseEnd: 9000, transferSize: 300 * 1024 })
  h.timer.noteResource({ name: 'https://x/assets/cached-def.js', startTime: 1100, responseEnd: 1150, transferSize: 0 })
  h.timer.noteLongTask({ startTime: 9100, duration: 400 })
  h.at(9500)
  h.timer.viewStarted('slow')
  h.timer.noteResource({ name: 'https://x/api/chats/slow?limit=20&compact=1', startTime: 9510, responseStart: 10800, responseEnd: 10820, encodedBodySize: 190 * 1024 })
  h.at(10900)
  h.timer.transcriptShown('slow', { fromSavedCopy: false })
  h.paint(11000)

  assert.deepEqual(h.sent, [{
    chat_id: 'slow',
    opened_by: 'navigation',
    shown_ms: 10000,
    view_started_ms: 8500,
    from_saved_copy: false,
    chat_request: { sent_ms: 8510, wait_ms: 1290, download_ms: 20, kb: 190 },
    code_files: 1,
    code_kb: 300,
    code_done_ms: 8000,
    busy_ms: 400,
    page_ready_ms: null,
  }])

  // The same transcript showing again (a re-render, a pane returning) is not
  // a second opening of the same request.
  h.at(20000)
  h.timer.transcriptShown('slow')
  h.paint(20100)
  assert.equal(h.sent.length, 1)
})

test('a slow page load is measured from navigation start for every pane it restored', () => {
  const h = harness({ navigation: { domContentLoadedEventEnd: 2600 }, restored: ['left', 'right'] })
  h.at(2700)
  h.timer.viewStarted('left')
  h.timer.viewStarted('right')
  h.at(3200)
  h.timer.transcriptShown('left', { fromSavedCopy: true })
  h.paint(3300)
  h.at(4100)
  h.timer.transcriptShown('right')
  h.paint(4200)
  assert.deepEqual(h.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms, r.page_ready_ms, r.from_saved_copy, r.busy_ms]), [
    ['left', 'page load', 3300, 2600, true, null],
    ['right', 'page load', 4200, 2600, false, null],
  ])
})

test('an opening the page was hidden during is not reported', () => {
  const h = harness()
  h.at(10)
  h.timer.viewStarted('boot')
  h.timer.transcriptShown('boot')
  h.paint(20)

  h.at(1000)
  h.timer.routeChanged('p1', 'away')
  h.setHidden(true)
  h.at(4000)
  h.setHidden(false)
  h.timer.viewStarted('away')
  h.timer.transcriptShown('away')
  h.paint(4100)
  assert.deepEqual(h.sent, [])

  // A page that loaded hidden (a background tab) never reports its boot.
  const background = harness({ hidden: true, restored: ['boot'] })
  background.at(100)
  background.timer.viewStarted('boot')
  background.setHidden(false)
  background.at(5000)
  background.timer.transcriptShown('boot')
  background.paint(5100)
  assert.deepEqual(background.sent, [])
})

test('navigating to a chat already on screen does not time its next opening from that click', () => {
  const h = harness()
  h.at(10)
  h.timer.viewStarted('a')
  h.timer.transcriptShown('a')
  h.paint(20)
  // Focusing the pane that already shows 'a' opens nothing.
  h.at(1000)
  h.timer.routeChanged('p1', 'a')
  // Later its pane is hidden, then reloads and shows in 2.5 seconds.
  h.at(29_000)
  h.timer.transcriptGone('a')
  h.at(30_000)
  h.timer.viewStarted('a')
  h.timer.transcriptShown('a')
  h.paint(32_500)
  assert.deepEqual(h.sent.map(r => [r.opened_by, r.shown_ms]), [['pane', 2500]])
})

test('starts older than a minute are forgotten rather than timed', () => {
  const h = harness({ restored: ['abandoned'] })
  // A view that started with the page load but never showed its transcript.
  h.at(100)
  h.timer.viewStarted('abandoned')
  // A navigation no opening followed.
  h.at(1000)
  h.timer.routeChanged('p1', 'never')
  h.at(200_000)
  h.timer.transcriptShown('abandoned')
  h.paint(200_100)
  h.at(200_200)
  h.timer.viewStarted('never')
  h.timer.transcriptShown('never')
  h.paint(200_700)
  assert.deepEqual(h.sent, [])
})

test('a slow pane with no navigation is measured from its own view start', () => {
  const h = harness()
  h.at(10)
  h.timer.viewStarted('boot')
  h.timer.transcriptShown('boot')
  h.paint(20)
  h.at(5000)
  h.timer.viewStarted('pane')
  h.at(8000)
  h.timer.transcriptShown('pane')
  h.paint(8100)
  assert.deepEqual(h.sent.map(r => [r.opened_by, r.shown_ms, r.view_started_ms, r.chat_request]), [
    ['pane', 3100, 0, null],
  ])
})

test('a failing report never reaches the opening it describes', () => {
  for (const send of [
    () => { throw new Error('offline') },
    () => Promise.reject(new Error('offline')),
  ]) {
    let clock = 0
    const paints = []
    const timer = createChatOpenTimer({
      now: () => clock,
      isHidden: () => false,
      afterPaint: callback => paints.push(callback),
      navigationTiming: () => null,
      send,
    })
    timer.viewStarted('boot')
    clock = 5000
    assert.doesNotThrow(() => timer.transcriptShown('boot'))
    assert.doesNotThrow(() => paints.splice(0).forEach(callback => callback()))
  }
})

test('work before an opening is not counted against it', () => {
  const h = harness()
  h.timer.viewStarted('boot')
  h.timer.transcriptShown('boot')
  h.paint(20)
  h.timer.markLongTasksSupported()
  for (let i = 0; i < 500; i += 1) {
    h.at(i * 1000)
    h.timer.noteLongTask({ startTime: i * 1000, duration: 60 })
    h.timer.noteResource({ name: `https://x/api/chats/c${i}?limit=20`, startTime: i * 1000, responseEnd: i * 1000 + 5 })
  }
  h.at(500_000)
  h.timer.viewStarted('late')
  h.at(503_000)
  h.timer.transcriptShown('late')
  h.paint(503_000)
  assert.equal(h.sent[0].busy_ms, 0)
  assert.equal(h.sent[0].chat_request, null)
})

// The page's first transcript, so later openings are not part of the load.
function booted(options) {
  const h = harness({ ...options, restored: ['boot'] })
  h.at(10)
  h.timer.viewStarted('boot')
  h.timer.transcriptShown('boot')
  h.paint(20)
  return h
}

test('leaving a chat before it loads cancels that navigation; Back is timed afresh', () => {
  const h = booted()
  h.at(1000)
  h.timer.routeChanged('p1', 'x')
  // The pane moves on to an app before the chat's view starts.
  h.at(1200)
  h.timer.routeChanged('p1', null)
  // Later the chat's pane loads it on its own: timed from that start, not the
  // abandoned click.
  h.at(20_000)
  h.timer.viewStarted('x')
  h.timer.transcriptShown('x')
  h.paint(20_600)
  assert.deepEqual(h.sent, [])
  h.timer.transcriptGone('x')
  h.timer.viewStopped('x')

  // Back to the chat is a navigation like any other.
  h.at(40_000)
  h.timer.routeChanged('p1', 'x')
  h.at(40_100)
  h.timer.viewStarted('x')
  h.at(42_900)
  h.timer.transcriptShown('x')
  h.paint(43_000)
  assert.deepEqual(h.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms, r.view_started_ms]), [
    ['x', 'navigation', 3000, 100],
  ])
})

test('openings in two panes overlap without cutting each other short', () => {
  const h = booted()
  // Both clicks land while the shell code is still downloading, before either
  // view starts.
  h.at(1000)
  h.timer.routeChanged('left', 'a')
  h.at(1500)
  h.timer.routeChanged('right', 'b')
  h.at(4000)
  h.timer.viewStarted('a')
  h.timer.viewStarted('b')
  // A third chat opened in the left pane after 'a' started does not move
  // 'a's start either.
  h.at(4200)
  h.timer.routeChanged('left', 'c')
  h.at(4900)
  h.timer.transcriptShown('a')
  h.paint(5000)
  h.at(5900)
  h.timer.transcriptShown('b')
  h.paint(6000)
  assert.deepEqual(h.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms]), [
    ['a', 'navigation', 4000],
    ['b', 'navigation', 4500],
  ])
})

test('a transcript that leaves before its frame is painted is not reported', () => {
  const h = booted()
  h.at(1000)
  h.timer.routeChanged('p1', 'brief')
  h.timer.viewStarted('brief')
  h.at(4000)
  h.timer.transcriptShown('brief')
  h.timer.transcriptGone('brief')
  h.timer.viewStopped('brief')
  h.paint(4100)
  assert.deepEqual(h.sent, [])
})

test('a view that stopped loading forgets its start', () => {
  const h = booted()
  h.at(1000)
  h.timer.viewStarted('left-early')
  h.at(1500)
  h.timer.viewStopped('left-early')
  // Its pane shows it again much later and loads quickly.
  h.at(30_000)
  h.timer.viewStarted('left-early')
  h.timer.transcriptShown('left-early')
  h.paint(30_400)
  assert.deepEqual(h.sent, [])
})

test('clicking a chat whose pane is already loading it keeps the earlier start', () => {
  const h = booted()
  h.at(1000)
  h.timer.viewStarted('loading')
  h.at(2000)
  h.timer.routeChanged('p2', 'loading')
  h.at(3400)
  h.timer.transcriptShown('loading')
  h.paint(3500)
  assert.deepEqual(h.sent.map(r => [r.opened_by, r.shown_ms]), [['pane', 2500]])
  // The click was consumed by that opening, so the next one is not timed from it.
  h.timer.transcriptGone('loading')
  h.timer.viewStopped('loading')
  h.at(10_000)
  h.timer.viewStarted('loading')
  h.timer.transcriptShown('loading')
  h.paint(10_300)
  assert.equal(h.sent.length, 1)
})

test('a page that loads without a chat on screen times later chats by their own start', () => {
  const h = harness({ navigation: { domContentLoadedEventEnd: 900 } })
  // An app was on screen; nothing was restored into a chat pane.
  h.at(30_000)
  h.timer.routeChanged('p1', 'later')
  h.at(30_100)
  h.timer.viewStarted('later')
  h.at(32_900)
  h.timer.transcriptShown('later')
  h.paint(33_000)
  assert.deepEqual(h.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms, r.page_ready_ms]), [
    ['later', 'navigation', 3000, null],
  ])

  // Nor is a pane that starts loading a chat on its own, before any transcript
  // was shown, part of the page load.
  const quiet = harness()
  quiet.at(20_000)
  quiet.timer.viewStarted('side')
  quiet.at(22_400)
  quiet.timer.transcriptShown('side')
  quiet.paint(22_500)
  assert.deepEqual(quiet.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms]), [['side', 'pane', 2500]])
})

test('routing during startup belongs to the page load', () => {
  const h = harness({ navigation: { domContentLoadedEventEnd: 900 }, restored: null })
  // Crash recovery or a deep link routes before startup routing finishes.
  h.at(400)
  h.timer.routeChanged('p1', 'restored')
  h.timer.pageRestored(['restored'])
  h.at(500)
  h.timer.viewStarted('restored')
  h.at(2900)
  h.timer.transcriptShown('restored')
  h.paint(3000)
  assert.deepEqual(h.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms, r.page_ready_ms]), [
    ['restored', 'page load', 3000, 900],
  ])
})

test('a chat that opens empty is not timed until its first message', () => {
  const h = booted()
  // New Chat's row exists at once and its empty screen settles quickly.
  h.at(1000)
  h.timer.routeChanged('p1', 'blank')
  h.timer.viewStarted('blank')
  h.at(1300)
  h.timer.viewStopped('blank')
  h.timer.openingSettled('blank')
  // The first message, sent 12 seconds later, shows at once.
  h.at(13_300)
  h.timer.transcriptGone('blank')
  h.timer.viewStarted('blank')
  h.timer.transcriptShown('blank')
  h.paint(13_316)
  assert.deepEqual(h.sent, [])

  // A page restored onto an empty chat waits for nobody either.
  const restored = harness({ restored: ['empty'] })
  restored.at(500)
  restored.timer.viewStarted('empty')
  restored.at(800)
  restored.timer.viewStopped('empty')
  restored.timer.openingSettled('empty')
  restored.at(20_000)
  restored.timer.transcriptGone('empty')
  restored.timer.viewStarted('empty')
  restored.timer.transcriptShown('empty')
  restored.paint(20_016)
  assert.deepEqual(restored.sent, [])
})

test('long tasks are observed only where the browser records them', () => {
  class FakeObserver {
    constructor(callback) { this.callback = callback; FakeObserver.made += 1 }
    observe(options) { this.options = options }
  }
  FakeObserver.made = 0
  FakeObserver.supportedEntryTypes = ['navigation', 'resource']
  // Safari and Firefox accept an unknown type without throwing; the list of
  // supported types is what says no.
  assert.equal(observeEntries('longtask', () => {}, FakeObserver), null)
  assert.equal(FakeObserver.made, 0)

  const seen = []
  const observer = observeEntries('resource', entry => seen.push(entry), FakeObserver)
  assert.deepEqual(observer.options, { type: 'resource', buffered: true })
  observer.callback({ getEntries: () => [{ name: 'a' }] })
  assert.deepEqual(seen, [{ name: 'a' }])

  // A browser without the list is treated as recording nothing.
  class Bare {}
  assert.equal(observeEntries('resource', () => {}, Bare), null)
})

test('a long task in the frame that shows the transcript is counted', () => {
  const h = booted()
  h.timer.markLongTasksSupported()
  h.at(1000)
  h.timer.routeChanged('p1', 'heavy')
  h.timer.viewStarted('heavy')
  h.at(3000)
  h.timer.transcriptShown('heavy')
  // The browser reports this frame's long task only after the report is
  // built, unless it is asked for its pending entries first.
  h.undelivered.push({ startTime: 3000, duration: 600 })
  h.paint(3700)
  assert.deepEqual(h.sent.map(r => [r.shown_ms, r.busy_ms]), [[2700, 600]])
})

test('a page that signs in first times its restored chats from when the shell is asked for', () => {
  const h = harness({ navigation: { domContentLoadedEventEnd: 600 }, restored: null })
  // Twenty seconds on the sign-in screen, hidden for part of it.
  h.at(5000)
  h.setHidden(true)
  h.at(8000)
  h.setHidden(false)
  h.at(20_000)
  h.timer.shellRequested()
  h.at(20_400)
  h.timer.pageRestored(['restored'])
  // A hidden spell the browser's history reports late is placed when it
  // happened, long before the shell.
  h.timer.noteVisibilityChange(300)
  h.at(20_500)
  h.timer.viewStarted('restored')
  h.at(22_900)
  h.timer.transcriptShown('restored')
  h.paint(23_000)
  assert.deepEqual(h.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms, r.page_ready_ms]), [
    ['restored', 'page load', 3000, null],
  ])
})

test('a page hidden while it loaded does not report its restored chats', () => {
  for (const hide of [
    // The timer saw it happen.
    h => { h.at(1500); h.setHidden(true); h.at(9000); h.setHidden(false) },
    // It happened before the timer ran; the browser's visibility history says so.
    h => { h.at(9000); h.timer.noteVisibilityChange(300) },
  ]) {
    const h = harness({ restored: null })
    hide(h)
    h.timer.pageRestored(['restored'])
    h.timer.viewStarted('restored')
    h.at(9400)
    h.timer.transcriptShown('restored')
    h.paint(9500)
    assert.deepEqual(h.sent, [])
  }
})

test('a chat that shows its empty or error screen at once drops what was waiting to open it', () => {
  // A saved blank chat paints its empty screen in the first frame, so its view
  // never starts loading: the click that opened it must not time the first
  // message sent later.
  const h = booted()
  h.at(1000)
  h.timer.routeChanged('p1', 'blank')
  h.timer.openingSettled('blank')
  h.at(15_000)
  h.timer.transcriptGone('blank')
  h.timer.viewStarted('blank')
  h.timer.transcriptShown('blank')
  h.paint(15_016)
  assert.deepEqual(h.sent, [])

  // The same for a chat the page load restored onto its empty screen.
  const restored = harness({ restored: ['blank'] })
  restored.at(400)
  restored.timer.openingSettled('blank')
  restored.at(9000)
  restored.timer.transcriptGone('blank')
  restored.timer.viewStarted('blank')
  restored.timer.transcriptShown('blank')
  restored.paint(9016)
  assert.deepEqual(restored.sent, [])

  // A load error ends the opening too; a slow Retry is timed from the Retry.
  const failed = booted()
  failed.at(1000)
  failed.timer.routeChanged('p1', 'broken')
  failed.timer.viewStarted('broken')
  failed.at(1800)
  failed.timer.viewStopped('broken')
  failed.timer.openingSettled('broken')
  failed.at(30_000)
  failed.timer.transcriptGone('broken')
  failed.timer.viewStarted('broken')
  failed.at(32_400)
  failed.timer.transcriptShown('broken')
  failed.paint(32_500)
  assert.deepEqual(failed.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms]), [['broken', 'pane', 2500]])
})

test('an opening that starts or ends while the page is hidden is not reported', () => {
  // A chat opened while the owner's tab is in the background (an agent opening
  // it beside a chat) shows at once, but its frame waits for their return.
  const shownWhileAway = booted()
  shownWhileAway.at(1000)
  shownWhileAway.setHidden(true)
  shownWhileAway.at(2000)
  shownWhileAway.timer.routeChanged('p2', 'opened')
  shownWhileAway.timer.viewStarted('opened')
  shownWhileAway.at(2300)
  shownWhileAway.timer.transcriptShown('opened')
  shownWhileAway.at(902_000)
  shownWhileAway.setHidden(false)
  shownWhileAway.paint(902_016)
  assert.deepEqual(shownWhileAway.sent, [])

  // The same opening shown just after the return.
  const shownOnReturn = booted()
  shownOnReturn.at(1000)
  shownOnReturn.setHidden(true)
  shownOnReturn.at(2000)
  shownOnReturn.timer.routeChanged('p2', 'opened')
  shownOnReturn.timer.viewStarted('opened')
  shownOnReturn.at(6000)
  shownOnReturn.setHidden(false)
  shownOnReturn.at(6100)
  shownOnReturn.timer.transcriptShown('opened')
  shownOnReturn.paint(6116)
  assert.deepEqual(shownOnReturn.sent, [])

  // A slow opening that starts after the return is still reported.
  shownOnReturn.at(10_000)
  shownOnReturn.timer.routeChanged('p1', 'later')
  shownOnReturn.timer.viewStarted('later')
  shownOnReturn.at(13_000)
  shownOnReturn.timer.transcriptShown('later')
  shownOnReturn.paint(13_016)
  assert.deepEqual(shownOnReturn.sent.map(r => [r.chat_id, r.shown_ms]), [['later', 3016]])
})

test('an opening whose frame lands a minute or more after its start is not reported', () => {
  const h = booted()
  h.at(1000)
  h.timer.routeChanged('p1', 'slow')
  h.timer.viewStarted('slow')
  h.at(59_000)
  h.timer.transcriptShown('slow')
  h.paint(61_000)
  assert.deepEqual(h.sent, [])
})

test('navigating to a chat already settled on screen does not time its next opening from that click', () => {
  // A blank chat sits on one side of a split view; Back from the other side
  // only moves focus to it.
  const h = booted()
  h.at(500)
  h.timer.openingSettled('blank')
  h.at(1000)
  h.timer.routeChanged('p1', 'blank')
  // Its first message, 14 seconds later, shows at once.
  h.at(15_000)
  h.timer.transcriptGone('blank')
  h.timer.viewStarted('blank')
  h.timer.transcriptShown('blank')
  h.paint(15_016)
  assert.deepEqual(h.sent, [])

  // A chat that failed to load: clicking its row while it is on screen does
  // not time a later Retry from that click.
  const failed = booted()
  failed.at(500)
  failed.timer.openingSettled('broken')
  failed.at(1000)
  failed.timer.routeChanged('p1', 'broken')
  failed.at(20_000)
  failed.timer.transcriptGone('broken')
  failed.timer.viewStarted('broken')
  failed.at(20_400)
  failed.timer.transcriptShown('broken')
  failed.paint(20_416)
  assert.deepEqual(failed.sent, [])

  // Once the settled screen has left, a navigation back to it is timed.
  const away = booted()
  away.at(500)
  away.timer.openingSettled('blank')
  away.at(1000)
  away.timer.transcriptGone('blank')
  away.at(5000)
  away.timer.routeChanged('p1', 'blank')
  away.timer.viewStarted('blank')
  away.at(7500)
  away.timer.transcriptShown('blank')
  away.paint(7516)
  assert.deepEqual(away.sent.map(r => [r.chat_id, r.opened_by, r.shown_ms]), [['blank', 'navigation', 2516]])
})

test('calls held until the timer arrived are timed from when they happened', () => {
  let clock = 0
  const paints = []
  const sent = []
  const timer = createReplayableTimer({
    now: () => clock,
    isHidden: () => false,
    afterPaint: callback => paints.push(callback),
    navigationTiming: () => null,
    send: report => { sent.push(report) },
  })
  const paint = ms => { clock = ms; paints.splice(0).forEach(callback => callback()) }
  // The timer's chunk arrives at 3 seconds. Before that the page load restored
  // two chats, a navigation began, and one chat even showed its transcript.
  clock = 3000
  timer.replay([
    { method: 'pageRestored', args: [['boot', 'early']], at: 300 },
    { method: 'viewStarted', args: ['boot'], at: 400 },
    { method: 'viewStarted', args: ['early'], at: 450 },
    { method: 'routeChanged', args: ['p2', 'next'], at: 1000 },
    { method: 'transcriptShown', args: ['early'], at: 2600 },
  ])
  clock = 3100
  timer.viewStarted('next')
  clock = 3200
  timer.transcriptShown('boot')
  paint(3300)
  clock = 4000
  timer.transcriptShown('next')
  paint(4016)
  // 'early' was painted long before anyone could measure it.
  assert.deepEqual(sent.map(r => [r.chat_id, r.opened_by, r.shown_ms, r.view_started_ms]), [
    ['boot', 'page load', 3300, 400],
    ['next', 'navigation', 3016, 2100],
  ])
})
