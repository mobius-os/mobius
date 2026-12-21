// Retired history work cannot paint into a newer reader action or chat.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from './react-hook-shim.mjs'
import usePaginationLifecycle, {
  cancelOlderPageWork,
  historyFollowupDirection,
  historyPageMayStart,
  olderPageIsCurrent,
} from '../../usePaginationLifecycle.js'

const ref = current => ({ current })

test('send or Q&A cancellation retires the active page, both frame lanes, and quiet retry', () => {
  const cancelled = []
  const prior = globalThis.cancelAnimationFrame
  globalThis.cancelAnimationFrame = id => cancelled.push(id)
  const timer = setTimeout(() => assert.fail('retired retry fired'), 1000)
  try {
    const page = { frame: 12, cancelled: false }
    const refs = {
      pageRef: ref(page), loadingRef: ref(true),
      followupRafRef: ref(13), retryRef: ref({ timer, attempts: 2 }),
    }
    const lifecycleRef = ref(4)
    assert.equal(olderPageIsCurrent({ page, pageRef: refs.pageRef,
      lifecycle: 4, lifecycleRef, chatStale: false }), true)
    cancelOlderPageWork(refs)
    assert.deepEqual(cancelled, [12, 13])
    assert.equal(refs.pageRef.current, null)
    assert.equal(refs.loadingRef.current, false)
    assert.equal(refs.followupRafRef.current, 0)
    assert.equal(refs.retryRef.current.timer, 0)
    assert.equal(olderPageIsCurrent({ page, pageRef: refs.pageRef,
      lifecycle: 4, lifecycleRef, chatStale: false }), false,
    'a late network response or frame cannot prepend after cancellation')
  } finally {
    clearTimeout(timer)
    globalThis.cancelAnimationFrame = prior
  }
})

test('a chat switch layout cleanup fences queued older-page paint before the next chat', () => {
  const cancelled = []
  const prior = globalThis.cancelAnimationFrame
  globalThis.cancelAnimationFrame = id => cancelled.push(id)
  const props = {
    chatId: 'a', hidden: false, loadNonce: 0, provisionalNewChat: false,
    searchAnchorKey: null, searchRevealId: null,
    loadingRef: ref(true), pageRef: ref(null),
    followupRafRef: ref(0), retryRef: ref({ timer: 0, attempts: 2 }),
  }
  try {
    const h = renderHook(() => usePaginationLifecycle(props))
    const lifecycle = h.result.current.current
    const page = { frame: 22, cancelled: false }
    props.pageRef.current = page
    props.followupRafRef.current = 23
    props.chatId = 'b'
    h.rerender()
    assert.deepEqual(cancelled, [22, 23])
    assert.equal(page.cancelled, true)
    assert.equal(props.pageRef.current, null)
    assert.equal(props.loadingRef.current, false)
    assert.equal(props.retryRef.current.attempts, 0)
    assert.equal(olderPageIsCurrent({ page, pageRef: props.pageRef,
      lifecycle, lifecycleRef: h.result.current, chatStale: false }), false)
    h.unmount()
  } finally {
    globalThis.cancelAnimationFrame = prior
  }
})

test('no history page starts while Jump to latest replaces a detached window', () => {
  const prior = globalThis.cancelAnimationFrame
  globalThis.cancelAnimationFrame = () => {}
  try {
    const lane = () => ({
      pageRef: ref({ frame: 0, cancelled: false }), loadingRef: ref(true),
      followupRafRef: ref(0), retryRef: ref({ timer: 0, attempts: 0 }),
    })
    const older = lane()
    const newer = lane()
    const loadingLatest = ref(false)
    const mayStart = () => historyPageMayStart({
      loadingOlder: older.loadingRef.current,
      loadingNewer: newer.loadingRef.current,
      loadingLatest: loadingLatest.current,
    })
    assert.equal(mayStart(), false, 'one page at a time')
    // Jump to latest claims the window, then cancels both lanes before it
    // awaits the latest page.
    loadingLatest.current = true
    cancelOlderPageWork(newer)
    cancelOlderPageWork(older)
    // A wheel near the top during that wait finds both lanes idle, but its
    // rows would belong to the window being replaced.
    assert.equal(mayStart(), false)
    loadingLatest.current = false
    assert.equal(mayStart(), true, 'the attached window pages again')
  } finally {
    globalThis.cancelAnimationFrame = prior
  }
})

test('a released page services the edge the reader moved to, finished or failed', () => {
  for (const [released, other] of [['older', 'newer'], ['newer', 'older']]) {
    const due = (own, opposite) => ({ [`${released}Due`]: own, [`${other}Due`]: opposite })
    // A finished page continues its own direction first.
    assert.equal(historyFollowupDirection({ released, ...due(true, true) }), released)
    assert.equal(historyFollowupDirection({ released, ...due(false, true) }), other)
    assert.equal(historyFollowupDirection({ released, ...due(false, false) }), null)
    // A failed page leaves its own edge to its quiet retry and backoff, but
    // the opposite edge the reader reached meanwhile loads now.
    assert.equal(historyFollowupDirection({ released, failed: true, ...due(false, true) }), other)
    assert.equal(historyFollowupDirection({ released, failed: true, ...due(true, true) }), other)
    assert.equal(historyFollowupDirection({ released, failed: true, ...due(true, false) }), null)
  }
})
