// The foot's handoff stack alone, with the real WaitingChip and the real CSS,
// for handoffStickyScroll.test.js. `?waits=N` sets how many waits it holds
// (four fold into the Handoffs summary, three or fewer stay ungrouped) and
// `?theme=` the theme.
import { createRoot } from 'react-dom/client'
import '../../../index.css'
import '../ChatView.css'
import WaitingChip from '../WaitingChip.jsx'

const params = new URLSearchParams(location.search)
const count = Number(params.get('waits')) || 1
document.documentElement.dataset.theme = params.get('theme') || 'dark'
const now = Date.now()
const waits = Array.from({ length: count }, (_, index) => ({
  id: `wait-${index + 1}`,
  kind: 'command',
  status: 'armed',
  can_withdraw: true,
  description: `Example check ${index + 1} finishes`,
  condition_owner: 'Example service',
  command: 'example-check --ready',
  interval_secs: 300,
  checks_count: 2,
  created_at: new Date(now - 10 * 60 * 1000).toISOString(),
  last_checked_at: new Date(now - 60 * 1000).toISOString(),
  next_check_at: new Date(now + 4 * 60 * 1000).toISOString(),
  deadline_at: new Date(now + 2 * 60 * 60 * 1000).toISOString(),
}))

createRoot(document.getElementById('root')).render(
  <div className="chat" style={{ position: 'fixed', left: 0, right: 0, bottom: 0, padding: 12 }}>
    <div className="chat__foot">
      <WaitingChip waits={waits} chatId="sticky-fixture" onCancel={() => {}} />
    </div>
  </div>,
)
