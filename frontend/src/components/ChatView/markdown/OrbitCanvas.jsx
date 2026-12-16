/* Share direct manipulation and redraw scheduling across trusted chat scenes. */

import { useEffect, useRef, useState } from 'react'
import { mountOrbitScene } from './orbitScene.js'

const keys = {
  ArrowLeft: { yaw: .22 },
  ArrowRight: { yaw: -.22 },
  ArrowUp: { pitch: -.12 },
  ArrowDown: { pitch: .12 },
  '+': { zoom: 1.12 },
  '=': { zoom: 1.12 },
  '-': { zoom: 1 / 1.12 },
}

// Browsers keep only about 16 WebGL contexts per page and silently drop the
// oldest, so a scene holds one only within a screen of the transcript's view.
function useNearTranscriptView(ref) {
  const [near, setNear] = useState(() => typeof IntersectionObserver === 'undefined')
  useEffect(() => {
    if (typeof IntersectionObserver === 'undefined') return undefined
    const node = ref.current
    // A window margin cannot reach past the transcript's overflow clip.
    const observer = new IntersectionObserver(entries => setNear(entries.at(-1).isIntersecting), {
      root: node.closest('.chat__scroll'),
      rootMargin: '100% 0px',
    })
    observer.observe(node)
    return () => observer.disconnect()
  }, [ref])
  return near
}

/**
 * createScene(canvas) returns { draw(width, height, view), dispose() } or null.
 * A scene that leaves the transcript's view or is drawn again gets a fresh
 * canvas, so disposing a WebGL scene can release the old canvas's context.
 * The stage around it keeps keyboard focus across those replacements.
 */
export default function OrbitCanvas({ createScene, initialView, label, description, className = '' }) {
  const figureRef = useRef(null)
  const stageRef = useRef(null)
  const canvasRef = useRef(null)
  const view = useRef(initialView)
  const changeView = useRef(null)
  const pointers = useRef(new Map())
  const near = useNearTranscriptView(figureRef)
  const [attempt, setAttempt] = useState(0)
  const [unavailable, setUnavailable] = useState(false)
  const [lost, setLost] = useState(false)

  useEffect(() => {
    if (!near || unavailable) return undefined
    const held = pointers.current
    const mounted = mountOrbitScene(canvasRef.current, {
      createScene,
      view,
      onContextChange: drawing => setLost(!drawing),
    })
    if (!mounted) {
      setUnavailable(true)
      return undefined
    }
    changeView.current = mounted.changeView
    return () => {
      changeView.current = null
      // A lost context and held pointers belong to this canvas, not the next.
      setLost(false)
      held.clear()
      mounted.dispose()
    }
  }, [createScene, near, unavailable, attempt])

  return (
    <figure ref={figureRef} className={`md-orbit ${className}`}>
      {unavailable ? <p className="md-orbit__notice" role="status">This browser couldn’t draw the {label}.</p> : (
        <div
          ref={stageRef}
          className="md-orbit__stage"
          role="group"
          tabIndex={0}
          aria-label={`${label}. Drag to rotate. Swipe with two fingers to tilt. Pinch to zoom. Keyboard: arrow keys and plus or minus.`}
          onKeyDown={event => {
            const delta = keys[event.key]
            if (!delta) return
            event.preventDefault()
            changeView.current?.(delta)
          }}
        >
          <canvas
            key={`${near}:${attempt}`}
            ref={canvasRef}
            onPointerDown={event => {
              if (event.button !== 0 || pointers.current.size >= 2) return
              const { pointerId, clientX, clientY } = event
              event.currentTarget.setPointerCapture(pointerId)
              pointers.current.set(pointerId, { x: clientX, y: clientY })
            }}
            onPointerMove={event => {
              const active = pointers.current
              const prior = active.get(event.pointerId)
              if (!prior) return
              const next = { x: event.clientX, y: event.clientY }
              if (active.size === 1) {
                // The scene follows the finger, as if grabbing its near surface.
                changeView.current?.({
                  yaw: (prior.x - next.x) * .012,
                  // Vertical touch gestures belong to the chat's scroll surface.
                  pitch: event.pointerType === 'touch' ? 0 : (next.y - prior.y) * .009,
                })
              }
              active.set(event.pointerId, next)
            }}
            onLostPointerCapture={event => pointers.current.delete(event.pointerId)}
          >{description}</canvas>
        </div>
      )}
      {lost && (
        <p className="md-orbit__notice md-orbit__notice--over" role="status">
          The browser paused the {label}.
          <button type="button" onClick={() => {
            // The button goes away with the notice; keep the keyboard on the scene.
            stageRef.current.focus()
            setAttempt(value => value + 1)
          }}>Draw again</button>
        </p>
      )}
    </figure>
  )
}
