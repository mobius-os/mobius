/* The × that ends a foot row (Goal Clear, Stop waiting, a queued message): a tap turns it into a
   compact ✓ (Confirm) in the same place, a tap on that acts, and left alone it
   goes back to × after the window. It never grows into a wide "Tap again"
   label; only a running Stop says "Stopping…". These tests hold what the
   button shows; the window and arming rules are useTwoTapConfirm's tests. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { click, fire, h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { RowDismissButton } = await vite.ssrLoadModule('/src/components/ChatView/RowDismissButton.jsx')
const { default: QueuedMessages } = await vite.ssrLoadModule('/src/components/ChatView/QueuedMessages.jsx')
const { WaitCard } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
afterEach(unmountAll)

const status = view => view.container.querySelector('[role="status"]')
const glyph = el => el.querySelector('path')?.getAttribute('d') || ''
const props = extra => ({
  label: 'Clear goal: Ship it', confirmLabel: 'Confirm clear goal: Ship it', resetKey: 'goal-1', ...extra,
})

test('× turns into a compact Confirm in the same footprint, and back to × once it acts', () => {
  const view = mount(h(RowDismissButton, props({ onConfirm() {} })))
  const button = view.container.querySelector('button')
  const resting = glyph(button)
  assert.equal(button.getAttribute('aria-label'), 'Clear goal: Ship it')
  assert.equal(button.className, 'chat__row-dismiss')

  click(button)
  assert.equal(button.getAttribute('aria-label'), 'Confirm clear goal: Ship it')
  assert.equal(button.className, 'chat__row-dismiss chat__row-dismiss--armed')
  assert.equal(button.hasAttribute('data-armed'), true)
  assert.notEqual(glyph(button), resting, 'armed shows the ✓, not the ×')
  assert.equal(button.textContent, '', 'a glyph in the same footprint, no wide label')
  assert.doesNotMatch(view.container.textContent, /Tap again/)

  click(button)
  assert.equal(button.getAttribute('aria-label'), 'Clear goal: Ship it', 'acting returns it to ×')
  assert.equal(glyph(button), resting)
})

test('a running Stop says Stopping… and cannot be armed', () => {
  const view = mount(h(RowDismissButton, props({
    label: 'Stop waiting: Deploy', confirmLabel: 'Confirm stop waiting: Deploy', pendingText: 'Stopping…', busy: true, onConfirm() {},
  })))
  const button = view.container.querySelector('button')
  assert.equal(button.textContent, 'Stopping…')
  assert.equal(button.hasAttribute('disabled'), true)
  assert.equal(button.getAttribute('aria-busy'), 'true')
})

test('a wait that fires while armed disarms, so one tap never withdraws its follow-up', () => {
  let cancelled = 0
  const card = wait => h(WaitCard, {
    wait, expanded: false, onToggle() {}, onCancel: () => { cancelled += 1 },
  })
  const armedWait = { id: 'deploy', kind: 'timer', status: 'armed', description: 'Deploy ready' }
  const view = mount(card(armedWait))
  const button = () => view.container.querySelector('.chat__row-dismiss')
  click(button())
  assert.equal(button().hasAttribute('data-armed'), true)
  assert.equal(button().getAttribute('aria-label'), 'Confirm stop waiting: Deploy ready')

  view.rerender(card({ ...armedWait, status: 'met', delivery_pending: true, can_withdraw: true }))
  assert.equal(button().hasAttribute('data-armed'), false, 'the follow-up is a new target')
  assert.match(button().getAttribute('aria-label'), /^Stop follow-up: /)
  click(button())
  assert.equal(cancelled, 0, 'one tap on the follow-up only arms it')
  assert.match(button().getAttribute('aria-label'), /^Confirm stop follow-up: /)
  click(button())
  assert.equal(cancelled, 1)
})

test('a queued message goes only on the second tap, and only the one tapped twice', () => {
  const cancelled = []
  const view = mount(h(QueuedMessages, {
    items: [{ cid: 'q1', content: 'Check the dark theme' }, { cid: 'q2', content: 'Update the changelog' }],
    onCancel: cid => cancelled.push(cid),
  }))
  click(view.container.querySelector('.queued__hdr'))
  const [first, second] = view.container.querySelectorAll('.queued__cancel')
  click(first)
  assert.deepEqual(cancelled, [], 'one tap only arms it')
  assert.equal(first.getAttribute('aria-label'), 'Confirm cancel queued message')
  click(second)
  assert.deepEqual(cancelled, [], 'a tap on another row is that row\'s first')
  click(second)
  assert.deepEqual(cancelled, ['q2'])
})

test('a queued message rejected while armed disarms, so the second tap never discards it', () => {
  const cancelled = []
  const tray = extra => h(QueuedMessages, {
    items: [{ cid: 'q1', content: 'Check the dark theme', ...extra }], onCancel: cid => cancelled.push(cid),
  })
  const view = mount(tray())
  const button = () => view.container.querySelector('.queued__cancel')
  click(button())
  view.rerender(tray({ recoveryAvailable: true }))
  click(button())
  assert.deepEqual(cancelled, [])
  assert.equal(button().getAttribute('aria-label'), 'Confirm discard local copy')
})

test('a held Enter confirms nothing: a repeated Enter keydown cancels its click', () => {
  const view = mount(h(RowDismissButton, props({ onConfirm() {} })))
  const button = view.container.querySelector('button')
  const prevented = (key, repeat) => {
    let called = false
    fire(button, 'onKeyDown', { key, repeat, preventDefault() { called = true } })
    return called
  }
  assert.equal(prevented('Enter', true), true)
  assert.equal(prevented('Enter', false), false)
  assert.equal(prevented('Tab', true), false, 'a held Tab still moves past the ×')
})

test('keyboard focus keeps Confirm armed, and leaving the button disarms it', () => {
  const view = mount(h(RowDismissButton, props({ onConfirm() {} })))
  const button = view.container.querySelector('button')
  fire(button, 'onFocus', { currentTarget: { matches: () => true } })
  click(button)
  assert.equal(button.hasAttribute('data-armed'), true)
  fire(button, 'onBlur')
  assert.equal(button.hasAttribute('data-armed'), false)
})

test('arming is announced politely, since a focused button may not re-read its label', () => {
  const view = mount(h(RowDismissButton, props({ onConfirm() {} })))
  const button = view.container.querySelector('button')
  assert.equal(status(view).getAttribute('aria-live'), 'polite')
  assert.equal(status(view).textContent, '', 'silent at rest')
  click(button)
  assert.equal(status(view).textContent, 'Press again to confirm.')
  assert.equal(button.textContent, '', 'the announcement sits beside the ✓, not in it')
  click(button)
  assert.equal(status(view).textContent, '')
})
