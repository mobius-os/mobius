import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'

const SOURCE = readFileSync(
  new URL('../../../public/sw-push.js', import.meta.url),
  'utf8',
)
const BADGE_PNG = readFileSync(
  new URL('../../../public/icons/notification-badge.png', import.meta.url),
)
const BADGE_SVG = readFileSync(
  new URL('../../../public/icons/notification-badge.svg', import.meta.url),
  'utf8',
)

// _safeTarget is the notification-click allowlist: it normalizes whatever a
// notification carried in `data.target` down to a shell route we are willing
// to open. It lives in the push worker (public/sw-push.js), which owns push
// and notificationclick. Extract it from source (same approach as the denylist
// test) rather than importing the worker, which needs a
// ServiceWorkerGlobalScope.
function loadSafeTarget() {
  const start = SOURCE.indexOf('function _safeTarget(raw) {')
  assert.ok(start !== -1, '_safeTarget exists in sw-push.js')
  let depth = 0
  let end = -1
  for (let i = SOURCE.indexOf('{', start); i < SOURCE.length; i += 1) {
    if (SOURCE[i] === '{') depth += 1
    else if (SOURCE[i] === '}') {
      depth -= 1
      if (depth === 0) { end = i + 1; break }
    }
  }
  assert.ok(end !== -1, '_safeTarget body is balanced')
  // _safeTarget compares absolute targets against the worker's own origin, so
  // give it one.
  return Function(
    'self',
    `"use strict"; ${SOURCE.slice(start, end)}; return _safeTarget`,
  )({ location: { origin: 'https://mobius.test' } })
}

const safeTarget = loadSafeTarget()

test('push worker uses a dedicated transparent 96px status-bar badge', () => {
  assert.match(SOURCE, /badge:\s*['"]\/icons\/notification-badge\.png['"]/)
  assert.deepEqual(
    [...BADGE_PNG.subarray(0, 8)],
    [137, 80, 78, 71, 13, 10, 26, 10],
  )
  assert.equal(BADGE_PNG.readUInt32BE(16), 96)
  assert.equal(BADGE_PNG.readUInt32BE(20), 96)
  assert.equal(BADGE_PNG[25], 6, 'badge PNG must retain its RGBA transparency')
  assert.match(BADGE_SVG, /viewBox="0\.00 0\.00 96\.00 96\.00"/)
})

test('an app deep-link keeps the intent naming which item to open', () => {
  // The agent links Pages artifacts as /shell/?app=pages&intent=artifact:<id>,
  // and sends the SAME url as a notification target. Dropping the intent here
  // opened the app's index instead of the artifact the notification was about.
  assert.equal(
    safeTarget('/shell/?app=pages&intent=artifact:tip-calculator-7f3a'),
    '/shell/?app=pages&intent=artifact%3Atip-calculator-7f3a',
  )
})

test('intent rides a same-origin absolute target and a numeric app id', () => {
  assert.equal(
    safeTarget('https://mobius.test/shell/?app=88&intent=artifact:deck-01'),
    '/shell/?app=88&intent=artifact%3Adeck-01',
  )
  assert.equal(
    safeTarget('HTTPS://mobius.test/shell/?chat=abc'),
    '/shell/?chat=abc',
  )
})

test('a malformed intent is dropped but the app still opens', () => {
  // Fail soft: the app is still a safe destination, so only the unusable
  // intent is discarded.
  for (const bad of ['a b', '../../etc', 'x'.repeat(129), '<script>']) {
    assert.equal(
      safeTarget(`/shell/?app=pages&intent=${encodeURIComponent(bad)}`),
      '/shell/?app=pages',
    )
  }
})

test('targets without an intent are unchanged', () => {
  assert.equal(safeTarget('/shell/?app=pages'), '/shell/?app=pages')
  assert.equal(safeTarget('/shell/?chat=abc'), '/shell/?chat=abc')
  // An owner-input card's notification carries its focus instruction in the
  // target itself; nothing else on a chat link survives the sanitizer.
  assert.equal(safeTarget('/shell/?chat=abc&focus=question'), '/shell/?chat=abc&focus=question')
  assert.equal(safeTarget('/shell/?chat=abc&focus=other'), '/shell/?chat=abc')
  assert.equal(safeTarget('/shell/?chat=abc&intent=x'), '/shell/?chat=abc')
  assert.equal(safeTarget('/shell/'), '/shell/')
})

test('an intent cannot smuggle in a different destination', () => {
  // chat wins only when there is no app; and an intent never widens the route.
  assert.equal(
    safeTarget('/shell/?chat=abc&intent=artifact:x'),
    '/shell/?chat=abc',
  )
  // The intent is encoded, so an injected separator cannot append a param.
  assert.equal(
    safeTarget('/shell/?app=pages&intent=' + encodeURIComponent('a&chat=evil')),
    '/shell/?app=pages',
  )
})

test('a Settings target keeps a well-shaped section and navigates the shell', () => {
  assert.equal(safeTarget('/shell/?settings=ai-providers'), '/shell/?settings=ai-providers')
  assert.equal(
    safeTarget('https://mobius.test/shell/?settings=github&x=1'),
    '/shell/?settings=github',
  )
  // The worker cannot know the section list; it only refuses a malformed id,
  // and the shell narrows the rest to its known sections.
  assert.equal(safeTarget('/shell/?settings=../x'), '/shell/?settings')
  assert.equal(safeTarget('/shell/?settings'), '/shell/?settings')
  assert.equal(safeTarget('/shell/?app=<x>&settings=github'), '/shell/')
})

test('out-of-scope targets still fall back to root', () => {
  assert.equal(safeTarget('https://evil.test/phish?app=pages'), '/')
  // A cross-origin target is refused even when it mimics a valid shell route.
  assert.equal(
    safeTarget('https://evil.test/shell/?app=pages&intent=artifact:x'), '/',
  )
  assert.equal(safeTarget('/app/5'), '/')
  assert.equal(safeTarget('javascript:alert(1)'), '/')
})

// Run the whole push worker against a fake ServiceWorkerGlobalScope so the
// push handler is exercised as the browser would drive it.
function loadPushWorker({ windows = [] } = {}) {
  const listeners = {}
  const shown = []
  const opened = []
  const self = {
    location: { origin: 'https://mobius.test' },
    addEventListener: (type, fn) => { listeners[type] = fn },
    skipWaiting: () => {},
    registration: {
      showNotification: async (title, options) => { shown.push({ title, options }) },
    },
    clients: { claim: async () => {}, matchAll: async () => windows, openWindow: async url => { opened.push(url) } },
  }
  Function('self', `"use strict"; ${SOURCE}`)(self)
  async function push(data) {
    let pending = null
    listeners.push({ data: { json: () => data }, waitUntil: p => { pending = p } })
    await pending
  }
  async function tap(data) {
    let pending = null
    listeners.notificationclick({ notification: { data, close() {} }, waitUntil: p => { pending = p } })
    await pending
  }
  return { push, tap, shown, opened }
}

test('a tagged push replaces its predecessor and still alerts', async () => {
  const worker = loadPushWorker()
  await worker.push({ title: 'New message', tag: 'app:7:dm:alice.example' })
  await worker.push({ title: 'Untagged' })
  assert.equal(worker.shown[0].options.tag, 'app:7:dm:alice.example')
  assert.equal(worker.shown[0].options.renotify, true)
  // Browsers reject renotify without a tag, so an untagged push sets neither.
  assert.equal('tag' in worker.shown[1].options, false)
  assert.equal('renotify' in worker.shown[1].options, false)
})

test('a push for the Projects list opens the Projects list', () => {
  assert.equal(safeTarget('/shell/?projects=1'), '/shell/?projects=1')
  assert.equal(safeTarget('/shell/?projects=0'), '/shell/')
})

test('a push about an invitation to a chat opens the Shared list', () => {
  assert.equal(safeTarget('/shell/?drawer=shared'), '/shell/?drawer=shared')
  assert.equal(safeTarget('/shell/?drawer=other'), '/shell/')
})

test('tapping a push about a project opens that project, in an open window or a new one', async () => {
  const data = { target: '/shell/?project=0b1c-2d' }
  const closed = loadPushWorker()
  await closed.tap(data)
  assert.deepEqual(closed.opened, ['/shell/?project=0b1c-2d'])
  const went = []
  const window = { visibilityState: 'visible', focus: async () => {}, navigate: async url => { went.push(url); return window } }
  await loadPushWorker({ windows: [window] }).tap(data)
  assert.deepEqual(went, ['/shell/?project=0b1c-2d'])
  assert.equal(safeTarget('/shell/?project=../x'), '/shell/')
})
