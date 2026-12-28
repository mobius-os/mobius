// Starting a project, and leaving one shared with you, from the Projects page
// in Chromium (projectsSharing.fixture.jsx).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectsSharing.fixture.jsx')
const PHONE = { viewport: { width: 390, height: 800 } }

test('the empty page’s Create a project asks what to make, like New project does', { skip }, async () => {
  const page = await open({}, PHONE)
  await page.getByRole('button', { name: 'Create a project' }).click()
  await page.getByRole('dialog', { name: 'New project' }).waitFor()
  assert.deepEqual(await page.evaluate(() => window.opened), [])
})

test('without a Möbius account, New project leads to where signing in is', { skip }, async () => {
  const page = await open({}, PHONE)
  await page.getByRole('button', { name: 'Create a project' }).click()
  await page.getByRole('switch', { name: /Invite people/ }).click()
  await page.getByText('To invite people by @handle, sign in to your Möbius account in').waitFor()
  await page.getByRole('button', { name: 'Settings › Accounts › Möbius' }).click()
  assert.deepEqual(await page.evaluate(() => window.opened), ['account'])
  assert.equal(await page.getByRole('dialog').count(), 0)
})

test('leaving a shared project says what goes, and Cancel keeps it', { skip }, async () => {
  const page = await open({}, PHONE)
  await page.getByRole('button', { name: 'Leave Garden' }).click()
  const dialog = page.getByRole('dialog', { name: 'Leave “Garden”?' }).or(page.getByRole('alertdialog', { name: 'Leave “Garden”?' }))
  await dialog.getByText('Chats you haven’t shared are deleted.').waitFor()
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  assert.deepEqual(await page.evaluate(() => window.requests), [])
  await page.getByRole('button', { name: 'Leave Garden' }).click()
  await dialog.getByRole('button', { name: 'Leave' }).click()
  await page.getByRole('button', { name: 'Leave Garden' }).waitFor({ state: 'detached' })
  assert.deepEqual(await page.evaluate(() => window.requests), ['DELETE /api/project-invites/inv-1'])
})

test('a project she was removed from says so and only leaves the list', { skip }, async () => {
  const page = await open({}, PHONE)
  await page.getByText('@ana’s project · access ended').waitFor()
  await page.getByRole('button', { name: 'Remove Kitchen from your list' }).click()
  await page.getByText('You no longer have access to it.').waitFor()
  await page.getByRole('button', { name: 'Remove', exact: true }).click()
  await page.getByText('Kitchen').waitFor({ state: 'detached' })
})

test('opening a project she was just removed from says so, and leads back to a list that knows', { skip }, async () => {
  const page = await open({ removed: '1' }, PHONE)
  await page.getByRole('button', { name: /^Garden/ }).click()
  await page.getByRole('heading', { name: 'Garden' }).waitFor()
  await page.getByText('You no longer have access').waitFor()
  await page.getByText('Ask @ana to invite you again.').waitFor()
  // Trying again can't bring the access back.
  assert.equal(await page.getByRole('button', { name: 'Try again' }).count(), 0)
  await page.getByRole('button', { name: 'Back to Projects' }).click()
  await page.getByRole('button', { name: 'Remove Garden from your list' }).waitFor()
})

test('a project whose owner’s Möbius can’t be reached says that instead, and can be tried again', { skip }, async () => {
  const page = await open({ removed: 'offline' }, PHONE)
  await page.getByRole('button', { name: /^Garden/ }).click()
  await page.getByText('Couldn’t reach @ana’s Möbius. Try again soon.').waitFor()
  await page.getByRole('button', { name: 'Try again' }).waitFor()
  assert.equal(await page.getByText('You no longer have access').count(), 0)
})

test('a project she was just removed from can leave the list from its own screen', { skip }, async () => {
  const page = await open({ removed: '1' }, PHONE)
  await page.getByRole('button', { name: /^Garden/ }).click()
  await page.getByRole('button', { name: 'Remove from your list' }).click()
  await page.getByRole('button', { name: 'Remove', exact: true }).click()
  await page.getByText('Shared with you').waitFor()
  assert.equal(await page.getByText('Garden').count(), 0)
  assert.ok((await page.evaluate(() => window.requests)).includes('DELETE /api/project-invites/inv-1'))
})

test('declining an invitation its sender has just withdrawn is no error', { skip }, async () => {
  const page = await open({ withdrawn: '1' }, PHONE)
  await page.getByText('Orchard').waitFor()
  await page.getByRole('button', { name: 'Decline' }).click()
  await page.getByText('Orchard').waitFor({ state: 'detached' })
  assert.equal(await page.getByText('Invitation not found.').count(), 0)
})
