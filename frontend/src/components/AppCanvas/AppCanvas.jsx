import {
  forwardRef, lazy, Suspense, useCallback, useEffect, useId, useImperativeHandle, useLayoutEffect, useMemo,
  useReducer, useRef, useState, useSyncExternalStore,
} from 'react'
import { flushSync } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, jsonOrThrow } from '../../api/client.js'
import { appQueries, themeQueries } from '../../hooks/queries.js'
import { serviceSurfaceFrameUrl } from '../../lib/serviceSurface.js'
import { forgetKeySpots, keySpotFromMessage, liveKeySpots as liveKeySpotsOf, recordKeySpot } from '../../lib/frameKeySpots.js'
import { useReachabilityPhase } from '../../hooks/useOnlineStatus.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import useImmersiveStateEcho from '../../hooks/useImmersiveStateEcho.js'
import { getOnlineSnapshot, ReachabilityPhase } from '../../lib/connectivityStore.js'
import {
  AppTokenStartupState, appTokenIdentity, appTokenStartupState,
  liveAppToken, resolveLatchedToken,
} from '../../lib/appToken.js'
import { createAppStorageHost } from '../../lib/appStorageHost.js'
import { acquireAudioSession } from '../../lib/audioSession.js'
import { validNavLocationText } from '../../lib/appNavLocation.js'
import { appNavLocationStore } from '../../lib/appNavLocationStore.js'
import {
  cacheAppToken, readAppFrameStorage, readCachedAppToken,
  isSharedVirtualStorageKey,
} from '../../lib/appFrameStorage.js'
import { createImmersiveLifecycle } from '../../lib/immersive.js'
import { getEffectiveTheme } from '../../lib/themeService.js'
import { readSafeAreaInsets, zeroInsets } from '../../lib/safeAreaInsets.js'
import { createCapabilityHost } from '../../lib/capabilityHost.js'
import { builtInCapabilityProviders } from '../../lib/capabilityProviders.js'
import { clampCameraPreviewRect } from '../../lib/cameraPreview.js'
import { createCallTileLayer } from '../../lib/callTileLayer.js'
import { requestAppCodeWarm } from '../../lib/appPrecache.js'
import { documentAnswerSlot } from '../../lib/ownerRequestAnswer.js'
import AppConsentPanel from './AppConsentPanel.jsx'
import { AppCreditsPaymentDialog } from './AppCreditsDialogs.jsx'
import { appHostRequest } from '../../lib/appHostRequest.js'
import {
  accountLinkCompletion,
  accountLinkRegistration,
  accountLinkUnregistration,
  identityLinkBrokerAllowed,
} from '../../lib/accountLinkBroker.js'
import {
  appMediaSessionEvent,
  applyVirtualStorageMutation,
  attributedFrameVersion,
  attributedShellShortcutAction,
  confirmAppFileExport,
  confirmAppOwnerGrant,
  navPushOutcome,
  retireStaleAppFileExport,
  retireStaleAppModelControls,
  retireStaleAppOwnerGrant,
  serveAppFileExportRequest,
  serveAppModelControlsRequest,
  serveAppOwnerGrantRequest,
  serveClipboardWrite,
  serveModuleRequest,
  serveStorageRpc,
} from './appFrameProtocol.js'
import {
  useAppActivityFrameForwarding, useManagedAppFrameForwarding,
} from '../../hooks/useManagedAppEvents.js'
import {
  blockEventDelivery, blockRefreshDelivery, blockSessionEnvelope, createBlockDocuments, forwardBlockState, hostRequestAllowed,
} from './appBlockSessionHost.js'
import { writeClipboardText } from '../../runtime/clipboard.js'
import { answerRefusalSheet, paysWithCredits } from '../../lib/creditsPayment.js'
import { fileExportInk, finishAppFileExport } from '../../lib/appFileExport.js'
import { closeAppOwnerGrant, reviewAppOwnerGrant } from '../../lib/appOwnerGrant.js'
import { finishAppModelControls } from '../../lib/appModelControls.js'
import OwnerConfirmSheet from './OwnerConfirmSheet.jsx'
import useKeyAnswerGuard, { earlyAnswerHint } from '../SettingsView/useKeyAnswerGuard.js'
import {
  initSwapState, reduceSwap, compareVersions, INCOMING_SWAP_TIMEOUT_MS,
} from '../../lib/previewSwapState.js'
import { GlobeOffRealTimeSearch } from '@openai/apps-sdk-ui/components/Icon'
import Spinner from '../ui/Spinner.jsx'
import { MOBIUS_RUNTIME_URL } from '../../lib/publicFile.js'
import './AppCanvas.css'

// The owner's controls for the app's own models, loaded only when an app opens them.
const AppModelControls = lazy(() => import('./AppModelControls.jsx'))
const AppKeyRequestCard = lazy(() => import('./AppKeyRequestCard.jsx'))
// Carries the chat's owner-request card, so it loads only when an app asks.
const OwnerRequestAnswerSheet = lazy(() => import('./OwnerRequestAnswerSheet.jsx'))

function appFrameRequestUrl(appId, version, frameRev) {
  return `${api.apps.frameUrl(appId)}?v=${encodeURIComponent(version)}`
    + (frameRev ? `-${frameRev}` : '')
}

function AppFileExportDialog({ appName, themeColor, request, onCancel, onConfirm }) {
  const dialogRef = useRef(null)
  const cancelRef = useRef(null)
  const titleId = useId()
  useDialogFocus({
    containerRef: dialogRef, initialFocusRef: cancelRef, onClose: onCancel,
  })
  useEffect(() => {
    if (request.busy) dialogRef.current?.focus({ preventScroll: true })
  }, [request.busy])
  return (
    <div className="canvas-file-export" role="dialog" aria-modal="true"
      aria-labelledby={titleId} ref={dialogRef} tabIndex={-1}>
      <div className="canvas-file-export__card" style={themeColor ? {
        '--file-export-accent': themeColor,
        '--file-export-ink': fileExportInk(themeColor),
      } : undefined}>
        <div className="canvas-file-export__eyebrow">FILE EXPORT</div>
        <h2 id={titleId}>Save a file from {appName || 'this app'}?</h2>
        <p className="canvas-file-export__name">{request.name}</p>
        <p>Only this app’s own file is accessible. Nothing downloads until you confirm.</p>
        {request.error && <p className="canvas-file-export__error" role="alert">{request.error}</p>}
        <div className="canvas-file-export__actions">
          <button type="button" ref={cancelRef} onClick={onCancel}>Cancel</button>
          <button type="button" className="canvas-file-export__primary"
            onClick={onConfirm} disabled={request.busy}>
            {request.busy ? 'Preparing…' : 'Save file'}
          </button>
        </div>
      </div>
    </div>
  )
}

// =================================================================
// AppCanvas ↔ iframe postMessage protocol
// =================================================================
// This file is the PARENT (sender). The RECEIVER side lives in
// `frontend/public/app-frame.html` (the inline <script type="module">
// near the bottom). Both sides must move together — adding a message
// type, renaming a field, or changing payload shape requires editing
// both files in the same PR.
//
// Parent messages are accepted only from the shell origin. Frame messages have
// the opaque origin `null` and are attributed to an exact mounted contentWindow.
//
//   1. {type: 'moebius:frame-init', token, themeCss, bg,
//       capabilityContract, navLocation}                   parent → frame
//      Fired by `sendInit()` below — on iframe.onLoad AND whenever the
//      token query resolves (covers the case where the iframe loaded
//      before the token was ready). Idempotent — the frame's own
//      `initialized` flag dedups. Parent MUST NOT dedup: a real iframe
//      reload (DOM reparenting, browser forced reload) resets the
//      iframe flag but not parent state, and the re-init must fire or
//      the iframe sits at its 10s loading-timeout.
//
//   Managed app lifecycle: {type: 'moebius:managed-app-event',
//       event: {type: 'app_updated' | 'app_deleted' | 'app_recovered', appId}}   parent → frame
//      Every such event is sent to frames with reviewed manage_apps.
//      appId is always the affected app's id as a string. Apps listen directly
//      on window; the frame host does not handle or replay this message.
//
//   Module broker: {type:'moebius:module-request', requestId, appId, retry}
//      frame → parent, answered by `moebius:module-result`. Opaque frames are
//      not service-worker-controlled, so the controlled shell fetches the
//      versioned module (including from CacheStorage offline) and transfers
//      its bytes. Exact source attribution chooses the app + version; neither
//      is trusted from the frame payload.
//
//   Storage RPC: {type:'moebius:storage-rpc', requestId, method, args}
//      frame → parent, answered by `moebius:storage-rpc-result`. The shell owns
//      IndexedDB/cache/outbox because an opaque frame cannot open it. Exact
//      source attribution and the app id + installation nonce bind every call.
//
//   Clipboard write: {type:'moebius:clipboard-write', requestId, text}
//      live visible frame → parent, answered by moebius:clipboard-write-result.
//      The host is a fallback for engines that deny clipboard access inside an
//      opaque frame; source attribution and visibility gate the side effect.
//   File export: {type:'moebius:file-export', requestId, path, name?}
//      live visible frame → shell confirmation → own storage file download.
//      The app supplies no app id or token; result is file-export-result.
//   Owner grant: {type:'moebius:owner-grant', requestId, action, scope, body}
//      live visible frame → shell-drawn confirm sheet (the server words it) →
//      short-lived grant minted with the owner's bearer; result is
//      owner-grant-result {ok | cancelled | error, code?}. No app id, no grant id.
//
//   Model controls: {type:'moebius:model-controls', requestId}
//      live visible frame → parent, acked at once and answered by
//      moebius:model-controls-result when the shell's own sheet closes. Only
//      an app that provides models, in the owner's shell, may open it.
//   2. {type: 'moebius:frame-mounted', appId, supportsAppBlocks} frame → parent
//      Fired by the frame AFTER its first render COMMITS (MountSignal's
//      stable DOM ref in app-frame.html — NOT right after
//      `createRoot.render()` returns, which only schedules the render). The
//      commit callback runs before app layout effects, so a mount-time
//      capability request cannot overtake promotion of its own frame.
//      Parent hides the loading overlay / promotes a buffered version swap
//      only on this signal — `iframe.onLoad` is too early (document loaded
//      ≠ React rendered), and a render()-returned post would be too early
//      for the swap (a first-render throw aborts the commit; promoting on
//      that lie would unmount the working frame for a dead one).
//
//   Host chat control: {type:'moebius:chat-control', requestId, action,
//      chatId} frame → host, answered by moebius:chat-control-result. The host
//      verifies immutable app ownership before exposing status or Stop.
//   2b. {type: 'moebius:frame-error', appId}               frame → parent
//      Fired by the frame on a TERMINAL load failure (bad import, no
//      token, no default export, init timeout) instead of (2). Parent
//      hides the loading overlay so the frame's own error panel shows —
//      otherwise the opaque spinner covers it and the app looks like a
//      dead, never-resolving spinner.
//
//   3. {type: 'moebius:frame-theme', themeCss, bg}         parent → frame
//      Fired when the active theme changes (SSE `theme_updated` event
//      bubbles through useTheme into the React Query cache, this
//      component's `theme` value updates, and we postMessage the new
//      CSS so the iframe refreshes without remounting — preserves
//      in-app state).
//
//   3b. {type: 'moebius:frame-interactivity', interactive} parent → frame
//      Separates "still painted" from "may receive interaction". When the
//      drawer opens over the selected app, the frame stays visible beneath the
//      scrim but synchronously cancels any Android compositor scroll already in
//      flight. Hidden/incoming frames receive false too.
//
//   3c. {type: 'moebius:frame-visibility', visible, covered, navigationReady,
//        backgroundPlayback, edgeSwipeBack} parent → frame
//      visible keeps painted frames foreground during shell handoffs;
//      navigationReady requires a mounted, promoted, logically visible frame.
//      app-frame.html turns visible:false into a hidden page and holds the
//      sound and animation frames of the app and every document it nests,
//      unless backgroundPlayback says the document owns an open media session
//      (deliberate playback the drawer still controls). covered holds the same
//      work while the modal drawer is over a frame that stays painted.
//      edgeSwipeBack lets the visible frame's runtime turn a swipe from its
//      left edge into Back for its top nav entry (hostEdgeSwipeBack decides;
//      no host turns it on yet). app-frame.html does not forward it, so a
//      nested iframe never gets the swipe.
//
//   3d. {type: 'moebius:app-activity'}                     parent → frame
//      The shell saw new activity for this app, or its system stream reopened
//      (useAppActivityFrameForwarding in hooks/useManagedAppEvents.js).
//      Carries no content; the runtime's onActivity listeners refresh.
//
// Intra-app nav (`moebius:nav-push` / `nav-pop` / `nav-push-deferred` / `nav-push-ack` /
// `nav-push-rejected` / `nav-back`) is handled below — see the
// `onMessage` handler. These wire the iframe's own back-stack into
// the shell's pushState so device-back unwinds in-app routes first.
//
// Navigation location: {type:'moebius:nav-location', location} frame → parent
//      The live frame reports its current place as bounded JSON text (or null).
//      The shell keeps it per app and installation (lib/appNavLocationStore.js)
//      and returns it as frame-init's navLocation to the next frame of the same
//      app, so a code update, eviction, crash or shell reload keeps the place.
//      It is app data: validated and stored as text, never evaluated.
//
//   4. {type: 'moebius:immersive', value, appId}            frame → parent
//      The app asks the shell to hide its chrome (top bar) so the canvas
//      fills the whole viewport — games, primarily. Handled below and
//      forwarded to Shell via the `onImmersive` callback with THIS
//      canvas's appId (the payload's appId is ignored — identity comes
//      from the verified event.source, so a frame can only toggle
//      immersive for itself). Shell applies it only while this app is
//      the active canvas; see lib/immersive.js for the state contract.
//
//   5. {type: 'moebius:frame-insets', insets}              parent → frame
//      The device safe-area insets ({top,right,bottom,left} px strings),
//      forwarded so an immersive app can pad away from a cutout/gesture area
//      when the host paints beneath one. env(safe-area-inset-*) reads 0
//      inside the sandboxed iframe (only the top-level document resolves
//      viewport-fit insets), so the shell reads the REAL values off a probe
//      element and posts them; the frame applies them as
//      --mobius-safe-{top,right,bottom,left} on :root. Non-zero only while
//      THIS app is immersive (the `immersive` prop); zeros otherwise, so a
//      windowed app whose chrome already owns the inset padding can't
//      double-pad. See lib/safeAreaInsets.js for the read contract.
//
//   6. {type: 'moebius:app-intent', intent, nonce}         parent → frame
//      One-shot shell intent delivered after the app has mounted. The frame
//      answers with {type:'moebius:app-intent-applied', nonce} after app message
//      handlers and their resulting React commits have had a chance to run.
//      AppCanvas keeps the destination covered until that acknowledgement, so
//      a direct link never flashes the app's home screen first.
//
//   6b. moebius:app-block-init / app-block-action / app-block-state
//      Optional transcript block session (building-apps.md "Passive block
//      sessions"). frame-init carries the `blockSession` envelope stamped with
//      the document generation; frame-mounted (`blockGeneration`) and every
//      app-block-state must name that exact generation, or they are dropped;
//      each owner event is posted once, to the generation it was dispatched for. It grants no app authority.
//      moebius:app-block-refresh {sessionId, generation, reason} is a host
//      hint to re-read (a turn settled in this chat, the tab became visible),
//      posted once per hint to the generation it was raised for.
//
//   7. moebius:capability-*                                bidirectional
//      One versioned session protocol for every host-mediated browser feature.
//      Exact-frame binding, reviewed declarations, lifecycle, errors, events,
//      completion, and cancellation are generic; providers own feature details.
//
//   8. {type: 'moebius:frame-focus'}                       frame → parent
//      Pointer input inside an opaque iframe cannot bubble into its positioned
//      shell wrapper. The live frame signals the parent so its pane becomes the
//      focused owner of keyboard and immersive state.
//
//   9. {type:'moebius:frame-shortcuts', shortcuts}         parent → frame
//      and {type:'moebius:shell-shortcut', actionId}       frame → parent
//      The shell advertises only its reserved named actions to the live,
//      interactive frame. Exact source + focus gating prevents arbitrary
//      keylogging or a hidden frame dispatching workspace behavior. An app
//      whose manifest sets "shell_shortcuts": false is advertised none. The
//      frame shares the list with any direct child frame and relays a child's
//      action only while that child's iframe has keyboard focus in a focused
//      app document, so this side still sees only the frame as the source.
//
//  10. moebius:screen-control-command/result                bidirectional
//      The owner-granted shell session may inspect or operate the VISIBLE app
//      through the same closed semantic command set as shell controls. The
//      frame never evaluates agent-authored script, never exposes credentials,
//      masks sensitive fields, and rejects commands while shell interactivity
//      is suspended by a modal surface.
//
//  11. moebius:account-link-*                               three-party broker
//      The CSP-sandboxed app frame has an opaque origin, so an external OAuth
//      completion page cannot safely target it by the shell's concrete origin.
//      A live, visible frame with the reviewed identity_manage grant registers
//      one unpredictable state + exact authorization origin here. The external
//      page posts to window.opener.top at the exact shell origin; the shell
//      accepts only that origin/state/shape and forwards the one-time result to
//      the exact registered contentWindow. `"*"` is required only on that last
//      hop because the target is opaque; frame identity and parent-origin
//      validation provide the trust boundary.
//
// Host-level messages (attributed and narrowed here, outcomes owned by the
// `onHostRequest` callback; only the live document of a visible canvas may
// make them, never a hidden passive or buffered frame):
//   - {type: 'moebius:new-chat', draft?}                     frame → host
//     (always an editable draft; see appHostRequest)
//   - {type: 'moebius:open-chat', chatId, draft?, preview?}  frame → host
//     (`preview: true`: a read-only preview in the app's own pane where the
//     host supports it; otherwise the full chat opens)
//   - {type: 'moebius:open-existing-chat', requestId, chatId, draft?, preview?}
//     → {type: 'moebius:open-chat-result', requestId, ok, result: {outcome}}
//     (that exact chat or an outcome, never a new-chat fallback; a preview
//     for an app that left the screen meanwhile is `unavailable`)
//   - {type: 'moebius:open-app', appId, intent?}             frame → host
//   - {type: 'moebius:open-settings', section?}              frame → host
// App crashes are separately attributed here and sent to `onAppError`.
//
// Why token-free frame URL: `GET /api/apps/{id}/frame?v={version}` is
// unauthenticated. Token arrives via postMessage so the long-lived JWT
// never appears in frame history; `v` is the app's frame_version cache buster
// that prevents the offline-app service-worker cache from serving an old
// frame/module after an app update.
// =================================================================

// One shared off-screen probe whose four padding sides are set to
// env(safe-area-inset-*); getComputedStyle resolves each env() to a concrete
// px value on the top-level document (the iframe can't — see
// lib/safeAreaInsets.js). Created lazily and reused across every AppCanvas
// instance so the immersive passthrough doesn't churn a DOM node per app.
// During SSR / a non-DOM test env (no document) we return zeros — the helper
// is only meaningfully invoked client-side from the iframe onLoad / immersive
// effect, so the probe is never needed before the DOM exists.
let _insetProbe = null

function readDeviceInsets() {
  if (typeof document === 'undefined') return zeroInsets()
  if (!_insetProbe) {
    _insetProbe = document.createElement('div')
    _insetProbe.setAttribute('aria-hidden', 'true')
    _insetProbe.style.cssText = [
      'position:fixed', 'top:0', 'left:0',
      'width:0', 'height:0', 'visibility:hidden', 'pointer-events:none',
      'padding-top:env(safe-area-inset-top)',
      'padding-right:env(safe-area-inset-right)',
      'padding-bottom:env(safe-area-inset-bottom)',
      'padding-left:env(safe-area-inset-left)',
    ].join(';')
    document.body.appendChild(_insetProbe)
  }
  return readSafeAreaInsets(getComputedStyle(_insetProbe))
}

// The first-open loading surface — the emotional peak of a build, so it's
// accent-forward rather than a generic gray spinner: the app name is present,
// and shimmer skeleton bars hint a header + list are on their way. Shared by
// both loading branches (no-token and online-fetching) so they never drift.
// Presentational only; the delayed fade-in guard lives on .canvas-loading.
function CanvasLoadingBrand({ appName }) {
  return (
    <>
      <Spinner size={30} tone="accent" />
      {appName && <div className="canvas-loading__name">{appName}</div>}
      <div className="canvas-loading__skeleton" aria-hidden="true">
        <div className="canvas-loading__bar canvas-loading__bar--head" />
        <div className="canvas-loading__bar" />
        <div className="canvas-loading__bar canvas-loading__bar--short" />
      </div>
    </>
  )
}

function CameraPreviewLayer({ preview }) {
  const videoRef = useRef(null)

  useLayoutEffect(() => {
    const video = videoRef.current
    const stream = preview?.stream
    if (!video || !stream) return undefined
    video.srcObject = stream
    try { video.play()?.catch?.(() => {}) } catch {}
    return () => {
      if (video.srcObject === stream) video.srcObject = null
    }
  }, [preview?.stream])

  if (!preview?.stream || !preview?.rect) return null
  const { x, y, width, height } = preview.rect
  return (
    <div
      className={`canvas-camera-preview${preview.facingMode === 'user'
        ? ' canvas-camera-preview--mirrored' : ''}`}
      style={{ left: x, top: y, width, height }}
      aria-hidden="true"
    >
      <video ref={videoRef} muted playsInline autoPlay />
    </div>
  )
}

const callDeviceWords = (kinds) => [kinds.audio && 'mic', kinds.video && 'camera', kinds.screen && 'screen'].filter(Boolean)

// What a live call holds, in the indicator's words: a muted device is still
// open, so it shows as muted rather than disappearing.
function callHeldWords(call) {
  const words = []
  if (call.audio !== 'off') words.push(call.audio === 'on' ? 'mic on' : 'mic muted')
  if (call.video !== 'off') words.push(call.video === 'on' ? 'camera on' : 'camera paused')
  if (call.screen) words.push('screen shared')
  return words.length ? words.join(', ') : 'listening'
}

const callCountdown = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`

// The owner's answer to a media.call question. Start or Allow wears the
// shell's answer guard, as OwnerConfirmSheet does: it stays asleep until the
// question has been seen, still and untouched for a moment, so a question an
// app raises under the owner's pointer cannot catch a click meant for the app.
// Asleep is aria-disabled only; guard.counts decides whether a click answers.
// CallIndicator keys this by its wording and unmounts it while the shell
// covers it, so a changed or newly revealed question waits again.
function CallConsent({ ask, question }) {
  const guard = useKeyAnswerGuard({ enabled: true })
  const verb = ask.start ? 'Start' : 'Allow'
  return (
    <div className="canvas-call-indicator__ask" role="alertdialog" aria-label={question} {...guard.cardProps}>
      <div className="canvas-call-indicator__row">
        <span className="canvas-call-indicator__question">{question}</span>
        <button type="button" className="canvas-call-indicator__deny" onClick={ask.deny}>Not now</button>
        <button type="button" className="canvas-call-indicator__allow" aria-disabled={guard.active ? undefined : 'true'}
          onClick={(event) => { if (guard.counts(event)) ask.allow() }}>
          {verb}
        </button>
      </div>
      {guard.early !== null && <p className="canvas-call-indicator__hint" role="status">{earlyAnswerHint(guard.early)}</p>}
    </div>
  )
}

// The shell's own part of a media.call: the owner's consent and the live
// indicator. It sits over the app frame in the shell's DOM, so the app can
// neither press, hide nor restyle it. Start or Allow is the only way a call
// starts or a device the owner has not allowed in this call turns on. In the
// last minute before the time limit it counts down. End settles the app's
// session with reason `owner`. While `covered` (the shell's drawer or one of
// its own dialogs is over the app) the question is not shown at all.
export function CallIndicator({ call, appName, covered = false }) {
  if (!call) return null
  const { ask } = call
  const asked = ask ? callDeviceWords(ask) : []
  const who = appName || 'This app'
  const question = !ask ? null
    : ask.start ? `${who} wants to start a call${asked.length ? ` with your ${asked.join(', ')}` : ' to listen'}`
      : `${who} wants to turn on your ${asked.join(', ')}`
  const shownAsk = ask && !covered
  if (!call.live && !shownAsk) return null
  return (
    <div className="canvas-call-indicator" role="group" aria-label="Call">
      {call.live && (
        <div className="canvas-call-indicator__row">
          <span className="canvas-call-indicator__live" aria-hidden="true" />
          <span className="canvas-call-indicator__label" aria-live="polite">In a call: {callHeldWords(call)}</span>
          {call.endsIn != null && (
            <span className="canvas-call-indicator__ends">Ends in {callCountdown(call.endsIn)}</span>
          )}
          <button type="button" className="canvas-call-indicator__end" onClick={call.end}>End</button>
        </div>
      )}
      {shownAsk && <CallConsent key={question} ask={ask} question={question} />}
    </div>
  )
}

// `version` changes when Shell's refreshed app row carries a new frame_version:
// a new compiled bundle, runtime declarations or storage generation, never a
// mere settings write. Rather than remount the one iframe
// on every bump — which blanked the running preview to a full-frame spinner and
// dropped all in-app state on each ~1s agent save — we DOUBLE-BUFFER the swap:
// keep the current frame visible and load the new version in a hidden frame
// alongside it, then swap it in only once it has actually rendered. The abstract
// state machine lives in lib/previewSwapState.js (pure + unit-tested); this
// component owns the DOM, refs, message routing, and timers. See the
// "Double-buffered version swap" block in the component body.
//
// TWO FRAMES ARE ALIVE DURING A SWAP. Every consequence of that is load-bearing:
//   - Messages are attributed to the frame that sent them by comparing
//     e.source to each frame's contentWindow — never assume one contentWindow.
//   - `data-app-id` is set on the VISIBLE frame only, so useNavigation's
//     `iframe[data-app-id="…"]` selector resolves the frame the user sees.
//   - Nav-sentinel and immersive callbacks route to the VISIBLE frame only.
//   - Frames render in a version-deterministic DOM order so React never
//     reparents a survivor (a sandboxed-iframe reparent = reload = the module
//     we just loaded is thrown away).
//
// The app token is cached via the query layer so navigating away from the
// canvas and back doesn't fetch a fresh token, which previously cycled the
// iframe `key` and triggered a full app reload (~1–3s of visible jank). Tokens
// are short-lived but stable across React remounts — a 5-minute staleTime is
// well within the server-side validity window. The token is app-scoped (keyed
// by appId server-side), so it is identical for both buffered versions.
const AppCanvas = forwardRef(function AppCanvas({
  appId, version = 0, storageGeneration = null, appName, appSlug, themeColor,
  offlineCapable = false,
  capabilityContract = null,
  subscribeManagedAppEvents = null,
  // The shell's applied presentation for this app: full-bleed immersive,
  // status-bar-preserving chrome collapse, or null. One value keeps safe-area
  // forwarding and the runtime echo from observing contradictory booleans.
  immersiveMode = null,
  supportsImmersiveMenu = false,
  // Whether this app owns the focused pane. Shell's immersive holder is GLOBAL
  //     last-writer-wins, so immersive intent may only be forwarded/replayed
  //     while this canvas is active; otherwise a hidden cached app (or its
  //     freshly-promoted rebuild) steals chrome/insets from the app on screen.
  // Defaults true so any caller that omits it keeps apps un-paused (back-compat).
  active = true,
  // Whether this app is the active tab of any painted pane. An app visible in a
  // background split still runs and can install nested-view sentinels. `visible`
  // gates navigation and capabilities, while `active`
  // (the FOCUSED pane's app) stays focused-pane-only and continues to gate
  // safe-area insets + the immersive holder (global last-writer-wins). Defaults
  // to `active` so a single-pane caller (where visible === focused) is unchanged.
  visible = active,
  // The frame's foreground signal normally follows its logical pane visibility.
  // A shell-owned visual handoff may keep the already-painted frame foreground
  // for a few frames after its pane became inactive, without reviving app
  // navigation or capabilities.
  frameVisible = visible,
  // Whether the live frame may receive direct interaction. This differs from
  // `visible` while the shell drawer is open: each pane remains painted behind
  // the scrim, but compositor momentum inside its iframe must be cancelled so
  // background content cannot keep coasting beneath the drawer.
  interactive = visible,
  // The modal drawer is opening or open over this frame. It stays painted and
  // honestly not hidden, but app-frame.html holds its sound and animation
  // frames, the same as leaving does.
  covered = false,
  // The host has no system back gesture of its own and this frame's left edge
  // is the screen's, so the runtime turns an edge swipe into Back
  // (edgeSwipeBack.js). No host sets it yet: see hostEdgeSwipeBack.
  edgeSwipeBack = false,
  // Whether this canvas is the owner's own shell (never a shared browser or a
  // chat block): only there does it ask its app's key requests over it
  // (AppKeyRequestCard), show another chat's request for the owner to
  // answer (`chat.owner-requests.answer`, OwnerRequestAnswerSheet) and open
  // the controls for the app's own models (AppModelControls).
  ownerShell = false,
  // `(chatId)`: in the owner's shell, a chat's saved composer draft changed
  // (OwnerRequestAnswerSheet), for a copy of that chat the shell keeps open.
  onChatDraftSaved,
  // Whether this canvas's live frame is the app's shell navigation target:
  // `data-app-id` (below) and the app's saved shell location. An embedded
  // transcript view of the same app neither restores nor overwrites that place.
  navigationTarget = true,
  pendingIntent = null,
  // Optional transcript block session (see 6b above).
  ownerOpened = false, blockSession = null, blockEvent = null, blockRefresh = null, onBlockState, onBlockCapability,
  shellShortcuts = null,
  onNavPush, onNavPop, onNavReset, onNavForwardResult,
  // Opens where credits are bought, for a Pay sheet the balance can't cover.
  onAddCredits,
  onAppFocus, onImmersive, onIntentDelivered, onAppError, onFrameError, onHostRequest,
  onMediaSession, onShellShortcut,
}, hostRef) {
  // Before app code can play: app frames cannot set the page's audio session.
  useLayoutEffect(() => acquireAudioSession('playback'), [])

  const queryClient = useQueryClient()
  const [serviceSurface, setServiceSurface] = useState(null)
  const [cameraPreview, setCameraPreview] = useState(null)
  const [callIndicator, setCallIndicator] = useState(null)
  const [pendingFileExport, setPendingFileExport] = useState(null)
  const pendingFileExportRef = useRef(null)
  const [pendingOwnerGrant, setPendingOwnerGrant] = useState(null)
  const pendingOwnerGrantRef = useRef(null)
  const [pendingModelControls, setPendingModelControls] = useState(null)
  const pendingModelControlsRef = useRef(null)
  // Another chat's request the owner is answering over this app:
  // {chatId, chatTitle, request, stale, suggested, finish}.
  const [pendingOwnerAnswer, setPendingOwnerAnswer] = useState(null)
  // Whether any pane of this shell holds the one answer sheet, from the app's
  // ask (before the chat is read and the sheet loads) until it settles. The
  // sheet is modal to the whole document, so this pane's payment waits too.
  const ownerAnswerHeld = useSyncExternalStore(documentAnswerSlot.subscribe, documentAnswerSlot.held)
  const ownerShellRef = useRef(ownerShell)
  ownerShellRef.current = ownerShell
  // A charge waiting for the owner's Pay (see AppCreditsPaymentDialog). Only
  // an app whose contract may spend credits can raise one, so no other app's
  // opening reads the waiting payments.
  const paymentsQuery = appQueries.creditsPayments.useQuery(appId, {
    enabled: paysWithCredits(capabilityContract),
    visible,
  })
  const waitingPayment = paymentsQuery.data?.payments?.[0] || null
  const [paymentBusy, setPaymentBusy] = useState(false)
  const [paymentError, setPaymentError] = useState('')
  // A payment that is no longer waiting when the owner answers (it lapsed, or
  // another device answered it) leaves the waiting list at once, so the reason
  // is kept here until the owner closes it.
  const [paymentRefusal, setPaymentRefusal] = useState(null)
  const shownPayment = paymentRefusal?.payment || waitingPayment
  async function answerPayment(pay) {
    const payment = waitingPayment
    if (!payment) return
    setPaymentBusy(true)
    setPaymentError('')
    try {
      const res = await api.apps.answerPayment(appId, payment.id, pay)
      if (res.ok) {
        // Answered: its sheet leaves now, before Pay re-arms for a second press.
        appQueries.creditsPayments.remove(queryClient, appId, payment.id)
      } else if (res.status === 409) {
        const body = await res.json().catch(() => ({}))
        appQueries.creditsPayments.remove(queryClient, appId, payment.id)
        setPaymentRefusal({ payment, ...answerRefusalSheet(body) })
      } else {
        setPaymentError('That could not be saved. Try again.')
      }
    } catch {
      setPaymentError('That could not be saved. Try again.')
    } finally {
      setPaymentBusy(false)
      void appQueries.creditsPayments.invalidate(queryClient, appId)
    }
  }
  const canvasWrapRef = useRef(null)
  // media.call paints video tiles here imperatively, so per-frame tile moves
  // never re-render this component.
  const callLayerRef = useRef(null)
  const serviceRequestRef = useRef(0)
  const serviceFrameRef = useRef(null)
  // Fresh app tokens are persisted for their remaining short lifetime so a
  // fully cached app can cold-boot offline. The cache is app-id scoped and JWT
  // claims are checked on read; the long-lived owner token never enters a frame.
  // A Store app is dormant until the owner has accepted what it asks for. Ask
  // first; mint the token only once nothing is pending. Offline (paused) the
  // check is skipped so a fully cached app still opens from its cached token.
  const consentQuery = appQueries.consent.useQuery(appId)
  const consentRequired = consentQuery.data?.status === 'required'
  const consentReady = consentQuery.status !== 'pending' || consentQuery.fetchStatus === 'paused'
  const {
    data: appToken,
    error: appTokenError,
    isFetching: appTokenFetching,
    refetch: refetchAppToken,
  } = appQueries.token.useQuery(appId, { enabled: consentReady && !consentRequired })
  // Real reachability (probes /api/health), NOT navigator.onLine — which reads
  // a stale "true" on a COLD offline reopen (close the PWA offline, reopen,
  // open an app from the drawer): the SW serves the shell from cache so the
  // browser never makes a real network attempt to update the flag.
  const reachabilityPhase = useReachabilityPhase()
  const online = reachabilityPhase !== ReachabilityPhase.OFFLINE
  // Token choice, gated ONLY on real reachability:
  //   • online  → wait for the app-scoped token; NEVER substitute the owner
  //     JWT (keeps the long-lived owner JWT out of the module URL/history).
  //     We deliberately do NOT fall back on the token query's error state: a
  //     transient server error while ONLINE must not leak the owner JWT, and
  //     React Query pauses the query offline so its error is unreliable there.
  //   • offline → use a still-valid cached token for this exact app.
  // The old gate used navigator.onLine, which on a cold offline reopen left
  // `token` undefined → the `if (!token)` branch rendered blank below despite
  // the app being fully cached. See lib/appToken.js for the full rationale and
  // the on-device-confirmed flap bug the latch fixes.
  // Expiry is an online authorization boundary, not an offline cache boundary.
  // The cached module key excludes the token and reconnect mints a fresh one;
  // keeping the expired scoped token offline preserves the installation nonce
  // without ever falling back to the long-lived owner credential.
  const cachedAppToken = readCachedAppToken(
    appId,
    undefined,
    Date.now(),
    { allowExpired: !online },
  )
  const liveToken = liveAppToken(appToken, online, cachedAppToken)

  useEffect(() => {
    if (appToken) cacheAppToken(appId, appToken)
  }, [appId, appToken])

  // Latch the token so an `online` oscillation (stale navigator.onLine on
  // Android PWAs) can't revoke a token we already resolved and unmount the live
  // iframe. The latch lives at MODULE scope keyed by appId+version (not a
  // useRef) so it survives an AppCanvas REMOUNT during the flap — the on-device
  // log showed the token dropping to NONE-blank after mount, i.e. the component
  // remounted and a useRef would have reset. Synchronous read/write, so no
  // effect-timing window leaks a stale latch across an app switch.
  //
  // Double-buffering keeps two versions of the SAME app alive, but the token is
  // app-scoped (identical for both), so we resolve it ONCE — keyed on the newest
  // requested `version` (the prop), exactly as the single-iframe code did. That
  // means the latch tracks the INCOMING version continuously through the swap
  // window, so the frame we promote already has its token latched (no gap at the
  // instant of promotion). resolveLatchedToken's "drop older versions of the
  // same app" step harmlessly forgets the outgoing version's latch — that frame
  // is already initialized and about to unmount — and because we never resolve
  // for two versions in one render, the two live frames can never fight over the
  // latch. See lib/appToken.js.
  const token = resolveLatchedToken(appId, version, liveToken, appToken)
  const tokenStartupState = appTokenStartupState(
    token,
    reachabilityPhase,
    Boolean(appTokenError),
  )
  const hostTokenRef = useRef(token)
  hostTokenRef.current = token

  // AppCanvas was passive (enabled: false) — relied on Shell's
  // useTheme to write the cache. After ticket 047, AppCanvas owns
  // its own fetch on cache miss so deep-link arrival (or query
  // eviction) does not wedge sendInit forever waiting for a
  // populate that never comes.
  const { data: theme } = useQuery({
    queryKey: themeQueries.keys.all,
    queryFn: themeQueries.fetch,
  })

  // ── Double-buffered version swap ─────────────────────────────────
  // The pure state machine (lib/previewSwapState.js) decides which frames must
  // exist: the live (visible) frame, plus a hidden incoming frame during a swap.
  // It never touches the DOM — this component maps its state onto iframes below.
  const [swap, dispatchSwap] = useReducer(reduceSwap, version, initSwapState)
  const frameRev =
    (typeof document !== 'undefined' &&
      document.querySelector('meta[name="mobius-frame-rev"]')?.content) || ''

  // version -> HTMLIFrameElement for every currently-mounted frame (one, or two
  // during a swap). Message routing and targeted posts look frames up here BY
  // VERSION — a Map, not a single ref, because two iframes are alive during the
  // swap window and each must be addressable independently.
  const framesRef = useRef(new Map())
  // At most one short-lived external account-link result may be routed to this
  // app canvas. The registration binds the result to an exact mounted frame;
  // it is retired on unregister, timeout, document removal, reload, or unmount.
  const accountLinkRef = useRef(null)
  function clearAccountLinkRegistration(expected = null) {
    const current = accountLinkRef.current
    if (!current || (expected && current !== expected)) return
    clearTimeout(current.timeoutId)
    accountLinkRef.current = null
  }
  // Playback remains inside the app frame. This map only binds the shell's
  // small metadata/control surface to the exact document that owns it.
  const frameMediaSessionRef = useRef(new Map())
  const onMediaSessionRef = useRef(onMediaSession)
  onMediaSessionRef.current = onMediaSession
  function retireFrameMediaSession(v) {
    const sessionId = frameMediaSessionRef.current.get(v)
    if (!sessionId) return
    frameMediaSessionRef.current.delete(v)
    onMediaSessionRef.current?.(appId, { event: 'close', sessionId })
  }
  // Message attribution lives in one intentionally stable listener below, so
  // keep the current one-shot intent in a ref rather than re-registering that
  // listener on every deep link. The nonce prevents a late acknowledgement for
  // an older destination from uncovering a newer handoff.
  const pendingIntentRef = useRef(pendingIntent)
  pendingIntentRef.current = pendingIntent
  const blockSessionRef = useRef(blockSession)
  blockSessionRef.current = blockSession
  const onBlockStateRef = useRef(onBlockState)
  onBlockStateRef.current = onBlockState
  const onBlockCapabilityRef = useRef(onBlockCapability)
  onBlockCapabilityRef.current = onBlockCapability
  const blockDocumentsRef = useRef(null)
  blockDocumentsRef.current ??= createBlockDocuments()
  const sentBlockNonceRef = useRef(null)
  const sentBlockRefreshRef = useRef(null)
  const reportedBlockRef = useRef(null)
  const [blockDocumentRevision, setBlockDocumentRevision] = useState(0)
  // Tell the block host about the live document's negotiation once per
  // (generation, support); a new generation is a reset of all prior state.
  function publishBlockCapability(version) {
    const blockDocument = blockDocumentsRef.current.get(version)
    const reported = reportedBlockRef.current
    if (!blockSessionRef.current || !blockDocument || blockDocument.supported == null
        || (reported?.generation === blockDocument.generation && reported.supported === blockDocument.supported)) return
    reportedBlockRef.current = { generation: blockDocument.generation, supported: blockDocument.supported }
    onBlockCapabilityRef.current?.(blockDocument.supported, {
      generation: blockDocument.generation, reset: reported?.generation !== blockDocument.generation })
  }
  const storageHost = useMemo(() => createAppStorageHost({
    appId,
    getCurrentToken: () => hostTokenRef.current,
    getToken: async ({ forceRefresh = false } = {}) => {
      if (!forceRefresh) return hostTokenRef.current
      return queryClient.fetchQuery({
        queryKey: appQueries.token.key(appId),
        queryFn: () => appQueries.token.fetch(appId),
        staleTime: 0,
      })
    },
    tokenIdentity: appTokenIdentity,
    async createStorage(options) {
      const runtime = await import(/* @vite-ignore */ MOBIUS_RUNTIME_URL)
      return runtime.makeStorage({ ...options, isOnline: getOnlineSnapshot })
    },
    send(source, message) {
      if (!source?.postMessage) return false
      source.postMessage(message, '*')
      return true
    },
    onDeadLetter(payload) {
      for (const frame of framesRef.current.values()) {
        try {
          frame?.contentWindow?.postMessage({
            type: 'moebius:storage-dead-letter', payload,
          }, '*')
        } catch { /* frame disappeared during delivery */ }
      }
    },
    onConflict(payload) {
      for (const frame of framesRef.current.values()) {
        try {
          frame?.contentWindow?.postMessage({
            type: 'moebius:storage-conflict', payload,
          }, '*')
        } catch { /* frame disappeared during delivery */ }
      }
      // Posting is notification, not durable recovery. The frame runtime
      // acknowledges through the scoped storage bridge only after an app
      // listener has completed its recovery work.
      return false
    },
  }), [appId, queryClient])
  const storageHostRef = useRef(storageHost)
  storageHostRef.current = storageHost
  // Versions whose iframe has fired its document `load` event — i.e. its message
  // listener is live and it can receive frame-init/theme/insets. Per frame,
  // because the two buffered frames finish loading independently.
  const loadedDocsRef = useRef(new Set())
  // Bind each frame to the app row that supplied its version, not the independently
  // refreshed token. Each document also keeps its pre-promotion report.
  const frameNavRef = useRef(new Map())
  // version -> last immersive request ({ value, mode }) that frame declared.
  // Recorded for every frame, including a hidden incoming one whose real-time post
  // is withheld (only the visible frame drives chrome live). On a swap we replay
  // the promoted frame's recorded intent so an immersive game stays immersive
  // across a rebuild without a chrome flash.
  const frameImmersiveRef = useRef(new Map())
  // The runtime's immersive.set() is optimistic, so every request needs an
  // answer even when the verdict does not change (a held request while panes
  // share the screen). Counting requests re-runs the state echo
  // (useImmersiveStateEcho below).
  const [immersiveRequestCount, setImmersiveRequestCount] = useState(0)
  // Decides which recorded requests reach Shell live or on a lifecycle
  // transition; see createImmersiveLifecycle for the one-visit rules.
  const immersiveLifecycleRef = useRef(null)
  if (!immersiveLifecycleRef.current) immersiveLifecycleRef.current = createImmersiveLifecycle()
  // A STABLE callback-ref per version. React only invokes a callback ref when
  // its identity changes, so caching one per version means a frame's ref never
  // churns across re-renders (a churning ref would delete+re-add the Map entry
  // and could mis-route a message that arrived in that window). The closure
  // captures its own version, so unmount (el === null) prunes exactly that frame.
  const refCbCacheRef = useRef(new Map())
  function frameRefCb(v) {
    const cache = refCbCacheRef.current
    let cb = cache.get(v)
    if (!cb) {
      const instanceId = storageGeneration
      cb = (el) => {
        if (el) {
          framesRef.current.set(v, el)
          frameNavRef.current.set(v, { instanceId })
        } else {
          // AppCanvas can temporarily render a service/loading surface without
          // unmounting itself. Ref removal is the exhaustive boundary for the
          // exact live document, including those non-component teardown paths.
          const detachedSource = framesRef.current.get(v)?.contentWindow
          const pendingExport = pendingFileExportRef.current
          if (pendingExport?.source === detachedSource) {
            finishFileExport(pendingExport, { cancelled: true })
          }
          if (pendingOwnerGrantRef.current?.source === detachedSource) cancelOwnerGrant()
          if (pendingModelControlsRef.current?.source === detachedSource) closeModelControls({ cancelled: true })
          capabilityHostRef.current?.detachSource?.(
            detachedSource,
          )
          storageHostRef.current.detachSource(detachedSource)
          if (accountLinkRef.current?.source === detachedSource) {
            clearAccountLinkRegistration()
          }
          retireFrameMediaSession(v)
          // A service-surface takeover can remove the live iframe without
          // unmounting AppCanvas or advancing the buffered version. Retire its
          // host sentinels at this exhaustive document-removal boundary too.
          if (v === liveVersionRef.current) onNavReset?.(appId)
          // The page's immersive request ends with it too: a kept compact menu
          // would otherwise hide the Möbius bar over a panel with no header.
          if (v === liveVersionRef.current) onImmersive?.(appId, false)
          framesRef.current.delete(v)
          loadedDocsRef.current.delete(v)
          frameNavRef.current.delete(v)
          frameImmersiveRef.current.delete(v)
          blockDocumentsRef.current.delete(v)
          setKeySpotsByVersion(current => forgetKeySpots(current, v))
          cache.delete(v)
        }
      }
      cache.set(v, cb)
    }
    return cb
  }

  // The VISIBLE frame's version (and this canvas's active verdict), mirrored
  // into refs so the long-lived message listener (registered once,
  // deliberately minimal deps) can gate visible-frame-only concerns — nav
  // sentinels and immersive — without going stale. Assigned during render:
  // idempotent, no side effect.
  const liveVersionRef = useRef(swap.liveVersion)
  liveVersionRef.current = swap.liveVersion

  // Spots each frame marked for its key requests (runtime/keySpots.js), by
  // frame version and the exact document that marked them (recordKeySpot): a
  // frame reports a spot once and again only when it moves, so an incoming
  // frame's spots are kept for when it is promoted. Only the live frame's are
  // drawn (AppKeyRequestCard), and a promotion forgets the rest; a reload or
  // a removed frame forgets that frame's (handleFrameLoad, frameRefCb). A
  // withdrawn spot is kept with a null rect, so the frame's claim on its key
  // outlives the element (the owner moved to another page).
  const [keySpotsByVersion, setKeySpotsByVersion] = useState(() => new Map())
  const postToFrameRef = useRef(null)
  useEffect(() => {
    setKeySpotsByVersion(current => (current.size === 0 || (current.size === 1 && current.has(swap.liveVersion))
      ? current
      : new Map(current.has(swap.liveVersion) ? [[swap.liveVersion, current.get(swap.liveVersion)]] : [])))
  }, [swap.liveVersion])
  const liveKeySpots = useMemo(
    () => liveKeySpotsOf(keySpotsByVersion, swap.liveVersion),
    [keySpotsByVersion, swap.liveVersion],
  )
  // A card's height and reveal messages go to the document that marked its
  // spot, and to nothing once that document is gone or reloaded: a successor
  // numbers its spots from spot-1 too.
  const postToKeySpot = useCallback((spot, message) => {
    if (blockDocumentsRef.current.get(spot.version)?.generation !== spot.generation) return
    postToFrameRef.current?.(spot.version, { ...message, id: spot.id })
  }, [])
  const activeRef = useRef(active)
  activeRef.current = active
  const interactiveRef = useRef(interactive)
  interactiveRef.current = interactive
  const visibleRef = useRef(visible)
  visibleRef.current = visible
  const navigationTargetRef = useRef(navigationTarget)
  navigationTargetRef.current = navigationTarget
  const frameVisibleRef = useRef(frameVisible)
  frameVisibleRef.current = frameVisible
  // Assigned once sendVisibility is declared; the message handler calls it by
  // ref so it never enters that effect's dependency list.
  const resyncBackgroundPlaybackRef = useRef(() => {})
  function finishFileExport(request, result) {
    finishAppFileExport({ request, pendingRef: pendingFileExportRef, setPending: setPendingFileExport, result })
  }
  function cancelFileExport() {
    const request = pendingFileExportRef.current
    if (request) finishFileExport(request, { cancelled: true })
  }
  function confirmFileExport() {
    return confirmAppFileExport({ pendingRef: pendingFileExportRef,
      setPending: setPendingFileExport, appId,
      getVisible: () => visibleRef.current,
      getLiveVersion: () => liveVersionRef.current,
      getSourceVersion: source => attributedFrameVersion(framesRef.current, source),
      getToken: () => hostTokenRef.current })
  }
  function cancelOwnerGrant() {
    closeAppOwnerGrant({ pendingRef: pendingOwnerGrantRef, setPending: setPendingOwnerGrant })
  }
  function closeModelControls(result = { ok: true }) {
    finishAppModelControls({ pendingRef: pendingModelControlsRef, setPending: setPendingModelControls, result })
  }
  function reviewOwnerGrant() {
    void reviewAppOwnerGrant({ pendingRef: pendingOwnerGrantRef, setPending: setPendingOwnerGrant })
  }
  function confirmOwnerGrant() {
    return confirmAppOwnerGrant({ pendingRef: pendingOwnerGrantRef, setPending: setPendingOwnerGrant,
      appId, visible: visibleRef.current, liveVersion: liveVersionRef.current, frames: framesRef.current })
  }
  const capabilityContractRef = useRef(capabilityContract)
  capabilityContractRef.current = capabilityContract
  const shellShortcutsRef = useRef(Array.isArray(shellShortcuts) ? shellShortcuts : [])
  shellShortcutsRef.current = Array.isArray(shellShortcuts) ? shellShortcuts : []
  const onShellShortcutRef = useRef(onShellShortcut)
  onShellShortcutRef.current = onShellShortcut
  const capabilityHostRef = useRef(null)
  if (!capabilityHostRef.current) {
    capabilityHostRef.current = createCapabilityHost({
      providers: builtInCapabilityProviders({
        deviceAssets: { appId },
        deviceStorage: {
          appId,
          getIdentity: () => appTokenIdentity(hostTokenRef.current),
        },
        camera: {
          onPreview(next) {
            if (!next) {
              setCameraPreview(null)
              return
            }
            const bounds = canvasWrapRef.current?.getBoundingClientRect?.()
            const rect = clampCameraPreviewRect(next.rect, bounds)
            setCameraPreview(rect ? { ...next, rect } : null)
          },
        },
        call: {
          createSurface: () => createCallTileLayer({
            getContainer: () => callLayerRef.current,
          }),
          onIndicator: setCallIndicator,
        },
        screenControl: { appId },
        ownerRequestAnswer: {
          isOwnerShell: () => ownerShellRef.current,
          readChat: async chatId => {
            const response = await api.chats.detail(chatId, { limit: 1, compact: true })
            // Not the owner's to read, or gone: the same answer to the app.
            if (response.status === 403 || response.status === 404) return null
            return jsonOrThrow(response, 'Chat read failed')
          },
          present(offer, finish) {
            const shown = { ...offer, finish(outcome) {
              setPendingOwnerAnswer(current => (current === shown ? null : current))
              finish(outcome)
            } }
            setPendingOwnerAnswer(shown)
            return () => setPendingOwnerAnswer(current => (current === shown ? null : current))
          },
        },
      }),
      getDeclaration(capability) {
        return capabilityContractRef.current?.runtime?.[capability] || null
      },
      // Every app visible in a workspace pane is live, even when another pane
      // owns keyboard focus. Hidden cached apps and buffered incoming frames
      // remain outside the capability boundary.
      isActive() { return visibleRef.current },
      send(target, message, transfer) {
        try {
          target?.postMessage?.(message, '*', transfer || [])
        } catch {
          target?.postMessage?.(message, '*')
        }
      },
    })
  }
  useEffect(() => {
    capabilityHostRef.current.reconcile()
  }, [capabilityContract])

  useEffect(() => {
    void storageHost.reconcile().catch(() => {})
  }, [storageHost, token])

  useEffect(() => () => { storageHost.destroy() }, [storageHost])

  useEffect(() => {
    if (online) void storageHost.drain().catch(() => {})
  }, [online, storageHost])

  function postToFrame(v, message) {
    // A sandboxed frame without allow-same-origin has an opaque origin, so the
    // browser requires "*" here. Trust is provided by the exact contentWindow
    // checks on replies plus the frame's parent-origin check on receipt.
    framesRef.current.get(v)?.contentWindow?.postMessage(message, '*')
  }
  postToFrameRef.current = postToFrame

  useManagedAppFrameForwarding(framesRef, subscribeManagedAppEvents, capabilityContract)
  useAppActivityFrameForwarding(framesRef, loadedDocsRef, subscribeManagedAppEvents, appId)

  // A host that owns the browser-history cursor may ask the visible app to
  // follow it. Keep exact contentWindow selection here rather than making the
  // host query iframe DOM or gain a generic postMessage escape hatch.
  useImperativeHandle(hostRef, () => ({
    sendNavigation(direction, requestId) {
      const type = direction === 'back'
        ? 'moebius:nav-back'
        : direction === 'forward'
          ? 'moebius:nav-forward'
          : null
      if (!type) return false
      const win = framesRef.current.get(liveVersionRef.current)?.contentWindow
      if (!win) return false
      win.postMessage({
        type,
        ...(typeof requestId === 'string' ? { requestId } : {}),
      }, '*')
      return true
    },
  }), [])

  // Send the init handshake to ONE frame. Idempotent on the frame side — its own
  // `initialized` flag dedups. We deliberately do NOT track sent-state on the
  // parent: a genuine iframe reload (DOM reparenting, browser forced reload)
  // resets the frame's flag but not parent state, and the re-init MUST fire or
  // the frame sits at its 10s loading-timeout. Each buffered frame runs its own
  // handshake.
  function sendInit(v) {
    if (!loadedDocsRef.current.has(v)) return
    if (!token) return
    const win = framesRef.current.get(v)?.contentWindow
    if (!win) return
    // NOTE: do NOT gate on `theme`. Previously this returned early until the
    // theme query resolved, to avoid a one-frame flash from the iframe's
    // fallback theme repainting when `frame-theme` arrives. But offline (cold
    // reopen) the theme query can be slow/undefined, and gating on it meant
    // `frame-init` was never sent → the iframe mounted but its React never
    // booted → it sat on the frame's own "Loading…" spinner until the 10s
    // init-timeout. That spinner-forever (and the slow offline load) is far
    // worse than a brief theme flash. So we send init as soon as the token is
    // ready; the frame applies its fallback theme and a later `frame-theme`
    // message (the effect below + the theme-broadcast effect) repaints it.
    //
    // Send the CURRENTLY-APPLIED shell theme, not the `/api/theme` query result.
    // getEffectiveTheme() reads what the shell already painted onto its own DOM
    // (the `<style id="mobius-theme">` block + data-theme), present even when the
    // theme query is unresolved (cold offline reopen) — whereas `theme?.css` is
    // `undefined` there, and an `undefined` themeCss makes the frame's
    // applyTheme() a no-op so a stale/dark-injected cached frame STAYS dark.
    const eff = getEffectiveTheme()
    win.postMessage(
      {
        type: 'moebius:frame-init',
        waitForNavigationReady: true,
        token,
        themeCss: eff?.css ?? theme?.css,
        bg: eff?.bg ?? theme?.bg,
        storage: readAppFrameStorage(appId, undefined, appSlug),
        capabilityContract,
        blockSession: blockSessionEnvelope(blockSessionRef.current, blockDocumentsRef.current.get(v)?.generation),
        navLocation: appNavLocationStore(navigationTargetRef.current)
          .read(appId, frameNavRef.current.get(v)?.instanceId),
      },
      '*',
    )
  }

  // Keep the swap state machine fed by the `version` prop. On mount this
  // dispatch is a no-op (the reducer was lazily initialised from the same
  // version); it only does work when a recompile bumps the prop.
  useEffect(() => {
    dispatchSwap({ type: 'version', version })
  }, [version])

  // A sandboxed iframe navigation has an opaque destination client and does
  // not reliably seed the shell worker's CacheStorage. Explicitly ask the
  // active worker to warm this exact, versioned frame whenever an app mounts
  // or recompiles. This makes a first online open sufficient for the next
  // offline reload; the module travels separately through the parent broker.
  useEffect(() => {
    // `0` is appFrameVersion's missing-row sentinel while the app list restores;
    // warming it could race the real version and evict the correct cache key.
    if (!appId || version === '0') return
    void requestAppCodeWarm({
      frameUrl: appFrameRequestUrl(appId, version, frameRev),
    })
  }, [appId, version, frameRev])

  // Re-attempt init on every mounted-but-loaded frame when token or theme
  // becomes available. Covers (a) an iframe that finished loading before the
  // token resolved, (b) token resolved before the theme cache populated, and
  // (c) a freshly-mounted incoming frame during a swap. Each frame's own
  // `initialized` flag dedups extras, so depending on identity-churn-prone
  // theme fields is safe.
  useEffect(() => {
    for (const v of framesRef.current.keys()) sendInit(v)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token, appId, appSlug, version, theme?.css, theme?.bg, capabilityContract])

  // Parent-side load timeout for the HIDDEN incoming frame. The frame's own 10s
  // "no init from parent" timeout cannot fire once we deliver init (its
  // `initialized` flag flips true), so a bundle that imports fine but then hangs
  // in render would leave the incoming frame buffered forever. If it doesn't
  // mount within the budget, treat it as a failed swap: discard the incoming and
  // keep the OLD live frame visible (the reducer decides; see incoming-timeout).
  useEffect(() => {
    if (swap.incomingVersion == null) return
    const v = swap.incomingVersion
    // A mounted successor held back by block-session retention is not hung.
    if (blockSessionRef.current && blockDocumentsRef.current.get(v)?.supported != null) return
    const id = setTimeout(() => {
      dispatchSwap({ type: 'incoming-timeout', version: v })
    }, INCOMING_SWAP_TIMEOUT_MS)
    return () => clearTimeout(id)
  }, [swap.incomingVersion, blockDocumentRevision])

  // Single message listener for BOTH buffered frames. Registered once per appId
  // mount (deliberately minimal deps: it reads live state through refs +
  // dispatch, never through render-scope closures, so it never needs
  // re-registering and never goes stale). The `frame-mounted` signal fires AFTER
  // the React component renders inside the iframe — the correct moment to hide
  // the overlay / promote a swap; `iframe.onLoad` alone is too early (document
  // loaded ≠ React rendered).
  useEffect(() => {
    if (!appId) return
    function onMessage(e) {
      // The external completion page talks to the concrete top-level shell,
      // not to the opaque app frame. Consume this before the frame-origin gate,
      // then forward only to the still-mounted document that registered it.
      const registered = accountLinkRef.current
      const completion = accountLinkCompletion(e, registered)
      if (completion) {
        const registeredVersion = attributedFrameVersion(
          framesRef.current,
          registered.source,
        )
        if (
          registeredVersion === registered.frameVersion
          && registeredVersion === liveVersionRef.current
          && identityLinkBrokerAllowed(capabilityContractRef.current)
        ) {
          clearAccountLinkRegistration(registered)
          try { registered.source.postMessage(completion, '*') } catch { /* frame retired */ }
        } else {
          clearAccountLinkRegistration(registered)
        }
        return
      }
      if (e.origin !== 'null' && e.origin !== window.location.origin) return
      const msg = e.data
      if (!msg || typeof msg !== 'object') return
      if (serveAppFileExportRequest({ message: msg, source: e.source,
        frames: framesRef.current, liveVersion: liveVersionRef.current,
        visible: visibleRef.current, pendingRef: pendingFileExportRef,
        setPending: setPendingFileExport, appId })) return
      if (serveAppOwnerGrantRequest({ message: msg, source: e.source,
        frames: framesRef.current, liveVersion: liveVersionRef.current,
        visible: visibleRef.current, pendingRef: pendingOwnerGrantRef,
        setPending: setPendingOwnerGrant, appId })) return
      if (serveAppModelControlsRequest({ message: msg, source: e.source,
        frames: framesRef.current, liveVersion: liveVersionRef.current,
        visible: visibleRef.current, ownerShell: ownerShellRef.current,
        providesModels: Boolean(capabilityContractRef.current?.model_provider),
        pendingRef: pendingModelControlsRef, setPending: setPendingModelControls })) return
      // ATTRIBUTE the message to the exact frame that sent it. Two frames are
      // alive during a swap, so we must NOT assume a single contentWindow —
      // compare e.source to each mounted frame's window and recover its version.
      const srcVersion = attributedFrameVersion(framesRef.current, e.source)
      if (srcVersion == null) return   // not one of our frames (stale/unknown)

      if (msg.type === 'moebius:app-block-state') {
        forwardBlockState({ message: msg, session: blockSessionRef.current,
          document: blockDocumentsRef.current.get(srcVersion), isLive: srcVersion === liveVersionRef.current,
          onState: onBlockStateRef.current })
        return
      }

      if (msg.type === 'moebius:module-request') {
        serveModuleRequest({
          message: msg, source: e.source, appId, frameVersion: srcVersion,
          token: hostTokenRef.current, moduleUrl: api.apps.moduleUrl(appId),
        })
        return
      }

      if (msg.type === 'moebius:storage-rpc') {
        serveStorageRpc({
          message: msg, source: e.source, host: storageHostRef.current,
        })
        return
      }

      if (applyVirtualStorageMutation(appId, msg, (key, value) => {
        window.dispatchEvent(new CustomEvent('mobius:shared-storage', {
          detail: { key, value },
        }))
      })) return

      // frame-mounted: the reducer routes it — promotion if it's the incoming
      // frame, first-load settle if it's the live frame, ignored if stale.
      if (msg.type === 'moebius:frame-mounted' && String(msg.appId) === String(appId)) {
        // A session canvas trusts only the report of the document it loaded last.
        if (blockSessionRef.current && !blockDocumentsRef.current.mounted(srcVersion, msg)) return
        const nav = frameNavRef.current.get(srcVersion)
        if (nav) nav.mounted = true
        if (blockSessionRef.current) {
          setBlockDocumentRevision(value => value + 1)
          if (srcVersion === liveVersionRef.current) publishBlockCapability(srcVersion)
          // The outgoing document may still own an active or unknown
          // operation; a successor cannot take that over just by mounting.
          else if (blockSessionRef.current?.retain) return
        }
        dispatchSwap({ type: 'frame-mounted', version: srcVersion })
        return
      }
      // frame-error: a TERMINAL load failure (bad import, no token, no default
      // export, init timeout). If it's the HIDDEN incoming frame, the reducer
      // discards it and keeps the OLD working frame visible — the owner is never
      // stranded on a broken swap. If it's the first-load frame (nothing working
      // to fall back to), the reducer hides the overlay so the frame's own error
      // panel becomes visible (existing behaviour).
      if (msg.type === 'moebius:frame-error' && String(msg.appId) === String(appId)) {
        dispatchSwap({ type: 'frame-error', version: srcVersion })
        if (srcVersion === liveVersionRef.current) onFrameError?.()
        return
      }
      // Token-expiry recovery. The parent-side module broker can read a 401/403
      // directly and returns a typed failure to the frame, which posts this
      // instead of showing a permanent error panel. We invalidate the app-token
      // query so React Query refetches a fresh token; sendInit then fires on the
      // next token change and the frame re-receives frame-init.
      // The token is app-scoped (shared by both buffered versions), so a single
      // invalidate serves whichever frame reported the expiry. The frame resets
      // its own `initialized` flag before posting, so it accepts the follow-up.
      if (msg.type === 'moebius:token-expired' && String(msg.appId) === String(appId)) {
        appQueries.token.invalidate(queryClient, appId)
        return
      }

      // App-runtime crash report. Source attribution decides its fate right
      // here — the single, local place that knows which frame is hidden.
      // Forward ONLY the LIVE frame's crash up to the shell (onAppError);
      // SWALLOW a hidden, not-yet-promoted incoming frame's. A failed
      // double-buffer swap is usually a broken build (that is WHY it failed),
      // and the swap state machine already keeps the old working frame live —
      // so a hidden frame must not plant a crash-report draft or yank the view
      // to a chat while the owner's visible preview still works. This replaces
      // the module-global incomingFrames WeakSet that coupled AppCanvas and
      // Shell for exactly this guard.
      if (msg.type === 'moebius:app-error' && String(msg.appId) === String(appId)) {
        if (srcVersion === liveVersionRef.current) {
          onAppError?.(appId, msg.error, msg.chatId)
        }
        return
      }

      if (msg.type === 'moebius:key-spot') {
        const spot = keySpotFromMessage(msg)
        // App code runs only after this document's frame-init, which its
        // load sends, so a loaded document is the one that marked the spot.
        const generation = blockDocumentsRef.current.get(srcVersion)?.generation
        if (!spot || generation == null) return
        // A withdrawn spot stays as the frame's claim on its key (rect
        // null): its request then waits for the page to show a spot again
        // instead of opening the dialog (placeAppKeyRequests).
        setKeySpotsByVersion(current => recordKeySpot(current, srcVersion, generation, spot))
        return
      }

      // Immersive intent. Record it for EVERY frame, including a hidden
      // incoming one, so the replay effect can apply the live frame's intent
      // on promotion. createImmersiveLifecycle decides what is forwarded now:
      // taking the screen needs the live frame of the active canvas, while a
      // hidden live frame may still declare a compact menu or withdraw.
      // Forward with THIS canvas's appId, not msg.appId: the source check
      // already proved identity, and trusting the payload would let any frame
      // toggle immersive for a different app. `=== true` keeps the wire
      // contract strictly boolean (truthy garbage reads as a release, the
      // safe direction).
      if (msg.type === 'moebius:immersive' || msg.type === 'moebius:immersive-menu') {
        const menu = msg.type === 'moebius:immersive-menu'
        if (menu && !supportsImmersiveMenu) return
        const value = msg.value === true
        // A separate opt-in message means an older host ignores a menu request
        // instead of interpreting it as ordinary bar collapse or full bleed.
        const mode = menu ? 'menu' : msg.mode === 'bar' ? 'bar' : 'full'
        frameImmersiveRef.current.set(srcVersion, { value, mode })
        setImmersiveRequestCount(count => count + 1)
        if (immersiveLifecycleRef.current.frameRequested({
          version: srcVersion,
          liveVersion: liveVersionRef.current,
          active: activeRef.current,
          frameVisible: frameVisibleRef.current,
          value,
          mode,
        })) {
          onImmersive?.(appId, value, mode)
        }
        return
      }

      // Reports become authoritative only after mounting and promotion. Bind
      // writes to this document's init, never a token rotated while it runs.
      if (msg.type === 'moebius:nav-location') {
        const nav = frameNavRef.current.get(srcVersion)
        if (!nav) return
        const location = validNavLocationText(msg.location)
        if (msg.location !== null && location === null) return
        if (srcVersion === liveVersionRef.current && nav.mounted) {
          appNavLocationStore(navigationTargetRef.current).write(appId, nav.instanceId, location)
          // A live report can arrive before the promotion effect flushes.
          delete nav.location
        } else {
          nav.location = location
        }
        return
      }

      // Everything below is a concern of the VISIBLE frame only. Ignore it from
      // a hidden incoming frame: it isn't interactive and shouldn't emit these,
      // but a mount-time nav-push must never install a shell history sentinel for
      // a frame the user cannot see (the sentinel would belong to the wrong
      // browsing context). Route acks back to the source frame via e.source
      // directly — it is the verified sender window.
      if (srcVersion !== liveVersionRef.current) return

      if (msg.type === 'moebius:clipboard-write') {
        if (!visibleRef.current) return
        serveClipboardWrite({
          message: msg,
          source: e.source,
          writeText: writeClipboardText,
        })
        return
      }

      if (msg.type === 'moebius:account-link-register') {
        if (!visibleRef.current || !identityLinkBrokerAllowed(capabilityContractRef.current)) {
          return
        }
        const parsed = accountLinkRegistration(msg)
        if (!parsed) return
        clearAccountLinkRegistration()
        const registration = {
          ...parsed,
          source: e.source,
          frameVersion: srcVersion,
          timeoutId: null,
        }
        registration.timeoutId = setTimeout(() => {
          clearAccountLinkRegistration(registration)
        }, Math.max(0, registration.deadline - Date.now()))
        accountLinkRef.current = registration
        try {
          e.source.postMessage({
            type: 'moebius:account-link-registered',
            state: registration.state,
          }, '*')
        } catch {
          clearAccountLinkRegistration(registration)
        }
        return
      }

      if (msg.type === 'moebius:account-link-unregister') {
        const registration = accountLinkRef.current
        if (
          registration?.source === e.source
          && accountLinkUnregistration(msg, registration)
        ) {
          clearAccountLinkRegistration(registration)
        }
        return
      }

      // App-owned playback may continue while its warm frame is hidden, so its
      // drawer control surface is live-frame-scoped rather than visibility-
      // scoped. Only small metadata/state crosses this boundary; the frame
      // keeps the audio graph, buffers, and native Media Session integration.
      const mediaEvent = appMediaSessionEvent(msg)
      if (mediaEvent) {
        const currentSessionId = frameMediaSessionRef.current.get(srcVersion)
        if (mediaEvent.event === 'close') {
          if (currentSessionId !== mediaEvent.sessionId) return
          frameMediaSessionRef.current.delete(srcVersion)
          // backgroundPlayback just flipped true -> false; re-send the
          // visibility verdict so a hidden frame drops its exemption now.
          resyncBackgroundPlaybackRef.current(srcVersion)
          onMediaSessionRef.current?.(appId, mediaEvent)
          return
        }
        if (mediaEvent.event === 'update' && currentSessionId !== mediaEvent.sessionId) return
        const hadSession = frameMediaSessionRef.current.has(srcVersion)
        frameMediaSessionRef.current.set(srcVersion, mediaEvent.sessionId)
        // A session that opens while the frame is hidden flips backgroundPlayback
        // false -> true; re-send so the frame exempts its deliberate playback
        // instead of staying held until the next show/hide.
        if (!hadSession) resyncBackgroundPlaybackRef.current(srcVersion)
        const source = e.source
        onMediaSessionRef.current?.(appId, mediaEvent, (action) => {
          if (!['play', 'pause', 'stop', 'cycle-speed'].includes(action)) return false
          try {
            source?.postMessage({
              type: 'moebius:media-control',
              sessionId: mediaEvent.sessionId,
              action,
            }, '*')
            return true
          } catch {
            return false
          }
        })
        return
      }

      if (msg.type === 'moebius:app-intent-applied') {
        const pending = pendingIntentRef.current
        if (!pending || msg.nonce !== pending.nonce) return
        onIntentDelivered?.(appId, pending)
        return
      }

      if (msg.type === 'moebius:frame-focus') {
        onAppFocus?.(appId)
        return
      }

      if (msg.type === 'moebius:shell-shortcut') {
        if (srcVersion !== liveVersionRef.current
            || !activeRef.current || !visibleRef.current || !interactiveRef.current) return
        const actionId = attributedShellShortcutAction(msg, shellShortcutsRef.current)
        if (actionId) onShellShortcutRef.current?.(actionId)
        return
      }

      // Navigation outside the app belongs to its trusted host. Keep source
      // attribution and wire-format narrowing here, beside every other frame
      // request, so no host needs to rediscover iframe identity.
      const hostRequest = appHostRequest(msg)
      if (hostRequest) {
        const responseTarget = e.source
        const responseOrigin = e.origin === 'null' ? '*' : e.origin
        const respond = (payload) => {
          try { responseTarget?.postMessage(payload, responseOrigin) } catch { /* retired frame */ }
        }
        const responseType = hostRequest.type === 'moebius:chat-control'
          ? 'moebius:chat-control-result'
          : hostRequest.type === 'moebius:open-chat' ? 'moebius:open-chat-result'
          : 'moebius:projects-result'
        const fallbackError = hostRequest.type === 'moebius:chat-control'
          ? 'Chat control failed.'
          : hostRequest.type === 'moebius:open-chat' ? 'Opening the conversation failed.'
          : 'Projects request failed.'
        // A hidden transcript or session document runs without an owner
        // gesture on screen. Ordinary shell apps keep their background reads.
        if (!hostRequestAllowed({ sourceVersion: srcVersion, liveVersion: liveVersionRef.current,
          visible: visibleRef.current,
          transcript: !navigationTargetRef.current || blockSessionRef.current != null })
          || !onHostRequest) {
          if (hostRequest.requestId) {
            respond({ type: responseType, requestId: hostRequest.requestId, ok: false,
              error: 'A hidden app view cannot open or change anything. Open the app and try again.' })
          }
          return
        }
        try {
          const outcome = onHostRequest(appId, hostRequest)
          if (hostRequest.requestId) {
            Promise.resolve(outcome).then(
              result => respond({
                type: responseType,
                requestId: hostRequest.requestId,
                ok: true,
                result: result ?? null,
              }),
              error => respond({
                type: responseType,
                requestId: hostRequest.requestId,
                ok: false,
                error: error?.message || fallbackError,
              }),
            )
          }
        } catch (error) {
          if (hostRequest.requestId) {
            respond({
              type: responseType,
              requestId: hostRequest.requestId,
              ok: false,
              error: error?.message || fallbackError,
            })
          }
        }
        return
      }

      if (capabilityHostRef.current.handle(e.source, msg)) return

      if (msg.type === 'moebius:open-service') {
        const slug = typeof msg.service === 'string' ? msg.service : ''
        // A mini-app may only ask for the same-named installed service. The
        // shell—not the opaque frame—resolves the private configured origin.
        if (!activeRef.current || !slug || slug !== appSlug) return
        const requestId = ++serviceRequestRef.current
        setServiceSurface({ slug, phase: 'checking', url: null, error: null })
        ;(async () => {
          try {
            const surface = await api.services.surface(slug)
            if (serviceRequestRef.current !== requestId) return
            const url = new URL(surface.url)
            const expectedPath = `/services/${encodeURIComponent(slug)}/_mobius/surface`
            if (url.origin === window.location.origin || url.pathname !== expectedPath) {
              throw new Error('Service origin must be separate from Möbius.')
            }
            const correlation = globalThis.crypto?.randomUUID?.()
              || `${Date.now()}-${Math.random().toString(36).slice(2)}`
            setServiceSurface({
              slug, phase: 'loading', url: url.href, origin: url.origin,
              correlation, error: null,
            })
          } catch (error) {
            if (serviceRequestRef.current !== requestId) return
            const message = error?.message || 'Service is unavailable.'
            setServiceSurface({ slug, phase: 'error', url: null, error: message })
            try { e.source?.postMessage({ type: 'moebius:service-error', service: slug, error: message }, '*') } catch {}
          }
        })()
        return
      }

      // Mini-app back-nav protocol (see useNavigation.appNavPush / appNavPop).
      // The app announces nested-view enter/exit; the shell installs a real
      // top-level history sentinel so Android's swipe-back has something to
      // snapshot, and routes back-gestures to the iframe via moebius:nav-back.
      if (msg.type === 'moebius:nav-push') {
        // A cached frame remains mounted while another app/chat/settings is
        // visible. It may retire an entry it already owns, but it must never
        // install a NEW top-level history entry while off-screen. Gate on
        // VISIBLE (active tab of any visible pane), not focused — a background
        // split's app is still interactive (contract §3.3.6). The shell permits
        // background restoration only when it reuses the retired current slot.
        // A host without a history owner (an embedded transcript view)
        // installs no sentinel, so it rejects rather than acknowledges.
        const ok = navPushOutcome({ visible: visibleRef.current, onNavPush, appId, message: msg })
        // Echo the iframe's optional requestId on both ack and reject so the app
        // can correlate when multiple nav-pushes are in flight. Apps that don't
        // pass a requestId get undefined back (backwards compatible).
        const requestId = msg.requestId
        if (ok === 'deferred') {
          e.source.postMessage({ type: 'moebius:nav-push-deferred', requestId }, '*')
        } else if (ok === false) {
          // Cap hit (MAX_APP_SENTINELS) or pushState threw. Tell the app so it
          // can correct its own bookkeeping — otherwise its count drifts above
          // the shell's and the next nav-pop pops a sentinel it never owned,
          // breaking back-nav permanently.
          e.source.postMessage(
            { type: 'moebius:nav-push-rejected', requestId },
            '*',
          )
        } else {
          // Confirm the sentinel is installed so the app can defer opening its
          // nested view until the OS back-gesture preview would snapshot the
          // previous screen. Without this ack the app opens optimistically and
          // may render the nested view before the shell's pushState lands — the
          // BFCache then snapshots the wrong background as the back preview.
          e.source.postMessage(
            { type: 'moebius:nav-push-ack', requestId },
            '*',
          )
        }
      } else if (msg.type === 'moebius:nav-forward-ack') {
        onNavForwardResult?.(appId, msg.requestId, true)
      } else if (msg.type === 'moebius:nav-forward-rejected') {
        onNavForwardResult?.(appId, msg.requestId, false)
      } else if (msg.type === 'moebius:nav-pop') {
        onNavPop?.(appId)
      }
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [
    appId, appSlug, onNavPush, onNavPop, onNavForwardResult,
    onAppFocus, onImmersive, onIntentDelivered, onAppError, onFrameError, onHostRequest,
    queryClient, supportsImmersiveMenu,
  ])

  // The listener above may be refreshed when callback props change. Keep the
  // short-lived registration across those harmless refreshes, but never across
  // an AppCanvas unmount or a different app taking over this component.
  useEffect(() => () => {
    clearAccountLinkRegistration()
  }, [appId])

  // A confirmation belongs to one visible frame. Switching away or promoting
  // a new version cannot leave a stale prompt able to export the old file.
  useLayoutEffect(() => {
    retireStaleAppFileExport({ pendingRef: pendingFileExportRef,
      setPending: setPendingFileExport, appId, visible,
      liveVersion: swap.liveVersion, frames: framesRef.current })
    retireStaleAppOwnerGrant({ pendingRef: pendingOwnerGrantRef,
      setPending: setPendingOwnerGrant, appId, visible,
      liveVersion: swap.liveVersion, frames: framesRef.current })
    retireStaleAppModelControls({ pendingRef: pendingModelControlsRef,
      setPending: setPendingModelControls, visible, liveVersion: swap.liveVersion })
  }, [appId, visible, swap.liveVersion])
  useEffect(() => () => {
    const request = pendingFileExportRef.current
    if (request) finishFileExport(request, { cancelled: true })
    cancelOwnerGrant()
    closeModelControls({ cancelled: true })
  }, [appId])

  // Capabilities belong to a visible workspace pane, not merely the focused
  // pane. Finish/cancel active-frame work before a cached app becomes hidden.
  useLayoutEffect(() => {
    if (visible) return
    capabilityHostRef.current.deactivate()
  }, [visible])

  useEffect(() => () => {
    capabilityHostRef.current.destroy()
  }, [])

  useEffect(() => {
    // A response from the previously mounted app must never replace the new
    // app's canvas with a service surface.
    serviceRequestRef.current += 1
    setServiceSurface(null)
  }, [appId, version])

  useEffect(() => {
    if (serviceSurface?.phase !== 'loading') return
    const onReady = (event) => {
      if (event.source !== serviceFrameRef.current?.contentWindow) return
      if (event.origin !== serviceSurface.origin) return
      const message = event.data || {}
      if (message.type !== 'moebius:service-ready'
          || message.service !== serviceSurface.slug
          || message.correlation !== serviceSurface.correlation) return
      setServiceSurface(current => current?.correlation === serviceSurface.correlation
        ? { ...current, phase: 'ready' } : current)
    }
    window.addEventListener('message', onReady)
    const id = setTimeout(() => {
      setServiceSurface(current => current?.phase === 'loading'
        ? { ...current, phase: 'error', error: 'The service did not finish loading.' }
        : current)
    }, 15000)
    return () => {
      clearTimeout(id)
      window.removeEventListener('message', onReady)
    }
  }, [
    serviceSurface?.phase, serviceSurface?.url, serviceSurface?.origin,
    serviceSurface?.slug, serviceSurface?.correlation,
  ])

  // Two setup keys intentionally coordinate catalog apps. Fan those safe,
  // explicit mutations across mounted opaque frames without exposing their
  // private preference namespaces or the shell's auth storage.
  useEffect(() => {
    function onSharedStorage(e) {
      const { key, value } = e.detail || {}
      if (!isSharedVirtualStorageKey(key)) return
      for (const v of framesRef.current.keys()) {
        postToFrame(v, { type: 'moebius:storage-sync', key, value })
      }
    }
    window.addEventListener('mobius:shared-storage', onSharedStorage)
    return () => window.removeEventListener('mobius:shared-storage', onSharedStorage)
  }, [])

  // Clear this app's pending nav-sentinels when the VISIBLE frame stops
  // representing the same browsing context. That happens on:
  //   - document reload (retired in handleFrameLoad before re-init)
  //   - AppCanvas unmount (LRU eviction, logout)
  //   - a SWAP (swap.liveVersion advances → the old frame, with its internal
  //     nav stack, unmounts and a fresh frame starting at 0 takes over)
  //
  // NOTE the dep is `swap.liveVersion`, NOT the raw `version` prop. Under
  // double-buffering a version bump loads a HIDDEN frame and does NOT tear down
  // the live frame; resetting on the prop would wrongly clear the sentinels of a
  // frame the user is still interacting with. Reset only when the visible frame
  // actually changes.
  //
  // Without resetting, the shell's per-app sentinel count outlives the iframe's
  // internal state, and later back-gestures fire moebius:nav-back into an iframe
  // whose own nav stack is empty — silently consumed or mishandled. Once the
  // shell count is 0, _anyAppHasSentinels returns false so popstate skips
  // interception and back-gestures through orphan history entries fall through
  // to native handling.
  useLayoutEffect(() => {
    if (!appId) return
    return () => { onNavReset?.(appId) }
  }, [appId, swap.liveVersion, onNavReset])

  // Real-time immersive messages are forwarded in onMessage above. Lifecycle
  // replay is intentionally narrower: a compact menu is kept, everything else is
  // released on leaving; returning to the same cached frame does NOT resurrect
  // an old request; only a newly promoted frame, or a request made during this
  // showing, may replay. This makes the shell's Exit choice survive app switches
  // while preserving seamless in-place app updates. The pure helper keeps that
  // policy regression-testable.
  useEffect(() => {
    if (!appId) return
    const intent = frameImmersiveRef.current.get(swap.liveVersion)
    const value = immersiveLifecycleRef.current.transition(
      { appId, liveVersion: swap.liveVersion, active },
      intent?.value,
      intent?.mode,
    )
    if (value !== null) onImmersive?.(appId, value, intent?.mode)
  }, [appId, swap.liveVersion, active, onImmersive])

  // A request made while shown lasts only for that showing.
  useEffect(() => {
    if (!frameVisible) immersiveLifecycleRef.current.frameHidden()
  }, [frameVisible])

  // Unmount/eviction is a hard release even when no active-state render landed.
  useEffect(() => () => { onImmersive?.(appId, false) }, [appId, onImmersive])

  // Broadcast theme updates to every loaded frame (live + any incoming) so each
  // refreshes its theme without remounting (and losing app state).
  // Prefer the query result (`theme.css`): it is this effect's trigger and is
  // guaranteed fresh here. useTheme's applyThemeToDom and this broadcast are both
  // passive effects with no guaranteed ordering, so on an SSE/agent refetch
  // getEffectiveTheme() may still read the PRE-change DOM — using it first would
  // broadcast a stale css. Fall back to the applied-DOM theme only when theme.css
  // is absent (offline/unresolved), the offline-safe source (the toggle path
  // applies it before invalidating, so the DOM is fresh).
  useEffect(() => {
    if (!theme) return
    const eff = getEffectiveTheme()
    for (const v of framesRef.current.keys()) {
      if (!loadedDocsRef.current.has(v)) continue
      postToFrame(v, {
        type: 'moebius:frame-theme',
        themeCss: theme.css ?? eff?.css,
        bg: theme.bg ?? eff?.bg,
      })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [theme?.css, theme?.bg])

  // One-shot shell intent, delivered to the VISIBLE frame once it has mounted.
  // Re-delivers to the promoted frame after a swap (dep on swap.liveVersion):
  // the new module didn't receive the intent the old one did. The frame's
  // applied acknowledgement clears the pending value; posting alone does not,
  // because revealing now would briefly paint the app's previous/home state.
  useEffect(() => {
    if (!pendingIntent || !swap.liveLoaded) return
    if (!framesRef.current.get(swap.liveVersion)?.contentWindow) return
    postToFrame(swap.liveVersion, {
      type: 'moebius:app-intent',
      intent: pendingIntent.intent,
      nonce: pendingIntent.nonce,
    })
  }, [swap.liveLoaded, swap.liveVersion, pendingIntent])

  // Promote a mounted successor once no block session retains the outgoing
  // document, and report the live document's negotiation to the block host.
  useLayoutEffect(() => {
    if (!blockSession) return
    const incoming = swap.incomingVersion
    if (incoming != null && !blockSession.retain
        && blockDocumentsRef.current.get(incoming)?.supported != null) {
      dispatchSwap({ type: 'frame-mounted', version: incoming })
    }
    publishBlockCapability(swap.liveVersion)
  }, [swap.liveVersion, swap.incomingVersion, blockSession, blockDocumentRevision])

  // Block-session init carries no action; it repeats only when the session
  // envelope changes or a newly promoted document needs it.
  useEffect(() => {
    if (!blockSession || !swap.liveLoaded) return
    const blockDocument = blockDocumentsRef.current.get(swap.liveVersion)
    const envelope = blockDocument?.supported === true ? blockSessionEnvelope(blockSession, blockDocument.generation) : null
    if (envelope) postToFrame(swap.liveVersion, { type: 'moebius:app-block-init', ...envelope })
  }, [swap.liveLoaded, swap.liveVersion, blockSession, blockDocumentRevision])
  useEffect(() => {
    if (!swap.liveLoaded) return
    const message = blockEventDelivery({ session: blockSession, event: blockEvent,
      document: blockDocumentsRef.current.get(swap.liveVersion), sentNonce: sentBlockNonceRef.current })
    if (!message) return
    sentBlockNonceRef.current = message.nonce
    postToFrame(swap.liveVersion, message)
  }, [swap.liveLoaded, swap.liveVersion, blockSession, blockEvent, blockDocumentRevision])
  useEffect(() => {
    if (!swap.liveLoaded) return
    const message = blockRefreshDelivery({ session: blockSession, refresh: blockRefresh,
      document: blockDocumentsRef.current.get(swap.liveVersion), sentSeq: sentBlockRefreshRef.current })
    if (!message) return
    sentBlockRefreshRef.current = blockRefresh.seq
    postToFrame(swap.liveVersion, message)
  }, [swap.liveLoaded, swap.liveVersion, blockSession, blockRefresh, blockDocumentRevision])

  // ── P1-A: probed-online forwarding ──────────────────────────────
  // Forward the shell's real reachability verdict (from useOnlineStatus, which
  // probes /api/health) into the app iframe. The runtime's window.mobius.online
  // previously returned raw navigator.onLine, which is stale on Android PWAs
  // (reads 'true' while genuinely offline). By posting the probed verdict we
  // give apps accurate connectivity without requiring them to probe themselves.
  //
  // Sent once on iframe load (via sendOnlineStatus called in onLoad) and again
  // whenever `online` changes — so apps always see the current verdict.
  // The iframe may not be loaded yet when `online` first changes; the onLoad
  // handler is the init path, the useEffect below is the update path.
  //
  // Both the workspace and the trusted standalone host render AppCanvas, so
  // this is the canonical connectivity path for every ordinary mini-app.
  function sendOnlineStatus(v) {
    postToFrame(v, { type: 'moebius:online-status', online })
  }

  useEffect(() => {
    for (const v of framesRef.current.keys()) {
      if (loadedDocsRef.current.has(v)) sendOnlineStatus(v)
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [online])

  // ── Immersive safe-area passthrough (.pm/128 follow-up) ──────────
  // Forward the device safe-area insets so an immersive (full-bleed) app can
  // pad away from the notch/home-indicator. env(safe-area-inset-*) reads 0
  // inside the sandboxed iframe, so the shell reads the real values off a
  // probe element and posts them; the frame applies them to :root as
  // --mobius-safe-*. Full bleed receives all four insets; compact menu shares
  // only lateral insets. Windowed and ordinary bar-collapse receive zeros so
  // they cannot double-pad. Sent on iframe load (sendInsets in onLoad), when the
  // immersive verdict flips, and on resize/orientationchange while immersive
  // (a rotation moves the cutout, so the cached insets would otherwise go
  // stale — see the geometry-change effect below).
  // Insets are non-zero ONLY for the VISIBLE frame while it is immersive. A
  // hidden incoming frame is never the immersive holder, so it gets zeros; a
  // windowed frame whose chrome already owns the inset padding also gets zeros
  // so it can't double-pad.
  function sendInsets(v) {
    let insets = zeroInsets()
    if (v === liveVersionRef.current && (immersiveMode === 'full' || immersiveMode === 'menu')) {
      const deviceInsets = readDeviceInsets()
      // The compact menu retains the shell's top/bottom strips. Its app uses
      // the lateral insets to leave the shell button a clear corner.
      insets = immersiveMode === 'full'
        ? deviceInsets
        : { ...insets, left: deviceInsets.left, right: deviceInsets.right }
    }
    postToFrame(v, { type: 'moebius:frame-insets', insets })
  }

  // Echo the shell's APPLIED immersive verdict for this app so the runtime's
  // window.mobius.immersive helper stays authoritative — toggle()/`.hidden`
  // must reflect a release the shell made on its own (the floating exit button,
  // or an app switch that dropped the lease), not just the app's last request.
  // `immersiveMode` is that applied verdict (active canvas AND this app holds
  // the lease), or for a hidden compact-menu app the one it gets when shown.
  // Only the live frame is the immersive holder, so an incoming buffered frame
  // always learns `false`.
  function sendImmersiveState(v) {
    const mode = v === liveVersionRef.current ? immersiveMode : null
    postToFrame(v, {
      type: 'moebius:immersive-state',
      value: mode != null,
      mode,
    })
  }

  // ── In-shell foreground/background signal ────────────────────────
  // Forward whether THIS app's frame is visually foreground. The shell keeps recently-
  // used apps mounted and hides the inactive ones with `visibility:hidden` on a
  // shell ancestor — which does NOT change the nested iframe's
  // document.visibilityState (no visibilitychange/blur/pagehide fires). So an
  // app that plays audio or animates keeps running after you navigate away
  // (the reported "music keeps playing after exiting" bug). app-frame.html
  // turns this verdict into the standard Page Visibility state and pauses the
  // document's Web Audio and media elements, so its sound stops without
  // Möbius-specific app code. `backgroundPlayback` exempts a document with an open media
  // session from that forced pause: its playback is deliberate and stays
  // controllable from the drawer. The native Page Visibility API still covers
  // real tab-hide, so the two compose: an app is foreground only when it's
  // the active canvas AND the tab is visible.
  //
  // Double-buffer routing: only the LIVE frame ever receives the real verdict.
  // A buffered incoming frame is invisible by construction, so it gets an
  // explicit `visible:false` at load (handleFrameLoad) — a rebuild that boots
  // in the hidden buffer must not start audio/rAF work before promotion. The
  // effect below re-sends on every foreground-frame flip AND on promotion
  // (swap.liveVersion change), so a freshly-promoted frame immediately learns
  // whether it is foreground.
  function sendVisibility(v, visible) {
    postToFrame(v, {
      type: 'moebius:frame-visibility',
      visible,
      covered,
      // Restoration that needs a new history entry waits for pane focus.
      navigationFocused: activeRef.current,
      // A chat handoff can keep pixels foreground after logical navigation ends.
      navigationReady: visible && visibleRef.current
        && v === liveVersionRef.current && swap.liveLoaded
        && frameNavRef.current.get(v)?.mounted === true,
      backgroundPlayback: frameMediaSessionRef.current.has(v),
      edgeSwipeBack,
    })
  }

  // backgroundPlayback only rides along a frame-visibility message. When a media
  // session opens or closes, the per-frame flag changes but no show/hide flip
  // follows, so a hidden live frame would keep its stale hold-or-exempt state.
  // Re-send the current verdict (with the updated flag) to the live frame. The
  // message handler reaches this through a ref so it stays out of that effect's
  // dependency list, like the other handler callbacks.
  function resyncBackgroundPlayback(v) {
    if (v === liveVersionRef.current && loadedDocsRef.current.has(v)) {
      sendVisibility(v, frameVisibleRef.current)
    }
  }
  resyncBackgroundPlaybackRef.current = resyncBackgroundPlayback

  function sendInteractivity(v, enabled, frameIsVisible = frameVisibleRef.current) {
    postToFrame(v, {
      type: 'moebius:frame-interactivity',
      interactive: enabled,
      suspendScrolling: frameIsVisible && !enabled,
    })
  }

  function sendShellShortcuts(v) {
    const enabled = v === liveVersionRef.current
      && activeRef.current && visibleRef.current && interactiveRef.current
    postToFrame(v, {
      type: 'moebius:frame-shortcuts',
      shortcuts: enabled ? shellShortcutsRef.current : [],
    })
  }

  useEffect(() => {
    if (loadedDocsRef.current.has(swap.liveVersion)) {
      const nav = frameNavRef.current.get(swap.liveVersion)
      if (swap.liveLoaded && nav?.mounted && 'location' in nav) {
        appNavLocationStore(navigationTargetRef.current).write(appId, nav.instanceId, nav.location)
        delete nav.location
      }
      sendVisibility(swap.liveVersion, frameVisible)
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [frameVisible, covered, visible, active, swap.liveVersion, swap.liveLoaded, edgeSwipeBack])

  // Layout timing is deliberate. A drawer-open render removes the shell canvas
  // from hit-testing and sends this message before paint; app-frame.html then
  // cancels any already-running Android kinetic scroll inside the iframe. A
  // passive effect left one more compositor frame for Klix's long document to
  // coast visibly beneath the newly-open drawer.
  useLayoutEffect(() => {
    if (loadedDocsRef.current.has(swap.liveVersion)) {
      sendInteractivity(swap.liveVersion, interactive, frameVisible)
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [interactive, frameVisible, swap.liveVersion])

  useLayoutEffect(() => {
    for (const v of framesRef.current.keys()) {
      if (loadedDocsRef.current.has(v)) sendShellShortcuts(v)
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, visible, interactive, shellShortcuts, swap.liveVersion])

  useEffect(() => {
    for (const v of framesRef.current.keys()) {
      if (loadedDocsRef.current.has(v)) sendInsets(v)
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [immersiveMode, swap.liveVersion])

  // Keep the app's window.mobius.immersive helper in sync with the shell's
  // applied verdict (see sendImmersiveState): on every flip, promotion, and
  // request, so an optimistic request the shell holds is corrected too.
  useImmersiveStateEcho({
    immersiveMode, liveVersion: swap.liveVersion, requestCount: immersiveRequestCount,
  }, () => {
    for (const v of framesRef.current.keys()) {
      if (loadedDocsRef.current.has(v)) sendImmersiveState(v)
    }
  })

  // Re-forward insets on viewport geometry change WHILE immersive. Rotating the
  // device or a window resize moves the notch/home-indicator (landscape puts
  // the cutout on a side, so top→0 and left/right gain the inset), but the
  // effect above only fires on the immersive FLIP — without this the app keeps
  // padding for the pre-rotation orientation and a control slides under the
  // cutout. iOS can also refresh VisualViewport or restore a Home Screen app
  // from suspension without firing window.resize, so those owning lifecycle
  // signals re-read the real env() probe too. Windowed apps receive zeros and
  // don't change, so the listeners exist only while immersive.
  useEffect(() => {
    if (immersiveMode !== 'full' && immersiveMode !== 'menu') return
    function onGeometryChange() { sendInsets(liveVersionRef.current) }
    function onVisibilityChange() {
      if (document.visibilityState === 'visible') onGeometryChange()
    }
    const viewport = window.visualViewport
    window.addEventListener('resize', onGeometryChange)
    window.addEventListener('orientationchange', onGeometryChange)
    window.addEventListener('pageshow', onGeometryChange)
    document.addEventListener('visibilitychange', onVisibilityChange)
    viewport?.addEventListener('resize', onGeometryChange)
    viewport?.addEventListener('scroll', onGeometryChange)
    return () => {
      window.removeEventListener('resize', onGeometryChange)
      window.removeEventListener('orientationchange', onGeometryChange)
      window.removeEventListener('pageshow', onGeometryChange)
      document.removeEventListener('visibilitychange', onVisibilityChange)
      viewport?.removeEventListener('resize', onGeometryChange)
      viewport?.removeEventListener('scroll', onGeometryChange)
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [immersiveMode])

  if (!appId) {
    return (
      <div className="canvas canvas--empty">
        <p className="canvas__hint">
          Open the menu to switch apps, or chat to create one.
        </p>
      </div>
    )
  }

  if (consentRequired && online) {
    // Offline the answer cannot be saved, so fall through to the offline note.
    // Never prompt from a hidden or warm canvas; the pane that is on screen asks.
    return visible
      ? <AppConsentPanel appId={appId} appName={appName} request={consentQuery.data} />
      : <div className="canvas-wrap" />
  }

  if (tokenStartupState !== AppTokenStartupState.READY) {
    if (
      tokenStartupState === AppTokenStartupState.OFFLINE_MISSING
      || tokenStartupState === AppTokenStartupState.ONLINE_ERROR
    ) {
      const onlineError = tokenStartupState === AppTokenStartupState.ONLINE_ERROR
      const title = onlineError
        ? `Couldn’t open ${appName || 'this app'}`
        : 'Open this app once you’re online'
      const detail = onlineError
        ? 'Möbius couldn’t create the app’s secure session. Your app data is safe.'
        : consentRequired
          ? 'This app is waiting for your permission. Allow it once while online, then it can open offline.'
          : 'This app needs a cached, app-specific session before it can open offline.'
      return (
        <div className="canvas-wrap">
          <div className="canvas-loading" aria-live="polite">
            <div className="canvas-loading__offline">
              {!onlineError && <GlobeOffRealTimeSearch className="canvas-loading__offline-icon" aria-hidden="true" />}
              <div className="canvas-loading__offline-title">{title}</div>
              <div className="canvas-loading__offline-detail">{detail}</div>
              {onlineError && (
                <div className="canvas-loading__offline-actions">
                  <button
                    type="button"
                    className="canvas-loading__offline-button canvas-loading__offline-button--primary"
                    onClick={() => {
                      // A permission review that failed to load let the token
                      // request run; load the review again too, or a pending
                      // review would never be shown.
                      if (consentQuery.isError) void consentQuery.refetch()
                      void refetchAppToken()
                    }}
                    disabled={appTokenFetching}
                  >
                    {appTokenFetching ? 'Trying again…' : 'Try again'}
                  </button>
                </div>
              )}
            </div>
          </div>
        </div>
      )
    }

    // The secure app-scoped token is still loading. Keep a branded placeholder
    // visible so the canvas never flashes black during a cold start.
    return (
      <div className="canvas-wrap">
        <div className="canvas-loading" aria-live="polite">
          <CanvasLoadingBrand appName={appName} />
        </div>
      </div>
    )
  }

  if (serviceSurface) {
    const loaded = serviceSurface.phase === 'ready'
    const retryService = () => setServiceSurface(current => {
      if (!current?.url) return null // remount wrapper only after explicit Retry
      const correlation = globalThis.crypto?.randomUUID?.()
        || `${Date.now()}-${Math.random().toString(36).slice(2)}`
      return { ...current, phase: 'loading', correlation, error: null }
    })
    return (
      <div className="canvas-wrap" data-service-surface={serviceSurface.slug}>
        {serviceSurface.url && ['loading', 'ready'].includes(serviceSurface.phase) && (
          <iframe
            ref={serviceFrameRef}
            className="canvas canvas--live"
            style={{ opacity: loaded ? 1 : 0 }}
            src={serviceSurfaceFrameUrl(serviceSurface.url, serviceSurface.correlation)}
            title={appName || serviceSurface.slug}
            sandbox="allow-scripts allow-forms allow-pointer-lock allow-popups allow-downloads allow-same-origin allow-top-navigation-by-user-activation"
            allow="clipboard-read; clipboard-write; fullscreen; gamepad; web-share"
          />
        )}
        {!loaded && (
          <div className="canvas-loading" aria-live="polite">
            {['error', 'closed'].includes(serviceSurface.phase) ? (
              <div className="canvas-loading__offline">
                <div className="canvas-loading__offline-title">
                  {serviceSurface.phase === 'closed'
                    ? `${appName || serviceSurface.slug} is closed`
                    : `Couldn’t open ${appName || serviceSurface.slug}`}
                </div>
                <div className="canvas-loading__offline-detail">
                  {serviceSurface.phase === 'closed'
                    ? 'Open it when you’re ready, or switch to another app.'
                    : serviceSurface.error}
                </div>
                <div className="canvas-loading__offline-actions">
                  <button
                    type="button"
                    className="canvas-loading__offline-button canvas-loading__offline-button--primary"
                    onClick={retryService}
                  >
                    {serviceSurface.phase === 'closed'
                      ? `Open ${appName || serviceSurface.slug}` : 'Retry'}
                  </button>
                  {serviceSurface.phase === 'error' && (
                    <button
                      type="button"
                      className="canvas-loading__offline-button canvas-loading__offline-button--secondary"
                      onClick={() => {
                        serviceRequestRef.current += 1
                        setServiceSurface(current => ({ ...current, phase: 'closed' }))
                      }}
                    >Close</button>
                  )}
                </div>
              </div>
            ) : <CanvasLoadingBrand appName={appName} />}
          </div>
        )}
      </div>
    )
  }

  // Token NOT in the URL — sent via postMessage above. `v` IS in the URL: it is
  // the SW's offline cache key (a cold/unknown-connectivity SW could otherwise
  // serve a stale frame after a backend update). frameRev folds in the shared
  // app-frame.html content hash so a frame-only redeploy busts every app's frame.
  function handleFrameLoad(v) {
    // Per the HTML spec, the iframe's `load` event fires after every
    // <script type="module"> has executed, so the frame's message listener is
    // live by now — a single init postMessage reaches it, no race, no retry. We
    // do NOT mark the swap "loaded" here: the loading overlay hides only when the
    // frame posts `frame-mounted` (after React commits inside it); onLoad is too
    // early (document loaded ≠ app rendered).
    //
    // A SECOND load event for a version already marked loaded means this
    // frame's document genuinely RELOADED (crash refresh, browser-forced
    // reload — never a swap, which mounts a new version in its own iframe).
    // The old document and its rendered app are gone; if this is the visible
    // frame the owner is looking at a blank document, so tell the reducer to
    // bring the loading overlay back until the fresh document settles. The
    // re-init below then runs the fresh document's handshake (this is exactly
    // why the parent never dedups frame-init).
    if (loadedDocsRef.current.has(v)) {
      if (v === liveVersionRef.current) onNavReset?.(appId)
      retireFrameMediaSession(v)
      if (accountLinkRef.current?.source === framesRef.current.get(v)?.contentWindow) {
        clearAccountLinkRegistration()
      }
      capabilityHostRef.current.detachSource(
        framesRef.current.get(v)?.contentWindow,
      )
      storageHostRef.current.detachSource(
        framesRef.current.get(v)?.contentWindow,
      )
      dispatchSwap({ type: 'live-reload', version: v })
    }
    const instanceId = frameNavRef.current.get(v)?.instanceId
    frameNavRef.current.set(v, { instanceId })
    // onLoad always denotes a new document, even when its version survives.
    const blockDocument = blockDocumentsRef.current.load(v)
    // The old document's spots went with it; the new one marks its own.
    setKeySpotsByVersion(current => forgetKeySpots(current, v))
    if (v === liveVersionRef.current && reportedBlockRef.current && blockSessionRef.current) {
      reportedBlockRef.current = { generation: blockDocument.generation, supported: null }
      // Commit the block host's reset before this document's init: otherwise
      // React batching would hand the new document the old document's retain.
      flushSync(() => {
        onBlockCapabilityRef.current?.(null, { generation: blockDocument.generation, reset: true })
      })
    }
    loadedDocsRef.current.add(v)
    sendInit(v)
    sendOnlineStatus(v)
    sendInsets(v)
    sendImmersiveState(v)
    sendShellShortcuts(v)
    // A booting incoming frame is invisible by construction and must not
    // start audio/rAF work before promotion, so it learns `visible:false`
    // here. Live documents get their real painted visibility immediately;
    // navigation still waits for the mounted signal. Interactivity is a
    // separate gate (drawer-open momentum cancel); its "painted" argument tracks
    // `frameVisible` post active->visible split, its enabled argument tracks
    // `interactive` (focused pane, drawer-aware).
    sendVisibility(v, v === liveVersionRef.current && frameVisibleRef.current)
    sendInteractivity(
      v,
      v === liveVersionRef.current ? interactiveRef.current : false,
      v === liveVersionRef.current ? frameVisibleRef.current : false,
    )
  }

  // The frames to render: the live (visible) frame, plus a hidden incoming frame
  // during a swap. ORDER MUST be a pure function of version (never of live vs
  // incoming ROLE): a frame's DOM slot then never changes across renders, so
  // React never reparents a surviving iframe when the outgoing one is removed —
  // and reparenting a sandboxed iframe reloads its document, throwing away the
  // module we just loaded. See compareVersions.
  const frameVersions = [swap.liveVersion]
  if (swap.incomingVersion != null) frameVersions.push(swap.incomingVersion)
  frameVersions.sort(compareVersions)
  const intentHandoffPending = pendingIntent != null
  // Something of the shell's own is over the app: the drawer, one of its
  // dialogs, or a loading or intent cover. A shell question asked over the app
  // (a key request, a call prompt) stays out of sight meanwhile and waits again
  // once revealed.
  const shellCovers = Boolean(pendingFileExport || pendingOwnerGrant || pendingOwnerAnswer || shownPayment || pendingModelControls
    || covered || !swap.liveLoaded || intentHandoffPending)

  // The iframe key OMITS `token` (a token refresh must not remount and drop
  // in-app state) — only appId+version identify a frame. During a swap the
  // incoming frame keeps the same key when promoted (only its className flips),
  // so it is NOT reloaded at the moment it becomes visible.
  //
  // Every frame version sits in one stable branch. A dialog over the app (the
  // key request) holds that branch inert, so a frame a swap adds while it is
  // open is blocked too, without the dialog reopening.
  return (
    <div className="canvas-wrap" ref={canvasWrapRef}>
      <div className="canvas-frames">
        {frameVersions.map((v) => {
          const isLive = v === swap.liveVersion
          // The response CSP applies the opaque-origin sandbox. Keeping the
          // element unsandboxed until navigation lets the shell worker serve
          // this versioned document from CacheStorage while offline.
          return (
            <iframe
              ref={frameRefCb(v)}
              key={`${appId}-${v}`}
              className={`canvas ${isLive ? 'canvas--live' : 'canvas--incoming'}${
                isLive && intentHandoffPending ? ' canvas--intent-pending' : ''
              }`}
              src={appFrameRequestUrl(appId, v, frameRev)}
              title={appName || 'Mini-app'}
              // data-app-id marks the app's VISIBLE browsing context. Exactly one
              // frame carries it (the live one) at every observable moment, so
              // useNavigation's `iframe[data-app-id="…"]` selector always resolves
              // the frame the user sees — even mid-swap. The hidden incoming frame
              // withholds it, and so does an embedded transcript view.
              data-app-id={isLive && navigationTarget ? appId : undefined}
              data-frame-version={v}
              // The app document is sandboxed to an opaque origin, so a bare
              // `allow="feature"` (which targets only the src origin) never
              // reaches it: delegated features must name `*`, which still
              // reaches only this frame and what it nests. An explicit
              // `fullscreen` entry overrides `allowFullScreen`, so it needs `*`
              // too. `clipboard-write` stays bare because apps copy through the
              // host clipboard broker. The motion sensors (accelerometer,
              // gyroscope, magnetometer) let `devicemotion` and
              // `deviceorientation` events reach the app; unlike camera and
              // location they carry no shell-owned permission grant. `web-share *`
              // lets an app open the device share sheet from a tap; the browser
              // still requires that user gesture and shows its own sheet.
              // `screen-wake-lock *` lets a visible app keep the screen on (a
              // recipe, a spoken conversation); hiding it ends that. Pointer
              // lock is a sandbox flag in the frame's response CSP (backend
              // `app_frame_csp`), not a feature. `ownerOpened`: the press that
              // opened this frame was the owner asking for it, so it may start
              // its sound without a second tap inside.
              allow={`clipboard-write; fullscreen *; gamepad *; accelerometer *; gyroscope *; magnetometer *; screen-wake-lock *; web-share *${ownerOpened ? '; autoplay *' : ''}`}
              allowFullScreen
              onLoad={() => handleFrameLoad(v)}
            />
          )
        })}
      </div>
      <CameraPreviewLayer preview={cameraPreview} />
      {/* Host-painted media.call video. Covers exactly the frame's box, so tiles
          given in the app's CSS pixels move, resize, and clip with the frame;
          never interactive, and its children are owned by callTileLayer.js.
          It comes before every shell dialog below, which share its layer, so
          app-steered video can never paint over them. */}
      <div className="canvas-call-layer" ref={callLayerRef} aria-hidden="true" />
      <CallIndicator call={callIndicator} appName={appName} covered={shellCovers} />
      {pendingFileExport && visible && (
        <AppFileExportDialog appName={appName} themeColor={themeColor} request={pendingFileExport}
          onCancel={cancelFileExport}
          onConfirm={confirmFileExport} />
      )}
      {pendingOwnerGrant && visible && (
        <OwnerConfirmSheet appName={appName} themeColor={themeColor} request={pendingOwnerGrant}
          onCancel={cancelOwnerGrant} onConfirm={confirmOwnerGrant} onChanged={reviewOwnerGrant} />
      )}
      {pendingOwnerAnswer && visible && !pendingFileExport && !pendingOwnerGrant && (
        <Suspense fallback={null}>
          <OwnerRequestAnswerSheet key={pendingOwnerAnswer.request.id} appName={appName} themeColor={themeColor}
            offer={pendingOwnerAnswer} onFinish={pendingOwnerAnswer.finish} onChatDraftSaved={onChatDraftSaved} />
        </Suspense>
      )}
      {/* The app's model controls wait for every other sheet, a payment
          included: the app may ask for them at any moment, and a sheet opened
          later would take focus from the one the owner is answering. */}
      {pendingModelControls && visible && !pendingFileExport && !pendingOwnerGrant && !pendingOwnerAnswer && !ownerAnswerHeld && !shownPayment && (
        <Suspense fallback={null}>
          <AppModelControls appId={appId} onClose={() => closeModelControls()} />
        </Suspense>
      )}
      {/* A payment waits while the owner answers a chat's request in this
          pane or any other, from the moment the app asks (the sheet may
          still be loading): one sheet at a time holds focus and paints. */}
      {shownPayment && visible && !pendingFileExport && !pendingOwnerGrant && !pendingOwnerAnswer && !ownerAnswerHeld && (
        <AppCreditsPaymentDialog key={`${shownPayment.id}:${paymentRefusal ? 'refused' : 'waiting'}`}
          appId={appId} appName={appName} payment={shownPayment}
          busy={paymentBusy} error={paymentError} refusal={paymentRefusal}
          onCancel={() => answerPayment(false)} onPay={() => answerPayment(true)}
          onClose={() => setPaymentRefusal(null)} onAddCredits={onAddCredits} />
      )}
      {ownerShell && visible && (
        <Suspense fallback={null}>
          <AppKeyRequestCard appId={appId} covered={shellCovers} spots={liveKeySpots} onSpotMessage={postToKeySpot} />
        </Suspense>
      )}
      {/* One-shot "updated" shimmer on a successful swap. Keyed on the SWAP
          COUNT — not the live version and not gated on liveLoaded — so it
          remounts (replays) exactly when a promotion lands, and a live-frame
          reload (which drops liveLoaded without a swap) neither replays nor
          interrupts it. Suppressed on first load (swaps === 0). Opacity-only +
          pointer-events:none, so it never blocks input or reflows. */}
      {swap.swaps > 0 && (
        <div className="canvas-swap-flash" key={`flash-${swap.swaps}`} aria-hidden="true" />
      )}
      {(!swap.liveLoaded || intentHandoffPending) && (
        <div
          className={`canvas-loading${intentHandoffPending
            ? ' canvas-loading--intent-handoff' : ''}`}
          aria-live="polite"
        >
          {!online && !offlineCapable ? (
            // A non-offline-capable app whose frame + module aren't cached
            // yet (never opened while online) can't load offline, so the
            // spinner would hang forever (a blank screen). Show why instead.
            // Note: the SW DOES cache frame/module ungated for every app once
            // opened (every 200 stored) — the `offline_capable` flag only
            // gates the separate standalone-navigation cache + offline write
            // semantics, not this in-shell read path. So this branch is the
            // not-yet-cached case for a non-capable app, not "never cached."
            <div className="canvas-loading__offline">
              <GlobeOffRealTimeSearch className="canvas-loading__offline-icon" aria-hidden="true" />
              <div className="canvas-loading__offline-title">You're offline</div>
              <div className="canvas-loading__offline-detail">
                {appName ? `${appName} needs a connection to open.`
                         : 'This app needs a connection to open.'}{' '}
                It'll work once you're back online.
              </div>
            </div>
          ) : (
            <CanvasLoadingBrand appName={appName} />
          )}
        </div>
      )}
    </div>
  )
})

export default AppCanvas
