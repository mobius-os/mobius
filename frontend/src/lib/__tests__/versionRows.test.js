/** Render Settings' Version rows against fixed version answers. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { ChannelForm, VersionRowsView } = await vite.ssrLoadModule('/src/components/SettingsView/VersionRows.jsx')
const { LocalChangesBody } = await vite.ssrLoadModule('/src/components/SettingsView/LocalChangesModal.jsx')
after(() => vite.close())

const sha = 'a'.repeat(40)
const main = { channel: 'main', stable_available: true, waiting: null, stable_release: null,
  running: { sha, committed_at: null, version: null, behind: 0 },
  local: { head_sha: sha, comparison_sha: sha, tree_sha: 'c'.repeat(40), commits: 0, files: 0, insertions: 0, deletions: 0 } }
const stable = { ...main, channel: 'stable', stable_release: { sha, version: 'v0.0.2' },
  running: { ...main.running, version: 'v0.0.2' },
  local: { head_sha: 'b'.repeat(40), comparison_sha: sha, tree_sha: 'd'.repeat(40), commits: 3, files: 5, insertions: 9, deletions: 2 } }

const rows = props => renderToStaticMarkup(createElement(VersionRowsView, { choose: async () => true, ...props }))
const text = html => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ')

test('while loading the rows say so and nothing can be changed', () => {
  const html = rows({ view: null })
  assert.match(text(html), /Version Checking… .*Local changes Checking…/)
  assert.match(html, /<button[^>]*disabled=""[^>]*aria-label="Change release channel"[^>]*>Change<\/button>/)
  assert.doesNotMatch(html, />View changes</)
  assert.match(text(rows({ view: null, loadError: 'Could not read the version.' })),
    /Version Could not read the version\. .*Local changes Unavailable/)
})

test('Main with no local changes offers the switch and no changes view', () => {
  const html = rows({ view: main })
  assert.match(text(html), /Version Main Change Local changes None/)
  assert.doesNotMatch(html, /<button[^>]*disabled=""[^>]*>Change</)
  assert.doesNotMatch(html, />View changes</)
  // Nothing to note: the Version row's notes panel stays empty and collapses.
  assert.match(html, /platform-updates__notes"><\/div>/)
})

test('Version and Local changes are icon rows, and Change opens the same sheet as Update schedule', () => {
  const html = rows({ view: stable })
  assert.equal((html.match(/class="settings-item settings-item--icon-row platform-updates__row"/g) || []).length, 2)
  assert.equal((html.match(/<span class="settings-item__icon" aria-hidden="true"><svg/g) || []).length, 2)
  assert.match(html, /popover="auto" role="dialog" class="auto-update__panel release-channel__panel" aria-labelledby="([^"]+)"/)
  const titleId = html.match(/aria-labelledby="([^"]+)"/)[1]
  assert.ok(html.includes(`<h2 id="${titleId}">Release channel</h2>`))
  assert.match(html, /aria-label="Close release channel"/)
  assert.match(html, /aria-label="Dismiss release channel"/)
  assert.doesNotMatch(html, /auto-update__dim|aria-modal="true"/)
  // Save fills the sheet's foot, as Save schedule does.
  assert.match(html, /<div class="auto-update__footer"><button type="submit" class="settings__btn auto-update__save"[^>]*>Save<\/button>/)
})

test('Change cannot open while Settings is in the background', () => {
  assert.match(rows({ view: main, active: false }), /<button[^>]*disabled=""[^>]*aria-label="Change release channel"/)
})

test('Stable at its release shows the version, the changes and a way to view them', () => {
  const html = rows({ view: stable })
  assert.match(text(html), /Version Stable · v0\.0\.2 Change Local changes 3 changes in 5 files View changes/)
})

test('Stable that is newer than its release explains that it waits', () => {
  const html = rows({ view: { ...stable, waiting: 'installed_not_in_release',
    running: { ...stable.running, version: null, behind: null } } })
  assert.match(text(html), /Stable · newer than v0\.0\.2/)
  assert.match(html, /platform-updates__notes"><p class="platform-updates__description">This Möbius is newer than Stable v0\.0\.2\./)
})

test('the channel panel explains a switch and shows a refusal', () => {
  const html = renderToStaticMarkup(createElement(ChannelForm, {
    view: main, saving: false, onChoose: async () => false,
    error: 'An update is in progress. Finish or cancel it before changing the release channel.',
  }))
  assert.match(html, /<legend>Get updates from<\/legend>/)
  assert.match(html, /<input type="radio"[^>]*checked=""[^>]*value="main"\/>/)
  assert.match(text(html), /Stable Tested releases\..*Main Every change as soon as it lands\./)
  assert.match(text(html), /Switching installs nothing and never moves Möbius back to an older version\./)
  assert.match(html, /role="alert">An update is in progress\. Finish or cancel it before changing the release channel\.</)
  // The saved channel is already chosen, so there is nothing to save yet.
  assert.match(html, /<button type="submit"[^>]*disabled=""[^>]*>Save<\/button>/)
})

test('a hosted instance cannot choose Stable', () => {
  const html = renderToStaticMarkup(createElement(ChannelForm, {
    view: { ...main, stable_available: false }, saving: false, error: '', onChoose: async () => false,
  }))
  assert.match(html, /<input type="radio" disabled=""[^>]*value="stable"\/>/)
  assert.match(text(html), /Stable releases are not available on hosted Möbius yet\./)
})

test('the changes view lists the files and the diff it was given', () => {
  const shown = {
    head_sha: stable.local.head_sha, comparison_sha: sha, files_truncated: false, diff_truncated: false,
    files: [{ path: 'backend/app/local.py', insertions: 1, deletions: 0, binary: false }],
    diff: 'diff --git a/backend/app/local.py b/backend/app/local.py\nnew file mode 100644\n--- /dev/null\n+++ b/backend/app/local.py\n@@ -0,0 +1 @@\n+LOCAL = 1\n',
  }
  const html = renderToStaticMarkup(createElement(LocalChangesBody, { view: stable, shown, error: '' }))
  assert.match(text(html), /differs from Stable v0\.0\.2, the release it is based on/)
  assert.match(html, /local\.py/)
  const loading = renderToStaticMarkup(createElement(LocalChangesBody, { view: stable, shown: null, error: '' }))
  assert.match(loading, /role="status">Loading the changes…</)
  const failed = renderToStaticMarkup(createElement(LocalChangesBody, { view: stable, shown: null, error: 'Could not show the local changes. Try again.' }))
  assert.match(text(failed), /Could not show the local changes\. Try again\./)
  assert.doesNotMatch(failed, />Try again<\/button>/)
})

test('a failed read in the changes view offers to read again, and never to reopen it', () => {
  const failed = renderToStaticMarkup(createElement(LocalChangesBody, {
    view: stable, shown: null, error: 'Could not read the local changes again. Try again.', onRetry: () => {},
  }))
  assert.match(failed, /role="alert"><p>Could not read the local changes again\. Try again\.<\/p><button type="button"[^>]*>Try again<\/button>/)
  assert.doesNotMatch(text(failed), /open it again|reopen/i)
})

test('the changes view names the nested checkouts it could not read', () => {
  const shown = { files: [], files_truncated: false, diff: '', diff_truncated: false, left_out: ['child/'] }
  const html = renderToStaticMarkup(createElement(LocalChangesBody, { view: stable, shown, error: '' }))
  assert.match(text(html), /Left out: child\/\. It is a separate Git checkout with no commit yet, so its files cannot be compared\./)
})

test('nested checkouts left out are counted, and can be viewed even with no other change', () => {
  const html = rows({ view: { ...main, local: { ...main.local, left_out: ['child/'] } } })
  assert.match(text(html), /Local changes 1 folder left out View changes/)
})

test('a working tree that could not be read is not mistaken for a missing comparison', () => {
  const unreadable = rows({ view: { ...main, local: null, local_unavailable: 'unreadable' } })
  assert.match(text(unreadable), /Local changes Could not be read\. Check for updates to try again\./)
  assert.doesNotMatch(unreadable, />View changes</)
  const unknown = rows({ view: { ...main, local: null, local_unavailable: 'no_comparison' } })
  assert.match(text(unknown), /Local changes Unknown until Möbius checks for updates/)
})

test('a saved switch whose details could not be read keeps the saved channel and says so', () => {
  const saved = { ...main, channel: 'stable', details_stale: true, waiting: 'no_finished_release' }
  const html = rows({ view: saved, staleNote: 'Saved: Stable. The details for it could not be read yet, so the rest of this section may be out of date.' })
  assert.match(text(html), /Version Stable Change/)
  assert.doesNotMatch(html, /No Stable release is known yet/)
  assert.match(html, /role="alert"><p>Saved: Stable\. The details for it could not be read yet/)
  assert.match(html, />Try again<\/button>/)
  // The panel opens on the saved choice.
  const form = renderToStaticMarkup(createElement(ChannelForm, { view: saved, saving: false, error: '', onChoose: async () => true }))
  assert.match(form, /<input type="radio"[^>]*checked=""[^>]*value="stable"\/>/)
})
