/* An app component opened from the message box or a sidebar menu: a window
   with Möbius's own title and Close, whatever the app draws inside. */
import { useCallback, useId, useMemo, useRef } from 'react'
import { createPortal } from 'react-dom'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import AppIcon from '../AppIcon.jsx'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import '../ui/Dialog.css'
import FrameExtra, { ExtraFailed } from './FrameExtra.jsx'

export default function ExtraSheet({ extra, item, place, scope = 'pane', onInsert, onClose, onInternalNav }) {
  const { host, layerClass, focus } = useOverlayHost(scope)
  const card = useRef(null)
  const closeRef = useRef(null)
  const titleId = useId()
  const data = useMemo(() => ({ action: extra.action.id, item }), [extra, item])
  const onDone = useCallback(text => {
    if (text) onInsert?.(text)
    onClose()
  }, [onInsert, onClose])
  useDialogFocus({ open: true, containerRef: card, initialFocusRef: closeRef, onClose, ...focus })
  if (!host) return null
  return createPortal(<div className={`${layerClass} app-extra-sheet`} onPointerDown={event => {
    if (event.target === event.currentTarget) onClose()
  }}>
    <div ref={card} className="m-dialog app-extra-sheet__card" role="dialog" aria-modal={focus.modal || undefined}
      aria-labelledby={titleId} tabIndex={-1}>
      <header className="app-extra-sheet__head">
        <AppIcon item={extra.app} label={extra.app.name} className="app-extra__icon" />
        <h2 id={titleId}>{extra.title}</h2>
        <button ref={closeRef} type="button" className="app-extra-sheet__close" aria-label="Close" onClick={onClose}>
          <X size={18} aria-hidden="true" /></button>
      </header>
      <div className="app-extra-sheet__body">
        <FrameExtra opened app={extra.app} component={extra.component} title={extra.title} place={place} data={data}
          onDone={onDone} onInternalNav={onInternalNav} fallback={<ExtraFailed extra={extra} />} />
      </div>
    </div>
  </div>, host)
}
