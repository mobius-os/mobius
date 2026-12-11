/* A connected service's card (Google's permission and held-action cards) waits
   inside the turn but reads as one entry of the owner-requests block: numbered
   choices and no "Choose one" caption. Its question stays one Markdown text
   (bold prompt, a line of why, the service's preview in a quote) so a shell
   loaded before an update still shows the preview; the look only styles it.
   Other question cards keep their own look. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: QuestionCard } = await vite.ssrLoadModule('/src/components/ChatView/QuestionCard.jsx')
afterEach(() => unmountAll())

const HELD = [{
  header: 'Gmail needs your OK', // a card saved before the look; the label is the shell's
  question: '**Allow Möbius to send this email?**\n\nGmail won’t do this until you OK it. The agent is waiting for your answer.\n\n> **To:** Sam',
  options: [{ label: 'Allow once', description: 'Just this time.' }, { label: 'Don\'t allow', description: 'Nothing happens.' }],
  multiSelect: false,
  owner_only: true,
}]

const classes = node => String(node?.className || '').split(' ')
const byClass = (view, name) => view.container.querySelectorAll(`.${name}`)

test('a connected service’s card reads as an owner-requests entry', () => {
  const view = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: HELD, onAnswer: () => {} }))
  const card = byClass(view, 'qcard')[0]
  assert.ok(classes(card).includes('owner-requests'))
  assert.deepEqual(byClass(view, 'qcard__mark--num').map(node => node.textContent), ['1', '2'])
  assert.doesNotMatch(card.textContent, /Choose one/)
  assert.equal(byClass(view, 'qcard__header')[0].textContent, 'Approval')
  // The preview is part of the question text, never a field an older shell would drop.
  const text = byClass(view, 'qcard__text')[0]
  assert.match(text.textContent, /won’t do this until you OK it/)
  assert.equal(byClass(view, 'md-blockquote').length, 1)
  assert.match(byClass(view, 'md-blockquote')[0].textContent, /To: Sam/)
})

test('an ordinary question card keeps its own look', () => {
  const view = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: [{ ...HELD[0], owner_only: undefined }], onAnswer: () => {} }))
  assert.ok(!classes(byClass(view, 'qcard')[0]).includes('owner-requests'))
  assert.equal(byClass(view, 'qcard__mark--num').length, 0)
  assert.match(byClass(view, 'qcard')[0].textContent, /Choose one/)
  assert.equal(byClass(view, 'qcard__header')[0].textContent, 'Gmail needs your OK')
})
