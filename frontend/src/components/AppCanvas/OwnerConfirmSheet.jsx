/* The shell's own confirmation of a sensitive app action, drawn over the app's
   pane and outside its frame. Everything the owner reads here is the server's
   text (rendered as text) plus the app's name from the shell's own state; the
   app supplies identifiers only. It shares the file-export dialog's card. A
   publication also lists its changed files (LazyPublishChanges), and its verb
   wakes only once they are shown. */
import { useId, useRef, useState } from 'react'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { fileExportInk } from '../../lib/appFileExport.js'
import LazyPublishChanges from '../PublishChanges/LazyPublishChanges.jsx'
import useKeyAnswerGuard, { earlyAnswerHint } from '../SettingsView/useKeyAnswerGuard.js'

// A value of several lines, or one the record supplies exactly as it is
// posted (a pull request's title and description), is drawn as a quote, so
// none of its lines can pass for a label or another fact.
const quoted = ({ label, value }) => String(value).includes('\n') || / as posted\b/.test(label)

function OwnerConfirmFacts({ preview, notice }) {
  return (
    <>
      {notice && <p className="canvas-owner-confirm__notice" role="status">{notice}</p>}
      <dl className="canvas-owner-confirm__facts">
        {(preview.facts || []).map((fact, index) => (
          <div className="canvas-owner-confirm__fact" key={`${index}:${fact.label}`}>
            <dt>{fact.label}</dt>
            <dd className={quoted(fact) ? 'canvas-owner-confirm__quote' : undefined}>{fact.value}</dd>
          </div>
        ))}
      </dl>
    </>
  )
}

const TITLES = { checking: 'Checking this request…', error: 'Can’t confirm this' }
const WAITING_VERBS = { checking: 'Checking…', confirming: 'Confirming…' }

export default function OwnerConfirmSheet({ appName, themeColor, request, onCancel, onConfirm, onChanged }) {
  const cancelRef = useRef(null)
  const titleId = useId()
  const { phase, preview, notice, error } = request
  const showsFacts = phase === 'ready' || phase === 'confirming'
  // A publication's files, keyed by the words they were shown with: a new
  // preview waits for its own list.
  const changes = showsFacts && preview.changes && preview.approval_sha256 ? preview.changes : null
  const [listedFor, setListedFor] = useState(null)
  const listed = !changes || listedFor === preview.digest
  const onListStatus = status => {
    setListedFor(status === 'ready' ? preview.digest : null)
    if (status === 'changed') onChanged?.()
  }
  const ready = phase === 'ready' && listed
  // The verb wakes only once what it confirms has been seen, still and
  // untouched for a moment, as on a key request card, so a sheet that
  // appears or is revealed under a finger or a key cannot be confirmed.
  const guard = useKeyAnswerGuard({ enabled: ready })
  const armed = ready && guard.active
  // Asleep is only aria-disabled, as on a key request card: every press on the
  // card restarts the guard's wait, so a real `disabled` would switch the verb
  // off under the owner's own held press and the browser would drop its click.
  // guard.counts decides whether a click answers.
  useDialogFocus({ containerRef: guard.cardProps.ref, initialFocusRef: cancelRef, onClose: onCancel })
  const title = showsFacts ? preview.headline : TITLES[phase]
  const verb = WAITING_VERBS[phase] || preview?.verb
  const cautious = showsFacts && preview.tone === 'caution'
  return (
    <div className={`canvas-file-export canvas-owner-confirm${changes ? ' canvas-owner-confirm--changes' : ''}`}
      role="dialog" aria-modal="true"
      aria-labelledby={titleId} tabIndex={-1} {...guard.cardProps}>
      <div className="canvas-file-export__card" style={themeColor ? {
        '--file-export-accent': themeColor,
        '--file-export-ink': fileExportInk(themeColor),
      } : undefined}>
        <div className="canvas-file-export__eyebrow">{appName || 'This app'} asks you to confirm</div>
        <h2 id={titleId}>{title}</h2>
        <div className="canvas-owner-confirm__body">
          <div aria-live="polite">
            {showsFacts && <OwnerConfirmFacts preview={preview} notice={notice} />}
            {phase === 'checking' && <p>Möbius is asking the server what this will do. Nothing happens until you confirm.</p>}
            {phase === 'error' && <p className="canvas-owner-confirm__error" role="alert">{error}</p>}
          </div>
          {changes && (
            <LazyPublishChanges key={preview.digest} changes={changes} onStatus={onListStatus}
              source={{ app_id: Number(request.appId), record_id: request.scope.record_id,
                approval_sha256: preview.approval_sha256 }} />
          )}
        </div>
        {guard.early !== null && <p className="canvas-owner-confirm__notice" role="status">{earlyAnswerHint(guard.early)}</p>}
        <div className="canvas-file-export__actions">
          <button type="button" ref={cancelRef} onClick={onCancel}>
            {phase === 'error' ? 'Close' : 'Cancel'}
          </button>
          {phase !== 'error' && (
            <button type="button" disabled={phase !== 'ready'} aria-disabled={armed ? undefined : 'true'}
              onClick={event => { if (ready && guard.counts(event)) onConfirm() }}
              className={`canvas-file-export__primary${cautious ? ' canvas-owner-confirm__caution' : ''}`}>
              {verb}
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
