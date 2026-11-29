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
const { TWO_TAP_WINDOW_MS } = await vite.ssrLoadModule('/src/components/ChatView/hooks/useTwoTapConfirm.js')
afterEach(() => { unmountAll(); mock.timers.reset() })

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
