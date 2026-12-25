/** Saved and live edits synchronize across independent project guests without GitHub.
 * Since #2522 project files save themselves (no Save or Cancel) and members
 * editing the same text file share one live co-editing session; since #2539
 * every member is a full collaborator (no viewer or editor role). A stale save
 * must still never overwrite a collaborator's newer revision.
 */
import { expect, test } from '@playwright/test'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'

test('two members share saves and live edits, and a stale save never overwrites newer work', async ({ page, request, browser }) => {
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  const token = await page.evaluate(() => localStorage.getItem('token'))
  expect(token).toBeTruthy()
  const headers = { Authorization: `Bearer ${token}` }
  const created = await request.post(`${BASE}/api/projects`, {
    headers, data: { name: `Saved sharing fixture ${Date.now()}`, template_id: 'blank' },
  })
  expect(created.ok()).toBeTruthy()
  const project = await created.json()
  const url = `${BASE}/api/projects/${project.id}`
  const savedContent = async () => (await (await request.get(`${url}/file?path=notes.txt`, { headers })).json()).content
  const contexts = []
  const deployments = []
  const githubCalls = []
  try {
    const seeded = await request.put(`${url}/file?path=notes.txt`, {
      headers, data: { content: 'original\n', expected_revision: null },
    })
    expect(seeded.ok()).toBeTruthy()
    const { revision: seededRevision } = await seeded.json()
    expect(seededRevision).toBeTruthy()
    const initialized = await request.post(`${url}/git/init`, { headers })
    expect(initialized.ok()).toBeTruthy()
    async function guest(name) {
      // One member role: an invitation names the person, never a role.
      const invited = await request.post(`${url}/invites`, {
        headers, data: { invitee_name: name },
      })
      expect(invited.ok()).toBeTruthy()
      const { join_url: joinUrl } = await invited.json()
      const context = await browser.newContext({ storageState: { cookies: [], origins: [] } })
      contexts.push(context)
      const guestPage = await context.newPage()
      guestPage.on('request', req => {
        if (/\/apps\/apply(?:\?|$)|\/apply-source(?:\?|$)|\/artifacts\/[^/]+\/build(?:\?|$)/.test(req.url()) && req.method() === 'POST') deployments.push(req.url())
        if (/\/git\/(?:fetch|pull|push)|api\.github\.com/.test(req.url())) githubCalls.push(req.url())
      })
      // Use the current test origin, not an externally configured public URL.
      const join = new URL(joinUrl)
      await guestPage.goto(`${BASE}${join.pathname}${join.search}${join.hash}`)
      await guestPage.getByLabel('Your name', { exact: true }).fill(name)
      await guestPage.getByRole('button', { name: 'Join project', exact: true }).click()
      // A member gets the owner's project screen: Files steps its sidebar into
      // the file tree, and a file opens in a tab of its own.
      await guestPage.getByRole('button', { name: /^Files\b/ }).click()
      await guestPage.locator('.project-tree__main').filter({ hasText: 'notes.txt' }).click()
      await expect(guestPage.locator('.project-finder')).toBeVisible()
      // Since #2788 an open file's name is its tab's title, not a heading in
      // the file pane.
      await expect(guestPage.getByRole('tab', { name: 'notes.txt', exact: true, selected: true })).toBeVisible()
      await expect(guestPage.locator('.project-finder__surface')).toContainText('original')
      return guestPage
    }
    const alice = await guest('Editor Alice')
    const bob = await guest('Editor Bob')
    const aliceEditor = alice.getByRole('textbox', { name: 'Edit notes.txt', exact: true })
    const bobEditor = bob.getByRole('textbox', { name: 'Edit notes.txt', exact: true })
    // The editor's own text. A co-editor's caret is a widget inside the
    // editable content whose name label adds to its textContent, so read the
    // document without those carets; the carets themselves are checked apart.
    const documentText = editor => editor.evaluate(content => {
      const copy = content.cloneNode(true)
      for (const caret of copy.querySelectorAll('.cm-peer-caret')) caret.remove()
      return copy.textContent
    })

    // Alice's typing saves itself; Bob's open file is a different browser
    // context, so it can only update through the real changes feed.
    await alice.getByRole('button', { name: 'Edit', exact: true }).click()
    await aliceEditor.fill('Alice shared save')
    await expect.poll(savedContent, { timeout: 15000 }).toBe('Alice shared save')
    await alice.getByRole('button', { name: 'Done', exact: true }).click()
    await expect(alice.getByRole('button', { name: 'Edit', exact: true })).toBeVisible()
    await expect(bob.locator('.project-finder__surface')).toContainText('Alice shared save', { timeout: 15000 })

    // Both editing the same file share one live text and see each other.
    await alice.getByRole('button', { name: 'Edit', exact: true }).click()
    await bob.getByRole('button', { name: 'Edit', exact: true }).click()
    await expect.poll(() => documentText(bobEditor)).toBe('Alice shared save')
    await expect(bob.getByLabel(/^Also here: .*Editor Alice/)).toBeVisible({ timeout: 15000 })
    await expect(alice.getByLabel(/^Also here: .*Editor Bob/)).toBeVisible({ timeout: 15000 })
    // fill() selects the text, then types over it. Bob's caret first drawn in
    // between drops that selection, and the new text lands before the old.
    await expect(alice.locator('.cm-peer-label')).toHaveText(['Editor Bob'], { timeout: 15000 })
    await aliceEditor.fill('Alice live edit')
    await expect.poll(() => documentText(bobEditor), { timeout: 15000 }).toBe('Alice live edit')
    await expect(bob.locator('.cm-peer-label')).toHaveText(['Editor Alice'], { timeout: 15000 })
    await bobEditor.fill('Bob live edit')
    await expect.poll(() => documentText(aliceEditor), { timeout: 15000 }).toBe('Bob live edit')
    await expect.poll(savedContent, { timeout: 15000 }).toBe('Bob live edit')

    // A write naming a revision someone else has since replaced is refused
    // and leaves the newer text in place.
    const stale = await bob.evaluate(async ({ projectId, apiUrl, expectedRevision }) => {
      const guestToken = JSON.parse(localStorage.getItem(`mobius:project-session:${projectId}`))?.token
      const response = await fetch(`${apiUrl}/file?path=notes.txt`, {
        method: 'PUT', headers: { Authorization: `Bearer ${guestToken}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ content: 'Bob stale save', expected_revision: expectedRevision }),
      })
      return { status: response.status, body: await response.json().catch(() => null) }
    }, { projectId: project.id, apiUrl: url, expectedRevision: seededRevision })
    expect(stale.status).toBe(409)
    expect(stale.body?.detail?.code).toBe('file_revision_conflict')
    expect(await savedContent()).toBe('Bob live edit')
    expect(await documentText(aliceEditor)).toBe('Bob live edit')
    expect(deployments).toEqual([])
    expect(githubCalls).toEqual([])
  } finally {
    for (const context of contexts) await context.close()
    const removed = await request.delete(url, { headers })
    expect(removed.status()).toBe(204)
  }
})
