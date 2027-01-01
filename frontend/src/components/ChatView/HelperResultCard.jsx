/* A helper's one activity row; opening its conversation never resumes its parent. */
import { useEffect, useLayoutEffect, useState } from 'react'
import { ChevronRight } from '@openai/apps-sdk-ui/components/Icon'
import './SubagentChips.css'
import { peerTime } from './peerTimeline.js'
import { helperPresentation, isWorkingHelper } from './workingHelper.js'
import { elapsedLabel } from './toolTasks.js'
import { toolCallLabel } from './toolActivityLabel.js'
import { helperTitle } from './helperTitle.js'
import { helperPreviewTarget, useHelperPanel } from './helperPanelContext.js'
import { modelDisplayName } from './chatUsageFormat.js'
import { modelQueries } from '../../hooks/queries.js'
import { catalogProviders } from '../../lib/modelCatalog.js'

const PROVIDER_NAMES = { claude: 'Claude', codex: 'Codex', mobius: 'Möbius' }

// Which model a helper runs on, by the name the model picker shows without its
// provider prefix ("Opus 4.8", "GPT-6-Sol"). A model the registry does not name
// keeps its provider and raw id ("Claude · claude-opus-9").
export function helperEngine(event, registry) {
  const provider = PROVIDER_NAMES[event.provider] || event.provider
  const label = modelDisplayName(event.model, registry, event.provider)
  if (!label || label === event.model.trim()) {
    return [provider, event.model].filter(Boolean).join(' · ')
  }
  return provider && label.startsWith(`${provider} `) ? label.slice(provider.length + 1) : label
}

// The helper's newest step in owner language ("Running npm test"), or null.
function helperStep(event) {
  const activity = event.activity
  if (!activity || typeof activity.tool !== 'string') return null
  return toolCallLabel({ tool: activity.tool, input: activity.summary || '', status: 'running' })
}

// One ticking clock while anything visible runs, from the helper's start time.
// The server records that time in UTC without a zone suffix; read it as UTC,
// never as the viewer's local time, or the clock is off by their UTC offset.
function useElapsed(startedAt, running) {
  const start = peerTime(startedAt)
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!running || !Number.isFinite(start)) return undefined
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [running, start])
  return Number.isFinite(start) ? elapsedLabel(now - start) : null
}


/* A helper's one row, from launch to result: its name, provider and model,
   then what it is doing now with a running clock, or how it ended and how long
   it took. A tap previews its conversation in the chat's one preview panel
   (HelperPanelHost). In the card above the composer (`foot`) the row is that
   preview's toggle: it grows up out of the card, and a second tap sinks it. */
export function HelperRowLine({ event, chatId, foot = false }) {
  const panel = useHelperPanel()
  const target = chatId && event.delegation_id ? helperPreviewTarget(event, chatId) : null
  const name = helperTitle(event)
  const working = isWorkingHelper({ ...event, type: 'helper_result' })
  const paused = event.status === 'paused'
  const live = useElapsed(event.started_at, working && !paused)
  const { dot, label } = helperPresentation(event.status)
  const outcome = working && !paused ? helperStep(event) || label : label
  const elapsed = working
    ? live
    : Number.isFinite(event.duration_ms) ? elapsedLabel(event.duration_ms) : null
  const registry = catalogProviders(modelQueries.registry.useQuery().data)
  const sub = [helperEngine(event, registry), outcome].filter(Boolean).join(' · ')
  const canOpen = !!(panel && target)
  const running = working && !paused
  const expanded = foot && canOpen && panel.isOpen(target)
  const holdRow = expanded ? panel.holdRow : null
  // Before paint, so the preview never flashes the Close button it needs only without its row.
  useLayoutEffect(() => holdRow?.(), [holdRow])
  const body = <>
    <span className={`chat__subagent-dot chat__subagent-dot--${dot}`} aria-hidden="true" />
    <span className="chat__subagent-body">
      <span className="chat__subagent-name">{name}</span>
      <span className="chat__subagent-sub">{sub}</span>
    </span>
    {elapsed && <span className="chat__subagent-elapsed">{elapsed}</span>}
    {canOpen && !foot && <ChevronRight className="chat__subagent-open" width={14} height={14} aria-hidden="true" />}
  </>
  const rowClass = `chat__subagent${running ? ' chat__subagent--running' : ''}`
  return <div className={`chat__subagents-list chat__helper-row${working ? ' chat__helper-working' : ''}`}>
    {canOpen
      ? <button
          type="button"
          className={`${rowClass} chat__subagent--openable`}
          aria-label={`${name}: ${sub}. ${expanded ? 'Close' : 'Open'} its conversation`}
          {...(foot
            // Like the list's own line, a tap leaves focus (and a phone's keyboard) alone.
            ? { 'aria-expanded': expanded, onPointerDown: press => press.preventDefault() }
            : { 'aria-haspopup': 'dialog' })}
          onClick={click => panel.open(target, click.currentTarget, { rise: foot })}
        >{body}</button>
      : <div className={rowClass}>{body}</div>}
  </div>
}

export default function HelperResultCard({ event, chatId }) {
  return <HelperRowLine event={event} chatId={chatId} />
}
