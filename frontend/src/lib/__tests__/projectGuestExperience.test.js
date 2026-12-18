/* A project member's way in: they land in a ready chat that greets them as a
   new Möbius chat does, untouched blanks stay off their list, and leaving
   asks first. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React, { act } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { QUERY_SHIM, HOOK_SHIM, elementsOf, flush, shimHooksFor, withRefs } from './componentHooksHarness.mjs'
import { CHAT_EMBED_SHIM, chatEmbedDriver } from './chatEmbedDriver.mjs'

// Stand in for the project screen and the host's chat calls, to read what a
// member's project asks of them.
const stubs = {
  name: 'member-project-stubs',
  enforce: 'pre',
  load(id) {
    if (id.endsWith('/components/Projects/ProjectWorkspace.jsx')) {
      return `export default function ProjectWorkspace(props) {
        globalThis.__memberWorkspaceProps = props
        return null
      }`
    }
    if (id.endsWith('/lib/projectGuestChats.js')) {
      return `export const guestChatsKey = id => ['projects', 'guest-chats', String(id)]
        export const guestChatsQuery = id => ({ queryKey: guestChatsKey(id), queryFn: async () => [] })
        export const memberChatsKey = id => ['projects', 'member-chats', String(id)]
        export const memberChatsQuery = id => ({ queryKey: memberChatsKey(id), queryFn: async () => [] })
        export async function startGuestChat(id) { return globalThis.__startGuestChat(id) }`
    }
    return null
  },
}

// The frame, the project's chat pane, and the shared project page run their
// own hooks (componentHooksHarness.mjs); the pane's runtime and the page's
// confirm and API calls are stand-ins a test answers.
const hooks = shimHooksFor({
  ...CHAT_EMBED_SHIM,
  '/components/Projects/GuestChats.jsx?hooks': {
    '../../runtime/chat.js': 'export function makeChat(options) { return globalThis.__makeChat(options) }',
  },
  '/components/Projects/ProjectShare.jsx': {
    '../../api/client.js': `export const BASE = ''
      export const api = { projects: { redeemInvite: payload => globalThis.__shareSession.redeem(payload) } }
      export async function jsonOrThrow(response) { return response }
      export function setEphemeralAuthSession() {}
      export function clearEphemeralAuthSession() { globalThis.__shareSession.cleared += 1 }`,
    '../../lib/confirmDialog.js': 'export function confirmDialog(options) { return globalThis.__shareSession.confirm(options) }',
    './SharedProjectWorkspace.jsx': 'export default function SharedProjectWorkspace() { return null }',
  },
})

const vite = await createSsrRenderServer({ plugins: [stubs, hooks] })
const { default: MemberProject } = await vite.ssrLoadModule('/src/components/Projects/MemberProject.jsx')
const { GuestChatList } = await vite.ssrLoadModule('/src/components/Projects/GuestChats.jsx')
const { isProjectChatInstance, PROJECT_CHAT_EMBED_ID } = await vite.ssrLoadModule('/src/lib/chatEmbed.js')
const { DESKTOP_DENSITY_CLASS } = await vite.ssrLoadModule('/src/lib/desktopDensity.js')
const { GuestChatPane } = await vite.ssrLoadModule('/src/components/Projects/GuestChats.jsx?hooks')
const { default: ProjectShare, UnsavedTextToCopy } = await vite.ssrLoadModule('/src/components/Projects/ProjectShare.jsx')
const { reportUnsavedKnowledge, unsavedKnowledgeSnapshot } = await vite.ssrLoadModule('/src/lib/unsavedKnowledge.js')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
const { setShimQueryClient } = await vite.ssrLoadModule(QUERY_SHIM)
const openChatEmbed = await chatEmbedDriver(vite)
after(() => vite.close())

test('a member’s open project stays, with its settings and drafts, when a background check fails', () => {
  const projectId = 'project-9'
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['projects', 'detail', projectId], { id: projectId, name: 'Garden' })
  client.setQueryData(['projects', 'collaboration', projectId], { role: 'editor', members: [] })
  // The owner's Möbius is briefly unreachable: the last checks failed.
  for (const key of [['projects', 'detail', projectId], ['projects', 'collaboration', projectId]]) {
    client.getQueryCache().find({ queryKey: key }).setState({ status: 'error', error: new Error('Service unavailable.') })
  }
  globalThis.__memberWorkspaceProps = null
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(MemberProject, { projectId })))
  assert.ok(globalThis.__memberWorkspaceProps, 'the project screen stays mounted')
  assert.match(markup, /class="member-project__refresh-error" role="alert"/)
  assert.match(markup, /Your open work is kept/)
})

test('a member removed from the project is told plainly, and can still copy unsaved text', () => {
  const projectId = 'project-11'
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['projects', 'detail', projectId], { id: projectId, name: 'Garden' })
  client.setQueryData(['projects', 'collaboration', projectId], { role: 'editor', members: [] })
  client.getQueryCache().find({ queryKey: ['projects', 'collaboration', projectId] })
    .setState({ status: 'error', error: Object.assign(new Error('Project access has been revoked.'), { status: 403 }) })
  globalThis.__memberWorkspaceProps = null
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(MemberProject, { projectId })))
  assert.ok(globalThis.__memberWorkspaceProps)
  assert.match(markup, /You no longer have access to Garden\. Copy anything you still need/)
})

test('lost access is recognised from either background check', () => {
  const projectId = 'project-12'
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['projects', 'detail', projectId], { id: projectId, name: 'Garden' })
  client.setQueryData(['projects', 'collaboration', projectId], { role: 'editor', members: [] })
  // The project details failed on the network; the membership check says access ended.
  client.getQueryCache().find({ queryKey: ['projects', 'detail', projectId] }).setState({ status: 'error', error: new Error('Network error.') })
  client.getQueryCache().find({ queryKey: ['projects', 'collaboration', projectId] })
    .setState({ status: 'error', error: Object.assign(new Error('Project access has been revoked.'), { status: 403 }) })
  const markup = renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(MemberProject, { projectId })))
  assert.match(markup, /You no longer have access to Garden/)
})

function memberWorkspace(role) {
  const projectId = 'project-9'
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['projects', 'detail', projectId], { id: projectId, name: 'Garden' })
  client.setQueryData(['projects', 'collaboration', projectId], { role, members: [] })
  globalThis.__memberWorkspaceProps = null
  renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(MemberProject, { projectId })))
  return { props: globalThis.__memberWorkspaceProps, client }
}

test('a member who may write lands in their ready chat, as the owner does', async () => {
  const { props, client } = memberWorkspace('editor')
  let invalidated = null
  client.invalidateQueries = async filter => { invalidated = filter }
  globalThis.__startGuestChat = async id => ({ id: `blank-of-${id}`, mine: true })
  assert.deepEqual(await props.onStartChat(), { id: 'blank-of-project-9', mine: true })
  assert.deepEqual(invalidated, { queryKey: ['projects', 'guest-chats', 'project-9'] })
})

test('a member whose chat cannot start here keeps the Start a chat button, quietly', async () => {
  const { props } = memberWorkspace('editor')
  for (const status of [403, 422]) {
    globalThis.__startGuestChat = async () => { throw Object.assign(new Error('not connected'), { status }) }
    assert.equal(await props.onStartChat(), null)
  }
  // Anything else is a real failure the project screen reports.
  globalThis.__startGuestChat = async () => { throw Object.assign(new Error('offline'), { status: 503 }) }
  await assert.rejects(props.onStartChat(), /offline/)
})

test('a viewer opens on no chat', async () => {
  const { props } = memberWorkspace('viewer')
  globalThis.__startGuestChat = async () => { throw new Error('a viewer never starts one') }
  assert.equal(await props.onStartChat(), null)
})

test('untouched blanks stay off a member’s list, except the one open now', () => {
  const chats = [
    { id: 'used', title: 'Beds', mine: true, has_messages: true },
    { id: 'blank', title: 'New chat', mine: true, has_messages: false },
    { id: 'open', title: 'New chat', mine: true, has_messages: false },
  ]
  const render = activeChatId => renderToStaticMarkup(React.createElement(
    QueryClientProvider,
    { client: new QueryClient() },
    React.createElement(GuestChatList, {
      projectId: 'project-9', chats, activeChatId, onOpenChat() {}, empty: React.createElement('p', null, 'Nothing yet'),
    }),
  ))
  const listed = render('open')
  assert.match(listed, />Beds</)
  assert.equal((listed.match(/>New chat</g) || []).length, 1)
  assert.match(listed, /aria-current="page"[^>]*>[^]*?>New chat</)
  assert.equal((render('').match(/>New chat</g) || []).length, 0)
  assert.match(renderToStaticMarkup(React.createElement(
    QueryClientProvider,
    { client: new QueryClient() },
    React.createElement(GuestChatList, {
      projectId: 'project-9', chats: [chats[1]], onOpenChat() {}, empty: React.createElement('p', null, 'Nothing yet'),
    }),
  )), /Nothing yet/)
})

test('a project’s chat opens as a project’s, so its frame greets and reads at the owner’s size; an app’s stays bare', async () => {
  assert.equal(isProjectChatInstance(`${PROJECT_CHAT_EMBED_ID}:3:1700000000000`), true)
  assert.equal(isProjectChatInstance('42:3:1700000000000'), false)
  assert.equal(isProjectChatInstance(undefined), false)

  // The project's chat pane mounts its chat under the project's embed id.
  const opened = []
  globalThis.__makeChat = options => {
    opened.push(options)
    return async () => ({ destroy() {} })
  }
  setShimQueryClient(new QueryClient({ defaultOptions: { queries: { retry: false, enabled: false } } }))
  const pane = renderHook(() => withRefs(GuestChatPane({
    projectId: 'project-9', chat: { id: 'chat-1', mine: true }, canWrite: true, onError() {},
  })))
  try {
    assert.equal(opened.length, 1)
    assert.equal(opened[0].appId, PROJECT_CHAT_EMBED_ID)
  } finally {
    pane.unmount()
    delete globalThis.__makeChat
  }

  // The frame greets as a new Möbius chat and reads at desktop density.
  const project = await openChatEmbed({ instanceId: `${PROJECT_CHAT_EMBED_ID}:3:1700000000000` })
  try {
    assert.equal(project.chatView().props.embedGreeting, true)
    assert.ok(project.elements().some(element => element.props.className === 'chat-embed chat-embed--project'))
    assert.equal(project.doc.documentElement.classList.contains(DESKTOP_DENSITY_CLASS), true)
  } finally {
    project.close()
  }
  assert.equal(project.doc.documentElement.classList.contains(DESKTOP_DENSITY_CLASS), false)

  const app = await openChatEmbed({ instanceId: '42:3:1700000000000' })
  try {
    assert.equal(app.chatView().props.embedGreeting, false)
    assert.ok(app.elements().some(element => element.props.className === 'chat-embed'))
    assert.equal(app.doc.documentElement.classList.contains(DESKTOP_DENSITY_CLASS), false)
  } finally {
    app.close()
  }
})

test('leaving a link-shared project asks first: the invitation opened once', async () => {
  const stored = new Map([
    ['mobius:project-session:project-9', 'member-pass'],
    ['mobius:project-open:member:project-9', JSON.stringify({ tabs: ['file:notes/plan.md'], activeTab: 'file:notes/plan.md', files: null })],
  ])
  const session = { cleared: 0, asked: [], answer: false }
  session.confirm = async options => { session.asked.push(options); return session.answer }
  const saved = { window: globalThis.window, sessionStorage: globalThis.sessionStorage, __shareSession: undefined }
  globalThis.__shareSession = session
  globalThis.window = {
    location: { pathname: '/shared/project/project-9', hash: '', search: '' },
    history: { replaceState() {} },
    addEventListener() {},
    removeEventListener() {},
    setTimeout() {},
  }
  globalThis.sessionStorage = {
    getItem: key => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, value),
    removeItem: key => stored.delete(key),
  }
  const document = globalThis.document
  globalThis.document = { getElementById: () => null }
  const view = renderHook(() => ProjectShare())
  try {
    const workspace = () => elementsOf(view.result.current).find(element => element.type?.name === 'SharedProjectWorkspace')
    const exit = workspace().props.exit
    assert.equal(exit.label, 'Leave')

    // Kept: nothing is let go.
    await exit.onClick()
    assert.deepEqual(session.asked, [{
      title: 'Leave this project?',
      message: 'You’ll need a new invitation to come back.',
      confirmLabel: 'Leave',
      tone: 'danger',
    }])
    assert.ok(workspace())
    assert.equal(stored.has('mobius:project-session:project-9'), true)
    assert.equal(stored.has('mobius:project-open:member:project-9'), true)
    assert.equal(session.cleared, 0)

    // Confirmed: the pass is dropped, with what the session had open, and
    // the session ends.
    session.answer = true
    await exit.onClick()
    await flush()
    assert.equal(session.asked.length, 2)
    assert.equal(stored.has('mobius:project-session:project-9'), false)
    assert.equal(stored.has('mobius:project-open:member:project-9'), false)
    assert.equal(session.cleared, 1)
    assert.equal(workspace(), undefined)
    assert.ok(elementsOf(view.result.current).some(element => element.props.children === 'This session has ended'))
  } finally {
    view.unmount()
    for (const [name, value] of Object.entries({ ...saved, document })) {
      if (value === undefined) delete globalThis[name]
      else globalThis[name] = value
    }
  }
})

// The shared project page in this browser tab, opened at `pathname` with
// `hash`, over `stored` session storage.
function openSharePage({ stored, pathname = '/shared/project/project-9', hash = '', redeem }) {
  const saved = { window: globalThis.window, sessionStorage: globalThis.sessionStorage, document: globalThis.document, __shareSession: globalThis.__shareSession }
  globalThis.__shareSession = { cleared: 0, confirm: async () => false, redeem }
  const location = { pathname, hash, search: '' }
  globalThis.window = {
    location,
    history: { replaceState(_state, _title, url) { location.pathname = url; location.hash = '' } },
    addEventListener() {},
    removeEventListener() {},
    setTimeout() {},
  }
  globalThis.sessionStorage = { getItem: key => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value), removeItem: key => stored.delete(key) }
  globalThis.document = { getElementById: () => null }
  const view = renderHook(() => ProjectShare())
  return {
    view,
    all: () => elementsOf(view.result.current),
    close() {
      view.unmount()
      for (const [name, value] of Object.entries(saved)) {
        if (value === undefined) delete globalThis[name]
        else globalThis[name] = value
      }
    },
  }
}

const PLACE_KEY = 'mobius:project-open:member:project-9'
const PASS_KEY = 'mobius:project-session:project-9'
const SAVED_PLACE = JSON.stringify({ tabs: ['file:notes/plan.md'], activeTab: 'file:notes/plan.md', files: null })

test('a different pass handed to this tab starts the project clean; a reload keeps its place', () => {
  const firstPass = 'first-membership-pass-0001'
  const stored = new Map([[PASS_KEY, firstPass], [PLACE_KEY, SAVED_PLACE]])
  // A reload: the same pass is still in the tab, and so is its place.
  let page = openSharePage({ stored })
  try { assert.equal(stored.get(PLACE_KEY), SAVED_PLACE) } finally { page.close() }
  // The same membership handed over again keeps its place.
  page = openSharePage({ stored, hash: `#access=${firstPass}` })
  try {
    assert.equal(stored.get(PASS_KEY), firstPass)
    assert.equal(stored.get(PLACE_KEY), SAVED_PLACE)
  } finally { page.close() }
  // Another membership's pass: the earlier one's open files are not its own.
  const otherPass = 'second-membership-pass-0002'
  page = openSharePage({ stored, hash: `#access=${otherPass}` })
  try {
    assert.equal(stored.get(PASS_KEY), otherPass)
    assert.equal(stored.has(PLACE_KEY), false)
    assert.ok(page.all().some(element => element.type?.name === 'SharedProjectWorkspace'))
  } finally { page.close() }
})

test('accepting a new invitation in this tab starts the project clean', async () => {
  const stored = new Map([[PASS_KEY, 'first-membership-pass-0001'], [PLACE_KEY, SAVED_PLACE]])
  const redeemed = []
  const page = openSharePage({
    stored,
    pathname: '/shared/project',
    hash: '#invite-secret',
    redeem: async payload => {
      redeemed.push(payload)
      return { access_token: 'second-membership-pass-0002', project: { id: 'project-9', name: 'Plan' } }
    },
  })
  try {
    const input = () => page.all().find(element => element.props?.id === 'project-share-name')
    await act(async () => { input().props.onChange({ target: { value: 'Sam' } }) })
    const form = page.all().find(element => element.type === 'form')
    await act(async () => { await form.props.onSubmit({ preventDefault() {} }) })
    await flush()
    assert.deepEqual(redeemed, [{ invite: 'invite-secret', display_name: 'Sam' }])
    assert.equal(stored.get(PASS_KEY), 'second-membership-pass-0002')
    assert.equal(stored.has(PLACE_KEY), false, 'the earlier membership’s open files stay behind')
  } finally { page.close() }
})

test('unsaved Knowledge text is held by file, replaced on each report, and forgotten with []', () => {
  reportUnsavedKnowledge('a', [{ path: 'AGENTS.md', label: 'Instructions', text: 'one' }])
  reportUnsavedKnowledge('b', [{ path: '.mobius/memory.md', label: 'Memory', text: 'notes' }])
  reportUnsavedKnowledge('a', [{ path: 'AGENTS.md', label: 'Instructions', text: 'two' }])
  assert.deepEqual(unsavedKnowledgeSnapshot().map(entry => entry.text).sort(), ['notes', 'two'])
  reportUnsavedKnowledge('a', [])
  reportUnsavedKnowledge('b', [])
  assert.deepEqual(unsavedKnowledgeSnapshot(), [])
})

test('when a guest’s session ends, the end screen offers their unsaved Knowledge text to copy, and nothing else', async () => {
  const stored = new Map([
    ['mobius:project-session:project-9', 'member-pass'],
    ['mobius:project-open:member:project-9', JSON.stringify({ tabs: ['file:notes/plan.md'], activeTab: 'file:notes/plan.md', files: null })],
  ])
  const listeners = new Map()
  const saved = { window: globalThis.window, sessionStorage: globalThis.sessionStorage, document: globalThis.document, __shareSession: globalThis.__shareSession }
  globalThis.__shareSession = { cleared: 0, confirm: async () => false }
  globalThis.window = {
    location: { pathname: '/shared/project/project-9', hash: '', search: '' },
    history: { replaceState() {} },
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: type => listeners.delete(type),
    setTimeout() {},
  }
  globalThis.sessionStorage = { getItem: key => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value), removeItem: key => stored.delete(key) }
  globalThis.document = { getElementById: () => null }
  // The guest's Knowledge editor holds an unsaved draft when access is revoked.
  reportUnsavedKnowledge('guest-editor', [{ path: 'AGENTS.md', label: 'Instructions', text: 'my unsaved rules' }])
  const view = renderHook(() => ProjectShare())
  try {
    const all = () => elementsOf(view.result.current)
    assert.ok(all().some(element => element.type?.name === 'SharedProjectWorkspace'))
    // The request layer reports the revoked session.
    listeners.get('mobius:ephemeral-auth-expired')()
    assert.equal(stored.has('mobius:project-open:member:project-9'), false, 'what the session had open goes with it')
    // The workspace goes, and with it the editor's report.
    reportUnsavedKnowledge('guest-editor', [])
    view.rerender()
    assert.equal(all().some(element => element.type?.name === 'SharedProjectWorkspace'), false)
    const rescue = all().find(element => element.type === UnsavedTextToCopy)
    assert.deepEqual(rescue.props.drafts, [{ path: 'AGENTS.md', label: 'Instructions', text: 'my unsaved rules' }])
    // Every request that meets the ended session reports it; a later report,
    // after the editor is gone, must not wipe the copy.
    listeners.get('mobius:ephemeral-auth-expired')()
    view.rerender()
    assert.deepEqual(all().find(element => element.type === UnsavedTextToCopy).props.drafts.map(entry => entry.text), ['my unsaved rules'])
    // Closing or reloading the tab asks while the text is only here.
    const leave = { prevented: false, preventDefault() { this.prevented = true } }
    listeners.get('beforeunload')(leave)
    assert.equal(leave.prevented, true)
    const markup = renderToStaticMarkup(React.createElement(UnsavedTextToCopy, { drafts: rescue.props.drafts, onDone() {} }))
    assert.match(markup, /This session has ended|Your unsaved text/)
    assert.match(markup, /<textarea[^>]*readOnly=""[^>]*>my unsaved rules<\/textarea>|readonly/i)
  } finally {
    view.unmount()
    Object.assign(globalThis, saved)
  }
})
