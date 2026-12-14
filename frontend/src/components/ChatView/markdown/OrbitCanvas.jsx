/* Share direct manipulation and redraw scheduling across trusted chat scenes. */

import { useEffect, useRef, useState } from 'react'
import { bindOrbitTouch } from './orbitTouch.js'

const clamp = (value, min, max) => Math.min(max, Math.max(min, value))
const keys = {
  ArrowLeft: { yaw: .22 },
  ArrowRight: { yaw: -.22 },
  ArrowUp: { pitch: -.12 },
  ArrowDown: { pitch: .12 },
  '+': { zoom: 1.12 },
  '=': { zoom: 1.12 },
  '-': { zoom: 1 / 1.12 },
}

export default function OrbitCanvas({ createScene, initialView, label, description, className = '' }) {
  const canvasRef = useRef(null)
  const changeView = useRef(null)
  const pointers = useRef(new Map())
  const [unavailable, setUnavailable] = useState(false)

  useEffect(() => {
    const canvas = canvasRef.current
    let scene
    try { scene = createScene(canvas) } catch {
      setUnavailable(true)
      return
    }
    if (!scene) {
      setUnavailable(true)
      return
    }
    let view = initialView
    let frame = null
    const draw = () => {
      frame = null
      const { clientWidth: width, clientHeight: height } = canvas
      if (width && height) scene.draw(width, height, view)
    }
    const redraw = () => {
      if (frame === null) frame = requestAnimationFrame(draw)
    }
    changeView.current = ({ yaw = 0, pitch = 0, zoom = 1 }) => {
      view = {
        yaw: view.yaw + yaw,
        pitch: clamp(view.pitch + pitch, .28, 1.35),
        zoom: clamp(view.zoom * zoom, .65, 1.6),
      }
      redraw()
    }
    const resizes = new ResizeObserver(redraw)
    const unbindTouch = bindOrbitTouch(canvas, changeView.current)
    resizes.observe(canvas)
    redraw()
    return () => {
      resizes.disconnect()
      unbindTouch()
      if (frame !== null) cancelAnimationFrame(frame)
      changeView.current = null
      scene.dispose?.()
    }
  }, [createScene, initialView])

  return (
    <figure className={`md-orbit ${className}`}>
      {unavailable ? <p role="status">This browser couldn’t draw {label.toLowerCase()}.</p> : (
        <canvas
          ref={canvasRef}
          tabIndex={0}
          aria-label={`${label}. Drag to rotate. Swipe with two fingers to tilt. Pinch to zoom. Keyboard: arrow keys and plus or minus.`}
          onKeyDown={event => {
            const delta = keys[event.key]
            if (!delta) return
            event.preventDefault()
            changeView.current?.(delta)
          }}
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
      )}
    </figure>
  )
}
