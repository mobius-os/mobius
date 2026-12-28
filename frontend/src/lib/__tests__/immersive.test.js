import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  createImmersiveLifecycle,
  immersiveLifecycleValue,
  immersiveModeForFrame,
  immersiveReducer,
  immersiveRequestFor,
  isImmersiveActive,
} from '../immersive.js'

test('a request is held for the app that made it, by its own id only', () => {
  const requests = immersiveReducer({}, { type: 'request', appId: 7, value: true })
  assert.deepEqual(immersiveRequestFor(requests, 7), { appId: 7, mode: 'full' })
  // Shell passes numeric ids from /api/apps; some paths stringify.
  assert.deepEqual(immersiveRequestFor(requests, '7'), { appId: '7', mode: 'full' })
  assert.equal(immersiveRequestFor(requests, 3), null)
  assert.equal(immersiveRequestFor(requests, null), null)
})

test('each app keeps its own mode when another one asks', () => {
  let requests = immersiveReducer({}, { type: 'request', appId: 7, value: true, mode: 'menu' })
  requests = immersiveReducer(requests, { type: 'request', appId: 3, value: true, mode: 'bar' })
  assert.equal(immersiveRequestFor(requests, 7).mode, 'menu')
  assert.equal(immersiveRequestFor(requests, 3).mode, 'bar')
  // A repeated request is not a state change.
  assert.equal(immersiveReducer(requests, { type: 'request', appId: '3', value: true, mode: 'bar' }), requests)
})

test('releasing or exiting ends only that app\'s request', () => {
  const requests = { 7: 'full', 3: 'menu' }
  assert.deepEqual(immersiveReducer(requests, { type: 'request', appId: '7', value: false }), { 3: 'menu' })
  assert.deepEqual(immersiveReducer(requests, { type: 'exit', appId: 7 }), { 3: 'menu' })
  // A hidden cached iframe being evicted must not strip anything else.
  assert.equal(immersiveReducer(requests, { type: 'request', appId: 9, value: false }), requests)
  assert.equal(immersiveReducer(requests, { type: 'bogus' }), requests)
})

test('immersive applies only on the canvas view with the holder active', () => {
  const request = { appId: 7, mode: 'full' }
  assert.equal(isImmersiveActive(request, 'canvas', 7), true)
  // Same request, but the user is looking elsewhere — chrome stays.
  assert.equal(isImmersiveActive(request, 'chat', null), false)
  assert.equal(isImmersiveActive(request, 'settings', null), false)
  // Another app is active — the holder's request is dormant, not applied.
  assert.equal(isImmersiveActive(request, 'canvas', 3), false)
})

test('an app sharing the screen with side-by-side panes keeps its pane', () => {
  const request = { appId: 7, mode: 'full' }
  // Held, not applied: taking the whole window would cover the owner's other
  // panes and resize the app, which can make a width-driven app loop.
  assert.equal(isImmersiveActive(request, 'canvas', 7, { sharesScreen: true }), false)
  // The same held request applies as soon as the pane has the screen.
  assert.equal(isImmersiveActive(request, 'canvas', 7, { sharesScreen: false }), true)
})

test('a compact menu lease covers its own single app up through 768px', () => {
  const request = immersiveRequestFor(
    immersiveReducer({}, { type: 'request', appId: 7, value: true, mode: 'menu' }), 7,
  )
  assert.deepEqual(request, { appId: 7, mode: 'menu' })
  assert.equal(isImmersiveActive(request, 'canvas', 7), false)
  for (const width of [390, 680, 768]) {
    assert.equal(isImmersiveActive(request, 'canvas', 7, { compactMenuViewportWidth: width }), true)
  }
  assert.equal(isImmersiveActive(request, 'canvas', 7, { compactMenuViewportWidth: 769 }), false)
  assert.equal(isImmersiveActive(request, 'canvas', 3, { compactMenuViewportWidth: 768 }), false)
  assert.equal(isImmersiveActive(request, 'canvas', 7, {
    compactMenuViewportWidth: 768, sharesScreen: true,
  }), false)
})

test('immersive application tolerates numeric/string id mismatch', () => {
  assert.equal(isImmersiveActive({ appId: '7', mode: 'full' }, 'canvas', 7), true)
})

test('no holder means no immersive regardless of view', () => {
  assert.equal(isImmersiveActive(null, 'canvas', 7), false)
})

test('leaving an app releases immersive intent', () => {
  assert.equal(immersiveLifecycleValue(
    { appId: 7, liveVersion: 'a', active: true },
    { appId: 7, liveVersion: 'a', active: false },
    true,
  ), false)
})

test('returning to a cached app never resurrects its old immersive request', () => {
  assert.equal(immersiveLifecycleValue(
    { appId: 7, liveVersion: 'a', active: false },
    { appId: 7, liveVersion: 'a', active: true },
    true,
  ), null)
})

test('a request made on this return, before the pane activated, is honoured', () => {
  // The shell shows the frame before it marks the pane active; an app that
  // asks as soon as it reappears must not lose that fresh request.
  const previous = { appId: 7, liveVersion: 'a', active: false }
  const current = { appId: 7, liveVersion: 'a', active: true }
  assert.equal(immersiveLifecycleValue(previous, current, true, true), true)
  assert.equal(immersiveLifecycleValue(previous, current, false, true), null)
  // Leaving still releases even if a request was recorded.
  assert.equal(immersiveLifecycleValue(current, previous, true, true), false)
  // A different canvas or a first mount is never a return.
  assert.equal(immersiveLifecycleValue(null, current, true, true), null)
  assert.equal(immersiveLifecycleValue({ ...previous, appId: 3 }, current, true, true), null)
})

test('a live frame promotion replays only the promoted frame intent', () => {
  const previous = { appId: 7, liveVersion: 'a', active: true }
  const current = { appId: 7, liveVersion: 'b', active: true }
  assert.equal(immersiveLifecycleValue(previous, current, true), true)
  assert.equal(immersiveLifecycleValue(previous, current, false), false)
})

test('initial mount is driven by the frame message, not a stale replay', () => {
  assert.equal(immersiveLifecycleValue(
    null,
    { appId: 7, liveVersion: 'a', active: true },
    true,
  ), null)
})

// createImmersiveLifecycle is what AppCanvas calls from its message handler
// (frameRequested), its lifecycle effect (transition) and its frame-visibility
// effect (frameHidden). These sequences mirror those calls.
const at = (liveVersion, active) => ({ appId: 7, liveVersion, active })
const post = (lifecycle, { version = 'a', liveVersion = 'a', active, frameVisible }) =>
  lifecycle.frameRequested({ version, liveVersion, active, frameVisible })

test('only the live frame of the active canvas is forwarded in real time', () => {
  const lifecycle = createImmersiveLifecycle()
  assert.equal(post(lifecycle, { active: true, frameVisible: true }), true)
  assert.equal(post(lifecycle, { version: 'b', active: true, frameVisible: true }), false)
  assert.equal(post(lifecycle, { active: false, frameVisible: true }), false)
  assert.equal(post(lifecycle, { active: false, frameVisible: false }), false)
})

test('a request made while returning is honoured once, on activation', () => {
  const lifecycle = createImmersiveLifecycle()
  assert.equal(lifecycle.transition(at('a', true), undefined), null)
  assert.equal(lifecycle.transition(at('a', false), undefined), false)
  // Shown again, not yet active: the app asks as it reappears.
  post(lifecycle, { active: false, frameVisible: true })
  assert.equal(lifecycle.transition(at('a', true), true), true)
  // The next visit makes no fresh request, so nothing is resurrected.
  assert.equal(lifecycle.transition(at('a', false), true), false)
  assert.equal(lifecycle.transition(at('a', true), true), null)
})

test('a request posted during the chat handoff never replays on a later return', () => {
  // Shell keeps the leaving frame painted (frameVisible) after the pane went
  // inactive. A post in that window must die with that showing.
  const lifecycle = createImmersiveLifecycle()
  lifecycle.transition(at('a', true), undefined)
  assert.equal(lifecycle.transition(at('a', false), true), false)
  post(lifecycle, { active: false, frameVisible: true })
  lifecycle.frameHidden()
  assert.equal(lifecycle.transition(at('a', true), true), null)
})

test('an unfocused split pane request is honoured on focus unless withdrawn', () => {
  const lifecycle = createImmersiveLifecycle()
  assert.equal(lifecycle.transition(at('a', false), undefined), false)
  post(lifecycle, { active: false, frameVisible: true })
  assert.equal(lifecycle.transition(at('a', true), true), true)

  // Focus moves away and back; the app asks, then withdraws, while unfocused.
  lifecycle.transition(at('a', false), true)
  post(lifecycle, { active: false, frameVisible: true })
  post(lifecycle, { active: false, frameVisible: true })
  assert.equal(lifecycle.transition(at('a', true), false), null)
})

test('a hidden incoming frame post is not taken as a return request', () => {
  const lifecycle = createImmersiveLifecycle()
  lifecycle.transition(at('a', false), undefined)
  post(lifecycle, { version: 'b', liveVersion: 'a', active: false, frameVisible: true })
  assert.equal(lifecycle.transition(at('b', true), true), null)
})

test('a request from a frame that was since replaced is discarded', () => {
  const lifecycle = createImmersiveLifecycle()
  lifecycle.transition(at('a', false), undefined)
  post(lifecycle, { active: false, frameVisible: true })
  // Promotion while still inactive is itself a transition and consumes it.
  assert.equal(lifecycle.transition(at('b', false), undefined), false)
  assert.equal(lifecycle.transition(at('b', true), true), null)
})

test('a compact menu stays with its app across visits', () => {
  // Releasing it on every leave made the app reappear under the Möbius bar and
  // jump as it asked again.
  const lifecycle = createImmersiveLifecycle()
  assert.equal(lifecycle.transition(at('a', true), undefined, undefined), null)
  assert.equal(lifecycle.transition(at('a', false), true, 'menu'), true)
  assert.equal(lifecycle.transition(at('a', true), true, 'menu'), true)
  // An app that takes the screen still gives it back.
  assert.equal(lifecycle.transition(at('a', false), true, 'full'), false)
})

test('a compact menu is declared while hidden, and ends when withdrawn or rebuilt', () => {
  const lifecycle = createImmersiveLifecycle()
  const hidden = { version: 'a', liveVersion: 'a', active: false, frameVisible: false }
  assert.equal(lifecycle.frameRequested({ ...hidden, value: true, mode: 'menu' }), true)
  assert.equal(lifecycle.frameRequested({ ...hidden, value: true, mode: 'full' }), false)
  assert.equal(lifecycle.frameRequested({ ...hidden, value: false, mode: 'bar' }), true)
  // A rebuilt document has not asked for anything yet.
  assert.equal(lifecycle.transition(at('b', false), undefined, undefined), false)
})

test('a hidden compact-menu app already hears the verdict it gets when shown', () => {
  const requests = { 7: 'menu', 3: 'full' }
  const phone = { compactMenuViewportWidth: 390 }
  const mode = (appId, options) => immersiveModeForFrame(requests, appId, { conditions: phone, ...options })
  assert.equal(mode(7, { visible: false }), 'menu')
  assert.equal(mode(7, { visible: false, conditions: { compactMenuViewportWidth: 0 } }), null)
  assert.equal(mode(7, { visible: false, conditions: { ...phone, sharesScreen: true } }), null)
  // Visible but not applied: an unfocused pane keeps the Möbius bar.
  assert.equal(mode(7, { visible: true }), null)
  // Taking the screen is never promised in advance.
  assert.equal(mode(3, { visible: false }), null)
  assert.equal(mode(3, { visible: true, applied: true }), 'full')
})
