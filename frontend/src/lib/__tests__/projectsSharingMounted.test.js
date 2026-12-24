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
  await page.getByRole('switch', { name: /Invite collaborators/ }).click()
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
