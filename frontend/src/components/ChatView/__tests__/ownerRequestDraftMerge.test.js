// The chat's saved card drafts are one record, written by the chat's copy
// in each workspace world. Each copy saves only what it changed, and never
// over a change the other copy made since it last saw the record.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readOwnerRequestDrafts, saveOwnerRequestDraftChanges, writeOwnerRequestDrafts } from '../questionDraft.js'

class MemoryStorage {
  constructor() { this.values = new Map(); this.writes = 0 }
  get length() { return this.values.size }
  key(index) { return [...this.values.keys()][index] ?? null }
  getItem(key) { return this.values.get(key) ?? null }
  setItem(key, value) { this.writes += 1; this.values.set(key, String(value)) }
  removeItem(key) { this.writes += 1; this.values.delete(key) }
}

const CHAT = 'merge-chat'
const draft = text => ({ revision: 1, text, selected: [] })
const file = (name, group = 'r-tone') => ({ id: `id-${name}`, name, size: 3, mime_type: 'application/pdf', group, status: 'done' })
const seeded = (drafts, files = []) => {
  const storage = new MemoryStorage()
  writeOwnerRequestDrafts(CHAT, { drafts, files }, storage)
  storage.writes = 0
  return storage
}
const saved = storage => readOwnerRequestDrafts(CHAT, storage)
const names = storage => saved(storage).files.map(entry => entry.name).sort()

test('a copy that changed nothing writes nothing', () => {
  const casual = draft('Casual')
  const storage = seeded({ 'r-tone': draft('Formal') })
  saveOwnerRequestDraftChanges(CHAT, { before: { drafts: { 'r-tone': casual }, files: [] }, after: { drafts: { 'r-tone': casual }, files: [] } }, storage)
  assert.equal(storage.writes, 0)
  assert.equal(saved(storage).drafts['r-tone'].text, 'Formal', 'the other copy\'s text stands')
})

test('a changed or removed draft is saved while the record still holds what this copy last saw', () => {
  const casual = draft('Casual')
  const storage = seeded({ 'r-tone': casual, 'r-regions': draft('EU') })
  const before = { drafts: { 'r-tone': casual, 'r-regions': draft('EU') }, files: [] }
  saveOwnerRequestDraftChanges(CHAT, { before, after: { drafts: { 'r-tone': { ...casual, sent: true } }, files: [] } }, storage)
  assert.deepEqual(saved(storage).drafts, { 'r-tone': { ...casual, sent: true } })
})

test('an offscreen copy leaves a draft the other copy changed since; the copy on screen writes its edit', () => {
  const casual = draft('Casual')
  // This copy last saw "Casual"; the other copy has since saved an edit.
  const storage = seeded({ 'r-tone': draft('Casual, but warm') })
  const { sent: _sent, ...refused } = { ...casual, sent: true }
  saveOwnerRequestDraftChanges(CHAT, { before: { drafts: { 'r-tone': { ...casual, sent: true } }, files: [] }, after: { drafts: { 'r-tone': refused }, files: [] }, offscreen: true }, storage)
  assert.equal(saved(storage).drafts['r-tone'].text, 'Casual, but warm')
  // On screen, where the owner types, an edit is written over what the
  // offscreen copy settled meanwhile.
  const settled = seeded({ 'r-tone': refused })
  saveOwnerRequestDraftChanges(CHAT, { before: { drafts: { 'r-tone': { ...casual, sent: true } }, files: [] }, after: { drafts: { 'r-tone': draft('Formal') }, files: [] } }, settled)
  assert.equal(saved(settled).drafts['r-tone'].text, 'Formal')
  // Nor is one the other copy removed since revived.
  const gone = seeded({})
  saveOwnerRequestDraftChanges(CHAT, { before: { drafts: { 'r-tone': casual }, files: [] }, after: { drafts: { 'r-tone': draft('Formal') }, files: [] }, offscreen: true }, gone)
  assert.deepEqual(saved(gone).drafts, {})
})

test('files are added and removed one by one, keeping the other copy\'s', () => {
  // The other copy attached b.pdf; this copy finishes a.pdf, then drops it.
  const storage = seeded({}, [file('b.pdf')])
  saveOwnerRequestDraftChanges(CHAT, { before: { drafts: {}, files: [] }, after: { drafts: {}, files: [file('a.pdf')] } }, storage)
  assert.deepEqual(names(storage), ['a.pdf', 'b.pdf'])
  saveOwnerRequestDraftChanges(CHAT, { before: { drafts: {}, files: [file('a.pdf')] }, after: { drafts: {}, files: [] } }, storage)
  assert.deepEqual(names(storage), ['b.pdf'])
  // An upload still on its way is not a saved file.
  saveOwnerRequestDraftChanges(CHAT, { before: { drafts: {}, files: [] }, after: { drafts: {}, files: [{ ...file('c.pdf'), status: 'uploading' }] } }, storage)
  assert.deepEqual(names(storage), ['b.pdf'])
})
