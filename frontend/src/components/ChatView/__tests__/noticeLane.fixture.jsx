// Quiet notices beside an activity row, in a plain chat, in the two kinds of
// embedded chat and in a read-only preview, which has no .chat around its rows,
// over the real components. Content is invented.
import { createRoot } from 'react-dom/client'
import ActivityStretch from '../ActivityStretch.jsx'
import CompactionCard from '../CompactionCard.jsx'
import ContinuationCard from '../ContinuationCard.jsx'
import WaitHistoryCard from '../WaitHistoryCard.jsx'
import '../../../index.css'
import '../ChatView.css'

// The theme's colours come from the server; without them borders and rings are invalid.
for (const name of ['--accent', '--border', '--border-light']) document.documentElement.style.setProperty(name, '#777')

const at = Date.UTC(2026, 0, 1, 11)
const activity = [{ idx: 0, item: { type: 'tool', tool: 'Read', status: 'done', tool_use_id: 'v', input: '/tmp/a.png' } }]
const rows = <>
  <div className="chat__tools"><ActivityStretch entries={activity} chatId="lane" surfaceKey="a" /></div>
  <ContinuationCard msg={{ continuation_reason: 'restart', ts: at, recovery_events: [
    { type: 'pause', ts: at - 60000, source: { type: 'error', pause: { kind: 'restart' } } },
    { type: 'resume', reason: 'restart', ts: at },
  ] }} />
  <WaitHistoryCard summary={{ id: 'w', status: 'met', description: 'The build finishes' }} />
  <div className="chat__tools"><CompactionCard msg={{ content: 'The notes are drafted.' }} /></div>
</>
const chat = <div className="chat" style={{ position: 'static', height: 'auto' }}>{rows}</div>

createRoot(document.getElementById('root')).render(<>
  <section data-place="chat">{chat}</section>
  <section data-place="embed" className="chat-embed">{chat}</section>
  <section data-place="project" className="chat-embed chat-embed--project">{chat}</section>
  <section data-place="preview">{rows}</section>
</>)
