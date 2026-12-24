/* A file named in a message becomes a short chip that still says, and copies as, its full path. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { tokenize } from '../markdown/markdownParser.js'

const vite = await createSsrRenderServer()
const { BlockToken } = await vite.ssrLoadModule('/src/components/ChatView/markdown/blocks.jsx')
const { frontmatterAsCode, headingSlug } = await vite.ssrLoadModule('/src/components/FileView/fileDocument.js')
const { docstringsAsComments } = await vite.ssrLoadModule('/src/components/ChatView/markdown/fileHighlight.js')
after(() => vite.close())

const render = (source, props = { onInternalNav() {} }) => tokenize(source)
  .map((token, key) => renderToStaticMarkup(createElement(BlockToken, { key, token, ...props }))).join('')

test('a file path shows its name and line, and keeps the whole path for assistive tech and copying', () => {
  const html = render('See `/data/platform/a file.js:12`.')
  assert.match(html, /class="file-chip"/)
  assert.match(html, /href="\/shell\/\?file=%2Fdata%2Fplatform%2Fa\+file\.js&amp;line=12"/)
  assert.match(html, /aria-label="\/data\/platform\/a file\.js, line 12"/)
  assert.match(html, /data-file-path="\/data\/platform\/a file\.js:12"/)
  assert.match(html, />a file\.js<\/span><span class="file-chip__line">line 12</)
})

test('a possible folder keeps its full path, and text outside the owner’s chat stays code', () => {
  const folder = render('In `/data/apps`.')
  assert.doesNotMatch(folder, /file-chip/)
  assert.match(folder, /<a class="md-workspace-file".*<code[^>]*>\/data\/apps<\/code>/)
  assert.doesNotMatch(render('See `/data/a.js`.', {}), /<a /)
})

test('note properties become a block, and headings answer to their link names', () => {
  assert.equal(frontmatterAsCode('---\ntitle: A\n---\n# B'), '```yaml\ntitle: A\n```\n\n# B')
  assert.equal(frontmatterAsCode('# B\n---\nx\n---\n'), '# B\n---\nx\n---\n')
  assert.equal(headingSlug('What’s new in 2.0?'), 'whats-new-in-20')
})

test('a Python docstring reads as commentary, and a string value does not', () => {
  const string = '<span class="hljs-string">"""x"""</span>'
  assert.equal(docstringsAsComments(`def a():\n  ${string}`), `def a():\n  ${string.replace('string', 'comment')}`)
  assert.equal(docstringsAsComments(`a = ${string}`), `a = ${string}`)
  assert.equal(docstringsAsComments('<span class="hljs-string">"x"</span>'), '<span class="hljs-string">"x"</span>')
})
