import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import {
  isRestartCardAction,
  restartCardStatusDetail,
  restartCardStatusLabel,
} from '../restartCard.js'
import QuestionCard from '../QuestionCard.jsx'
import { carryDurableBlockState } from '../streamPromotion.js'


const action = {
  type: 'restart',
  version: 1,
  status: 'awaiting_owner',
  restart_option_id: 'restart-id',
  cancel_option_id: 'cancel-id',
}
const questions = [{
  id: 'restart',
  question: 'Restart to load these changes?',
  options: [
    { id: 'cancel-id', label: 'Not now' },
    { id: 'restart-id', label: 'Restart now' },
  ],
}]


test('restart status labels distinguish observed and uncertain outcomes', () => {
  assert.equal(restartCardStatusLabel({ ...action, status: 'activated' }), 'Möbius restarted')
  assert.match(
    restartCardStatusDetail({ ...action, status: 'activated' }),
    /agent will check whether these changes loaded/,
  )
  assert.equal(
    restartCardStatusLabel({ ...action, status: 'uncertain' }),
    'Restart outcome needs review',
  )
  assert.equal(
    restartCardStatusLabel({ ...action, status: 'activation_uncertain' }),
    'Restart outcome needs review',
  )
  assert.equal(restartCardStatusLabel(action), '')
  assert.match(
    restartCardStatusDetail({ ...action, version: 2, status: 'expired' }),
    /Nothing was restarted/,
  )
})


test('ordinary questions retain their general written-answer field', () => {
  const html = renderToStaticMarkup(createElement(QuestionCard, {
    chatId: 'chat', questionId: 'ordinary-question',
    questions: [{
      id: 'ordinary', question: 'Which direction?', options: [
        { id: 'first', label: 'First' },
        { id: 'second', label: 'Second' },
      ],
    }],
    disabled: false,
  }))

  assert.match(html, /Or type your own answer…/)
  assert.match(html, />Submit</)
})


test('a written Restart response remains visible after settlement', () => {
  const prompt = 'Restart to load these changes?'
  const response = 'Please check the rollout first'
  const html = renderToStaticMarkup(createElement(QuestionCard, {
    chatId: 'chat', questionId: 'responded-question',
    platformAction: { ...action, version: 2, status: 'responded' },
    answeredMap: { [prompt]: response },
    submittedOptions: {},
    questions: [{
      id: 'restart', question: prompt,
      options: [{ id: 'restart-id', label: 'Restart now' }],
    }],
    disabled: true,
  }))

  assert.match(html, /Response sent/)
  assert.match(html, new RegExp(`>${response}<`))
  assert.match(html, /readOnly=""/)
  assert.doesNotMatch(html, /qcard__opt/)
})


test('written Restart feedback remains visible when it matches the action label', () => {
  const prompt = 'Restart to load these changes?'
  const response = 'Restart now'
  const html = renderToStaticMarkup(createElement(QuestionCard, {
    chatId: 'chat', questionId: 'responded-label-collision',
    platformAction: { ...action, version: 2, status: 'responded' },
    answeredMap: { [prompt]: response },
    submittedOptions: {},
    questions: [{
      id: 'restart', question: prompt,
      options: [{ id: 'restart-id', label: response }],
    }],
    disabled: true,
  }))

  assert.match(html, />Restart now<\/textarea>/)
})


test('closed Restart card explains the outcome without dead controls', () => {
  const html = renderToStaticMarkup(createElement(QuestionCard, {
    chatId: 'chat', questionId: 'question',
    platformAction: { ...action, version: 2, status: 'expired' },
    questions,
    disabled: true,
  }))

  assert.match(html, /Restart request closed/)
  assert.match(html, /Nothing was restarted/)
  assert.doesNotMatch(html, /textarea/)
  assert.doesNotMatch(html, /qcard__opt/)
})


test('restart cards are recognised by type and version only', () => {
  assert.equal(isRestartCardAction(action), true)
  assert.equal(isRestartCardAction({ ...action, version: 2 }), true)
  assert.equal(isRestartCardAction({ ...action, version: 3 }), false)
})


test('a saved open Restart card renders read-only: no choice, reply or Submit', () => {
  for (const current of [action, { ...action, version: 2, cancel_option_id: undefined }]) {
    const html = renderToStaticMarkup(createElement(QuestionCard, {
      chatId: 'chat', questionId: 'open-legacy', platformAction: current,
      questions, disabled: true,
    }))
    assert.match(html, /Restart to load these changes\?/)
    assert.doesNotMatch(html, /textarea/)
    assert.doesNotMatch(html, />Submit<|>Continue</)
    assert.doesNotMatch(html, /reply below/)
  }
})


test('observed restart explains the pending continuation and offers nothing', () => {
  const current = {
    ...action, version: 2, cancel_option_id: undefined,
    observation: { observed_at: '2025-01-01T12:00:00Z', continuation: 'pending' },
  }
  const html = renderToStaticMarkup(createElement(QuestionCard, {
    chatId: 'chat', questionId: 'observed-question', platformAction: current,
    questions: [{ ...questions[0], options: [{ id: 'restart-id', label: 'Restart now' }] }],
    disabled: true,
  }))
  assert.match(html, /Möbius restarted/)
  assert.match(html, /The chat is waiting to continue/)
  assert.doesNotMatch(html, /Restart now will restart Möbius again/)
  assert.doesNotMatch(html, /textarea/)
  assert.doesNotMatch(html, />Continue</)
})


test('observed restart receipt survives a written response and retains its text', () => {
  const prompt = questions[0].question
  const html = renderToStaticMarkup(createElement(QuestionCard, {
    chatId: 'chat', questionId: 'observed-response',
    platformAction: {
      ...action, version: 2, status: 'responded',
      observation: { observed_at: '2025-01-01T12:00:00Z', continuation: 'cancelled' },
    },
    answeredMap: { [prompt]: 'Please check the restart status.' },
    submittedOptions: {}, questions, disabled: true,
  }))
  assert.match(html, /Möbius restarted/)
  assert.match(html, /no longer waiting to resume/)
  assert.match(html, /Please check the restart status\./)
  assert.doesNotMatch(html, /qcard__opt/)
  assert.doesNotMatch(html, /Restart now will restart/)
})


test('observation distinguishes waiting, delivered, and cancelled continuation', () => {
  for (const [continuation, copy] of [
    ['cancelled', /no longer waiting to resume/],
    ['pending', /waiting to continue/],
    ['delivered', /chat resumed to check/],
  ]) {
    assert.match(restartCardStatusDetail({
      ...action, status: 'activated',
      observation: { observed_at: '2025-01-01T12:00:00Z', continuation },
    }), copy)
  }
})


test('a replayed original question cannot erase its authoritative restart receipt', () => {
  const old = { type: 'question', question_id: 'q', questions, platform_action: action }
  const observed = { ...old, platform_action: { ...action, observation: {
    observed_at: '2025-01-01T12:00:00Z', continuation: 'pending',
  } } }
  assert.deepEqual(carryDurableBlockState([old], [observed])[0], observed)
})
