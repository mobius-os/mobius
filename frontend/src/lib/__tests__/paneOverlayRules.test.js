/* The pane-overlay check keeps overlays opened inside a pane in that pane:
   no document.body portals, and position: fixed only where an allowlist entry
   says why a surface is window-scoped. */
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  bodyPortalCount, fixedPositionSelectors, paneOverlayFailures,
} from '../../../scripts/pane-overlay-rules.mjs'

test('fixed-position rules are found by selector, including inside at-rules', () => {
  const css = `
    .a { position: absolute; }
    /* .commented { position: fixed; } */
    .b, .c { inset: 0; position:fixed; }
    @media (max-width: 700px) { .d { color: red; position: fixed } }
    .e { position: fixed-ish; }
  `
  assert.deepEqual(fixedPositionSelectors(css), ['.b, .c', '.d'])
})

test('only portals whose target is document.body count', () => {
  assert.equal(bodyPortalCount(`createPortal(<div onClick={() => f(1)} />, document.body)`), 1)
  assert.equal(bodyPortalCount(`createPortal(\n  <Sheet />,\n  document.body,\n)`), 1)
  assert.equal(bodyPortalCount(`createPortal(children, overlay.host)`), 0)
  assert.equal(bodyPortalCount(`createPortal(<a>{document.body.id}</a>, host)`), 0)
})

test('every finding needs a reasoned entry, and every entry a finding', () => {
  const allowlist = { fixed: { 'a.css': { '.ok': 'Whole window.', '.gone': 'Stale.', '.blank': ' ' } } }
  const failures = paneOverlayFailures({
    fixed: { 'a.css': ['.ok', '.new', '.blank'] },
    portals: { 'x.jsx': 1, 'y.jsx': 0 },
  }, allowlist)
  assert.equal(failures.length, 4)
  assert.ok(failures.some(f => f.includes('`.new` uses position: fixed')))
  assert.ok(failures.some(f => f.includes('obsolete entry `.gone`')))
  assert.ok(failures.some(f => f.includes('`.blank` has no reason')))
  assert.ok(failures.some(f => f.startsWith('x.jsx: createPortal into document.body')))
  assert.deepEqual(paneOverlayFailures({ fixed: { 'a.css': ['.ok'] }, portals: {} },
    { fixed: { 'a.css': { '.ok': 'Whole window.' } } }), [])
})
