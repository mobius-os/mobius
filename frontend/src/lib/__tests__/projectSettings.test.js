import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { ProjectSettingsCard } = await vite.ssrLoadModule('/src/components/Projects/ProjectSettings.jsx')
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

test('settings list General, People, Version control and Activity for the project owner, and no sharing on a live copy', () => {
  const owner = render(card())
  for (const name of ['General', 'People', 'Version control', 'Activity']) {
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

test('People lists everyone with access, with a role picker for members and invitations as editors', () => {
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
  assert.match(markup, /Sam<\/strong><small>Joined [^<]+<\/small>[^]*aria-label="Role for Sam"[^]*<option value="viewer" selected="">Viewer<\/option>/)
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

test('the project sidebar has no Project section; Settings opens from an icon beside its name', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.chats(PROJECT.id), [])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectWorkspace, { project: PROJECT })))
  assert.doesNotMatch(markup, /project-nav__group" aria-label="Project"/)
  assert.doesNotMatch(markup, /drawer__item-text">(Share|Activity|Settings)</)
  const header = markup.match(/<div class="project-nav__header">[^]*?<div class="project-nav__scroll">/)?.[0] || ''
  assert.match(header, /<div class="project-nav__name">[^]*?<button type="button" class="project-nav__icon project-nav__settings" aria-label="Project settings"[^>]*aria-haspopup="dialog"/)
})

test('a member of a remote project gets the settings icon too, and its window holds only Activity', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const remote = { ...PROJECT, id: 'remote-invite-1' }
  client.setQueryData(guestChatsKey(remote.id), [])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectWorkspace, { project: remote, membership: { role: 'editor', ownerHandle: 'sam', members: [] } })))
  assert.match(markup, /project-nav__settings/)
  assert.doesNotMatch(markup, /drawer__item-text">Share</)
  const membership = { role: 'editor', members: [{ id: 'm1', display_name: 'Ana', role: 'editor', online: true, you: true }] }
  const view = render(card({ project: remote, membership, section: 'activity' }))
  assert.match(view, /<span>Activity<\/span>/)
  assert.doesNotMatch(view, /<span>(General|People|Version control)<\/span>/)
  assert.match(view, /Ana · You/)
})
