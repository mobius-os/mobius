/* Run one trusted scene on one canvas: draw on demand, follow the canvas size
   and input, and draw again when the browser restores a lost WebGL context. */

import { bindOrbitTouch } from './orbitTouch.js'

const clamp = (value, min, max) => Math.min(max, Math.max(min, value))

/**
 * `view` is a ref ({ current }) so the angle outlives this mount. Returns null
 * when the scene cannot start (for example, no WebGL), otherwise
 * { changeView, dispose }. `onContextChange(false)` reports a lost context and
 * `onContextChange(true)` its restoration.
 */
export function mountOrbitScene(canvas, { createScene, view, onContextChange }) {
  let scene
  try { scene = createScene(canvas) } catch { return null }
  if (!scene) return null

  let frame = null
  const draw = () => {
    frame = null
    const { clientWidth: width, clientHeight: height } = canvas
    if (width && height) scene.draw(width, height, view.current)
  }
  const redraw = () => {
    if (frame === null) frame = requestAnimationFrame(draw)
  }
  const changeView = ({ yaw = 0, pitch = 0, zoom = 1 }) => {
    const prior = view.current
    view.current = {
      yaw: prior.yaw + yaw,
      pitch: clamp(prior.pitch + pitch, .28, 1.35),
      zoom: clamp(prior.zoom * zoom, .65, 1.6),
    }
    redraw()
  }
  const contextLost = event => {
    // Asks the browser to restore the context rather than leave it dead.
    event.preventDefault()
    onContextChange(false)
  }
  // A still scene has no animation loop, so nothing else would repaint it.
  const contextRestored = () => {
    onContextChange(true)
    redraw()
  }

  canvas.addEventListener('webglcontextlost', contextLost)
  canvas.addEventListener('webglcontextrestored', contextRestored)
  const resizes = new ResizeObserver(redraw)
  resizes.observe(canvas)
  const unbindTouch = bindOrbitTouch(canvas, changeView)
  redraw()

  return {
    changeView,
    dispose() {
      // Stop listening first: releasing a WebGL context reports it as lost.
      canvas.removeEventListener('webglcontextlost', contextLost)
      canvas.removeEventListener('webglcontextrestored', contextRestored)
      resizes.disconnect()
      unbindTouch()
      if (frame !== null) cancelAnimationFrame(frame)
      scene.dispose?.()
    },
  }
}
