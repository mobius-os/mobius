// A project's Memory page with linked notes, for projectNotesMounted.test.js.
// `?compact=1` lays it out as on a phone, `?notes=0` has only the overview,
// `?light=1` uses the light theme, `?shared=1` shares the project and `?member=viewer` is a read-only member.
// `?waiting=1` has two facts waiting to be filed, `?left=1` two left out,
// and with `?failed=1` the last filing failed.
// `window.saved` holds what the page wrote; `window.discussed` the note a chat
// was asked for.
import { createRoot } from 'react-dom/client'
import { useRef, useState } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectSettings from '../../components/Projects/ProjectSettings.jsx'
import { PaneHostProvider } from '../../components/ui/PaneHost.jsx'
import '../../index.css'

const query = new URLSearchParams(window.location.search)
if (query.get('light')) document.documentElement.dataset.theme = 'light'
const FOLDER = '.mobius/memory'
const TOPICS = {
  soil: ['Soil and compost', 'What the beds need before planting.', [
    ['clay-beds', 'The back beds are heavy clay', 'Two seasons of compost made them workable.', 'Dig in compost every autumn. It is why [[raised-beds]] were not needed there.'],
    ['compost-mix', 'Two parts brown to one part green', 'The ratio that stopped the heap from smelling.', 'See [[clay-beds]] for where it goes.'],
    ['raised-beds', 'Raised beds only along the wall', 'They dry out faster than the ground.', 'Water them first: [[watering-days]].'],
  ]],
  water: ['Watering', 'When, how much, and what broke.', [
    ['watering-days', 'Water twice a week, deeply', 'Daily sprinkling kept the roots shallow.', '# Water twice a week, deeply\n\nTuesday and Friday, before nine. **Not** on the [[tomatoes|tomato bed]] after rain. An image: ![x](https://example.com/x.png)'],
    ['timer-fault', 'The timer skips a day after a power cut', 'Check it after every storm.', 'It resets to Monday. [Manual](https://example.com/manual).'],
  ]],
  crops: ['Crops', 'What grew, and what did not.', [
    ['tomatoes', 'Tomatoes go against the south wall', 'They ripened three weeks earlier there.', 'They follow the beans: [[bean-rotation]].'],
    ['bean-rotation', 'Beans before tomatoes, never after', 'Yields halved the other way round.', 'Measured over two summers.\n\n| Year | Bed | Beans before | Yield in kilos | Weather | Verdict |\n|---|---|---|---|---|---|\n| 2025 | south wall | yes | 14 | dry | keep |'],
    ['no-kale', 'We stopped growing kale', 'Cabbage whites ate it three years in a row.', 'Netting helped but was not worth it.'],
  ]],
}
const files = { [`.mobius/memory.md`]: { content: 'A small garden, run by two people. Start with [[clay-beds]].', revision: 'm1' } }
const nodes = [{ id: '.overview', title: 'Overview', type: 'overview', path: '.mobius/memory.md', description: 'What matters most in this project.', topics: [], updated: '' }]
const edges = []
if (query.get('notes') !== '0') {
  for (const [id, [title, description, notes]] of Object.entries(TOPICS)) {
    nodes.push({ id, title, description, type: 'topic', path: `${FOLDER}/${id}.md`, topics: [], updated: '2026-06-01' })
    files[`${FOLDER}/${id}.md`] = { content: `---\ntype: topic\ntitle: ${title}\n---\n`, revision: id }
    edges.push({ source: '.overview', target: id, kind: 'topic' })
    notes.forEach(([note, name, about, body], index) => {
      nodes.push({ id: note, title: name, description: about, type: 'note', path: `${FOLDER}/${note}.md`, topics: [id], updated: `2026-06-${10 + index}` })
      files[`${FOLDER}/${note}.md`] = { content: `---\ntitle: ${name}\ndescription: ${about}\ntopics: [${id}]\n---\n\n${body}\n`, revision: note }
      edges.push({ source: id, target: note, kind: 'topic' })
    })
  }
  edges.push({ source: '.overview', target: 'clay-beds', kind: 'link' }, { source: 'raised-beds', target: 'watering-days', kind: 'link' }, { source: 'watering-days', target: 'tomatoes', kind: 'link' }, { source: 'tomatoes', target: 'bean-rotation', kind: 'link' }, { source: 'compost-mix', target: 'clay-beds', kind: 'link' }, { source: 'clay-beds', target: 'raised-beds', kind: 'link' })
}
// Facts agents saved that are not notes yet.
let waiting = query.get('waiting') ? [
  { id: 1, text: 'Garlic goes in by mid-October, because the later rows rotted.' },
  { id: 2, text: 'The shed key hangs inside the pump house.' },
] : []
const leftOut = query.get('left') ? [
  { id: 1, text: 'The beds by the gate are weeded.', why: 'A progress report that no later work needs.' },
  { id: 2, text: 'The hose was moved.', why: '' },
] : []
const member = query.get('member')
const KNOWLEDGE = {
  paths: { instructions: 'AGENTS.md', memory: '.mobius/memory.md', notes: FOLDER, skills: '.mobius/skills' },
  instructions: { path: 'AGENTS.md' }, skills: [], review_pending: false,
  // The owner's own view carries the General memory switch.
  ...(!member && { general_memory: { enabled: true, locked: Boolean(query.get('shared')) } }),
}
window.saved = {}
window.fetch = async (url, { method = 'GET', body } = {}) => {
  const target = new URL(String(url), window.location.href)
  if (target.pathname.endsWith('/knowledge/notes')) return Response.json({ nodes, edges, truncated: false, waiting, left_out: leftOut, filing: false, filing_failed: Boolean(query.get('failed')) })
  if (target.pathname.endsWith('/knowledge/notes/file-facts')) {
    if (window.refuse) return Response.json({ detail: 'Not now.' }, { status: 503 })
    waiting = []
    return Response.json({ filing: true }, { status: 202 })
  }
  if (target.pathname.includes('/knowledge/notes/waiting/')) {
    if (window.refuse) return Response.json({ detail: 'Not now.' }, { status: 409 })
    waiting = waiting.filter(fact => !target.pathname.endsWith(`/${fact.id}`))
    return new Response(null, { status: 204 })
  }
  if (target.pathname.endsWith('/knowledge')) return Response.json(KNOWLEDGE)
  if (!target.pathname.endsWith('/file')) return Response.json({})
  const path = target.searchParams.get('path')
  if (method === 'GET') return files[path] ? Response.json(files[path]) : Response.json({ detail: 'Not found' }, { status: 404 })
  files[path] = { content: JSON.parse(body).content, revision: `${files[path]?.revision}+` }
  window.saved[path] = files[path].content
  return Response.json({ ok: true, revision: files[path].revision })
}

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
function Page() {
  const paneRef = useRef(null)
  const [section, setSection] = useState('memory')
  return (
    <div ref={paneRef} className={query.get('compact') ? 'project-workspace--compact' : ''} style={{ position: 'relative', height: '100dvh', display: 'grid', overflow: 'hidden' }}>
      <PaneHostProvider hostRef={paneRef}>
        <ProjectSettings
          project={{ id: 'p1', name: 'Garden', shared: Boolean(query.get('shared')) }}
          section={section}
          onSection={setSection}
          membership={member ? { role: member, members: [] } : null}
          onDiscussNote={member === 'viewer' ? null : note => { window.discussed = note.path }}
        />
      </PaneHostProvider>
    </div>
  )
}
createRoot(document.getElementById('root')).render(<QueryClientProvider client={client}><Page /></QueryClientProvider>)
