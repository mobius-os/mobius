/* A streaming reply's frames must not redo finished rendering work: a code
   block whose fence is still open is highlighted at most once per
   LIVE_HIGHLIGHT_INTERVAL_MS rather than on every frame, it is highlighted once
   more when its fence closes (rendering exactly what a saved block renders),
   and display math above the growing tail is never re-sanitised.
   Sanitiser calls are the work counter: every highlight and every math render
   passes through it exactly once. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const purifierId = '\0streaming-render-purifier'
const vite = await createSsrRenderServer({
  configFile: false,
  noExternal: ['dompurify'],
  plugins: [{
    name: 'count-sanitiser-calls',
    enforce: 'pre',
    resolveId(id) {
      if (id === 'dompurify') return purifierId
    },
    load(id) {
      if (id === purifierId) return `
        export const calls = [];
        export default { sanitize(html) { calls.push(html); return html } };
      `
    },
  }],
})
after(() => vite.close())
afterEach(unmountAll)

const { CodeBlock, LIVE_HIGHLIGHT_INTERVAL_MS, fencedCodeIsOpen } = await vite.ssrLoadModule(
  '/src/components/ChatView/markdown/blocks.jsx')
const { StandardMarkdown } = await vite.ssrLoadModule(
  '/src/components/ChatView/markdown/BlockRenderer.jsx')
const highlight = await vite.ssrLoadModule('/src/components/ChatView/markdown/highlight.js')
const { tokenize } = await vite.ssrLoadModule('/src/components/ChatView/markdown/markdownParser.js')
const purifier = await vite.ssrLoadModule(purifierId)
await highlight.whenHighlighterReady()

const wait = ms => act(() => new Promise(resolve => setTimeout(resolve, ms)))
const codeToken = text => tokenize(text).find(token => token.type === 'code')
const CODE = Array.from({ length: 40 }, (_, i) => `const value${i} = compute(${i}) // step ${i}`).join('\n')

test('an open fence is recognised until its closing fence arrives', () => {
  assert.equal(fencedCodeIsOpen(codeToken('```js\nconst a = 1')), true)
  assert.equal(fencedCodeIsOpen(codeToken('```js\nconst a = 1\n``')), true)
  assert.equal(fencedCodeIsOpen(codeToken('```js\nconst a = 1\n```')), false)
  assert.equal(fencedCodeIsOpen(codeToken('````\na\n```\n````  \n\nnext')), false)
  assert.equal(fencedCodeIsOpen(codeToken('~~~\nopen')), true)
  assert.equal(fencedCodeIsOpen(codeToken('    indented code')), false)
})

test('a streaming code block is not re-highlighted on every frame', async () => {
  highlight.clearSettledCodeHtml()
  purifier.calls.length = 0
  const frame = end => h(CodeBlock, { token: codeToken(`\`\`\`js\n${CODE.slice(0, end)}`) })
  const view = mount(frame(5))
  for (let end = 10; end < CODE.length; end += 5) view.rerender(frame(end))
  view.rerender(frame(CODE.length))
  const frames = Math.floor(CODE.length / 5)
  assert.ok(purifier.calls.length <= 1,
    `${frames} frames rendered within one interval highlighted ${purifier.calls.length} times`)

  await wait(LIVE_HIGHLIGHT_INTERVAL_MS + 50)
  assert.ok(purifier.calls.length <= 2, 'one more highlight once the interval passes')
  const code = view.container.querySelector('code')
  const highlighted = code.querySelector('span')
  assert.ok(highlighted, 'the latest highlight shows while the fence is open')
  assert.equal(highlighted.innerHTML, highlight.highlightSync(CODE, 'js'),
    'a highlight taken after the last frame covers all of the text')
})

test('text written after the latest highlight shows as plain text, never hidden', async () => {
  highlight.clearSettledCodeHtml()
  const frame = end => h(CodeBlock, { token: codeToken(`\`\`\`js\n${CODE.slice(0, end)}`) })
  const view = mount(frame(60))
  await wait(LIVE_HIGHLIGHT_INTERVAL_MS + 50)
  view.rerender(frame(120))
  const code = view.container.querySelector('code')
  const [highlighted, rest] = code.childNodes
  assert.equal(highlighted.innerHTML, highlight.highlightSync(CODE.slice(0, 60), 'js'))
  assert.equal(rest.textContent, CODE.slice(60, 120))
})

test('closing the fence highlights once more and renders what a saved block renders', async () => {
  highlight.clearSettledCodeHtml()
  const view = mount(h(CodeBlock, { token: codeToken(`\`\`\`js\n${CODE.slice(0, 200)}`) }))
  await wait(LIVE_HIGHLIGHT_INTERVAL_MS + 50)
  purifier.calls.length = 0
  view.rerender(h(CodeBlock, { token: codeToken(`\`\`\`js\n${CODE}\n\`\`\``) }))
  assert.equal(purifier.calls.length, 1, 'the closed block is highlighted exactly once')
  const code = view.container.querySelector('code')
  assert.equal(code.childNodes.length, 0, 'a finished block holds only the highlighted HTML')
  assert.equal(code.innerHTML, highlight.highlightSync(CODE, 'js'),
    'the same HTML the uncached path produced')
  assert.equal(code.getAttribute('class'), 'md-code language-js')

  view.rerender(h(CodeBlock, { token: codeToken(`\`\`\`js\n${CODE}\n\`\`\`\n\nmore`) }))
  const saved = mount(h(CodeBlock, { token: codeToken(`\`\`\`js\n${CODE}\n\`\`\``) }))
  assert.equal(saved.container.querySelector('code').innerHTML, code.innerHTML)
  assert.equal(purifier.calls.length, 1, 're-rendering or remounting the finished block reuses its HTML')
})

test('display math above a streaming tail is not re-sanitised per frame', async () => {
  const math = '$$\na^2 + b^2 = c^2\n$$\n\n'
  const tail = 'The proof follows from the construction of the squares on each side.'
  const view = mount(h(StandardMarkdown, { text: `${math}${tail.slice(0, 5)}`, isStreaming: true }))
  const formula = () => view.container.querySelector('.md-math-block')
  for (let tries = 0; formula()?.innerHTML === undefined && tries < 100; tries += 1) await wait(20)
  assert.match(formula().innerHTML, /katex/, 'the formula renders through KaTeX')
  purifier.calls.length = 0
  for (let end = 10; end <= tail.length; end += 5) {
    view.rerender(h(StandardMarkdown, { text: `${math}${tail.slice(0, end)}`, isStreaming: true }))
  }
  await wait(20)
  assert.equal(purifier.calls.length, 0, 'streamed frames leave the finished formula alone')
})
