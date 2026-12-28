/* Shared trigger for the chat's zoomable image lightbox. A `picture`
   (chatPictures.js) opens in the chat's gallery where there is one. */
import { useContext, useState } from 'react'
import { OpenChatPictureContext } from './chatPicturesContext.js'
import ImageLightbox from './markdown/ImageLightbox.jsx'
import PanePortal from '../ui/PanePortal.jsx'
import { usePaneViewerTurn } from '../ui/PaneHost.jsx'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'

export default function ImagePreviewButton({
  src,
  alt = '',
  picture,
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
  const openChatPicture = useContext(OpenChatPictureContext)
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
          if (picture && openChatPicture) {
            openChatPicture({ ...picture, src })
            return
          }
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
