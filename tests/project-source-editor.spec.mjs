/** The artifact shortcut opens a file's source in its own tab, where typing saves itself. */
import { expect, test } from '@playwright/test'
import { readFileSync } from 'node:fs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'

test('artifact source opens in Code, saves itself, and each file tab keeps its view', async ({ page, request }) => {
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  const token = await page.evaluate(() => localStorage.getItem('token'))
  expect(token).toBeTruthy()
  const headers = { Authorization: `Bearer ${token}` }
  const created = await request.post(`${BASE}/api/projects`, {
    headers, data: { name: `Source editor fixture ${Date.now()}`, template_id: 'blank' },
  })
  expect(created.ok()).toBeTruthy()
  const project = await created.json()
  const url = `${BASE}/api/projects/${project.id}`
  const savedContent = async path => (await (await request.get(`${url}/file?path=${path}`, { headers })).json()).content
  try {
    for (const [path, content] of [['index.html', '<h1>Original</h1>'], ['other.md', '# Other']]) {
      const seeded = await request.put(`${url}/file?path=${path}`, { headers, data: { content, expected_revision: null } })
      expect(seeded.ok()).toBeTruthy()
    }
    await page.route(`**/api/projects/${project.id}/artifacts`, async route => {
      if (route.request().method() !== 'GET') return route.continue()
      await route.fulfill({ json: [
        { id: 'first', name: 'First', source: 'index.html', status: 'ready' },
        { id: 'second', name: 'Second', source: 'other.md', status: 'ready' },
        { id: 'third', name: 'Third', source: 'other.md', status: 'ready' },
        { id: 'fourth', name: 'Fourth', source: 'other.md', status: 'ready' },
      ] })
    })
    await page.route(`**/api/projects/${project.id}/artifacts/*/build`, route => route.fulfill({ json: {} }))
    await page.goto(`${BASE}/shell/?project=${project.id}`)
    // The sidebar's Artifacts heading opens the Artifacts page with every result.
    await page.getByRole('button', { name: 'Artifacts, 4. Open all artifacts', exact: true }).click()
    await page.getByRole('button', { name: 'Edit source of First' }).click()
    // The code editor (CodeMirror, once loaded; a plain textarea stands in until then).
    const editor = page.locator('.cm-content[aria-label="Edit index.html"]')
    await expect(editor).toContainText('<h1>Original</h1>')
    const code = page.getByRole('button', { name: 'Code', exact: true })
    await expect(code).toHaveAttribute('aria-pressed', 'true')

    // Typing saves itself shortly after it pauses; Done leaves the editor.
    await editor.click()
    await page.keyboard.press('ControlOrMeta+A')
    await page.keyboard.insertText('<h1>Saved</h1>')
    await expect.poll(() => savedContent('index.html'), { timeout: 15000 }).toBe('<h1>Saved</h1>')
    await expect(page.locator('.project-source-editor__state')).toHaveText('Saved')
    await page.getByRole('button', { name: 'Done', exact: true }).click()
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toBeVisible()

    // Another file opens in a tab of its own. Returning to the first tab shows
    // it in Code, as it was left, rather than its default Preview.
    await page.getByRole('tab', { name: /^Artifacts/ }).click()
    await page.getByRole('button', { name: 'Edit source of Second' }).click()
    await expect(page.locator('.cm-content[aria-label="Edit other.md"]')).toContainText('# Other')
    await page.getByRole('tab', { name: /^index\.html/ }).click()
    await expect(page.locator('.project-finder__pane-title')).toContainText('index.html')
    await expect(code).toHaveAttribute('aria-pressed', 'true')
    await expect(page.locator('.project-finder__surface')).toContainText('<h1>Saved</h1>')
    expect(await savedContent('other.md')).toBe('# Other')
  } finally {
    const removed = await request.delete(url, { headers })
    expect(removed.status()).toBe(204)
  }
})

test('phone code view advertises horizontal scrolling and its editor wraps long lines', async ({ page }) => {
  const projectsCss = readFileSync(new URL('../frontend/src/components/Projects/Projects.css', import.meta.url), 'utf8')
  const editorCss = readFileSync(new URL('../frontend/src/components/Projects/ProjectSourceEditor.css', import.meta.url), 'utf8')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.setContent(`<style>${projectsCss}\n${editorCss}</style>
    <div class="project-finder" style="width:360px;height:400px">
      <div class="project-finder__surface">
        <div class="project-finder__code"><p class="project-source-editor__scroll-hint">Scroll sideways to see long lines</p><div class="project-finder__code-body project-finder__code-body--numbered"><pre>${'x'.repeat(300)}</pre></div></div>
      </div>
      <div class="project-finder__surface"><textarea>${'x'.repeat(300)}</textarea></div>
    </div>`)
  await expect(page.getByText('Scroll sideways to see long lines')).toBeVisible()
  const scroller = page.locator('.project-finder__code')
  expect(await scroller.evaluate(element => element.scrollWidth > element.clientWidth)).toBeTruthy()
  const textarea = page.locator('textarea')
  expect(await textarea.evaluate(element => getComputedStyle(element).whiteSpace)).toBe('pre-wrap')
})
