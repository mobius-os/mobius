// The project finder over a faked server search, for projectQuickOpenRow.test.js.
// Each page waits for `window.answer(page)`; a string refuses it. `?names=`
// lists that many files whose names hold “needle”.
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ProjectQuickOpen } from '../../components/Projects/ProjectSearch.jsx'
import '../../index.css'

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
window.asked = 0
const entries = Array.from({ length: Number(new URLSearchParams(location.search).get('names')) }, (_, at) => ({ name: `needle-${at}.md`, path: `needle-${at}.md`, type: 'file' }))
const source = {
  filesKey: path => ['files', path],
  files: async () => json({ entries, truncated: false, searchable: true }),
  search: () => new Promise(done => {
    window.asked += 1
    window.answer = page => { window.answer = null; done(typeof page === 'string' ? json({ detail: page }, 502) : json(page)) }
  }),
}

function Page() {
  const [opened, setOpened] = useState('')
  return opened ? <p>Opened {opened}</p> : <ProjectQuickOpen source={source} onOpen={(path, _tab, line) => setOpened(`${path}:${line}`)} onClose={() => {}} />
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><Page /></QueryClientProvider>,
)
