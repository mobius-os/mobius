// Every notice tone beside an ordinary card, for noticeMounted.test.js: with
// the notice's own icon, and with the lifecycle icon a chat card passes.
import { createRoot } from 'react-dom/client'
import Notice, { NOTICE_TONES } from '../../components/ui/Notice.jsx'
import LifecycleIcon from '../../components/ChatView/LifecycleIcon.jsx'
import '../../index.css'
import '../../components/ChatView/ChatView.css'

createRoot(document.getElementById('root')).render(<>
  {NOTICE_TONES.map(tone => <Notice key={tone} tone={tone} title="Title">Message</Notice>)}
  {NOTICE_TONES.map(tone => <Notice key={tone} tone={tone} title="Title" icon={<LifecycleIcon kind="waiting" />}>Message</Notice>)}
</>)
