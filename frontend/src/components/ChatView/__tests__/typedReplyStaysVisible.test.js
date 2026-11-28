import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import {
  QuestionCard, RestartEntry, apiCalls, click, editor, elements, entry, option, renderHook, submit, text, tick,
} from './ownerCardHarness.js'

// What the owner typed on a request-list card stays in the box where it was
// typed once sent, read-only, live and after a reload, and never reads as a
// pick: typed text equal to an option label stays typed text, and on an
// approval it never looks approved. These tests drive the real component's
// handlers through the hook shim.


const tone = {
  id: 'req-tone', request_key: 'tone', request_revision: 1, kind: 'question',
  question: 'How formal?', options: [],
}
const deploy = {
  id: 'req-deploy', request_key: 'deploy', request_revision: 1,
  question: 'Deploy to production now?',
  options: [{ id: 'yes', label: 'Yes' }, { id: 'later', label: 'Later' }],
}
const regions = {
  id: 'req-regions', request_key: 'regions', request_revision: 1,
  question: 'Which regions?', multiSelect: true,
  options: [{ id: 'eu', label: 'EU' }, { id: 'us', label: 'US' }, { id: 'asia', label: 'Asia' }],
}
const publish = {
  id: 'req-publish', request_key: 'publish', request_revision: 1, kind: 'approval',
  question: 'Publish the notes?', action_key: 'site:notes:publish',
  options: [{ id: '0', label: 'Publish' }, { id: '1', label: 'Not now' }],
}
const restart = {
  id: 'req-restart', request_key: 'restart', request_revision: 1, kind: 'restart',
  question: 'Restart Möbius now?',
  options: [{ id: 'opt-restart', label: 'Restart now', on_answer: 'close' }],
  platform_action: {
    version: 2, type: 'restart', action_id: 'platform-restart:x', restart_option_id: 'opt-restart',
    requirement: {}, status: 'awaiting_owner', wait_id: 'activation-card-1',
  },
}
const props = extra => ({ chatId: 'typed-chat', questionId: 'card-1', inputRequests: true, ...extra })


const chosen = (tree, q) => (q.options || [])
  .filter(o => option(tree, o.label)?.props['aria-checked']).map(o => o.label)

// Answer one card, then show what the owner sees: the same card once sent,
// and the saved card after a reload (block.answers and block.selected_options
// as the writer stores them: the transport leaves out an empty pick record).
async function answerThenReload(questions, act, extra = {}) {
  let posted
  const card = renderHook(QuestionCard, props({
    questions, ...extra, onAnswer: (...args) => { posted = args; return true },
  }))
  act(card.result.current)
  const send = submit(card.result.current)
  if (send && !send.props.disabled) click(send)
  else entry(card.result.current, 'restart').props.onSubmitReply(null)
  await tick()
  const live = card.result.current
  card.unmount()
  const reload = renderHook(QuestionCard, props({
    questions, answeredMap: posted[1], ...extra,
    submittedOptions: Object.keys(posted[3].selected_options || {}).length ? posted[3].selected_options : undefined,
  }))
  const saved = reload.result.current
  reload.unmount()
  return { posted, live, saved }
}

test('a question answered only in typed text keeps it in its box, read-only', async () => {
  const { live, saved } = await answerThenReload([tone], tree => editor(tree, tone.question).props.onChange('Casual'))
  for (const tree of [live, saved]) {
    assert.equal(editor(tree, tone.question).props.value, 'Casual')
    assert.equal(editor(tree, tone.question).props.answered, true)
  }
})

test('typed text on a question with options stays typed even when it equals a label', async () => {
  for (const typed of ['After 6pm', 'Later']) {
    const { posted, live, saved } = await answerThenReload([deploy], tree => editor(tree, deploy.question).props.onChange(typed))
    assert.deepEqual(posted[3].selected_options, {}, 'typed text is never a selection')
    for (const tree of [live, saved]) {
      assert.equal(editor(tree, deploy.question).props.value, typed)
      assert.deepEqual(chosen(tree, deploy), [], `${typed}: no option lights up`)
    }
  }
})

test('a multi-select answer keeps its picks and its typed text apart', async () => {
  const cases = [
    { act: tree => { click(option(tree, 'EU')); editor(tree, regions.question).props.onChange('Mars') }, picks: ['EU'], typed: 'Mars' },
    // Typed first, picked after: the typed text still travels last.
    { act: tree => { editor(tree, regions.question).props.onChange('Mars'); click(option(tree, 'EU')) }, picks: ['EU'], typed: 'Mars' },
    // Typed text that reads like a label is still the owner's text.
    { act: tree => { click(option(tree, 'EU')); editor(tree, regions.question).props.onChange('US') }, picks: ['EU'], typed: 'US' },
    { act: tree => editor(tree, regions.question).props.onChange('Asia, but later'), picks: [], typed: 'Asia, but later' },
  ]
  for (const { act, picks, typed } of cases) {
    const { posted, live, saved } = await answerThenReload([regions], act)
    assert.equal(posted[1][regions.question], [...picks, typed].join(', '))
    assert.deepEqual(posted[3].selected_options, picks.length
      ? { 'req-regions': picks.map(label => regions.options.find(o => o.label === label).id) }
      : {})
    for (const tree of [live, saved]) {
      assert.equal(editor(tree, regions.question).props.value, typed)
      assert.deepEqual(chosen(tree, regions), picks)
    }
  }
})

test('a reply typed on an approval stays shown as a reply, even when it reads like a choice', async () => {
  for (const typed of ['Wait until Monday', 'Publish']) {
    const { posted, live, saved } = await answerThenReload([publish], tree => editor(tree, publish.question).props.onChange(typed))
    assert.deepEqual(posted[3].selected_options, {}, 'typed text never approves')
    for (const tree of [live, saved]) {
      assert.equal(editor(tree, publish.question).props.value, typed)
      assert.deepEqual(chosen(tree, publish), [], 'the approval never looks decided')
      assert.match(text(tree), /Replied instead/)
    }
  }
})

test('a reply typed on a restart entry stays in its box, whatever the entry settles on later', async () => {
  const { posted, live, saved } = await answerThenReload([restart], tree => {
    editor(entry(tree, 'restart').props.reply, restart.question)
      .props.onChange('Not yet, a build is running')
  })
  assert.deepEqual(posted[3].selected_options, {}, 'a reply never presses Restart now')
  for (const tree of [live, saved]) {
    const restartEntry = entry(tree, 'restart')
    assert.equal(restartEntry.props.answeredText, 'Not yet, a build is running')
    assert.equal(editor(restartEntry.props.reply, restart.question).props.value,
      'Not yet, a build is running')
  }
  const html = renderToStaticMarkup(createElement(RestartEntry, {
    entry: restart, state: { status: 'activated' }, interactive: false, answeredText: 'Not yet, a build is running',
    reply: createElement('textarea', { className: 'probe-reply', value: 'Not yet, a build is running', readOnly: true }),
  }))
  assert.match(html, /probe-reply/, 'a state recorded later does not hide the reply')
})

test('a partial submit keeps the typed answer in place on the card and on the card that replaces it', async () => {
  const { posted, live, saved } = await answerThenReload([tone, publish], tree => editor(tree, tone.question).props.onChange('Casual'))
  assert.deepEqual(posted[1], { [tone.question]: 'Casual' })
  for (const tree of [live, saved]) {
    assert.equal(editor(tree, tone.question).props.value, 'Casual')
  }
  // Superseded by the next card (no longer offered): the typed answer stays.
  const replaced = renderHook(QuestionCard, props({
    questions: [tone, publish], answeredMap: posted[1], submittedOptions: posted[3].selected_options, entriesOffered: false,
  }))
  try {
    assert.equal(editor(replaced.result.current, tone.question).props.value, 'Casual')
  } finally { replaced.unmount() }
})

test('an answer keyed by request id is shown like one keyed by prompt', () => {
  const card = renderHook(QuestionCard, props({
    questions: [tone, publish], answeredMap: { 'req-tone': 'Casual' }, submittedOptions: {},
  }))
  try {
    assert.equal(editor(card.result.current, tone.question).props.value, 'Casual')
    assert.equal(option(card.result.current, 'Publish'), undefined, 'the unanswered approval waits for the next card')
  } finally { card.unmount() }
})

test('an older card, whose answers carry no pick record, still reads a label as a pick', () => {
  const card = renderHook(QuestionCard, props({ inputRequests: false, questions: [deploy, regions], answeredMap: {
    [deploy.question]: 'Later', [regions.question]: 'EU, Mars',
  } }))
  try {
    assert.deepEqual(chosen(card.result.current, deploy), ['Later'])
    assert.equal(editor(card.result.current, deploy.question).props.value, '')
    assert.deepEqual(chosen(card.result.current, regions), ['EU'])
    assert.equal(editor(card.result.current, regions.question).props.value, 'Mars')
  } finally { card.unmount() }
})
