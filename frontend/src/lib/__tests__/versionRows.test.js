/** Render and press Settings' Version row against fixed version answers. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { click, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { VersionRowsView } = await vite.ssrLoadModule('/src/components/SettingsView/VersionRows.jsx')
const { LocalChangesBody } = await vite.ssrLoadModule('/src/components/SettingsView/LocalChangesModal.jsx')
afterEach(unmountAll)
after(() => vite.close())

const sha = 'a'.repeat(40)
const main = { channel: 'main', stable_available: true, waiting: null, stable_release: null,
  running: { sha, committed_at: null, version: null, behind: 0 }, local: null }
const stable = { ...main, channel: 'stable', stable_release: { sha, version: 'v0.0.2' },
  running: { ...main.running, version: 'v0.0.2' } }
const changedStable = { ...stable, saved: 2, local: { head_sha: 'b'.repeat(40), comparison_sha: sha, tree_sha: 'd'.repeat(40),
  commits: 3, uncommitted: false, files: 5, insertions: 9, deletions: 2 } }
const hosted = { ...main, stable_available: false }

const row = props => renderToStaticMarkup(createElement(VersionRowsView, { choose: async () => true, ...props }))
const text = html => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ')

/** Mounts the row and records each saved choice; `answer` settles the save. */
function pressable(view, answer = async () => true) {
  const chosen = []
  const element = props => createElement(VersionRowsView, {
    view, choose: channel => { chosen.push(channel); return answer() }, ...props,
  })
  const mounted = mount(element())
  const option = name => mounted.container.querySelectorAll('button').find(node => node.textContent === name)
  return { mounted, element, chosen, option,
    press: name => act(async () => { click(option(name)) }) }
}

test('Version is one row: a labelled Latest and Stable switch with the saved channel pressed', () => {
  const html = row({ view: main })
  assert.equal((html.match(/settings-item--icon-row/g) || []).length, 1)
  const titleId = html.match(/<span id="([^"]+)" class="settings-item__title">Version<\/span>/)[1]
  assert.ok(html.includes(`role="group" aria-labelledby="${titleId}"`))
  assert.match(html, /aria-pressed="true"[^>]*>Latest<\/button><button[^>]*aria-pressed="false"[^>]*>Stable<\/button>/)
  // Nothing to note: the row's notes panel stays empty and collapses.
  assert.match(html, /platform-updates__notes"><\/div>/)
  // No sheet to choose in, and nothing under the title about the changes.
  assert.doesNotMatch(html, /popover|dialog|settings-item__sub|behind/)
})

test('while the version loads, or Settings is in the background, nothing can be pressed', () => {
  for (const props of [{ view: null }, { view: main, active: false }]) {
    assert.equal((row(props).match(/<button[^>]*disabled=""/g) || []).length, 3)
  }
  assert.match(text(row({ view: null })), /Version Checking…/)
  assert.match(text(row({ view: null, loadError: 'Could not read the version.' })), /Version Could not read the version\./)
})

test('a release is named under Version', () => {
  assert.match(text(row({ view: stable })), /Version v0\.0\.2 Latest Stable/)
  assert.match(row({ view: stable }), /aria-pressed="true"[^>]*>Stable</)
})

test('Stable that is newer than its release explains that it waits', () => {
  const html = row({ view: { ...stable, waiting: 'installed_not_in_release', running: { ...stable.running, version: null, behind: null } } })
  assert.match(html, /platform-updates__notes"><p class="platform-updates__description">This Möbius is newer than Stable v0\.0\.2\./)
})

test('a press saves the other channel and says when it takes effect; the saved one saves nothing', async () => {
  const { chosen, press, mounted } = pressable(main)
  await press('Latest')
  assert.deepEqual(chosen, [])
  await press('Stable')
  assert.deepEqual(chosen, ['stable'])
  assert.match(mounted.container.textContent, /Saved\. The next update follows Stable\./)
})

test('the pressed channel shows while it saves, and a refusal returns to the saved one with the reason', async () => {
  let settle
  const { mounted, element, chosen, option, press } = pressable(main, () => new Promise(resolve => { settle = resolve }))
  await press('Stable')
  mounted.rerender(element({ saving: true }))
  assert.equal(option('Stable').getAttribute('aria-pressed'), 'true')
  await press('Latest')
  assert.deepEqual(chosen, ['stable'], 'a second press waits for the save')
  await act(async () => { settle(false) })
  mounted.rerender(element({ error: 'An update is in progress. Finish or cancel it before changing the release channel.' }))
  assert.equal(option('Latest').getAttribute('aria-pressed'), 'true')
  assert.match(mounted.container.querySelector('[role="alert"]').textContent, /An update is in progress/)
  assert.doesNotMatch(mounted.container.textContent, /Saved\./)
})

test('a hosted instance cannot choose Stable, and a press says why', async () => {
  const { chosen, option, press, mounted } = pressable(hosted)
  assert.equal(option('Stable').getAttribute('aria-disabled'), 'true')
  assert.equal(option('Latest').getAttribute('aria-disabled'), null)
  await press('Stable')
  assert.deepEqual(chosen, [])
  assert.match(mounted.container.textContent, /Stable releases are not available on hosted Möbius yet\./)
})

test('a saved switch whose details could not be read keeps the saved channel and says so', () => {
  const saved = { ...stable, details_stale: true, waiting: 'no_finished_release' }
  const html = row({ view: saved, staleNote: 'Saved: Stable. The details for it could not be read yet.' })
  assert.match(html, /aria-pressed="true"[^>]*>Stable</)
  assert.doesNotMatch(html, /No Stable release is known yet|v0\.0\.2/)
  assert.match(html, /role="alert"><p>Saved: Stable\. The details for it could not be read yet/)
  assert.match(html, />Try again<\/button>/)
})

test('the changes open from an icon named View changes that also says how many there are', () => {
  const button = view => row({ view }).match(/<button[^>]*aria-label="View changes"[^>]*>.*?<\/button>/)[0]
  assert.match(button(changedStable), /title="3 local changes in 5 files · 2 saved"/)
  assert.match(button(changedStable), /><svg[^>]*aria-hidden="true"/)
  assert.equal(text(button(changedStable)).trim(), '')
  // With nothing local it still opens: saved changes are restored from there.
  assert.doesNotMatch(button(main), /disabled/)
})

test('the changes view lists the files and the diff it was given', () => {
  const shown = {
    head_sha: changedStable.local.head_sha, comparison_sha: sha, files_truncated: false, diff_truncated: false,
    files: [{ path: 'backend/app/local.py', insertions: 1, deletions: 0, binary: false }],
    diff: 'diff --git a/backend/app/local.py b/backend/app/local.py\nnew file mode 100644\n--- /dev/null\n+++ b/backend/app/local.py\n@@ -0,0 +1 @@\n+LOCAL = 1\n',
  }
  const html = renderToStaticMarkup(createElement(LocalChangesBody, { view: changedStable, shown, error: '' }))
  assert.match(text(html), /differs from Stable v0\.0\.2, the release it is based on/)
  assert.match(html, /local\.py/)
  const loading = renderToStaticMarkup(createElement(LocalChangesBody, { view: changedStable, shown: null, error: '' }))
  assert.match(loading, /role="status">Loading the changes…</)
  const failed = renderToStaticMarkup(createElement(LocalChangesBody, { view: changedStable, shown: null, error: 'Could not show the local changes. Try again.' }))
  assert.match(text(failed), /Could not show the local changes\. Try again\./)
  assert.doesNotMatch(failed, />Try again<\/button>/)
})

test('a failed read in the changes view offers to read again, and never to reopen it', () => {
  const failed = renderToStaticMarkup(createElement(LocalChangesBody, {
    view: changedStable, shown: null, error: 'Could not read the local changes again. Try again.', onRetry: () => {},
  }))
  assert.match(failed, /role="alert"><p>Could not read the local changes again\. Try again\.<\/p><button type="button"[^>]*>Try again<\/button>/)
  assert.doesNotMatch(text(failed), /open it again|reopen/i)
})

test('the changes view names the nested checkouts it could not read', () => {
  const shown = { files: [], files_truncated: false, diff: '', diff_truncated: false, left_out: ['child/'] }
  const html = renderToStaticMarkup(createElement(LocalChangesBody, { view: changedStable, shown, error: '' }))
  assert.match(text(html), /Left out: child\/\. It is a separate Git checkout with no commit yet, so its files cannot be compared\./)
})
