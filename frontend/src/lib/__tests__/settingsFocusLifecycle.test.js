import test from 'node:test'
import assert from 'node:assert/strict'
import { useRef, renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import { useSettingsFocus } from '../../components/SettingsView/useSettingsFocus.js'
import { settingsFocusRequest } from '../settingsSections.js'

// Animation frames the hook requests, run by hand with runFrames().
function stubAnimationFrames(t) {
  const frames = new Map()
  let nextFrame = 0
  const { requestAnimationFrame, cancelAnimationFrame } = globalThis
  globalThis.requestAnimationFrame = fn => { frames.set(++nextFrame, fn); return nextFrame }
  globalThis.cancelAnimationFrame = id => frames.delete(id)
  t.after(() => {
    if (requestAnimationFrame === undefined) delete globalThis.requestAnimationFrame; else globalThis.requestAnimationFrame = requestAnimationFrame
    if (cancelAnimationFrame === undefined) delete globalThis.cancelAnimationFrame; else globalThis.cancelAnimationFrame = cancelAnimationFrame
  })
  return {
    frames,
    runFrames() { for (const [id, fn] of frames) { frames.delete(id); fn() } },
  }
}

for (const page of ['account', 'provider']) {
  for (const section of ['github', 'ai-providers', 'models', 'updates']) {
    test(`Settings request for ${section} leaves the retained ${page} page before focusing`, t => {
      const { runFrames } = stubAnimationFrames(t)
      const focused = []
      const scrolled = []
      let mounted = false
      const node = {
        scrollIntoView() { assert.equal(mounted, true); scrolled.push(section) },
        focus() { assert.equal(mounted, true); focused.push(section) },
      }
      let detailPage = null
      const setDetailPage = next => { detailPage = next }
      const setAttentionSection = () => {}
      const view = renderHook(({ focusTarget }) => {
        const setupFocusRefs = useRef({})
        // React commits the updated page after the navigation effect's setters.
        mounted = !detailPage
        setupFocusRefs.current = mounted ? { github: node, 'ai-providers': node, updates: node } : {}
        useSettingsFocus({ focusTarget, providerReady: true, detailPage, setDetailPage,
          setupFocusRefs, setAttentionSection })
      }, { focusTarget: null })
      t.after(() => view.unmount())
      detailPage = page === 'account' ? 'account' : 'codex'
      view.rerender({ focusTarget: null })
      assert.equal(mounted, false)
      const focusTarget = { section, nonce: 1 }
      view.rerender({ focusTarget })
      assert.equal(detailPage, null)
      view.rerender({ focusTarget })
      runFrames()
      assert.deepEqual(focused, [section])
      assert.deepEqual(scrolled, [section])
      // A consumed request cannot reopen the overview when the owner opens detail.
      detailPage = page === 'account' ? 'account' : 'codex'
      view.rerender({ focusTarget })
      assert.equal(mounted, false)
    })
  }
}

for (const [section, page] of [['mobius-account', 'mobius-account'], ['mobius-models', 'mobius']]) {
  test(`Settings request for ${section} opens its page instead of focusing the overview`, t => {
    const { frames } = stubAnimationFrames(t)
    let detailPage = 'codex'
    const view = renderHook(({ focusTarget }) => {
      const setupFocusRefs = useRef({})
      useSettingsFocus({ focusTarget, providerReady: true, detailPage, setDetailPage: next => { detailPage = next },
        setupFocusRefs, setAttentionSection: () => {} })
    }, { focusTarget: null })
    t.after(() => view.unmount())
    view.rerender({ focusTarget: { section, nonce: 1 } })
    assert.equal(detailPage, page)
    assert.equal(frames.size, 0)
  })
}

test('a provider page request (the chat picker logo) opens that page whole, without waiting for providers', t => {
  const { frames } = stubAnimationFrames(t)
  let detailPage = null
  const view = renderHook(({ focusTarget }) => {
    const setupFocusRefs = useRef({})
    useSettingsFocus({ focusTarget, providerReady: false, modelsProvider: null, detailPage,
      setDetailPage: next => { detailPage = next }, setupFocusRefs, setAttentionSection: () => {} })
  }, { focusTarget: null })
  t.after(() => view.unmount())
  view.rerender({ focusTarget: settingsFocusRequest(null, { page: 'claude' }, 1) })
  assert.equal(detailPage, 'claude')
  assert.equal(frames.size, 0)
  // A later request for another provider moves to its page.
  view.rerender({ focusTarget: settingsFocusRequest(null, { page: 'codex' }, 2) })
  assert.equal(detailPage, 'codex')
})

test('a Settings request is a section, a page, or nothing', () => {
  assert.deepEqual(settingsFocusRequest('github', {}, 5), { section: 'github', page: null, nonce: 5 })
  assert.deepEqual(settingsFocusRequest(null, { page: 'mobius' }, 5), { section: null, page: 'mobius', nonce: 5 })
  assert.equal(settingsFocusRequest(null, {}, 5), null)
})

test('a models request opens the leading connected provider at its Chat models section, once', t => {
  const { runFrames } = stubAnimationFrames(t)
  const focused = []
  const attention = []
  const chatModels = { scrollIntoView() {}, focus() { focused.push('chat-models') } }
  let detailPage = null
  const pages = []
  const view = renderHook(({ focusTarget, providerReady, modelsProvider }) => {
    const setupFocusRefs = useRef({})
    setupFocusRefs.current = detailPage === 'claude' ? { 'chat-models': chatModels } : {}
    useSettingsFocus({ focusTarget, providerReady, modelsProvider, detailPage,
      setDetailPage: next => { pages.push(next); detailPage = next },
      setupFocusRefs, setAttentionSection: next => attention.push(next) })
  }, { focusTarget: null, providerReady: false, modelsProvider: null })
  t.after(() => view.unmount())
  const focusTarget = { section: 'models', nonce: 1 }
  // The provider list decides the page, so nothing moves before it is known.
  view.rerender({ focusTarget, providerReady: false, modelsProvider: null })
  assert.deepEqual(pages, [])
  view.rerender({ focusTarget, providerReady: true, modelsProvider: 'claude' })
  assert.deepEqual(pages, ['claude'])
  view.rerender({ focusTarget, providerReady: true, modelsProvider: 'claude' })
  runFrames()
  assert.deepEqual(focused, ['chat-models'])
  assert.equal(attention[0], 'chat-models')
  // Reordering providers later never moves the owner to another page.
  view.rerender({ focusTarget, providerReady: true, modelsProvider: 'codex' })
  assert.deepEqual(pages, ['claude'])
})

test('a models request still focuses Chat models when the leading provider changes before the focus frame', t => {
  const { runFrames } = stubAnimationFrames(t)
  const focused = []
  const chatModels = { scrollIntoView() {}, focus() { focused.push(detailPage) } }
  let detailPage = null
  const pages = []
  const view = renderHook(({ focusTarget, modelsProvider }) => {
    const setupFocusRefs = useRef({})
    setupFocusRefs.current = detailPage ? { 'chat-models': chatModels } : {}
    useSettingsFocus({ focusTarget, providerReady: true, modelsProvider, detailPage,
      setDetailPage: next => { pages.push(next); detailPage = next },
      setupFocusRefs, setAttentionSection: () => {} })
  }, { focusTarget: null, modelsProvider: 'claude' })
  const focusTarget = { section: 'models', nonce: 1 }
  view.rerender({ focusTarget, modelsProvider: 'claude' })
  assert.deepEqual(pages, ['claude'])
  // Cached settings are replaced by a fresh read that puts Codex first.
  view.rerender({ focusTarget, modelsProvider: 'codex' })
  runFrames()
  assert.deepEqual(pages, ['claude'])
  assert.deepEqual(focused, ['claude'])
  view.unmount()
})

test('a models request lands on AI providers when the provider list cannot be read', t => {
  const { runFrames } = stubAnimationFrames(t)
  const focused = []
  const aiProviders = { scrollIntoView() {}, focus() { focused.push('ai-providers') } }
  let detailPage = 'codex'
  const pages = []
  const view = renderHook(({ focusTarget, providersFailed }) => {
    const setupFocusRefs = useRef({})
    setupFocusRefs.current = detailPage ? {} : { 'ai-providers': aiProviders }
    useSettingsFocus({ focusTarget, providerReady: false, providersFailed, modelsProvider: 'claude', detailPage,
      setDetailPage: next => { pages.push(next); detailPage = next },
      setupFocusRefs, setAttentionSection: () => {} })
  }, { focusTarget: null, providersFailed: false })
  const focusTarget = { section: 'models', nonce: 1 }
  // Still loading: wait for the list.
  view.rerender({ focusTarget, providersFailed: false })
  assert.deepEqual(pages, [])
  // The first read fails with nothing cached.
  view.rerender({ focusTarget, providersFailed: true })
  assert.deepEqual(pages, [null])
  view.rerender({ focusTarget, providersFailed: true })
  runFrames()
  assert.deepEqual(focused, ['ai-providers'])
  view.unmount()
})

for (const section of ['github', 'google']) {
  test(`every ${section} request reopens its panel, even while the last highlight still shows`, t => {
    const { runFrames } = stubAnimationFrames(t)
    const node = { scrollIntoView() {}, focus() {} }
    let attention = ''
    let panelOpen = false
    const arrivals = []
    const view = renderHook(({ focusTarget }) => {
      const setupFocusRefs = useRef({})
      setupFocusRefs.current = { [section]: node }
      useSettingsFocus({ focusTarget, providerReady: true, detailPage: null, setDetailPage: () => {},
        setupFocusRefs,
        setAttentionSection: next => { attention = typeof next === 'function' ? next(attention) : next },
        onArrive: arrived => { arrivals.push(arrived); panelOpen = true } })
    }, { focusTarget: null })
    const first = settingsFocusRequest(section, {}, 1)
    view.rerender({ focusTarget: first })
    runFrames()
    assert.equal(panelOpen, true)
    assert.equal(attention, section)
    // Re-rendering the same request does not open the panel again.
    panelOpen = false
    view.rerender({ focusTarget: first })
    runFrames()
    assert.equal(panelOpen, false)
    // The owner collapsed it; a fresh request arrives before the highlight clears.
    const second = settingsFocusRequest(section, {}, 2)
    view.rerender({ focusTarget: second })
    runFrames()
    assert.equal(attention, section)
    assert.equal(panelOpen, true)
    assert.deepEqual(arrivals, [section, section])
    view.unmount()
  })
}

test('the arrival highlight ends even when Settings re-renders with new callbacks', t => {
  const { runFrames } = stubAnimationFrames(t)
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const node = { scrollIntoView() {}, focus() {} }
  let highlighted = ''
  const view = renderHook(({ focusTarget }) => {
    const setupFocusRefs = useRef({ github: node })
    useSettingsFocus({ focusTarget, providerReady: true, detailPage: null, setDetailPage() {},
      setupFocusRefs, setAttentionSection: next => { highlighted = next }, onArrive: () => {} })
  }, { focusTarget: null })
  t.after(() => view.unmount())
  const focusTarget = { section: 'github', nonce: 1 }
  view.rerender({ focusTarget })
  runFrames()
  assert.equal(highlighted, 'github')
  view.rerender({ focusTarget })
  t.mock.timers.tick(1800)
  assert.equal(highlighted, '')
})
