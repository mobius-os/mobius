/* A project member's way in: they land in a ready chat that greets them as a
   new Möbius chat does, untouched blanks stay off their list, their pass
   outlives the tab, and leaving asks first and ends the membership. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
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
      export const api = { projects: {
        renewMemberAccess: id => globalThis.__shareSession.renew(id),
        leaveProject: id => globalThis.__shareSession.leave(id),
        checkInvite: secret => globalThis.__shareSession.check(secret),
        redeemInvite: payload => globalThis.__shareSession.redeem(payload),
      } }
      export async function jsonOrThrow(response) { return response.json() }
      export function setEphemeralAuthSession(token) { globalThis.__shareSession.passes.push(token) }
      export function clearEphemeralAuthSession() { globalThis.__shareSession.cleared += 1 }`,
    '../../lib/confirmDialog.js': `export function confirmDialog(options) { return globalThis.__shareSession.confirm(options) }
      export function cancelConfirmDialog() { globalThis.__shareSession.cancel() }`,
    './SharedProjectWorkspace.jsx': 'export default function SharedProjectWorkspace() { return null }',
  },
})

const vite = await createSsrRenderServer({ plugins: [stubs, hooks] })
const { default: MemberProject } = await vite.ssrLoadModule('/src/components/Projects/MemberProject.jsx')
const { GuestChatList } = await vite.ssrLoadModule('/src/components/Projects/GuestChats.jsx')
const { default: ProjectChatList } = await vite.ssrLoadModule('/src/components/Projects/ProjectChatList.jsx')
const { isProjectChatInstance, PROJECT_CHAT_EMBED_ID } = await vite.ssrLoadModule('/src/lib/chatEmbed.js')
const { DESKTOP_DENSITY_CLASS } = await vite.ssrLoadModule('/src/lib/desktopDensity.js')
const { GuestChatPane } = await vite.ssrLoadModule('/src/components/Projects/GuestChats.jsx?hooks')
const { default: ProjectShare, UnsavedTextToCopy } = await vite.ssrLoadModule('/src/components/Projects/ProjectShare.jsx')
const { projectDraftStore } = await vite.ssrLoadModule('/src/lib/projectDraftStore.js')
const { reportUnsavedKnowledge, unsavedKnowledgeSnapshot } = await vite.ssrLoadModule('/src/lib/unsavedKnowledge.js')
const { typingCopies, guestTypingScope, leftTyping } = await vite.ssrLoadModule('/src/lib/typingCopies.js')
const { inviteDigest } = await vite.ssrLoadModule('/src/lib/projectGuestSession.js')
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

test('untouched blanks stay off a member’s list, also the one open now', () => {
  const chats = [
    { id: 'used', title: 'Beds', mine: true, has_messages: true },
    { id: 'open', title: 'New chat', mine: true, has_messages: false },
  ]
  const listed = renderToStaticMarkup(React.createElement(
    QueryClientProvider,
    { client: new QueryClient() },
    React.createElement(GuestChatList, {
      projectId: 'project-9', chats, activeChatId: 'open', onOpenChat() {}, empty: React.createElement('p', null, 'Nothing yet'),
    }),
  ))
  assert.match(listed, />Beds</)
  assert.doesNotMatch(listed, />New chat</)
  assert.match(renderToStaticMarkup(React.createElement(
    QueryClientProvider,
    { client: new QueryClient() },
    React.createElement(GuestChatList, {
      projectId: 'project-9', chats: [chats[1]], onOpenChat() {}, empty: React.createElement('p', null, 'Nothing yet'),
    }),
  )), /Nothing yet/)
})

test('a member’s chat row is the owner’s project chat row, without the status column', () => {
  const chat = { id: 'c1', title: '', mine: true, shared: true, has_messages: true }
  const inClient = element => renderToStaticMarkup(React.createElement(QueryClientProvider, { client: new QueryClient() }, element))
  const member = inClient(React.createElement(GuestChatList, { projectId: 'project-9', chats: [chat], activeChatId: 'c1', onOpenChat() {} }))
  const owner = inClient(React.createElement(ProjectChatList, {
    chats: [chat], pinnedChatIds: new Set(), chatActions: {}, activeChatId: 'c1', onOpenChat() {},
  }))
  const row = markup => markup.match(/<button[^]*?<\/button>/)[0]
  // Same row, same untitled fallback and status word; only the owner's list
  // carries the sidebar's marker column.
  assert.equal(row(member), row(owner).replace(/<span class="drawer__status-slot">[^]*?<\/span><\/button>$/, '</button>'))
  assert.match(row(member), /class="drawer__item project-chat-row drawer__item--active" aria-current="page" data-chat-id="c1"><span class="drawer__item-text">New chat<\/span><small class="project-chat-row__status">Shared<\/small><\/button>/)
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

// The shared project page in a browser: its storage, listeners and the
// owner's Möbius answers are stand-ins each test sets.
const SESSION_KEY = 'mobius:project-session:project-9'
const ok = body => ({ ok: true, status: 200, json: async () => body })
// A pass as the owner's Möbius signs it: one membership, running out at `exp`.
function signedPass(member, exp) {
  const claims = Buffer.from(JSON.stringify({ scope: 'project_collaborator', project_id: 'project-9', project_member: member, exp }))
  return `header.${claims.toString('base64url')}.signature`
}
const ended = async () => {
  // As the request layer does when the owner's Möbius refuses the pass.
  await null
  globalThis.__sharePage.listeners.get('mobius:ephemeral-auth-expired')?.()
  throw new Error('EMBED_AUTH_EXPIRED')
}
// An invitation digest runs off the event loop. Hundreds of setImmediate
// turns can pass before it completes, especially on a busy CI runner.
async function settle(done) {
  const deadline = performance.now() + 5000
  while (!done()) {
    assert.ok(performance.now() < deadline, 'the shared project page did not reach its expected state')
    await new Promise(resolve => setTimeout(resolve, 5))
  }
}

function openSharePage({ path = '/shared/project/project-9', hash = '', stored = {}, session = {}, storageFails = false, tab = null } = {}) {
  const values = new Map(Object.entries(stored).map(([key, value]) => [key, JSON.stringify(value)]))
  const listeners = new Map()
  const addresses = []
  const timers = new Map()
  const documentListeners = new Map()
  const page = { values, listeners, addresses, timers, documentListeners }
  const saved = Object.fromEntries(['window', 'document', '__shareSession', '__sharePage'].map(name => [name, globalThis[name]]))
  const savedStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  const share = {
    cleared: 0, passes: [], asked: [], answers: [], renewed: [], left: [], cancelled: 0,
    confirm: async options => { share.asked.push(options); return share.answers.shift() ?? false },
    cancel: () => { share.cancelled += 1 },
    renew: async id => { share.renewed.push(id); return ok({ access_token: 'fresh-pass' }) },
    leave: async id => { share.left.push(id); return { ok: true, status: 204 } },
    check: async () => ok({ member_name: null }),
    redeem: async () => { throw new Error('no invitation') },
    ...session,
  }
  globalThis.__shareSession = share
  globalThis.__sharePage = page
  const location = { pathname: path, hash, search: '' }
  globalThis.window = {
    location,
    // As a browser does: the page's own address changes with it.
    history: {
      replaceState: (_state, _title, url) => {
        addresses.push(url)
        const next = new URL(url, 'https://owner.example')
        Object.assign(location, { pathname: next.pathname, search: next.search, hash: next.hash })
      },
    },
    addEventListener: (type, fn) => listeners.set(type, fn),
    // As a browser does: one listener's going leaves another of its type.
    removeEventListener: (type, fn) => { if (listeners.get(type) === fn) listeners.delete(type) },
    setTimeout() {},
    setInterval: (fn, ms) => { const handle = timers.size + 1; timers.set(handle, { fn, ms }); return handle },
    clearInterval: handle => timers.delete(handle),
  }
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, writable: true, value: {
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => {
      if (storageFails) throw new Error('QuotaExceededError')
      values.set(key, value)
    },
    removeItem: key => values.delete(key),
  } })
  // The tab's own storage: it outlives a reload of the same tab, so a test
  // reloads a tab by opening the page again with the same map.
  const tabValues = tab ?? new Map()
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, writable: true, value: {
    getItem: key => tabValues.get(key) ?? null,
    setItem: (key, value) => tabValues.set(key, value),
    removeItem: key => tabValues.delete(key),
  } })
  globalThis.document = {
    getElementById: () => null,
    visibilityState: 'visible',
    addEventListener: (type, fn) => documentListeners.set(type, fn),
    removeEventListener: type => documentListeners.delete(type),
  }
  const view = renderHook(() => ProjectShare())
  return {
    ...page, share, view, tab: tabValues,
    all: () => elementsOf(view.result.current),
    workspace: () => elementsOf(view.result.current).find(element => element.type?.name === 'SharedProjectWorkspace'),
    endedScreen: () => elementsOf(view.result.current).some(element => element.props.children === 'This session has ended'),
    leftScreen: () => elementsOf(view.result.current).some(element => element.props.children === 'You left this project'),
    kept: () => (values.has(SESSION_KEY) ? JSON.parse(values.get(SESSION_KEY)) : null),
    close() {
      view.unmount()
      for (const [name, value] of Object.entries(saved)) {
        if (value === undefined) delete globalThis[name]
        else globalThis[name] = value
      }
      if (savedStorage) Object.defineProperty(globalThis, 'localStorage', savedStorage)
      else delete globalThis.localStorage
      delete globalThis.sessionStorage
    },
  }
}

test('a link guest’s pass outlives the tab: reopening the page renews it for this browser', async () => {
  const page = openSharePage({ stored: { [SESSION_KEY]: { token: 'member-pass', invite: 'digest' } } })
  try {
    await flush()
    assert.deepEqual(page.share.renewed, ['project-9'])
    assert.ok(page.workspace())
    assert.deepEqual(page.kept(), { token: 'fresh-pass', invite: 'digest' })
    // Requests go out with the kept pass, then with the fresh one.
    assert.deepEqual(page.share.passes, ['member-pass', 'fresh-pass'])
  } finally {
    page.close()
  }
})

test('while the owner’s Möbius can’t renew the pass, the guest works on with the one they have', async () => {
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: { renew: async () => { throw new TypeError('Failed to fetch') } },
  })
  try {
    await flush()
    assert.ok(page.workspace())
    assert.deepEqual(page.kept(), { token: 'member-pass' })
    assert.deepEqual(page.share.passes, ['member-pass'])
  } finally {
    page.close()
  }
})

test('a tab left open for days renews its pass a day after the last renewal', async () => {
  const realNow = Date.now
  let now = realNow()
  Date.now = () => now
  let issued = 0
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass', invite: 'digest' } },
    session: { renew: async id => { globalThis.__shareSession.renewed.push(id); issued += 1; return ok({ access_token: `pass-${issued}` }) } },
  })
  try {
    await flush()
    assert.deepEqual(page.share.passes, ['member-pass', 'pass-1'])
    const [{ fn: hourly, ms }] = [...page.timers.values()]
    assert.equal(ms, 60 * 60 * 1000)

    // Within the day, neither the hourly check nor coming back renews.
    now += 23 * 60 * 60 * 1000
    await hourly()
    await page.documentListeners.get('visibilitychange')()
    assert.equal(page.share.renewed.length, 1)

    // A day on, a hidden tab waits; coming back to it renews.
    now += 2 * 60 * 60 * 1000
    globalThis.document.visibilityState = 'hidden'
    await hourly()
    assert.equal(page.share.renewed.length, 1)
    globalThis.document.visibilityState = 'visible'
    await page.documentListeners.get('visibilitychange')()
    assert.equal(page.share.renewed.length, 2)
    assert.deepEqual(page.share.passes, ['member-pass', 'pass-1', 'pass-2'])
    assert.deepEqual(page.kept(), { token: 'pass-2', invite: 'digest' })

    // Once the session ends, nothing is renewed any more.
    page.listeners.get('mobius:ephemeral-auth-expired')()
    await flush()
    assert.equal(page.timers.size, 0)
    assert.equal(page.documentListeners.size, 0)
  } finally {
    Date.now = realNow
    page.close()
  }
})

test('a pass that was revoked or ran out ends the session and is forgotten', async () => {
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: { renew: async () => ended() },
  })
  try {
    await flush()
    assert.equal(page.workspace(), undefined)
    assert.ok(page.endedScreen())
    assert.equal(page.kept(), null)
  } finally {
    page.close()
  }
})

test('with no pass kept for the project, the page says the session has ended', async () => {
  const page = openSharePage({ stored: { 'mobius:project-session:project-10': { token: 'another-projects-pass' } } })
  try {
    await flush()
    assert.ok(page.endedScreen())
    assert.deepEqual(page.share.renewed, [])
    assert.deepEqual(page.share.passes, [])
  } finally {
    page.close()
  }
})

test('joining keeps the pass for this browser, with only a digest of the spent invitation', async () => {
  const secret = 'invitation-secret-0123456789abcdef'
  const page = openSharePage({
    path: '/project-invite', hash: `#${secret}`,
    session: { redeem: async payload => ok({ access_token: 'member-pass', project: { id: 'project-9' }, echoed: payload }) },
  })
  try {
    await settle(() => page.all().some(element => element.type === 'input'))
    const input = page.all().find(element => element.type === 'input')
    input.props.onChange({ target: { value: 'Sam' } })
    await page.all().find(element => element.type === 'form').props.onSubmit({ preventDefault() {} })
    await flush()
    assert.ok(page.workspace())
    assert.deepEqual(page.kept(), { token: 'member-pass', invite: await inviteDigest(secret) })
    assert.equal(page.values.get(SESSION_KEY).includes(secret), false)
    assert.deepEqual(page.addresses, ['/shared/project/project-9'])
  } finally {
    page.close()
  }
})

test('the invitation screen promises no role: every member is a full collaborator', async () => {
  const page = openSharePage({ path: '/project-invite', hash: '#invitation-secret-0123456789abcdef' })
  try {
    await settle(() => page.all().some(element => element.type === 'input'))
    const intro = page.all().find(element => element.type === 'span' && typeof element.props.children === 'string' && element.props.children.startsWith('Your access'))
    assert.equal(intro.props.children, 'Your access is limited to the project in this invitation. The owner can remove your access at any time.')
  } finally {
    page.close()
  }
})

test('opening the spent invitation again in the same browser returns to its project', async () => {
  const secret = 'invitation-secret-0123456789abcdef'
  const page = openSharePage({
    path: '/project-invite', hash: `#${secret}`,
    stored: { [SESSION_KEY]: { token: 'member-pass', invite: await inviteDigest(secret) } },
  })
  try {
    await settle(() => page.workspace())
    assert.deepEqual(page.addresses, ['/shared/project/project-9'])
    assert.deepEqual(page.share.renewed, ['project-9'])
    assert.equal(page.workspace().props.projectId, 'project-9')
  } finally {
    page.close()
  }
  // Another invitation is not mistaken for it.
  const other = openSharePage({
    path: '/project-invite', hash: '#a-different-invitation-0123456789',
    stored: { [SESSION_KEY]: { token: 'member-pass', invite: await inviteDigest(secret) } },
  })
  try {
    await settle(() => other.all().some(element => element.type === 'form'))
    assert.ok(other.all().some(element => element.type === 'form'))
    assert.deepEqual(other.share.renewed, [])
  } finally {
    other.close()
  }
})

test('a member’s own new link greets them by name and opens the project without asking for one', async () => {
  const secret = 'members-new-link-0123456789abcdef'
  const sent = []
  const page = openSharePage({
    path: '/project-invite', hash: `#${secret}`,
    session: {
      check: async invite => ok({ member_name: invite === secret ? 'Kim' : null }),
      redeem: async payload => { sent.push(payload); return ok({ access_token: 'kims-pass', project: { id: 'project-9' } }) },
    },
  })
  try {
    await settle(() => page.all().some(element => element.type === 'form'))
    assert.ok(page.all().some(element => element.props.children === 'Welcome back, Kim'))
    assert.equal(page.all().some(element => element.type === 'input'), false)
    await page.all().find(element => element.type === 'form').props.onSubmit({ preventDefault() {} })
    await flush()
    assert.deepEqual(sent, [{ invite: secret }])
    assert.ok(page.workspace())
    assert.equal(page.kept().token, 'kims-pass')
  } finally {
    page.close()
  }
})

test('a link that opens nothing says so before asking for a name; no answer leaves the form', async () => {
  const detail = 'This link has expired or was already used.'
  const used = openSharePage({
    path: '/project-invite', hash: '#a-used-invitation-0123456789',
    session: { check: async () => ({ ok: false, status: 410, json: async () => ({ detail }) }) },
  })
  try {
    await settle(() => used.all().some(element => element.props.children === detail))
    assert.equal(used.all().some(element => element.type === 'form'), false)
  } finally {
    used.close()
  }
  const deleted = openSharePage({
    path: '/project-invite', hash: '#a-deleted-projects-invitation-0123456789',
    session: { check: async () => ({ ok: false, status: 404, json: async () => ({ detail: 'Project not found.' }) }) },
  })
  try {
    await settle(() => deleted.all().some(element => element.props.children === 'The project it was for has been deleted.'))
    assert.equal(deleted.all().some(element => element.type === 'form'), false)
  } finally {
    deleted.close()
  }
  const offline = openSharePage({
    path: '/project-invite', hash: '#an-unanswered-invitation-0123456789',
    session: { check: async () => { throw new Error('offline') } },
  })
  try {
    await settle(() => offline.all().some(element => element.type === 'input'))
  } finally {
    offline.close()
  }
})

test('a Möbius that never answers about a link still lets its page open, with the form', async () => {
  const { api } = await vite.ssrLoadModule('/src/api/client.js')
  const saved = { fetch: globalThis.fetch, timeout: AbortSignal.timeout }
  const limits = []
  let expire
  AbortSignal.timeout = ms => {
    const control = new AbortController()
    limits.push(ms)
    expire = () => control.abort(new DOMException('The operation timed out.', 'TimeoutError'))
    return control.signal
  }
  globalThis.fetch = (_url, options) => new Promise((_resolve, reject) => {
    options.signal?.addEventListener('abort', () => reject(options.signal.reason), { once: true })
  })
  const page = openSharePage({
    path: '/project-invite', hash: '#an-unanswered-invitation-0123456789',
    session: { check: secret => api.projects.checkInvite(secret) },
  })
  try {
    await settle(() => limits.length)
    assert.deepEqual(limits, [10_000])
    assert.equal(page.all().some(element => element.type === 'input'), false)
    expire()
    await settle(() => page.all().some(element => element.type === 'input'))
  } finally {
    page.close()
    globalThis.fetch = saved.fetch
    AbortSignal.timeout = saved.timeout
  }
})

test('another link opened in the same tab is the one the page is about', async () => {
  const used = 'a-used-invitation-0123456789'
  const kims = 'kims-new-link-0123456789abcdef'
  const slow = 'a-slow-invitation-0123456789'
  const sent = []
  let answerSlow, answerJoin
  const page = openSharePage({
    path: '/project-invite', hash: `#${used}`,
    session: {
      check: async invite => {
        if (invite === used) return { ok: false, status: 410, json: async () => ({ detail: 'It was used.' }) }
        if (invite === slow) return new Promise(resolve => { answerSlow = () => resolve(ok({ member_name: 'Someone else' })) })
        return ok({ member_name: 'Kim' })
      },
      redeem: payload => {
        sent.push(payload)
        return new Promise(resolve => { answerJoin = () => resolve(ok({ access_token: 'kims-pass', project: { id: 'project-9' } })) })
      },
    },
  })
  const says = text => page.all().some(element => element.props.children === text)
  // As a browser does for an address that differs only after the #.
  const openLink = secret => { window.location.hash = `#${secret}`; page.listeners.get('hashchange')?.() }
  try {
    await settle(() => says('This link doesn’t work any more'))
    openLink(kims)
    await settle(() => says('Welcome back, Kim'))

    // From a welcome too; opened while the page is still asking, the last one counts.
    openLink(slow)
    await settle(() => answerSlow)
    assert.equal(says('Welcome back, Kim'), false)
    openLink(used)
    answerSlow()
    await settle(() => says('This link doesn’t work any more'))
    assert.ok(says('It was used.'))

    // While joining, the page stays with the link it is joining by.
    openLink(kims)
    await settle(() => says('Welcome back, Kim'))
    const joining = page.all().find(element => element.type === 'form').props.onSubmit({ preventDefault() {} })
    openLink(used)
    await flush()
    assert.ok(says('Welcome back, Kim'))
    answerJoin()
    await joining
    await flush()
    assert.deepEqual(sent, [{ invite: kims }])
    assert.ok(page.workspace())
    assert.equal(page.listeners.has('hashchange'), false)
  } finally {
    page.close()
  }
})

test('typing in a file that never saved waits on the end screen, through a reload, until the guest is done', async () => {
  const own = signedPass('member-a', 5000)
  const page = openSharePage({ stored: { [SESSION_KEY]: { token: own } }, session: { renew: async () => ok({ access_token: own }) } })
  const drafts = view => view.all().find(element => element.type === UnsavedTextToCopy)?.props
  const texts = view => (drafts(view)?.drafts || []).map(entry => [entry.path, entry.text])
  let kept
  try {
    await settle(() => page.workspace())
    const mine = typingCopies(guestTypingScope('project-9', 'member-a'))
    const others = typingCopies(guestTypingScope('project-9', 'member-b'))
    mine.note('notes.md', 'my last words')
    others.note('notes.md', 'someone else’s')
    // The owner removes them while the editor is open: nothing was copied yet.
    page.listeners.get('mobius:ephemeral-auth-expired')()
    assert.ok(page.endedScreen())
    assert.deepEqual(texts(page), [['notes.md', 'my last words']])
    mine.close() // the editor goes with the project's screen
    others.drop('notes.md')
    others.close()
    kept = new Map(page.values)
  } finally {
    page.close()
  }
  // The phone discarded that page: opened again, with no pass, it still offers the text.
  const stored = Object.fromEntries([...kept].filter(([key]) => key !== SESSION_KEY).map(([key, value]) => [key, JSON.parse(value)]))
  const reopened = openSharePage({ stored })
  try {
    await settle(() => reopened.endedScreen())
    assert.deepEqual(texts(reopened), [['notes.md', 'my last words']])
    drafts(reopened).onDone()
    assert.equal(drafts(reopened), undefined)
    assert.deepEqual(leftTyping(guestTypingScope('project-9', 'member-a')), [])
  } finally {
    reopened.close()
  }
})

test('leaving asks first, then ends the membership on the server and forgets the pass', async () => {
  const page = openSharePage({ stored: { [SESSION_KEY]: { token: 'member-pass' } } })
  try {
    await flush()
    const exit = page.workspace().props.exit
    assert.equal(exit.label, 'Leave')

    // Kept: nothing is let go.
    await exit.onClick()
    assert.deepEqual(page.share.asked, [{
      title: 'Leave this project?',
      message: 'You’ll need a new invitation to come back. Chats you haven’t shared are deleted.',
      confirmLabel: 'Leave',
      tone: 'danger',
    }])
    assert.deepEqual(page.share.left, [])
    assert.ok(page.workspace())
    assert.ok(page.kept())
    assert.equal(page.share.cleared, 0)

    // Confirmed: the owner's Möbius ends the membership, then the pass goes.
    page.share.answers.push(true)
    await exit.onClick()
    await flush()
    assert.deepEqual(page.share.left, ['project-9'])
    assert.equal(page.kept(), null)
    assert.equal(page.share.cleared, 1)
    assert.equal(page.workspace(), undefined)
    assert.ok(page.leftScreen())
  } finally {
    page.close()
  }
})

test('when leaving gets no answer, the guest stays signed in and may try again', async () => {
  let reachable = false
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: {
      leave: async id => {
        if (!reachable) throw new TypeError('Failed to fetch')
        page.share.left.push(id)
        return { ok: true, status: 204 }
      },
    },
  })
  try {
    await flush()
    // Leave, then decline to try again: still a member, pass kept.
    page.share.answers.push(true, false)
    await page.workspace().props.exit.onClick()
    assert.equal(page.share.asked[1].title, 'Couldn’t confirm you left')
    assert.ok(page.workspace())
    assert.deepEqual(page.kept(), { token: 'fresh-pass' })
    assert.equal(page.share.cleared, 0)

    // Leave, it fails, try again once it's back.
    page.share.confirm = async options => {
      page.share.asked.push(options)
      if (options.title === 'Couldn’t confirm you left') reachable = true
      return true
    }
    await page.workspace().props.exit.onClick()
    assert.deepEqual(page.share.left, ['project-9'])
    assert.equal(page.kept(), null)
    assert.ok(page.leftScreen())
  } finally {
    page.close()
  }
})

test('leaving a session that already ended just shows that it ended', async () => {
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: { leave: async () => ended() },
  })
  try {
    await flush()
    page.share.answers.push(true)
    await page.workspace().props.exit.onClick()
    assert.equal(page.share.asked.length, 1)
    assert.equal(page.kept(), null)
    assert.ok(page.endedScreen())
  } finally {
    page.close()
  }
})

test('a guest whose browser can’t keep the pass stays signed in, in the tab that joined', async () => {
  const secret = 'invitation-secret-0123456789abcdef'
  const page = openSharePage({
    path: '/project-invite', hash: `#${secret}`, storageFails: true,
    session: { redeem: async () => ok({ access_token: 'member-pass', project: { id: 'project-9' } }) },
  })
  try {
    await settle(() => page.all().some(element => element.type === 'input'))
    page.all().find(element => element.type === 'input').props.onChange({ target: { value: 'Sam' } })
    await page.all().find(element => element.type === 'form').props.onSubmit({ preventDefault() {} })
    // The page's own address change does not open the project over again.
    for (let turn = 0; turn < 20; turn += 1) await flush()
    assert.deepEqual(page.addresses, ['/shared/project/project-9'])
    assert.ok(page.workspace())
    assert.equal(page.endedScreen(), false)
    assert.deepEqual(page.share.passes, ['member-pass'])
    assert.deepEqual(page.share.renewed, [])
    assert.equal(page.kept(), null)
  } finally {
    page.close()
  }
  // Reloading that tab opens the project again with the same pass.
  const reloaded = openSharePage({ storageFails: true, tab: page.tab })
  try {
    await settle(() => reloaded.workspace())
    assert.deepEqual(reloaded.share.passes, ['member-pass', 'fresh-pass'])
  } finally {
    reloaded.close()
  }
})

test('a pass handed over by the member’s own Möbius works in this tab even when the browser can’t keep it', async () => {
  const handed = 'handed-pass-0123456789abcdef'
  const page = openSharePage({ hash: `#access=${handed}`, storageFails: true })
  try {
    await settle(() => page.workspace())
    assert.deepEqual(page.addresses, ['/shared/project/project-9'])
    assert.deepEqual(page.share.renewed, ['project-9'])
    assert.deepEqual(page.share.passes, [handed, 'fresh-pass'])
  } finally {
    page.close()
  }
  const reloaded = openSharePage({ storageFails: true, tab: page.tab })
  try {
    await settle(() => reloaded.workspace())
    assert.deepEqual(reloaded.share.passes, ['fresh-pass', 'fresh-pass'])
  } finally {
    reloaded.close()
  }
})

test('a tab that loses a renewal race to another tab follows the browser’s pass, and goes on renewing it', async () => {
  const realNow = Date.now
  let now = realNow()
  Date.now = () => now
  let issued = 0
  const opened = signedPass('member-a', 1000)
  const sibling = signedPass('member-a', 2000)
  const pass = n => signedPass('member-a', 2000 + (n - 1) * 100)
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: opened, invite: 'digest' } },
    session: {
      renew: async id => {
        globalThis.__shareSession.renewed.push(id)
        issued += 1
        // Another tab renewed the same pass first and kept its answer.
        if (issued === 1) globalThis.__sharePage.values.set(SESSION_KEY, JSON.stringify({ token: sibling, invite: 'digest' }))
        return ok({ access_token: pass(issued) })
      },
    },
  })
  try {
    await flush()
    assert.deepEqual(page.share.passes, [opened, sibling])
    assert.deepEqual(page.kept(), { token: sibling, invite: 'digest' })

    // A day on, this tab renews the pass the browser keeps, and keeps the answer.
    now += 25 * 60 * 60 * 1000
    const [{ fn: hourly }] = [...page.timers.values()]
    await hourly()
    assert.deepEqual(page.share.passes, [opened, sibling, pass(2)])
    assert.deepEqual(page.kept(), { token: pass(2), invite: 'digest' })
  } finally {
    Date.now = realNow
    page.close()
  }
})

test('a tab goes on as the member it opened as when the project was joined again under another membership', async () => {
  const realNow = Date.now
  let now = realNow()
  Date.now = () => now
  const opened = signedPass('member-a', 1000)
  const renewed = signedPass('member-a', 3000)
  const otherMember = { token: signedPass('member-b', 2000), invite: 'digest-b' }
  let issued = 0
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: opened, invite: 'digest-a' } },
    session: {
      renew: async id => {
        globalThis.__shareSession.renewed.push(id)
        issued += 1
        // Another tab joined the same project through another invitation.
        if (issued === 2) globalThis.__sharePage.values.set(SESSION_KEY, JSON.stringify(otherMember))
        return ok({ access_token: issued === 1 ? signedPass('member-a', 2000) : renewed })
      },
    },
  })
  try {
    await flush()
    now += 25 * 60 * 60 * 1000
    const [{ fn: hourly }] = [...page.timers.values()]
    await hourly()
    assert.equal(page.share.passes.at(-1), renewed)
    assert.deepEqual(page.kept(), otherMember)

    // Its Leave ends its own membership and leaves the other one's pass kept.
    page.share.answers.push(true)
    await page.workspace().props.exit.onClick()
    await flush()
    assert.ok(page.leftScreen())
    assert.deepEqual(page.kept(), otherMember)
  } finally {
    Date.now = realNow
    page.close()
  }
})

test('a tab opened before passes were kept for the browser keeps its pass across reloads when the browser can’t keep it', async () => {
  const tab = new Map([[SESSION_KEY, 'member-pass']])
  const first = openSharePage({ storageFails: true, tab })
  try {
    await settle(() => first.workspace())
    assert.deepEqual(first.share.passes, ['member-pass', 'fresh-pass'])
    // The tab's copy follows the renewal.
    assert.equal(tab.get(SESSION_KEY), 'fresh-pass')
  } finally {
    first.close()
  }
  // Reloading the same tab opens the project again with it.
  const reloaded = openSharePage({
    storageFails: true, tab,
    session: { renew: async () => ended() },
  })
  try {
    await settle(() => reloaded.endedScreen())
    assert.deepEqual(reloaded.share.passes, ['fresh-pass'])
    // Once the session ends the tab's copy goes too.
    assert.equal(tab.size, 0)
  } finally {
    reloaded.close()
  }
})

test('a Leave still waiting when the session ends settles on the end screen, with nothing to try again', async () => {
  let answer
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: {
      leave: id => {
        page.share.left.push(id)
        return new Promise((_resolve, reject) => { answer = reject })
      },
    },
  })
  try {
    await flush()
    page.share.answers.push(true)
    const leaving = page.workspace().props.exit.onClick()
    await flush()
    // Another request meets the ended session, then the Leave fails late.
    page.listeners.get('mobius:ephemeral-auth-expired')()
    answer(new TypeError('Failed to fetch'))
    await leaving
    await flush()
    assert.deepEqual(page.share.asked.map(question => question.title), ['Leave this project?'])
    assert.ok(page.endedScreen())
    assert.deepEqual(page.share.left, ['project-9'])
  } finally {
    page.close()
  }
})

test('the Try again question closes when the session ends while it is open', async () => {
  let reply
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: { leave: async () => { throw new TypeError('Failed to fetch') } },
  })
  try {
    await flush()
    page.share.confirm = async options => {
      page.share.asked.push(options)
      return options.title === 'Leave this project?' ? true : new Promise(resolve => { reply = resolve })
    }
    page.share.cancel = () => { page.share.cancelled += 1; reply(false) }
    const leaving = page.workspace().props.exit.onClick()
    await settle(() => page.share.asked.length === 2)
    assert.equal(page.share.asked[1].title, 'Couldn’t confirm you left')
    page.listeners.get('mobius:ephemeral-auth-expired')()
    assert.equal(page.share.cancelled, 1)
    await leaving
    await flush()
    assert.equal(page.share.asked.length, 2)
    assert.ok(page.endedScreen())
  } finally {
    page.close()
  }
})

test('a Leave refused for a pass renewed while it waited asks again with the current pass, not the guest', async () => {
  const realNow = Date.now
  let now = realNow()
  Date.now = () => now
  let attempts = 0
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: {
      renew: async id => {
        const { renewed } = globalThis.__shareSession
        renewed.push(id)
        return ok({ access_token: `fresh-pass-${renewed.length}` })
      },
      leave: async id => {
        page.share.left.push(id)
        attempts += 1
        if (attempts > 1) return { ok: true, status: 204 }
        // The tab renews its pass while this Leave waits, and the request
        // layer hands back the refusal of the pass it replaced.
        now += 25 * 60 * 60 * 1000
        await [...page.timers.values()][0].fn()
        return { ok: false, status: 401 }
      },
    },
  })
  try {
    await flush()
    page.share.answers.push(true)
    await page.workspace().props.exit.onClick()
    await flush()
    assert.deepEqual(page.share.passes, ['member-pass', 'fresh-pass-1', 'fresh-pass-2'])
    assert.deepEqual(page.share.left, ['project-9', 'project-9'])
    assert.equal(page.share.asked.length, 1)
    assert.ok(page.leftScreen())
  } finally {
    Date.now = realNow
    page.close()
  }
})

test('a Leave refused for the pass it still holds is not sent again on its own', async () => {
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: {
      leave: async id => {
        page.share.left.push(id)
        // A refusal the request layer handed back with the pass unchanged.
        return { ok: false, status: 401 }
      },
    },
  })
  try {
    await flush()
    page.share.answers.push(true, false)
    await page.workspace().props.exit.onClick()
    await flush()
    assert.deepEqual(page.share.left, ['project-9'])
    assert.deepEqual(page.share.asked.map(question => question.title), ['Leave this project?', 'Couldn’t confirm you left'])
    assert.ok(page.workspace())
  } finally {
    page.close()
  }
})

test('a reloaded tab comes back as the member it was, and its Leave ends only that membership', async () => {
  const own = signedPass('member-a', 2000)
  const otherMember = { token: signedPass('member-b', 9000), invite: 'digest-b' }
  let leftWith = ''
  const page = openSharePage({
    // The project was joined again through another invitation in another
    // tab, whose pass the browser now keeps; this tab worked as member-a.
    stored: { [SESSION_KEY]: otherMember },
    tab: new Map([[SESSION_KEY, own]]),
    session: {
      renew: async id => { globalThis.__shareSession.renewed.push(id); return ok({ access_token: signedPass('member-a', 3000) }) },
      leave: async id => { page.share.left.push(id); leftWith = page.share.passes.at(-1); return { ok: true, status: 204 } },
    },
  })
  try {
    await flush()
    assert.deepEqual(page.share.passes, [own, signedPass('member-a', 3000)])
    assert.deepEqual(page.kept(), otherMember)
    assert.equal(page.tab.get(SESSION_KEY), signedPass('member-a', 3000))
    page.share.answers.push(true)
    await page.workspace().props.exit.onClick()
    await flush()
    assert.ok(page.leftScreen())
    assert.equal(leftWith, signedPass('member-a', 3000))
    assert.deepEqual(page.kept(), otherMember)
    assert.equal(page.tab.has(SESSION_KEY), false)
  } finally {
    page.close()
  }
})

test('a renewal that got no answer is tried again on a later check, not a day later', async () => {
  const realNow = Date.now
  let now = realNow()
  Date.now = () => now
  let reachable = false
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: {
      renew: async id => {
        globalThis.__shareSession.renewed.push(id)
        if (!reachable) throw new DOMException('signal timed out', 'TimeoutError')
        return ok({ access_token: 'fresh-pass' })
      },
    },
  })
  try {
    await flush()
    assert.ok(page.workspace())
    assert.deepEqual(page.share.passes, ['member-pass'])
    const [{ fn: hourly }] = [...page.timers.values()]

    // Coming straight back to the tab does not ask again at once.
    now += 60 * 1000
    await page.documentListeners.get('visibilitychange')()
    assert.equal(page.share.renewed.length, 1)

    // The next hourly check does, and the renewed pass then lasts the day.
    reachable = true
    now += 60 * 60 * 1000
    await hourly()
    assert.equal(page.share.renewed.length, 2)
    assert.deepEqual(page.kept(), { token: 'fresh-pass' })
    now += 60 * 60 * 1000
    await hourly()
    assert.equal(page.share.renewed.length, 2)
  } finally {
    Date.now = realNow
    page.close()
  }
})

test('one Leave runs at a time', async () => {
  let answer
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: {
      leave: id => {
        page.share.left.push(id)
        return new Promise(resolve => { answer = resolve })
      },
    },
  })
  try {
    await flush()
    page.share.answers.push(true, true)
    const exit = page.workspace().props.exit
    const first = exit.onClick()
    await flush()
    await exit.onClick()
    assert.equal(page.share.asked.length, 1)
    assert.deepEqual(page.share.left, ['project-9'])
    answer({ ok: true, status: 204 })
    await first
    await flush()
    assert.ok(page.leftScreen())
  } finally {
    page.close()
  }
})

test('a guest can leave a project that was deleted, from the screen that cannot open it', async () => {
  const page = openSharePage({
    stored: { [SESSION_KEY]: { token: 'member-pass' } },
    session: { renew: async () => ({ ok: false, status: 404, json: async () => ({ detail: 'Project not found.' }) }) },
  })
  try {
    await flush()
    // No fresh pass for a deleted project: the page still opens with the kept one.
    assert.deepEqual(page.share.passes, ['member-pass'])
    page.share.answers.push(true)
    await page.workspace().props.exit.onClick()
    await flush()
    assert.deepEqual(page.share.left, ['project-9'])
    assert.ok(page.leftScreen())
  } finally {
    page.close()
  }

  // The project screen that cannot open it offers the same way out.
  const projectId = 'project-13'
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryOnMount: false } } })
  for (const queryKey of [['projects', 'detail', projectId], ['projects', 'collaboration', projectId]]) {
    client.getQueryCache().build(client, { queryKey })
      .setState({ status: 'error', error: Object.assign(new Error('Project not found.'), { status: 404 }) })
  }
  const leave = () => {}
  const screen = props => renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(MemberProject, { projectId, ...props })))
  assert.match(screen({ onLeave: leave }), /Try again<\/button><button type="button"[^>]*>Leave project<\/button>/)
  assert.doesNotMatch(screen({}), /Leave/)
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

test('leaving with unsaved Settings text offers it to copy and keeps nothing behind; staying keeps it', async () => {
  const page = openSharePage({ stored: { [SESSION_KEY]: { token: 'member-pass' } } })
  const drafts = projectDraftStore('project-9')
  try {
    await flush()
    drafts.update('AGENTS.md', { text: 'my rules', revision: 'r1', base: '' })
    reportUnsavedKnowledge('guest-editor', [{ path: 'AGENTS.md', label: 'Instructions', text: 'my rules' }])
    const exit = page.workspace().props.exit
    // Cancelled, then not confirmed by the server: still here, still kept.
    await exit.onClick()
    page.share.leave = async () => ({ ok: false, status: 503 })
    page.share.answers.push(true, false)
    await exit.onClick()
    await flush()
    assert.ok(page.workspace())
    assert.equal(drafts.get()['AGENTS.md'].text, 'my rules')

    page.share.leave = async () => ({ ok: true, status: 204 })
    page.share.answers.push(true)
    await exit.onClick()
    await flush()
    assert.ok(page.leftScreen())
    assert.deepEqual(page.all().find(element => element.type === UnsavedTextToCopy).props.drafts.map(entry => entry.text), ['my rules'])
    assert.deepEqual(drafts.get(), {}, 'the browser no longer asks for a project they left')
  } finally {
    reportUnsavedKnowledge('guest-editor', [])
    drafts.clear()
    page.close()
  }
})

test('Copy on the end screen says so only when the text was copied', async () => {
  const drafts = [{ path: 'notes.md', label: 'File', text: 'my last words' }]
  const view = renderHook(() => UnsavedTextToCopy({ drafts, onDone() {} }))
  const all = () => elementsOf(view.result.current)
  const button = label => all().find(element => element.props.children === label)
  const alert = () => all().find(element => element.props.role === 'alert')
  // Nothing in Node can copy.
  button('Copy').props.onClick()
  await flush()
  assert.match(alert().props.children, /Couldn’t copy/)
  assert.ok(button('Copy'), 'the button does not claim it')
  const clipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async () => {} } })
  try {
    button('Copy').props.onClick()
    await flush()
    assert.ok(button('Copied'))
    assert.equal(alert(), undefined)
  } finally {
    if (clipboard) Object.defineProperty(navigator, 'clipboard', clipboard)
    else delete navigator.clipboard
    view.unmount?.()
  }
})

test('when a guest’s session ends, the end screen offers their unsaved Knowledge text to copy, and nothing else', async () => {
  const page = openSharePage({ stored: { [SESSION_KEY]: { token: 'member-pass' } } })
  try {
    await flush()
    // The guest's Knowledge editor holds an unsaved draft when access is revoked.
    reportUnsavedKnowledge('guest-editor', [{ path: 'AGENTS.md', label: 'Instructions', text: 'my unsaved rules' }])
    const { all, listeners, view } = page
    assert.ok(page.workspace())
    projectDraftStore('project-9').update('AGENTS.md', { text: 'my unsaved rules', revision: 'r1', base: '' })
    // The request layer reports the revoked session.
    listeners.get('mobius:ephemeral-auth-expired')()
    assert.deepEqual(projectDraftStore('project-9').get(), {})
    // The workspace goes, and with it the editor's report.
    reportUnsavedKnowledge('guest-editor', [])
    view.rerender()
    assert.equal(page.workspace(), undefined)
    assert.equal(page.kept(), null)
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
    page.close()
  }
})
