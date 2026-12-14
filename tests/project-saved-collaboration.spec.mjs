/** Project members invited by link edit one file together, live, without GitHub.
 * Everyone in a shared project is one kind of member, so there is no read-only
 * guest to deny. Typing meets in one co-editing session per file, which saves
 * the shared text to the owner's project; nothing is deployed or pushed.
 */
import { expect, test } from '@playwright/test'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'

test('two members co-edit a file live and their typing is saved to the project', async ({ page, request, browser }) => {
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
  const contexts = []
  const deployments = []
  const githubCalls = []
  try {
    const seeded = await request.put(`${url}/file?path=notes.txt`, {
      headers, data: { content: 'original\n', expected_revision: null },
    })
    expect(seeded.ok()).toBeTruthy()
    const initialized = await request.post(`${url}/git/init`, { headers })
    expect(initialized.ok()).toBeTruthy()
    async function member(name) {
      const invited = await request.post(`${url}/invites`, { headers, data: { invitee_name: name } })
      expect(invited.ok()).toBeTruthy()
      const { join_url: joinUrl } = await invited.json()
      const context = await browser.newContext({ storageState: { cookies: [], origins: [] } })
      contexts.push(context)
      const memberPage = await context.newPage()
      memberPage.on('request', req => {
        if (/\/apps\/apply(?:\?|$)|\/apply-source(?:\?|$)|\/artifacts\/[^/]+\/build(?:\?|$)/.test(req.url()) && req.method() === 'POST') deployments.push(req.url())
        if (/\/git\/(?:fetch|pull|push)|api\.github\.com/.test(req.url())) githubCalls.push(req.url())
      })
      // Use the current test origin, not an externally configured public URL.
      const join = new URL(joinUrl)
      await memberPage.goto(`${BASE}${join.pathname}${join.search}${join.hash}`)
      await memberPage.getByLabel('Your name', { exact: true }).fill(name)
      await memberPage.getByRole('button', { name: 'Join project', exact: true }).click()
      // A member sees the owner's project screen; Files steps its sidebar into the file tree.
      await memberPage.locator('.project-nav__level--home').getByRole('button', { name: /^Files/ }).click()
      await memberPage.locator('.project-nav__files .project-tree__main').filter({ hasText: 'notes.txt' }).click()
      await expect(memberPage.locator('.project-finder__pane-title')).toContainText('notes.txt')
      await memberPage.getByRole('button', { name: 'Edit', exact: true }).click()
      // The code editor (CodeMirror, once loaded; a plain textarea stands in until then).
      const editor = memberPage.locator('.cm-content[aria-label="Edit notes.txt"]')
      await expect(editor).toContainText('original')
      return { page: memberPage, editor }
    }
    async function typeAtEnd({ page: memberPage, editor }, text) {
      await editor.click()
      await memberPage.keyboard.press('ControlOrMeta+End')
      await memberPage.keyboard.insertText(text)
    }
    const alice = await member('Editor Alice')
    const bob = await member('Editor Bob')

    // Each member's typing reaches the other's open editor while they type.
    await typeAtEnd(alice, 'from Alice\n')
    await expect(bob.editor).toContainText('from Alice', { timeout: 15000 })
    await typeAtEnd(bob, 'from Bob\n')
    await expect(alice.editor).toContainText('from Bob', { timeout: 15000 })

    // The session saves the shared text to the owner's project.
    await expect.poll(async () => (await (await request.get(`${url}/file?path=notes.txt`, { headers })).json()).content, { timeout: 20000 })
      .toBe('original\nfrom Alice\nfrom Bob\n')
    await expect(alice.page.locator('.project-source-editor__state')).toHaveText('Saved')
    await expect(bob.page.locator('.project-source-editor__state')).toHaveText('Saved')
    expect(deployments).toEqual([])
    expect(githubCalls).toEqual([])
  } finally {
    for (const context of contexts) await context.close()
    const removed = await request.delete(url, { headers })
    expect(removed.status()).toBe(204)
  }
})
