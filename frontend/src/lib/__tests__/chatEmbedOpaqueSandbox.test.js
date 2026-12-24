import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const appSource = readFileSync(new URL('../../App.jsx', import.meta.url), 'utf8')
const embedSource = readFileSync(
  new URL('../../components/ChatEmbed/ChatEmbed.jsx', import.meta.url),
  'utf8',
)
const runtimeSource = readFileSync(
  new URL('../../runtime/chat.js', import.meta.url),
  'utf8',
)
const bootstrapSource = readFileSync(
  new URL('../chatEmbedBootstrap.js', import.meta.url),
  'utf8',
)
const composerSource = readFileSync(
  new URL('../../components/ChatView/ComposerPopover.jsx', import.meta.url),
  'utf8',
)
const changesSource = readFileSync(
  new URL('../../components/ChatView/useChatChanges.js', import.meta.url),
  'utf8',
)
const queriesSource = readFileSync(
  new URL('../../hooks/queries.js', import.meta.url),
  'utf8',
)
const indexSource = readFileSync(
  new URL('../../../index.html', import.meta.url),
  'utf8',
)

test('embed route bypasses IndexedDB-backed query persistence in opaque app frames', () => {
  const route = appSource.indexOf('if (EMBED_ROUTE)')
  const plainProvider = appSource.indexOf('<QueryClientProvider', route)
  const persistedProvider = appSource.indexOf('<PersistQueryClientProvider', route)
  assert.ok(route !== -1 && plainProvider > route)
  assert.ok(persistedProvider > plainProvider)
  assert.match(
    appSource.slice(route, persistedProvider),
    /<Suspense fallback=\{null\}>/,
    'the opaque embed must stay blank while its route chunk and capability load',
  )
})

test('runtime INIT carries a one-use bootstrap rather than an owner or app token', () => {
  assert.match(runtimeSource, /bootstrapCapability: grant\.capability/)
  assert.match(runtimeSource, /authorizationId/)
  assert.match(runtimeSource, /targetFrame\.contentWindow\.postMessage\(msg, '\*'\)/)
  assert.match(runtimeSource, /e\.source !== iframe\.contentWindow/)
  assert.match(runtimeSource, /e\.origin !== 'null'/)
  assert.doesNotMatch(runtimeSource, /msg\.token\s*=/)
})

test('runtime updates guidance only through the correlated embed window', () => {
  assert.match(runtimeSource, /setGuidance\(value\)/)
  assert.match(runtimeSource, /type: EMBED_GUIDANCE/)
  assert.match(runtimeSource, /instanceId,[\s\S]*chatId,[\s\S]*guidance/)
  assert.match(embedSource, /msg\.instanceId === instanceIdRef\.current/)
  assert.match(embedSource, /msg\.chatId === chatIdRef\.current/)
  assert.match(embedSource, /authorizedRef\.current/)
  assert.match(
    embedSource,
    /if \(!authorizedRef\.current\) \{\s*setGuidance\(sanitizeEmbedGuidance\(msg\.guidance\)\)/,
    'a refresh INIT must not roll live guidance back to its older payload',
  )
})

test('lazy embed route announces receiver readiness before the runtime mints a grant', () => {
  assert.match(appSource, /beginEmbedBootstrap\(\)/)
  assert.match(bootstrapSource, /event\.source !== window\.parent/)
  assert.match(embedSource, /handoffEmbedBootstrap\(onMessage\)/)
  assert.match(embedSource, /postMessage\(\{ type: BOOTSTRAP_READY \}, '\*'\)/)
  assert.match(runtimeSource, /msg\.type === EMBED_BOOTSTRAP_READY/)
  assert.doesNotMatch(runtimeSource, /addEventListener\('load', sendInit\)/)
})

test('nested renderer stays inert until the server verifies the bootstrap', () => {
  assert.match(embedSource, /\/api\/app-chat-embeds\/session/)
  assert.match(embedSource, /setEphemeralAuthSession\(session\.token, msg\.instanceId\)/)
  assert.match(embedSource, /if \(!authorized \|\| !chatId\) return <div className="chat-embed" aria-hidden="true"/)
  assert.ok(
    embedSource.indexOf('if (!authorized || !chatId)')
      < embedSource.indexOf('<ChatView'),
  )
})

test('opaque embed boot skips service workers and owner browser storage', () => {
  assert.match(appSource, /beginEphemeralAuth\(\)/)
  assert.match(indexSource, /window\.location\.pathname !== '\/shell\/embed\/chat'/)
  assert.doesNotMatch(embedSource, /localStorage\.(?:getItem|setItem|removeItem)/)
})

test('embedded chat never starts the owner app inventory query', () => {
  const changesCall = composerSource.match(
    /const changes = useChatChanges\([\s\S]*?\n  \}\)/,
  )?.[0] || ''
  assert.match(changesCall, /enabled: Boolean\(open && !embedded && chatReady && chatId\)/)
  // Changes reads only this chat's edits, never the owner's app inventory.
  assert.doesNotMatch(changesSource, /appQueries/)
  assert.match(
    queriesSource,
    /function useAppsQuery\(\{ reconcile, enabled = true, staleTime \} = \{\}\)[\s\S]*?\n    enabled,\n/,
  )
})

test('an embedded chat offers condensing and its usage only when its session holds them', () => {
  const chatViewSource = readFileSync(
    new URL('../../components/ChatView/ChatView.jsx', import.meta.url),
    'utf8',
  )
  // The server-verified session's operations, never the opener's say-so.
  assert.match(embedSource, /setOperations\(Array\.isArray\(session\.operations\) \? session\.operations : \[\]\)/)
  assert.match(embedSource, /readOnly=\{!operations\.includes\('chat:send'\)\}/)
  assert.match(embedSource, /embedOperations=\{operations\}/)
  assert.match(chatViewSource, /const canReadUsage = !embedded \|\| Boolean\(embedOperations\?\.includes\('chat:usage'\)\)/)
  assert.match(chatViewSource, /const canCondense = !embedded \|\| Boolean\(embedOperations\?\.includes\('chat:lifecycle'\)\)/)
  assert.match(chatViewSource, /useCompactCommands\(\{[\s\S]*?compactionAvailable: canCondense/)
  assert.match(chatViewSource, /onOpenUsage=\{canReadUsage \?/)
  // The summary and the agent's context read the owner's system prompt and
  // other chats: never offered in an embed (nor drawn: chatPanels.test.js).
  assert.match(chatViewSource, /onOpenInspector=\{embedded \? undefined/)
  assert.match(chatViewSource, /onOpenSummary=\{embedded \? undefined/)
  assert.match(chatViewSource, /<ChatPanels[^>]*embedded=\{embedded\}[^>]*canReadUsage=\{canReadUsage\}/)
})
