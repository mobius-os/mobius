/** Shows, read-only, how the running code differs from the official version it is based on: the files and one bounded diff. */
import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQueryClient } from '@tanstack/react-query'
import { X } from '@openai/apps-sdk-ui/components/Icon'
import { api } from '../../api/client.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { platformVersionQueries } from '../../hooks/queries.js'
import { comparedWith, localChangesKey, readLocalChanges } from '../../lib/platformVersion.js'
import UnifiedDiff from '../DiffView/UnifiedDiff.jsx'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import './UpdateReviewModal.css'

export function LocalChangesBody({ view, shown, error }) {
  return <>
    <p className="urm__notice">{comparedWith(view)}</p>
    {error ? <p className="urm__notice" role="alert">{error}</p>
      : !shown ? <p className="urm__notice" role="status">Loading the changes…</p>
        : <>
          {shown.files_truncated && <p>Showing the first {shown.files.length} files.</p>}
          <UnifiedDiff diff={shown.diff} summaryOverrides={shown.files} diffTruncated={shown.diff_truncated} />
        </>}
  </>
}

// Each answer is kept with the summary it was read for, and only the answer
// for the summary on screen is shown: when the summary is read again (after
// the server said the code changed, or by any other refresh), the view loads
// the new one rather than keeping an old patch or error.
export default function LocalChangesModal({ view, onClose, restoreFocusRef }) {
  const queryClient = useQueryClient()
  const { local } = view
  const key = localChangesKey(local)
  const [answer, setAnswer] = useState(null)
  const current = answer?.key === key ? answer : null
  const dialogRef = useRef(null)
  const closeRef = useRef(null)
  const titleId = useId()
  const overlay = useOverlayHost()
  useDialogFocus({ containerRef: dialogRef, initialFocusRef: closeRef, restoreFocusRef, onClose, ...overlay.focus })

  useEffect(() => {
    let live = true
    readLocalChanges(local, {
      fetchDiff: api.platform.versionDiff,
      onVersionChanged: () => queryClient.invalidateQueries({ queryKey: platformVersionQueries.current.key }),
    }).then(next => { if (live) setAnswer(next) })
    return () => { live = false }
    // `key` names everything read from `local`; a refetch that returns the
    // same summary is not a new one.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, queryClient])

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
        <div className="urm__body"><LocalChangesBody view={view} shown={current?.shown} error={current?.error} /></div>
      </div>
    </div>,
    overlay.host,
  )
}
