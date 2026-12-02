/** The shell imports every Apps SDK style layer except the SDK's duplicate KaTeX stylesheet. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const shellCss = readFileSync(new URL('../../index.css', import.meta.url), 'utf8')
const sdkIndex = readFileSync(
  new URL('../../../node_modules/@openai/apps-sdk-ui/dist/es/styles/index.css', import.meta.url),
  'utf8',
)
const imports = css => [...css.matchAll(/@import\s+"([^"]+)"/g)].map(([, path]) => path)

test('shell CSS imports the SDK style layers in SDK order, without its KaTeX copy', () => {
  const sdkLayers = imports(sdkIndex)
    .map(path => path.replace(/^\.\//, '').replace(/\.css$/, ''))
  assert.ok(sdkLayers.some(layer => layer.startsWith('katex')), 'SDK still bundles KaTeX')
  const expected = sdkLayers.filter(layer => !layer.startsWith('katex'))
  const shellLayers = imports(shellCss)
    .filter(path => path.includes('@openai/apps-sdk-ui/'))
    .map(path => path.split('/styles/')[1].replace(/\.css$/, ''))
  assert.deepEqual(shellLayers, expected)
  assert.doesNotMatch(shellCss, /@import\s+"@openai\/apps-sdk-ui\/css"/)
})
