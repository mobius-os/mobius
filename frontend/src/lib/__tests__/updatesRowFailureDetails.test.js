/* Apply closes the update review, so Settings' Updates row is the only place
   an attempt's outcome stays readable. Behind the generic repair reason, the
   row keeps what the attempt reported in a closed disclosure. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { PlatformUpdatesView } = await vite.ssrLoadModule('/src/components/SettingsView/PlatformUpdates.jsx')
after(() => vite.close())

const base = {
  cachedPlatform: null, rebuild: null, version: null, phase: 'idle', busy: false,
  reconnecting: false, error: '', errorCode: '', checkResult: '', notice: '',
}
const render = update => renderToStaticMarkup(createElement(PlatformUpdatesView, {
  update: { ...base, ...update }, onOpenChat: () => {},
}))

test('an unexpected Apply result keeps its message under the row repair action', () => {
  const error = 'The update returned an unexpected result. Check its status before trying again.'
  const html = render({ platform: { state: 'available', available: true }, error })
  assert.match(html, /<p>The update needs attention before you try again\.<\/p>/)
  assert.match(html, /<button[^>]*>Ask Möbius<\/button>/)
  assert.match(html, /<details class="platform-updates__failure"><summary>Failure details<\/summary><p>The update returned an unexpected result\. Check its status before trying again\.<\/p><\/details>/)
  assert.doesNotMatch(html, />Review update</, 'an unconfirmed Apply is not offered again')
})

test('a rollback that reported why keeps that reason beside the repair action', () => {
  const html = render({ platform: { state: 'rolled_back', available: true }, error: 'Checks failed on the merged version.' })
  assert.match(html, />Update needs repair</)
  assert.match(html, /<summary>Failure details<\/summary><p>Checks failed on the merged version\.<\/p>/)
})

test('raw output in the reported reason is redacted before it is shown', () => {
  const html = render({ platform: { state: 'rolled_back', available: true },
    error: 'Fetching the release failed: https://bot:fixture-password@example.invalid/mobius.git' })
  assert.match(html, /<summary>Failure details<\/summary><p>Fetching the release failed: https:\/\/\[redacted\]@example\.invalid\/mobius\.git<\/p>/)
  assert.doesNotMatch(html, /fixture-password/)
})

test('no disclosure repeats a reason the row already shows, or appears with no error', () => {
  const refusal = 'Möbius is not on main. Switch back to main before restarting.'
  const offMain = render({ platform: { state: 'ready' }, error: refusal, errorCode: 'platform_source_off_main' })
  assert.match(offMain, /<p>Möbius is not on main\. Switch back to main before restarting\.<\/p>/)
  assert.doesNotMatch(offMain, /Failure details/)
  const rolledBack = render({ platform: { state: 'rolled_back', available: true } })
  assert.match(rolledBack, /The update needs attention before you try again/)
  assert.doesNotMatch(rolledBack, /Failure details/)
})
