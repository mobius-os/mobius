// A link member's project Settings, for settingsLeaveQuestion.test.js: the
// real Settings window and the real question, opened and closed from a page.
// `window.answers` lists what each Leave question was answered.
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ProjectSettings from '../../Projects/ProjectSettings.jsx'
import { confirmDialog } from '../../../lib/confirmDialog.js'
import '../../../index.css'

window.answers = []
window.fetch = async () => new Response('{}', { headers: { 'content-type': 'application/json' } })
const leave = async () => window.answers.push(await confirmDialog({ title: 'Leave Trip plan?', confirmLabel: 'Leave project', tone: 'danger' }))

function Page() {
  const [open, setOpen] = useState(false)
  return <>
    <button type="button" onClick={() => setOpen(true)}>Open settings</button>
    {open && <ProjectSettings
      project={{ id: 'p1', name: 'Trip plan' }}
      membership={{ role: 'editor', members: [{ id: 'm1', display_name: 'Sam', role: 'editor' }] }}
      section="people" onSection={() => {}} onClose={() => setOpen(false)} onLeave={leave}
    />}
  </>
}

createRoot(document.getElementById('root')).render(<QueryClientProvider client={new QueryClient()}><Page /></QueryClientProvider>)
