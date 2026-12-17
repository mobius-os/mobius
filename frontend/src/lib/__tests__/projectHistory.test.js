// A project's History as a list of changes (lib/projectHistory.js,
// ProjectHistory.jsx): rows that say who did what and when, a file's own
// changes behind a removable chip, one change opened with each file's diff,
// and Undo, which asks first, undoes only what can go back and never writes
// over a file changed since.
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import {
  changeSentence, changeSpan, changeWhat, followProjectChanges, groupByDay, historyDay, historyViewer, undoChange, undoQuestion,
  whoName,
} from '../projectHistory.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { HistoryList, HistoryChange, historyChangeQuery, historyListQuery } = await vite.ssrLoadModule('/src/components/Projects/ProjectHistory.jsx')
const { default: ProjectNav } = await vite.ssrLoadModule('/src/components/Projects/ProjectNav.jsx')
const { default: ConfirmDialog } = await vite.ssrLoadModule('/src/components/ui/ConfirmDialog.jsx')
after(() => vite.close())

// Local wall-clock times, so day labels and times read the same in any zone.
const NOW = new Date(2026, 11, 17, 12, 30).getTime()
const at = (day, hour, minute) => new Date(2026, 11, day, hour, minute).toISOString()
const REV = n => String(n).repeat(64).slice(0, 64)

const MEMBERS = [
  { id: 'owner', display_name: 'Mia', role: 'owner', you: true },
  { id: 7, display_name: 'Ana', role: 'editor', you: false },
  { id: 8, display_name: 'Ben', role: 'viewer', you: false },
]
const OWNER = historyViewer(MEMBERS)
const ANA = historyViewer(MEMBERS.map(person => ({ ...person, you: person.id === 7 })), { member: true })

const entry = fields => ({
  id: 1, actor_key: 'owner', display_name: 'Mia', agent_of: null, first_at: at(17, 9, 20), last_at: at(17, 9, 20),
  undo_of: null, undid: null, file_count: 1, path: 'pricing.md', prior_path: null, status: 'modified', folder: false,
  ...fields,
})
const AGENT_RUN = entry({
  id: 4, actor_key: 'member:7', display_name: 'Ana', agent_of: 'member:7', file_count: 4, status: null,
})
const TYPING = entry({ id: 21, actor_key: 'member:7', display_name: 'Ana', first_at: at(17, 12, 9), last_at: at(17, 12, 18) })

test('a change says who made it: you, a person, your agent or theirs', () => {
  assert.equal(whoName(entry({}), OWNER), 'You')
  assert.equal(whoName(entry({}), ANA), 'Mia', 'a member sees the owner by name')
  assert.equal(whoName(AGENT_RUN, OWNER), 'Ana’s agent', 'a member’s agent is told apart from the member')
  assert.equal(whoName(AGENT_RUN, ANA), 'Your agent')
  const ownerAgent = entry({ actor_key: 'agent:c1', display_name: 'an agent of the owner', agent_of: 'owner' })
  assert.equal(whoName(ownerAgent, OWNER), 'Your agent')
  assert.equal(whoName(ownerAgent, ANA), 'Mia’s agent', 'never the owner’s unshared chat title')
  assert.equal(whoName(entry({ actor_key: 'member:9', display_name: 'Former member' }), OWNER), 'Former member')
})

test('each row is one sentence: an edit, a step of many files, a delete, an undo', () => {
  assert.equal(changeSentence(entry({}), OWNER), 'You edited pricing.md')
  assert.equal(changeSentence(AGENT_RUN, OWNER), 'Ana’s agent changed 4 files')
  assert.equal(changeWhat(entry({ path: 'notes/old-ideas.md', status: 'deleted' }), OWNER), 'deleted old-ideas.md')
  assert.equal(changeWhat(entry({ status: 'added', path: 'faq.md' }), OWNER), 'added faq.md')
  assert.equal(changeWhat(entry({ status: 'renamed', prior_path: 'a.md', path: 'b.md' }), OWNER), 'renamed a.md to b.md')
  assert.equal(changeWhat(entry({ folder: true, status: 'deleted', path: 'notes', file_count: 3 }), OWNER), 'deleted the folder notes')
  const undoDelete = entry({ undo_of: 8, undid: { actor_key: 'member:8', display_name: 'Ben', agent_of: null }, path: 'notes/old-ideas.md', status: 'added' })
  assert.equal(changeSentence(undoDelete, OWNER), 'You restored old-ideas.md')
  const undoRun = entry({ undo_of: 4, undid: { actor_key: 'agent:c1', display_name: 'x', agent_of: 'owner' }, file_count: 3, status: null })
  assert.equal(changeSentence(undoRun, OWNER), 'You undid your agent’s change')
  assert.equal(changeSentence(undoRun, ANA), 'Mia undid Mia’s agent’s change')
})

test('typing that went on for a while shows its span; rows group under their day', () => {
  assert.equal(changeSpan(TYPING), '12:09–12:18')
  assert.equal(changeSpan(entry({})), '09:20')
  assert.equal(historyDay(at(17, 1, 0), NOW), 'Today')
  assert.equal(historyDay(at(16, 23, 0), NOW), 'Yesterday')
  assert.equal(historyDay(at(15, 9, 0), NOW), '15 December')
  assert.equal(historyDay(new Date(2025, 0, 3).toISOString(), NOW), '3 January 2025')
  const groups = groupByDay([TYPING, AGENT_RUN, entry({ id: 2, last_at: at(16, 15, 20) })], NOW)
  assert.deepEqual(groups.map(group => [group.day, group.entries.map(row => row.id)]), [['Today', [21, 4]], ['Yesterday', [2]]])
})

const file = fields => ({
  path: 'pricing.md', prior_path: null, status: 'modified', folder: false, before_revision: REV(1),
  after_revision: REV(2), kept: true, changed_since: null, undoable: true,
  patch: 'diff --git a/pricing.md b/pricing.md\n--- a/pricing.md\n+++ b/pricing.md\n@@ -1,2 +1,2 @@\n # Pricing\n-Pick a plan.\n+Three plans.\n',
  additions: 1, deletions: 1, binary: false, truncated: false,
  ...fields,
})
const RUN_CHANGE = {
  ...AGENT_RUN,
  files: [
    file({}),
    file({ path: 'faq.md', after_revision: REV(3), undoable: false, changed_since: { actor_key: 'member:8', display_name: 'Ben', agent_of: null, entry_id: 9, at: at(17, 10, 42) } }),
    file({ path: 'notes/research.md', status: 'added', before_revision: null, after_revision: REV(4), patch: '', additions: 0, deletions: 0 }),
  ],
}

test('the confirmation says what goes back, and names a file changed since that stays', () => {
  const all = undoQuestion({ ...AGENT_RUN, files: [file({}), file({ path: 'faq.md' })] }, OWNER)
  assert.deepEqual(all, {
    title: 'Undo Ana’s agent’s change to 2 files?',
    message: 'Both files go back to how they were before 09:20.',
    confirmLabel: 'Undo',
  })
  const partial = undoQuestion(RUN_CHANGE, OWNER)
  assert.equal(partial.title, 'Undo Ana’s agent’s change to 3 files?')
  assert.equal(partial.message, 'faq.md (Ben, 10:42) changed since and stays as it is. The other 2 files go back to how they were before 09:20.')
  assert.equal(partial.confirmLabel, 'Undo 2 files')
  const deleted = undoQuestion({ ...entry({ actor_key: 'member:8', display_name: 'Ben', status: 'deleted' }), files: [file({ path: 'notes/old-ideas.md', status: 'deleted', after_revision: null })] }, OWNER)
  assert.equal(deleted.title, 'Undo Ben’s change to old-ideas.md?')
  assert.equal(deleted.message, 'old-ideas.md comes back as it was.')
  const none = undoQuestion({ ...RUN_CHANGE, files: [RUN_CHANGE.files[1]] }, OWNER)
  assert.deepEqual(none, { title: 'This change can’t be undone', message: 'faq.md (Ben, 10:42) changed since.', confirmLabel: null })
  const folder = status => undoQuestion({ ...entry({ folder: true, status }), files: [file({ path: 'notes', folder: true, status, undoable: false })] }, OWNER)
  assert.equal(folder('renamed').message, 'A folder’s new name stays: rename it back in Files.')
  assert.equal(folder('deleted').message, 'Nothing in this folder was kept, so it can’t come back.', 'a delete is not called a rename')
})

test('a burst of file changes reads History again once, after it settles', async () => {
  const target = new EventTarget()
  const announce = projectId => target.dispatchEvent(Object.assign(new Event('mobius:project-change'), { detail: { projectId } }))
  let reads = 0
  const stop = followProjectChanges(target, 'p1', () => { reads += 1 }, { wait: 5 })
  for (let index = 0; index < 30; index += 1) announce('p1')
  announce('p2')
  assert.equal(reads, 0, 'not once per file')
  await new Promise(resolve => setTimeout(resolve, 20))
  assert.equal(reads, 1)
  announce('p1')
  await new Promise(resolve => setTimeout(resolve, 20))
  assert.equal(reads, 2, 'a later change reads again')
  announce('p1')
  stop()
  await new Promise(resolve => setTimeout(resolve, 20))
  assert.equal(reads, 2, 'nothing after it stops following')
})

test('undo asks first and sends nothing when cancelled', async () => {
  let sent = 0
  const outcome = await undoChange({ change: RUN_CHANGE, viewer: OWNER, confirm: async () => false, send: async () => { sent += 1 } })
  assert.deepEqual(outcome, { status: 'cancelled' })
  assert.equal(sent, 0)
})

test('undo sends only the files that can go back, each with what the change left', async () => {
  const bodies = []
  const outcome = await undoChange({
    change: RUN_CHANGE,
    viewer: OWNER,
    confirm: async () => true,
    send: async body => { bodies.push(body); return { ok: true, entry_id: 30, paths: ['pricing.md', 'notes/research.md'] } },
  })
  assert.deepEqual(bodies, [{
    paths: ['pricing.md', 'notes/research.md'],
    expected: { 'pricing.md': REV(2), 'notes/research.md': REV(4) },
  }])
  assert.deepEqual(outcome, { status: 'undone', entryId: 30, paths: ['pricing.md', 'notes/research.md'] })
})

test('a file changed before the undo landed undoes nothing and is named; other failures throw', async () => {
  const refuse = detail => async () => { throw Object.assign(new Error('409'), { code: detail.code, detail }) }
  const confirm = async () => true
  assert.deepEqual(
    await undoChange({ change: RUN_CHANGE, viewer: OWNER, confirm, send: refuse({ code: 'file_revision_conflict', path: 'pricing.md' }) }),
    { status: 'changed', path: 'pricing.md' },
  )
  assert.deepEqual(
    await undoChange({ change: RUN_CHANGE, viewer: OWNER, confirm, send: refuse({ code: 'changed_since', paths: ['notes/research.md'] }) }),
    { status: 'changed', path: 'notes/research.md' },
  )
  await assert.rejects(
    undoChange({ change: RUN_CHANGE, viewer: OWNER, confirm, send: async () => { throw new Error('offline') } }),
    /offline/,
  )
})

test('a change nothing of which can go back only says why, with OK, and sends nothing', async () => {
  const asked = []
  let sent = 0
  const outcome = await undoChange({
    change: { ...RUN_CHANGE, files: [RUN_CHANGE.files[1]] },
    viewer: OWNER,
    confirm: async question => { asked.push(question); return true },
    send: async () => { sent += 1 },
  })
  assert.deepEqual(outcome, { status: 'cancelled' })
  assert.equal(sent, 0)
  assert.equal(asked[0].confirmLabel, null)
  assert.equal(asked[0].cancelLabel, 'OK')
  const markup = renderToStaticMarkup(React.createElement(ConfirmDialog, { ...asked[0], onAnswer() {} }))
  assert.match(markup, /<button type="button" class="confirm-dialog__button confirm-dialog__button--primary">OK<\/button><\/div>/)
  assert.equal(markup.match(/<button/g).length, 1, 'one button: there is nothing to confirm')
})

function render(element, seed = () => {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  seed(client)
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client }, element))
}
const seedList = (entries, { path = null, truncated = false } = {}) => client => {
  client.setQueryData(historyListQuery('p1', path).queryKey, { pages: [{ entries, truncated }], pageParams: [0] })
}

test('History lists the project’s changes newest first under their day, the open one marked', () => {
  const markup = render(React.createElement(HistoryList, {
    projectId: 'p1', viewer: OWNER, selectedId: 4, now: NOW, onOpen() {}, onShowAll() {},
  }), seedList([TYPING, AGENT_RUN, entry({ id: 2, last_at: at(16, 15, 20), first_at: at(16, 15, 6) })], { truncated: true }))
  assert.match(markup, /<h3 class="drawer__label">Today<\/h3>/)
  assert.match(markup, /<h3 class="drawer__label">Yesterday<\/h3>/)
  assert.match(markup, /class="drawer__item project-nav__row"[^>]*aria-label="Ana edited pricing.md, Today 12:09–12:18"><span class="drawer__item-text">Ana edited pricing.md<\/span><span class="drawer__item-count">12:18<\/span>/)
  assert.match(markup, /class="drawer__item project-nav__row drawer__item--active" aria-current="true"[^>]*><span class="drawer__item-text">Ana’s agent changed 4 files<\/span><span class="drawer__item-count">09:20<\/span>/)
  assert.match(markup, />You edited pricing.md</)
  assert.match(markup, />Show more</, 'a longer History pages on')
  assert.doesNotMatch(markup, /project-new__chip/, 'the whole project: no file chip')
})

test('a file’s History is the same list behind a chip that shows all files again', () => {
  const markup = render(React.createElement(HistoryList, {
    projectId: 'p1', path: 'docs/pricing.md', viewer: ANA, now: NOW, onOpen() {}, onShowAll() {},
  }), seedList([TYPING], { path: 'docs/pricing.md' }))
  assert.match(markup, /<span class="project-new__chip" title="docs\/pricing.md"><span>pricing.md<\/span><button type="button" aria-label="Only pricing.md. Show all files">/)
  assert.match(markup, />You edited pricing.md</, 'Ana sees her own typing as hers')
  assert.doesNotMatch(markup, />Show more</)
  const empty = render(React.createElement(HistoryList, {
    projectId: 'p1', path: 'docs/pricing.md', viewer: ANA, now: NOW, onOpen() {}, onShowAll() {},
  }), seedList([], { path: 'docs/pricing.md' }))
  assert.match(empty, /Changes to pricing.md show here\./)
})

const seedChange = change => client => client.setQueryData(historyChangeQuery('p1', change.id).queryKey, change)

test('an opened change shows every file it touched with its diff, and Undo for an editor', () => {
  const markup = render(React.createElement(HistoryChange, {
    projectId: 'p1', entryId: 4, viewer: OWNER, canEdit: true, now: NOW, onUndone() {},
  }), seedChange(RUN_CHANGE))
  assert.match(markup, /<header class="project-finder__pane-head"><div class="project-finder__pane-title"><strong>Ana’s agent changed 4 files<\/strong><small>Today 09:20<\/small><\/div>/)
  assert.match(markup, /aria-label="2 additions and 2 deletions"/, 'the change’s line counts beside its headline')
  assert.match(markup, /<button type="button" class="project-history__undo">Undo this change<\/button>/)
  assert.match(markup, /<section class="project-history__file" aria-label="faq.md">/)
  assert.match(markup, /project-finder__git-badge--added" title="Added">A</)
  assert.match(markup, /class="project-split-diff__head"><span>Before<\/span><span>After<\/span>/, 'side by side on a wide screen')
  assert.match(markup, /class="project-split-diff__text project-split-diff--del">/)
  assert.doesNotMatch(markup, /project-finder__conflict/)
})

test('on a phone the change is its own screen: a shorter headline and inline diffs', () => {
  const markup = render(React.createElement(HistoryChange, {
    projectId: 'p1', entryId: 4, viewer: OWNER, canEdit: true, compact: true, now: NOW, onUndone() {},
  }), seedChange(RUN_CHANGE))
  assert.match(markup, /<strong>Changed 4 files<\/strong>/)
  assert.match(markup, /class="diff-view__line diff-view__line--del"/)
  assert.doesNotMatch(markup, /project-split-diff/)
  assert.doesNotMatch(markup, /aria-label="2 additions/)
})

test('someone who can only view sees the same change without Undo', () => {
  const markup = render(React.createElement(HistoryChange, {
    projectId: 'p1', entryId: 4, viewer: ANA, canEdit: false, now: NOW, onUndone() {},
  }), seedChange(RUN_CHANGE))
  assert.match(markup, /<strong>Your agent changed 4 files<\/strong>/)
  assert.doesNotMatch(markup, /Undo this change/)
})

test('History is the bottom row of the sidebar’s Files level', () => {
  const markup = renderToStaticMarkup(React.createElement(ProjectNav, {
    project: { id: 'p1', name: 'Spring launch' },
    title: 'Spring launch',
    items: [],
    inside: true,
    sub: {
      title: 'Files',
      onBack() {},
      content: React.createElement('div', { className: 'project-nav__files' }),
      footer: React.createElement('button', { type: 'button', className: 'drawer__item project-nav__row' }, 'History'),
    },
  }))
  const level = markup.slice(markup.indexOf('project-nav__level--in'))
  assert.match(level, /<div class="project-nav__sub"><div class="project-nav__files"><\/div><\/div><div class="drawer__group drawer__group--bottom"><button type="button" class="drawer__item project-nav__row">History<\/button><\/div>/)
})
