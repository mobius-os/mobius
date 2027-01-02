/* The set card (PullSetCard.jsx), whose code downloads the first time a chat shows one. */
import { lazy, Suspense } from 'react'
import { LoadFailureBoundary } from '../ErrorBoundary/LazySurface.jsx'
import { APPROVAL_LABEL } from './optionRow.jsx'

const PullSetEntry = lazy(() => import('./PullSetCard.jsx').then(module => ({ default: module.PullSetEntry })))
const PullSetRecord = lazy(() => import('./PullSetCard.jsx').then(module => ({ default: module.PullSetRecord })))

/** The open card, or with `record` the answered one. Until its code arrives,
 * or when that fails, what it asks is there with nothing to press, never the
 * ordinary approval: that one would approve without showing what (as
 * LazyKeyQuestionCard.jsx does for a key). */
export default function LazyPullSetCard({ record = false, ...props }) {
  const Card = record ? PullSetRecord : PullSetEntry
  return (
    <LoadFailureBoundary label="pull-set-card" notice={
      <CardPlace {...props} role="alert">
        Couldn’t show these pull requests.{' '}
        <button type="button" className="lazy-panel-status__action" onClick={() => window.location.reload()}>Reload</button>
      </CardPlace>
    }>
      <Suspense fallback={<CardPlace {...props} role="status">Loading the pull requests…</CardPlace>}>
        <Card {...props} />
      </Suspense>
    </LoadFailureBoundary>
  )
}

function CardPlace({ entry, textId, role, children }) {
  return (
    <>
      <div className="qcard__header">{APPROVAL_LABEL}</div>
      <div className="qcard__text" id={textId}>{entry.request.prompt}</div>
      <div className="owner-requests__context" role={role} aria-busy={role === 'status' || undefined}>{children}</div>
    </>
  )
}
