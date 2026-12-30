/* The changed-files list of a publication the owner is asked to approve, whose code (the list and its patch viewer) downloads the first time one is shown. */
import { lazy, Suspense } from 'react'
import { LoadFailureBoundary } from '../ErrorBoundary/LazySurface.jsx'
import './PublishChanges.css'

const PublishChanges = lazy(() => import('./PublishChanges.jsx'))

export const earlierWords = count => `${count.toLocaleString()} more ${count === 1 ? 'file' : 'files'} only in earlier commits`

/** How much it changes: files, then lines added and removed, then any files only earlier commits touch. */
export function changesTotals({ files, added, removed, earlier }) {
  if (![files, added, removed].every(Number.isFinite)) return null
  return (
    <p className="publish-changes__totals">
      <span>{files.toLocaleString()} {files === 1 ? 'file' : 'files'} changed</span>{' '}
      <span className="publish-changes__added">+{added.toLocaleString()}</span>{' '}
      <span className="publish-changes__removed">−{removed.toLocaleString()}</span>
      {earlier > 0 && <span>{` · ${earlierWords(earlier)}`}</span>}
    </p>
  )
}

/**
 * Until the code arrives the counts stand alone with a line that says so, and
 * the host offers no approval: it waits for `onStatus('ready')`. A failed
 * download leaves a notice offering Reload, and the approval stays closed.
 */
export default function LazyPublishChanges(props) {
  const totals = props.changes && changesTotals(props.changes)
  return (
    <LoadFailureBoundary label="publish-changes" notice={(
      <div className="publish-changes">
        {totals}
        <p className="publish-changes__note publish-changes__note--error" role="alert">
          Couldn’t show the changed files, so this can’t be approved here.
          <button type="button" className="publish-changes__link" onClick={() => window.location.reload()}>Reload</button>
        </p>
      </div>
    )}>
      <Suspense fallback={(
        <div className="publish-changes">
          {totals}
          <p className="publish-changes__note" role="status" aria-busy="true">Loading the changed files…</p>
        </div>
      )}>
        <PublishChanges {...props} />
      </Suspense>
    </LoadFailureBoundary>
  )
}
