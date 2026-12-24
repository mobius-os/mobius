/* Passive block session: a hidden, inert instance of an admitted app reports
   current state while the block is near the viewport; the host draws every
   control. See building-apps.md "Passive block sessions". */
import { Suspense, useCallback, useEffect, useId, useState } from 'react'
import { Chat, Check } from '@openai/apps-sdk-ui/components/Icon'
import { appFrameVersion } from '../../../lib/appVersion.js'
import useAppBlockSession from '../hooks/useAppBlockSession.js'
import { ASK_LABEL, askMessage, passiveAskAllowed, sessionSnapshot } from './appBlockSession.js'
import { AppBlockLayout, AppCanvas, AppLink, ExternalLinks, StaticAppBlock, StatusPill } from './AppBlockParts.jsx'
import { usePassiveSlot } from './passiveSlots.js'
import { useNearViewport } from './blockViewport.js'
import { useKeptFocus } from './blockFocus.js'
import { passiveBlockMode } from './blockOwnership.js'
import { appBlockChatKey, blockFingerprint, useAppBlockChat } from './appBlockChat.js'
import Spinner from '../../ui/Spinner.jsx'

export { passiveBlockMode }

/** Whether an element is actually on screen in a visible document (no
 *  prefetch margin), as `{ showing, visible }`. The observation belongs to the
 *  showing it was made for: on a new showing it starts unseen and a fresh
 *  observer reports the element's position after that showing's layout, so a
 *  previous showing's intersection is never borrowed. */
export function useOnScreen(showing) {
  const [node, setNode] = useState(null)
  const [seen, setSeen] = useState({ showing: null, intersecting: false })
  const [documentVisible, setDocumentVisible] = useState(() =>
    typeof document === 'undefined' || document.visibilityState === 'visible')
  useEffect(() => {
    setSeen({ showing, intersecting: false })
    if (!node || !showing || typeof IntersectionObserver === 'undefined') return undefined
    const observer = new IntersectionObserver(entries => setSeen({ showing, intersecting: entries.at(-1).isIntersecting }))
    observer.observe(node)
    return () => observer.disconnect()
  }, [node, showing])
  useEffect(() => {
    const update = () => setDocumentVisible(document.visibilityState === 'visible')
    document.addEventListener('visibilitychange', update)
    return () => document.removeEventListener('visibilitychange', update)
  }, [])
  return [setNode, { showing: seen.showing, visible: seen.intersecting && documentVisible }]
}

/** No new owner event while one awaits acknowledgement, an action is busy,
 *  or admission was withdrawn under an unresolved session. */
export function sessionLocked(session, admitted) {
  return !admitted || (!session.authoritative && !session.canWake) || session.state?.loading || session.awaitingAck || Boolean(session.state?.actions.some(action => action.busy))
}


/** Host-drawn controls for one app action. The block's saved actions are
 *  history until a document reports. An action from the app's saved display
 *  can only wake the block (useAppBlockSession requestEvent), never confirm
 *  or cancel. Confirm takes the action's own fixed-size place; "Not now"
 *  sits beside it. A `direct` confirmation is one button under the action's
 *  own label, armed exactly like Confirm. An `open` action is a plain
 *  link to the block in its app (`openHref`) and sends no event. */
export function SessionControls({ target, state, locked, confirmArmed = false, confirmRef = null, onEvent,
  openHref = '', onInternalNav = null }) {
  const waitingId = useId()
  if (!state) return <span className="md-app-block__pending" role="status">Loading…</span>
  if (state.hidden) return null
  // Only assistive technology hears why an otherwise ready Confirm waits.
  const waiting = state.confirming && Boolean(state.confirmation) && !confirmArmed && !locked
  const control = state.confirming && state.direct
    ? <span className="md-app-block__controls">
      <button ref={confirmRef} type="button" className="md-app-block__action"
        disabled={locked || state.disabled || !state.confirmation || !confirmArmed}
        aria-describedby={waiting ? waitingId : undefined}
        onClick={() => onEvent(target.intent, 'confirm')}>{state.label || target.label}</button>
      {waiting ? <span id={waitingId} className="md-app-block__sr-only">
        {state.label || target.label} turns on once the first and last rows above have been on screen.</span> : null}
    </span>
    : state.confirming
    ? <span className="md-app-block__controls">
      <button type="button" className="md-app-block__cancel" disabled={locked}
        onClick={() => onEvent(target.intent, 'cancel')}>Not now</button>
      <button ref={confirmRef} type="button" className="md-app-block__action"
        disabled={locked || state.disabled || !state.confirmation || !confirmArmed}
        aria-describedby={waiting ? waitingId : undefined}
        onClick={() => onEvent(target.intent, 'confirm')}>Confirm</button>
      {waiting ? <span id={waitingId} className="md-app-block__sr-only">
        Confirm turns on once the first and last rows above have been on screen.</span> : null}
    </span>
    : state.open && openHref
      ? <AppLink className="md-app-block__action is-secondary" href={openHref} onInternalNav={onInternalNav}>
        {state.label || target.label}</AppLink>
      : <button type="button" className="md-app-block__action" disabled={locked || state.disabled}
        aria-busy={state.busy || undefined} title={state.label || target.label}
        onClick={() => onEvent(target.intent, 'activate')}>
        {state.busy ? <Spinner size={14} /> : null}
        {state.label || target.label}</button>
  return <div className="md-app-block__session">
    <div className="md-app-block__session-row">
      <StatusPill status={state.status} tone={state.statusTone} />
      <ExternalLinks links={state.links} />
      {control}
    </div>
    {/* A confirmation's own rows replace the note; one that cannot be shown
        (incomplete or ambiguous) says why here. */}
    {state.note && !state.confirmation ? <p className={`md-app-block__note is-${state.tone}`} role="status">{state.note}</p> : null}
  </div>
}

/** The ask this block may draw now, or null: only one its admitted app
 *  reported, live or as the block's saved display (a tap on a saved ask is
 *  checked against the woken document's ask before anything is sent,
 *  useAppBlockSession requestAsk), on the newest block of
 *  its kind in the chat the transcript attests, outside recovery. The parser
 *  already drops an ask while an action confirms or is busy. */
export function blockAsk({ state, admitted, allowed, context }) {
  return state?.ask && admitted && allowed && Boolean(context?.chatId) && context.latest === true && !state.recoveryPending
    ? state.ask : null
}

const ASK_LABELS = { sending: 'Requesting…', asked: 'Requested in chat', already: 'Requested in chat' }
const ASK_WAIT = { sending: 'Sending a request to the agent in this chat.', asked: 'The request is in this chat.',
  already: 'This chat already has this request.' }

/** The host's ask control (`ask-v1`): its label is the host's, and one tap
 *  sends the host-written request (askMessage) into this chat as the owner's
 *  own visible message. It sends the app no event. `status` is the chat's
 *  state for this card (appBlockChat.js askState). */
export function AskControl({ status, locked, onAsk }) {
  const waitingId = useId()
  const waiting = status !== 'ready'
  const sending = status === 'sending'
  // A request already in the chat is a settled state, not a faded button.
  const settled = status === 'asked' || status === 'already'
  return <span className="md-app-block__controls">
    <button type="button" className={`md-app-block__action is-ask${sending ? ' is-requesting' : ''}${settled ? ' is-settled' : ''}`}
      disabled={locked || waiting} aria-busy={sending || undefined}
      aria-describedby={waiting ? waitingId : undefined} onClick={onAsk}>
      {sending ? <Spinner size={14} />
        : settled ? <Check width={16} height={16} aria-hidden="true" /> : <Chat width={16} height={16} aria-hidden="true" />}
      {ASK_LABELS[status] || ASK_LABEL}</button>
    {waiting ? <span id={waitingId} className="md-app-block__sr-only">{ASK_WAIT[status]}</span> : null}
    {/* The acknowledgement is announced, not only shown on a disabled button. */}
    <span className="md-app-block__sr-only" role="status">{settled ? ASK_WAIT[status] : ''}</span>
  </span>
}

/** The passive block for one parsed session state. The parser allows at most
 *  one enabled confirmation; while it is open its app-supplied list is the
 *  block's only rows, with one Not now/Confirm (sessionSnapshot), and
 *  `listEdgeRefs` observes the list's two ends. `ask` is the host's ask
 *  control when one may be drawn; it replaces every app control. */
export function PassiveBlockView({ block, app, state, locked, confirmArmed = false, onEvent, onInternalNav,
  sectionRef = null, confirmRef = null, listEdgeRefs = null, notice = '', onJump = null, ask = null, children = null }) {
  const actionState = key => state?.actions.find(action => action.key === key) || null
  // A hidden action leaves no control, so its footer is not drawn either.
  const actionFor = target => target && !ask && !actionState(target.intent)?.hidden
    ? <SessionControls target={target} state={actionState(target.intent)} locked={locked}
      confirmArmed={confirmArmed} confirmRef={confirmRef} onEvent={onEvent} openHref={block.href} onInternalNav={onInternalNav} />
    : null
  const snapshot = sessionSnapshot(block, state)
  const count = snapshot.confirmation ? snapshot.items.length : 0
  return <AppBlockLayout block={snapshot} app={app} onInternalNav={onInternalNav} ask={ask}
    actionFor={actionFor} summary={state?.summary || ''} sectionRef={sectionRef} listEdgeRefs={listEdgeRefs} onJump={onJump}>
    {/* Always present, so the polite announcement is heard when the rows change. */}
    <p className="md-app-block__sr-only" role="status">
      {count ? `${app.name} lists ${count} ${count === 1 ? 'item' : 'items'} to confirm.` : state?.title || ''}</p>
    {notice ? <p className="md-app-block__notice" role="status">{notice}</p> : null}
    {state?.notice ? <p className="md-app-block__notice" role="status">{state.notice}</p> : null}
    {children}
  </AppBlockLayout>
}

/** No host-request handler: AppCanvas refuses every request from this hidden canvas. */
function SessionHost({ app, session }) {
  return <div className="md-app-block__session-host" aria-hidden="true" inert>
    <Suspense fallback={null}>
      <AppCanvas appId={app.id} appName={app.name} appSlug={app.slug} version={appFrameVersion(app)}
        storageGeneration={app.storage_generation} offlineCapable={app.offline_capable === true}
        capabilityContract={app.capability_contract || null} active={false} visible={false} interactive={false}
        navigationTarget={false} blockSession={session.blockSession} blockEvent={session.event} blockRefresh={session.blockRefresh}
        onBlockState={session.onBlockState} onBlockCapability={session.onBlockCapability} />
    </Suspense>
  </div>
}

/** Bring the newest block into view and move keyboard focus to it, without
 *  animation when the reader prefers reduced motion. */
export function jumpTo(node) {
  if (!node) return
  const reduce = typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  node.scrollIntoView({ block: 'center', behavior: reduce ? 'auto' : 'smooth' })
  if (!node.hasAttribute('tabindex')) node.setAttribute('tabindex', '-1')
  node.focus({ preventScroll: true })
}

export const ADMISSION_WITHDRAWN = name =>
  `${name} can no longer run in this chat. Open ${name} to check the result of the last action before trying again.`

/** Whether the owner still has to act on this block: it is the newest of its
 *  kind, in the chat's last message, and it draws a control the owner can press
 *  now. The controls are the ones PassiveBlockView draws (the snapshot's block
 *  and item actions, so an item action replaced by the app's own rows is not
 *  one), and none is pressable while the session is locked. A control that
 *  only opens the app, one that is busy, hidden or disabled, and the host's own
 *  ask (an offer, not a pending step) do not count, so a sent or settled block
 *  stops waiting by itself. */
export function blockAwaitsOwner({ block, state, admitted, context, ask, locked = false }) {
  if (!state || !admitted || locked || ask || state.recoveryPending) return false
  if (context?.latest !== true || context.tail !== true) return false
  const snapshot = sessionSnapshot(block, state)
  return [snapshot.action, ...snapshot.items.map(item => item.action)].some(target => {
    const action = target && state.actions.find(candidate => candidate.key === target.intent)
    return Boolean(action) && !action.hidden && !action.disabled && !action.busy && !action.open
  })
}

export default function PassiveAppBlock({ block, app, onInternalNav, admitted = true }) {
  const [nearRef, { near, distance }] = useNearViewport()
  // The transcript attests which chat this block is in and whether it is that
  // chat's newest block of its app and intent; the block's JSON cannot.
  const chat = useAppBlockChat(appBlockChatKey(block))
  const chatRef = chat.ref
  const [sectionNode, setSectionNode] = useState(null)
  const sectionRef = useCallback(node => { nearRef(node); chatRef(node); setSectionNode(node) }, [nearRef, chatRef])
  // A control that vanishes under keyboard focus (Send becoming Confirm, an
  // action hidden while it works) leaves focus in the block (blockFocus.js).
  useKeptFocus(sectionNode)
  // Observers follow the committed showing (set after it renders).
  const [showing, setShowing] = useState(null)
  const [confirmRef, confirmView] = useOnScreen(showing)
  const [listStartRef, listStartView] = useOnScreen(showing)
  const [listEndRef, listEndView] = useOnScreen(showing)
  const listEdgeRefs = { start: listStartRef, end: listEndRef }
  const [retained, setRetained] = useState(false)
  const [wantsFrame, setWantsFrame] = useState(true)
  const [waking, setWaking] = useState(false)
  const [staticOpen, setStaticOpen] = useState(false)
  // Without admission no new frame starts; a retained one keeps its own. A
  // tapped sleeping block gets a frame ahead of idle ones (passiveSlots.js).
  const granted = usePassiveSlot(app.id, { wanted: admitted && near && wantsFrame && !staticOpen, retained, distance, waking })
  const askAllowed = passiveAskAllowed(app)
  const session = useAppBlockSession({ block, near: admitted && near && !staticOpen, granted,
    revision: `${app.passive_block_module_digest}:${appFrameVersion(app)}`,
    confirmView, listStartView, listEndView, admitted, context: chat.context, refresh: chat.refresh, ask: askAllowed })
  useEffect(() => setShowing(session.showing), [session.showing])
  useEffect(() => setRetained(session.retained), [session.retained])
  useEffect(() => setWantsFrame(session.wantsFrame), [session.wantsFrame])
  useEffect(() => setWaking(session.waking), [session.waking])
  const ask = blockAsk({ state: session.displayState, admitted, allowed: askAllowed, context: chat.context })
  const awaitsOwner = blockAwaitsOwner({ block, state: session.displayState, admitted, context: chat.context, ask,
    locked: sessionLocked(session, admitted) })
  const { setWaiting } = chat
  useEffect(() => { setWaiting(awaitsOwner ? app.name : '') }, [setWaiting, awaitsOwner, app.name])
  if (passiveBlockMode({ admitted, supported: session.supported, near, granted, retained: session.retained, staticOpen, hasPresentation: Boolean(session.displayState) }) === 'static') {
    return <StaticAppBlock block={block} app={app} appsLoading={false} onInternalNav={onInternalNav}
      sectionRef={sectionRef} onOpenChange={setStaticOpen} />
  }
  return <PassiveBlockView block={block} app={app} state={session.displayState} locked={sessionLocked(session, admitted)}
    confirmArmed={admitted && session.confirmArmed} notice={admitted ? '' : ADMISSION_WITHDRAWN(app.name)}
    onEvent={session.requestEvent} onInternalNav={onInternalNav} sectionRef={sectionRef}
    confirmRef={confirmRef} listEdgeRefs={listEdgeRefs}
    ask={ask ? <AskControl status={chat.askState({ fingerprint: blockFingerprint(block), refs: ask.refs })} locked={sessionLocked(session, admitted)}
      onAsk={() => session.requestAsk(current => { void chat.ask({ message: askMessage(block.app, current), fingerprint: blockFingerprint(block), refs: current.refs }) })} /> : null}
    onJump={chat.context?.latest === false ? () => jumpTo(chat.newestNode()) : null}>
    {session.frameMounted ? <SessionHost app={app} session={session} /> : null}
  </PassiveBlockView>
}
