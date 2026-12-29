// The replaced-edit note over an in-page fake backend, for
// projectReplacedNoteMounted.test.js. `window.answers` lists what was pressed.
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectClashes from '../../components/Projects/ProjectClashes.jsx'
import '../../index.css'

const at = seconds => new Date(Date.UTC(2026, 11, 24, 10, 0, seconds)).toISOString()
const LONG = `${'Write everything in Bosnian, also the names of files and folders. '.repeat(12)}The end.`
let notes = [
  { id: 'n1', path: 'AGENTS.md', kept_by: 'Sam', replaced_at: at(0), kept_at: at(180), text: { places: [{ mine: LONG, theirs: 'Write everything in English.' }, { mine: 'Prices in KM.', theirs: 'Prices in euros.' }], cut: false } },
  { id: 'short', path: '.mobius/memory.md', kept_by: 'Sam', replaced_at: at(0), kept_at: at(180), text: { places: [{ mine: 'One line.', theirs: 'Another line.' }], cut: false } },
  { id: 'n2', path: 'pictures/a-very-long-folder-name-without-any-break/another-long-one/logo.png', kept_by: 'Sam', replaced_at: at(0), kept_at: at(180), text: null },
]
window.answers = []
window.fetch = async (url, { method = 'GET', body } = {}) => {
  if (method === 'POST') {
    const id = String(url).split('/').pop()
    if (window.gone) { notes = notes.filter(note => note.id !== id); return Response.json({ detail: 'That edit is no longer kept.' }, { status: 409 }) }
    window.answers.push([id, JSON.parse(body).action])
    notes = notes.filter(note => note.id !== id)
    return Response.json({ ok: true })
  }
  if (String(url).includes('/clashes')) return Response.json({ notes })
  return Response.json({ paths: { instructions: 'AGENTS.md', memory: '.mobius/memory.md' }, skills: [] })
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient()}><ProjectClashes projectId="p1" /></QueryClientProvider>,
)
