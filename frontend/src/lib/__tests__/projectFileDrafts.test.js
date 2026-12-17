/* Typing in a project file that has not saved yet is kept in this browser
   until it saves: by file source and path, bounded, forgotten once saved or
   discarded, cleared with the owner's other drafts at sign-out, and offered
   back on reopening combined with what was saved meanwhile, or beside it. */
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  KEPT_DRAFT_MAX_AGE_MS,
  KEPT_FILE_DRAFTS_KEY,
  MAX_KEPT_CHARS,
  MAX_KEPT_DRAFTS,
  fileDraftKeeper,
  forgetFileDraft,
  forgetKeptFileDrafts,
  keptFileDraft,
  keptFileTextToCopy,
  reopenKeptDraft,
} from '../projectFileDrafts.js'
import { clearOwnerDraftStorage } from '../ownerDraftStorage.js'

function memoryStorage({ limit = Infinity } = {}) {
  const values = new Map()
  return {
    values,
    writes: 0,
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem(key, value) {
      if (String(value).length > limit) throw new Error('QuotaExceededError')
      this.writes += 1
      values.set(key, String(value))
    },
    removeItem: key => values.delete(key),
  }
}

const draft = (content, baseline = 'v1\n', revision = 'r1') => ({ content, baseline, revision })

test('a keeper writes unsaved typing by file and forgets a file once it is saved', () => {
  const storage = memoryStorage()
  const keeper = fileDraftKeeper('project-1', { storage: () => storage })
  keeper.note({ 'notes.md': draft('v1\nmine\n') })
  keeper.flush()
  assert.deepEqual(
    keptFileDraft('project-1', 'notes.md', storage),
    { ...draft('v1\nmine\n'), at: keptFileDraft('project-1', 'notes.md', storage).at },
  )
  // Another project's file of the same name is another draft.
  assert.equal(keptFileDraft('project-2', 'notes.md', storage), null)
  // Saved: no longer unsaved, so no longer kept.
  keeper.note({})
  keeper.flush()
  assert.equal(keptFileDraft('project-1', 'notes.md', storage), null)
})

test('a keeper rewrites only what changed, and leaves drafts it never kept alone', () => {
  const storage = memoryStorage()
  // A draft kept by an earlier visit, for a file not reopened yet.
  const earlier = fileDraftKeeper('project-1', { storage: () => storage })
  earlier.note({ 'old.md': draft('from before') })
  earlier.flush()

  const keeper = fileDraftKeeper('project-1', { storage: () => storage })
  const typing = draft('v1\ntyping\n')
  keeper.note({ 'a.md': typing })
  keeper.flush()
  const writes = storage.writes
  keeper.flush()
  keeper.note({ 'a.md': typing })
  keeper.flush()
  assert.equal(storage.writes, writes, 'the same draft is not written again')
  keeper.note({})
  keeper.flush()
  assert.equal(keptFileDraft('project-1', 'a.md', storage), null)
  assert.equal(keptFileDraft('project-1', 'old.md', storage).content, 'from before')
})

test('a draft reopened from storage is forgotten once that file saves or is discarded', () => {
  const storage = memoryStorage()
  const before = fileDraftKeeper('project-1', { storage: () => storage })
  before.note({ 'a.md': draft('kept') })
  before.flush()
  const keeper = fileDraftKeeper('project-1', { storage: () => storage })
  keeper.adopt('a.md')
  keeper.note({ 'a.md': draft('kept, and more') })
  keeper.flush()
  assert.equal(keptFileDraft('project-1', 'a.md', storage).content, 'kept, and more')
  keeper.note({})
  keeper.flush()
  assert.equal(keptFileDraft('project-1', 'a.md', storage), null)
})

test('kept drafts are bounded: the newest win by count, size and age', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const older = fileDraftKeeper('project-1', { storage: () => storage })
  older.note({ 'oldest.md': draft('oldest') })
  older.flush()
  t.mock.timers.tick(1_000)
  const many = Object.fromEntries(Array.from({ length: MAX_KEPT_DRAFTS }, (_, index) => [`g${index}.md`, draft(`g ${index}`)]))
  const newer = fileDraftKeeper('project-2', { storage: () => storage })
  newer.note(many)
  newer.flush()
  assert.equal(JSON.parse(storage.getItem(KEPT_FILE_DRAFTS_KEY)).drafts.length, MAX_KEPT_DRAFTS)
  assert.equal(keptFileDraft('project-1', 'oldest.md', storage), null)

  // One file too large to keep is not kept, and does not push others out.
  forgetKeptFileDrafts(storage)
  const small = fileDraftKeeper('project-3', { storage: () => storage })
  small.note({ 'small.md': draft('small') })
  small.flush()
  const huge = fileDraftKeeper('project-4', { storage: () => storage })
  huge.note({ 'huge.md': draft('x'.repeat(MAX_KEPT_CHARS)) })
  huge.flush()
  assert.equal(keptFileDraft('project-4', 'huge.md', storage), null)
  assert.equal(keptFileDraft('project-3', 'small.md', storage).content, 'small')

  // A draft untouched for longer than the age bound goes at the next write.
  t.mock.timers.tick(KEPT_DRAFT_MAX_AGE_MS + 1)
  const later = fileDraftKeeper('project-5', { storage: () => storage })
  later.note({ 'new.md': draft('new') })
  later.flush()
  assert.equal(keptFileDraft('project-3', 'small.md', storage), null)
  assert.equal(keptFileDraft('project-5', 'new.md', storage).content, 'new')
})

test('a full browser storage drops the oldest drafts until the newer ones fit', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage({ limit: 400 })
  const older = fileDraftKeeper('project-1', { storage: () => storage })
  older.note({ 'old.md': draft('o'.repeat(120)) })
  older.flush()
  t.mock.timers.tick(1_000)
  const newer = fileDraftKeeper('project-1', { storage: () => storage })
  newer.note({ 'new.md': draft('n'.repeat(120)) })
  newer.flush()
  assert.equal(keptFileDraft('project-1', 'new.md', storage).content, 'n'.repeat(120))
  assert.equal(keptFileDraft('project-1', 'old.md', storage), null)
})

test('a draft too large for the storage left leaves what was kept before', () => {
  const storage = memoryStorage({ limit: 300 })
  const before = fileDraftKeeper('project-1', { storage: () => storage })
  before.note({ 'a.md': draft('kept') })
  before.flush()
  const keeper = fileDraftKeeper('project-2', { storage: () => storage })
  keeper.note({ 'b.md': draft('b'.repeat(400)) })
  keeper.flush()
  assert.equal(keptFileDraft('project-1', 'a.md', storage).content, 'kept')
})

test('broken or blocked storage never stops the editor', () => {
  const broken = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') }, removeItem() { throw new Error('blocked') } }
  const keeper = fileDraftKeeper('project-1', { storage: () => broken })
  keeper.note({ 'a.md': draft('typing') })
  assert.doesNotThrow(() => keeper.flush())
  assert.equal(keptFileDraft('project-1', 'a.md', broken), null)
  const none = fileDraftKeeper('project-1', { storage: () => null })
  none.note({ 'a.md': draft('typing') })
  assert.doesNotThrow(() => none.flush())
  const garbled = memoryStorage()
  garbled.setItem(KEPT_FILE_DRAFTS_KEY, '{not json')
  assert.equal(keptFileDraft('project-1', 'a.md', garbled), null)
})

test('forgetting one file keeps the others', () => {
  const storage = memoryStorage()
  const keeper = fileDraftKeeper('project-1', { storage: () => storage })
  keeper.note({ 'a.md': draft('a'), 'b.md': draft('b') })
  keeper.flush()
  forgetFileDraft('project-1', 'a.md', storage)
  assert.equal(keptFileDraft('project-1', 'a.md', storage), null)
  assert.equal(keptFileDraft('project-1', 'b.md', storage).content, 'b')
})

test('signing out clears kept file typing with the owner’s other drafts', () => {
  const local = memoryStorage()
  const keeper = fileDraftKeeper('project-1', { storage: () => local })
  keeper.note({ 'a.md': draft('private words') })
  keeper.flush()
  local.setItem('mobius:theme', 'dark')
  clearOwnerDraftStorage([local])
  assert.equal(local.getItem(KEPT_FILE_DRAFTS_KEY), null)
  assert.equal(local.getItem('mobius:theme'), 'dark')
})

test('a draft reopened on the version it was typed on comes back as typing', () => {
  const reopened = reopenKeptDraft(draft('v1\nmine\n'), { content: 'v1\n', revision: 'r1' })
  assert.deepEqual(reopened, { content: 'v1\nmine\n', baseline: 'v1\n', revision: 'r1' })
})

test('a draft reopened after others saved other lines waits beside their version, offering both combined', () => {
  const kept = draft('one\nmine\nthree\n', 'one\ntwo\nthree\n', 'r1')
  const reopened = reopenKeptDraft(kept, { content: 'one\ntwo\nthree\ntheirs\n', revision: 'r2' })
  assert.deepEqual(reopened, {
    content: 'one\nmine\nthree\n', baseline: 'one\ntwo\nthree\n', revision: 'r1',
    changedElsewhere: { content: 'one\ntwo\nthree\ntheirs\n', revision: 'r2', reopened: true, combined: 'one\nmine\nthree\ntheirs\n' },
  })
})

test('a draft reopened after others changed the same lines waits beside their version, with nothing combined', () => {
  const kept = draft('one\nmine\nthree\n', 'one\ntwo\nthree\n', 'r1')
  const reopened = reopenKeptDraft(kept, { content: 'one\ntheirs\nthree\n', revision: 'r2' })
  assert.deepEqual(reopened.changedElsewhere, { content: 'one\ntheirs\nthree\n', revision: 'r2', reopened: true, combined: null })
  assert.equal(reopened.content, 'one\nmine\nthree\n')
})

test('a draft the file already holds is not offered back, and a changed file never combines unasked', () => {
  assert.equal(reopenKeptDraft(draft('v1\nmine\n'), { content: 'v1\nmine\n', revision: 'r2' }), null)
  // Its save reached the file just before the page went, then someone edited
  // a line beside it: combining unasked would write "mine" twice.
  const reopened = reopenKeptDraft(draft('v1\nmine\n', 'v1\n'), { content: 'v2\nmine\n', revision: 'r3' })
  assert.equal(reopened.content, 'v1\nmine\n')
  assert.equal(reopened.changedElsewhere.content, 'v2\nmine\n')
})

test('a guest’s end screen lists every file’s kept typing, and Done clears it', () => {
  const tab = memoryStorage()
  const keeper = fileDraftKeeper('member:project-9', { storage: () => tab })
  keeper.note({ 'notes/plan.md': draft('my plan') })
  keeper.flush()
  assert.deepEqual(keptFileTextToCopy(tab), [{ path: 'notes/plan.md', label: 'File', text: 'my plan' }])
  forgetKeptFileDrafts(tab)
  assert.deepEqual(keptFileTextToCopy(tab), [])
})
