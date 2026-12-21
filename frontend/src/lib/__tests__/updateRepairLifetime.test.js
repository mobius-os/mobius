/** An update repair lasts only as long as the problem it was started for. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { button, click, findNode, renderHook } from './confirmationHarness.mjs'

const { PlatformUpdatesView } = await import('../../components/SettingsView/PlatformUpdates.jsx')

const tick = () => new Promise(resolve => setImmediate(resolve))
const until = async ready => {
  const deadline = Date.now() + 5000
  while (!ready() && Date.now() < deadline) await tick()
  assert.ok(ready(), 'the expected step never happened')
}

// Chat creation is held open until the test answers it. Like a real request, it
// rejects when its signal aborts.
function mountFailedUpdate(t) {
  const saved = new Map()
  const stubs = {
    window: Object.assign(new EventTarget(), { location: { pathname: '/shell/', assign() {} } }),
    sessionStorage: {
      getItem: key => saved.get(key) ?? null,
      setItem: (key, value) => saved.set(key, String(value)),
      removeItem: key => saved.delete(key),
    },
    fetch: (url, { method = 'GET', signal } = {}) => new Promise((resolve, reject) => {
      const request = { url: String(url), method, signal, answer: body => resolve(Response.json(body)) }
      requests.push(request)
      const abort = () => reject(new DOMException('aborted', 'AbortError'))
      if (signal?.aborted) abort()
      else signal?.addEventListener('abort', abort)
    }),
  }
  const requests = []
  const previous = Object.keys(stubs).map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  for (const [name, value] of Object.entries(stubs)) {
    Object.defineProperty(globalThis, name, { configurable: true, writable: true, value })
  }
  const opened = []
  const update = {
    platform: { state: 'up_to_date', contained_upstream_sha: 'c'.repeat(40) },
    rebuild: null, version: null, phase: 'idle', busy: false, error: '', errorCode: '',
    clearError() { update.error = ''; view.rerender() },
    restart() {},
  }
  const view = renderHook(() => PlatformUpdatesView({ update, onOpenChat: id => opened.push(id) }))
  const fail = () => { update.error = 'The update could not be applied.'; view.rerender() }
  const picker = () => findNode(view.result.current, node => typeof node.props?.onChoice === 'function')
  t.after(() => {
    view.unmount()
    for (const [name, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  })
  fail()
  return { view, requests, opened, fail, picker }
}

const AGENT = { provider: 'claude', model: 'test-model' }

async function askWithHeldCreate({ view, requests, picker }) {
  const asking = click(view, 'Ask Möbius')
  picker().props.onChoice(AGENT)
  await until(() => requests.length === 1)
  return { asking } // wrapped: returning the bare promise would wait for it
}

test('an unanswered repair opens its chat once creation and the prompt are accepted', async t => {
  const mounted = mountFailedUpdate(t)
  const { asking } = await askWithHeldCreate(mounted)
  mounted.requests[0].answer({ id: 'repair-chat' })
  await until(() => mounted.requests.length === 2)
  mounted.requests[1].answer({ ok: true })
  await asking
  assert.deepEqual(mounted.opened, ['repair-chat'])
})

test('arming Restart clears the error and cancels the repair started for it', async t => {
  const mounted = mountFailedUpdate(t)
  const { view, requests, opened } = mounted
  const { asking } = await askWithHeldCreate(mounted)
  assert.equal(button(view, 'Opening chat…').disabled, true)

  click(view, 'Restart')
  assert.ok(button(view, 'Confirm restart'), 'the first press only arms the restart')
  assert.equal(requests[0].signal.aborted, true)
  requests[0].answer({ id: 'stale-chat' })
  await asking
  await tick()
  assert.equal(requests.length, 1, 'no repair prompt is sent for a cleared error')
  assert.deepEqual(opened, [])
})

test('a later failure can start its own repair after one was cancelled', async t => {
  const mounted = mountFailedUpdate(t)
  const { view, requests, opened, fail } = mounted
  const { asking: cancelled } = await askWithHeldCreate(mounted)
  click(view, 'Restart')
  await cancelled
  fail()
  const asking = click(view, 'Ask Möbius')
  await until(() => requests.length === 2)
  requests[1].answer({ id: 'next-chat' })
  await until(() => requests.length === 3)
  requests[2].answer({ ok: true })
  await asking
  assert.deepEqual(opened, ['next-chat'])
})

test('the agent picker closes with the error it was opened for and starts nothing', async t => {
  const { view, requests, picker } = mountFailedUpdate(t)
  const asking = click(view, 'Ask Möbius')
  const open = picker()
  click(view, 'Restart')
  assert.ok(!picker(), 'no picker stays open for a cleared error')
  open.props.onChoice(AGENT)
  await asking
  await tick()
  assert.equal(requests.length, 0)
})
