/* Behavioral coverage for transient dismissible surfaces (the chat image
 * viewer) driven through the real `useNavigation` hook.
 *
 * The surface owns a `kind:'dismissible'` session-history sentinel so the OS
 * back gesture closes it. The failure this locks down is engine-specific: on a
 * wedged WebKit Navigation store (iOS 18.4+) `updateCurrentEntry` throws
 * InvalidStateError, every mirror read comes back unusable, and a traversal
 * therefore arrives looking like an untagged iframe phantom. A close that
 * waited for that traversal left the viewer mounted with a dead close button.
 *
 * The engine below is a session-history double whose traversals settle only
 * when the test says so, which is what makes "the surface closed BEFORE the
 * engine answered" an observable property rather than a source-text claim.
 * It runs in the lib suite, whose loader opts `useNavigation` into the React
 * hook shim the same way `useAppIntentNavigation` and `useFileUpload` already
 * do — the established route for driving a hook with `renderHook`.
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'

const WEDGED = 'The object is in an invalid state.'

function memoryStorage() {
  const values = new Map()
  return {
    getItem: key => (values.has(key) ? values.get(key) : null),
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
  }
}

/**
 * A session-history double.
 *
 * `wedged` makes every Navigation-store read and write throw, exactly as the
 * reported WebKit engine does. `navigationApi: false` models the older iOS
 * Safari that only has `popstate`. `back()` merely QUEUES a traversal — tests
 * call `settle()` to commit it — so the window between an explicit close and
 * the engine's answer is observable, and a traversal that never arrives can be
 * modeled by simply not settling.
 */
function sessionHistory({ wedged = false, navigationApi = true } = {}) {
  const entries = []
  let index = -1
  let queued = 0
  let childEntries = 0
  const navigateHandlers = new Set()
  const windowHandlers = new Map()

  const win = {
    location: { pathname: '/shell/', search: '', href: 'http://localhost/shell/' },
    innerWidth: 390,
    innerHeight: 844,
    addEventListener(type, handler) {
      if (!windowHandlers.has(type)) windowHandlers.set(type, new Set())
      windowHandlers.get(type).add(handler)
    },
    removeEventListener(type, handler) {
      windowHandlers.get(type)?.delete(handler)
    },
  }

  const history = {
    get state() { return index >= 0 ? entries[index].state : null },
    get length() { return entries.length + childEntries },
    pushState(state) {
      entries.length = index + 1
      entries.push({ state, mirror: undefined })
      index = entries.length - 1
    },
    replaceState(state) {
      if (index < 0) {
        entries.push({ state, mirror: undefined })
        index = 0
      } else {
        entries[index] = { state, mirror: undefined }
      }
    },
    back() { queued += 1 },
    forward() { commitOneTraversal(1) },
  }

  const mirrorAt = position => ({
    getState() {
      if (wedged) throw new Error(WEDGED)
      return entries[position]?.mirror
    },
    get index() {
      if (wedged) throw new Error(WEDGED)
      return position
    },
  })

  const navigation = navigationApi ? {
    addEventListener(type, handler) {
      if (type === 'navigate') navigateHandlers.add(handler)
    },
    removeEventListener(type, handler) { navigateHandlers.delete(handler) },
    updateCurrentEntry({ state }) {
      if (wedged) throw new Error(WEDGED)
      entries[index].mirror = state
    },
    get currentEntry() {
      if (wedged) throw new Error(WEDGED)
      return mirrorAt(index)
    },
    entries() {
      if (wedged) throw new Error(WEDGED)
      return entries.map((_, position) => mirrorAt(position))
    },
  } : null

  function commitOneTraversal(direction = -1) {
    const target = index + direction
    if (target < 0 || target >= entries.length) return
    if (navigationApi) {
      // `navigate` fires while the cursor is still on the source entry;
      // intercept() commits the traversal and then runs the handler, so a
      // handler reads the destination from the classic store. An
      // un-intercepted traversal commits on its own.
      let committed = false
      const commit = () => {
        if (committed) return
        committed = true
        index = target
      }
      const event = {
        navigationType: 'traverse',
        canIntercept: true,
        destination: mirrorAt(target),
        intercept({ handler }) {
          commit()
          handler()
        },
      }
      for (const handler of [...navigateHandlers]) handler(event)
      commit()
    } else {
      index = target
      for (const handler of [...(windowHandlers.get('popstate') || [])]) {
        handler({ state: history.state })
      }
    }
  }

  return {
    win,
    history,
    navigation,
    /** Commit every queued traversal — the engine finally answering. */
    settle() {
      while (queued > 0) {
        queued -= 1
        commitOneTraversal()
      }
    },
    /** A real Back gesture: the engine traverses on its own. */
    userBack() { commitOneTraversal() },
    userForward() { commitOneTraversal(1) },
    // Child pushState grows joint history, not the top-level state or entries.
    // These tests do not traverse the child's own entries.
    pushIframeEntry() { childEntries += 1 },
    get pendingTraversals() { return queued },
    get currentKind() { return history.state?.kind ?? null },
    get currentState() { return history.state },
    get depth() { return index + childEntries },
  }
}

for (const [path, options] of [
  ['Navigation API', {}],
  ['popstate fallback', { navigationApi: false }],
]) {
  test(`${path} keeps chat Back and Forward owned across reloads`, async () => {
    const engine = sessionHistory(options)
    let mounted = await mountNavigation(engine, { tab: { kind: 'chat', id: 'a' } })
    assert.equal(mounted.result.current.recordChatNavigation('b'), true)
    assert.equal(engine.currentState.route.chatId, 'b')
    mounted.unmount()

    mounted = await mountNavigation(engine, { tab: { kind: 'chat', id: 'b' } })
    assert.equal(engine.currentState.kind, 'nav', 'reload keeps the B entry rather than replacing it with base')
    assert.equal(engine.currentState.index, 1)
    assert.equal(mounted.result.current.navigateBackward(), true)
    engine.settle()
    assert.equal(engine.currentState.route.chatId, 'a')
    mounted.unmount()

    mounted = await mountNavigation(engine, { tab: { kind: 'chat', id: 'a' } })
    assert.equal(engine.currentState.index, 0, 'Back reload keeps the base entry')
    assert.equal(mounted.result.current.navigateForward(), true)
    assert.equal(engine.currentState.route.chatId, 'b')
    assert.equal(mounted.result.current.navigateBackward(), true)
    engine.settle()
    assert.equal(engine.currentState.route.chatId, 'a', 'the round trip retains its Back edge')
    assert.equal(mounted.result.current.recordChatNavigation('c'), true)
    assert.equal(engine.currentState.route.chatId, 'c')
    assert.equal(mounted.result.current.navigateForward(), false, 'a new branch discards B')
    mounted.unmount()
  })
}

for (const [path, options] of [
  ['Navigation API', {}],
  ['popstate fallback', { navigationApi: false }],
]) {
  test(`${path} reload on a base entry showing an app still seeds chat behind it`, async () => {
    // Builder focus changes and tab closes restamp the base entry's route
    // without pushing, so the first entry can name an app. Resuming it as-is
    // would leave nothing behind it and Back would exit Möbius.
    const learn = sessionHistory(options)
    let mounted = await mountNavigation(learn, { tab: { kind: 'app', id: '119' } })
    const appRoute = learn.currentState.route
    mounted.unmount()

    const engine = sessionHistory(options)
    engine.history.replaceState({
      __mobiusNav: true, kind: 'base', index: 0, route: appRoute, entryId: 'e0',
    })
    mounted = await mountNavigation(engine, { tab: { kind: 'app', id: '119' } })
    assert.equal(engine.depth, 1, 'the chat seed sits behind the app entry')
    assert.equal(engine.currentState.route.view, appRoute.view)
    assert.equal(mounted.result.current.navigateBackward(), true, 'Back stays inside Möbius')
    engine.settle()
    assert.equal(engine.currentState.route.view, 'chat')
    mounted.unmount()
  })
}

test('Forward shortcut refuses drift in the shell current-entry tracking', async () => {
  const engine = sessionHistory({ navigationApi: false })
  const mounted = await mountNavigation(engine, { tab: { kind: 'chat', id: 'a' } })
  mounted.result.current.recordChatNavigation('b')
  engine.userBack()
  engine.history.pushState({ untracked: true })
  assert.equal(mounted.result.current.navigateForward(), false)
  assert.deepEqual(engine.currentState, { untracked: true })
  mounted.unmount()
})

async function mountNavigation(engine, {
  tab = { kind: 'chat', id: 'c1' }, workspace = null, frames = null, dispatchWorkspace = () => {}, dragActiveRef = { current: false },
} = {}) {
  globalThis.window = engine.win
  globalThis.location = engine.win.location
  globalThis.localStorage = memoryStorage()
  globalThis.sessionStorage = memoryStorage()
  globalThis.history = engine.history
  globalThis.requestAnimationFrame = frames?.request || (callback => {
    callback()
    return 1
  })
  globalThis.cancelAnimationFrame = frames?.cancel || (() => {})
  if (engine.navigation) globalThis.navigation = engine.navigation
  else delete globalThis.navigation

  const [{ default: useNavigation }, paneModel] = await Promise.all([
    import('../useNavigation.js'),
    import('../../components/Shell/paneModel.js'),
  ])

  const ws = workspace || { ...paneModel.seedFromFlatTabs([tab]), singleScreen: tab }
  const workspaceStateRef = { current: { ws, undo: null } }
  // The wedged engine reports every failed mirror write through the shared
  // client-error logger; keep that console noise out of the test output.
  const consoleError = console.error
  console.error = () => {}
  try {
    const mounted = renderHook(useNavigation, {
      workspace: ws,
      workspaceStateRef,
      dispatchWorkspace,
      visiblePaneIds: new Set(Object.keys(ws.panes)),
      blobValid: true,
      replaceImplicitBootTab: false,
      dragActiveRef,
    })
    return { ...mounted, workspace: ws, workspaceStateRef }
  } finally {
    console.error = consoleError
  }
}

// Advance one browser frame at a time: callbacks scheduled by that frame wait
// for the next, and cancelled callbacks never run.
function animationFrames() {
  let nextId = 0
  const queued = new Map()
  return {
    request(callback) {
      const id = ++nextId
      queued.set(id, callback)
      return id
    },
    cancel(id) { queued.delete(id) },
    advance() {
      for (const id of [...queued.keys()]) {
        const callback = queued.get(id)
        if (!callback) continue
        queued.delete(id)
        callback()
      }
    },
    get pending() { return queued.size },
  }
}

test('an app-origin drawer waits through one painted frame before history opens', async () => {
  const engine = sessionHistory()
  const frames = animationFrames()
  const { result } = await mountNavigation(engine, {
    tab: { kind: 'app', id: '119' },
    frames,
  })
  const historyKindBeforeOpen = engine.currentKind

  result.current.openDrawer()
  assert.equal(result.current.drawerOpen, false)
  assert.equal(result.current.drawerOpening, true, 'an app below stops competing from the opening tap')
  assert.equal(engine.currentKind, historyKindBeforeOpen, 'preparation does not mutate history')

  frames.advance()
  assert.equal(result.current.drawerOpen, false, 'the first callback precedes the painted boundary')
  assert.equal(engine.currentKind, historyKindBeforeOpen)

  frames.advance()
  assert.equal(result.current.drawerOpen, true)
  assert.equal(result.current.drawerOpening, false)
  assert.equal(engine.currentKind, 'drawer', 'the original history sentinel opens afterwards')
})

test('navTo supersedes an app-origin drawer between its queued frames', async () => {
  const engine = sessionHistory()
  const frames = animationFrames()
  const { result } = await mountNavigation(engine, {
    tab: { kind: 'app', id: '119' }, frames,
  })

  result.current.openDrawer()
  frames.advance()
  assert.equal(frames.pending, 1, 'the drawer commit is queued for the next frame')
  assert.equal(result.current.drawerOpen, false)

  result.current.navTo('chat', { chatId: 'c2' })
  assert.equal(result.current.drawerOpening, false, 'a cancelled opening never leaves the app held')
  const destination = engine.currentState
  const depth = engine.depth
  assert.equal(destination.kind, 'nav')
  assert.equal(destination.route.view, 'chat')
  assert.equal(destination.route.chatId, 'c2')

  frames.advance()
  assert.equal(result.current.drawerOpen, false, 'the old app cannot open a drawer over the chat')
  assert.deepEqual(engine.currentState, destination, 'navigation retains its entry instead of a drawer sentinel')
  assert.equal(engine.depth, depth, 'the cancelled commit cannot add a history step')
  assert.equal(frames.pending, 0)
})

for (const [path, options] of [
  ['Navigation API', {}],
  ['wedged Navigation mirror', { wedged: true }],
  ['popstate', { navigationApi: false }],
]) {
  for (const direction of ['Back', 'Forward']) {
    test(`${path} ${direction} supersedes an app-origin drawer between its queued frames`, async () => {
      const engine = sessionHistory(options)
      const frames = animationFrames()
      const { result } = await mountNavigation(engine, {
        tab: { kind: 'app', id: '119' }, frames,
      })
      const original = engine.currentState
      result.current.navTo('canvas', { appId: 120 })
      const next = engine.currentState
      assert.notDeepEqual(next.route, original.route)
      if (direction === 'Forward') engine.userBack()

      result.current.openDrawer()
      frames.advance()
      assert.equal(frames.pending, 1, 'the drawer commit is queued for the next frame')
      assert.equal(result.current.drawerOpen, false)

      if (direction === 'Back') engine.userBack()
      else engine.userForward()
      const destination = direction === 'Back' ? original : next
      const routeEntry = ({ hasShellForward, ...entry }) => entry
      assert.deepEqual(routeEntry(engine.currentState), routeEntry(destination), 'the browser traversed to the intended route')
      const depth = engine.depth

      frames.advance()
      assert.equal(result.current.drawerOpen, false, 'the restored route stays free of the cancelled drawer')
      assert.deepEqual(routeEntry(engine.currentState), routeEntry(destination), 'no drawer sentinel replaces the restored entry')
      assert.equal(engine.depth, depth, 'the cancelled commit cannot add a history step')
      assert.equal(frames.pending, 0)

      // A late drawer push would also truncate Forward history after Back.
      if (direction === 'Back') engine.userForward()
      else engine.userBack()
      assert.deepEqual(routeEntry(engine.currentState), routeEntry(direction === 'Back' ? next : original),
        'the cancelled drawer leaves the route history reversible')
    })
  }
}

test('an explicit close cancels an app-origin drawer before its delayed commit', async () => {
  const engine = sessionHistory()
  const queued = []
  const cancelled = new Set()
  const frames = {
    request(callback) {
      queued.push(callback)
      return queued.length
    },
    cancel(id) { cancelled.add(id) },
  }
  const { result } = await mountNavigation(engine, {
    tab: { kind: 'app', id: '119' },
    frames,
  })

  result.current.openDrawer()
  assert.equal(result.current.closeDrawer(), true)
  assert.deepEqual([...cancelled], [1])
  assert.equal(result.current.drawerOpen, false)
  assert.notEqual(engine.currentKind, 'drawer')
})

test('a redundant app-origin open cannot turn the next close into a no-op', async () => {
  const engine = sessionHistory()
  const queued = []
  const { result } = await mountNavigation(engine, {
    tab: { kind: 'app', id: '119' },
    frames: {
      request(callback) {
        queued.push(callback)
        return queued.length
      },
      cancel() {},
    },
  })
  const historyKindBeforeOpen = engine.currentKind

  result.current.openDrawer()
  queued.shift()()
  queued.shift()()
  assert.equal(result.current.drawerOpen, true)

  result.current.openDrawer()
  assert.equal(result.current.closeDrawer(), true)
  assert.equal(engine.pendingTraversals, 1)
  engine.settle()
  assert.equal(result.current.drawerOpen, false)
  assert.equal(engine.currentKind, historyKindBeforeOpen)
})

test('an app-origin reopen survives its in-flight close traversal', async () => {
  const engine = sessionHistory()
  const queued = []
  const frames = {
    request(callback) {
      queued.push(callback)
      return queued.length
    },
    cancel() {},
  }
  const { result } = await mountNavigation(engine, {
    tab: { kind: 'app', id: '119' }, frames,
  })

  result.current.openDrawer()
  queued.shift()()
  queued.shift()()
  assert.equal(result.current.drawerOpen, true)

  assert.equal(result.current.closeDrawer(), true)
  result.current.openDrawer()
  assert.equal(result.current.drawerOpen, false, 'the close remains visually acknowledged')
  assert.equal(engine.pendingTraversals, 1, 'reopening cannot issue a second close traversal')
  assert.equal(engine.currentKind, 'drawer', 'the original sentinel is still owned until close commits')
  assert.equal(queued.length, 0, 'the reopen is remembered without cancellable frame preparation')
  engine.settle()
  await new Promise(resolve => setTimeout(resolve, 0))

  queued.shift()()
  queued.shift()()
  assert.equal(result.current.drawerOpen, true)
  assert.equal(engine.currentKind, 'drawer')
  assert.equal(engine.pendingTraversals, 0)
  assert.equal(result.current.closeDrawer(), true)
  engine.settle()
  assert.equal(result.current.drawerOpen, false)
  assert.notEqual(engine.currentKind, 'drawer', 'one close consumes the sole reopened sentinel')
})

test('Back cancels an app-origin drawer before its delayed commit', async () => {
  const engine = sessionHistory()
  const queued = []
  const cancelled = new Set()
  const { result } = await mountNavigation(engine, {
    tab: { kind: 'app', id: '119' },
    frames: {
      request(callback) {
        queued.push(callback)
        return queued.length
      },
      cancel(id) { cancelled.add(id) },
    },
  })

  result.current.openDrawer()
  assert.equal(result.current.navigateBackward(), true)
  assert.deepEqual([...cancelled], [1])
  assert.equal(result.current.drawerOpen, false)
  assert.notEqual(engine.currentKind, 'drawer')
})

test('a drag started during app-origin preparation prevents the delayed open', async () => {
  const engine = sessionHistory()
  const queued = []
  const dragActiveRef = { current: false }
  const { result } = await mountNavigation(engine, {
    tab: { kind: 'app', id: '119' },
    frames: {
      request(callback) {
        queued.push(callback)
        return queued.length
      },
      cancel() {},
    },
    dragActiveRef,
  })

  result.current.openDrawer()
  queued.shift()()
  dragActiveRef.current = true
  queued.shift()()
  assert.equal(result.current.drawerOpen, false)
  assert.notEqual(engine.currentKind, 'drawer')
})

test('an explicit close dismisses before the engine answers, and stays closed when it does', async () => {
  const engine = sessionHistory({ wedged: true })
  const { result } = await mountNavigation(engine)
  const dismissals = []

  const entryId = result.current.openHistoryDismiss(() => dismissals.push('first'))
  assert.equal(engine.currentKind, 'dismissible', 'opening installs the back-stack sentinel')

  result.current.closeHistoryDismiss(entryId)

  // The engine has NOT answered yet: on the reported iOS build that answer can
  // arrive unreadable, or never arrive at all. The viewer must already be shut.
  assert.deepEqual(dismissals, ['first'], 'the close affordance dismisses immediately')
  assert.equal(engine.pendingTraversals, 1, 'and asks the engine to consume its sentinel')

  engine.settle()
  assert.deepEqual(dismissals, ['first'], 'the late traversal does not re-dismiss')
  assert.equal(engine.currentKind, 'base', 'the sentinel is consumed, not stranded')
})

test('closing stays available after a traversal the engine never delivers', async () => {
  const engine = sessionHistory({ wedged: true })
  const { result } = await mountNavigation(engine)
  const dismissals = []

  const first = result.current.openHistoryDismiss(() => dismissals.push('first'))
  result.current.closeHistoryDismiss(first)
  // The engine drops this traversal outright — never settled.

  const second = result.current.openHistoryDismiss(() => dismissals.push('second'))
  result.current.closeHistoryDismiss(second)

  assert.deepEqual(dismissals, ['first', 'second'],
    'a lost traversal must not leave the close affordance permanently dead')
})

test('late close bookkeeping cannot dismiss the next surface', async () => {
  const engine = sessionHistory({ wedged: true })
  const { result } = await mountNavigation(engine)
  const dismissals = []

  const first = result.current.openHistoryDismiss(() => dismissals.push('first'))
  result.current.closeHistoryDismiss(first)

  // Open another viewer before the first close's asynchronous traversal lands.
  // The engine will now physically traverse off this newer sentinel, but the
  // request is still correlated with `first` and must not close `second`.
  const second = result.current.openHistoryDismiss(() => dismissals.push('second'))
  engine.settle()

  assert.deepEqual(dismissals, ['first'])
  assert.equal(engine.currentKind, 'dismissible',
    'the still-open surface gets one live sentinel re-armed at the cursor')

  result.current.closeHistoryDismiss(second)
  engine.settle()
  assert.deepEqual(dismissals, ['first', 'second'])
  assert.equal(engine.currentKind, 'base', 'its own close consumes that sentinel once')
})

test('a back gesture dismisses the surface even when it lands on an untagged entry', async () => {
  // A top-level untagged entry beneath the sentinel must not prevent dismissal.
  const engine = sessionHistory({ navigationApi: false })
  const { result } = await mountNavigation(engine)
  const dismissals = []

  engine.history.pushState({ untracked: true })
  result.current.openHistoryDismiss(() => dismissals.push('gesture'))
  assert.equal(engine.currentKind, 'dismissible')

  engine.userBack()

  assert.deepEqual(dismissals, ['gesture'], 'Back closes the surface')
  assert.equal(engine.currentKind, null, 'and lands on the untagged entry beneath it')

  const next = result.current.openHistoryDismiss(() => dismissals.push('next'))
  assert.equal(engine.currentState.index, 1,
    'the next sentinel derives from the tagged cursor beneath the phantom')
  result.current.closeHistoryDismiss(next)
})

test('a back gesture on a healthy engine dismisses exactly once', async () => {
  const engine = sessionHistory()
  const { result } = await mountNavigation(engine)
  const dismissals = []

  result.current.openHistoryDismiss(() => dismissals.push('gesture'))
  engine.userBack()

  assert.deepEqual(dismissals, ['gesture'])
  assert.equal(engine.currentKind, 'base')
})

// A surface released while another sits above it (a phone project widened
// under its finder) cannot take its entry out of history. The Back that
// exposes that entry must step over it, not spend a Back on no change.
const settled = () => new Promise(resolve => setTimeout(resolve, 0))
for (const [path, options] of [
  ['Navigation API', {}],
  ['popstate fallback', { navigationApi: false }],
]) {
  test(`${path}: Back steps over an entry closed beneath another surface, and only that entry`, async () => {
    const engine = sessionHistory(options)
    const { result } = await mountNavigation(engine)
    const calls = []
    result.current.openHistoryDismiss(() => calls.push('beneath'))
    const released = result.current.openHistoryDismiss(() => calls.push('released'))
    result.current.openHistoryDismiss(() => calls.push('above'))
    const depth = engine.depth

    result.current.closeHistoryDismiss(released)
    assert.deepEqual(calls, ['released'])
    assert.equal(engine.pendingTraversals, 0, 'the surface above keeps its entry')
    assert.equal(engine.depth, depth)

    engine.userBack()
    assert.deepEqual(calls, ['released', 'above'], 'the first Back closes the surface above')
    await settled()
    engine.settle()
    assert.equal(engine.depth, depth - 2, 'and also steps over the released entry')
    assert.deepEqual(calls, ['released', 'above'], 'the entry beneath it is not consumed')

    engine.userBack()
    assert.deepEqual(calls, ['released', 'above', 'beneath'], 'the next Back reaches the surface beneath')
    assert.equal(engine.currentKind, 'base')
  })

  test(`${path}: closing the surface above also steps over an entry released beneath it`, async () => {
    const engine = sessionHistory(options)
    const { result } = await mountNavigation(engine)
    const calls = []
    const released = result.current.openHistoryDismiss(() => calls.push('released'))
    const above = result.current.openHistoryDismiss(() => calls.push('above'))
    result.current.closeHistoryDismiss(released)
    result.current.closeHistoryDismiss(above)
    engine.settle()
    await settled()
    engine.settle()
    assert.deepEqual(calls, ['released', 'above'])
    assert.equal(engine.currentKind, 'base', 'no Back is left that changes nothing')
  })

  test(`${path}: a surface opened before the step over keeps its own entry`, async () => {
    const engine = sessionHistory(options)
    const { result } = await mountNavigation(engine)
    const calls = []
    const released = result.current.openHistoryDismiss(() => calls.push('released'))
    result.current.openHistoryDismiss(() => calls.push('above'))
    result.current.closeHistoryDismiss(released)
    engine.userBack()
    result.current.openHistoryDismiss(() => calls.push('newer'))
    await settled()
    assert.equal(engine.pendingTraversals, 0, 'the newer surface is not consumed')
    assert.equal(engine.currentKind, 'dismissible')
    engine.userBack()
    assert.deepEqual(calls, ['released', 'above', 'newer'])
    await settled()
    engine.settle()
    assert.equal(engine.currentKind, 'base', 'the released entry is stepped over once exposed')
  })
}

for (const navigationApi of [true, false]) {
  test(`retained file navigation reconstructs Forward without changing transient dialogs (${navigationApi})`, async () => {
    const engine = sessionHistory({ navigationApi })
    const { result } = await mountNavigation(engine)
    const calls = []
    const id = result.current.openHistoryDismiss(() => calls.push('back'), () => calls.push('forward'))
    engine.userBack()
    engine.userForward()
    engine.userBack()
    assert.deepEqual(calls, ['back', 'forward', 'back'])
    result.current.unregisterHistoryDismiss(id)
    engine.userForward()
    assert.deepEqual(calls, ['back', 'forward', 'back'], 'unmounted owners cannot resurrect files')
  })
}

test('ordinary transient dialogs remain one-way on Forward', async () => {
  const engine = sessionHistory()
  const { result } = await mountNavigation(engine)
  let calls = 0
  result.current.openHistoryDismiss(() => calls++)
  engine.userBack()
  engine.userForward()
  engine.userBack()
  assert.equal(calls, 1)
})

test('explicit file close remains synchronous and can be reversed once', async () => {
  const engine = sessionHistory()
  const { result } = await mountNavigation(engine)
  const calls = []
  const id = result.current.openHistoryDismiss(() => calls.push('close'), () => calls.push('restore'))
  result.current.closeHistoryDismiss(id)
  assert.deepEqual(calls, ['close'])
  engine.settle()
  assert.deepEqual(calls, ['close'])
  engine.userForward()
  assert.deepEqual(calls, ['close', 'restore'])
})

for (const [path, options] of [
  ['Navigation API', {}],
  ['popstate fallback', { navigationApi: false }],
]) {
  for (const reset of ['document reset', 'shell reload']) {
    test(`${path} ${reset} reuses the current app entry and Back reaches its base`, async () => {
      const engine = sessionHistory(options)
      globalThis.document = { querySelector: () => ({ contentWindow: { postMessage() {} } }) }
      let mounted = await mountNavigation(engine, { tab: { kind: 'app', id: '119' } })
      const base = engine.currentState.entryId
      const depth = engine.depth
      assert.equal(mounted.result.current.appNavPush(119, { requestId: 'old' }), true)
      const detail = engine.currentState.entryId
      if (reset === 'shell reload') {
        const workspace = mounted.workspace
        mounted.unmount()
        mounted = await mountNavigation(engine, { workspace })
      } else {
        mounted.result.current.appNavReset(119)
      }
      assert.equal(mounted.result.current.appNavPush(119, { requestId: 'restored' }), true)
      assert.equal(engine.depth, depth + 1, 'restoration must not add a ghost level')
      assert.equal(engine.currentState.entryId, detail)
      assert.equal(engine.currentState.appNav.requestId, 'restored')
      engine.userBack()
      assert.equal(engine.currentState.entryId, base)
      mounted.unmount()
    })
  }
}

test("a reload never reuses another app's retired history slot", async () => {
  const engine = sessionHistory({ navigationApi: false })
  let mounted = await mountNavigation(engine, { tab: { kind: 'app', id: '119' } })
  mounted.result.current.appNavPush(119, { requestId: 'old' })
  const oldId = engine.currentState.entryId
  mounted.unmount()
  mounted = await mountNavigation(engine, { tab: { kind: 'app', id: '120' } })
  assert.equal(mounted.result.current.appNavPush(120, { requestId: 'new' }), true)
  assert.notEqual(engine.currentState.entryId, oldId)
  mounted.unmount()
})


for (const options of [{}, { navigationApi: false }]) {
  test('child pushState leaves the host retired slot reusable without growing top-level history', async () => {
    const engine = sessionHistory(options)
    const mounted = await mountNavigation(engine, { tab: { kind: 'app', id: '119' } })
    mounted.result.current.appNavPush(119, { requestId: 'old' })
    mounted.result.current.appNavReset(119)
    const length = engine.history.length
    const state = engine.history.state
    const entries = engine.navigation?.entries().length
    engine.pushIframeEntry()
    assert.equal(engine.history.length, length + 1)
    assert.equal(engine.history.state, state)
    assert.equal(engine.navigation?.entries().length, entries)
    assert.equal(mounted.result.current.appNavPush(119, { requestId: 'restored' }), true)
    assert.equal(engine.history.length, length + 1, 'only child history grew; the host reused its slot')
    mounted.unmount()
  })
}

for (const activated of [false, true]) {
  test(`background split ${activated ? 'user gesture focuses' : 'restoration waits for'} its app pane`, async () => {
    const paneModel = await import('../../components/Shell/paneModel.js')
    const engine = sessionHistory()
    let ws = paneModel.seedFromFlatTabs([{ kind: 'chat', id: 'c1' }])
    ws = paneModel.splitPaneWithTab(ws, { kind: 'app', id: '119' }, {
      paneId: 'p0', edge: 'right', focus: false,
    })
    ws = { ...ws, viewMode: 'panes' }
    const actions = []
    const mounted = await mountNavigation(engine, { workspace: ws, dispatchWorkspace: action => actions.push(action) })
    const depth = engine.depth
    const meta = { requestId: 'restored', userActivated: activated }
    assert.equal(mounted.result.current.appNavPush(119, meta), activated ? true : 'deferred')
    assert.equal(engine.depth, depth + Number(activated))
    assert.equal(ws.focusedPaneId, 'p0')
    assert.deepEqual(actions.filter(action => action.type === 'FOCUS'), activated ? [{ type: 'FOCUS', paneId: 'p1' }] : [])
    if (!activated) {
      mounted.workspaceStateRef.current.ws = paneModel.focusPane(ws, 'p1')
      assert.equal(mounted.result.current.appNavPush(119, meta), true)
      assert.equal(engine.depth, depth + 1, 'the deferred restoration can own history after focus')
    }
    mounted.unmount()
  })
}

for (const options of [{}, { navigationApi: false }]) {
  test('background one-level restore reuses the retired slot without changing focus', async () => {
    const paneModel = await import('../../components/Shell/paneModel.js')
    const engine = sessionHistory(options)
    let ws = paneModel.seedFromFlatTabs([{ kind: 'chat', id: 'c1' }])
    ws = paneModel.splitPaneWithTab(ws, { kind: 'app', id: '119' }, {
      paneId: 'p0', edge: 'right', focus: false,
    })
    ws = { ...ws, viewMode: 'panes' }
    const actions = []
    const mounted = await mountNavigation(engine, { workspace: ws, dispatchWorkspace: action => actions.push(action) })
    mounted.result.current.appNavPush(119, { requestId: 'old', userActivated: true })
    mounted.result.current.appNavReset(119)
    actions.length = 0
    const length = engine.history.length
    const slot = engine.currentState.entryId
    assert.equal(mounted.result.current.appNavPush(119, { requestId: 'restored', userActivated: false }), true)
    assert.equal(engine.history.length, length)
    assert.equal(engine.currentState.entryId, slot)
    assert.equal(mounted.workspaceStateRef.current.ws.focusedPaneId, 'p0')
    assert.deepEqual(actions.filter(action => action.type === 'FOCUS'), [])
    assert.equal(mounted.result.current.appNavPush(119, { requestId: 'inner', userActivated: false }), 'deferred')
    assert.equal(engine.history.length, length)
    mounted.unmount()
  })
}
