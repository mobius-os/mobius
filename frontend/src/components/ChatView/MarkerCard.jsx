import LifecycleIcon from './LifecycleIcon.jsx'
import { useRef, useState } from 'react'
import { ChevronRight } from '@openai/apps-sdk-ui/components/Icon'
import { preserveTogglePosition } from './preserveTogglePosition.js'

// Shared shell for "marker" messages — system/product moments that are neither
// agent prose nor a tool call. Compaction summaries and automatic continuation
// actions share this family (one quiet line and disclosure motion, like a
// finished wait) instead of inventing separate chrome or masquerading as chat
// bubbles. `title` is what happened, `subtitle` its subject, `meta` when.
//
// LifecycleIcon shares icon geometry with Goal, Waiting and recovery notices;
// this shell owns the optional disclosure without changing event semantics.
//
// `children` is the optional collapsible body. With children the header is a
// real toggle button; with none the line is a static label (no
// chevron, non-interactive header). `defaultOpen` shows the body first, for a
// marker whose body is the point (an added side question's answer).
export default function MarkerCard({ icon, title, subtitle, meta, children, defaultOpen = false }) {
  const [open, setOpen] = useState(defaultOpen)
  const headerRef = useRef(null)
  const collapsible = !!children
  const cls = 'chat__marker' + (open ? ' chat__marker--open' : '')

  const label = (
    <>
      <LifecycleIcon>{icon}</LifecycleIcon>
      <span className="chat__marker-label">
        <span className="chat__marker-title">{title}</span>
        {subtitle && <>{' '}<span className="chat__marker-sub">{subtitle}</span></>}
        {meta && <>{' '}<span className="chat__marker-meta">{meta}</span></>}
      </span>
      {collapsible && (
        <ChevronRight className="chat__panel-chevron" width={14} height={14} aria-hidden="true" />
      )}
    </>
  )

  return (
    <div className={cls}>
      {collapsible ? (
        <button
          ref={headerRef}
          type="button"
          className="chat__marker-header"
          // Toggling the compaction body changes height above the scroll anchor;
          // preserve the reader's position first, like every other disclosure.
          onClick={() => {
            preserveTogglePosition(headerRef.current)
            setOpen(o => !o)
          }}
          aria-expanded={open}
          // After a mouse or touch press the focus ring stays off (the browser
          // would light it on the next Shift); Tab, or leaving the button,
          // returns to keyboard behaviour.
          onPointerDown={e => { e.currentTarget.dataset.pointer = '' }}
          onKeyDown={e => { if (e.key === 'Tab') delete e.currentTarget.dataset.pointer }}
          onBlur={e => { delete e.currentTarget.dataset.pointer }}
        >
          {label}
        </button>
      ) : (
        <div className="chat__marker-header chat__marker-header--static">
          {label}
        </div>
      )}
      {collapsible && open && (
        <div className="chat__marker-body" data-chat-scroll-region>{children}</div>
      )}
    </div>
  )
}
