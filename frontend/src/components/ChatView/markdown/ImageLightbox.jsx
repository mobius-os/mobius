import { lazy } from 'react'
import LazySurface from '../../ErrorBoundary/LazySurface.jsx'
import { useCloseWhenHidden } from '../chatSurfaceHiddenContext.js'

const ImageLightboxViewer = lazy(() => import('./ImageLightboxViewer.jsx'))

// Zoom, pan and gallery controls download on the first opened image, not
// with the chat. A failed download shows LazySurface's small notice over the
// pane instead of taking the chat down.
export default function ImageLightbox(props) {
  useCloseWhenHidden(props.onClose)
  return (
    <LazySurface label="image-lightbox" onDismiss={props.onClose}>
      <ImageLightboxViewer {...props} />
    </LazySurface>
  )
}
