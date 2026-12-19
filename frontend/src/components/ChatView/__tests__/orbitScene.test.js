/* A mounted scene repaints after its graphics context returns and releases
   its context without reporting its own release as a loss. */

import test, { afterEach, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { mountOrbitScene } from '../markdown/orbitScene.js'

let frames
beforeEach(() => {
  frames = []
  globalThis.requestAnimationFrame = callback => frames.push(callback)
  globalThis.cancelAnimationFrame = () => {}
  globalThis.ResizeObserver = class { observe() {} disconnect() {} }
})
afterEach(() => {
  delete globalThis.requestAnimationFrame
  delete globalThis.cancelAnimationFrame
  delete globalThis.ResizeObserver
})

const flush = () => frames.splice(0).forEach(callback => callback())

function mount() {
  const canvas = Object.assign(new EventTarget(), { clientWidth: 400, clientHeight: 200 })
  const draws = []
  const contexts = []
  const view = { current: { yaw: 0, pitch: .5, zoom: 1 } }
  const scene = {
    draw: (width, height, angle) => draws.push(angle),
    // As WebGLRenderer.forceContextLoss does when a scene is released.
    dispose: () => canvas.dispatchEvent(new Event('webglcontextlost', { cancelable: true })),
  }
  const mounted = mountOrbitScene(canvas, { createScene: () => scene, view, onContextChange: drawing => contexts.push(drawing) })
  return { canvas, draws, contexts, mounted }
}

test('a restored graphics context repaints the scene at its current angle', () => {
  const { canvas, draws, contexts, mounted } = mount()
  flush()
  const lost = new Event('webglcontextlost', { cancelable: true })
  canvas.dispatchEvent(lost)
  assert.equal(lost.defaultPrevented, true)
  mounted.changeView({ yaw: .25 })
  flush()
  draws.length = 0
  canvas.dispatchEvent(new Event('webglcontextrestored'))
  flush()
  assert.deepEqual(contexts, [false, true])
  assert.deepEqual(draws, [{ yaw: .25, pitch: .5, zoom: 1 }])
})

test('releasing a scene does not report its own context release as a loss', () => {
  const { contexts, mounted } = mount()
  mounted.dispose()
  assert.deepEqual(contexts, [])
})

test('a scene that cannot start reports that it is unavailable', () => {
  const canvas = new EventTarget()
  const view = { current: {} }
  assert.equal(mountOrbitScene(canvas, { createScene: () => { throw Error('no WebGL') }, view }), null)
  assert.equal(mountOrbitScene(canvas, { createScene: () => null, view }), null)
})
