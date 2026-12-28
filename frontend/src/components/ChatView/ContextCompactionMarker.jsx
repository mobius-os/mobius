/* A quiet timeline marker for provider-native context compaction. */

import './ContextCompactionMarker.css'

export default function ContextCompactionMarker({ running = false, live = false }) {
  // Intentionally not MarkerCard: native provider compaction exposes no
  // readable briefing and asks for no interaction. A borderless rule keeps it
  // chronological and visible without borrowing the accent card reserved for
  // deliberate conversation summaries and provider handoffs.
  //
  // Compacting takes many seconds, and so can the step after it. While this is
  // the last thing a working turn has shown (`live`), its own label says what
  // is going on, with the sweep every running step has. It stays one line: a
  // second one would move an open owner request drawn above it.
  const label = !live ? 'Context compacted'
    : running ? 'Compacting context…' : 'Context compacted · Thinking…'
  return (
    <div
      className={`chat__context-compaction${live ? ' chat__activity--running' : ''}`}
      role={live ? 'status' : 'note'}
      aria-label={label}
    >
      <span className="chat__context-compaction-label">
        <span>{label}</span>
        {live && <span className="chat__activity-label-sweep" aria-hidden="true">{label}</span>}
      </span>
    </div>
  )
}
