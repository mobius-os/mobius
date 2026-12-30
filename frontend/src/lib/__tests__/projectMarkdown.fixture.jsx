// A project's Markdown file in the project's Files, over an in-page fake
// backend and without the shell around it, as on a guest's page of the project
// (projectMarkdownMounted.test.js). `window.reads` lists the files read, and
// `window.fileDocumentHtml` is the renderer itself.
// All content invented.
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectFinder from '../../components/Projects/ProjectFinder.jsx'
import { fileDocumentHtml } from '../../components/FileView/fileDocument.js'
import '../../index.css'

const GUIDE = `# Garden

[Watering](#watering) [Notes](#my-notes) [Plan](plan.md) [List](/data/shared/list.md)

Water when \`dry != true\`.

\`\`\`js
const beans = 3 // rows
\`\`\`

![Bed](../pictures/bed.png) ![Sign](../pictures/sign.svg) ![Lost picture](gone.png)

${'Weeds.\n\n'.repeat(60)}
## Watering

${'Rain.\n\n'.repeat(60)}
<a id="my-notes"></a>

${'Sun.\n\n'.repeat(60)}`

const BED = Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='), letter => letter.charCodeAt(0))
const SIGN = '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="10"><rect width="20" height="10"/></svg>'
const json = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
const text = (path, content, mime) => json({ path, content, mime_type: mime, revision: 'r1' })

// The theme every Möbius page is given; code takes its colours from it.
document.head.insertAdjacentHTML('beforeend', '<style>:root{color-scheme:light;--bg:#fff;--surface:#f6f6f6;--text:#1a1a1a;--muted:#6b6b6b;--accent:#3b6fd4;--green:#0b7a4b;--warning:#8a5a00}</style>')

window.fetch = async () => json({})
window.reads = []
window.fileDocumentHtml = fileDocumentHtml
const fileSource = {
  id: 'garden',
  readOnly: false,
  filesKey: path => ['files', path],
  gitStatusKey: () => ['git'],
  gitDiffKey: path => ['git', path],
  files: async path => json({ path, entries: [] }),
  gitStatus: async () => json({ available: false }),
  readFile: async path => {
    window.reads.push(path)
    if (path === 'pictures/bed.png') return new Response(BED, { headers: { 'Content-Type': 'image/png' } })
    if (path === 'pictures/sign.svg') return text(path, SIGN, 'image/svg+xml')
    if (path === 'docs/guide.md') return text(path, GUIDE, 'text/markdown')
    if (path === 'docs/plan.md') return text(path, '# Plan', 'text/markdown')
    return json({ detail: 'File not found.' }, 404)
  },
  writeFile: async path => json({ path, revision: 'r2' }),
  invalidate: async () => {},
}

function Screen() {
  const [file, setFile] = useState('docs/guide.md')
  return <ProjectFinder projectId="garden" projectName="Garden" fileSource={fileSource} file={file} openFiles={[file]} onOpenFile={setFile} />
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <div style={{ display: 'flex', width: '100%', height: '600px' }}><Screen /></div>
  </QueryClientProvider>,
)
