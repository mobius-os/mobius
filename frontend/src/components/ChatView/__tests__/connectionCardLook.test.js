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
  question: '**Allow Möbius to send this email?**\n\nGmail only does this once you OK it.\n\n> **To:** Sam',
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
  assert.match(text.textContent, /only does this once you OK it/)
  assert.equal(byClass(view, 'md-blockquote').length, 1)
  assert.match(byClass(view, 'md-blockquote')[0].textContent, /To: Sam/)
  assert.equal(byClass(view, 'md-block-copy').length, 0, 'a preview to approve is not a draft to copy')
})

test('a connected service’s choices are the block’s rows, never chips its stacked list would stretch', () => {
  const open = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: HELD, onAnswer: () => {} }))
  assert.equal(byClass(open, 'owner-requests__opt').length, 2)
  assert.equal(byClass(open, 'qcard__opt').length, 0)
  // Answered, the block's row states mark the pick and fade the rest.
  const answered = mount(h(QuestionCard, { chatId: 'c', questionId: 'q2', questions: HELD, answeredMap: { [HELD[0].question]: 'Allow once' } }))
  assert.deepEqual(
    byClass(answered, 'owner-requests__opt').map(row => [classes(row).includes('owner-requests__opt--on'), classes(row).includes('owner-requests__opt--dim')]),
    [[true, false], [false, true]],
  )
  const ordinary = mount(h(QuestionCard, { chatId: 'c', questionId: 'q3', questions: [{ ...HELD[0], owner_only: undefined }], onAnswer: () => {} }))
  assert.equal(byClass(ordinary, 'qcard__opt').length, 2)
})

test('an ordinary question card keeps its own look', () => {
  const view = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: [{ ...HELD[0], owner_only: undefined }], onAnswer: () => {} }))
  assert.ok(!classes(byClass(view, 'qcard')[0]).includes('owner-requests'))
  assert.equal(byClass(view, 'qcard__mark--num').length, 0)
  assert.match(byClass(view, 'qcard')[0].textContent, /Choose one/)
  assert.equal(byClass(view, 'qcard__header')[0].textContent, 'Gmail needs your OK')
})

test('an answered owner-only card keeps its text at full strength and says how it closed', () => {
  const question = HELD[0].question
  const allowed = mount(h(QuestionCard, { chatId: 'c', questionId: 'q', questions: HELD, answeredMap: { [question]: 'Allow once' } }))
  // Only the unchosen choices fade; the entry itself is never greyed as sent.
  assert.equal(byClass(allowed, 'owner-requests__entry')[0].getAttribute('data-state'), null)
  assert.equal(byClass(allowed, 'qcard__action-status').length, 0)
  assert.equal(byClass(allowed, 'qcard__submit')[0].textContent, 'Submitted')

  const expired = mount(h(QuestionCard, { chatId: 'c', questionId: 'q2', questions: HELD, answeredMap: { [question]: 'No answer in time — nothing was done' } }))
  assert.equal(byClass(expired, 'qcard__action-status')[0].textContent, 'No answer in time — nothing was done')
  assert.equal(byClass(expired, 'qcard__submit')[0].textContent, 'Closed')
})
