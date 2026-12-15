/* A native Three.js rendering of the supplied mathematical Christmas tree. */

import * as THREE from 'three'
import OrbitCanvas from './OrbitCanvas.jsx'
import { garlandPoint, TREE, treeOrnaments, treeRadius } from './christmasTree.js'

const initialView = { yaw: Math.PI / 4, pitch: Math.asin(1 / Math.sqrt(3)), zoom: 1 }
const orbitTarget = new THREE.Vector3(0, 0, 4.15)

function boughGeometry() {
  const rings = 168, slices = 96
  const positions = [], colors = [], indices = []
  const shadow = new THREE.Color(0x0d402b)
  const tip = new THREE.Color(0x397a52)
  for (let level = 0; level < rings; level++) {
    const t = level / rings
    const z = TREE.height * t, r = treeRadius(z)
    const ridge = .5 + .5 * Math.sin(2 * Math.PI * TREE.tiers * t)
    for (let slice = 0; slice < slices; slice++) {
      const theta = 2 * Math.PI * slice / slices
      positions.push(r * Math.cos(theta), r * Math.sin(theta), z)
      const grain = .035 * (1 + Math.sin(theta * 13 + 28 * t) * Math.cos(45 * t + theta * 5))
      const green = shadow.clone().lerp(tip, .40 * t + .22 * ridge + grain)
      colors.push(green.r, green.g, green.b)
      const a = level * slices + slice
      const b = level * slices + (slice + 1) % slices
      if (level < rings - 1) {
        indices.push(a, b, a + slices, b, b + slices, a + slices)
      } else {
        indices.push(a, b, rings * slices)
      }
    }
  }
  positions.push(0, 0, TREE.height)
  colors.push(tip.r, tip.g, tip.b)
  const geometry = new THREE.BufferGeometry()
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3))
  geometry.setAttribute('color', new THREE.Float32BufferAttribute(colors, 3))
  geometry.setIndex(indices)
  geometry.computeVertexNormals()
  return geometry
}

function radialTexture() {
  const side = 32
  const rgba = new Uint8Array(side * side * 4)
  for (let y = 0; y < side; y++) {
    for (let x = 0; x < side; x++) {
      const r = Math.hypot((x + .5) / side * 2 - 1, (y + .5) / side * 2 - 1)
      const alpha = Math.max(0, 1 - r)
      rgba.set([255, 255, 255, Math.round(255 * alpha ** 2)], (y * side + x) * 4)
    }
  }
  const texture = new THREE.DataTexture(rgba, side, side)
  texture.magFilter = THREE.LinearFilter
  texture.minFilter = THREE.LinearFilter
  texture.needsUpdate = true
  return texture
}

function ornaments(scene) {
  const ornaments = treeOrnaments()
  const dot = new THREE.SphereGeometry(1, 16, 10)
  const matrix = new THREE.Matrix4()
  const colors = [0xe9424f, 0xffc258, 0x4b9dff]
  colors.forEach((color, index) => {
    const items = ornaments.filter(item => item.color === index)
    const beads = new THREE.InstancedMesh(dot, new THREE.MeshStandardMaterial({
      color, emissive: color, emissiveIntensity: .12, roughness: .28, metalness: .22,
    }), items.length)
    items.forEach(({ position, size }, i) => {
      matrix.makeScale(size, size, size).setPosition(...position)
      beads.setMatrixAt(i, matrix)
    })
    scene.add(beads)
  })
}

function garland(scene, glimmer) {
  const path = Array.from({ length: 701 }, (_, i) => new THREE.Vector3(...garlandPoint(i / 700)))
  scene.add(new THREE.Line(
    new THREE.BufferGeometry().setFromPoints(path),
    new THREE.LineBasicMaterial({ color: 0xc98e39, transparent: true, opacity: .76 }),
  ))
  const lamps = path.filter((_, i) => i % 5 === 0)
  const lightGeometry = new THREE.BufferGeometry().setFromPoints(lamps)
  // Orthographic points use screen pixels, so the lights stay legible in chat.
  scene.add(new THREE.Points(lightGeometry, new THREE.PointsMaterial({
    size: 14, color: 0xffae4d, map: glimmer, opacity: .90,
    transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
  })))
  scene.add(new THREE.Points(lightGeometry, new THREE.PointsMaterial({
    size: 5, color: 0xffe6ad, map: glimmer,
    transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
  })))
}

function starTopper(scene) {
  const star = new THREE.Shape()
  for (let point = 0; point < 10; point++) {
    const theta = Math.PI / 2 + point * Math.PI / 5
    const radius = point % 2 === 0 ? .66 : .275
    const x = radius * Math.cos(theta), y = radius * Math.sin(theta)
    if (point === 0) star.moveTo(x, y)
    else star.lineTo(x, y)
  }
  star.closePath()
  const geometry = new THREE.ExtrudeGeometry(star, {
    depth: .14, bevelEnabled: true, bevelSize: .065, bevelThickness: .06, bevelSegments: 2,
  })
  geometry.translate(0, 0, -.07)
  geometry.rotateX(Math.PI / 2)
  geometry.rotateZ(initialView.yaw + Math.PI / 2)
  const topper = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({
    color: 0xffc241, emissive: 0xffa11b, emissiveIntensity: .45, metalness: .30, roughness: .27,
  }))
  topper.position.z = TREE.height + .3
  scene.add(topper)
}

function lightScene(scene) {
  scene.add(new THREE.HemisphereLight(0xffecc9, 0x466b73, 1.35))
  const key = new THREE.DirectionalLight(0xffead0, 2.0)
  key.position.set(6, 3, 10)
  const rim = new THREE.DirectionalLight(0x8bc4ef, 1.45)
  rim.position.set(-5, 1, 7)
  scene.add(key, rim)
}

function createScene(canvas) {
  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: 'low-power' })
  renderer.setClearColor(0x000000, 0)
  renderer.toneMapping = THREE.ACESFilmicToneMapping
  const scene = new THREE.Scene()
  const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, .1, 60)
  camera.up.set(0, 0, 1)
  const glimmer = radialTexture()

  const pine = new THREE.Mesh(boughGeometry(), new THREE.MeshStandardMaterial({
    vertexColors: true, roughness: .87, side: THREE.DoubleSide,
  }))
  const trunk = new THREE.Mesh(
    new THREE.CylinderGeometry(TREE.trunkRadius, TREE.trunkRadius, TREE.trunkHeight, 48),
    new THREE.MeshStandardMaterial({ color: 0x74482d, roughness: .93 }),
  )
  trunk.rotation.x = Math.PI / 2
  trunk.position.z = -TREE.trunkHeight / 2
  const shadow = new THREE.Mesh(new THREE.PlaneGeometry(10, 10), new THREE.MeshBasicMaterial({
    color: 0x000000, map: glimmer, transparent: true, opacity: .55, depthWrite: false,
  }))
  shadow.position.z = -TREE.trunkHeight - .01
  scene.add(pine, trunk, shadow)
  ornaments(scene)
  garland(scene, glimmer)
  starTopper(scene)
  lightScene(scene)

  return {
    draw(width, height, view) {
      const dpr = Math.min(window.devicePixelRatio || 1, 2)
      if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
        renderer.setDrawingBufferSize(width, height, dpr)
      }
      const aspect = width / height
      const half = Math.max(6.65, 4.60 / aspect)
      camera.left = -half * aspect
      camera.right = half * aspect
      camera.top = half
      camera.bottom = -half
      camera.zoom = view.zoom
      const plane = 22 * Math.cos(view.pitch)
      camera.position.set(plane * Math.cos(view.yaw), plane * Math.sin(view.yaw), orbitTarget.z + 22 * Math.sin(view.pitch))
      camera.lookAt(orbitTarget)
      camera.updateProjectionMatrix()
      renderer.render(scene, camera)
    },
    dispose() {
      const resources = new Set([glimmer])
      scene.traverse(object => {
        if (object.geometry) resources.add(object.geometry)
        if (object.material) resources.add(object.material)
        if (object.isInstancedMesh) resources.add(object)
      })
      resources.forEach(resource => resource.dispose())
      renderer.dispose()
      // A canvas that left the page frees its context slot now, not when it
      // is collected. One still in the page may host the scene again.
      if (!canvas.isConnected) renderer.forceContextLoss()
    },
  }
}

export default function ChristmasTreeBlock() {
  return <OrbitCanvas
    createScene={createScene}
    initialView={initialView}
    className="md-orbit--tree"
    label="3D Christmas tree"
    description="Seven pine-green tiers, a brown trunk, gold lights, red, blue and gold ornaments, and a gold star."
  />
}
