/* The 3D library for live blocks, built as one plain script (`?worker&url`)
   and loaded only by a block that uses it. */
import * as THREE from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'

globalThis.THREE = Object.freeze({ ...THREE, OrbitControls })
