/* The 3D library for live blocks, built as one plain script (`?worker&url`)
   and loaded only by a block that uses it. */
import * as THREE from 'three'
import { OrbitControls as Controls } from 'three/examples/jsm/controls/OrbitControls.js'

/** Orbit controls that leave a vertical swipe to the chat, which scrolls. */
class OrbitControls extends Controls {
  connect(element) {
    super.connect(element)
    this.domElement.style.touchAction = 'pan-y'
  }
}

globalThis.THREE = Object.freeze({ ...THREE, OrbitControls })
