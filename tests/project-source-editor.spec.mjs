/** The artifact shortcut edits source in the file's tab, which saves itself.
 * Since #2522 a project file has no Save or Cancel: typing is written shortly
 * after each pause, the file's tab keeps its text, and Done leaves the editor. */
import { expect, test } from '@playwright/test'
import { readFileSync } from 'node:fs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'

test('artifact source opens in Code, keeps each file in its own tab, and saves itself until Done', async ({ page, request }) => {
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
    // The project sidebar's Artifacts header opens every result as a page tab.
    await page.getByRole('button', { name: 'Artifacts, 4. Open all artifacts', exact: true }).click()
    await page.getByRole('button', { name: 'Edit source of First' }).click()
    const editor = page.getByRole('textbox', { name: 'Edit index.html', exact: true })
    await expect(editor).toHaveText('<h1>Original</h1>')
    await expect(page.getByRole('button', { name: 'Code', exact: true })).toHaveAttribute('aria-pressed', 'true')
    const state = page.locator('.project-source-editor__state')
    await expect(state).toHaveText('Saved')
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Cancel', exact: true })).toHaveCount(0)

    // Typing saves itself after a pause, without any Save action.
    await editor.fill('<h1>Draft</h1>')
    await expect.poll(() => savedContent('index.html'), { timeout: 10000 }).toBe('<h1>Draft</h1>')
    await expect(state).toHaveText('Saved')

    // Another file opens in a tab of its own; the first file's tab keeps its text.
    await page.getByRole('tab', { name: /^Artifacts/ }).click()
    await page.getByRole('button', { name: 'Edit source of Second' }).click()
    await expect(page.getByRole('textbox', { name: 'Edit other.md', exact: true })).toHaveText('# Other')
    // A file left with nothing unsaved comes back read, not in the editor.
    await page.getByRole('tab', { name: /^index\.html/ }).click()
    await expect(editor).toHaveCount(0)
    await page.getByRole('button', { name: 'Code', exact: true }).click()
    await expect(page.locator('.project-finder__surface')).toContainText('<h1>Draft</h1>')
    await page.getByRole('button', { name: 'Edit', exact: true }).click()
    await expect(editor).toHaveText('<h1>Draft</h1>')

    // Done leaves the editor and shows the saved file.
    await editor.fill('<h1>Saved</h1>')
    await page.getByRole('button', { name: 'Done', exact: true }).click()
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toBeVisible()
    await expect(editor).toHaveCount(0)
    await expect(page.locator('.project-finder__surface')).toContainText('<h1>Saved</h1>')
    await expect.poll(() => savedContent('index.html'), { timeout: 10000 }).toBe('<h1>Saved</h1>')
    expect(await savedContent('other.md')).toBe('# Other')
  } finally {
    const removed = await request.delete(url, { headers })
    expect(removed.status()).toBe(204)
  }
})

// The editor's code loads when a file opens to read. Until it is there, Edit
// shows the file in a stand-in nobody can type in, so no key ever lands in a
// box that is then swapped away; if it cannot load, a plain box edits the
// file instead and stays for that session.
async function editorFixture(page, request, name) {
  await page.goto(`${BASE}/shell/`, { waitUntil: 'domcontentloaded' })
  const token = await page.evaluate(() => localStorage.getItem('token'))
  expect(token).toBeTruthy()
  const headers = { Authorization: `Bearer ${token}` }
  const created = await request.post(`${BASE}/api/projects`, { headers, data: { name: `${name} ${Date.now()}`, template_id: 'blank' } })
  expect(created.ok()).toBeTruthy()
  const project = await created.json()
  const url = `${BASE}/api/projects/${project.id}`
  const seeded = await request.put(`${url}/file?path=notes.txt`, { headers, data: { content: 'original\n', expected_revision: null } })
  expect(seeded.ok()).toBeTruthy()
  return {
    project,
    savedContent: async () => (await (await request.get(`${url}/file?path=notes.txt`, { headers })).json()).content,
    open: async () => {
      await page.goto(`${BASE}/shell/?project=${project.id}`)
      await page.getByRole('button', { name: /^Files\b/ }).click()
      await page.locator('.project-tree__main').filter({ hasText: 'notes.txt' }).click()
      await expect(page.locator('.project-finder__surface')).toContainText('original')
    },
    remove: async () => expect((await request.delete(url, { headers })).status()).toBe(204),
  }
}

test.describe('while the editor code loads or fails', () => {
  // The service worker answers precached /assets/ itself, out of page.route's
  // sight: blocked here, the held or refused request is the one the page makes.
  test.use({ serviceWorkers: 'block' })

  test('while the editor loads, Edit shows the file to read only, then typing goes into the editor and saves', async ({ page, request }) => {
    const fixture = await editorFixture(page, request, 'Editor loading fixture')
    let release
    const held = new Promise(resolve => { release = resolve })
    try {
      await page.route('**/assets/codeEditorSetup-*.js', async route => { await held; await route.continue() })
      await fixture.open()
      await page.getByRole('button', { name: 'Edit', exact: true }).click()
      const standIn = page.locator('.project-code-editor__reading')
      const editor = page.getByRole('textbox', { name: 'Edit notes.txt', exact: true })
      await expect(standIn).toHaveText('original')
      await expect(page.getByRole('status').filter({ hasText: 'Opening the editor' })).toBeVisible()
      // Nothing there takes typing or focus, so nothing is lost when it goes.
      await expect(editor).toHaveCount(0)
      expect(await standIn.evaluate(element => { element.focus(); return document.activeElement === element })).toBe(false)
      release()
      await expect(standIn).toHaveCount(0)
      await editor.fill('Typed once the editor is there')
      await expect.poll(fixture.savedContent, { timeout: 15000 }).toBe('Typed once the editor is there')
    } finally {
      release()
      await fixture.remove()
    }
  })

  test('someone who will not wait edits in a plain box that stays when the editor arrives', async ({ page, request }) => {
    const fixture = await editorFixture(page, request, 'Editor stalled fixture')
    let release
    const held = new Promise(resolve => { release = resolve })
    try {
      await page.route('**/assets/codeEditorSetup-*.js', async route => { await held; await route.continue() })
      await fixture.open()
      await page.getByRole('button', { name: 'Edit', exact: true }).click()
      await page.getByRole('button', { name: 'Edit as plain text', exact: true }).click()
      const box = page.locator('textarea.project-code-editor__fallback')
      await expect(box).toBeFocused()
      await box.fill('Typed before')
      const arrived = page.waitForResponse(response => /\/assets\/codeEditorSetup-/.test(response.url()))
      release()
      await (await arrived).finished()
      await box.pressSequentially(' and after')
      await expect.poll(fixture.savedContent, { timeout: 15000 }).toBe('Typed before and after')
      await expect(page.locator('.project-code-editor .cm-content')).toHaveCount(0)
    } finally {
      release()
      await fixture.remove()
    }
  })

  test('when the editor cannot load, a plain box edits the file and saves', async ({ page, request }) => {
    const fixture = await editorFixture(page, request, 'Editor failed fixture')
    try {
      await page.route('**/assets/codeEditorSetup-*.js', route => route.abort())
      await fixture.open()
      await page.getByRole('button', { name: 'Edit', exact: true }).click()
      const box = page.locator('textarea.project-code-editor__fallback')
      await expect(box).toBeEditable()
      await expect(page.locator('.project-code-editor__loading')).toHaveCount(0)
      await box.fill('Typed in the plain box')
      await expect.poll(fixture.savedContent, { timeout: 15000 }).toBe('Typed in the plain box')
      await expect(page.locator('.project-code-editor .cm-content')).toHaveCount(0)
    } finally {
      await fixture.remove()
    }
  })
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
