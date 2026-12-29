import { lazy, Suspense, useState, useEffect, useLayoutEffect, useCallback, useRef } from 'react'
import { PersistQueryClientProvider } from '@tanstack/react-query-persist-client'
import { QueryClient, QueryClientProvider, useIsRestoring } from '@tanstack/react-query'
import ErrorBoundary from './components/ErrorBoundary/ErrorBoundary.jsx'
import './components/ErrorBoundary/RecoveryPanel.css'
import { api, beginEphemeralAuth, beginSharedBrowserAuth, getToken, setToken, BASE } from './api/client.js'
import * as setupSession from './lib/setupSession.js'
import { setupQueries, versionQueries } from './hooks/queries.js'
import { queryClient, persistOptions } from './queryClient.js'
import { beginEmbedBootstrap } from './lib/chatEmbedBootstrap.js'
import { startInstallPromptCapture } from './lib/installPrompt.js'
import { readInstallPass, withoutInstallPass } from './lib/installPassUrl.js'
import { safeReturnPath } from './lib/safeReturnPath.js'
import {
  clearSignInMarks,
  recordSignInRedirect,
  rememberSignInReturn,
  shouldRedirectToMobiusSignIn,
  takeSignInReturn,
} from './lib/mobiusSignIn.js'
import { rememberProjectCopyRequest } from './lib/projectCopyLink.js'
import { readStandaloneBoot } from './lib/standaloneBoot.js'
import { isNativeSignOutAvailable } from './lib/nativeSession.js'
import { shellReloadNavigationTransitionIsActive } from './lib/shellReloadNavigationTransition.js'
import { opensDegradedRepairChat } from './lib/errorRecovery.js'
import { DATA_FLOOR_COPY, refusesOldData } from './lib/dataFloor.js'
import { consumeSharedBrowserEntry } from './lib/sharedBrowserInvite.js'
import AppExtrasProvider from './components/AppExtras/AppExtrasProvider.jsx'
import { isSharedBrowserRoute } from './lib/sharedBrowserWorkspace.js'
import { noteChatOpening } from './lib/chatOpenNotes.js'
import { recordClientError } from './lib/errorLog.js'

// These flows are mutually exclusive. Keep setup, login, the full shell, and
// the opaque embed out of one another's startup path; first boot should not
// parse the chat/editor/chart stack just to show the account form.
const SetupWizard = lazy(() => import('./components/SetupWizard/SetupWizard.jsx'))
const LoginForm = lazy(() => import('./components/LoginForm/LoginForm.jsx'))
const Shell = lazy(() => import('./components/Shell/Shell.jsx'))
const ChatEmbed = lazy(() => import('./components/ChatEmbed/ChatEmbed.jsx'))
const StandaloneApp = lazy(() => import('./components/StandaloneApp/StandaloneApp.jsx'))
const ProjectShare = lazy(() => import('./components/Projects/ProjectShare.jsx'))
const ProjectCopyPage = lazy(() => import('./components/Projects/ProjectCopyPage.jsx'))
const SharedApp = lazy(() => import('./components/Projects/SharedApp.jsx'))
const ChatGuestPage = lazy(() => import('./components/ChatShare/ChatGuestPage.jsx'))
const PublicChatPage = lazy(() => import('./components/ChatShare/PublicChatPage.jsx'))
// Only a built-in copy serving the page needs it, which is rare. That copy
// works, so if the notice cannot load, the failure is logged and it opens.
const PlatformDegradedNotice = lazy(() => (
  import('./components/ErrorBoundary/PlatformDegradedNotice.jsx').catch(error => {
    recordClientError({ where: 'PlatformDegradedNotice', error })
    return { default: ContinueWithoutNotice }
  })
))
const SharedBrowserAccess = lazy(() => import('./components/SharedBrowserAccess/SharedBrowserAccess.jsx'))
const SHARED_BROWSER_ROUTE = isSharedBrowserRoute(window.location.pathname)
const sharedBrowserEntry = SHARED_BROWSER_ROUTE
  ? consumeSharedBrowserEntry(window.location, window.history) : null
const sharedBrowserQueryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, staleTime: 30_000 } } })

// True when this SPA load is the stripped-chrome chat embed
// (capability A). The SPA catch-all serves index.html for any non-API
// path, so `/shell/embed/chat` boots the same main.jsx → App. We branch
// here, BEFORE the setup/login/Shell flow, so the embed renders inside a plain
// QueryClientProvider: ChatView needs the client, but an opaque document must
// not touch the owner's persisted cache. We prepend Vite's
// build-time BASE (with its trailing slash stripped) so the match holds
// if the bundle is ever built under a sub-path; in this repo BASE is '/',
// so the comparison is the literal '/shell/embed/chat'.
function isEmbedRoute() {
  try {
    return window.location.pathname === `${BASE}/shell/embed/chat`
  } catch {
    return false
  }
}

const EMBED_ROUTE = isEmbedRoute()
const PROJECT_SHARE_ROUTE = (() => {
  try {
    const path = window.location.pathname
    return path === `${BASE}/project-invite`
      || path.startsWith(`${BASE}/shared/project/`)
  } catch {
    return false
  }
})()
const PROJECT_COPY_ROUTE = window.location.pathname === `${BASE}/project-copy` || window.location.pathname === `${BASE}/project-copy/`
const SHARED_APP_ROUTE = (() => {
  try {
    const path = window.location.pathname
    return path === `${BASE}/app-invite` || path.startsWith(`${BASE}/shared/app/`)
  } catch {
    return false
  }
})()
const SHARED_APP_INVITE_ROUTE = (() => {
  try { return window.location.pathname === `${BASE}/app-invite` }
  catch { return false }
})()
// A shared chat's guest (`/join-chat#<secret>`) and its public read-only page
// (`/view-chat#<token>`). Neither reads the owner's token: the guest works with
// a chat-only pass and the public page sends no credential at all.
const CHAT_GUEST_ROUTE = window.location.pathname === `${BASE}/join-chat`
const PUBLIC_CHAT_ROUTE = window.location.pathname === `${BASE}/view-chat`
const STANDALONE_APP = readStandaloneBoot()
if (!PROJECT_COPY_ROUTE && !PROJECT_SHARE_ROUTE && !EMBED_ROUTE && !SHARED_APP_ROUTE && !SHARED_BROWSER_ROUTE
    && !CHAT_GUEST_ROUTE && !PUBLIC_CHAT_ROUTE) {
  // Identity sign-in leaves this page; retain only this one explicit copy
  // intent in tab-scoped storage, never in an OAuth URL or owner cache.
  try { rememberProjectCopyRequest(window.location.href, window.sessionStorage) } catch { /* fragment still works for local sign-in */ }
}
if (SHARED_BROWSER_ROUTE) {
  beginSharedBrowserAuth()
} else if (EMBED_ROUTE) {
  beginEphemeralAuth()
  beginEmbedBootstrap()
} else if (PROJECT_SHARE_ROUTE || PROJECT_COPY_ROUTE || SHARED_APP_INVITE_ROUTE
    || CHAT_GUEST_ROUTE || PUBLIC_CHAT_ROUTE) {
  beginEphemeralAuth()
} else {
  // Capture Chromium's one-shot install event before setup or sign-in can keep
  // the first-use shell card from mounting.
  startInstallPromptCapture()
}

function clearInstallPassFromUrl() {
  const next = withoutInstallPass(window.location.href)
  if (next) window.history.replaceState(null, '', next)
}

function retryMobiusLogin() {
  const current = new URL(window.location.href)
  current.searchParams.delete('mobius_login')
  current.searchParams.delete('mobius_login_error')
  current.searchParams.delete('mobius_login_account_mismatch')
  window.location.replace(current.pathname + current.search + current.hash)
}

export default function App() {
  if (SHARED_BROWSER_ROUTE) {
    return <QueryClientProvider client={sharedBrowserQueryClient}>
      <ErrorBoundary label="shared-browser-access" recoveryKey="shared-browser-access:root" canAskAgent={false}>
        <Suspense fallback={<RouteLoading />}><SharedBrowserAccess initialEntry={sharedBrowserEntry} /></Suspense>
      </ErrorBoundary>
    </QueryClientProvider>
  }
  if (EMBED_ROUTE) {
    return (
      <QueryClientProvider client={queryClient}>
        <ErrorBoundary
          label="chat-embed"
          recoveryKey="chat-embed:root"
          canAskAgent={false}
        >
          {/* Keep the opaque embed blank until its capability is verified. */}
          <Suspense fallback={null}>
            <ChatEmbed />
          </Suspense>
        </ErrorBoundary>
      </QueryClientProvider>
    )
  }
  if (PROJECT_COPY_ROUTE) {
    return <ErrorBoundary label="project-copy" recoveryKey="project-copy:root" canAskAgent={false}>
      <Suspense fallback={<RouteLoading />}><ProjectCopyPage /></Suspense>
    </ErrorBoundary>
  }
  if (CHAT_GUEST_ROUTE) {
    return <ErrorBoundary label="chat-guest" recoveryKey="chat-guest:root" canAskAgent={false}>
      <Suspense fallback={<RouteLoading />}><ChatGuestPage /></Suspense>
    </ErrorBoundary>
  }
  if (PUBLIC_CHAT_ROUTE) {
    return <ErrorBoundary label="public-chat" recoveryKey="public-chat:root" canAskAgent={false}>
      <Suspense fallback={<RouteLoading />}><PublicChatPage /></Suspense>
    </ErrorBoundary>
  }
  if (PROJECT_SHARE_ROUTE) {
    return (
      <QueryClientProvider client={queryClient}>
        <ErrorBoundary label="project-share" recoveryKey="project-share:root" canAskAgent={false}>
          <Suspense fallback={<RouteLoading />}><ProjectShare /></Suspense>
        </ErrorBoundary>
      </QueryClientProvider>
    )
  }
  if (SHARED_APP_ROUTE) {
    return (
      <QueryClientProvider client={queryClient}>
        <ErrorBoundary label="shared-app" recoveryKey="shared-app:root" canAskAgent={false}>
          <Suspense fallback={<RouteLoading />}><SharedApp /></Suspense>
        </ErrorBoundary>
      </QueryClientProvider>
    )
  }
  return (
    <PersistQueryClientProvider client={queryClient} persistOptions={persistOptions}>
      <ErrorBoundary label="app" onError={removeSplash}>
        <AppRoot />
      </ErrorBoundary>
    </PersistQueryClientProvider>
  )
}

function AppRoot() {
  // PersistQueryClientProvider hydrates the cache asynchronously from
  // IndexedDB on cold load. During that window, `useQuery` returns
  // `isPending: true` even for cached queries. We hold the splash up
  // until restoration completes. The static launch cover stays in place until
  // Shell also reports its first stable surface, so a long restored chat never
  // exposes its intentionally hidden scroll-restoration frame.
  const isRestoring = useIsRestoring()
  // Provider setup is deliberately contextual now: a usable Möbius opens
  // immediately and Settings owns agent connections. Ignore the legacy
  // `provider` resume marker left by older first-run flows.
  const hasToken = !!getToken()
  const savedResumeStep = hasToken ? setupSession.getResumeStep() : null
  const resumeStep = savedResumeStep === 'account' ? savedResumeStep : null
  let mobiusLoginSignal = ''
  // A one-time install pass on a standalone app's FIRST launch. iOS gives the
  // newly installed web app its own empty storage, so this is the only moment
  // it can inherit the session that installed it. Read it even when this
  // container already has a token so the stale credential is still stripped.
  let installPass = ''
  try {
    const params = new URLSearchParams(window.location.search)
    if (params.get('mobius_login') === '1') mobiusLoginSignal = 'handoff'
    if (params.get('mobius_login_error') === '1') mobiusLoginSignal = 'error'
    if (params.get('mobius_login_account_mismatch') === '1') mobiusLoginSignal = 'account-mismatch'
    installPass = readInstallPass(window.location.search, STANDALONE_APP)
  } catch { /* ignore */ }
  const initialStatus = resumeStep
    ? 'setup'
    : (hasToken
        ? 'shell'
        : (installPass
            ? 'install-pass'
            : (mobiusLoginSignal === 'handoff'
                ? 'mobius-login'
                : (mobiusLoginSignal === 'account-mismatch'
                    ? 'mobius-login-account-mismatch'
                    : (mobiusLoginSignal === 'error'
                    ? 'mobius-login-error'
                    : 'loading')))))
  const [status, setStatus] = useState(initialStatus)
  const mobiusRedirectStarted = useRef(false)
  const [shellVisualReady, setShellVisualReady] = useState(false)
  const markShellVisualReady = useCallback(() => {
    setShellVisualReady(true)
  }, [])
  // The secondary action hides the notice for this mount. A repair-chat link
  // also hides it on that URL so the owner can see the chat immediately;
  // ordinary visits surface the warning again while the platform is degraded.
  const [degradedDismissed, setDegradedDismissed] = useState(() => {
    return opensDegradedRepairChat(window.location.search)
  })
  const setupStatusQuery = setupQueries.status.useQuery({
    enabled: !hasToken && !mobiusLoginSignal && status !== 'install-pass',
  })
  // `/api/version` already owns the identity of the tree actually being served
  // (`platform` vs the image-baked floor). Read it once the authenticated shell
  // is selected instead of repurposing the setup-status request: managed SSO
  // handoff deliberately skips that separate account-setup path.
  const servedVersionQuery = versionQueries.current.useQuery({
    enabled: hasToken && status === 'shell' && !STANDALONE_APP,
  })
  useEffect(() => {
    if (installPass && hasToken) clearInstallPassFromUrl()
  }, [installPass, hasToken])
  useEffect(() => {
    if (status !== 'install-pass') return undefined
    let cancelled = false
    // Strip the pass from the URL whichever way this goes: it is spent on
    // redemption, and the address stays in the home-screen icon forever.
    async function redeem() {
      try {
        const response = await api.auth.installPass.redeem(
          installPass, STANDALONE_APP.slug,
        )
        if (!response.ok) throw new Error('INSTALL_PASS_REJECTED')
        const data = await response.json()
        if (!data?.access_token) throw new Error('INSTALL_PASS_REJECTED')
        setToken(data.access_token)
        clearInstallPassFromUrl()
        if (!cancelled) setStatus('shell')
      } catch {
        // An expired or spent pass is not an error worth showing: fall
        // through to the ordinary sign-in, which is where this launch would
        // have landed anyway.
        clearInstallPassFromUrl()
        if (!cancelled) setStatus('loading')
      }
    }
    void redeem()
    return () => { cancelled = true }
  }, [status, installPass])
  useEffect(() => {
    if (status !== 'mobius-login') return undefined
    let cancelled = false
    async function finishSignIn() {
      try {
        const response = await api.auth.mobius.session()
        if (!response.ok) throw new Error('MOBIUS_LOGIN_HANDOFF_FAILED')
        const data = await response.json()
        if (!data?.access_token) throw new Error('MOBIUS_LOGIN_HANDOFF_FAILED')
        setToken(data.access_token)
        clearSignInMarks()
        // Navigation reads its link when the page loads, so load the link itself.
        const link = takeSignInReturn()
        if (link) {
          window.location.replace(link)
          return
        }
        removeSplash()
        try {
          const current = new URL(window.location.href)
          current.searchParams.delete('mobius_login')
          window.history.replaceState(null, '', current.pathname + current.search + current.hash)
        } catch { /* ignore */ }
        if (cancelled) return
        // The owner already exists in mobius mode (host-side binding created
        // them), so this is always a returning sign-in: open the shell.
        setStatus('shell')
      } catch {
        if (!cancelled) {
          removeSplash()
          setStatus('mobius-login-error')
        }
      }
    }
    void finishSignIn()
    return () => {
      cancelled = true
    }
  }, [status])

  // Another tab signed in while this one was at mobius.you, so there is nothing
  // to finish here, but this tab still has its own link to open.
  useEffect(() => {
    if (!hasToken || !mobiusLoginSignal) return
    const link = takeSignInReturn()
    if (link) window.location.replace(link)
  }, [hasToken, mobiusLoginSignal])

  useEffect(() => {
    if (status === 'mobius-login-error') removeSplash()
  }, [status])

  // Honor a ?return= target. An installed standalone app (its own PWA,
  // often a SEPARATE storage partition with no token) redirects here for
  // auth; bounce straight back to it instead of mounting the shell over a
  // restored chat. One-shot sessionStorage guard prevents a cross-partition
  // redirect loop. Same-origin in-app paths only (no open-redirect).
  useEffect(() => {
    const ret = safeReturnPath(
      new URLSearchParams(window.location.search).get('return'),
      window.location.origin,
    )
    if (!ret) { try { sessionStorage.removeItem('mobius_return_bounced') } catch { /* ignore */ } return }
    if (!hasToken) return  // no token: the login path honors return post-login
    // Target-scoped one-shot: only suppress a repeat bounce to the SAME
    // target (a cross-partition loop), not future legit returns this tab.
    if (sessionStorage.getItem('mobius_return_bounced') === ret) return
    try { sessionStorage.setItem('mobius_return_bounced', ret) } catch { /* ignore */ }
    window.location.replace(ret)
  }, [hasToken])

  // Coming back to the redirect page from the browser's back/forward cache
  // would show a frozen splash; reload so the recorded redirect shows the card.
  useEffect(() => {
    if (status !== 'mobius-redirect') return undefined
    const reloadIfRestored = (event) => { if (event.persisted) window.location.reload() }
    window.addEventListener('pageshow', reloadIfRestored)
    return () => window.removeEventListener('pageshow', reloadIfRestored)
  }, [status])

  useEffect(() => {
    if (hasToken) {
      // Clear stale provider-wizard state from pre-contextual onboarding.
      if (savedResumeStep && !resumeStep) setupSession.clearResumeStep()
      return
    }
    if (setupStatusQuery.isSuccess) {
      // A mobius.you instance has nothing to show a signed-out visitor but a
      // button to mobius.you, so go there directly: it opens its sign-in
      // dialog, which says why they are there. Keep the splash up meanwhile so
      // the login card never flashes. The card still appears after an explicit
      // sign-out and when we just redirected (see mobiusSignIn.js), and always
      // in local mode, where the password form is the sign-in.
      // Once the redirect has started, later runs (a refetch, StrictMode) must
      // leave the splash alone: the mark now says "redirected", which would
      // otherwise bring the card up while the page is navigating away.
      if (mobiusRedirectStarted.current) return
      if (
        setupStatusQuery.data.configured
        && shouldRedirectToMobiusSignIn({
          authMode: setupStatusQuery.data.auth_mode,
          standalone: Boolean(STANDALONE_APP),
          appOwnsSignOut: isNativeSignOutAvailable(),
        })
      ) {
        // Navigate only once the mark that prevents a repeat is stored.
        if (recordSignInRedirect()) {
          mobiusRedirectStarted.current = true
          rememberSignInReturn(window.location)
          setStatus('mobius-redirect')
          window.location.replace(api.auth.mobius.startUrl())
          return
        }
      }
      setStatus(setupStatusQuery.data.configured ? 'login' : 'setup')
      removeSplash()
    } else if (setupStatusQuery.isError) {
      setStatus('setup-error')
      removeSplash()
    }
  }, [hasToken, setupStatusQuery.isError, setupStatusQuery.isSuccess, setupStatusQuery.data])

  // Neither sign-in nor the shell can work on data this version refused.
  const oldDataRefused = refusesOldData({
    setupError: setupStatusQuery.error,
    version: servedVersionQuery.data,
  })
  // A token proves that we may load the shell, not that the restored workspace
  // has a frame worth showing. Shell owns that final visual boundary for chats;
  // standalone apps keep their established post-cache-restoration handoff.
  // Either fallback tree — the baked backend or the baked shell — means the
  // owner is not looking at their latest changes; both surface the same notice.
  const degradedVariant = !STANDALONE_APP
    ? (servedVersionQuery.data?.serving_source === 'baked'
        ? 'backend'
        : servedVersionQuery.data?.frontend_source === 'baked'
          ? 'frontend'
          : null)
    : null
  useEffect(() => {
    if (!hasToken || status !== 'shell' || isRestoring) return
    const showingDegradedNotice = Boolean(degradedVariant) || oldDataRefused
    if (STANDALONE_APP || shellVisualReady || showingDegradedNotice) {
      void removeSplashWhenOwnedFontsReady()
    }
  }, [hasToken, isRestoring, shellVisualReady, status, degradedVariant, oldDataRefused])

  // A built-in copy is serving (backend or shell) instead of the owner's
  // edited tree. Surface it before the shell instead of running silently;
  // "Continue" dismisses to the working fallback. Shell only (a standalone
  // mini-app is not the repair owner).
  const showDegradedNotice = hasToken && status === 'shell' && !!degradedVariant && !degradedDismissed
  // Sign-in, setup and that notice take the owner's time, not loading time: the
  // chat-opening timer counts this page's openings from when they end. A layout
  // effect, so it is noted before the shell they held back starts routing.
  const shellHeld = status !== 'shell' || showDegradedNotice
  useLayoutEffect(() => { noteChatOpening('shellHeld', shellHeld) }, [shellHeld])

  if (status === 'loading' || isRestoring) {
    return <RouteLoading />
  }
  if (status === 'mobius-login' || status === 'mobius-redirect') return <RouteLoading />
  if (status === 'install-pass') return <RouteLoading />
  if (status === 'mobius-login-error') return (
    <StartupError
      title="Couldn’t sign in"
      message="Your Möbius account could not be confirmed. Try again from this browser."
      onRetry={retryMobiusLogin}
    />
  )
  if (status === 'mobius-login-account-mismatch') return (
    <StartupError
      title="Choose the account for this Möbius"
      message="This instance belongs to a different Möbius account. Try again and choose the account that owns it."
      onRetry={retryMobiusLogin}
    />
  )
  if (oldDataRefused) return (
    // Going back to an earlier version changes the shell too: load it afresh.
    <StartupError
      title={DATA_FLOOR_COPY.title}
      message={DATA_FLOOR_COPY.message}
      onRetry={() => window.location.reload()}
    />
  )
  if (status === 'setup-error') return (
    <StartupError
      title="Couldn’t reach Möbius"
      message="The server didn’t answer the startup check. Your account status is unknown, so sign-in is paused until the connection recovers."
      retrying={setupStatusQuery.isFetching}
      onRetry={() => setupStatusQuery.refetch()}
    />
  )
  if (status === 'setup') return (
    <Suspense fallback={<RouteLoading />}>
      <SetupWizard
        onDone={() => {
          setupSession.clearResumeStep()
          setupSession.setInProgress(false)
          setStatus('shell')
        }}
      />
    </Suspense>
  )
  if (status === 'login') return (
    <Suspense fallback={<RouteLoading />}>
      <LoginForm authMode={setupStatusQuery.data?.auth_mode} onLogin={() => {
        const ret = safeReturnPath(
          new URLSearchParams(window.location.search).get('return'),
          window.location.origin,
        )
        if (ret) { window.location.replace(ret); return }
        setStatus('shell')
      }} />
    </Suspense>
  )
  if (showDegradedNotice) return (
    <Suspense fallback={<RouteLoading />}>
      <PlatformDegradedNotice
        variant={degradedVariant}
        onContinue={() => setDegradedDismissed(true)}
      />
    </Suspense>
  )
  return (
    <Suspense fallback={<RouteLoading />}>
      {STANDALONE_APP
        ? <StandaloneApp initialApp={STANDALONE_APP} />
        : <AppExtrasProvider><Shell onInitialVisualReady={markShellVisualReady} /></AppExtrasProvider>}
    </Suspense>
  )
}

function ContinueWithoutNotice({ onContinue }) {
  useEffect(() => { onContinue() }, [onContinue])
  return <RouteLoading />
}

function RouteLoading() {
  return <div className="app-route-loading" aria-hidden="true" />
}

function StartupError({ title, message, retrying = false, onRetry }) {
  return (
    <div className="errbound" role="alert">
      <section className="recovery-panel recovery-panel--boundary errbound__card">
        <h1 className="recovery-panel__title">{title}</h1>
        <p className="recovery-panel__body">{message}</p>
        <div
          className="recovery-panel__actions"
          aria-busy={retrying ? true : undefined}
        >
          <button
            type="button"
            className="recovery-panel__button recovery-panel__button--primary"
            onClick={onRetry}
            disabled={retrying}
          >
            {retrying ? 'Trying again…' : 'Try again'}
          </button>
        </div>
      </section>
    </div>
  )
}

let ownedFontSplashRemoval = null

function removeSplashWhenOwnedFontsReady() {
  if (ownedFontSplashRemoval) return ownedFontSplashRemoval
  const settle = globalThis.__mobiusFontReadiness?.settleOwnedDocument
  ownedFontSplashRemoval = Promise.resolve(
    typeof settle === 'function' ? settle(document) : true,
  ).catch(() => false).then(() => removeSplash())
  return ownedFontSplashRemoval
}

function removeSplash() {
  const splash = document.getElementById('splash')
  const shellReloadTransition = shellReloadNavigationTransitionIsActive(
    document.documentElement,
  )
  if (shellReloadTransition) {
    // The outgoing document is still the visible view-transition layer. Drop
    // the incoming static cover before releasing that layer, so it fades
    // directly onto Shell's stable destination instead of a blank theme frame.
    splash?.remove()
    window.__mobiusReleaseShellReloadTransition?.()
    return
  }
  if (splash) {
    // Drop pointer-events as we start the fade: the overlay is fixed at
    // z-index 9999 over the whole viewport and lingers ~400ms after opacity
    // hits 0, so without this it keeps intercepting taps on the login form
    // underneath it during the fade (a fast tap on Sign in lands on the
    // splash instead).
    splash.style.pointerEvents = 'none'
    splash.style.opacity = '0'
    setTimeout(() => splash.remove(), 400)
  }
}
