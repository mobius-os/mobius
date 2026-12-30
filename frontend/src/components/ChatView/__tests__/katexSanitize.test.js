/**
 * Render the real inline and display formulas through math.js and inspect what
 * it hands DOMPurify. The sanitizer double returns deliberately different HTML,
 * so bypassing it (or ignoring its return value) cannot pass. This is wiring
 * and policy coverage, NOT DOMPurify's browser parsing/XSS behavior.
 *
 * cd frontend && node --loader=./src/lib/__tests__/vite-env-loader.mjs \
 *   --test src/components/ChatView/__tests__/katexSanitize.test.js
 */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const doubles = {
  dompurify: `
    export const calls = [];
    export default { sanitize(html, config) {
      const clean = '<math data-sanitized="' + (calls.length + 1) + '"><mi>safe</mi></math>';
      calls.push({ html, config, clean });
      return clean;
    } };
  `,
  // KaTeX arrives when the test lets it, as a slow download does.
  katex: `
    export const calls = [];
    let arrive;
    export const arrived = new Promise(resolve => { arrive = resolve });
    export { arrive };
    const raw = '<math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi></math>'
      + '<script>unsafe()</script><img src=x onerror="unsafe()">';
    export default { raw, renderToString(tex, options) { calls.push({ tex, ...options }); return raw } };
  `,
}
const vite = await createSsrRenderServer({
  configFile: false,
  noExternal: Object.keys(doubles),
  plugins: [{
    name: 'math-library-doubles',
    enforce: 'pre',
    resolveId: id => (id in doubles ? `\0double-${id}` : null),
    load: id => doubles[id.replace('\0double-', '')] ?? null,
    transform: (source, id) => (id.endsWith('/markdown/math.js')
      ? source.replace("import('katex')", "import('katex').then(async module => { await module.arrived; return module })")
      : null),
  }],
})
after(() => vite.close())
afterEach(unmountAll)
const { default: InlineContent } = await vite.ssrLoadModule('/src/components/ChatView/markdown/InlineContent.jsx')
const { MathBlock } = await vite.ssrLoadModule('/src/components/ChatView/markdown/blocks.jsx')
const purifier = await vite.ssrLoadModule('\0double-dompurify')
const katex = await vite.ssrLoadModule('\0double-katex')

const sites = [
  { name: 'inline token', tag: 'span', selector: '.md-math-inline', displayMode: false,
    element: tex => h(InlineContent, { tokens: [{ type: 'inlineKatex', text: tex, displayMode: false }] }) },
  { name: 'display-mode inline token', tag: 'div', selector: '.md-math-block', displayMode: true,
    element: tex => h(InlineContent, { tokens: [{ type: 'inlineKatex', text: tex, displayMode: true }] }) },
  { name: 'block math', tag: 'div', selector: '.md-math-block', displayMode: true,
    element: tex => h(MathBlock, { tex }) },
]
const tick = () => act(() => new Promise(resolve => setTimeout(resolve, 5)))
const show = (site, tex) => {
  const { container } = mount(site.element(tex))
  return () => container.querySelector(site.selector)
}
/** The formula's element once sanitized HTML has replaced its TeX. */
async function rendered(formula) {
  const deadline = Date.now() + 10_000
  while (!/data-sanitized/.test(formula().innerHTML) && Date.now() < deadline) await tick()
  return formula()
}

function assertMathPolicy(config) {
  assert.ok(config, 'the sink must supply its production MathML policy')
  for (const tag of ['math', 'mrow', 'mn', 'mo', 'mi', 'mfrac', 'msqrt', 'msup', 'msub']) {
    assert.ok(config.ADD_TAGS.includes(tag), `MathML <${tag}> must remain supported`)
  }
  for (const attr of ['display', 'xmlns']) {
    assert.ok(config.ADD_ATTR.includes(attr), `${attr} must remain supported`)
  }
  assert.equal(config.FORCE_BODY, true)
  assert.ok(!config.ADD_TAGS.includes('script'), 'script must not be added to the policy')
  assert.ok(!config.ADD_ATTR.some(attr => /^on/i.test(attr)), 'event-handler attrs must not be added')
}

test('formulas show their TeX as text until KaTeX has loaded', async () => {
  const tex = '<img src=x onerror=unsafe()>'
  const formulas = sites.map(site => show(site, tex))
  await tick()
  for (const formula of formulas) {
    assert.equal(formula().textContent, tex)
    assert.equal(formula().querySelector('img'), null)
  }
  assert.equal(purifier.calls.length, 0)

  katex.arrive()
  for (const formula of formulas) assert.match((await rendered(formula)).innerHTML, /data-sanitized/)
})

for (const [index, site] of sites.entries()) {
  test(`${site.name} sends raw math through the actual sanitizer policy and renders only its result`, async () => {
    purifier.calls.length = 0
    katex.calls.length = 0
    const tex = `x + ${index}`
    const formula = await rendered(show(site, tex))
    assert.deepEqual(katex.calls, [{ tex, displayMode: site.displayMode, throwOnError: false }])
    assert.equal(purifier.calls.length, 1, 'every formula must invoke DOMPurify exactly once')
    const [call] = purifier.calls
    assert.equal(call.html, katex.default.raw, 'raw KaTeX output must reach the actual sanitizer')
    assertMathPolicy(call.config)
    assert.equal(formula.innerHTML, call.clean, 'only the sanitized result reaches the page')
    assert.equal(formula.tagName.toLowerCase(), site.tag)

    assert.equal((await rendered(show(site, tex))).innerHTML, call.clean)
    assert.equal(purifier.calls.length, 1, 'the same formula shown again reuses its sanitized HTML')
  })
}
