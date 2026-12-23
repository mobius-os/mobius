import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { ProjectSettingsCard, escapeClosesSettings, dismissSettingsFromHistory } = await vite.ssrLoadModule('/src/components/Projects/ProjectSettings.jsx')
const { InviteResult } = await vite.ssrLoadModule('/src/components/Projects/ProjectCollaborationPanel.jsx')
const { projectQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
const { guestChatsKey } = await vite.ssrLoadModule('/src/lib/projectGuestChats.js')
const { default: ProjectWorkspace } = await vite.ssrLoadModule('/src/components/Projects/ProjectWorkspace.jsx')

after(() => vite.close())

const PROJECT = { id: 'project-1', name: 'Research notes', project_type: 'blank', chats: [] }

function render(element, seed = []) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  for (const [key, value] of seed) client.setQueryData(key, value)
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client }, element))
}

const card = props => React.createElement(ProjectSettingsCard, { project: PROJECT, onSection() {}, onClose() {}, ...props })

test('settings list General, Knowledge, People and Version control for the project owner, and no sharing on a live copy', () => {
  const owner = render(card())
  for (const name of ['General', 'Knowledge', 'People', 'Version control']) {
    assert.doesNotMatch(owner, /<span>Activity<\/span>/)
    assert.match(owner, new RegExp(`project-settings__nav-item"[^>]*><svg[^]*?<span>${name}</span>`))
  }
  const copy = render(card({ canShare: false }))
  assert.match(copy, /<span>General<\/span>/)
  assert.doesNotMatch(copy, /<span>People<\/span>|<span>Version control<\/span>/)
})

test('General renames in place and offers Delete in a danger zone only when deleting is possible', () => {
  const withDelete = render(card({ onRename() {}, onDelete() {} }))
  assert.match(withDelete, /<span>Name<\/span><input[^>]*value="Research notes"/)
  assert.match(withDelete, /Danger zone[^]*Delete project[^]*recover it for 7 days[^]*>Delete</)
  assert.doesNotMatch(render(card({ onRename() {} })), /Danger zone/)
})

test('an unknown section falls back to General', () => {
  assert.match(render(card({ section: 'missing' })), /<h2>General<\/h2>/)
})

test('People lists everyone with access: the owner, and members with no role to pick', () => {
  const markup = render(card({ section: 'people' }), [[['projects', 'collaboration', PROJECT.id], {
    role: 'owner',
    members: [
      { id: 'owner', display_name: 'Owner', role: 'owner', online: true, you: true },
      { id: 'm1', display_name: 'Sam', role: 'viewer', online: false, joined_at: '2026-11-02T10:00:00Z' },
    ],
    invites: [{ id: 'i1', invitee_name: null, role: 'editor' }],
  }]])
  assert.match(markup, /aria-label="Their Möbius @handle"/)
  assert.match(markup, /Owner<em>You<\/em>[^]*share-people__role">Owner</)
  assert.match(markup, /Sam<\/strong><small>Joined [^<]+<\/small>[^]*share-people__role">Member</)
  assert.doesNotMatch(markup, /Role for Sam|<select/)
  assert.match(markup, /Invite link<\/strong><small>Not joined yet[^]*Pending/)
  assert.match(markup, /Other ways to share[^]*Create an invite link[^]*Send a copy[^]*Work together with GitHub/)
})

test('a sent invite confirms delivery, but an unconfirmed one warns and points at Pending instead', () => {
  const confirmed = render(React.createElement(InviteResult, { sentInvite: { handle: 'sam', delivery: 'delivered' } }))
  assert.match(confirmed, /share-note--ok[^]*Invitation sent to @sam/)
  const unconfirmed = render(React.createElement(InviteResult, { sentInvite: { handle: 'sam', delivery: 'unconfirmed' } }))
  assert.match(unconfirmed, /Couldn’t confirm @sam received it[^]*Pending/)
  assert.doesNotMatch(unconfirmed, /share-note--ok/)
})

const navRow = (label, attrs = '') => new RegExp(`<button type="button" class="drawer__item project-nav__row"${attrs}>[^]*?<span class="drawer__item-text">${label}</span>`)

test('the project sidebar has no Project section; Settings is its bottom row, as in the Möbius sidebar', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectWorkspace, { project: PROJECT })))
  assert.doesNotMatch(markup, /project-nav__group" aria-label="Project"/)
  assert.doesNotMatch(markup, /drawer__item-text">(Share|Activity)</)
  assert.match(markup, /<div class="drawer__group drawer__group--bottom"><button type="button" class="drawer__item drawer__item--settings project-nav__settings" aria-label="Project settings" aria-haspopup="dialog">[^]*?drawer__item-text">Settings<\/span>/)
  const header = markup.match(/<div class="project-nav__header">[^]*?<div class="project-nav__scroll">/)?.[0] || ''
  assert.doesNotMatch(header, /project-nav__settings/)
})

test('a member gets the settings icon too, and its window holds Knowledge and a read-only People list', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const remote = { ...PROJECT, id: 'remote-invite-1' }
  client.setQueryData(guestChatsKey(remote.id), [])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectWorkspace, { project: remote, membership: { role: 'editor', ownerName: '@sam', members: [] } })))
  assert.match(markup, /project-nav__settings/)
  assert.doesNotMatch(markup, /drawer__item-text">Share</)
  const membership = { role: 'editor', members: [{ id: 'm1', display_name: 'Ana', role: 'editor', online: true, you: true }] }
  const view = render(card({ project: remote, membership, section: 'people' }))
  assert.match(view, /<span>Knowledge<\/span>/)
  assert.match(view, /<span>People<\/span>/)
  assert.doesNotMatch(view, /<span>(General|Activity|Version control)<\/span>/)
  assert.match(view, /Ana · You/)
})

test('People offers a link member Leave, by name, and no one else', () => {
  const remote = { ...PROJECT, id: 'remote-project-1' }
  const membership = { role: 'editor', members: [{ id: 'm1', display_name: 'Ana', role: 'editor', online: true, you: true }] }
  const guest = render(card({ project: remote, membership, section: 'people', onLeave() {} }))
  assert.match(guest, /Leave project/)
  assert.match(guest, /You’ll need a new invitation to come back/)
  assert.match(render(card({ project: remote, membership: { role: 'editor', members: [] }, section: 'people', onLeave() {} })), /Only you so far\.[\s\S]*Leave project/)
  assert.doesNotMatch(render(card({ project: remote, membership, section: 'people' })), /Leave project/)
  assert.doesNotMatch(render(card({ section: 'people' })), /Leave project/)
})

test('Escape inside any text box stays with the box instead of closing the window', () => {
  // The window asks the key's target whether it sits in a text box.
  const target = inTextBox => ({ closest: selector => {
    assert.match(selector, /textarea/)
    assert.match(selector, /input:not\(\[type="checkbox"\]\)/)
    return inTextBox ? {} : null
  } })
  assert.equal(escapeClosesSettings(target(true)), false)
  assert.equal(escapeClosesSettings(target(false)), true)
  assert.equal(escapeClosesSettings(null), true)
})

const KNOWLEDGE = {
  paths: { instructions: 'AGENTS.md', memory: '.mobius/memory.md', skills: '.mobius/skills' },
  instructions: { path: 'AGENTS.md' }, skills: [], review_pending: false,
}

test('Knowledge has no lock: the instructions are edited like any other file', () => {
  const markup = render(card({ section: 'knowledge' }), [[['projects', 'knowledge', PROJECT.id], KNOWLEDGE]])
  assert.match(markup, />Instructions</)
  assert.doesNotMatch(markup, /Lock instructions|approv/i)
})

test('Back closes the settings window at once only when nothing is unsaved', async () => {
  const calls = []
  const steps = { closeNow: () => calls.push('close'), keepOpen: () => calls.push('keep'), closeAfterDiscard: () => calls.push('discarded') }
  await dismissSettingsFromHistory(null, steps)
  await dismissSettingsFromHistory({ hasUnsaved: () => false, confirm: async () => assert.fail('nothing to ask') }, steps)
  assert.deepEqual(calls, ['close', 'close'])
})

test('Back with unsaved Knowledge keeps the window and asks; Cancel keeps the edits, Discard closes', async () => {
  const run = async answer => {
    const calls = []
    const asked = []
    const result = await dismissSettingsFromHistory({ hasUnsaved: () => true, confirm: async () => { asked.push(true); return answer } }, {
      closeNow: () => calls.push('close'), keepOpen: () => calls.push('keep'), closeAfterDiscard: () => calls.push('discarded'),
    })
    return { calls, asked: asked.length, result }
  }
  assert.deepEqual(await run(false), { calls: ['keep'], asked: 1, result: false })
  assert.deepEqual(await run(true), { calls: ['keep', 'discarded'], asked: 1, result: true })
})
