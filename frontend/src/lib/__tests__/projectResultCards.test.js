/* Result cards: live thumbnails, the build log and delete; the viewer's full screen. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ProjectArtifacts } = await vite.ssrLoadModule('/src/components/Projects/ProjectArtifacts.jsx')
const { default: ArtifactWorkspace } = await vite.ssrLoadModule('/src/components/Projects/ArtifactWorkspace.jsx')
const { default: ProjectPreviewFrame } = await vite.ssrLoadModule('/src/components/Projects/ProjectPreviewFrame.jsx')
const { resultQualifiers } = await vite.ssrLoadModule('/src/lib/projectArtifacts.js')
const { projectQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
after(() => vite.close())

const RESULTS = [
  { id: 'site', name: 'Site', builder: 'website', preview: 'html', status: 'ok', has_output: true, output_rel: 'artifacts/site/output/index.html', source: 'index.html' },
  { id: 'paper', name: 'Paper', builder: 'latex', preview: 'pdf', status: 'error', has_output: false, source: 'paper.tex' },
]

function render(element, projectId, rows) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts(projectId), rows)
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client }, element))
}

function cardOf(markup, name) {
  const start = markup.indexOf(`aria-label="Open ${name}"`)
  const cardStart = markup.lastIndexOf('class="project-artifacts__card"', start)
  const next = markup.indexOf('class="project-artifacts__card"', start)
  return markup.slice(cardStart, next === -1 ? undefined : next)
}

test('each result is a card led by its thumbnail, with build log only after a failed build', () => {
  const markup = render(React.createElement(ProjectArtifacts, { projectId: 'p', onEditSource() {} }), 'p', RESULTS)
  const site = cardOf(markup, 'Site')
  const paper = cardOf(markup, 'Paper')
  for (const card of [site, paper]) {
    assert.match(card, /class="project-artifacts__thumb" tabindex="-1" aria-hidden="true"/)
    assert.match(card, /class="result-thumbnail" aria-hidden="true" inert=""/)
  }
  assert.doesNotMatch(site, /Build log/)
  assert.match(paper, /aria-expanded="false"[^>]*>.*Build log/)
  assert.match(site, /aria-label="Delete Site"/)
  assert.match(site, /aria-label="Edit source of Site"/)
})

test('a phone lists results as rows: icon, name and state, with the actions in one menu', () => {
  const markup = render(React.createElement(ProjectArtifacts, { projectId: 'p', onEditSource() {}, compact: true }), 'p', RESULTS)
  assert.doesNotMatch(markup, /project-artifacts__thumb|project-artifacts__tools|artifact-pill/)
  assert.match(markup, /aria-label="Open Site"[^]*?project-identity-icon--disc[^]*?<strong class="settings-item__title">Site<\/strong><small class="settings-item__sub">[^<]* · <span class="project-artifacts__state--ok">Built<\/span>/)
  assert.match(markup, /project-artifacts__state--error">Build failed</)
  assert.match(markup, /aria-label="Actions for Site" aria-haspopup="menu" aria-expanded="false"/)
  const reader = render(React.createElement(ProjectArtifacts, { projectId: 'p', canBuild: false, compact: true }), 'p', RESULTS)
  assert.doesNotMatch(reader, /Actions for Site/, 'no menu without an action in it')
  assert.match(reader, /Actions for Paper/, 'its build log is still there to read')
})

test('results that share a name are told apart by source, else by type', () => {
  const row = (id, name, source, type_name) => ({ id, name, source, type_name })
  assert.deepEqual([...resultQualifiers([
    row('a', 'main', 'draft/main.tex', 'PDF'), row('b', 'main', 'final/main.tex', 'PDF'),
    row('c', 'Talk', 'talk.md', 'Slides'), row('d', 'Talk', 'talk.md', 'PDF'),
    row('e', 'Site', 'index.html', 'Website'),
  ])], [['a', 'draft/main.tex'], ['b', 'final/main.tex'], ['c', 'Slides'], ['d', 'PDF']])
  const twins = [RESULTS[0], { ...RESULTS[0], id: 'old', source: 'old/index.html' }]
  assert.match(render(React.createElement(ProjectArtifacts, { projectId: 'p' }), 'p', twins), /aria-label="Delete Site \(old\/index\.html\)"/, 'on a computer too')
})

test('those who cannot build see no build or delete action', () => {
  const markup = render(React.createElement(ProjectArtifacts, { projectId: 'p', canBuild: false }), 'p', RESULTS)
  assert.doesNotMatch(markup, /aria-label="(Delete|Rebuild|Build) /)
  assert.match(markup, /Build log/)
})

test('the viewer offers full screen only where the browser supports it', () => {
  const view = () => render(React.createElement(ArtifactWorkspace, { projectId: 'p', artifactId: 'site', readOnly: true }), 'p', RESULTS)
  assert.doesNotMatch(view(), /Full screen/)
  globalThis.document = { fullscreenEnabled: true }
  try {
    assert.match(view(), /role="toolbar" aria-label="Artifact actions">.*aria-label="Full screen"/)
  } finally {
    delete globalThis.document
  }
})

test('a result frame may go full screen; other previews may not', () => {
  const frame = props => render(React.createElement(ProjectPreviewFrame, { projectId: 'p', sourcePath: 'index.html', title: 'Site', srcDoc: '<p>hi</p>', ...props }), 'p', [])
  assert.match(frame({ allowFullscreen: true }), /sandbox="allow-scripts" allow="fullscreen"/)
  assert.doesNotMatch(frame({}), /allow="fullscreen"/)
})

// A 220px card cannot hold the name, its pill and four actions on one line:
// the actions once squeezed Open to a sliver and pushed Delete out of the card.
test('a result card gives its name and pill a line of their own, with the actions wrapping below', async () => {
  const { readFileSync } = await import('node:fs')
  const css = readFileSync(new URL('../../components/Projects/Projects.css', import.meta.url), 'utf8')
  const rule = selector => css.match(new RegExp(`^${selector.replace(/[.]/g, '\\.')} \\{([^}]*)\\}`, 'm'))[1]
  assert.match(rule('.project-artifacts__meta'), /flex-wrap: wrap/)
  assert.match(rule('.project-artifacts__card .project-artifacts__main'), /flex: 1 1 100%/)
  const tools = rule('.project-artifacts__tools')
  assert.match(tools, /flex: 1 1 100%/)
  assert.match(tools, /flex-wrap: wrap/)
  assert.match(tools, /min-width: 0/)
})

test('a result wears its project type’s drawing, or its output’s when that type has none', () => {
  const drawing = kind => {
    const template = { kind, artifact_types: [{ id: 'website' }] }
    const row = cardOf(render(React.createElement(ProjectArtifacts, { projectId: 'p', template }), 'p', [{ ...RESULTS[0], has_output: false }]), 'Site')
    return row.match(/project-identity-icon--disc[^]*?lucide-([\w-]+)/)[1]
  }
  assert.equal(drawing('game'), 'gamepad-2')
  assert.equal(drawing('from-a-new-app'), 'globe')
})

test('a result’s color follows what it is made of', () => {
  const tone = row => render(React.createElement(ProjectArtifacts, { projectId: 'p', compact: true }), 'p', [{ id: 'r', name: 'R', status: 'ok', ...row }])
    .match(/data-tinted="true"[^>]*--project-icon-accent:(#\w+)/)[1]
  const tones = [{ builder: 'app' }, { preview: 'html' }, { preview: 'pdf' }, { preview: 'image' }, {}].map(tone)
  assert.equal(new Set(tones).size, tones.length)
})
