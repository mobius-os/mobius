import { readFileSync, readdirSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  cancelOlderPageWork,
  historyFollowupDirection,
  historyPageMayStart,
  olderPageIsCurrent,
} from '../usePaginationLifecycle.js'
import { newerHistoryBatches, newerPageOutcome, olderHistoryBatches } from '../olderHistoryBatches.js'
import {
  newerHistoryShouldLoad,
  olderHistoryRetryDelayMs,
  olderHistoryShouldLoad,
} from '../scroll/policy.js'

// Sole-writer guard for the dynamic bottom spacer. useScrollMode derives its
// exact height from the latest user row's visibility and content deficit. A
// disclosure, renderer, or component writing the same height independently can
// strand provisional blank room after QA/tool/image layout changes, so any
// second writer is a contract bug.

const dir = dirname(fileURLToPath(import.meta.url))
const chatViewDir = join(dir, '..')

const OWNER = 'useScrollMode.js'
const ownerSource = readFileSync(join(chatViewDir, OWNER), 'utf8')
const chatViewSource = readFileSync(join(chatViewDir, 'ChatView.jsx'), 'utf8')

// A line that assigns a height to the dynamic spacer. Matches
// `spacer.style.height = ...` / `spacerEl.style.height = ...` on any variable,
// scoped to files that reference the spacer selector so a stray `.style.height`
// on an unrelated element (e.g. the composer textarea) is not a false hit.
const SPACER_HEIGHT_WRITE = /\.style\.height\s*=/

function sourceFiles(root) {
  const out = []
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    if (entry.name === '__tests__' || entry.name === 'node_modules') continue
    const full = join(root, entry.name)
    if (entry.isDirectory()) out.push(...sourceFiles(full))
    else if (/\.(js|jsx)$/.test(entry.name)) out.push({ name: entry.name, full })
  }
  return out
}

test('only sanctioned modules write the dynamic spacer height', () => {
  const offenders = []
  for (const { name, full } of sourceFiles(chatViewDir)) {
    if (name === OWNER) continue
    const src = readFileSync(full, 'utf8')
    if (!src.includes('.spacer-dynamic')) continue
    if (SPACER_HEIGHT_WRITE.test(src)) offenders.push(name)
  }
  assert.deepEqual(offenders, [],
    `these modules write .spacer-dynamic height outside its sole owner `
    + `(${OWNER}): ${offenders.join(', ')}. Route spacer sizing `
    + `through useScrollMode's sizeSpacer instead of mutating it directly.`)
})

test('the sole spacer owner still exists (guard is not vacuous)', () => {
  // If a refactor renames these files the guard above would silently pass with
  // nothing to check; assert the owners are present so the guard stays live.
  const writers = sourceFiles(chatViewDir).filter(({ full }) => {
    const src = readFileSync(full, 'utf8')
    return src.includes('.spacer-dynamic') && SPACER_HEIGHT_WRITE.test(src)
  }).map(f => f.name).sort()
  assert.deepEqual(writers, [OWNER])

  const write = /style\.setProperty\(\s*['"]--composer-h['"]/
  const clearanceWriters = sourceFiles(chatViewDir).filter(({ full }) => (
    write.test(readFileSync(full, 'utf8'))
  )).map(f => f.name).sort()
  assert.deepEqual(clearanceWriters, [OWNER],
    'composer clearance can clamp scrollTop indirectly, so route it through '
    + 'the same reader-authority gate as spacer and direct scroll writes')
})

test('gesture scroll frames defer anchor, spacer, and persistence work until settle', () => {
  const start = ownerSource.indexOf('const onScroll = () => {')
  const end = ownerSource.indexOf(
    "scrollEl.addEventListener('scroll', onScroll",
    start,
  )
  const hotPath = ownerSource.slice(start, end)
  assert.ok(start >= 0 && end > start, 'scroll hot path must remain discoverable')
  assert.doesNotMatch(
    hotPath,
    /persistMode|sizeSpacer|contentHoldModeFromScroll|_lastUserRowEl|querySelector/,
    'per-frame scroll handling must not traverse messages, resize layout, or persist',
  )
  assert.match(
    hotPath,
    /scheduleReaderSettle\(\)/,
    'every scroll event must renew the guaranteed quiet edge',
  )
  const scheduleStart = ownerSource.indexOf('const scheduleReaderSettle = () => {')
  const scheduleEnd = ownerSource.indexOf('const discardPendingReaderSettle =', scheduleStart)
  const schedulePath = ownerSource.slice(scheduleStart, scheduleEnd)
  assert.ok(scheduleStart >= 0 && scheduleEnd > scheduleStart)
  assert.match(schedulePath,
    /clearTimeout\(readerSettleTimerRef\.current\)[\s\S]*?setTimeout\(\(\) => \{[\s\S]*?settlePendingReaderGestureRef\.current\?\.\(\)[\s\S]*?GESTURE_SETTLE_MS\)/,
    'one gesture-owned timer must settle through the current controller bridge')
  assert.doesNotMatch(hotPath, /hasNativeScrollEnd/,
    'feature detection must not trust browsers to deliver an advertised scrollend')
  assert.match(
    ownerSource,
    /addEventListener\('scrollend', settleReaderScroll/,
    'native scrollend should complete the same settlement path early',
  )
  assert.match(hotPath, /atBottom:\s*distanceToBottom\s*<=\s*followStickBand\(\)/,
    'the intent reducer must latch the follow-stick band, not a pixel-exact tail')
  assert.match(hotPath, /readerScrollEscapeDirection\(/,
    'directionless native scrollbar movement must update the escape latch')
  assert.match(hotPath, /movementDirection:\s*scrollEscapeDir/,
    'upward reader movement must retire any earlier tail-arrival latch')

  const settleStart = ownerSource.indexOf('const settleReaderScroll = ({ exiting = false } = {}) => {')
  const settleEnd = ownerSource.indexOf(
    'const releasePendingGesture = (sequence) => {',
    settleStart,
  )
  const settlePath = ownerSource.slice(settleStart, settleEnd)
  assert.ok(settleStart >= 0 && settleEnd > settleStart,
    'reader settlement path must remain discoverable')
  assert.match(settlePath, /anchorModeFromScroll/)
  assert.match(settlePath, /modeAfterReaderGesture/)
  assert.match(settlePath, /escaped:\s*settledEscaped/)
  assert.match(settlePath, /reachedNearBottom:\s*settledReachedNearBottom/)
  assert.doesNotMatch(settlePath, /wasFollowing/,
    'prior follow state cannot authorize a far-up reader gesture to follow again')
  assert.doesNotMatch(settlePath, /spacerH|hasReservedTail/,
    'physical-bottom intent must not branch on invisible reservation')
  assert.match(settlePath, /persistMode\(\)/)
  assert.match(settlePath, /sizeSpacer\(currentAuthority\(\)\)/)
  assert.doesNotMatch(settlePath, /PIN_USER_MSG|contentHoldModeFromScroll/,
    'a reader gesture may hold or follow but must never recreate pin authority')
  assert.doesNotMatch(
    settlePath,
    /scrollEl\.scrollHeight\s*>\s*scrollEl\.clientHeight/,
    'a live spacer collapse must not leave the pre-gesture pin armed',
  )
})

test('automatic geometry owners and newer semantic actions share reader authority', () => {
  const writeStart = ownerSource.indexOf('const writeMode = useCallback(')
  const writeEnd = ownerSource.indexOf('const persistMode =', writeStart)
  const writePath = ownerSource.slice(writeStart, writeEnd)
  assert.match(writePath, /scrollAuthorityAllowsCommit/,
    'direct scroll writes must reject stale generations')

  const spacerStart = ownerSource.indexOf('function sizeSpacer(')
  const spacerEnd = ownerSource.indexOf('function maybeApplyMode(', spacerStart)
  const spacerPath = ownerSource.slice(spacerStart, spacerEnd)
  assert.match(spacerPath, /layoutOwnsScroll\(authorityVersion\)/)
  assert.ok(
    spacerPath.indexOf('layoutOwnsScroll(authorityVersion)')
      < spacerPath.indexOf("style.setProperty('--composer-h'"),
    'composer clearance must be gated before it mutates layout',
  )
  assert.ok(
    spacerPath.indexOf('layoutOwnsScroll(authorityVersion)')
      < spacerPath.indexOf('spacerEl.style.height ='),
    'spacer height must be gated before it mutates layout',
  )

  const terminalStart = ownerSource.indexOf('const settleStreamingPin =')
  const terminalEnd = ownerSource.indexOf('const paneResized =', terminalStart)
  const terminalPath = ownerSource.slice(terminalStart, terminalEnd)
  assert.match(terminalPath, /terminalAuthorityVersion/)
  assert.match(terminalPath, /scrollAuthorityAllowsCommit/,
    'terminal rAF work must reject a later reader generation')

  const readerHotStart = ownerSource.indexOf('const onScroll = () => {')
  const readerHotEnd = ownerSource.indexOf(
    "scrollEl.addEventListener('scroll', onScroll",
    readerHotStart,
  )
  const readerHotPath = ownerSource.slice(readerHotStart, readerHotEnd)
  assert.match(
    readerHotPath,
    /readerIntentAfterScroll\(\{/,
    'actual scrolls must claim generations by input sequence, not quiet batch',
  )

  assert.match(terminalPath, /authority === 'wait'/)
  assert.match(terminalPath, /requestAnimationFrame\(inspectCommittedLayout\)/,
    'terminal settlement must wait through a no-scroll tap instead of retiring pin')
  assert.doesNotMatch(terminalPath, /terminal:reader-owns/)

  const supersedeStart = ownerSource.indexOf(
    'const supersedePendingReaderGesture =',
  )
  const supersedeEnd = ownerSource.indexOf(
    'const captureSendIntent =',
    supersedeStart,
  )
  const supersedePath = ownerSource.slice(supersedeStart, supersedeEnd)
  assert.ok(supersedeStart >= 0 && supersedeEnd > supersedeStart,
    'semantic-action ownership handoff must remain discoverable')
  assert.match(supersedePath, /discardPendingReaderSettleRef\.current\?\.\(\)/)

  const captureStart = supersedeEnd
  const captureEnd = ownerSource.indexOf(
    'const sendIntentIsCurrent =',
    captureStart,
  )
  const capturePath = ownerSource.slice(captureStart, captureEnd)
  assert.ok(
    capturePath.indexOf('shouldPinSend({')
      < capturePath.indexOf('supersedePendingReaderGesture()'),
    'send must snapshot current geometry before retiring the gesture that positioned it',
  )

  const questionStart = ownerSource.indexOf(
    'const freezeQuestionSubmission =',
  )
  const questionEnd = ownerSource.indexOf(
    'const preparePaginationPrepend =',
    questionStart,
  )
  const questionPath = ownerSource.slice(questionStart, questionEnd)
  assert.ok(
    questionPath.indexOf('modeForQuestionSubmission(')
      < questionPath.indexOf('supersedePendingReaderGesture()'),
    'question submit must snapshot its card before retiring older settlement',
  )
  assert.ok(
    questionPath.indexOf('supersedePendingReaderGesture()')
      < questionPath.indexOf('transitionMode('),
    'older settlement must be retired before the question anchor is committed',
  )

  const paginationStart = chatViewSource.indexOf('function loadOlderMessages(')
  const paginationEnd = chatViewSource.indexOf('// A tall viewport', paginationStart)
  const paginationPath = chatViewSource.slice(paginationStart, paginationEnd)
  assert.equal(ownerSource.includes('loadingOlderRef'), false,
    'network request lifetime must not suppress genuine reader scroll ownership')
  assert.ok(
    paginationPath.indexOf('capturePaginationRequest()')
      < paginationPath.indexOf('apiFetch('),
    'pagination may capture only reader authority, never geometry, before network time',
  )
  assert.ok(
    paginationPath.indexOf('preparePaginationPrepend(paginationRequest)')
      < paginationPath.indexOf('flushSync(() =>'),
    'pagination must capture the latest reader coordinate before its DOM commit',
  )
  assert.ok(
    paginationPath.indexOf('flushSync(() =>')
      < paginationPath.indexOf('restorePaginationPrepend(anchor)'),
    'pagination must restore the captured coordinate in the same task after commit',
  )
  assert.ok(
    chatViewSource.includes('loadOlderMessages({ readerDriven: userDriven })'),
    'programmatic short-page fills must not inherit reader-driven recursive prefetch',
  )
  assert.ok(
    paginationPath.includes('paginationLifecycleRef.current === paginationLifecycle')
      && chatViewSource.includes('usePaginationLifecycle({'),
    'a delayed pagination continuation must be fenced and cancelled across chat lifecycle',
  )

  const hotStart = ownerSource.indexOf('const onScroll = () => {')
  const hotEnd = ownerSource.indexOf(
    "scrollEl.addEventListener('scroll', onScroll",
    hotStart,
  )
  const hotPath = ownerSource.slice(hotStart, hotEnd)
  assert.match(hotPath, /if \(gesture\.disclosureOwns\) return/,
    'layout scrolls caused by a disclosure must not create a stale reader settle')
  assert.match(
    ownerSource,
    /const onPointerCancelInput = \(\) => \{[\s\S]*?gesture\.disclosureOwns = false[\s\S]*?addEventListener\('pointercancel', onPointerCancelInput/,
    'a disclosure press promoted to a native pan must become reader-owned scroll',
  )

  const composerStart = ownerSource.indexOf('const runComposerTailIntent =')
  const composerEnd = ownerSource.indexOf(
    "scrollEl.addEventListener('pointerdown', onPointerDownInput", composerStart)
  const composerPath = ownerSource.slice(composerStart, composerEnd)
  assert.ok(composerStart >= 0 && composerEnd > composerStart,
    'composer tail intent must remain inside the scroll owner')
  assert.match(composerPath, /composerTailIntentRequestsFollow\(event, scrollEl\)/,
    'composer focus/edit may follow only after checking pre-resize tail geometry')
  assert.ok(
    composerPath.indexOf('supersedePendingReaderGesture()')
      < composerPath.indexOf("transitionMode({ kind: 'FOLLOW_BOTTOM' }"),
    'composer intent must retire an older gesture before keyboard follow begins',
  )
})

// ChatView's own history loaders, run against a scripted network and a
// scroller the test moves: every request is held until the test settles it.
function historyPagingHarness({ offset, rows, total }) {
  const grab = name => {
    const start = chatViewSource.indexOf(`  function ${name}(`)
    assert.ok(start >= 0, `ChatView defines ${name}`)
    return chatViewSource.slice(start, chatViewSource.indexOf('\n  }\n', start) + 4)
  }
  const message = index => ({ role: index % 2 ? 'assistant' : 'user', id: `m${index}`, content: `row ${index}` })
  const range = (from, to) => Array.from({ length: to - from }, (_, i) => message(from + i))
  const view = { offset, messages: range(offset, offset + rows), total }
  const el = { clientHeight: 800, scrollHeight: 8000, scrollTop: 3600 }
  const requests = []
  const frames = []
  const timers = []
  const ref = current => ({ current })
  const scope = {
    scrollRef: ref(el), loading: false, chatId: 'c', CHAT_FETCH_TIMEOUT_MS: 1,
    olderHistoryRetryRef: ref({ timer: 0, attempts: 0 }),
    newerHistoryRetryRef: ref({ timer: 0, attempts: 0 }),
    loadingOlder: ref(false), loadingNewer: ref(false), loadingLatestRef: ref(false),
    olderPageRef: ref(null), newerPageRef: ref(null),
    paginationLifecycleRef: ref(1), newerPaginationLifecycleRef: ref(1),
    paginationFollowupRafRef: ref(0), newerPageFollowupRafRef: ref(0),
    chatIdStaleRef: ref(false), activationSettledRef: ref(true),
    hasUnloadedNewerRef: ref(true),
    offsetRef: { get current() { return view.offset } },
    messagesRef: { get current() { return view.messages } },
    olderPageIsCurrent, historyPageMayStart, historyFollowupDirection,
    olderHistoryShouldLoad, newerHistoryShouldLoad, olderHistoryRetryDelayMs,
    olderHistoryBatches, newerHistoryBatches, newerPageOutcome,
    capturePaginationRequest: () => null, preparePaginationPrepend: () => null,
    restorePaginationPrepend: () => {}, flushSync: run => run(),
    chatPath: id => `/api/chats/${id}`, jsonOrThrow: data => data,
    apiFetch: url => new Promise((resolve, reject) => requests.push({ url, resolve, reject })),
    commitMessages: (update, nextOffset, extra) => {
      view.messages = update(view.messages)
      if (nextOffset !== undefined) view.offset = nextOffset
      if (extra?.total !== undefined) view.total = extra.total
      scope.hasUnloadedNewerRef.current = view.offset + view.messages.length < view.total
    },
    requestAnimationFrame: run => frames.push(run),
    cancelAnimationFrame: () => {},
    setTimeout: (run, delay) => timers.push({ run, delay }),
    queryClient: { setQueryData: () => {} }, chatMessagesQueryKey: id => ['chat', id],
    resumeLatestAfterAttach: async () => {}, followLatestIncludingUnloaded: async () => false,
    console: { error: () => {} },
  }
  const source = ['loadOlderMessages', 'loadNewerMessages', 'loadHistoryFollowup'].map(grab).join('\n')
  const loaders = new Function(...Object.keys(scope),
    `${source}\nreturn { loadOlderMessages, loadNewerMessages }`)(...Object.values(scope))
  const settle = async () => { for (let i = 0; i < 5; i += 1) await Promise.resolve() }
  return {
    view, el, requests, timers, scope, ...loaders,
    atTop() { el.scrollTop = 0 },
    atBottom() { el.scrollTop = el.scrollHeight - el.clientHeight },
    async fail(request) { request.reject(new Error('offline')); await settle() },
    async answer(request, page) { request.resolve(page); await settle() },
    flushFrames() { while (frames.length) frames.shift()() },
    newRequests(since) { return requests.slice(since).map(request => request.url) },
  }
}

test('no history page starts after Jump to latest has cancelled the pages in flight', () => {
  const h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atTop()
  // Jump to latest owns the window and cancels both lanes, then awaits the
  // latest page. A wheel near the top lands during that wait.
  h.scope.loadingLatestRef.current = true
  cancelOlderPageWork({ pageRef: h.scope.newerPageRef, loadingRef: h.scope.loadingNewer,
    followupRafRef: h.scope.newerPageFollowupRafRef, retryRef: h.scope.newerHistoryRetryRef })
  cancelOlderPageWork({ pageRef: h.scope.olderPageRef, loadingRef: h.scope.loadingOlder,
    followupRafRef: h.scope.paginationFollowupRafRef, retryRef: h.scope.olderHistoryRetryRef })
  h.loadOlderMessages({ readerDriven: true })
  h.atBottom()
  h.loadNewerMessages({ readerDriven: true })
  assert.deepEqual(h.requests, [], 'rows for the abandoned window are never requested')
  // The latest page is installed; the attached window pages older normally.
  h.scope.loadingLatestRef.current = false
  h.view.offset = 480
  h.view.messages = h.view.messages.slice(0, 20)
  h.scope.hasUnloadedNewerRef.current = false
  h.atTop()
  h.loadOlderMessages({ readerDriven: true })
  assert.deepEqual(h.newRequests(0), ['/api/chats/c?limit=20&before=480&compact=1'])
})

test('a failed history page services the edge the reader moved to, and keeps its own retry', async () => {
  // Older page fails after the reader moved to the bottom.
  let h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atTop()
  h.loadOlderMessages({ readerDriven: true })
  h.atBottom()
  h.loadNewerMessages({ readerDriven: true })
  assert.equal(h.requests.length, 1, 'one page at a time')
  await h.fail(h.requests[0])
  assert.deepEqual(h.newRequests(1), ['/api/chats/c?limit=20&after=120&compact=1'])
  assert.equal(h.timers.length, 1, 'the failed direction keeps its quiet retry')

  // Newer page fails after the reader moved to the top.
  h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atBottom()
  h.loadNewerMessages({ readerDriven: true })
  h.atTop()
  await h.fail(h.requests[0])
  assert.deepEqual(h.newRequests(1), ['/api/chats/c?limit=20&before=100&compact=1'])

  // A reader who stays at the failed edge waits for the backoff retry.
  h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atTop()
  h.loadOlderMessages({ readerDriven: true })
  await h.fail(h.requests[0])
  assert.equal(h.requests.length, 1, 'no immediate second request')
  h.timers[0].run()
  assert.deepEqual(h.newRequests(1), ['/api/chats/c?limit=20&before=100&compact=1'])
})

// A slow older page answered after the chat was refreshed or reopened used to
// stack its rows on a window that already held some of them, and every redraw
// of the two same-key rows left one more copy of the owner's message behind.
test('a history page lands only on the window it was asked for', async () => {
  const row = index => ({ role: index % 2 ? 'assistant' : 'user', id: `m${index}`, content: 'x' })
  const page = (from, to) => ({ offset: from, total: 500, messages: Array.from({ length: to - from }, (_, i) => row(from + i)) })
  const replaceWindow = (h, from, to) => { h.view.offset = from; h.view.messages = page(from, to).messages }
  const ids = h => h.view.messages.map(message => message.id)
  const contiguous = h => assert.deepEqual(ids(h), ids(h).map((_, i) => `m${h.view.offset + i}`), 'every row once, in order')

  // Replaced while the answer was on its way.
  let h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atTop()
  h.loadOlderMessages({ readerDriven: true })
  replaceWindow(h, 98, 119)
  await h.answer(h.requests[0], page(80, 100))
  contiguous(h)
  assert.equal(h.view.offset, 98, 'the page for the replaced window is dropped')
  assert.deepEqual(h.newRequests(1), ['/api/chats/c?limit=20&before=98&compact=1'], 'the reader still gets what is above')
  await h.answer(h.requests[1], page(78, 98))
  h.flushFrames()
  contiguous(h)
  assert.equal(h.view.offset, 78)

  // Replaced between two batches of one page.
  h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atTop()
  h.loadOlderMessages({ readerDriven: true })
  await h.answer(h.requests[0], page(80, 100))
  replaceWindow(h, 90, 120)
  h.flushFrames()
  contiguous(h)
  assert.equal(h.requests[1]?.url, '/api/chats/c?limit=20&before=90&compact=1')

  // A quiet retry asks from where the window starts by then.
  h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atTop()
  h.loadOlderMessages({ readerDriven: true })
  await h.fail(h.requests[0])
  replaceWindow(h, 97, 119)
  h.timers[0].run()
  assert.deepEqual(h.newRequests(1), ['/api/chats/c?limit=20&before=97&compact=1'])

  // A newer page, its window replaced between two batches.
  h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atBottom()
  h.loadNewerMessages({ readerDriven: true })
  await h.answer(h.requests[0], page(120, 140))
  assert.ok(h.view.messages.length > 20 && h.view.messages.length < 40, 'only the first batch is in')
  replaceWindow(h, 100, 135)
  h.flushFrames()
  contiguous(h)
  assert.deepEqual(h.newRequests(1), ['/api/chats/c?limit=20&after=135&compact=1'])
})

test('a finished history page still continues its own edge, then the other', async () => {
  const h = historyPagingHarness({ offset: 100, rows: 20, total: 500 })
  h.atTop()
  h.loadOlderMessages({ readerDriven: true })
  h.atBottom()
  await h.answer(h.requests[0], {
    offset: 80, total: 500,
    messages: Array.from({ length: 20 }, (_, i) => ({ role: i % 2 ? 'assistant' : 'user', id: `m${80 + i}`, content: 'x' })),
  })
  h.flushFrames()
  assert.equal(h.view.offset, 80)
  assert.deepEqual(h.newRequests(1), ['/api/chats/c?limit=20&after=120&compact=1'])
})
