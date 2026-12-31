// The bar over an open file or artifact, alone in a pane of a given width, over
// an in-page fake backend (projectToolbarMounted.test.js). `?show=` picks what
// is open: website, unbuilt (a website not built yet), pdf (built from sources that changed since, so it says so),
// editor (a changed file whose edits the server refuses), or file (a changed PDF
// in the project). `?text=` names the file the editor opens and `&chars=` how long
// it is; `&beside=` names a second, short file, shown by
// `window.showFile(path)`. `window.changeElsewhere(chars)` gives the edited
// file that length, as someone else's change. `window.lostOutput` makes a rebuilt artifact's output fail. `?name=1` adds the
// Back button and name the bar has where no tab says them, and `?project=` names
// the project Back leads to. All content invented.
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ArtifactWorkspace from '../../components/Projects/ArtifactWorkspace.jsx'
import ProjectFinder from '../../components/Projects/ProjectFinder.jsx'
import '../../index.css'

const params = new URLSearchParams(location.search)
const show = params.get('show')
const named = params.get('name') === '1'

// Two pages, small enough to write out.
function twoPagePdf() {
  const page = contents => `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 260] /Contents ${contents} 0 R >>`
  const stream = text => `<< /Length ${text.length} >>\nstream\n${text}\nendstream`
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>',
    page(5), page(6),
    stream('40 40 60 60 re f'), stream('20 90 160 90 re f'),
  ]
  let body = '%PDF-1.4\n'
  const offsets = objects.map((object, index) => {
    const at = body.length
    body += `${index + 1} 0 obj\n${object}\nendobj\n`
    return at
  })
  const xref = body.length
  body += `xref\n0 7\n0000000000 65535 f \n${offsets.map(at => `${String(at).padStart(10, '0')} 00000 n \n`).join('')}`
  return `${body}trailer\n<< /Size 7 /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF`
}

const json = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
const ARTIFACTS = [
  { id: 'website', name: 'Garden site', preview: 'html', status: 'ready', has_output: true, output_rel: 'artifacts/website/output/index.html' },
  { id: 'unbuilt', name: 'Garden site', preview: 'html', status: '', has_output: false },
  { id: 'pdf', name: 'Garden plan', preview: 'pdf', status: params.get('status') || 'stale', has_output: true, output_rel: 'artifacts/pdf/output/plan.pdf' },
]
window.fetch = async (input, options) => {
  const path = new URL(typeof input === 'string' ? input : input.url, location.href).pathname
  if (path.endsWith('/build') && options?.method === 'POST') { Object.assign(ARTIFACTS.find(({ id }) => id === 'pdf'), { status: 'ok', updated_at: `build ${window.builds = (window.builds || 0) + 1}` }); return json({}) }
  if (path.endsWith('.pdf') && window.lostOutput) return json({ detail: 'Unavailable' }, 503)
  if (path.endsWith('/artifacts')) return json(ARTIFACTS)
  if (path.endsWith('.pdf')) return new Response(twoPagePdf(), { headers: { 'Content-Type': 'application/pdf' } })
  if (path.endsWith('.html')) return new Response('<!doctype html><p>Garden</p>', { headers: { 'Content-Type': 'text/html' } })
  return json({})
}

const beside = params.get('beside') && `notes/${params.get('beside')}`
const change = { path: show === 'file' ? 'notes/plan.pdf' : `notes/${params.get('text') || 'plan.md'}`, status: 'modified', additions: 1200, deletions: 340 }
const table = chars => 'day,loaves\n'.padEnd(chars, `1,${'rye '.repeat(200)}\n`)
let text = params.has('chars') ? table(Number(params.get('chars'))) : 'Plant beans.\n'
let revision = 1
window.changeElsewhere = chars => {
  text = table(chars)
  revision += 1
  window.dispatchEvent(new CustomEvent('mobius:project-change', { detail: { projectId: 'garden', change: { path: change.path } } }))
}
const fileSource = {
  id: 'garden',
  readOnly: false,
  liveSync: true,
  changes: async () => json({ cursor: 1, changes: [] }),
  filesKey: path => ['files', path],
  gitStatusKey: () => ['git'],
  gitDiffKey: path => ['git', path],
  files: async path => json({ path, entries: path ? [{ name: change.path.split('/').pop(), path: change.path, type: 'file', size: 20 }] : [{ name: 'notes', path: 'notes', type: 'directory' }] }),
  gitStatus: async () => json({ available: true, branch: 'main', head: 'abc', repository_scope: 'project', changes: [change], counts: { modified: 1 }, line_stats: change }),
  gitDiff: async () => json({ available: true, ...change, patch: 'diff --git a/notes/plan.md b/notes/plan.md\n--- a/notes/plan.md\n+++ b/notes/plan.md\n@@ -1 +1 @@\n-Old\n+New\n' }),
  readFile: async path => show === 'file' ? new Response(twoPagePdf(), { headers: { 'Content-Type': 'application/pdf' } }) : json({ path, content: path === beside ? 'Plant beans.\n' : text, revision: path === beside ? 'r1' : `r${revision}` }),
  writeFile: async () => json({ detail: 'The disk is full.' }, 507),
  invalidate: async () => {},
}

const requestedFile = { path: change.path, key: 1 }
function Tabs() {
  const [file, setFile] = React.useState(change.path)
  window.showFile = setFile
  return <ProjectFinder projectId="garden" projectName="Garden" fileSource={fileSource} file={file} openFiles={[change.path, beside].filter(Boolean)} onOpenFile={setFile} />
}
const screen = ['editor', 'file'].includes(show)
  ? named ? <ProjectFinder projectId="garden" projectName="Garden" fileSource={fileSource} requestedFile={requestedFile} /> : <Tabs />
  : <ArtifactWorkspace projectId="garden" projectName={params.get('project') || 'Garden'} artifactId={show} onOpenProject={named ? () => {} : undefined} allowOpenInNewTab />

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <div style={{ display: 'flex', width: `${params.get('width')}px`, height: '600px' }}>{screen}</div>
  </QueryClientProvider>,
)
