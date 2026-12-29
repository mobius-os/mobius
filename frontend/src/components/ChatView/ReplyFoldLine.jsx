/* A finished reply's one block (activityGrouping.foldFinishedReply): a quiet
   line saying how long the agent worked, and under it, once opened, all the
   work in the order it happened. Someone the chat is shared with isn't sent the
   steps: the line opens on the notes between them, if there are any. */
import { useId } from 'react'
import ActivityLineHeader from './ActivityLineHeader.jsx'
import { replyFoldLabel } from './activityGrouping.js'
import { preserveTogglePosition } from './preserveTogglePosition.js'

export default function ReplyFoldLine({ plan, open, onToggle, children }) {
  const bodyId = useId()
  const label = replyFoldLabel(plan)
  return (
    <>
      <div className="chat__tools chat__reply-fold">
        <div className="chat__activity chat__activity--done">
          <ActivityLineHeader
            text={label}
            ariaLabel={label}
            displayState="done"
            iconKind="work"
            interactive={plan.opens}
            open={open}
            controlsId={bodyId}
            onToggle={event => {
              // The line stays under the reader's finger; its body's `hidden`
              // marks the commit.
              preserveTogglePosition(event.currentTarget, document.getElementById(bodyId))
              onToggle()
            }}
          />
        </div>
      </div>
      {plan.opens && <ul id={bodyId} className="chat__reply-fold-body" hidden={!open}>{open && children}</ul>}
    </>
  )
}
