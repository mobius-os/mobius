/* A reply's one quiet line (AssistantReply's ReplyFoldContext), the same
   element live and finished, so an opened line stays open when the run ends.
   Running, only its label counts up:
   each second for the first minute, then each minute, paused while the tab is
   hidden. The label is plain text, never a live region, and the button's name
   leaves the time out, so a focused button is not read again each second. */
import { useContext, useEffect, useState } from 'react'
import ActivityLineHeader from './ActivityLineHeader.jsx'
import { replyFoldLabel, replyFoldTick } from './activityGrouping.js'
import { ReplyFoldLineContext } from './replyFoldContext.js'

function useClock(running, startedAt) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!running) return undefined
    let timer = null
    const tick = () => {
      clearTimeout(timer)
      if (document.hidden) return
      const time = Date.now()
      setNow(time)
      timer = setTimeout(tick, replyFoldTick(startedAt, time) + 20)
    }
    tick()
    document.addEventListener('visibilitychange', tick)
    return () => {
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', tick)
    }
  }, [running, startedAt])
  return now
}

export default function ReplyFoldLine() {
  const fold = useContext(ReplyFoldLineContext)
  const plan = fold.plan
  const running = plan.live && !plan.waiting && Number.isFinite(plan.startedAt)
  const now = useClock(running, plan.startedAt)
  const label = replyFoldLabel(plan, now)
  return (
    <div className="chat__tools chat__reply-fold">
      <div className={`chat__activity chat__activity--${running ? 'running' : 'done'}`}>
        <ActivityLineHeader
          text={label}
          ariaLabel={running ? replyFoldLabel({ ...plan, startedAt: undefined }) : label}
          displayState={running ? 'running' : 'done'}
          iconKind="work"
          interactive
          open={fold.open}
          onToggle={event => fold.toggle(event.currentTarget)}
        />
      </div>
    </div>
  )
}
