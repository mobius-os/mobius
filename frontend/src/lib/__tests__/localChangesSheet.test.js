/* Drive the View changes sheet: Return, the saved changes, Restore and Delete,
   with each refusal shown where it was asked. A fake client stands in for the
   server; nothing here touches a real Möbius. */
import test, { after, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act, createElement as h } from 'react'
import { click, mount, unmountAll } from '../../components/ChatView/__tests__/mountedRender.js'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

process.env.TZ = 'UTC'
const vite = await createSsrRenderServer()
const { LocalChangesSheet } = await vite.ssrLoadModule('/src/components/SettingsView/LocalChangesModal.jsx')
const { platformUpdateStatusLabel } = await vite.ssrLoadModule('/src/lib/platformUpdateState.js')
const { savedLabel, sendChange } = await vite.ssrLoadModule('/src/lib/platformVersion.js')
afterEach(() => unmountAll())
after(() => vite.close())

const installed = '82ca9500' + 'a'.repeat(32)
const view = {
  channel: 'main', stable_available: true, waiting: null, stable_release: null, saved: 2,
  running: { sha: installed, committed_at: null, version: null, behind: 4 },
  local: { head_sha: 'b'.repeat(40), comparison_sha: installed, tree_sha: 'c'.repeat(40),
    commits: 3, uncommitted: true, files: 6, insertions: 179, deletions: 24 },
}
const newest = {
  name: 'saved-20261218T103100000000Z-main-82ca9500', saved_at: '2026-12-18T10:31:00+00:00', channel: 'main',
  base_sha: installed, sha: 'd'.repeat(40), files: 3, insertions: 110, deletions: 12, status: 'ready', included: 0,
  conflict_paths: [], units: [
    { subject: 'Archive settled chats', disposition: 'owner-choice:local', files: 2, state: 'restore' },
    { subject: 'Saved uncommitted changes', disposition: 'local-only', files: 1, state: 'restore' },
  ],
}
const older = {
  name: 'saved-20261217T090000000000Z-main-4b1c2d00', saved_at: '2026-12-17T09:00:00+00:00', channel: 'main',
  base_sha: '4b1c2d00' + 'e'.repeat(32), sha: 'f'.repeat(40), files: 3, insertions: 69, deletions: 12, status: 'partly', included: 1,
  conflict_paths: [], units: [
    { subject: 'Tap outside a panel only closes it', disposition: 'pending-pr:#2611', files: 2, state: 'included' },
    { subject: 'Steadier memory tests', disposition: 'pending-pr:#2568', files: 1, state: 'restore' },
  ],
}

const reply = (status, body) => ({ ok: status >= 200 && status < 300, status, json: async () => body })
const refusal = (code, message) => reply(409, { detail: { code, message } })

function sheet({ answers = {}, props = {}, shown = view } = {}) {
  const calls = []
  const events = []
  const answer = (name, args) => {
    calls.push([name, ...args])
    const given = answers[name]
    return Promise.resolve(typeof given === 'function' ? given(...args) : given)
  }
  const client = {
    versionDiff: () => new Promise(() => {}),
    savedChanges: (...args) => answer('savedChanges', args),
    savedChangesDiff: (...args) => answer('savedChangesDiff', args),
    returnToRelease: (...args) => answer('returnToRelease', args),
    restoreSavedChanges: (...args) => answer('restoreSavedChanges', args),
    deleteSavedChanges: (...args) => answer('deleteSavedChanges', args),
  }
  answers.savedChanges ??= reply(200, [newest, older])
  const given = {
    view: shown, client, readSummary: async () => shown, titleId: 'sheet-title',
    now: () => new Date(Date.UTC(2026, 11, 18, 12, 0)),
    onChanged: async () => { events.push('changed') },
    onClose: () => events.push('closed'),
    onResolve: () => events.push('resolve'),
    onCancel: async () => { events.push('cancel'); return true },
    ...props,
  }
  const mounted = mount(h(LocalChangesSheet, given))
  const all = () => mounted.container.querySelectorAll('button')
  return {
    calls, events,
    // The Version row read again while the sheet is open.
    show: next => mounted.rerender(h(LocalChangesSheet, { ...given, view: next })),
    text: () => mounted.container.textContent,
    title: () => mounted.container.querySelector('h2').textContent,
    button: label => {
      const found = all().find(node => node.getAttribute('aria-label') === label || node.textContent === label)
      assert.ok(found, `a "${label}" button`)
      return found
    },
    has: label => all().some(node => node.getAttribute('aria-label') === label || node.textContent === label),
  }
}

async function settle() {
  for (let i = 0; i < 5; i += 1) await act(() => new Promise(resolve => setTimeout(resolve, 0)))
}

async function press(control) {
  click(control)
  await settle()
}

test('the sheet lists the changes, a way back to clean Latest, and the saved sets', async () => {
  const s = sheet()
  await settle()
  assert.equal(s.title(), 'Local changes')
  assert.match(s.text(), /How the code this Möbius runs differs from 82ca950, the official version it is based on\./)
  assert.match(s.text(), /Return to clean Latest ?Saves these changes so nothing is lost, then removes them\. You can restore them any time\./)
  assert.equal(s.button('Return to Latest…').hasAttribute('disabled'), false)
  assert.match(s.text(), /Saved changes \(2\)/)
  assert.match(s.text(), /Saved 18 Dec, 10:31 ?Ready to restore ?from Latest 82ca950 · 3 files \+110 −12/)
  assert.match(s.text(), /Saved 17 Dec, 09:00 ?Partly included \(1 of 2\) ?from Latest 4b1c2d0 · 3 files \+69 −12/)
  for (const label of ['View Saved 18 Dec, 10:31', 'Restore Saved 18 Dec, 10:31', 'Delete Saved 18 Dec, 10:31']) {
    assert.equal(s.button(label).hasAttribute('disabled'), false, label)
  }
  assert.deepEqual(s.calls, [['savedChanges']])
})

test('Return asks first, then saves the changes and says to restart', async () => {
  const saved = 'saved-20261218T120000123456Z-main-82ca9500'
  const s = sheet({ answers: { returnToRelease: reply(200, { saved, activation: { level: 'server_restart' } }) } })
  await settle()
  await press(s.button('Return to Latest…'))

  assert.equal(s.title(), 'Return to clean Latest')
  assert.match(s.text(), /Your 4 local changes \(6 files\) will be saved as “Saved 18 Dec, 12:00” and removed\. Möbius then runs clean Latest 82ca950: the version you run now, without your changes\. Review update brings anything newer as a separate step\./)
  assert.match(s.text(), /Uncommitted files are saved as one change\./)
  assert.deepEqual(s.calls, [['savedChanges']])

  await press(s.button('Save and return'))

  assert.deepEqual(s.calls[1], ['returnToRelease', { head: view.local.head_sha, comparison: installed, tree: view.local.tree_sha }])
  assert.match(s.text(), /Done\. Your changes are saved as “Saved 18 Dec, 12:00”\. Restart Möbius to finish\./)
  assert.deepEqual(s.events, ['changed'])
  assert.equal(s.has('Save and return'), false)
  await press(s.button('Close'))
  assert.deepEqual(s.events, ['changed', 'closed'])
})

for (const [name, answer, expected] of [
  ['an update in progress', refusal('local_changes_update_in_progress', 'An update is in progress. Finish or cancel it first; nothing was changed.'), /An update is in progress\. Finish or cancel it first; nothing was changed\./],
  ['ten saved sets', refusal('saved_changes_full', 'You already have 10 saved sets. Delete one first; nothing was changed.'), /You already have 10 saved sets\. Delete one first; nothing was changed\./],
  ['a lost connection', () => { throw new TypeError('Failed to fetch') }, /Couldn’t reach Möbius\. Try again\./],
]) {
  test(`Return refuses on ${name}, says so in place, and changes nothing`, async () => {
    const s = sheet({ answers: { returnToRelease: answer } })
    await settle()
    await press(s.button('Return to Latest…'))
    await press(s.button('Save and return'))
    assert.equal(s.title(), 'Return to clean Latest')
    assert.match(s.text(), expected)
    assert.deepEqual(s.events, [])
    assert.equal(s.has('Save and return'), true)
    assert.equal(s.has('Review again'), false)
  })
}

test('Return refuses changes that moved, and Review again reads them again', async () => {
  const s = sheet({ answers: { returnToRelease: refusal('version_changed', 'Your changes moved since you opened this. Review them again; nothing was changed.') } })
  await settle()
  await press(s.button('Return to Latest…'))
  await press(s.button('Save and return'))
  assert.match(s.text(), /Your changes moved since you opened this\. Review them again; nothing was changed\./)
  assert.deepEqual(s.events, [])
  await press(s.button('Review again'))
  assert.deepEqual(s.events, ['changed'])
  assert.equal(s.title(), 'Local changes')
})

for (const field of ['head_sha', 'comparison_sha', 'tree_sha']) {
  test(`a confirmation whose ${field} changed while open asks to review again and sends nothing`, async () => {
    const s = sheet({ answers: { returnToRelease: reply(200, { saved: 'saved-20261218T120000123456Z-main-82ca9500', activation: null }) } })
    await settle()
    await press(s.button('Return to Latest…'))
    assert.match(s.text(), /will be saved as “Saved 18 Dec, 12:00” and removed/)

    // An automatic refresh replaced one value under the open confirmation.
    s.show({ ...view, local: { ...view.local, [field]: 'e'.repeat(40) } })
    await settle()

    assert.equal(s.title(), 'Return to clean Latest')
    assert.match(s.text(), /Your changes moved since you opened this\. Review them again; nothing was changed\./)
    assert.equal(s.has('Save and return'), false)
    assert.deepEqual(s.calls.filter(([name]) => name === 'returnToRelease'), [])
    await press(s.button('Review again'))
    assert.deepEqual(s.events, ['changed'])
    assert.equal(s.title(), 'Local changes')
  })
}

test('Save and return sends the summary the owner reviewed', async () => {
  const s = sheet({ answers: { returnToRelease: reply(200, { saved: 'saved-20261218T120000123456Z-main-82ca9500', activation: null }) } })
  await settle()
  await press(s.button('Return to Latest…'))
  // A refresh that reads the same summary again changes nothing.
  s.show({ ...view, local: { ...view.local } })
  await settle()
  await press(s.button('Save and return'))
  assert.deepEqual(s.calls.filter(([name]) => name === 'returnToRelease'), [
    ['returnToRelease', { head: view.local.head_sha, comparison: installed, tree: view.local.tree_sha }],
  ])
})

test('Return is not offered back to an older Stable', async () => {
  const stableNewer = { ...view, channel: 'stable', waiting: 'installed_not_in_release', stable_release: { version: 'v0.0.2' } }
  const s = sheet({ shown: stableNewer })
  await settle()
  assert.equal(s.button('Return to Stable…').hasAttribute('disabled'), true)
  assert.match(s.text(), /Return to clean Stable ?Stable takes over when a release includes this version\. Going back to an older Stable would need a database downgrade, which Möbius never does\./)
})

test('Return is not offered while a Git folder with no commits is inside, and says which', async () => {
  const nested = { ...view, local: { ...view.local, left_out: ['experiments/'] } }
  const s = sheet({ shown: nested })
  await settle()
  assert.equal(s.button('Return to Latest…').hasAttribute('disabled'), true)
  assert.match(s.text(), /Return to clean Latest ?A Git folder inside Möbius has no commits yet: experiments\/\. Commit or remove it, then try again\./)
  assert.deepEqual(s.calls.filter(([name]) => name === 'returnToRelease'), [])
})

test('with no local changes there is nothing to return, and no saved section without sets', async () => {
  const clean = { ...view, saved: 0, local: { ...view.local, head_sha: installed, commits: 0, uncommitted: false, files: 0 } }
  const s = sheet({ shown: clean })
  await settle()
  assert.match(s.text(), /No local changes\. Möbius runs clean Latest 82ca950\./)
  assert.equal(s.has('Return to Latest…'), false)
  assert.doesNotMatch(s.text(), /Saved changes/)
  assert.deepEqual(s.calls, [])
})

test('Restore shows what each change will do, then restores', async () => {
  const s = sheet({ answers: { restoreSavedChanges: reply(200, {
    state: 'restored', restored: 1, included: 1, conflict_paths: [], activation: { level: 'server_restart' },
  }) } })
  await settle()
  await press(s.button('Restore Saved 17 Dec, 09:00'))

  assert.equal(s.title(), 'Restore saved changes')
  assert.match(s.text(), /Puts “Saved 17 Dec, 09:00” back on top of what runs now \(Latest 82ca950\)\. Your current local changes stay\./)
  assert.match(s.text(), /Tap outside a panel only closes it ?Already in this version/)
  assert.match(s.text(), /Steadier memory tests ?Will be restored/)

  await press(s.button('Restore'))

  assert.deepEqual(s.calls[1], ['restoreSavedChanges', older.name])
  assert.match(s.text(), /Restored 1 change; 1 was already in this version and skipped\. Restart Möbius to finish\./)
  assert.deepEqual(s.events, ['changed'])
})

test('a restore already in this version says nothing changed', async () => {
  const s = sheet({ answers: { restoreSavedChanges: reply(200, {
    state: 'included', restored: 0, included: 2, conflict_paths: [], activation: null,
  }) } })
  await settle()
  await press(s.button('Restore Saved 18 Dec, 10:31'))
  await press(s.button('Restore'))
  assert.match(s.text(), /These changes are already in this version, so nothing was changed\./)
})

test('a conflicting restore waits for an agent, and cancelling it keeps the saved set', async () => {
  const conflict = { ...newest, units: [newest.units[0], { ...newest.units[1], state: 'conflict' }], conflict_paths: ['notes/release-checklist.md'] }
  const s = sheet({ answers: {
    savedChanges: reply(200, [conflict, older]),
    restoreSavedChanges: reply(200, { state: 'conflict', restored: 2, included: 0, conflict_paths: ['notes/release-checklist.md'], activation: null }),
  } })
  await settle()
  await press(s.button('Restore Saved 18 Dec, 10:31'))
  assert.match(s.text(), /Saved uncommitted changes ?Conflicts/)
  await press(s.button('Restore'))

  assert.match(s.text(), /Restoring stopped at a conflict in notes\/release-checklist\.md\. Your saved set is unchanged and nothing else moved\./)
  assert.equal(s.has('Resolve with an agent'), true)
  assert.deepEqual(s.events, ['changed'])

  await press(s.button('Cancel restore'))

  assert.deepEqual(s.events, ['changed', 'cancel'])
  assert.equal(s.title(), 'Local changes')
  assert.match(s.text(), /Restore cancelled\. Nothing changed; your saved set is kept\./)
})

for (const [place, open] of [
  ['on the conflict page', async s => {
    await press(s.button('Restore Saved 18 Dec, 10:31'))
    await press(s.button('Restore'))
  }],
  ['in the list while it waits', async () => {}],
]) {
  test(`a refused Cancel restore says why ${place}`, async () => {
    let refuse = true
    const s = sheet({
      answers: { restoreSavedChanges: reply(200, { state: 'conflict', restored: 1, included: 0, conflict_paths: ['a.py'], activation: null }) },
      props: {
        ...(place === 'in the list while it waits' && { restoring: newest.name }),
        onCancel: async ({ onRefused }) => {
          if (refuse) onRefused('Möbius is finishing another update task.')
          return !refuse
        },
      },
    })
    await settle()
    await open(s)

    await press(s.button('Cancel restore'))
    assert.match(s.text(), /Möbius is finishing another update task\./)
    assert.equal(s.button('Cancel restore').hasAttribute('disabled'), false)

    refuse = false
    await press(s.button('Cancel restore'))
    assert.doesNotMatch(s.text(), /finishing another update task/)
    assert.match(s.text(), /Restore cancelled\./)
  })
}

test('Resolve with an agent closes the sheet and opens the resolver', async () => {
  const s = sheet({ answers: { restoreSavedChanges: reply(200, { state: 'conflict', restored: 1, included: 0, conflict_paths: ['a.py'], activation: null }) } })
  await settle()
  await press(s.button('Restore Saved 18 Dec, 10:31'))
  await press(s.button('Restore'))
  await press(s.button('Resolve with an agent'))
  assert.deepEqual(s.events, ['changed', 'closed', 'resolve'])
})

test('a refused restore says why in place and changes nothing', async () => {
  const s = sheet({ answers: { restoreSavedChanges: refusal('local_changes_busy', 'Möbius is busy with an update task. Wait a moment, then try again; nothing was changed.') } })
  await settle()
  await press(s.button('Restore Saved 18 Dec, 10:31'))
  await press(s.button('Restore'))
  assert.equal(s.title(), 'Restore saved changes')
  assert.match(s.text(), /Möbius is busy with an update task\. Wait a moment, then try again; nothing was changed\./)
  assert.equal(s.has('Restore'), true)
  assert.deepEqual(s.events, [])
})

test('Delete asks first, says it cannot be undone, then reads the sets again', async () => {
  const s = sheet({ answers: { deleteSavedChanges: reply(204, null) } })
  await settle()
  await press(s.button('Delete Saved 17 Dec, 09:00'))
  assert.equal(s.title(), 'Delete saved changes?')
  assert.match(s.text(), /Delete “Saved 17 Dec, 09:00”\? This can’t be undone\./)

  await press(s.button('Delete'))

  assert.deepEqual(s.calls.slice(1), [['deleteSavedChanges', older.name], ['savedChanges']])
  assert.equal(s.title(), 'Local changes')
  assert.match(s.text(), /Deleted “Saved 17 Dec, 09:00”\./)
  assert.deepEqual(s.events, ['changed'])
})

test('while a restore waits, the list says so and offers to finish or cancel it', async () => {
  const s = sheet({ props: { restoring: newest.name } })
  await settle()
  assert.match(s.text(), /Restoring “Saved 18 Dec, 10:31” stopped at a conflict and is waiting\. Resolve it with an agent, or cancel the restore; your saved set is unchanged\./)
  assert.equal(s.has('Resolve with an agent'), true)
  assert.equal(s.has('Cancel restore'), true)
  assert.equal(s.button('Restore Saved 18 Dec, 10:31').hasAttribute('disabled'), true)
  assert.equal(s.button('Restore Saved 17 Dec, 09:00').hasAttribute('disabled'), true)
  assert.equal(s.button('Delete Saved 18 Dec, 10:31').hasAttribute('disabled'), true)
  assert.equal(s.button('Delete Saved 17 Dec, 09:00').hasAttribute('disabled'), false)
})

test('a saved set already included cannot be restored again', async () => {
  const s = sheet({ answers: { savedChanges: reply(200, [{ ...newest, status: 'included', included: 2 }]) } })
  await settle()
  assert.match(s.text(), /Saved 18 Dec, 10:31 ?Already included/)
  assert.equal(s.button('Restore Saved 18 Dec, 10:31').hasAttribute('disabled'), true)
})

test('View opens one saved set and Back returns to the list', async () => {
  const s = sheet({ answers: { savedChangesDiff: () => new Promise(() => {}) } })
  await settle()
  await press(s.button('View Saved 18 Dec, 10:31'))
  assert.equal(s.title(), 'Saved 18 Dec, 10:31')
  assert.deepEqual(s.calls[1], ['savedChangesDiff', newest.name])
  assert.match(s.text(), /from Latest 82ca950 · 3 files \+110 −12 ?Loading the changes…/)
  await press(s.button('Back'))
  assert.equal(s.title(), 'Local changes')
})

test('a saved list that cannot be read offers to read it again', async () => {
  let fail = true
  const s = sheet({ answers: { savedChanges: () => fail ? reply(503, { detail: { code: 'saved_changes_unavailable', message: 'Could not read the saved changes. Try again.' } }) : reply(200, [older]) } })
  await settle()
  assert.match(s.text(), /Saved changes \(2\) ?Could not read the saved changes\. Try again\./)
  fail = false
  await press(s.button('Try again'))
  assert.match(s.text(), /Saved changes \(1\) ?Saved 17 Dec, 09:00/)
})

test('a parked restore reads as restoring in the Updates row', () => {
  assert.equal(platformUpdateStatusLabel({ state: 'conflict', restoring: newest.name }), 'Restoring your saved changes')
  assert.equal(platformUpdateStatusLabel({ state: 'conflict' }), 'Update blocked')
})

test('saved sets are named by when they were made, in the owner’s time', () => {
  assert.equal(savedLabel(newest.name), 'Saved 18 Dec, 10:31')
  assert.equal(savedLabel(newest.name, { timeZone: 'Europe/Sarajevo' }), 'Saved 18 Dec, 11:31')
  assert.equal(savedLabel(new Date(Date.UTC(2026, 0, 2, 3, 4))), 'Saved 2 Jan, 03:04')
})

test('a change request reads the server’s sentence, and a 204 as done', async () => {
  assert.deepEqual(await sendChange(async () => reply(204, null), 'fallback'), { ok: true, body: null })
  assert.deepEqual(await sendChange(async () => refusal('saved_changes_missing', 'These saved changes no longer exist. Refresh Settings.'), 'fallback'),
    { ok: false, code: 'saved_changes_missing', message: 'These saved changes no longer exist. Refresh Settings.' })
  assert.deepEqual(await sendChange(async () => reply(500, null), 'fallback'), { ok: false, code: '', message: 'fallback' })
})
