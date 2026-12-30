import React from 'react'
import ReactDOM from 'react-dom/client'
// `@openai/apps-sdk-ui/css` is `@import`-ed from inside index.css
// so Tailwind v4 processes the SDK's `@theme static {}` token
// blocks alongside our own CSS — importing it here as a JS module
// kept it outside Tailwind's pipeline and the SDK tokens silently
// resolved to empty (`--radius-full` returned "", so SDK Switch
// thumbs rendered as squares instead of circles).
// The shared Button's stylesheet loads before every component's own, so a
// screen's placement class (width, margin, grid slot) always wins over it.
import './components/ui/Button.css'
import App from './App.jsx'
import { installGlobalErrorHandlers } from './lib/errorLog.js'
import { reportBootFailure } from './lib/bootFailure.js'
import { installFocusRings } from './lib/focusRings.js'
import { SHELL_BUILD } from './lib/buildInfo.js'
import { noteChatOpening, receiveChatOpenNotes } from './lib/chatOpenNotes.js'
import {
  redeemInstalledShellSession,
  startShellInstallSessionLifecycle,
} from './lib/shellInstallSessionRuntime.js'
import { redeemDesktopSignIn } from './lib/desktopSignIn.js'
import './index.css'

// Capture errors React's ErrorBoundary can't see (async/event-handler throws,
// unhandled promise rejections) so no failure white-screens or vanishes
// without a trace.
installGlobalErrorHandlers()
reportBootFailure()
installFocusRings()

// Times how long chats take to open. The timer loads apart from the code the
// first paint needs, so what it must not miss is noted from here on; if it
// cannot load, nothing reads the notes and none are kept.
document.addEventListener('visibilitychange', () => noteChatOpening('visibilityChanged'))
import('./lib/chatOpenTiming.js')
  .then(timing => timing.startChatOpenTimer())
  .catch(() => receiveChatOpenNotes(() => {}))

// Surface the shell build marker once at startup. This also keeps
// SHELL_BUILD referenced so the bundler can't tree-shake it away — its
// whole job is to move the entry bundle's content hash (see buildInfo.js).
console.info(`Mobius shell build: ${SHELL_BUILD}`)

async function mount() {
  // iOS copies cookies but not localStorage into a new Home Screen shell, and
  // the desktop app opens a locally hosted workspace in a fresh window with no
  // stored session. Settle either bounded one-use exchange before App chooses
  // setup or login. index.html's boot check counts it as network time, not as
  // a stalled mount.
  await window.__mobiusBootSessionExchange(
    Promise.all([redeemInstalledShellSession(), redeemDesktopSignIn()]),
  )
  startShellInstallSessionLifecycle()
  ReactDOM.createRoot(document.getElementById('root')).render(
    <React.StrictMode>
      <App />
    </React.StrictMode>
  )
}

void mount()
