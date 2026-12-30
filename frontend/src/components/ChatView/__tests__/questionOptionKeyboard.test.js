/* Tapping an answer while typing must not close the phone keyboard: a touch
   press on an option leaves focus in the text field (the click still picks),
   while a mouse press keeps its default so description text stays selectable.
   Only while the keyboard is up: a field focused with the keyboard put away
   lets the tap move focus, as Android would raise the keyboard otherwise. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: QuestionCard } = await vite.ssrLoadModule('/src/components/ChatView/QuestionCard.jsx')
const { softKeyboardShowing } = await vite.ssrLoadModule('/src/lib/softKeyboard.js')
afterEach(() => { unmountAll(); document.activeElement = document.body })

const QUESTIONS = [{ header: 'Pick', question: 'Which one?', options: [{ label: 'A', description: 'First' }, { label: 'B', description: 'Second' }] }]

const options = view => view.container.querySelector('.qcard__opts')
const option = view => view.container.querySelectorAll('div').find(node => String(node.className).split(' ').includes('qcard__opt'))

// The card guards the keyboard with a capture-phase handler on its own options
// group, not a change to the shared option renderer: a press on any option is
// seen there before the option takes focus.
function press(view, pointerType) {
  const group = options(view)
  const target = option(view)
  const propsKey = Object.keys(group).find(key => key.startsWith('__reactProps$'))
  let prevented = false
  act(() => {
    group[propsKey].onPointerDownCapture({ pointerType, currentTarget: group, target, preventDefault() { prevented = true } })
  })
  return prevented
}
// The phone's view: full height with the keyboard put away, shorter with it up.
// Each test uses its own width, so the keyboard-free height is its own; the
// app notes heights as the window resizes, which `keyboard` stands in for.
function phone(width) {
  window.innerWidth = width
  return { keyboard(up) { window.innerHeight = up ? 500 : 844; softKeyboardShowing() } }
}
afterEach(() => { delete window.innerWidth; delete window.innerHeight })

test('a touch tap on an answer keeps the typing field focused', () => {
  const view = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: QUESTIONS, onAnswer: () => {} }))
  const screen = phone(391)
  screen.keyboard(false)
  document.activeElement = view.container.querySelector('textarea')
  assert.equal(press(view, 'touch'), false, 'keyboard put away: the tap may take focus')
  screen.keyboard(true)
  assert.equal(press(view, 'touch'), true, 'touch press must not take focus from the field')
  assert.equal(press(view, 'mouse'), false, 'mouse press keeps its default')
})

test('the tap that keeps focus still picks the answer', () => {
  const view = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: QUESTIONS, onAnswer: () => {} }))
  const screen = phone(392)
  screen.keyboard(false)
  screen.keyboard(true)
  document.activeElement = view.container.querySelector('textarea')
  const choice = option(view).querySelector('[role="radio"]')
  press(view, 'touch')
  click(choice)
  assert.equal(choice.getAttribute('aria-checked'), 'true')
})

test('with no field focused, a touch tap behaves normally', () => {
  const view = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: QUESTIONS, onAnswer: () => {} }))
  assert.equal(press(view, 'touch'), false)
})

// Android keeps a field focused after Back puts the keyboard away, and raises
// the keyboard after any tap while a field is focused: keeping that focus
// made a tap on a choice open the keyboard.
test('a field focused with the keyboard put away does not keep focus through a tap on a choice', () => {
  const view = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: QUESTIONS, onAnswer: () => {} }))
  const screen = phone(393)
  screen.keyboard(true)
  screen.keyboard(false)
  document.activeElement = view.container.querySelector('textarea')
  assert.equal(press(view, 'touch'), false, 'the choice takes focus, so no keyboard is raised')
  document.activeElement = { tagName: 'DIV', isContentEditable: true }
  assert.equal(press(view, 'touch'), false, 'the same for the chat box')
})
