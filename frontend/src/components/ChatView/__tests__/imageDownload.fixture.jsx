// The full-size viewer on one picture, under the shell's rule for requests
// (response_policy.py: `connect-src 'self'`). `window.open(picture)` opens it.
import { createRoot } from 'react-dom/client'
import ImageLightboxViewer from '../markdown/ImageLightboxViewer.jsx'

const policy = document.createElement('meta')
policy.httpEquiv = 'Content-Security-Policy'
policy.content = "connect-src 'self'"
document.head.append(policy)

const root = createRoot(document.getElementById('root'))
window.open = picture => root.render(
  <ImageLightboxViewer key={picture.src} items={[picture]} index={0} onNavigate={() => {}} onClose={() => {}} />,
)
