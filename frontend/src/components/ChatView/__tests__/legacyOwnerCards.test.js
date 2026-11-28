// Approval, Restart and Secure input cards saved before request-list cards
// existed still render as decisions the owner can make, and settle through
// the same handlers with the payload their routes accept (the backend side:
// test_owner_input_mixed_card.py, a barring card saved by an earlier release).
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import StaticQuestionCard from '../QuestionCard.jsx'
import StaticSecureInputCard from '../SecureInputCard.jsx'
import {
  QuestionCard, SecureInputCard, apiCalls, click, elements, fakeForm, option, renderHook, submit, tick,
} from './ownerCardHarness.js'

const restartV2 = {
  version: 2, type: 'restart', action_id: 'platform-restart:a', restart_option_id: 'opt-r',
  requirement: {}, status: 'awaiting_owner', wait_id: 'activation-q',
}
const restartPrompt = 'Restart Möbius now? This interrupts active turns.'
const restartQuestions = [{
  id: 'restart', header: 'Restart Möbius', question: restartPrompt,
  options: [{ id: 'opt-r', label: 'Restart now', on_answer: 'close', description: 'Drain active work and restart once.' }],
}]
const approvalQuestions = [{
  id: 'approval', header: 'Approval', question: 'Publish the notes?',
  options: [{ id: '0', label: 'Publish', description: 'Post now.' }, { id: '1', label: 'Not now', description: 'Keep a draft.' }],
}]
const secure = {
  type: 'secure_input', request_id: 'sec-1', mode: 'sealed', title: 'Connect mail', description: 'Bypasses the model.',
  fields: [{ name: 'api_key', label: 'API key', type: 'password', autocomplete: 'off' }], status: 'pending',
}

test('a legacy approval card is decided by one option and sends the answer its route accepts', async () => {
  let posted
  const card = renderHook(QuestionCard, {
    chatId: 'c', questionId: 'q-approval', questions: approvalQuestions, onAnswer: (...args) => { posted = args; return true },
  })
  try {
    assert.ok(elements(card.result.current).some(node => node.props?.role === 'radiogroup'))
    click(option(card.result.current, 'Not now'))
    assert.equal(option(card.result.current, 'Not now').props['aria-checked'], true)
    assert.equal(option(card.result.current, 'Publish').props['aria-checked'], false)
    click(submit(card.result.current))
    await tick()
    // What the route takes for this card: its id, the answer and the option id.
    assert.equal(posted[2], 'q-approval')
    assert.deepEqual(posted[1], { 'Publish the notes?': 'Not now' })
    assert.deepEqual(posted[3].selected_options, { approval: ['1'] })
    assert.equal(submit(card.result.current).props.children, 'Submitted')
  } finally { card.unmount() }
})

test('an answered legacy approval shows its decision and accepts no other', () => {
  const html = renderToStaticMarkup(createElement(StaticQuestionCard, {
    chatId: 'c', questionId: 'q-approval', questions: approvalQuestions,
    answeredMap: { 'Publish the notes?': 'Publish' }, submittedOptions: { approval: ['0'] },
  }))
  assert.match(html, /role="radio" aria-checked="true" aria-disabled="true"[^>]*>.*?Publish/)
  assert.match(html, /role="radio" aria-checked="false" aria-disabled="true"[^>]*>.*?Not now/)
  assert.match(html, /<button[^>]*disabled=""[^>]*>Submitted<\/button>/)
})

test('a legacy restart card offers only Restart now, and Continue sends that one option', async () => {
  let posted
  const card = renderHook(QuestionCard, {
    chatId: 'c', questionId: 'q-restart', questions: restartQuestions, platformAction: restartV2,
    onAnswer: (...args) => { posted = args; return true },
  })
  try {
    const radios = elements(card.result.current).filter(node => node.props?.role === 'radio')
    assert.equal(radios.length, 1, 'no Not now: a reply is written instead')
    click(option(card.result.current, 'Restart now'))
    assert.equal(submit(card.result.current).props.children, 'Continue')
    click(submit(card.result.current))
    await tick()
    assert.equal(posted[2], 'q-restart')
    assert.deepEqual(posted[3].selected_options, { restart: ['opt-r'] })
  } finally { card.unmount() }
})

test('a settled legacy restart card says what happened and offers no controls', () => {
  for (const [status, answer, label] of [
    ['restart_requested', 'Restart now', 'Restart requested'],
    ['responded', 'Not yet', 'Response sent'],
  ]) {
    const html = renderToStaticMarkup(createElement(StaticQuestionCard, {
      chatId: 'c', questionId: 'q-restart', questions: restartQuestions,
      platformAction: { ...restartV2, status }, answeredMap: { [restartPrompt]: answer },
      ...(status === 'responded' ? { submittedOptions: {} } : {}),
    }))
    assert.match(html, new RegExp(`role="status">${label}`), status)
    assert.doesNotMatch(html, /tabindex="0"|tabIndex="0"|>Continue</, status)
    if (status === 'responded') assert.match(html, /Not yet/, 'the written reply stays shown')
  }
})

test('a legacy sealed card sends its values on its own endpoint and reads as a receipt once settled', async () => {
  const card = renderHook(SecureInputCard, { block: secure, chatId: 'c', interactive: true })
  try {
    const formNode = elements(card.result.current).find(node => node.type === 'form')
    const { form, input } = fakeForm('legacy-value-1')
    formNode.ref.current = form
    await formNode.props.onSubmit({ preventDefault() {} })
    await tick()
    const [, args, sent] = apiCalls.find(([name]) => name === 'submit')
    assert.deepEqual(args.slice(0, 2), ['c', 'sec-1'])
    // The original card's body: the values and the reveal flag, nothing else.
    assert.deepEqual(sent, { fields: { api_key: 'legacy-value-1' }, reveal_confirmed: false })
    assert.equal(input.value, '', 'cleared before the request leaves')
  } finally { card.unmount() }
  const completed = renderToStaticMarkup(createElement(StaticSecureInputCard, { block: { ...secure, status: 'completed' }, chatId: 'c' }))
  assert.match(completed, /aria-label="Connect mail"/)
  assert.match(completed, /role="status"[\s\S]*Provided securely/)
  assert.doesNotMatch(completed, /<input|<form/)
  const failed = renderToStaticMarkup(createElement(StaticSecureInputCard, {
    block: { ...secure, status: 'failed', outcome: 'The sealed consumer failed.' }, chatId: 'c',
  }))
  assert.match(failed, /The sealed consumer failed\./)
  // A reveal card asks for explicit consent before values reach the provider.
  const reveal = renderToStaticMarkup(createElement(StaticSecureInputCard, { block: { ...secure, mode: 'reveal' }, chatId: 'c', interactive: true }))
  assert.match(reveal, /type="checkbox"[\s\S]*will be sent to the AI provider/)
  assert.match(reveal, />Reveal for this turn</)
})
