/* Focused contracts for built artifact viewer controls and PDF sizing. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ProjectPdfPreview, PdfZoom, pdfZoomActions, projectPdfScale } = await vite.ssrLoadModule('/src/components/Projects/ProjectPdfPreview.jsx')
const { default: ArtifactWorkspace } = await vite.ssrLoadModule('/src/components/Projects/ArtifactWorkspace.jsx')
const { projectQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')
after(() => vite.close())

test('fit page respects both viewport dimensions; fit width caps upscaling before zoom', () => {
  const page = { width: 400, height: 800 }
  assert.equal(projectPdfScale(page, 1228, 628, 'page', 1), 0.75)
  assert.equal(projectPdfScale(page, 1228, 628, 'width', 1), 2)
  assert.equal(projectPdfScale(page, 1228, 628, 'width', 1.5), 3)
  assert.equal(projectPdfScale(page, 1228, 628, 'page', 2), 1.5)
})

test('a built PDF’s zoom and Download are in its bar and in the ••• menu of a narrow one; a page alone has no bar', () => {
  assert.doesNotMatch(renderToStaticMarkup(React.createElement(ProjectPdfPreview, { title: 'Paper' })), /project-toolbar|button/)
  const view = { shown: true, fit: 'page', zoom: 1, setSize() {} }
  assert.deepEqual(pdfZoomActions(view).map(action => [action.label, action.checked]), [['Zoom in', undefined], ['Zoom out', undefined], ['Fit page', true], ['Fit width', false]])
  assert.match(renderToStaticMarkup(React.createElement(PdfZoom, { view })), /aria-label="Fit page"[^>]*aria-pressed="true"/)
  // Zooming keeps its bounds, and choosing a fit resets the zoom.
  const sizes = []
  const at = zoom => pdfZoomActions({ shown: true, fit: 'page', zoom, setSize: next => sizes.push(typeof next === 'function' ? next({ fit: 'page', zoom }) : next) })
  at(3)[0].onClick(); at(0.5)[1].onClick(); at(2)[3].onClick()
  assert.deepEqual(sizes, [{ fit: 'page', zoom: 3 }, { fit: 'page', zoom: 0.5 }, { fit: 'width', zoom: 1 }])
})

test('an empty PDF file fails visibly instead of loading forever', () => {
  const render = data => renderToStaticMarkup(React.createElement(ProjectPdfPreview, { title: 'Paper', data }))
  const empty = render(new Uint8Array())
  assert.match(empty, /role="alert"[\s\S]*Couldn’t render this PDF[\s\S]*The PDF file is empty\./)
  assert.doesNotMatch(render(null), /role="alert"/, 'absent data is still loading, not a failure')
})

test('built viewer exposes project navigation and respects read-only rebuild permission', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts('p'), [{
    id: 'paper', name: 'Paper', preview: 'pdf', status: 'ready', has_output: true,
    output_rel: 'artifacts/paper/output/paper.pdf',
  }])
  const render = readOnly => renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ArtifactWorkspace, { projectId: 'p', artifactId: 'paper', readOnly, onOpenProject() {} })))
  assert.match(render(false), /class="back-link" aria-label="Back to Project"/)
  assert.match(render(false), /aria-label="Rebuild"/)
  assert.doesNotMatch(render(true), /Rebuild/)
})

test('only the owner shell offers a credential-free isolated website result tab', () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(projectQueries.keys.artifacts('project-7'), [{
    id: 'site', name: 'Site', preview: 'html', status: 'ready', has_output: true,
    output_rel: 'artifacts/site/output/index.html',
  }])
  const render = allowOpenInNewTab => renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ArtifactWorkspace, { projectId: 'project-7', artifactId: 'site', allowOpenInNewTab })))
  const owner = render(true)
  assert.match(owner, /href="\/shell\/\?project=project-7&amp;result=site" target="_blank" rel="noopener noreferrer"/)
  assert.doesNotMatch(owner, /token=|artifacts\/site\/output/)
  assert.doesNotMatch(render(false), /Open in new tab/)
  // Every control of the result is in one bar.
  assert.equal(owner.match(/class="project-toolbar"/g).length, 1)
  for (const label of ['Phone', 'Desktop', 'Reload', 'Rebuild', 'More actions']) assert.ok(owner.includes(label), label)
})
