/* Typing in a project file that has not saved yet is kept in this browser
   until it saves: by file source and path, one version per editor, bounded
   without one editor removing another's,
   forgotten once saved or discarded, written and offered back only under the
   sign-in it was typed in, cleared with the owner's other drafts at sign-out,
   and offered back on reopening combined with what was saved meanwhile, or
   beside it. Each version is a record of its own, so tabs writing at once
   never lose each other's. */
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  KEPT_DRAFT_MAX_AGE_MS,
  KEPT_FILE_DRAFT_PREFIX,
  MAX_KEPT_CHARS,
  MAX_KEPT_DRAFTS,
  endGuestFileDrafts,
  fileDraftKeeper,
  forgetGuestFileDrafts,
  guestDraftSession,
  guestFileTextToCopy,
  keptFileDraft,
  reopenFileDraft,
  reopenKeptDraft,
  PATH_ROOM,
} from '../projectFileDrafts.js'
import { clearOwnerDraftStorage } from '../ownerDraftStorage.js'

// A browser storage holding at most `limit` characters in all; `beforeWrite`
// runs just before a write lands, and `afterRemove` just after a removal, as
// another tab's work can.
function memoryStorage({ limit = Infinity } = {}) {
  const values = new Map()
  return {
    values,
    limit,
    writes: 0,
    beforeWrite: null,
    afterRemove: null,
    used: () => [...values.values()].reduce((total, value) => total + value.length, 0),
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem(key, value) {
      const pending = this.beforeWrite
      this.beforeWrite = null
      pending?.()
      if (this.used() - (values.get(key)?.length ?? 0) + String(value).length > this.limit) throw new Error('QuotaExceededError')
      this.writes += 1
      values.set(key, String(value))
    },
    removeItem(key) {
      values.delete(key)
      const pending = this.afterRemove
      this.afterRemove = null
      pending?.()
    },
  }
}

// Every kept draft in `storage`, as written.
const stored = storage => [...storage.values.entries()]
  .filter(([key]) => key.startsWith(KEPT_FILE_DRAFT_PREFIX))
  .map(([, value]) => JSON.parse(value))

const draft = (content, baseline = 'v1\n', revision = 'r1') => ({ content, baseline, revision })
// Typing kept, and read back, under one sign-in (the owner's, here).
const signedIn = () => 'signed-in'
const keeperFor = (scope, storage, session = signedIn) => fileDraftKeeper(scope, { storage: () => storage, session })
const keptIn = (storage, scope, path) => keptFileDraft(scope, path, { storage, session: 'signed-in' })

test('a keeper writes unsaved typing by file and forgets a file once it is saved', () => {
  const storage = memoryStorage()
  const keeper = keeperFor('project-1', storage)
  keeper.note({ 'notes.md': draft('v1\nmine\n') })
  keeper.flush()
  assert.deepEqual(
    keptIn(storage, 'project-1', 'notes.md'),
    { ...draft('v1\nmine\n'), at: keptIn(storage, 'project-1', 'notes.md').at },
  )
  // Another project's file of the same name is another draft.
  assert.equal(keptIn(storage, 'project-2', 'notes.md'), null)
  // Saved: no longer unsaved, so no longer kept.
  keeper.note({})
  keeper.flush()
  assert.equal(keptIn(storage, 'project-1', 'notes.md'), null)
})

test('a keeper rewrites only what changed, and leaves drafts it never kept alone', () => {
  const storage = memoryStorage()
  // A draft kept by an earlier visit, for a file not reopened yet.
  const earlier = keeperFor('project-1', storage)
  earlier.note({ 'old.md': draft('from before') })
  earlier.flush()

  const keeper = keeperFor('project-1', storage)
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
  assert.equal(keptIn(storage, 'project-1', 'a.md'), null)
  assert.equal(keptIn(storage, 'project-1', 'old.md').content, 'from before')
})

test('a draft reopened from storage is forgotten once that file saves or is discarded', () => {
  const storage = memoryStorage()
  const before = keeperFor('project-1', storage)
  before.note({ 'a.md': draft('kept') })
  before.flush()
  const keeper = keeperFor('project-1', storage)
  keeper.adopt('a.md', reopenFileDraft('project-1', 'a.md', { content: 'v1\n', revision: 'r1' }, { storage, session: 'signed-in' }).kept)
  keeper.note({ 'a.md': draft('kept, and more') })
  keeper.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md').content, 'kept, and more')
  keeper.note({})
  keeper.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md'), null)
})

test('discarding a file forgets its typing, kept or reopened, at once and for the keeper’s last write', () => {
  const storage = memoryStorage()
  const before = keeperFor('project-1', storage)
  before.note({ 'a.md': draft('reopened') })
  before.flush()
  const keeper = keeperFor('project-1', storage)
  keeper.adopt('a.md', reopenFileDraft('project-1', 'a.md', { content: 'v1\n', revision: 'r1' }, { storage, session: 'signed-in' }).kept)
  keeper.note({ 'b.md': draft('kept'), 'c.md': draft('other') })
  keeper.flush()
  // Typing noted, not written yet.
  keeper.note({ 'a.md': draft('reopened, more'), 'b.md': draft('kept, more'), 'c.md': draft('other') })
  keeper.discard('a.md')
  keeper.discard('b.md')
  assert.equal(keptIn(storage, 'project-1', 'a.md'), null)
  assert.equal(keptIn(storage, 'project-1', 'b.md'), null)
  // The editor going away writes what it still holds: the rest.
  keeper.flush()
  assert.deepEqual(stored(storage).map(entry => entry.content), ['other'])
})

test('kept drafts are bounded by count, size and age, and what is kept stays', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const older = keeperFor('project-1', storage)
  older.note({ 'oldest.md': draft('oldest') })
  older.flush()
  t.mock.timers.tick(1_000)
  const many = Object.fromEntries(Array.from({ length: MAX_KEPT_DRAFTS }, (_, index) => [`g${index}.md`, draft(`g ${index}`)]))
  const newer = keeperFor('project-2', storage)
  newer.note(many)
  newer.flush()
  // The newer typing never pushes out what another editor kept: the one
  // version with no room left is not kept, and waits for room.
  assert.equal(stored(storage).length, MAX_KEPT_DRAFTS)
  assert.equal(keptIn(storage, 'project-1', 'oldest.md').content, 'oldest')
  assert.equal(keptIn(storage, 'project-2', `g${MAX_KEPT_DRAFTS - 1}.md`), null)
  older.note({})
  older.flush()
  newer.flush()
  assert.equal(keptIn(storage, 'project-2', `g${MAX_KEPT_DRAFTS - 1}.md`).content, `g ${MAX_KEPT_DRAFTS - 1}`)

  // One file too large to keep is not kept, and does not push others out.
  storage.values.clear()
  const small = keeperFor('project-3', storage)
  small.note({ 'small.md': draft('small') })
  small.flush()
  const huge = keeperFor('project-4', storage)
  huge.note({ 'huge.md': draft('x'.repeat(MAX_KEPT_CHARS)) })
  huge.flush()
  assert.equal(keptIn(storage, 'project-4', 'huge.md'), null)
  assert.equal(keptIn(storage, 'project-3', 'small.md').content, 'small')

  // A draft untouched for longer than the age bound is never offered back,
  // even before anything else is written, and goes at the next write.
  t.mock.timers.tick(KEPT_DRAFT_MAX_AGE_MS + 1)
  assert.equal(keptIn(storage, 'project-3', 'small.md'), null)
  assert.equal(reopenFileDraft('project-3', 'small.md', { content: 'v1\n', revision: 'r1' }, { storage, session: 'signed-in' }), null)
  const later = keeperFor('project-5', storage)
  later.note({ 'new.md': draft('new') })
  later.flush()
  assert.equal(keptIn(storage, 'project-3', 'small.md'), null)
  assert.equal(keptIn(storage, 'project-5', 'new.md').content, 'new')
})

test('a full browser storage keeps the drafts it holds and refuses a newer one that does not fit', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  // Room for one record (and the room it keeps for its path) only.
  const storage = memoryStorage({ limit: 500 + PATH_ROOM })
  const older = keeperFor('project-1', storage)
  older.note({ 'old.md': draft('o'.repeat(120)) })
  older.flush()
  t.mock.timers.tick(1_000)
  const newer = keeperFor('project-1', storage)
  newer.note({ 'new.md': draft('n'.repeat(120)) })
  newer.flush()
  assert.equal(keptIn(storage, 'project-1', 'old.md').content, 'o'.repeat(120))
  assert.equal(keptIn(storage, 'project-1', 'new.md'), null)
})

test('a replacement a full storage refuses keeps the earlier copy, even while another tab writes', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const tabA = keeperFor('project-1', storage)
  tabA.note({ 'a.md': draft('v1\nfrom A\n') })
  tabA.flush()
  // Full but for room enough for B's draft once A's copy is gone, never
  // for A's larger replacement.
  storage.limit = storage.used() + 40
  const tabB = keeperFor('project-1', storage)
  tabB.note({ 'b.md': draft('v1\nfrom B\n') })
  // Should A remove anything while writing, B writes into the room it left.
  storage.afterRemove = () => tabB.flush()
  t.mock.timers.tick(1_000)
  tabA.note({ 'a.md': draft(`v1\n${'a'.repeat(2_000)}\n`) })
  tabA.flush()
  tabB.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md').content, 'v1\nfrom A\n')
})

test('a draft too large for the storage left leaves what was kept before', () => {
  const storage = memoryStorage({ limit: 400 + PATH_ROOM })
  const before = keeperFor('project-1', storage)
  before.note({ 'a.md': draft('kept') })
  before.flush()
  const keeper = keeperFor('project-2', storage)
  keeper.note({ 'b.md': draft('b'.repeat(400)) })
  keeper.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md').content, 'kept')
})

test('broken or blocked storage never stops the editor', () => {
  const broken = { getItem() { throw new Error('blocked') }, setItem() { throw new Error('blocked') }, removeItem() { throw new Error('blocked') } }
  const keeper = keeperFor('project-1', broken)
  keeper.note({ 'a.md': draft('typing') })
  assert.doesNotThrow(() => keeper.flush())
  assert.equal(keptIn(broken, 'project-1', 'a.md'), null)
  const none = keeperFor('project-1', null)
  none.note({ 'a.md': draft('typing') })
  assert.doesNotThrow(() => none.flush())
  const garbled = memoryStorage()
  garbled.setItem(`${KEPT_FILE_DRAFT_PREFIX}old`, '{not json')
  assert.equal(keptIn(garbled, 'project-1', 'a.md'), null)
  // An unreadable record goes at the next write.
  const next = keeperFor('project-1', garbled)
  next.note({ 'a.md': draft('typing') })
  next.flush()
  assert.equal(garbled.getItem(`${KEPT_FILE_DRAFT_PREFIX}old`), null)
  assert.equal(keptIn(garbled, 'project-1', 'a.md').content, 'typing')
})

test('reopening a file forgets a kept version it already holds, and keeps the other files’', () => {
  const storage = memoryStorage()
  const keeper = keeperFor('project-1', storage)
  keeper.note({ 'a.md': draft('a'), 'b.md': draft('b') })
  keeper.flush()
  assert.equal(reopenFileDraft('project-1', 'a.md', { content: 'a', revision: 'r2' }, { storage, session: 'signed-in' }), null)
  assert.equal(keptIn(storage, 'project-1', 'a.md'), null)
  assert.equal(keptIn(storage, 'project-1', 'b.md').content, 'b')
})

test('signing out clears kept file typing with the owner’s other drafts', () => {
  const local = memoryStorage()
  const keeper = keeperFor('project-1', local)
  keeper.note({ 'a.md': draft('private words') })
  keeper.flush()
  local.setItem('mobius:theme', 'dark')
  clearOwnerDraftStorage([local])
  assert.deepEqual(stored(local), [])
  assert.equal(local.getItem('mobius:theme'), 'dark')
})

test('a draft reopened on the version it was typed on comes back unsaved, for a choice: kept by path alone, it never saves itself', () => {
  const reopened = reopenKeptDraft(draft('v1\nmine\n'), { content: 'v1\n', revision: 'r1' })
  assert.deepEqual(reopened, {
    content: 'v1\nmine\n', baseline: 'v1\n', revision: 'r1',
    changedElsewhere: { content: 'v1\n', revision: 'r1', reopened: true, restored: true },
  })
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

// A link guest's pass names the project and membership it is for.
const guestPass = (project, member) => `h.${Buffer.from(JSON.stringify({ project_id: project, project_member: member })).toString('base64url')}.s`

test('a guest’s typing is bound to the project and membership of their pass, which a renewed pass keeps', () => {
  assert.equal(guestDraftSession(guestPass('project-9', 'm1')), 'guest:project-9:m1')
  assert.equal(guestDraftSession(guestPass('project-9', 'm1')), guestDraftSession(`${guestPass('project-9', 'm1')}x`))
  assert.equal(guestDraftSession('not-a-pass'), 'guest')
})

test('a guest’s ended session lists only its own typing; Done forgets the project’s guest typing only', () => {
  const tab = memoryStorage()
  const keepAs = (session, scope, path, content) => {
    const keeper = keeperFor(scope, tab, () => session)
    keeper.note({ [path]: draft(content) })
    keeper.flush()
  }
  const mine = guestPass('project-9', 'm1')
  keepAs(guestDraftSession(mine), 'member:project-9', 'notes/plan.md', 'my plan')
  // An earlier guest of the same project in this tab, and another project.
  keepAs(guestDraftSession(guestPass('project-9', 'm0')), 'member:project-9', 'notes/plan.md', 'someone else’s plan')
  keepAs(guestDraftSession(guestPass('project-7', 'm5')), 'member:project-7', 'other.md', 'another project')
  const ended = endGuestFileDrafts('project-9', guestDraftSession(mine), tab)
  assert.deepEqual(ended.map(({ path, label, text }) => ({ path, label, text })), [{ path: 'notes/plan.md', label: 'File', text: 'my plan' }])
  // Each names its record and the editor that kept it (ProjectShare.jsx).
  assert.ok(ended[0].key.startsWith(KEPT_FILE_DRAFT_PREFIX) && ended[0].writer)
  // The same project's earlier guest is forgotten; another project's stays.
  assert.deepEqual(stored(tab).map(entry => entry.content).sort(), ['another project', 'my plan'])
  forgetGuestFileDrafts('project-9', tab)
  assert.deepEqual(guestFileTextToCopy(guestDraftSession(mine), tab), [])
  assert.deepEqual(guestFileTextToCopy(guestDraftSession(guestPass('project-7', 'm5')), tab).map(entry => entry.text), ['another project'])
})

test('only the sign-in a draft was typed under gets it back', () => {
  const storage = memoryStorage()
  const guest = keeperFor('member:project-9', storage, () => 'guest:project-9:m0')
  guest.note({ 'a.md': draft('v1\nearlier guest\n') })
  guest.flush()
  const latest = { content: 'v1\n', revision: 'r1' }
  assert.equal(reopenFileDraft('member:project-9', 'a.md', latest, { storage, session: 'guest:project-9:m1' }), null)
  assert.equal(reopenFileDraft('member:project-9', 'a.md', latest, { storage, session: null }), null)
  assert.equal(reopenFileDraft('member:project-9', 'a.md', latest, { storage, session: 'guest:project-9:m0' }).reopened.content, 'v1\nearlier guest\n')
})

test('a keeper writes nothing once its sign-in ends, so a pending edit cannot come back after sign-out clears storage', () => {
  const storage = memoryStorage()
  let session = 'signed-in'
  const keeper = keeperFor('project-1', storage, () => session)
  keeper.note({ 'a.md': draft('v1\nfirst') })
  keeper.flush()
  // Typing newer than the last write is pending when the owner signs out:
  // the credential goes, then the owner's drafts are cleared.
  keeper.note({ 'a.md': draft('v1\nfirst, private') })
  session = null
  clearOwnerDraftStorage([storage])
  keeper.flush()
  assert.deepEqual(stored(storage), [])
  // Signed in again on the same page: still not this keeper's sign-in.
  session = 'signed-in'
  keeper.note({ 'a.md': draft('v1\nfirst, private, more') })
  keeper.flush()
  assert.deepEqual(stored(storage), [])
})

test('a keeper that never saw the sign-out writes nothing under the next sign-in', () => {
  const storage = memoryStorage()
  let session = 'owner:first'
  const keeper = keeperFor('project-1', storage, () => session)
  keeper.note({ 'a.md': draft('v1\nfirst') })
  keeper.flush()
  // Another tab signed out (clearing drafts) and in again between two of
  // this page's writes.
  clearOwnerDraftStorage([storage])
  session = 'owner:second'
  keeper.note({ 'a.md': draft('v1\nfirst, private') })
  keeper.flush()
  assert.deepEqual(stored(storage), [])
})

test('two tabs writing at the same moment keep both tabs’ drafts, of one file or of two', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const tabA = keeperFor('project-1', storage)
  const tabB = keeperFor('project-1', storage)
  tabA.note({ 'a.md': draft('v1\nfrom A\n') })
  tabB.note({ 'a.md': draft('v1\nfrom B\n'), 'b.md': draft('v1\nB’s other file\n') })
  // B's write lands after A read what was kept and before A's write lands.
  storage.beforeWrite = () => tabB.flush()
  tabA.flush()
  assert.deepEqual(stored(storage).map(entry => entry.content).sort(), ['v1\nB’s other file\n', 'v1\nfrom A\n', 'v1\nfrom B\n'])
  // And the other way round, as both replace their own versions.
  t.mock.timers.tick(1_000)
  tabA.note({ 'a.md': draft('v1\nfrom A, more\n') })
  tabB.note({ 'a.md': draft('v1\nfrom B, more\n'), 'b.md': draft('v1\nB’s other file, more\n') })
  storage.beforeWrite = () => tabA.flush()
  tabB.flush()
  assert.deepEqual(stored(storage).map(entry => entry.content).sort(), ['v1\nB’s other file, more\n', 'v1\nfrom A, more\n', 'v1\nfrom B, more\n'])
})

test('tabs near the size bound never remove what another tab kept, even writing at the same moment', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const tabA = keeperFor('project-1', storage)
  const keptA = draft(`v1\n${'a'.repeat(700_000)}\n`)
  tabA.note({ 'a.md': keptA })
  tabA.flush()
  t.mock.timers.tick(1_000)
  // A's new a.md is too large to keep, so its earlier copy stays; A also
  // types in c.md while B writes b.md, between A reading what was kept and
  // its write landing. Together they go past the size bound.
  const tabB = keeperFor('project-1', storage)
  const typedB = draft(`v1\n${'b'.repeat(250_000)}\n`)
  const typedC = draft(`v1\n${'c'.repeat(100_000)}\n`)
  tabB.note({ 'b.md': typedB })
  storage.beforeWrite = () => tabB.flush()
  tabA.note({ 'a.md': draft('x'.repeat(MAX_KEPT_CHARS)), 'c.md': typedC })
  tabA.flush()
  // Every draft either tab kept is still kept, after each writes again too.
  const contents = () => stored(storage).map(entry => entry.content).sort()
  const expected = [keptA.content, typedB.content, typedC.content].sort()
  assert.deepEqual(contents(), expected)
  t.mock.timers.tick(1_000)
  tabB.flush()
  tabA.flush()
  assert.deepEqual(contents(), expected)
})

test('two tabs writing two files each at the count bound never remove another editor’s drafts', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const earlier = keeperFor('project-1', storage)
  const before = Object.fromEntries(Array.from({ length: MAX_KEPT_DRAFTS - 3 }, (_, index) => [`e${index}.md`, draft(`e ${index}`)]))
  earlier.note(before)
  earlier.flush()
  t.mock.timers.tick(1_000)
  const tabA = keeperFor('project-1', storage)
  const tabB = keeperFor('project-1', storage)
  tabA.note({ 'a1.md': draft('a 1'), 'a2.md': draft('a 2') })
  tabB.note({ 'b1.md': draft('b 1'), 'b2.md': draft('b 2') })
  storage.beforeWrite = () => tabB.flush()
  tabA.flush()
  const contents = stored(storage).map(entry => entry.content)
  for (const kept of [...Object.values(before).map(entry => entry.content), 'a 1', 'a 2', 'b 1', 'b 2']) {
    assert.ok(contents.includes(kept), `${kept} is still kept`)
  }
})

test('a full storage that takes one file’s new version but not another’s keeps the earlier copy of the one refused', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const keeper = keeperFor('project-1', storage)
  const big = draft('v1\nbig, kept\n')
  keeper.note({ 'big.md': big })
  keeper.flush()
  t.mock.timers.tick(1_000)
  keeper.note({ 'big.md': big, 'small.md': draft('v1\ns\n') })
  keeper.flush()
  // Full now, but for a little room: enough for the small file's new version
  // beside its earlier copy, never for the big file's new version.
  storage.limit = storage.used() + 400 + PATH_ROOM
  t.mock.timers.tick(1_000)
  keeper.note({ 'small.md': draft('v1\nsm\n'), 'big.md': draft(`v1\n${'b'.repeat(5_000)}\n`) })
  keeper.flush()
  assert.equal(keptIn(storage, 'project-1', 'small.md').content, 'v1\nsm\n')
  assert.equal(keptIn(storage, 'project-1', 'big.md').content, 'v1\nbig, kept\n')
  // In the other order too.
  t.mock.timers.tick(1_000)
  keeper.note({ 'big.md': draft(`v1\n${'b'.repeat(5_001)}\n`), 'small.md': draft('v1\nsma\n') })
  keeper.flush()
  assert.equal(keptIn(storage, 'project-1', 'small.md').content, 'v1\nsma\n')
  assert.equal(keptIn(storage, 'project-1', 'big.md').content, 'v1\nbig, kept\n')
})

test('two tabs typing in one file keep both versions; each forgets only its own', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const tabA = keeperFor('project-1', storage)
  const tabB = keeperFor('project-1', storage)
  tabA.note({ 'a.md': draft('v1\nfrom A\n') })
  tabA.flush()
  t.mock.timers.tick(1_000)
  tabB.note({ 'a.md': draft('v1\nfrom B, newer\n') })
  tabB.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md').content, 'v1\nfrom B, newer\n')
  // A saves its own typing: B's newer, unsaved version stays.
  tabA.note({})
  tabA.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md').content, 'v1\nfrom B, newer\n')
  // A types again: it replaces only its own version.
  t.mock.timers.tick(1_000)
  tabA.note({ 'a.md': draft('v1\nfrom A again\n') })
  tabA.flush()
  tabB.note({})
  tabB.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md').content, 'v1\nfrom A again\n')
})

test('a reopened version is replaced by the typing that continues it, and the older version of another tab waits its turn', t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const storage = memoryStorage()
  const older = keeperFor('project-1', storage)
  older.note({ 'a.md': draft('v1\nolder tab\n') })
  older.flush()
  t.mock.timers.tick(1_000)
  const newer = keeperFor('project-1', storage)
  newer.note({ 'a.md': draft('v1\nnewer tab\n') })
  newer.flush()
  const latest = { content: 'v1\n', revision: 'r1' }
  const options = { storage, session: 'signed-in' }
  const reload = keeperFor('project-1', storage)
  const { kept, reopened } = reopenFileDraft('project-1', 'a.md', latest, options)
  assert.equal(reopened.content, 'v1\nnewer tab\n')
  reload.adopt('a.md', kept)
  t.mock.timers.tick(1_000)
  reload.note({ 'a.md': draft('v1\nnewer tab, more\n') })
  reload.flush()
  const versions = () => stored(storage).map(entry => entry.content).sort()
  assert.deepEqual(versions(), ['v1\nnewer tab, more\n', 'v1\nolder tab\n'])
  // Saved: the reopened version goes; the other tab's is offered next time.
  reload.note({})
  reload.flush()
  assert.deepEqual(versions(), ['v1\nolder tab\n'])
})

test('a new version too large to keep leaves the earlier copy of that file kept', () => {
  const storage = memoryStorage()
  const keeper = keeperFor('project-1', storage)
  keeper.note({ 'a.md': draft('v1\nkept\n') })
  keeper.flush()
  keeper.note({ 'a.md': draft('x'.repeat(MAX_KEPT_CHARS)) })
  keeper.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md').content, 'v1\nkept\n')
})

// A kept 800,000-character draft of a.md and a tiny one of b.md, then new
// versions of both, written in `order`.
function keptBigAndTiny(t, storage) {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 })
  const keeper = keeperFor('project-1', storage)
  const bigA = draft(`v1\n${'a'.repeat(800_000)}\n`)
  keeper.note({ 'a.md': bigA, 'b.md': draft('v1\nb\n') })
  keeper.flush()
  t.mock.timers.tick(1_000)
  return { keeper, bigA }
}

for (const order of [['a.md', 'b.md'], ['b.md', 'a.md']]) {
  test(`a version written beside a refused replacement never prunes that file’s only copy (full storage, ${order.join(' then ')})`, t => {
    const storage = memoryStorage()
    const { keeper, bigA } = keptBigAndTiny(t, storage)
    // Room to stage b.md's new version, never a.md's.
    storage.limit = storage.used() + 300_000
    const next = { 'a.md': draft(`v1\n${'A'.repeat(450_000)}\n`), 'b.md': draft(`v1\n${'B'.repeat(250_000)}\n`) }
    keeper.note(Object.fromEntries(order.map(path => [path, next[path]])))
    keeper.flush()
    // a.md's write is refused, so its earlier copy stays reserved; b.md's
    // new version cannot be kept beside it within the bounds, so it waits.
    assert.equal(keptIn(storage, 'project-1', 'a.md').content, bigA.content)
    assert.equal(keptIn(storage, 'project-1', 'b.md').content, 'v1\nb\n')
  })

  test(`a version written beside a replacement the bounds refuse never prunes that file’s only copy (${order.join(' then ')})`, t => {
    const storage = memoryStorage()
    const { keeper, bigA } = keptBigAndTiny(t, storage)
    const next = { 'a.md': draft('x'.repeat(MAX_KEPT_CHARS)), 'b.md': draft(`v1\n${'B'.repeat(250_000)}\n`) }
    keeper.note(Object.fromEntries(order.map(path => [path, next[path]])))
    keeper.flush()
    assert.equal(keptIn(storage, 'project-1', 'a.md').content, bigA.content)
    assert.equal(keptIn(storage, 'project-1', 'b.md').content, 'v1\nb\n')
  })
}

test('a version that fits beside a refused replacement’s reserved copy is written, and both are kept', t => {
  const storage = memoryStorage()
  const { keeper, bigA } = keptBigAndTiny(t, storage)
  const smallB = draft(`v1\n${'B'.repeat(150_000)}\n`)
  keeper.note({ 'a.md': draft('x'.repeat(MAX_KEPT_CHARS)), 'b.md': smallB })
  keeper.flush()
  assert.equal(keptIn(storage, 'project-1', 'a.md').content, bigA.content)
  assert.equal(keptIn(storage, 'project-1', 'b.md').content, smallB.content)
})

// A file renamed with its typing: the keeper is told before the typing is
// noted at the new path (ProjectFinder's followMove).
function renameWithTyping(keeper, from, to, typing, at = to) {
  keeper.move(from, to)
  keeper.note({ [at]: typing })
  keeper.flush()
}

test('a renamed file’s kept copy moves with it, and its new version replaces it once written', () => {
  const storage = memoryStorage()
  const keeper = keeperFor('project-1', storage)
  keeper.note({ 'a.md': draft('kept') })
  keeper.flush()
  renameWithTyping(keeper, 'a.md', 'b.md', draft('kept, and more'))
  assert.equal(keptIn(storage, 'project-1', 'a.md'), null)
  assert.equal(keptIn(storage, 'project-1', 'b.md').content, 'kept, and more')
  assert.equal(stored(storage).length, 1)
})

test('a rename whose new version the size bound refuses keeps the earlier copy, found at the new path, and another draft', () => {
  const storage = memoryStorage()
  const other = keeperFor('project-1', storage)
  other.note({ 'big.md': draft('o'.repeat(820_000)) })
  other.flush()
  const keeper = keeperFor('project-1', storage)
  keeper.note({ 'a.md': draft('k'.repeat(100_000)) })
  keeper.flush()
  renameWithTyping(keeper, 'a.md', 'b.md', draft('n'.repeat(240_000)))
  // Reopening the renamed file finds the copy kept before the rename.
  assert.equal(keptIn(storage, 'project-1', 'b.md').content, 'k'.repeat(100_000))
  assert.equal(keptIn(storage, 'project-1', 'a.md'), null)
  assert.equal(keptIn(storage, 'project-1', 'big.md').content, 'o'.repeat(820_000))
  const reopened = reopenFileDraft('project-1', 'b.md', { content: 'v1\n', revision: 'r1' }, { storage, session: 'signed-in' })
  assert.equal(reopened.reopened.content, 'k'.repeat(100_000))
})

test('a rename whose new version a full storage refuses keeps the earlier copy, found at the new path', () => {
  const storage = memoryStorage({ limit: 2_000 })
  const keeper = keeperFor('project-1', storage)
  keeper.note({ 'notes/a.md': draft('kept before') })
  keeper.flush()
  // A folder rename carries the file inside it.
  renameWithTyping(keeper, 'notes', 'docs', draft('x'.repeat(5_000)), 'docs/a.md')
  assert.equal(keptIn(storage, 'project-1', 'docs/a.md').content, 'kept before')
  assert.equal(keptIn(storage, 'project-1', 'notes/a.md'), null)
  // Once the typing at the new path is saved, the copy goes.
  keeper.note({})
  keeper.flush()
  assert.equal(stored(storage).length, 0)
})

test('a renamed file reopened from storage moves its reopened copy too', () => {
  const storage = memoryStorage()
  const before = keeperFor('project-1', storage)
  before.note({ 'a.md': draft('kept') })
  before.flush()
  const keeper = keeperFor('project-1', storage)
  keeper.adopt('a.md', reopenFileDraft('project-1', 'a.md', { content: 'v1\n', revision: 'r1' }, { storage, session: 'signed-in' }).kept)
  keeper.note({ 'a.md': draft('kept') })
  renameWithTyping(keeper, 'a.md', 'b.md', draft('x'.repeat(MAX_KEPT_CHARS)))
  assert.equal(keptIn(storage, 'project-1', 'b.md').content, 'kept')
  assert.equal(stored(storage).length, 1)
})

test('a rename at a full storage still carries the kept copy to a longer name, and leaves nothing under the old one', () => {
  const storage = memoryStorage()
  const keeper = keeperFor('project-1', storage)
  keeper.note({ 'a.md': draft('kept before') })
  keeper.flush()
  // Full to the last character: only a rewrite at the same size fits.
  storage.limit = storage.used()
  const longer = `notes/${'a-much-longer-name-'.repeat(20)}.md`
  renameWithTyping(keeper, 'a.md', longer, draft('x'.repeat(5_000)))
  assert.equal(keptIn(storage, 'project-1', longer).content, 'kept before')
  assert.equal(keptIn(storage, 'project-1', 'a.md'), null)
  // A new file at the old name, holding the same text, is offered nothing.
  assert.equal(reopenFileDraft('project-1', 'a.md', { content: 'v1\n', revision: 'r1' }, { storage, session: 'signed-in' }), null)
  const reopened = reopenFileDraft('project-1', longer, { content: 'v1\n', revision: 'r1' }, { storage, session: 'signed-in' })
  assert.equal(reopened.reopened.content, 'kept before')
})

test('chained moves of a file and its folder carry the kept copy each time, at a full storage too', () => {
  for (const full of [false, true]) {
    const storage = memoryStorage()
    const keeper = keeperFor('project-1', storage)
    keeper.note({ 'a.md': draft('kept before') })
    keeper.flush()
    if (full) storage.limit = storage.used()
    const nested = `deep/${'n'.repeat(400)}/a.md`
    keeper.move('a.md', nested)
    // An ordinary rename first, then a longer one, then the folder.
    keeper.move(nested, 'b.md')
    keeper.move('b.md', nested)
    keeper.move('deep', 'deeper')
    const final = nested.replace(/^deep\//, 'deeper/')
    assert.equal(keptIn(storage, 'project-1', final)?.content, 'kept before', full ? 'full storage' : 'room to spare')
    for (const earlier of ['a.md', nested, 'b.md']) assert.equal(keptIn(storage, 'project-1', earlier), null)
    assert.equal(stored(storage).length, 1)
  }
})

test('a rename past a record’s room is written when the storage has room; at a full storage the copy stays where it was, offered there only for a choice', () => {
  const longest = `deep/${'n'.repeat(PATH_ROOM + 100)}.md`
  const roomy = memoryStorage()
  const keeper = keeperFor('project-1', roomy)
  keeper.note({ 'a.md': draft('kept before') })
  keeper.flush()
  keeper.move('a.md', longest)
  assert.equal(keptIn(roomy, 'project-1', longest).content, 'kept before')
  assert.equal(keptIn(roomy, 'project-1', 'a.md'), null)

  const full = memoryStorage()
  const another = keeperFor('project-1', full)
  another.note({ 'a.md': draft('kept before') })
  another.flush()
  full.limit = full.used()
  another.move('a.md', longest)
  // Nothing is removed for a rename: the copy stays under its old name, and
  // a file there now (even with the same text) gets it back only to choose.
  assert.equal(keptIn(full, 'project-1', 'a.md').content, 'kept before')
  const { reopened } = reopenFileDraft('project-1', 'a.md', { content: 'v1\n', revision: 'r1' }, { storage: full, session: 'signed-in' })
  assert.equal(reopened.content, 'kept before')
  assert.deepEqual(reopened.changedElsewhere, { content: 'v1\n', revision: 'r1', reopened: true, restored: true })
})

test('a folder moved before its kept drafts were reopened takes them along', () => {
  const storage = memoryStorage()
  const earlier = keeperFor('project-1', storage)
  earlier.note({ 'notes/a.md': draft('a kept'), 'notes/b.md': draft('b kept'), 'other.md': draft('other kept') })
  earlier.flush()
  // Another visit, which reopened none of them, sees the folder move.
  const keeper = keeperFor('project-1', storage)
  keeper.move('notes', 'docs')
  assert.equal(keptIn(storage, 'project-1', 'docs/a.md').content, 'a kept')
  assert.equal(keptIn(storage, 'project-1', 'docs/b.md').content, 'b kept')
  assert.equal(keptIn(storage, 'project-1', 'notes/a.md'), null)
  assert.equal(keptIn(storage, 'project-1', 'other.md').content, 'other kept')
  // Another project's drafts at the same path stay where they are.
  const elsewhere = keeperFor('project-2', storage)
  elsewhere.note({ 'notes/a.md': draft('elsewhere') })
  elsewhere.flush()
  keeper.move('notes', 'docs2')
  assert.equal(keptIn(storage, 'project-2', 'notes/a.md').content, 'elsewhere')
})
