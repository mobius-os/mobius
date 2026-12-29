// Source checks on ProviderAuth wiring that no rendered test covers yet.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'

const HERE = dirname(fileURLToPath(import.meta.url))
const SOURCE = readFileSync(
  resolve(HERE, '..', 'ProviderAuth.jsx'),
  'utf8',
)
const CODEX_SOURCE = readFileSync(
  resolve(HERE, '..', 'CodexAuth.jsx'),
  'utf8',
)

test('ProviderAuth exports a component that accepts an `authenticated` prop', () => {
  // Locks in the prop contract so a future refactor that renames
  // the prop without updating consumers fails loudly here.
  assert.ok(/function ProviderAuth\([^)]*\bauthenticated\b/.test(SOURCE),
    `ProviderAuth must take an \`authenticated\` prop (per 036 commit 3b prop-drilling contract).`)
})

test('Claude authorization code has a durable visible label', () => {
  assert.match(SOURCE, /<label className="pa__field" htmlFor=\{authCodeId\}>/,
    'the code input must be associated with a visible label')
  assert.match(SOURCE, /<span className="pa__input-label">Authorization code<\/span>/)
  assert.match(SOURCE, /id=\{authCodeId\}/)
})

test('ProviderAuth treats a successful code exchange as authoritative', () => {
  // /provider/code returns success only after credentials are durable. A
  // synchronous fetchQuery can reuse a fresh cached `false` value (or an
  // in-flight stale request) and reject a valid one-shot code. Publish the
  // committed state, then revalidate it in the background.
  assert.ok(/statuses\.markConnected\(queryClient, 'claude'\)/.test(SOURCE),
    'ProviderAuth must publish successful Claude authentication through the shared cache transition.')
  assert.ok(!/fetchQuery\(/.test(SOURCE),
    'ProviderAuth must not synchronously gate a successful code exchange on cached status.')
})

test('CodexAuth uses the same authoritative cache transition', () => {
  assert.ok(/statuses\.markConnected\(queryClient, 'codex'\)/.test(CODEX_SOURCE),
    'CodexAuth must publish successful Codex authentication through the shared cache transition.')
  assert.ok(!/await authQueries\.provider\.statuses\.refresh/.test(CODEX_SOURCE),
    'CodexAuth must not block successful device auth on an aggregate status refresh.')
})
