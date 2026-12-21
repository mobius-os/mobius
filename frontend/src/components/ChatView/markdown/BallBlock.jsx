/* A native Three.js beach ball resting on a soft shadow. */

import * as THREE from 'three'
import OrbitCanvas from './OrbitCanvas.jsx'
import { BALL, ballColorAt } from './ball.js'

const initialView = { yaw: Math.PI / 5, pitch: .5, zoom: 1 }
const orbitTarget = new THREE.Vector3(0, 0, BALL.radius * .92)

/* Colour each triangle by its centre so panel seams stay crisp. */
function ballGeometry() {
  const geometry = new THREE.SphereGeometry(BALL.radius, 192, 96).toNonIndexed()
  geometry.rotateX(Math.PI / 2)
  const position = geometry.getAttribute('position')
  const colors = new Float32Array(position.count * 3)
  const color = new THREE.Color()
  for (let i = 0; i < position.count; i += 3) {
    let x = 0, y = 0, z = 0
    for (let k = 0; k < 3; k++) {
      x += position.getX(i + k); y += position.getY(i + k); z += position.getZ(i + k)
    }
    color.setHex(ballColorAt(x, y, z))
    for (let k = 0; k < 3; k++) colors.set([color.r, color.g, color.b], (i + k) * 3)
  }
  geometry.setAttribute('color', new THREE.BufferAttribute(colors, 3))
  geometry.translate(0, 0, BALL.radius)
  return geometry
}

function shadowTexture() {
  const side = 64
  const rgba = new Uint8Array(side * side * 4)
  for (let y = 0; y < side; y++) {
    for (let x = 0; x < side; x++) {
      const r = Math.hypot((x + .5) / side * 2 - 1, (y + .5) / side * 2 - 1)
      rgba.set([0, 0, 0, Math.round(255 * Math.max(0, 1 - r) ** 1.6)], (y * side + x) * 4)
    }
  }
  const texture = new THREE.DataTexture(rgba, side, side)
  texture.magFilter = THREE.LinearFilter
  texture.minFilter = THREE.LinearFilter
  texture.needsUpdate = true
  return texture
}

function createScene(canvas) {
  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: 'low-power' })
  renderer.setClearColor(0x000000, 0)
  renderer.toneMapping = THREE.ACESFilmicToneMapping
  const scene = new THREE.Scene()
  const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, .1, 60)
  camera.up.set(0, 0, 1)
  const blur = shadowTexture()

  scene.add(new THREE.Mesh(ballGeometry(), new THREE.MeshPhysicalMaterial({
    vertexColors: true, roughness: .32, clearcoat: 1, clearcoatRoughness: .12,
  })))
  const shadow = new THREE.Mesh(new THREE.PlaneGeometry(BALL.radius * 3.4, BALL.radius * 3.4), new THREE.MeshBasicMaterial({
    map: blur, transparent: true, opacity: .42, depthWrite: false,
  }))
  shadow.position.z = .005
  scene.add(shadow)

  scene.add(new THREE.HemisphereLight(0xfff4e2, 0x50606b, 1.25))
  const key = new THREE.DirectionalLight(0xfff0dc, 2.3)
  key.position.set(4, 2.5, 7)
  const rim = new THREE.DirectionalLight(0xa9d2f5, 1.1)
  rim.position.set(-5, -2, 3)
  scene.add(key, rim)

  return {
    draw(width, height, view) {
      const dpr = Math.min(window.devicePixelRatio || 1, 2)
      if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
        renderer.setDrawingBufferSize(width, height, dpr)
      }
      const aspect = width / height
      const half = Math.max(2.5, 2.3 / aspect)
      camera.left = -half * aspect
      camera.right = half * aspect
      camera.top = half
      camera.bottom = -half
      camera.zoom = view.zoom
      const plane = 14 * Math.cos(view.pitch)
      camera.position.set(plane * Math.cos(view.yaw), plane * Math.sin(view.yaw), orbitTarget.z + 14 * Math.sin(view.pitch))
      camera.lookAt(orbitTarget)
      camera.updateProjectionMatrix()
      renderer.render(scene, camera)
    },
    dispose() {
      const resources = new Set([blur])
      scene.traverse(object => {
        if (object.geometry) resources.add(object.geometry)
        if (object.material) resources.add(object.material)
      })
      resources.forEach(resource => resource.dispose())
      renderer.dispose()
      // A canvas that left the page frees its context slot now, not when it
      // is collected. One still in the page may host the scene again.
      if (!canvas.isConnected) renderer.forceContextLoss()
    },
  }
}

export default function BallBlock() {
  return <OrbitCanvas
    createScene={createScene}
    initialView={initialView}
    className="md-orbit--ball"
    label="3D beach ball"
    description="A glossy beach ball with red, blue and yellow panels between white stripes, resting on a soft shadow."
  />
}
