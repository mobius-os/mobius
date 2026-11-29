/* The × that ends a foot row (Goal Clear, Stop waiting): a tap turns it into a
   compact ✓ (Confirm) in the same place, a tap on that acts, and left alone it
   goes back to × after the window. It never grows into a wide "Tap again"
   label; only a running Stop says "Stopping…". */
import { after, afterEach, mock, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { RowDismissButton } = await vite.ssrLoadModule('/src/components/ChatView/TwoTapButton.jsx')
const { WaitCard } = await vite.ssrLoadModule('/src/components/ChatView/WaitingChip.jsx')
const { TWO_TAP_WINDOW_MS } = await vite.ssrLoadModule('/src/components/ChatView/hooks/useTwoTapConfirm.js')
afterEach(() => { unmountAll(); mock.timers.reset() })

// Run one of the element's React focus handlers, as the browser would. The
// stand-in DOM has no :focus-visible, so `keyboard` says how focus arrived.
const fire = (element, handler, { keyboard = true } = {}) => {
  const propsKey = Object.keys(element).find(key => key.startsWith('__reactProps$'))
  const target = { matches: selector => selector === ':focus-visible' && keyboard }
  act(() => { element[propsKey][handler]({ currentTarget: target, target }) })
}
const status = view => view.container.querySelector('[role="status"]')
const glyph = el => el.querySelector('path')?.getAttribute('d') || ''
const props = extra => ({
  label: 'Clear goal: Ship it', confirmLabel: 'Confirm clear goal: Ship it', resetKey: 'goal-1', ...extra,
})

test('× turns into a compact Confirm, and a tap on Confirm acts once', () => {
  let acted = 0
  const view = mount(h(RowDismissButton, props({ onConfirm: () => { acted += 1 } })))
  const button = view.container.querySelector('button')
  const resting = glyph(button)
  assert.equal(button.getAttribute('aria-label'), 'Clear goal: Ship it')
  assert.equal(button.className, 'chat__row-dismiss')

  click(button)
  assert.equal(acted, 0, 'the first tap only arms')
  assert.equal(button.getAttribute('aria-label'), 'Confirm clear goal: Ship it')
  assert.equal(button.className, 'chat__row-dismiss chat__row-dismiss--armed')
  assert.equal(button.hasAttribute('data-armed'), true)
  assert.notEqual(glyph(button), resting, 'armed shows the ✓, not the ×')
  assert.equal(button.textContent, '', 'a glyph in the same footprint, no wide label')
  assert.doesNotMatch(view.container.textContent, /Tap again/)

  click(button)
  assert.equal(acted, 1)
  assert.equal(button.getAttribute('aria-label'), 'Clear goal: Ship it', 'acting returns it to ×')
  assert.equal(glyph(button), resting)
})

test('Confirm left alone goes back to × after the window and does not act', () => {
  mock.timers.enable({ apis: ['setTimeout'] })
  let acted = 0
  const view = mount(h(RowDismissButton, props({ onConfirm: () => { acted += 1 } })))
  const button = view.container.querySelector('button')
  const resting = glyph(button)
  click(button)
  act(() => mock.timers.tick(TWO_TAP_WINDOW_MS - 1))
  assert.equal(button.hasAttribute('data-armed'), true, 'still Confirm just before the window ends')
  act(() => mock.timers.tick(1))
  assert.equal(button.hasAttribute('data-armed'), false)
  assert.equal(glyph(button), resting)
  click(button)
  assert.equal(acted, 0, 'the next tap only arms again')
  assert.equal(TWO_TAP_WINDOW_MS, 3000)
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

test('a Goal that changes while armed disarms in the same render', () => {
  let acted = 0
  const view = mount(h(RowDismissButton, props({ onConfirm: () => { acted += 1 } })))
  const button = view.container.querySelector('button')
  click(button)
  view.rerender(h(RowDismissButton, props({
    label: 'Clear goal: Next', confirmLabel: 'Confirm clear goal: Next', resetKey: 'goal-2', onConfirm: () => { acted += 1 },
  })))
  assert.equal(button.hasAttribute('data-armed'), false)
  click(button)
  assert.equal(acted, 0)
})

test('a control disabled while armed comes back at rest', () => {
  let acted = 0
  const view = mount(h(RowDismissButton, props({ onConfirm: () => { acted += 1 } })))
  const button = view.container.querySelector('button')
  click(button)
  view.rerender(h(RowDismissButton, props({ disabled: true, onConfirm: () => { acted += 1 } })))
  view.rerender(h(RowDismissButton, props({ onConfirm: () => { acted += 1 } })))
  assert.equal(button.hasAttribute('data-armed'), false)
  click(button)
  assert.equal(acted, 0)
})

test('with keyboard focus the Confirm waits for the reader, and leaving it disarms', () => {
  mock.timers.enable({ apis: ['setTimeout'] })
  let acted = 0
  const view = mount(h(RowDismissButton, props({ onConfirm: () => { acted += 1 } })))
  const button = view.container.querySelector('button')
  fire(button, 'onFocus')
  click(button)
  act(() => mock.timers.tick(TWO_TAP_WINDOW_MS * 5))
  assert.equal(button.hasAttribute('data-armed'), true, 'no timeout while focused')
  fire(button, 'onBlur')
  assert.equal(button.hasAttribute('data-armed'), false, 'moving focus away disarms')
  assert.equal(acted, 0)

  fire(button, 'onFocus')
  click(button)
  act(() => mock.timers.tick(TWO_TAP_WINDOW_MS * 5))
  click(button)
  assert.equal(acted, 1, 'the second press still confirms')
})

test('focus from a tap keeps the window, so touch disarms by itself either way', () => {
  mock.timers.enable({ apis: ['setTimeout'] })
  const view = mount(h(RowDismissButton, props({ onConfirm() {} })))
  const button = view.container.querySelector('button')
  fire(button, 'onFocus', { keyboard: false })
  click(button)
  act(() => mock.timers.tick(TWO_TAP_WINDOW_MS))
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
