/* Shared trigger for the chat's zoomable image lightbox. */
import { useState } from 'react'
import ImageLightbox from './markdown/ImageLightbox.jsx'
import PanePortal from '../ui/PanePortal.jsx'
import { usePaneViewerTurn } from '../ui/PaneHost.jsx'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'

export default function ImagePreviewButton({
  src,
  alt = '',
  buttonClassName,
  imageClassName,
  intrinsicWidth,
  intrinsicHeight,
  imageLoading = 'lazy',
  onPointerDown,
  onLoad,
  onError,
}) {
  const [open, setOpen] = useState(false)
  const historyDismiss = useHistoryDismiss(() => setOpen(false))
  // Opening at once still claims the pane's viewer, so an open that was
  // waiting for a token elsewhere in the pane cannot land on top of this one.
  const claimViewer = usePaneViewerTurn()

  if (!src) return null

  return (
    <>
      <button
        type="button"
        className={buttonClassName}
        aria-label={`Open ${alt || 'image'} preview`}
        onPointerDown={onPointerDown}
        onClick={() => {
          claimViewer()
          historyDismiss.open()
          setOpen(true)
        }}
      >
        <img
          className={imageClassName}
          src={src}
          alt={alt}
          width={intrinsicWidth || undefined}
          height={intrinsicHeight || undefined}
          loading={imageLoading}
          draggable={false}
          onLoad={onLoad}
          onError={onError}
        />
      </button>
      {open && <PanePortal>
        <ImageLightbox src={src} alt={alt} onClose={historyDismiss.close} />
      </PanePortal>}
    </>
  )
}
