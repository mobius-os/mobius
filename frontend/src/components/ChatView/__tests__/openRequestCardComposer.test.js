/* A published request-list card never bars the chat: the ordinary composer
 * stays usable beside it, and an ordinary message sent past it leaves the
 * card in place and answerable. ChatView derives both from openCardBarrier;
 * this renders the real transcript row and composer button from it. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { openCardBarrier } from '../requestEntries.js'

globalThis.location = { origin: 'http://localhost' }
globalThis.window = { location: globalThis.location, innerHeight: 800 }
const values = new Map()
globalThis.sessionStorage = {
  getItem: key => values.get(key) ?? null,
  setItem: (key, value) => values.set(key, String(value)),
  removeItem: key => values.delete(key),
}

const vite = await createSsrRenderServer({
  noExternal: ['dompurify'],
  plugins: [{
    name: 'dompurify-ssr-passthrough', enforce: 'pre',
    resolveId: id => id === 'dompurify' ? '\0dompurify-passthrough' : null,
    load: id => id === '\0dompurify-passthrough' ? 'export default { sanitize: value => String(value) }' : null,
  }],
})
after(() => vite.close())
const { default: MsgContent } = await vite.ssrLoadModule('/src/components/ChatView/MsgContent.jsx')
const { PrimaryAction } = await vite.ssrLoadModule('/src/components/ChatView/ChatInputBar.jsx')

const tone = { id: 'r-tone', kind: 'question', question: 'How formal?', options: [] }
const publish = {
  id: 'r-publish', kind: 'approval', header: 'Approval', question: 'Publish the notes?',
  options: [{ id: '0', label: 'Publish' }, { id: '1', label: 'Not now' }],
}
const card = { type: 'question', question_id: 'card-1', input_requests: true, questions: [tone, publish] }
const reply = { role: 'assistant', id: 'reply', blocks: [{ type: 'text', content: 'Two things need you.' }, card] }

const renderCard = (answerableQuestionId, extra = {}) => renderToStaticMarkup(createElement(MsgContent, {
  msg: reply, chatId: 'chat-1', messageKey: 'reply', isLastMsg: true, liveQuestionId: answerableQuestionId,
  onQuestionAnswer: () => true, ...extra,
}))
// The composer's primary button with a typed draft, as ChatView feeds it:
// a question blocks it only while one bars the chat (hasPendingQuestion).
const composerButton = ({ hasPendingQuestion }) => renderToStaticMarkup(createElement(PrimaryAction, {
  sending: false, listening: false, hasInput: true, hasUploading: false, showSteer: false, steerReady: true,
  submissionBlocked: false, questionBlocked: hasPendingQuestion, onSubmit() {}, onStop() {}, onSteer() {},
  onToggleVoice() {},
}))

test('a published request-list card is answerable while the ordinary composer stays usable', () => {
  for (const markers of [
    { openRequestCardId: 'card-1' },
    // Streamed live before the open-card marker reaches this tab.
    { liveStreamQuestion: card },
  ]) {
    const barrier = openCardBarrier(markers)
    assert.deepEqual(barrier, { hasPendingQuestion: false, answerableQuestionId: 'card-1' }, JSON.stringify(Object.keys(markers)))
    const html = renderCard(barrier.answerableQuestionId)
    assert.match(html, /aria-label="Reply instead of deciding: Publish the notes\?"/)
    assert.match(html, /<button[^>]*>Submit<\/button>/)
    assert.doesNotMatch(html, /<div class="qcard[^"]*"[^>]*aria-disabled="true"/, 'the card is answerable')
    const send = composerButton(barrier).match(/<button[^>]*aria-label="Send"[^>]*>/)?.[0]
    assert.ok(send, 'the composer offers Send')
    assert.doesNotMatch(send, /disabled/)
  }
  // A barring card (a key request, an older release's card) does hold it.
  const barring = openCardBarrier({ liveQuestionId: 'key-card', openRequestCardId: 'card-1' })
  assert.deepEqual(barring, { hasPendingQuestion: true, answerableQuestionId: 'key-card' })
  assert.doesNotMatch(composerButton(barring), /aria-label="Send"/)
  assert.equal(openCardBarrier({ liveStreamQuestion: { ...card, input_requests: undefined } }).hasPendingQuestion, true)
})

test('an ordinary message sent past the card leaves its requests readable and the composer free', () => {
  // The owner's message now follows the card. The run it starts retires the
  // card, and the requests still open come back on the card that run
  // publishes (backend: test_owner_input_requests.py). Meanwhile the old card
  // reads as the folded "Asked questions" row in its place, never as a dead
  // card, and nothing bars the composer.
  const barrier = openCardBarrier({ openRequestCardId: 'card-1' })
  const html = renderCard(barrier.answerableQuestionId, { isLastMsg: false })
  assert.match(html, /Two things need you\.[\s\S]*Asked questions/)
  assert.doesNotMatch(html, /<textarea|role="radio"|>Submit</)
  assert.ok(composerButton(barrier).match(/<button[^>]*aria-label="Send"[^>]*>/)?.[0])
})
