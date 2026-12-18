/** Shows, read-only, how the running code differs from the official version it is based on: the files and one bounded diff. */
import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQueryClient } from '@tanstack/react-query'
import { X } from '@openai/apps-sdk-ui/components/Icon'
import { api } from '../../api/client.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { platformVersionQueries } from '../../hooks/queries.js'
import { comparedWith, leftOutNote, localChangesKey, readLocalChanges } from '../../lib/platformVersion.js'
import UnifiedDiff from '../DiffView/UnifiedDiff.jsx'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import './UpdateReviewModal.css'

export function LocalChangesBody({ view, shown, error, onRetry }) {
  const leftOut = leftOutNote(shown?.left_out)
  return <>
    <p className="urm__notice">{comparedWith(view)}</p>
    {error ? <div className="urm__notice release-channel__retry" role="alert">
      <p>{error}</p>
      {onRetry && <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={onRetry}>Try again</button>}
    </div>
      : !shown ? <p className="urm__notice" role="status">Loading the changes…</p>
        : <>
          {leftOut && <p className="urm__notice">{leftOut}</p>}
          {shown.files_truncated && <p>Showing the first {shown.files.length} files.</p>}
          <UnifiedDiff diff={shown.diff} summaryOverrides={shown.files} diffTruncated={shown.diff_truncated} />
        </>}
  </>
}

// Each answer is kept with the summary it was read for, and only the answer
// for the summary on screen is shown: when the summary is read again (after
// the server said the code changed, by a retry, or by any other refresh), the
// view loads the new one rather than keeping an old patch or error.
export default function LocalChangesModal({ view, onClose, restoreFocusRef }) {
  const queryClient = useQueryClient()
  const { local } = view
  const key = localChangesKey(local)
  const [answer, setAnswer] = useState(null)
  const [retries, setRetries] = useState(0)
  // A retry reads the summary before the diff. The server saying the code
  // changed reads it again by itself once; if the next summary is refused
  // too, the owner retries rather than the view looping.
  const retrying = useRef(false)
  const refreshOnChange = useRef(true)
  const current = answer?.key === key ? answer : null
  const dialogRef = useRef(null)
  const closeRef = useRef(null)
  const titleId = useId()
  const overlay = useOverlayHost()
  useDialogFocus({ containerRef: dialogRef, initialFocusRef: closeRef, restoreFocusRef, onClose, ...overlay.focus })

  useEffect(() => {
    let live = true
    const refreshFirst = retrying.current
    retrying.current = false
    if (refreshFirst) refreshOnChange.current = true
    readLocalChanges(local, {
      fetchDiff: api.platform.versionDiff,
      readSummary: () => {
        // Reading it by itself after a change spends the one automatic read.
        if (!refreshFirst) refreshOnChange.current = false
        return platformVersionQueries.current.read(queryClient)
      },
      refreshFirst,
      refreshOnChange: refreshOnChange.current,
    }).then(next => {
      if (next.shown) refreshOnChange.current = true
      if (live && !next.moved) setAnswer(next)
    })
    return () => { live = false }
    // `key` names everything read from `local`; a refetch that returns the
    // same summary is not a new one.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, retries, queryClient])

  function retry() {
    retrying.current = true
    setAnswer(null)
    setRetries(count => count + 1)
  }

  if (!overlay.host) return null
  return createPortal(
    <div className={`urm__overlay ${overlay.layerClass}`} role="presentation" onClick={onClose}>
      <div ref={dialogRef} className="urm release-channel__changes" role="dialog" aria-modal="false"
        aria-labelledby={titleId} tabIndex={-1} onClick={event => event.stopPropagation()}>
        <div className="urm__head">
          <h2 id={titleId} className="urm__title">Local changes</h2>
          <button ref={closeRef} type="button" className="urm__close" onClick={onClose} aria-label="Close">
            <X width={20} height={20} />
          </button>
        </div>
        <div className="urm__body"><LocalChangesBody view={view} shown={current?.shown} error={current?.error}
          onRetry={current?.retry ? retry : null} /></div>
      </div>
    </div>,
    overlay.host,
  )
}
