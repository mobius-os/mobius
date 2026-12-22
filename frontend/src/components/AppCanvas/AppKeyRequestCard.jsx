/* The key request of the app in this window, asked in the moment: in a spot the app marked in its own page, or else a dialog in the middle of the app, while the owner has it open. */
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { isSharedBrowserAuth } from '../../api/client.js'
import KeyRequest from '../SettingsView/KeyRequest.jsx'
import { KEYS_QUERY, useAppNames, useKeys } from '../SettingsView/keysQueries.js'
import { requestAppPaused, requestFormKey } from '../../lib/keysSettingsText.js'
import { appKeyRequestsToShow } from '../../lib/keyRequestPlaces.js'
import { keySpotCardBox, keySpotCardMaxHeight, placeAppKeyRequests } from '../../lib/keySpotPlacement.js'
import './AppKeyRequestCard.css'

function subscribeToPageVisibility(onChange) {
  document.addEventListener('visibilitychange', onChange)
  return () => document.removeEventListener('visibilitychange', onChange)
}
const pageVisible = () => typeof document === 'undefined' || document.visibilityState === 'visible'
// How long after the app comes into view a request without a spot waits
// before it is asked in the dialog: time for the app to load and mark its
// spots, so a request it has a spot for never flashes up over it first.
export const DIALOG_GRACE_MS = 3000
// Room kept around a focused control when the page scrolls it into view.
const KEY_SPOT_REVEAL_MARGIN = 12

/**
 * An app's key requests are asked only while the owner is using it: no
 * notification, nothing waiting in Settings. A request the app makes while
 * open shows straight away (the server nudges the Shell, which re-reads the
 * requests); one made while it was closed shows when the owner opens it.
 * Not now is the only way out, so the question is always answered.
 *
 * AppCanvas draws it only in the owner's own shell, over a visible app
 * (never on a standalone app page, in a chat, or to a shared-browser guest).
 * It is drawn only while the owner can see it: not while the page is hidden,
 * nor while something else is over the app (``covered``: the app's loading
 * cover, one of the canvas's own dialogs, or the drawer). Shown again, it is
 * a new card whose answers wait again, so a tap meant for what was there
 * never answers it. The list is also read when the owner returns to this
 * browser window, so no polling is needed.
 *
 * It blocks only this app's pane (the canvas it is drawn in): a chat or
 * another app open beside it stays usable, since the request can appear
 * while the owner is working there.
 *
 * ``spots`` are the places the app's live frame marked for its requests
 * (runtime/keySpots.js), each with the document that marked it
 * (liveKeySpots): a request for a spotted key is drawn there, in the app's
 * page, as the same card without the dialog, and ``onSpotMessage(spot,
 * message)`` tells that document how tall the card is, so the page makes
 * room, and asks it to scroll the card into view when keyboard focus enters
 * it. The shell paints it over the frame, so the app never sees what is typed
 * into it; it is cut to the part of the page the spot shows in, so it never
 * covers or takes taps from what scrolls it away; and the card's answer guard
 * wakes again whenever the app moves it (useKeyAnswerGuard), so a card slid
 * under the pointer never takes a tap.
 *
 * For ``dialogGraceMs`` after the app comes into view (uncovered and seen), a
 * request without a spot waits instead of opening the dialog: the app is
 * still loading and may be about to mark one. A request made later shows at once.
 */
export default function AppKeyRequestCard({ appId, covered = false, spots = [], onSpotMessage, dialogGraceMs = DIALOG_GRACE_MS }) {
  const owner = !isSharedBrowserAuth()
  const keysQuery = useKeys({ enabled: owner, refetchOnWindowFocus: true })
  const { names } = useAppNames()
  const queryClient = useQueryClient()
  const refresh = () => queryClient.invalidateQueries({ queryKey: KEYS_QUERY })
  const seen = useSyncExternalStore(subscribeToPageVisibility, pageVisible, pageVisible)
  const pane = useRef(null)
  const overlay = useCallback(node => { pane.current = node?.parentElement || null }, [])
  const inView = owner && !covered && seen
  const [settled, setSettled] = useState(dialogGraceMs <= 0)
  useEffect(() => {
    if (dialogGraceMs <= 0) { setSettled(true); return undefined }
    setSettled(false)
    if (!inView) return undefined
    const timer = setTimeout(() => setSettled(true), dialogGraceMs)
    return () => clearTimeout(timer)
  }, [inView, dialogGraceMs])
  // Requests moved to the dialog because their spot's area was too short to
  // answer in: they stay there until answered (placeAppKeyRequests).
  const [inDialog, setInDialog] = useState(() => new Set())
  const requests = inView ? appKeyRequestsToShow(keysQuery.data, appId) : []
  const { dialog: request, more, inSpots, moved } = placeAppKeyRequests(requests, spots, { holdDialog: !settled, inDialog })
  const newlyMoved = moved.filter(id => !inDialog.has(id)).join('\n')
  useEffect(() => {
    if (newlyMoved) setInDialog(current => new Set([...current, ...newlyMoved.split('\n')]))
  }, [newlyMoved])
  if (!inView || requests.length === 0) return null
  const lockSet = Boolean(keysQuery.data?.lock?.password_set)
  if (!request) {
    return (
      <KeySpotLayer>
        {width => inSpots.map(({ request: asked, spot }) => (
          // The document is part of the card's identity: a promoted or
          // reloaded frame's spot-1 is a new spot, so its card reports anew.
          <KeySpotCard key={`${spot.doc}:${spot.id}:${requestFormKey(asked)}`} spot={spot} width={width} onMessage={onSpotMessage}>
            <KeyRequest
              key={requestFormKey(asked)}
              request={{ ...asked, app_paused: requestAppPaused(keysQuery.data?.keys, asked) }}
              lockSet={lockSet}
              names={names}
              onAnswered={refresh}
              onStale={refresh}
            />
          </KeySpotCard>
        ))}
      </KeySpotLayer>
    )
  }

  return (
    <div className="app-key-request" ref={overlay}>
      <section className="app-key-request__card">
        <KeyRequest
          key={requestFormKey(request)}
          // Only an app's request can be for a switched-off app; this is the one place it is asked.
          request={{ ...request, app_paused: requestAppPaused(keysQuery.data?.keys, request) }}
          lockSet={lockSet}
          names={names}
          onAnswered={refresh}
          // A request answered or changed elsewhere: re-read it, so a stale card never traps the app.
          onStale={refresh}
          dialogPane={pane}
        >
          {more > 0 && (
            <p className="app-key-request__note">
              {more === 1 ? 'One more request follows.' : `${more} more requests follow.`}
            </p>
          )}
        </KeyRequest>
      </section>
    </div>
  )
}

// The card's whole height, past any cap: its border box less what the cap
// hides, plus everything that scrolls inside it.
function wholeHeight(node) {
  const box = node.getBoundingClientRect().height
  if (!Number.isFinite(node.scrollHeight) || !Number.isFinite(node.clientHeight)) return Math.ceil(box)
  return Math.ceil(box - node.clientHeight + node.scrollHeight)
}

function focusVisible(element) {
  try { return element.matches(':focus-visible') } catch { return true }
}

/** The layer the spotted cards sit in: the canvas's box, clipped, letting every tap through but the cards'. Its width, so a card never leaves it. */
function KeySpotLayer({ children }) {
  const ref = useRef(null)
  const [width, setWidth] = useState(0)
  useEffect(() => {
    const node = ref.current
    if (!node) return undefined
    const measure = () => setWidth(node.clientWidth)
    measure()
    if (typeof ResizeObserver === 'undefined') return undefined
    const observer = new ResizeObserver(measure)
    observer.observe(node)
    return () => observer.disconnect()
  }, [])
  return <div className="app-key-request app-key-request--spots" ref={ref}>{width > 0 && children(width)}</div>
}

/**
 * One card in the spot the app marked, reporting its height to the spot's
 * document (0 once it goes). It sits in a box cut to the spot's clip on every
 * side, so the part scrolled out of the app's container, or under a header
 * its scroll-padding declares, is neither painted nor tapped.
 * Keyboard focus entering it asks the page to scroll the focused control into
 * view, as a browser does with its own controls; until then it may be out of
 * sight, never out of reach. It never runs past the bottom of the part of the
 * page it shows in (keySpotCardMaxHeight): a swipe that starts on the shell's
 * card can't scroll the app's page, so the form scrolls inside the card, as in
 * the dialog. The page still reserves the card's whole height (wholeHeight),
 * so that cap never makes it reflow.
 */
export function KeySpotCard({ spot, width, onMessage, children }) {
  const ref = useRef(null)
  const box = keySpotCardBox(spot.rect, width, spot.clip)
  const spotRef = useRef(spot)
  spotRef.current = spot
  const { doc, id } = spot
  useEffect(() => {
    const node = ref.current
    if (!node) return undefined
    // The document this card reports to, held for its cleanup as well: by
    // then the ref may already name a promoted frame's spot of the same id.
    const owner = spotRef.current
    const send = message => onMessage?.(owner, message)
    let last = -1
    const report = () => {
      const height = wholeHeight(node)
      if (height !== last) { last = height; send({ type: 'moebius:key-spot-size', height }) }
    }
    report()
    // The card's box (capped) and its content (its whole height) both count.
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(report)
    observer?.observe(node)
    if (node.firstElementChild) observer?.observe(node.firstElementChild)
    return () => { observer?.disconnect(); send({ type: 'moebius:key-spot-size', height: 0 }) }
  }, [doc, id, onMessage])
  const reveal = event => {
    const node = ref.current
    // Keyboard focus only: a pointer already sees what it taps, and a page
    // scrolled under it would wake the answer guard mid-tap.
    if (!node || !focusVisible(event.target)) return
    const card = node.getBoundingClientRect()
    const target = event.target.getBoundingClientRect()
    onMessage?.(spotRef.current, {
      type: 'moebius:key-spot-reveal',
      height: wholeHeight(node),
      from: Math.max(0, Math.floor(target.top - card.top) - KEY_SPOT_REVEAL_MARGIN),
      to: Math.ceil(target.bottom - card.top) + KEY_SPOT_REVEAL_MARGIN,
    })
  }
  // The part of the canvas the spot shows in, or all of it for a frame that
  // reports no clip.
  const band = spot.clip
    ? { top: spot.clip.top, left: spot.clip.left,
      width: spot.clip.right - spot.clip.left, height: spot.clip.bottom - spot.clip.top }
    : { top: 0, left: 0, width: '100%', height: '100%' }
  return (
    <div className="app-key-request__spot-clip" style={band}>
      <section ref={ref} className="app-key-request__card app-key-request__card--spot" onFocus={reveal}
        style={{ top: box.top - band.top, left: box.left - band.left, width: box.width, maxHeight: keySpotCardMaxHeight(spot.rect, spot.clip) }}>
        {children}
      </section>
    </div>
  )
}
