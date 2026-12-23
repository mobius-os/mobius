/* A project's icon: its app's own artwork, or its kind's drawing on a soft disc. */
import { appQueries } from '../../hooks/queries.js'
import { linkedProjectApp } from '../../lib/appSourceProject.js'
import { projectIdentityTone } from '../../lib/projectTypes.js'
import AppIcon from '../AppIcon.jsx'
import ProjectTypeIcon from './ProjectTypeIcon.jsx'
import './ProjectIdentityIcon.css'

// Below this a disc leaves no room for a readable drawing, so the drawing
// stands alone.
const SMALLEST_DISC = 24

export default function ProjectIdentityIcon({ project, size = 34, className = '', label = '' }) {
  const tone = projectIdentityTone(project)
  const app = linkedProjectApp(project, appQueries.list.useCached())
  const look = app?.icon_url ? 'app' : size < SMALLEST_DISC ? 'bare' : 'disc'
  return (
    <span
      className={`project-identity-icon project-identity-icon--${look} ${className}`.trim()}
      data-kind={tone.kind}
      data-tinted={tone.tinted || undefined}
      role={label ? 'img' : undefined}
      aria-label={label || undefined}
      aria-hidden={label ? undefined : 'true'}
      style={{
        '--project-icon-size': `${size}px`,
        '--project-icon-accent': tone.accent,
      }}
    >
      {look === 'app'
        ? <AppIcon item={app} label={app.name} className="project-identity-icon__app" />
        : <ProjectTypeIcon value={project} size={look === 'bare' ? size - 2 : Math.round(size / 2)} />}
    </span>
  )
}
