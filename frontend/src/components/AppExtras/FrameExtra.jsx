/* An app's component in its own sandboxed frame. The host gives it a frame
   while it is near the viewport, its place and what the owner used it on;
   what it shows and does is the app's. */
import { Suspense, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { appFrameVersion } from '../../lib/appVersion.js'
import { activeFrames, frameReport, FRAME_FEATURE, FRAME_HEIGHT } from '../../lib/frameExtra.js'
import { ChatSurfaceHiddenContext } from '../ChatView/chatSurfaceHiddenContext.js'
import { RevealInChatContext } from '../ChatView/revealInChat.js'
import { AppCanvas, useTranscriptHostRequest } from '../ChatView/markdown/AppBlockParts.jsx'
import { useNearViewport } from '../ChatView/markdown/blockViewport.js'
import { usePassiveSlot } from '../ChatView/markdown/passiveSlots.js'
import './AppExtras.css'

const NO_ACTIONS = Object.freeze([])
const FEATURES = Object.freeze([FRAME_FEATURE])

/** One frame's life. Remounted, by key, to start the component over. */
function ExtraFrame({ app, data, visible, opened, onHostRequest, onReport, onUnsupported }) {
  const [sessionId] = useState(() => crypto.randomUUID())
  const generation = useRef(null)
  const blockSession = useMemo(() => ({ sessionId, actions: NO_ACTIONS, features: FEATURES, data }), [sessionId, data])
  const onBlockCapability = useCallback((supported, document) => {
    generation.current = document.generation
    if (document.reset) onReport(null)
    if (supported === false) onUnsupported()
  }, [onReport, onUnsupported])
  const onBlockState = useCallback((message, document) => {
    const report = document.generation === generation.current ? frameReport(message, sessionId) : null
    if (report) onReport(report)
  }, [onReport, sessionId])
  return <Suspense fallback={null}>
    <AppCanvas appId={app.id} appName={app.name} appSlug={app.slug} version={appFrameVersion(app)}
      storageGeneration={app.storage_generation} offlineCapable={app.offline_capable === true}
      capabilityContract={app.capability_contract || null} active={false} visible={visible} interactive
      navigationTarget={false} ownerOpened={opened} blockSession={blockSession}
      onBlockState={onBlockState} onBlockCapability={onBlockCapability}
      onFrameError={onUnsupported} onHostRequest={onHostRequest} />
  </Suspense>
}

/** What an opened component leaves when it cannot run. */
export function ExtraFailed({ extra }) {
  return <p className="app-extra__failed" role="status">
    {extra.title} couldn’t open here. Open {extra.app.name} to use it.</p>
}

/** `opened` says a button opened it: it gets a frame at once and keeps it
 *  until it is closed. `onDone(insert)` closes it, and `fallback` replaces one that cannot run. */
export default function FrameExtra({ app, component, place, data, title = component.title, opened = false,
  onDone, onInternalNav, fallback }) {
  const hidden = useContext(ChatSurfaceHiddenContext)
  const reveal = useContext(RevealInChatContext)
  const [nearRef, { near, distance }] = useNearViewport()
  const [node, setNode] = useState(null)
  const ref = useCallback(element => { nearRef(element); setNode(element) }, [nearRef])
  const [id] = useState(() => crypto.randomUUID())
  const [report, setReport] = useState(null)
  const [height, setHeight] = useState(component.height || FRAME_HEIGHT.start)
  const [run, setRun] = useState(0)
  const [asked, setAsked] = useState(false)
  // The verdict belongs to one applied revision; an update is tried again.
  const revision = `${app.contributes.frame_digest}:${appFrameVersion(app)}`
  const [unsupported, setUnsupported] = useState('')
  const payload = useMemo(() => ({ component: component.id, place, data }), [component.id, place, data])
  const active = report?.active === true && !hidden
  const broken = unsupported === revision

  // One in use or opened by a button keeps its frame when it is scrolled away;
  // an idle one in an answer, or any of a chat that is off screen, is let go. One that broke shows its
  // fallback, so its slot goes to the next of the app's components.
  const kept = active || (opened && !hidden && !broken)
  const granted = usePassiveSlot(app.id, { wanted: near && !hidden && !broken, retained: kept, distance, waking: asked })
  const mounted = granted && (near || kept) && !hidden && !broken
  useEffect(() => {
    if (mounted) return
    setReport(null)
    setAsked(false)
  }, [mounted])

  useEffect(() => {
    if (!active) return undefined
    activeFrames.claim(app.id, id)
    const unsubscribe = activeFrames.subscribe(() => {
      const current = activeFrames.current(app.id)
      if (current === null || current === id) return
      // One that acts as soon as it opens would only take the turn back.
      if (opened) { onDone(); return }
      setReport(null)
      setRun(value => value + 1)
    })
    return () => { unsubscribe(); activeFrames.release(app.id, id) }
  }, [active, app.id, id, opened, onDone])

  const onUnsupported = useCallback(() => setUnsupported(revision), [revision])
  const onReport = useCallback(next => {
    if (next?.declined) { onUnsupported(); return }
    if (next?.done && onDone) { onDone(next.insert); return }
    if (next && !next.height) return
    setReport(next)
    if (next) setHeight(next.height)
  }, [onDone, onUnsupported])

  // One the owner opened, or that grew under their hands, is shown whole rather
  // than behind the composer. Any other growth leaves their place alone.
  useEffect(() => { if (opened && node) reveal?.(node) }, [opened, node, reveal])
  const shown = useRef(height)
  useEffect(() => {
    const grew = report?.height > shown.current
    if (report) shown.current = report.height
    if (grew && (opened || node?.contains(node.ownerDocument.activeElement))) reveal?.(node, { grown: true })
  }, [report, node, reveal, opened])

  // One in an answer starts by itself, so it leads elsewhere only from a press
  // or key in it: the frame has the focus, and the browser saw a recent act.
  const hostRequest = useTranscriptHostRequest(onInternalNav)
  const onHostRequest = useCallback((appId, request) => {
    const acted = node?.contains(document.activeElement) && navigator.userActivation?.isActive !== false
    if (!opened && !acted) throw new Error('Open something only when the owner presses for it.')
    return hostRequest(appId, request)
  }, [hostRequest, node, opened])
  if (broken) return fallback
  return <section ref={ref} className="app-extra-frame" aria-label={`${title}, ${app.name}`} style={{ height }}>
    {mounted ? <div className={`app-extra-frame__frame${report ? '' : ' is-starting'}`}>
      <ExtraFrame key={`${revision}:${run}`} app={app} data={payload} visible={!hidden} opened={opened}
        onHostRequest={onHostRequest} onReport={onReport} onUnsupported={onUnsupported} />
    </div> : null}
    {report ? null
      : near && !granted ? <button type="button" className="app-extra-frame__start" onClick={() => setAsked(true)}>{title}</button>
        : <span className="app-extra-frame__start" role={mounted ? 'status' : undefined}>{title}</span>}
  </section>
}
