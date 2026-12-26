// A project's Instructions page with a long file, for
// projectSettingsNotesMounted.test.js. `?compact=1` lays it out as on a phone.
// `window.answer` is how saves are answered: 'save', 'error' or 'drop';
// `window.slow` is how many milliseconds each takes;
// `window.theirs` is what someone else saves first; `window.removeFile()` deletes the file behind the page.
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectSettings from '../../components/Projects/ProjectSettings.jsx'
import '../../index.css'

const query = new URLSearchParams(window.location.search)
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
const KNOWLEDGE = { paths: { instructions: 'AGENTS.md', memory: '.mobius/memory.md', skills: '.mobius/skills' }, instructions: { path: 'AGENTS.md' }, skills: [], review_pending: false }
const LONG = Array.from({ length: 120 }, (_, i) => `Rule ${i + 1}: keep it short.`).join('\n')
let file = { content: LONG, revision: 'r1' }

window.answer = 'save'
window.removeFile = () => { file = null; return client.invalidateQueries({ queryKey: ['projects', 'knowledge-file'] }) }
window.fetch = async (url, { method = 'GET', body } = {}) => {
  if (window.slow) await new Promise(done => setTimeout(done, window.slow))
  if (String(url).includes('/knowledge')) return Response.json(KNOWLEDGE)
  if (String(url).includes('/changes')) return Response.json({ cursor: 0, changes: [], truncated: false })
  if (!String(url).includes('/file?')) return Response.json({})
  if (method === 'GET') return file ? Response.json(file) : Response.json({ detail: 'Not found' }, { status: 404 })
  if (window.answer === 'drop') throw new TypeError('Failed to fetch')
  if (window.answer === 'error') return Response.json({ detail: 'The disk is full.' }, { status: 507 })
  if (window.theirs) { file = { content: window.theirs(LONG), revision: 'r2' }; window.theirs = null }
  const { content, expected_revision: expected } = JSON.parse(body)
  if (expected !== (file?.revision ?? null)) return Response.json({ detail: { code: 'file_revision_conflict' } }, { status: 409 })
  file = { content, revision: `${file?.revision ?? 'r'}+` }
  return Response.json({ ok: true, revision: file.revision })
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={client}>
    <div className={query.get('compact') ? 'project-workspace--compact' : ''} style={{ height: '100dvh', display: 'grid' }}>
      <ProjectSettings project={{ id: 'p1', name: 'Trip plan' }} section="instructions" onSection={() => {}} />
    </div>
  </QueryClientProvider>,
)
