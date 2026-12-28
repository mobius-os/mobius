import { forwardRef } from 'react'
import {
  Agent,
  Bell,
  Brain,
  Calendar,
  CheckCircle,
  CircleQuestion,
  Clock,
  ConnectApps,
  Dot,
  EditPencil,
  FileDocument,
  Folder,
  Globe,
  ImageSquare,
  Mail,
  Reload,
  Search,
  Sparkle,
  Tasks,
  Terminal,
} from '@openai/apps-sdk-ui/components/Icon'

// A finished reply's one line: three lines of work, the last one shorter.
function WorkLines(props) {
  return (
    <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" {...props}>
      <path d="M3 4.5h10M3 8h10M3 11.5h6" />
    </svg>
  )
}

// Every activity line uses the same fixed-width glyph lane. Tool kinds select
// their matching glyph; reasoning has its own mark so a thinking-only stretch
// remains visibly part of the activity system instead of becoming bare text.
const ACTIVITY_ICONS = {
  reasoning: Sparkle,
  terminal: Terminal,
  files: FileDocument,
  search: Search,
  edit: EditPencil,
  web: Globe,
  plan: Tasks,
  image: ImageSquare,
  skill: Sparkle,
  sparkle: Sparkle,
  agents: Agent,
  ask: CircleQuestion,
  approved: CheckCircle,
  restart: Reload,
  notify: Bell,
  wait: Clock,
  memory: Brain,
  mail: Mail,
  calendar: Calendar,
  drive: Folder,
  connector: ConnectApps,
  work: WorkLines,
}

export function ActivityTypeIcon({ kind }) {
  const Icon = ACTIVITY_ICONS[kind] || Dot
  return <Icon width={13} height={13} />
}

const ActivityLineHeader = forwardRef(function ActivityLineHeader({
  text,
  displayState,
  iconKind,
  interactive = false,
  open = false,
  ariaLabel,
  controlsId,
  onToggle,
  onPrepare,
  preparing = false,
  count = null,
  reserveInteractiveGeometry = false,
}, ref) {
  const Header = interactive ? 'button' : 'div'
  const visibleText = preparing ? `${text}…` : text

  return (
    <Header
      ref={ref}
      type={interactive ? 'button' : undefined}
      className={
        `chat__activity-header${interactive ? '' : ' chat__activity-header--static'}`
        + (reserveInteractiveGeometry
            ? ' chat__activity-header--reserve-interactive'
            : '')
      }
      onClick={interactive ? onToggle : undefined}
      onPointerDown={interactive ? onPrepare : undefined}
      onKeyDown={interactive && onPrepare
        ? (event) => {
            if (event.key === 'Enter' || event.key === ' ') onPrepare()
          }
        : undefined}
      aria-expanded={interactive ? open : undefined}
      aria-busy={interactive && preparing ? true : undefined}
      aria-controls={interactive ? controlsId : undefined}
      aria-label={ariaLabel}
      role={interactive ? undefined : 'status'}
    >
      <span
        className="chat__activity-icon"
        data-activity-kind={iconKind}
        aria-hidden="true"
      >
        <ActivityTypeIcon kind={iconKind} />
      </span>
      <span className="chat__activity-label">
        <span className="chat__activity-label-text">{visibleText}</span>
        {displayState === 'running' && (
          <span className="chat__activity-label-sweep" aria-hidden="true">{visibleText}</span>
        )}
      </span>
      {count && (
        // A delegating turn's helper rollup ("2 running · 1 done") — the header
        // owns it so it reads at a glance without expanding the line.
        <span className="chat__activity-count">{count}</span>
      )}
    </Header>
  )
})

export default ActivityLineHeader
