/* The project sidebar's results as ordinary rows under Files: each with its
   icon, name and when it was built; past three, a small Results label with
   See all. */
// A per-file icon, loaded with the project screen rather than at first paint.
import Box from 'lucide-react/dist/esm/icons/box.mjs'
import ArtifactIdentityIcon from './ArtifactIdentityIcon.jsx'
import AppIcon from '../AppIcon.jsx'
import { artifactRowStatus } from '../../lib/projectArtifacts.js'

// Rows shown before the list folds into "See all" (the Results page).
export const ARTIFACT_ROWS = 3

function ArtifactRow({ artifact, active, onOpen }) {
  const status = artifactRowStatus(artifact)
  const name = artifact.name || 'Result'
  return (
    <button
      type="button"
      className={`drawer__item project-nav__row project-nav__artifact${active ? ' drawer__item--active' : ''}`}
      aria-current={active ? 'page' : undefined}
      aria-label={status ? `${name}, ${status.text}` : name}
      onClick={() => onOpen(String(artifact.id))}
    >
      <span className="drawer__item-icon" aria-hidden="true">
        {artifact.app
          ? <AppIcon item={artifact.app} label={name} className="project-nav__artifact-icon" />
          : <ArtifactIdentityIcon artifact={artifact} size={18} />}
      </span>
      <span className="drawer__item-text">{name}</span>
      {status && (
        <span className={`drawer__item-count project-nav__artifact-status${status.tone ? ` project-nav__artifact-status--${status.tone}` : ''}`}>
          {status.tone === 'building' && <span className="project-nav__artifact-spinner" aria-hidden="true" />}
          {status.text}
        </span>
      )}
    </button>
  )
}

// `activeId` is the result whose tab is in front; `pageOpen` the Results page.
export default function ProjectArtifactRows({ artifacts, activeId = '', onOpen, pageOpen, onOpenAll }) {
  // Nothing built yet: one row into the Results page, where builds start.
  if (artifacts.length === 0) {
    return (
      <div className="project-nav__artifacts">
        <button type="button" className={`drawer__item project-nav__row project-nav__row--muted${pageOpen ? ' drawer__item--active' : ''}`} aria-current={pageOpen ? 'page' : undefined} onClick={onOpenAll}>
          <span className="drawer__item-icon" aria-hidden="true"><Box width="1em" height="1em" className="navigation-action-icon" /></span>
          <span className="drawer__item-text">Results</span>
        </button>
      </div>
    )
  }
  const folded = artifacts.length > ARTIFACT_ROWS
  return (
    <section className={`project-nav__artifacts${folded ? ' project-nav__artifacts--labelled' : ''}`} aria-label="Results">
      {folded && (
        <div className="project-nav__artifacts-head">
          <span>Results <span className="project-nav__artifacts-count">{artifacts.length}</span></span>
          <button type="button" className="project-nav__artifacts-all" aria-current={pageOpen ? 'page' : undefined} onClick={onOpenAll}>See all</button>
        </div>
      )}
      {artifacts.slice(0, ARTIFACT_ROWS).map(artifact => (
        <ArtifactRow key={artifact.id} artifact={artifact} active={String(artifact.id) === activeId} onOpen={onOpen} />
      ))}
    </section>
  )
}
