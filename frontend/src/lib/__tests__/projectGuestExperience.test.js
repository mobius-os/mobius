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
const { reportUnsavedText, unsavedTextSnapshot } = await vite.ssrLoadModule('/src/lib/unsavedText.js')
const { KEPT_FILE_DRAFT_PREFIX, fileDraftKeeper } = await vite.ssrLoadModule('/src/lib/projectFileDrafts.js')
const { beginEphemeralAuth, setEphemeralAuthSession } = await vite.ssrLoadModule('/src/api/client.js')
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
  assert.match(row(member), /class="drawer__item project-chat-row drawer__item--active" aria-current="page"><span class="drawer__item-text">New chat<\/span><small class="project-chat-row__status">Shared<\/small><\/button>/)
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

// A tab's own storage over `values`, as a browser's: it lists its entries.
function tabStorage(values) {
  return {
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => {
      // A tab whose storage filled up (`values.full`) takes nothing more,
      // and one with little room left refuses what `values.refuses` names.
      if (values.full || values.refuses?.(key, String(value))) throw new Error('QuotaExceededError')
      values.set(key, String(value))
    },
    removeItem: key => values.delete(key),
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
    removeEventListener: type => listeners.delete(type),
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
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, writable: true, value: tabStorage(tabValues) })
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
    // Once the session ends the tab's copy goes too; what the tab keeps is
    // only which session ended, for its end screen.
    assert.deepEqual([...tab.keys()], ['mobius:project-ended:project-9'])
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
  assert.match(screen({ onBack: leave, backLabel: 'Leave' }), /Try again<\/button><button type="button">Leave<\/button>/)
  assert.doesNotMatch(screen({}), /Leave/)
})

test('unsaved Knowledge text is held by file, replaced on each report, and forgotten with []', () => {
  reportUnsavedText('a', [{ path: 'AGENTS.md', label: 'Instructions', text: 'one' }])
  reportUnsavedText('b', [{ path: '.mobius/memory.md', label: 'Memory', text: 'notes' }])
  reportUnsavedText('a', [{ path: 'AGENTS.md', label: 'Instructions', text: 'two' }])
  assert.deepEqual(unsavedTextSnapshot().map(entry => entry.text).sort(), ['notes', 'two'])
  reportUnsavedText('a', [])
  reportUnsavedText('b', [])
  assert.deepEqual(unsavedTextSnapshot(), [])
})

test('when a guest’s session ends, the end screen offers their unsaved Knowledge text to copy, and nothing else', async () => {
  const page = openSharePage({ stored: { [SESSION_KEY]: { token: 'member-pass' } } })
  try {
    await flush()
    // The guest's Knowledge editor holds an unsaved draft when access is revoked.
    reportUnsavedText('guest-editor', [{ path: 'AGENTS.md', label: 'Instructions', text: 'my unsaved rules' }])
    const { all, listeners, view } = page
    assert.ok(page.workspace())
    // The request layer reports the revoked session.
    listeners.get('mobius:ephemeral-auth-expired')()
    // The workspace goes, and with it the editor's report.
    reportUnsavedText('guest-editor', [])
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

// A link guest's pass names the project and membership it is for.
const guestPass = ({ project = 'project-9', member = 'm1' } = {}) => (
  `h.${Buffer.from(JSON.stringify({ project_id: project, project_member: member })).toString('base64url')}.s`
)

// The page of member m1 of project-9 in a guest's tab (`tab`, kept across
// reloads): signed in with a pass kept for the browser that renews as the
// same membership, or with no pass left (`signedIn: false`).
const LATER = 4_102_444_800
function openGuestPage({ tab = new Map(), signedIn = true, session = {} } = {}) {
  return openSharePage({
    tab,
    stored: signedIn ? { [SESSION_KEY]: { token: signedPass('m1', LATER) } } : {},
    session: { renew: async () => ok({ access_token: signedPass('m1', LATER + 60) }), ...session },
  })
}

// The text of every file draft kept in a tab's storage.
const keptTexts = tab => [...tab.entries()]
  .filter(([key]) => key.startsWith(KEPT_FILE_DRAFT_PREFIX))
  .map(([, value]) => JSON.parse(value).content)
  .sort()

// Typing kept in `tab` while a session (`pass`) was signed in. The project
// page runs as a link guest (App.jsx), so typing is kept in the tab, never
// in the owner's storage. Returns the editor that kept it (`writer`), which
// an open editor reports with its text.
function keepGuestTyping(tab, path, content, { pass = guestPass(), scope = 'member:project-9' } = {}) {
  beginEphemeralAuth()
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage')
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, writable: true, value: tabStorage(tab) })
  try {
    setEphemeralAuthSession(pass, null)
    const keeper = fileDraftKeeper(scope)
    keeper.note({ [path]: { content, baseline: '', revision: 'r1' } })
    keeper.flush()
    return keeper.writer
  } finally {
    if (saved) Object.defineProperty(globalThis, 'sessionStorage', saved)
    else delete globalThis.sessionStorage
  }
}

const rescueOf = page => page.all().find(element => element.type === UnsavedTextToCopy)
const offered = page => (rescueOf(page)?.props.drafts ?? []).map(({ path, label, text }) => ({ path, label, text }))

// The page opened on its project, then the session ends there.
async function endSessionOn(page) {
  await settle(() => page.workspace())
  assert.ok(page.workspace())
  page.listeners.get('mobius:ephemeral-auth-expired')()
  // The workspace goes, and with it the editors' reports.
  reportUnsavedText('guest-finder', [])
  page.view.rerender()
}

// The guest leaves from the page opened on its project.
async function leaveFrom(page) {
  await settle(() => page.workspace())
  page.share.answers.push(true)
  await page.workspace().props.exit.onClick()
  await flush()
  reportUnsavedText('guest-finder', [])
  page.view.rerender()
}

test('when a guest’s session ends, the end screen offers their file typing too, open or kept in the tab, and Done forgets it', async () => {
  const tab = new Map()
  // Typing kept since a reload, in a file not reopened; and a file open now,
  // whose kept copy is older than what its editor holds.
  keepGuestTyping(tab, 'notes/plan.md', 'my plan')
  const writer = keepGuestTyping(tab, 'open.md', 'older typing')
  const page = openGuestPage({ tab })
  try {
    reportUnsavedText('guest-finder', [{ path: 'open.md', label: 'File', text: 'typing in the open file', writer }])
    await endSessionOn(page)
    assert.deepEqual([...page.values.keys()], [])
    assert.deepEqual(offered(page), [
      { path: 'open.md', label: 'File', text: 'typing in the open file' },
      { path: 'notes/plan.md', label: 'File', text: 'my plan' },
    ])
    rescueOf(page).props.onDone()
    page.view.rerender()
    assert.equal(rescueOf(page), undefined)
    assert.deepEqual(keptTexts(tab), [])
  } finally {
    page.close()
  }
})

test('a guest’s typing kept before their pass was renewed is still theirs when the session ends', async () => {
  const tab = new Map()
  keepGuestTyping(tab, 'notes/plan.md', 'typed under the first pass', { pass: signedPass('m1', LATER) })
  const page = openGuestPage({ tab })
  try {
    await endSessionOn(page)
    // The page renewed the pass as it opened: the same membership.
    assert.deepEqual(page.share.passes, [signedPass('m1', LATER), signedPass('m1', LATER + 60)])
    assert.deepEqual(offered(page), [{ path: 'notes/plan.md', label: 'File', text: 'typed under the first pass' }])
  } finally {
    page.close()
  }
})

test('a guest’s end screen reloaded after expiry offers the text as it was when the session ended, newer than the last kept copy', async () => {
  const tab = new Map()
  const writer = keepGuestTyping(tab, 'open.md', 'older typing')
  keepGuestTyping(tab, 'notes/plan.md', 'my plan')
  const page = openGuestPage({ tab })
  // Typed after the last pause: only the open editor holds it.
  reportUnsavedText('guest-finder', [{ path: 'open.md', label: 'File', text: 'newest typing', writer }])
  await endSessionOn(page)
  page.close()
  const reloaded = openGuestPage({ tab, signedIn: false })
  try {
    assert.ok(reloaded.endedScreen())
    assert.deepEqual(offered(reloaded), [
      { path: 'open.md', label: 'File', text: 'newest typing' },
      { path: 'notes/plan.md', label: 'File', text: 'my plan' },
    ])
    rescueOf(reloaded).props.onDone()
  } finally { reloaded.close() }
  // Done: a later reload offers nothing.
  const again = openGuestPage({ tab, signedIn: false })
  try {
    assert.deepEqual(offered(again), [])
    assert.deepEqual(keptTexts(tab), [])
  } finally {
    again.close()
  }
})

test('a guest who leaves is offered the typing they had not saved, and again after a reload', async () => {
  const tab = new Map()
  const writer = keepGuestTyping(tab, 'open.md', 'older typing')
  const page = openGuestPage({ tab })
  reportUnsavedText('guest-finder', [{ path: 'open.md', label: 'File', text: 'last words', writer }])
  try {
    await leaveFrom(page)
    assert.ok(page.leftScreen())
    assert.deepEqual(page.share.left, ['project-9'])
    assert.deepEqual(offered(page), [{ path: 'open.md', label: 'File', text: 'last words' }])
  } finally {
    page.close()
  }
  const reloaded = openGuestPage({ tab, signedIn: false })
  try {
    assert.deepEqual(offered(reloaded), [{ path: 'open.md', label: 'File', text: 'last words' }])
  } finally {
    reloaded.close()
  }
})

test('a kept copy at the path another file is open at now is offered on its own: the path does not make them one', async () => {
  const tab = new Map()
  // Typing kept for a file that was moved away since (a remote rename this
  // tab never saw), and the file now at that path, open with its own typing.
  keepGuestTyping(tab, 'open.md', 'typing for the moved file')
  const page = openGuestPage({ tab })
  try {
    reportUnsavedText('guest-finder', [{ path: 'open.md', label: 'File', text: 'typing in the new file', writer: 'another-editor' }])
    await endSessionOn(page)
    assert.deepEqual(offered(page), [
      { path: 'open.md', label: 'File', text: 'typing in the new file' },
      { path: 'open.md', label: 'File', text: 'typing for the moved file' },
    ])
    // Each has its own field and Copy.
    const keys = rescueOf(page).props.drafts.map(entry => entry.key ?? `${entry.label}:${entry.path}`)
    assert.equal(new Set(keys).size, 2)
  } finally {
    page.close()
  }
})

test('a guest’s end screen reloaded after their tab filled up still offers their kept typing', async () => {
  const tab = new Map()
  keepGuestTyping(tab, 'notes/plan.md', 'my plan')
  const page = openGuestPage({ tab })
  await settle(() => page.workspace())
  // By the time the session ends, the tab has no room left for anything.
  reportUnsavedText('guest-finder', [{ path: 'open.md', label: 'File', text: 'newest typing', writer: 'open-editor' }])
  tab.full = true
  await endSessionOn(page)
  assert.deepEqual(offered(page), [
    { path: 'open.md', label: 'File', text: 'newest typing' },
    { path: 'notes/plan.md', label: 'File', text: 'my plan' },
  ])
  page.close()
  const reloaded = openGuestPage({ tab, signedIn: false })
  try {
    // What only the open editor held is gone with the page; what was kept is not.
    assert.deepEqual(offered(reloaded), [{ path: 'notes/plan.md', label: 'File', text: 'my plan' }])
  } finally {
    reloaded.close()
  }
})

test('a guest’s end screen reloaded after a tab full from the start still offers their kept typing, once the ending makes room for its session', async () => {
  const tab = new Map()
  keepGuestTyping(tab, 'notes/plan.md', 'my plan')
  // Already full as the page opens: which session this tab holds is not written then.
  tab.refuses = key => key.startsWith('mobius:project-ended:')
  const page = openGuestPage({ tab })
  await settle(() => page.workspace())
  assert.equal([...tab.keys()].some(key => key.startsWith('mobius:project-ended:')), false)
  // The ending frees room for the session, not for the open editor's large text.
  reportUnsavedText('guest-finder', [{ path: 'open.md', label: 'File', text: 'newest typing', writer: 'open-editor' }])
  tab.refuses = (_key, value) => value.includes('newest typing')
  await endSessionOn(page)
  page.close()
  const reloaded = openGuestPage({ tab, signedIn: false })
  try {
    assert.deepEqual(offered(reloaded), [{ path: 'notes/plan.md', label: 'File', text: 'my plan' }])
  } finally {
    reloaded.close()
  }
})

test('an end screen that cannot tell which session ended offers no one’s kept typing', () => {
  // Typing a guest of this project kept in the tab, but no record of a
  // session ending here.
  const tab = new Map()
  keepGuestTyping(tab, 'notes/plan.md', 'a guest’s plan')
  const page = openGuestPage({ tab, signedIn: false })
  try {
    assert.ok(page.endedScreen())
    assert.deepEqual(offered(page), [])
  } finally {
    page.close()
  }
})

test('a guest’s end screen offers only their own session’s typing: not an earlier guest’s in this tab, nor another project’s', async () => {
  const tab = new Map()
  keepGuestTyping(tab, 'notes/plan.md', 'my plan')
  keepGuestTyping(tab, 'notes/plan.md', 'an earlier guest’s plan', { pass: guestPass({ member: 'm0' }) })
  keepGuestTyping(tab, 'other.md', 'another project', { pass: guestPass({ project: 'project-7', member: 'm5' }), scope: 'member:project-7' })
  const page = openGuestPage({ tab })
  try {
    await endSessionOn(page)
    assert.deepEqual(offered(page), [{ path: 'notes/plan.md', label: 'File', text: 'my plan' }])
    rescueOf(page).props.onDone()
    assert.deepEqual(keptTexts(tab), ['another project'])
  } finally {
    page.close()
  }
})

test('an Instructions draft and a file’s typing for the same file are both offered, each with its own field', () => {
  const markup = renderToStaticMarkup(React.createElement(UnsavedTextToCopy, {
    drafts: [{ path: 'AGENTS.md', label: 'Instructions', text: 'rules' }, { path: 'AGENTS.md', label: 'File', text: 'file typing' }],
    onDone() {},
  }))
  assert.match(markup, /for="unsaved-0"[\s\S]*id="unsaved-0"[^>]*>rules<[\s\S]*for="unsaved-1"[\s\S]*id="unsaved-1"[^>]*>file typing</)
})
