// The foot above the composer (Goal, helpers, waits, queued messages) with the
// real components and CSS, for footPanels.test.js. `?waits=N`, `?helpers=N`
// and `?queue=` (a JSON list of messages) choose what it holds, `?objective=` a
// Goal without a plan, `?steps=1` a build step below it, and `?recovery=1` a wait that needs the owner. `?opening=1`
// waits for the test: `openChat.mount()`, `.show()` once the text is ready,
// `.nudge(on)` for the jump-to-latest arrow, `.queue(messages)` for messages queued later, `.edit(cid)` for the one in the
// chat box.
import { useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { flushSync } from 'react-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import '../../../index.css'
import '../ChatView.css'
import { Flag } from '@openai/apps-sdk-ui/components/Icon'
import GoalPlanDetails from '../GoalPlanDetails.jsx'
import HelperPanelHost from '../HelperPanelHost.jsx'
import ProgressRail from '../ProgressRail.jsx'
import QueuedMessages from '../QueuedMessages.jsx'
import WaitingChip from '../WaitingChip.jsx'
import { restingFootHeight } from '../footHeight.js'
import { progressRailViewModel } from '../goalProgress.js'
import useStillOpening from '../hooks/useStillOpening.js'

const params = new URLSearchParams(location.search)
const count = name => Number(params.get(name)) || 0
document.documentElement.dataset.theme = params.get('theme') || 'dark'
// The theme's colours come from the server; without them the dividers have no width.
for (const name of ['--text', '--border', '--border-light']) document.documentElement.style.setProperty(name, '#777')
const now = Date.now()
const helpers = Array.from({ length: count('helpers') }, (_, index) => ({
  delegation_id: `helper-${index + 1}`, task_key: `example-${index + 1}`, title: `Checking part ${index + 1}`,
  provider: 'claude', status: 'running',
}))
const waits = Array.from({ length: count('waits') }, (_, index) => ({
  id: `wait-${index + 1}`, kind: 'command', status: 'armed', can_withdraw: true,
  description: `Example check ${index + 1} finishes`, condition_owner: 'Example service',
  command: 'example-check --ready', interval_secs: 300, checks_count: 2,
  created_at: new Date(now - 600_000).toISOString(),
  next_check_at: new Date(now + 240_000).toISOString(),
  deadline_at: new Date(now + 7_200_000).toISOString(),
}))
const plan = { summary: { completed: 2, total: 5 }, tasks: [
  { id: 'a', title: 'Read the current screens', status: 'completed' },
  { id: 'b', title: 'Agree the new layout', status: 'completed' },
  { id: 'c', title: 'Build the change', status: 'running' },
  { id: 'd', title: 'Check it on a phone', status: 'pending' },
  { id: 'e', title: 'Publish it', status: 'pending' },
] }
const objective = params.get('objective')
const goal = progressRailViewModel({ id: 'release', objective: objective || 'Prepare the release', status: 'active', plan: objective ? undefined : plan }, [])
  .map(item => ({ ...item, icon: <Flag width={14} height={14} />, clearable: true,
    ...(objective ? {} : { details: <GoalPlanDetails plan={plan} /> }) }))
if (params.get('steps') === '1') goal.push({ key: 'step', label: 'Building the first screen' })
const recovery = params.get('recovery') === '1'
  && { resourcePause: { pause: { kind: 'model_capacity' } }, handoff: { kind: 'recovery' }, onRevealRecovery: () => {} }
const opening = params.get('opening') === '1'
const openChat = window.openChat = {}

function Foot() {
  const footRef = useRef(null)
  const chatRef = useRef(null)
  const composerRef = useRef(null)
  const [ready, setReady] = useState(!opening)
  const [queue, setQueue] = useState(() => JSON.parse(params.get('queue') || '[]'))
  openChat.show = () => flushSync(() => setReady(true))
  openChat.restingHeight = () => restingFootHeight(footRef.current)
  const [editing, setEditing] = useState(null)
  const [nudge, setNudge] = useState(false)
  openChat.nudge = on => flushSync(() => setNudge(on))
  openChat.edit = cid => flushSync(() => setEditing(cid))
  openChat.queue = messages => flushSync(() => setQueue(messages))
  useStillOpening(footRef, ready)
  return (
    <HelperPanelHost chatId="foot-fixture" hostRef={chatRef} composerRef={composerRef}>
    <div ref={chatRef} className="chat" style={{ position: 'fixed', inset: 0 }}>
      <div ref={footRef} className="chat__foot">
        <div className="chat__floating-actions">
          {nudge && <div className="chat__floating-transients"><div className="chat__offscreen-nudges">
            <button type="button" className="chat__jump-latest" />
            <button type="button" className="chat__question-nudge">Question waiting in chat — tap to view</button>
          </div></div>}
        </div>
        <div className="chat__foot-handoffs">
          {params.get('goal') !== '0' && <ProgressRail items={goal} resetKey="release" onClearItem={() => {}} />}
          <WaitingChip waits={waits} helpers={helpers} chatId="foot-fixture" onCancel={() => {}} {...recovery} />
        </div>
        <QueuedMessages items={queue} chatId="foot-fixture" turnActive steerActive inComposerCid={editing}
          onCancel={() => {}} onSteerOne={() => {}} onEditInComposer={() => {}} />
        <div data-composer className="chat__input-row" style={{ pointerEvents: 'auto', height: 48, borderRadius: 24, border: '1px solid var(--border)', maxWidth: 720, margin: 'auto' }}>
          {opening && <button className="composer-plus__icon-drop" />}
        </div>
      </div>
    </div>
    </HelperPanelHost>
  )
}

const root = createRoot(document.getElementById('root'))
openChat.mount = () => flushSync(() => root.render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <Foot />
  </QueryClientProvider>,
))
if (opening) document.body.dataset.fixture = 'waiting'
else openChat.mount()
