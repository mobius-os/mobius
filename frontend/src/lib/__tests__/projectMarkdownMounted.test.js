// A project's Markdown file in Chromium (projectMarkdown.fixture.jsx): it does
// what the same file does opened from a chat, with the project's own files.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('projectMarkdown.fixture.jsx')

async function openGuide() {
  const page = await open({}, { viewport: { width: 1000, height: 640 } })
  page.setDefaultTimeout(5000)
  await page.getByRole('heading', { name: 'Garden' }).waitFor()
  return page
}

test('code is drawn as typed and in colour without the shell around it', { skip }, async () => {
  const page = await openGuide()
  const { ligatures, keyword, plain } = await page.locator('.file-document').evaluate(content => ({
    ligatures: [...content.querySelectorAll('code, pre')].map(item => getComputedStyle(item).fontVariantLigatures),
    keyword: getComputedStyle(content.querySelector('.hljs-keyword')).color,
    plain: getComputedStyle(content.querySelector('pre')).color,
  }))
  assert.deepEqual(ligatures, ['none', 'none', 'none'])
  assert.notEqual(keyword, plain)
})

test('a section link scrolls to its heading or to the place the file names', { skip }, async () => {
  const page = await openGuide()
  const address = page.url()
  const inView = target => page.locator(target).evaluate(node => {
    const at = node.getBoundingClientRect().top
    const box = node.closest('.project-markdown').getBoundingClientRect()
    return at >= box.top && at < box.bottom
  })
  for (const [link, target] of [['Watering', 'h2'], ['Notes', '[data-section="my-notes"]']]) {
    await page.locator('.project-markdown').evaluate(scroller => { scroller.scrollTop = 0 })
    assert.equal(await inView(target), false)
    await page.getByRole('link', { name: link }).click()
    assert.equal(await inView(target), true, link)
  }
  assert.equal(page.url(), address)
})

test('pictures of the project are shown, and a missing one reads as its description', { skip }, async () => {
  const page = await openGuide()
  await page.waitForFunction(() => {
    const pictures = [...document.querySelectorAll('.file-document img')]
    return pictures.length === 2 && pictures.every(picture => picture.naturalWidth > 0)
  })
  await page.getByText('Lost picture').waitFor()
  assert.match(await page.getByAltText('Sign').getAttribute('src'), /^data:/, 'an SVG never gets an address of the shell’s own site')
})

test('typing beside the page does not read its pictures again', { skip }, async () => {
  const page = await openGuide()
  await page.getByRole('button', { name: 'Edit', exact: true }).click()
  await page.getByRole('button', { name: 'Preview', exact: true }).click()
  await page.locator('.file-document').getByText('Lost picture').waitFor()
  await page.evaluate(() => { window.reads.length = 0 })
  await page.locator('.cm-content').click()
  await page.keyboard.type('Peas and beans')
  await page.locator('.file-document').getByText('Peas and beans').waitFor()
  await page.waitForFunction(() => document.querySelectorAll('.file-document img[src]').length === 2)
  assert.deepEqual(await page.evaluate(() => window.reads.filter(path => path !== 'docs/guide.md')), [])
})

test('only the project’s own links open in it, and every link leads somewhere of its own', { skip }, async () => {
  const page = await openGuide()
  const link = name => page.getByRole('link', { name }).evaluate(node => [node.getAttribute('href'), node.target])
  assert.deepEqual(await link('Plan'), ['/shell/?project=garden', ''])
  assert.deepEqual(await link('List'), ['/shell/?file=%2Fdata%2Fshared%2Flist.md', '_blank'])
  await page.getByRole('link', { name: 'Plan' }).click()
  await page.getByRole('heading', { name: 'Plan' }).waitFor()
})

test('a file cannot name elements of the page or pass a link off as the project’s', { skip }, async () => {
  const page = await openGuide()
  const html = await page.evaluate(async () => {
    const { fileDocumentHtml } = await import('/src/components/FileView/fileDocument.js')
    return fileDocumentHtml('<a id="location" name="body" data-file-path="secret.md" href="https://example.com/">Away</a>', '/data/a.md')
  })
  assert.doesNotMatch(html, / (?:id|name|data-file-path)=/)
  assert.match(html, /data-section="location"/)
})
