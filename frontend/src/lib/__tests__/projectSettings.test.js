/* A project's Settings: one page in the project's own tab, built from
   Möbius's Settings parts. Its list opens each thing's own page, text not
   saved yet survives moving between them, and closing the tab asks first. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import React, { act } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { h, mount, click, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ProjectSettings, confirmDiscard, settingsMayClose } = await vite.ssrLoadModule('/src/components/Projects/ProjectSettings.jsx')
const { InviteResult } = await vite.ssrLoadModule('/src/components/Projects/ProjectCollaborationPanel.jsx')
const { projectQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
const { guestChatsKey } = await vite.ssrLoadModule('/src/lib/projectGuestChats.js')
const { forgetDrafts, projectDraftStore } = await vite.ssrLoadModule('/src/lib/projectDraftStore.js')
const { default: ProjectWorkspace } = await vite.ssrLoadModule('/src/components/Projects/ProjectWorkspace.jsx')

afterEach(unmountAll)
after(() => vite.close())

const PROJECT = { id: 'project-1', name: 'Research notes', project_type: 'blank', chats: [] }
const KNOWLEDGE = {
  paths: { instructions: 'AGENTS.md', memory: '.mobius/memory.md', skills: '.mobius/skills' },
  instructions: { path: 'AGENTS.md' }, skills: [{ path: '.mobius/skills/deploy/SKILL.md', name: 'deploy', description: 'Ship it.' }], review_pending: false,
}
const FILES = [
  [['projects', 'knowledge', PROJECT.id], KNOWLEDGE],
  [['projects', 'knowledge-file', PROJECT.id, 'AGENTS.md'], { content: 'Be kind.', revision: 'r1' }],
  [['projects', 'knowledge-file', PROJECT.id, '.mobius/memory.md'], { content: 'We chose blue.', revision: 'm1' }],
]

function clientWith(seed = []) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity, refetchInterval: false } } })
  for (const [key, value] of seed) client.setQueryData(key, value)
  return client
}
function render(element, seed = []) {
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client: clientWith(seed) }, element))
}

const page = props => React.createElement(ProjectSettings, { project: PROJECT, onSection() {}, ...props })
const row = name => new RegExp(`<button type="button" class="settings-item settings-item--icon-row"[^>]*>[^]*?settings-item__title">${name}</span>`)

test('the list opens Instructions, Memory, Skills, People and GitHub for the owner, and no sharing on a live copy', () => {
  const owner = render(page())
  assert.match(owner, /<h1 class="settings__title">Settings<\/h1>/)
  for (const name of ['Instructions', 'Memory', 'Skills', 'People', 'History and GitHub']) assert.match(owner, row(name))
  const copy = render(page({ canShare: false }))
  assert.match(copy, row('Instructions'))
  assert.doesNotMatch(copy, /settings-item__title">(People|History and GitHub)</)
})

test('the name changes under its own row, and Delete shows only when deleting is possible', () => {
  const markup = render(page({ onRename() {}, onDelete() {} }))
  assert.match(markup, /aria-expanded="false"[^]*?settings-item__title">Name<\/span><span class="settings-item__sub">Research notes</)
  assert.match(markup, /Danger zone[^]*Delete project[^]*recover it for 7 days[^]*>Delete</)
  assert.doesNotMatch(render(page({ onRename() {} })), /Danger zone/)
})

test('an unknown page, or one this person may not open, shows the list', () => {
  assert.match(render(page({ section: 'missing' })), /settings__title">Settings</)
  assert.match(render(page({ section: 'version-control', canShare: false })), /settings__title">Settings</)
})

test('People lists everyone with access: the owner, and members with no role to pick', () => {
  const markup = render(page({ section: 'people' }), [[['projects', 'collaboration', PROJECT.id], {
    role: 'owner',
    members: [
      { id: 'owner', display_name: 'Owner', role: 'owner', online: true, you: true },
      { id: 'm1', display_name: 'Sam', role: 'viewer', online: false, joined_at: '2026-11-02T10:00:00Z' },
    ],
    invites: [{ id: 'i1', invitee_name: null, role: 'editor' }],
  }]])
  assert.match(markup, /aria-label="Their Möbius @handle"/)
  assert.match(markup, /<span>Owner<\/span><em>You<\/em>[^]*share-people__role">Owner</)
  assert.match(markup, /Sam<\/span><\/strong><small>Joined [^<]+<\/small>[^]*share-people__role">Member</)
  assert.doesNotMatch(markup, /Role for Sam|<select/)
  assert.match(markup, /Invite link<\/span><\/strong><small>Not joined yet[^]*Pending/)
  assert.match(markup, /Other ways to share[^]*Create an invite link[^]*Send a copy[^]*Work together with GitHub/)
})

test('People says what sharing does to agents before anyone joins, and not after', () => {
  const people = confined => render(page({ section: 'people' }), [[['projects', 'collaboration', PROJECT.id], {
    role: 'owner', confined, invites: [],
    members: [{ id: 'owner', display_name: 'Owner', role: 'owner', online: true, you: true }],
  }]])
  assert.match(people(false), /no longer see earlier messages/)
  assert.doesNotMatch(people(true), /no longer see earlier messages/)
})

test('People offers a new link only to someone who joined by link, and shows theirs as theirs until it is used', () => {
  const people = (memberInvite = []) => render(page({ section: 'people' }), [[['projects', 'collaboration', PROJECT.id], {
    role: 'owner',
    members: [
      { id: 'owner', display_name: 'Owner', role: 'owner', online: true, you: true },
      { id: 'm1', display_name: 'Sam', role: 'maintainer', by_link: true },
      { id: 'm2', display_name: '@ana', role: 'maintainer', by_link: false },
    ],
    invites: memberInvite,
  }]])
  assert.deepEqual(people().match(/Make a new link for [^"]+/g), ['Make a new link for Sam'])
  assert.doesNotMatch(people(), /hasn’t been used yet/)
  const waiting = people([{ id: 'i2', invitee_name: 'Sam', member_id: 'm1', role: 'maintainer' }])
  assert.match(waiting, /The new link you made for Sam hasn’t been used yet\. Making another one stops it from working\.[^]*aria-label="Cancel the new link for Sam"/)
  assert.doesNotMatch(waiting, /Not joined yet/) // Sam is in the project already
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
  assert.match(markup, /<div class="drawer__group drawer__group--bottom"><button type="button" class="drawer__item drawer__item--settings project-nav__settings" aria-label="Project settings">[^]*?drawer__item-text">Settings<\/span>/)
  const header = markup.match(/<div class="project-nav__header">[^]*?<div class="project-nav__scroll">/)?.[0] || ''
  assert.doesNotMatch(header, /project-nav__settings/)
})

test('a member gets Settings too, with what agents know and a read-only People page', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const remote = { ...PROJECT, id: 'remote-invite-1' }
  client.setQueryData(guestChatsKey(remote.id), [])
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectWorkspace, { project: remote, membership: { role: 'editor', ownerName: '@sam', members: [] } })))
  assert.match(markup, /project-nav__settings/)
  assert.doesNotMatch(markup, /drawer__item-text">Share</)
  const membership = { role: 'editor', members: [{ id: 'm1', display_name: 'Ana', role: 'editor', online: true, you: true }] }
  const list = render(page({ project: remote, membership }))
  assert.match(list, row('Instructions'))
  assert.match(list, row('People'))
  assert.doesNotMatch(list, /settings-item__title">(Name|History and GitHub|Delete project)</)
  assert.match(render(page({ project: remote, membership, section: 'people' })), /<span>Ana<\/span><em>You<\/em>/)
})

test('People offers a link member Leave, by name, and no one else', () => {
  const remote = { ...PROJECT, id: 'remote-project-1' }
  const membership = { role: 'editor', members: [{ id: 'm1', display_name: 'Ana', role: 'editor', online: true, you: true }] }
  const guest = render(page({ project: remote, membership, section: 'people', onLeave() {} }))
  assert.match(guest, /Leave project/)
  assert.match(guest, /You’ll need a new invitation to come back/)
  assert.match(render(page({ project: remote, membership: { role: 'editor', members: [] }, section: 'people', onLeave() {} })), /Only you so far\.[\s\S]*Leave project/)
  assert.doesNotMatch(render(page({ project: remote, membership, section: 'people' })), /Leave project/)
  assert.doesNotMatch(render(page({ section: 'people' })), /Leave project/)
})

test('the instructions are edited like any other file: no lock', () => {
  const markup = render(page({ section: 'instructions' }), FILES)
  // The page's own icon stands beside its name.
  assert.match(markup, /settings-subhead__title"><span class="settings-subhead__logo"[^]*?<\/svg><\/span>Instructions</)
  assert.match(markup, /Be kind\./)
  assert.doesNotMatch(markup, /Lock instructions|approv/i)
})

// Settings as the project holds it: the page in front changes, Settings stays.
function openSettings(props = {}) {
  const client = clientWith(FILES)
  const Holder = () => {
    const [section, setSection] = React.useState('')
    return h(ProjectSettings, { project: PROJECT, section, onSection: setSection, ...props })
  }
  const mounted = mount(h(Holder), { wrap: node => h(QueryClientProvider, { client }, node) })
  const { container } = mounted
  const rowOf = title => container.querySelectorAll('.settings-item').find(item => item.querySelector('.settings-item__title')?.textContent === title)
  return {
    mounted, rowOf,
    line: title => rowOf(title).querySelector('.settings-item__sub').textContent,
    open: title => click(rowOf(title)),
    headerButtons: () => container.querySelector('.settings-back').querySelectorAll('button').map(node => node.getAttribute('aria-label') || node.textContent),
    back: () => click(container.querySelector('.settings-back__link')),
    text: label => container.querySelectorAll('textarea').find(box => box.getAttribute('aria-label') === label),
    type: (label, value) => act(() => projectDraftStore(PROJECT.id).update(label === 'Memory' ? '.mobius/memory.md' : 'AGENTS.md', { text: value, revision: 'r1', base: '' })),
  }
}

test('text not saved yet survives moving between pages, and its row says so', () => {
  const settings = openSettings()
  settings.open('Instructions')
  assert.deepEqual(settings.headerButtons(), ['Back to Settings', 'Save'])
  settings.type('Instructions', 'Be very kind.')
  assert.deepEqual(settings.headerButtons(), ['Back to Settings', 'Discard', 'Save'])
  settings.back()
  assert.equal(settings.line('Instructions'), 'Unsaved changes')
  assert.equal(settings.line('Memory'), 'Shared notes agents add to')
  settings.open('Instructions')
  assert.equal(settings.text('Instructions').getAttribute('value') ?? settings.text('Instructions').value, 'Be very kind.')
  act(() => projectDraftStore(PROJECT.id).clear())
})

test('a project that leaves the page and comes back still has the text', () => {
  const first = openSettings()
  first.type('Instructions', 'Half a thought')
  first.mounted.unmount()
  const again = openSettings()
  assert.equal(again.line('Instructions'), 'Unsaved changes')
  act(() => projectDraftStore(PROJECT.id).clear())
  assert.equal(again.line('Instructions'), 'What agents always follow')
})

test('reloading the browser tab asks while any text is unsaved', () => {
  const listening = new Set()
  const { addEventListener, removeEventListener } = window
  window.addEventListener = (type, handler) => { if (type === 'beforeunload') listening.add(handler) }
  window.removeEventListener = (type, handler) => { if (type === 'beforeunload') listening.delete(handler) }
  try {
    const store = projectDraftStore('project-unload')
    store.update('AGENTS.md', { text: 'x', revision: null, base: '' })
    assert.equal(listening.size, 1)
    store.update('AGENTS.md', null)
    assert.equal(listening.size, 0)
    // Deleting the project ends its drafts, and the question with them.
    store.update('AGENTS.md', { text: 'x', revision: null, base: '' })
    forgetDrafts('project-unload')
    assert.deepEqual(store.get(), {})
    assert.equal(listening.size, 0)
    forgetDrafts('never-opened')
  } finally { Object.assign(window, { addEventListener, removeEventListener }) }
})

test('closing Settings asks only when something is unsaved, by name, and only Discard closes it', async () => {
  const asked = []
  const answer = value => async question => { asked.push(question); return value }
  assert.equal(await confirmDiscard([], answer(false)), true)
  assert.equal(asked.length, 0)
  assert.equal(await confirmDiscard([{ name: 'Instructions' }, { name: 'Memory' }], answer(false)), false)
  assert.equal(asked[0].title, 'Discard unsaved changes to Instructions and Memory?')
  assert.match(asked[0].message, /haven’t been saved/)
  assert.equal(await confirmDiscard([{ name: 'Memory', sending: true }], answer(true)), true)
  assert.match(asked[1].message, /still being sent/)
})

test('closing the tab asks about the project’s kept text even when its page was never drawn', async () => {
  // A reopened project restores Settings as a tab only: nothing is mounted.
  const store = projectDraftStore(PROJECT.id)
  store.update('AGENTS.md', { text: 'Half a thought', revision: 'r1', base: '' })
  store.update('.mobius/memory.md', { text: 'We chose red.', revision: 'm1', base: '', pending: 1 })
  const asked = []
  const answer = value => async question => { asked.push(question); return value }
  try {
    assert.equal(await settingsMayClose(PROJECT.id, undefined, answer(false)), false)
    assert.equal(asked[0].title, 'Discard unsaved changes to Instructions and Memory?')
    assert.match(asked[0].message, /still being sent/)
    assert.equal(store.get()['AGENTS.md'].text, 'Half a thought', 'Cancel keeps the text')
    assert.equal(await settingsMayClose(PROJECT.id, KNOWLEDGE, answer(true)), true)
    assert.deepEqual(store.get(), {})
    assert.equal(await settingsMayClose(PROJECT.id, KNOWLEDGE, answer(false)), true)
    assert.equal(asked.length, 2, 'nothing kept, nothing asked')
  } finally { store.clear() }
})

test('Delete project names the unsaved text it would take, and a refused delete keeps it', async () => {
  const settings = openSettings({ onDelete: async () => { throw new Error('The project agent is still working. Stop it and try again.') } })
  try {
    assert.doesNotMatch(settings.line('Delete project'), /unsaved/)
    settings.type('Instructions', 'Half a thought')
    settings.type('Memory', 'We chose red.')
    assert.match(settings.line('Delete project'), /Your unsaved changes to Instructions and Memory will be lost\./)
    const del = settings.rowOf('Delete project')
    click(del.querySelectorAll('button').at(-1))
    await act(async () => { click(del.querySelectorAll('button').at(-1)) })
    assert.match(settings.mounted.container.textContent, /still working/)
    assert.equal(projectDraftStore(PROJECT.id).get()['AGENTS.md'].text, 'Half a thought')
  } finally { act(() => projectDraftStore(PROJECT.id).clear()) }
})
