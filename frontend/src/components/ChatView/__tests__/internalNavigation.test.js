import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { renderHook } from '../hooks/__tests__/react-hook-shim.mjs'
import useAppIntentNavigation from '../../Shell/useAppIntentNavigation.js'
import { openInternalLink } from '../internalLink.js'

const read = relative => readFileSync(new URL(relative, import.meta.url), 'utf8')

test('a chat markdown link opens in place, and in a new tab when the shell has no place for it', () => {
  const source = read('../markdown/InlineContent.jsx')

  // Which clicks are taken over is pinned by behaviour in internalLink.test.js.
  assert.match(source, /onClick=\{event => openInternalLink\(event, href, onInternalNav\)\}/)
  assert.match(source, /target="_blank"/)
  assert.match(source, /rel="noopener noreferrer"/)
})

// A link that is taken over but never opened looks dead: no page, no message.
test('every place a link names is opened when the click is taken over', async () => {
  const opened = []
  const { result } = renderHook(useAppIntentNavigation, {
    appsRef: { current: [{ id: 42, slug: 'pages' }] },
    refreshApps: async () => [],
    notifyShell: () => {},
    setAppIntents: () => {},
    navToRef: { current: (...args) => opened.push(args) },
    requestComposer: () => {},
    openSettingsSection: section => opened.push(['settings', section]),
    openProjectTarget: id => { if (id) opened.push(['project', id]) },
    openSharedChatsRef: { current: () => opened.push(['shared']) },
    openFileTarget: ({ filePath, line }) => opened.push(['file', filePath, line]),
  })
  const places = [
    ['/shell/?app=pages', ['canvas', { appId: 42 }]],
    ['/shell/?chat=c1', ['chat', { chatId: 'c1' }]],
    ['/chat/c1', ['chat', { chatId: 'c1' }]],
    ['/shell/?settings=github', ['settings', 'github']],
    ['/shell/?project=garden', ['project', 'garden']],
    ['/shell/?project=garden&result=site', ['artifact', { projectId: 'garden', artifactId: 'site' }]],
    ['/shell/?projects=1', ['projects']],
    ['/shell/?drawer=shared', ['shared']],
    ['/shell/?file=%2Fdata%2Freport.md&line=12', ['file', '/data/report.md', 12]],
  ]
  const priorWindow = globalThis.window
  globalThis.window = { location: new URL('https://mobius.test/shell/?chat=current') }
  try {
    for (const [href, place] of places) {
      const click = { button: 0, preventDefault() {} }
      assert.equal(openInternalLink(click, href, result.current.handleChatInternalNav), true, href)
      await Promise.resolve()
      assert.deepEqual(opened.splice(0), [place], href)
    }
  } finally {
    globalThis.window = priorWindow
  }
})

test('shell intent callbacks keep identity while navTo changes per render', async () => {
  const calls = []
  let refreshedApps = []
  const navToRef = { current: (...args) => calls.push(['first', ...args]) }
  const params = {
    appsRef: { current: [{ id: 42, slug: 'pages' }] },
    refreshApps: async () => refreshedApps,
    notifyShell: (...args) => calls.push(['notice', ...args]),
    setAppIntents: (update) => calls.push(['intent', update({})]),
    navToRef,
  }
  const { result, rerender } = renderHook(useAppIntentNavigation, params)
  const firstOpen = result.current.openAppWithIntent
  const firstInternalNav = result.current.handleChatInternalNav

  navToRef.current = (...args) => calls.push(['latest', ...args])
  rerender({ ...params })

  assert.strictEqual(result.current.openAppWithIntent, firstOpen)
  assert.strictEqual(result.current.handleChatInternalNav, firstInternalNav)
  await result.current.openAppWithIntent('42', null)
  await result.current.openAppWithIntent('42', 'review:r1', () => true, { paneId: 'pane-9' })
  result.current.handleChatInternalNav(new URL('https://mobius.test/shell/?chat=c1'))
  assert.deepEqual(calls, [
    ['latest', 'canvas', { appId: 42 }],
    ['intent', { 42: { intent: 'review:r1', nonce: calls[1][1][42].nonce } }],
    ['latest', 'canvas', { appId: 42, paneId: 'pane-9' }],
    ['latest', 'chat', { chatId: 'c1' }],
  ])

  params.appsRef.current = []
  refreshedApps = [{ id: 43, slug: 'delayed' }]
  await result.current.openAppWithIntent('delayed', null, () => false)
  assert.equal(calls.length, 4, 'cancelled delayed resolution must not navigate')

  params.appsRef.current = []
  refreshedApps = []
  await result.current.openAppWithIntent('missing', null)
  assert.deepEqual(calls.at(-1), [
    'notice',
    'App is not installed yet.',
    { variant: 'info' },
  ])
})

test('an in-chat link with a non-id chat does not navigate', () => {
  const calls = []
  const { result } = renderHook(useAppIntentNavigation, {
    appsRef: { current: [] },
    refreshApps: async () => [],
    notifyShell: (...args) => calls.push(['notice', ...args]),
    setAppIntents: () => {},
    navToRef: { current: (...args) => calls.push(args) },
    requestComposer: (...args) => calls.push(['composer', ...args]),
  })
  result.current.handleChatInternalNav(
    new URL('https://mobius.test/shell/?chat=..%2Fstorage%2Fapps%2F7%2Ffake-chat.json%3F'),
    { draft: 'hello' },
  )
  assert.deepEqual(calls, [])
})

test('internal navigation crosses stable markdown memo boundaries', () => {
  const chatView = read('../ChatView.jsx')
  const message = read('../MsgContent.jsx')
  const renderer = read('../markdown/BlockRenderer.jsx')
  const blocks = read('../markdown/blocks.jsx')

  assert.match(chatView, /const handleInternalNav = useCallback/)
  assert.match(message, /prev\.onInternalNav === next\.onInternalNav/)
  assert.match(renderer, /<MemoBlock[\s\S]*onInternalNav=\{onInternalNav\}/)
  assert.match(blocks, /prev\.onInternalNav === next\.onInternalNav/)
})

test('shell resolves raw deep-link app targets through the intent rail', () => {
  const shell = read('../../Shell/Shell.jsx')
  const intentNavigation = read('../../Shell/useAppIntentNavigation.js')
  const pane = read('../../Shell/PaneChatView.jsx')

  assert.match(intentNavigation, /const openAppWithIntent = useCallback/)
  assert.match(intentNavigation, /findAppForOpenTarget\(updatedApps, target\)/)
  assert.match(intentNavigation, /navToRef\.current\('canvas'/)
  assert.match(intentNavigation, /\}, \[refreshApps, notifyShell\]\)/)
  assert.match(intentNavigation, /\}, \[openAppWithIntent, openSettingsSection, openShellTarget, requestComposer\]\)/)
  assert.match(shell, /if \(Number\.isFinite\(deepLink\.appId\)\)/)
  assert.match(shell, /navigationEpochRef\.current === startedAtEpoch/)
  const numericBoot = shell.slice(
    shell.indexOf('if (Number.isFinite(deepLink.appId))'),
    shell.indexOf('const startedAtEpoch'),
  )
  assert.doesNotMatch(numericBoot, /navTo|openAppWithIntent/)
  assert.match(shell, /onInternalNav=\{handleChatInternalNav\}/)
  assert.match(pane, /onInternalNav=\{onInternalNav\}/)
  assert.match(pane, /const target = app\?\.id \?\? app\?\.slug \?\? app/)
  assert.match(pane, /openAppWithIntent\(target, intent, \(\) => true, \{ paneId \}\)/)
})

// Chat ids reach requests from links, app frames and restored storage. A raw
// `/chats/${id}` lets a `../` id climb to another authenticated /api route, so
// every chat request path encodes its id (through chatPath or inline).
test('chat request paths never interpolate a raw chat id', () => {
  const srcRoot = new URL('../../../', import.meta.url)
  const files = []
  const walk = dir => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === '__tests__' || entry.name === 'node_modules') continue
      const child = new URL(entry.name + (entry.isDirectory() ? '/' : ''), dir)
      if (entry.isDirectory()) walk(child)
      else if (/\.(m?js|jsx)$/.test(entry.name)) files.push(child)
    }
  }
  walk(srcRoot)
  const raw = /\/chats\/\$\{(?!encodeURIComponent\()/g
  const offenders = []
  for (const file of files) {
    const source = readFileSync(file, 'utf8')
    if (raw.test(source)) offenders.push(file.pathname.slice(srcRoot.pathname.length))
    raw.lastIndex = 0
  }
  assert.ok(files.length > 100, 'the scan reaches the shell source')
  assert.match(read('../../../api/client.js'), /export function chatPath\(/)
  assert.deepEqual(offenders, [],
    `build these chat paths with chatPath() from api/client.js: ${offenders.join(', ')}`)
})
