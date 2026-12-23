// The owner-requests block's local state is one record per chat, rendered
// by the chat's copy in each workspace world and saved on every change.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { dispatchOwnerRequests, forgetOwnerRequestsRecords, ownerRequestsRecord } from './ownerCardHarness.js'

const tone = { id: 'r-tone', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal?', options: [] }
const SAVED = 'qa-draft:store-chat:owner-requests'

test('both copies render one record; a change from either, or from a response, is saved at once', () => {
  forgetOwnerRequestsRecords()
  localStorage.removeItem(SAVED)
  const record = ownerRequestsRecord('store-chat')
  assert.equal(ownerRequestsRecord('store-chat'), record, 'one record per chat')
  const seen = []
  record.listeners.add(() => seen.push('standard'))
  record.listeners.add(() => seen.push('builder'))
  dispatchOwnerRequests(record, { type: 'type', request: tone, text: 'Casual' })
  assert.deepEqual(seen, ['standard', 'builder'])
  assert.equal(JSON.parse(localStorage.getItem(SAVED)).drafts['r-tone'].text, 'Casual')
  dispatchOwnerRequests(record, { type: 'submit', entries: [{ id: 'r-tone', index: 0, request: tone, answer: record.state.drafts['r-tone'], files: [] }], cid: 'c1' })
  assert.equal(JSON.parse(localStorage.getItem(SAVED)).drafts['r-tone'].sent, true)
  dispatchOwnerRequests(record, { type: 'submit_refused', code: 'request_changed', requestIds: ['r-tone'] })
  assert.equal(JSON.parse(localStorage.getItem(SAVED)).drafts['r-tone'].sent, undefined, 'a refusal is saved wherever it lands')
  localStorage.removeItem(SAVED)
})

test('a fresh page reads the record from the saved drafts', () => {
  localStorage.setItem(SAVED, JSON.stringify({ version: 1, drafts: { 'r-tone': { revision: 1, text: 'Kept', selected: [] } }, files: [] }))
  forgetOwnerRequestsRecords()
  assert.equal(ownerRequestsRecord('store-chat').state.drafts['r-tone'].text, 'Kept')
  forgetOwnerRequestsRecords()
  localStorage.removeItem(SAVED)
})
