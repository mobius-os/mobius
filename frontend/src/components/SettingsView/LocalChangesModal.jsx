/** Shows, read-only, how the running code differs from the official version it is based on: the files and one bounded diff. */
import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { X } from '@openai/apps-sdk-ui/components/Icon'
import { api } from '../../api/client.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { comparedWith, responseError } from '../../lib/platformVersion.js'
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

export default function LocalChangesModal({ view, onClose, restoreFocusRef }) {
  const { head_sha: head, comparison_sha: comparison } = view.local
  const [shown, setShown] = useState(null)
  const [error, setError] = useState('')
  const dialogRef = useRef(null)
  const closeRef = useRef(null)
  const titleId = useId()
  const overlay = useOverlayHost()
  useDialogFocus({ containerRef: dialogRef, initialFocusRef: closeRef, restoreFocusRef, onClose, ...overlay.focus })

  useEffect(() => {
    let live = true
    ;(async () => {
      try {
        const response = await api.platform.versionDiff({ head, comparison })
        if (!response.ok) throw new Error(await responseError(response, 'Could not show the local changes. Try again.'))
        const body = await response.json()
        if (live) setShown(body)
      } catch (cause) {
        if (live) setError(cause instanceof TypeError ? 'Couldn’t reach Möbius. Try again.' : cause.message)
      }
    })()
    return () => { live = false }
  }, [head, comparison])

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
        <div className="urm__body"><LocalChangesBody view={view} shown={shown} error={error} /></div>
      </div>
    </div>,
    overlay.host,
  )
}
