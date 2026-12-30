/* What the conversation draws around the open block: an answer's record from
 * the press on, and the reply footers around it. The block itself always ends the chat. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  answeredBlockView, isAnswerRecord, ownerBlockDraws, recordedSettlements, replyHostAt,
  rescuedDrafts, sentRecord, withPressesInRecords,
} from '../ownerRequests.js'
import { answeredLabel } from '../chatPeople.js'

const rootOf = msg => msg.role === 'assistant' ? msg.id?.replace(/:assistant:[1-9]\d*$/, '') : null
const reply = id => ({ id, role: 'assistant' })
const owner = id => ({ id, role: 'user' })
const ask = (id, root) => ({ id, kind: 'question', prompt: `${id}?`, options: [], asking_run_id: root })
const record = (id, { answered = [], unanswered = [], ...extra } = {}) => ({ id, role: 'user', hidden: true, kind: 'continuation',
  owner_block_run_id: 'site', owner_answers: answered.map(asked => ({ asked })), owner_unanswered: unanswered, ...extra })

test('a closure with no answer in it is a record too, and only a hidden row is one', () => {
  assert.equal(isAnswerRecord(record('closed', { unanswered: [ask('gone', 'ask')] })), true)
  assert.equal(isAnswerRecord({ hidden: true, owner_answers: [], owner_unanswered: [] }), false)
  assert.equal(isAnswerRecord({ hidden: false, owner_answers: [{}] }), false)
})

test('an answer\'s record from the press on has the shape of the saved one', () => {
  const tone = { ...ask('tone', 'ask'), key: 'tone', options: [{ id: '0', label: 'Plain' }, { id: '1', label: 'Formal' }] }
  const restart = { ...ask('restart', 'ask'), kind: 'restart', key: 'restart' }
  const left = [{ id: 'restart', request: restart, answer: { selected: ['restart'], text: '' }, files: [] }]
  const row = sentRecord({ cid: 'c1', left, sent: [{ id: 'tone', request: tone, answer: { selected: ['1'], text: '' },
    files: [{ name: 'a.png', size: 3, mime_type: 'image/png', status: 'done' }, { name: 'b.png', size: 3, status: 'uploading' }] }] })
  assert.equal(isAnswerRecord(row), true)
  const [entry] = answeredBlockView(row.owner_answers, row.attachments).entries
  assert.deepEqual([entry.id, entry.answer.selected, entry.files.map(file => file.name)], ['tone', ['1'], ['a.png']])
  assert.deepEqual(recordedSettlements([row]), ['tone', 'c1'], 'the block draws neither the answer nor that Submit')
  // A restart pressed with it is in the same card from the press.
  const [both] = withPressesInRecords([row], [{ id: 'restart', cid: 'c1', status: 'restart_pressing' }])
  assert.deepEqual(both.owner_answers.map(item => item.asked.id), ['tone', 'restart'])
  assert.equal(both.owner_unanswered, undefined)
  // A reply set aside by a pick is not in it.
  const aside = sentRecord({ cid: 'c2', left: [], sent: [{ id: 'tone', request: tone, replyAside: true, answer: { selected: ['1'], text: 'or this' }, files: [] }] })
  assert.equal(aside.owner_answers[0].text, '')
})

test('a shared chat\'s answer names who gave it from the press on', () => {
  const asked = { ...ask('tone', 'ask'), for: { role: 'guest', handle: '@alice' } }
  const saidBy = viewer => {
    const row = sentRecord({ cid: 'c1', left: [], viewer, sent: [{ id: 'tone', request: asked, answer: { selected: [], text: 'Plain' }, files: [] }] })
    return answeredLabel(answeredBlockView(row.owner_answers).entries[0].answeredBy, viewer)
  }
  const alice = { role: 'guest', handle: '@alice', ownerHandle: '@dana' }
  assert.equal(saidBy(alice), 'You answered')
  assert.equal(saidBy({ role: 'owner' }), 'You answered')
})

test('the block draws while a request is open or this tab still holds one, and never what a record shows', () => {
  const tone = ask('tone', 'ask')
  const sending = { tone: { request: tone, status: 'sending', cid: 'c1' } }
  assert.equal(ownerBlockDraws([], {}), false)
  assert.equal(ownerBlockDraws([tone], {}), true)
  assert.equal(ownerBlockDraws([], sending), true, 'the list closed it before its record came')
  assert.equal(ownerBlockDraws([tone], sending, new Set(['c1'])), false)
  assert.equal(ownerBlockDraws([tone, ask('other', 'ask')], sending, new Set(['c1'])), true)
  assert.equal(ownerBlockDraws([], { r: { request: ask('r', 'ask'), status: 'restart_requested' } }), true)
})

test('the footer of a reply follows the records below it', () => {
  const groups = new Map([[1, { start: 1, end: 1 }]])
  const messages = [owner('u'), reply('rt'), record('answer'), owner('next')]
  assert.deepEqual(replyHostAt(messages, 2, groups), { group: groups.get(1), tail: 2 })
  assert.equal(replyHostAt(messages, 3, groups), null)
})

test('only typed text and finished files are rescued on authoritative closure', () => {
  const drafts = { a: { text: '  first  ' }, b: { selected: ['0'], text: '' }, c: { text: 'third' } }
  const files = [{ name: 'x.pdf', group: 'b', status: 'done' }, { name: 'y.pdf', group: 'b', status: 'uploading' }]
  const rescue = rescuedDrafts(['a', 'b', 'c'], drafts, files)
  assert.deepEqual(rescue.ids, ['a', 'b', 'c'])
  assert.equal(rescue.text, 'first\n\nthird')
  assert.deepEqual(rescue.files.map(file => file.name), ['x.pdf'])
  assert.deepEqual(rescue.waiting.map(file => file.name), ['y.pdf'])
})
