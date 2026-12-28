import { memo, useEffect, useRef, useState } from 'react'
import { api, jsonOrThrow } from '../../api/client.js'
import { useLogoModeGesture } from './useLogoModeGesture.js'
import { isEditableTarget } from './workspaceOnboarding.js'
import {
  SHELL_SHORTCUTS,
  shortcutMatches,
} from '../../lib/keyboardShortcuts.js'
import { MOBIUS_LOGO_URL } from '../../lib/publicFile.js'

/**
 * The brand owns its transient press/hold animation state. Keeping that state in
 * this memoized leaf prevents a pointerdown/up on the navigation toggle from
 * rerendering Shell and every row in a large drawer.
 */
const ShellBrand = memo(function ShellBrand({
  brandRef,
  compactMenu,
  navigationOpen,
  builderModeActive,
  // The live mode descriptor (modeMachine transition) or null. The logo's hold hands
  // its compression to this descriptor so the spring-back lands at the beat's
  // completion (round 4 item 1); ShellBrand reads its phase/id to emit the
  // is-beat-held classes + data-logo-beat-epoch.
  transition = null,
  backFiredRef,
  onToggleMode,
  onToggleNavigation,
}) {
  const keyboardModeClickRef = useRef(false)
  // Every navigation tap (open AND close) plays one squeeze-and-spring pulse on
  // the logo and wordmark together. Two identical keyframes alternate so a quick
  // second tap restarts the pulse by swapping the animation name, with no remount.
  const [tapPulse, setTapPulse] = useState('')
  // The launcher side is fixed for a whole boot and switching it reloads the
  // page, so one read per mount is enough. Production shows nothing.
  const [onStaging, setOnStaging] = useState(false)
  useEffect(() => {
    let live = true
    api.platform.launcherSide().then(jsonOrThrow)
      .then(value => { if (live) setOnStaging(value?.side === 'staging') })
      .catch(() => {})
    return () => { live = false }
  }, [])
  // The one navigation activation shared by a browser click (mouse, keyboard)
  // and a gesture-resolved touch tap: pulse the brand, then toggle the drawer.
  const activateNavigation = () => {
    setTapPulse(p => (p === 'a' ? 'b' : 'a'))
    onToggleNavigation()
  }
  const logoGesture = useLogoModeGesture({
    onTap: activateNavigation,
    onToggleMode,
    brandRef,
    enabled: true,
    // Cancel a live hold if navigation opens by any other path.
    drawerOpen: navigationOpen,
    builderModeActive,
    transition,
  })
  // The logo compresses-and-releases only for a HOLD-owned animated beat: a standalone
  // keyboard/swipe never latches, so it never synthesizes compression. Alternate two
  // identical release keyframes by epoch parity — changing the animation NAME restarts
  // the delay against the newest beat when a retoggle supersedes, with no remount.
  const animatedBeat = !!transition
    && (transition.phase === 'entering' || transition.phase === 'exiting')
  const beatHeld = logoGesture.holdOwnsBeat && animatedBeat
  const beatParity = beatHeld ? (transition.id % 2 === 0 ? 'b' : 'a') : ''
  const showWordmark = !compactMenu || navigationOpen

  return (
    <>
      <button
        ref={brandRef}
        type="button"
        className={`shell__brand${logoGesture.holding ? ' is-holding' : ''}`
          + `${logoGesture.flourish ? ` is-${logoGesture.flourish}` : ''}`
          + `${beatHeld ? ` is-beat-held is-beat-held-${beatParity}` : ''}`
          + `${builderModeActive ? ' shell__brand--builder' : ''}`
          + `${tapPulse ? ` is-tap-pulse-${tapPulse}` : ''}`}
        // The epoch the logo release is scheduled against — always the live beat's id
        // so a rapid hold→retoggle keeps it equal to the root data-mode-epoch.
        data-logo-beat-epoch={beatHeld ? transition.id : undefined}
        // Navigation remains the primary, stable accessible name. The builder
        // gesture is supplementary and its state is announced below.
        aria-label="Toggle navigation"
        title={compactMenu ? 'Navigation menu' : undefined}
        // The Staging badge's label is not part of the button's name, so the
        // launcher side leads the description (a dot alone in the rail).
        aria-description={`${onStaging ? 'Staging launcher. ' : ''}Hold or press Shift+Enter for builder mode`}
        aria-controls="navigation-drawer"
        aria-expanded={navigationOpen}
        onPointerDown={(e) => {
          // A deliberate interaction immediately clears Android's compatibility-
          // click guard left by an OS Back gesture.
          backFiredRef.current = false
          // Keep the source field focused until the click can remember which
          // keyboard to restore. Opening navigation then dismisses it; a
          // cancelled press or a Builder hold must not dismiss it early.
          if (e.pointerType !== 'mouse' && isEditableTarget(document.activeElement)) {
            e.preventDefault()
          }
          logoGesture.onPointerDown(e)
        }}
        onPointerMove={logoGesture.onPointerMove}
        onPointerUp={logoGesture.onPointerUp}
        onPointerCancel={logoGesture.onPointerCancel}
        onContextMenu={logoGesture.onContextMenu}
        onLostPointerCapture={logoGesture.onLostPointerCapture}
        onKeyDown={(e) => {
          backFiredRef.current = false
          // A keyboard interaction clears pointer provenance so a keyboard-invoked
          // contextmenu on the focused brand reaches the native menu instead of
          // inheriting a stale touch/pen suppression.
          logoGesture.onKeyDown()
          // The catalog matcher owns both the chord and repeat guard so the
          // discoverable shortcut list cannot drift from behavior.
          if (shortcutMatches(e, SHELL_SHORTCUTS.toggleBuilder)) {
            e.preventDefault()
            keyboardModeClickRef.current = true
            // Honest cause (finding F13): Shift+Enter is the 'keyboard' beat.
            onToggleMode('keyboard')
          }
        }}
        onKeyUp={(e) => {
          // Tie the synthesized-click suppression to THIS key activation: a
          // prevented Shift+Enter usually produces no compatibility click, so the
          // flag would otherwise leak and swallow the NEXT plain Enter/Space click
          // (finding 12). Clearing on keyup bounds it to the one activation; a real
          // Enter fires its click on keydown (before this), so nothing is lost.
          if (e.key === 'Enter') keyboardModeClickRef.current = false
        }}
        onClick={(e) => {
          if (backFiredRef.current) return
          if (keyboardModeClickRef.current && e.detail === 0) {
            keyboardModeClickRef.current = false
            return
          }
          keyboardModeClickRef.current = false
          // A hold/swipe/drag consumes only its trailing pointer click. Keyboard
          // activation (detail 0) always retains the navigation action.
          if (logoGesture.consumeSuppressedClick(e.detail)) return
          activateNavigation()
        }}
        onAnimationEnd={(e) => {
          // The brand's tap pulse is not a flourish.
          if (/^shell-brand-tap-/.test(e.animationName || '')) {
            setTapPulse('')
            return
          }
          logoGesture.onAnimationEnd(e)
        }}
      >
        {/* The logo and wordmark pulse as one object; the button and its
            focus ring never scale. */}
        <span className="shell__brand-mark">
          <span className="shell__logo-wrap">
            {builderModeActive && (
              <span className="shell__flame" aria-hidden="true">
                <span className="shell__flame-tongue" />
                <span className="shell__flame-tongue" />
                <span className="shell__flame-tongue" />
                <span className="shell__flame-ember" />
              </span>
            )}
            {/* Decorative and pointer-inert: the button owns long presses, so mobile
                browsers cannot raise a native image preview over the gesture. */}
            <img
              className="shell__logo"
              src={MOBIUS_LOGO_URL}
              alt=""
              width="28"
              height="28"
              draggable={false}
            />
          </span>
          {/* A compact app keeps only the mark in its floating slot until
              navigation opens; then it reads as the ordinary Möbius header. */}
          {showWordmark && <span className="shell__wordmark">Möbius</span>}
        </span>
        {showWordmark && onStaging && (
          <span className="shell__launcher-badge" title="Signed in through the staging launcher">
            Staging
          </span>
        )}
      </button>
      <span className="shell__sr-only" role="status" aria-live="polite">
        {builderModeActive ? 'Builder mode' : 'Single screen'}
      </span>
    </>
  )
})

export default ShellBrand
