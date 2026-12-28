/* What apps draw over a new chat while its first message is written
   (building-apps.md "Drawing over a new chat"). Each is a component in the
   app's own sandboxed frame, see-through, and out of reach of taps, focus and
   screen readers: the chat works as if it were not there. What it is told is
   `layerScene`'s to say. Nothing loads until something is written. */
import { Suspense, useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'
import { runningLayers } from '../../lib/appExtras.js'
import { appFrameVersion } from '../../lib/appVersion.js'
import { FRAME_FEATURE, layerReport, layerScene } from '../../lib/frameExtra.js'
import { AppCanvas } from '../ChatView/markdown/AppBlockParts.jsx'
import { useAppExtras } from './appExtrasContext.js'
import useNewChatScene from './useNewChatScene.js'
import './AppExtras.css'

const GOODBYE_MS = 2500
const FEATURES = Object.freeze([FRAME_FEATURE])
const NOTHING = Object.freeze([])

const movePicture = (image, turn, scale) => { if (image) Object.assign(image.style, { rotate: turn, scale }) }

function Layer({ id, app, component, readsDraft, scene, onEnd }) {
  const [sessionId] = useState(() => crypto.randomUUID())
  const [ready, setReady] = useState(false)
  const generation = useRef(null)
  const root = useRef(null)
  const moved = useRef(null) // the greeting's picture, once the app moves it
  const onDone = useCallback(() => onEnd(id), [onEnd, id])
  // By value: an app is told only of a change in what it may know, or each
  // message would itself be a keystroke.
  const known = JSON.stringify(layerScene(scene, readsDraft))
  const data = useMemo(() => ({ component: component.id, place: 'new-chat', data: JSON.parse(known) }), [component.id, known])
  const blockSession = useMemo(() => ({ sessionId, actions: NOTHING, features: FEATURES, data }), [sessionId, data])
  const onBlockCapability = useCallback((supported, document) => {
    generation.current = document.generation
    if (document.reset) setReady(false)
    if (supported === false) onDone()
  }, [onDone])
  const onBlockState = useCallback((message, document) => {
    const report = document.generation === generation.current ? layerReport(message, sessionId) : null
    if (report?.done) onDone()
    else if (report) {
      setReady(true)
      if (!report.picture || !root.current) return
      // Straight to the page: it comes with every frame the app draws.
      moved.current = root.current.parentElement.querySelector('.chat__empty-glyph')
      movePicture(moved.current, `${report.picture.turn}deg`, String(report.picture.scale))
    }
  }, [onDone, sessionId])
  useEffect(() => () => movePicture(moved.current, '', ''), [])
  // Unseen until it draws, so nothing AppCanvas shows while loading, or
  // instead of an app that cannot open, ever covers the chat. `visible` is what
  // lets an app ask the owner things, copy, and use the microphone or camera;
  // nobody can answer or stop a layer, so it has only the frame's.
  return <div ref={root} className={`new-chat-layer${ready ? '' : ' is-starting'}`} aria-hidden="true" inert>
    <Suspense fallback={null}>
      <AppCanvas appId={app.id} appName={app.name} appSlug={app.slug} version={appFrameVersion(app)}
        storageGeneration={app.storage_generation} offlineCapable={app.offline_capable === true}
        capabilityContract={app.capability_contract || null} active={false} visible={false} frameVisible interactive={false}
        navigationTarget={false} blockSession={blockSession} onBlockState={onBlockState}
        onBlockCapability={onBlockCapability} onFrameError={onDone} onAppError={onDone} />
    </Suspense>
  </div>
}

/** `active` while the chat is new and empty. Once its first message is sent a
 *  layer is told it is `leaving` and has a moment to finish. */
function Layers({ layers, text, active, onGone }) {
  const anchor = useRef(null)
  const scene = useNewChatScene(anchor, { text, active })
  const [ended, onEnd] = useReducer((list, id) => (
    list.some(end => end.id === id) ? list : [...list, { id, leaving: !active }]), NOTHING)
  useEffect(() => {
    if (active) return undefined
    const timer = setTimeout(onGone, GOODBYE_MS)
    return () => clearTimeout(timer)
  }, [active, onGone])
  return <>
    <span ref={anchor} hidden />
    {scene && runningLayers(layers, ended).map(layer => (
      <Layer key={layer.id} {...layer} scene={scene} onEnd={onEnd} />
    ))}
  </>
}

export default function NewChatLayers({ text, active, hidden }) {
  const extras = useAppExtras()
  const layers = useMemo(() => extras.layers.map(({ app, component, readsDraft }) => ({
    // An update starts over, also one that could not draw.
    id: `${app.slug}/${component.id}:${app.contributes.frame_digest}`, app, component, readsDraft,
  })), [extras])
  const [out, setOut] = useState(false)
  // A refused send brings the new chat back. The drawings start over: one may
  // have finished its goodbye, or be about to.
  const [turn, setTurn] = useState({ active, count: 0 })
  if (turn.active !== active) setTurn({ active, count: turn.count + (active ? 1 : 0) })
  const last = useRef(text)
  useEffect(() => {
    const typed = text !== last.current
    last.current = text
    if (hidden) setOut(false) // no frame outlives its screen; writing on brings it back
    else if (typed && active && text.trim()) setOut(true)
  }, [text, active, hidden])
  const onGone = useCallback(() => setOut(false), [])
  if (!out || hidden || !layers.length) return null
  return <Layers key={turn.count} layers={layers} text={text} active={active} onGone={onGone} />
}
