/* Render the original button-free terrain using the shared orbit surface. */

import { useMemo } from 'react'
import OrbitCanvas from './OrbitCanvas.jsx'
import { createTerrainScene } from './terrainScene.js'

const initialView = { yaw: -.68, pitch: .68, zoom: 1 }

function prepareTerrain(canvas, relief) {
  const ctx = canvas.getContext('2d')
  if (!ctx) return null
  const scene = createTerrainScene(relief)
  return {
    draw(width, height, view) {
      const ratio = Math.min(window.devicePixelRatio || 1, 2)
      const pixelsWide = Math.round(width * ratio)
      const pixelsHigh = Math.round(height * ratio)
      if (canvas.width !== pixelsWide || canvas.height !== pixelsHigh) {
        canvas.width = pixelsWide
        canvas.height = pixelsHigh
      }
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0)
      scene.draw(ctx, width, height, view)
    },
  }
}

export default function TerrainBlock({ relief }) {
  // Stable until the terrain data changes, so a reply re-render keeps its angle.
  const createScene = useMemo(() => canvas => prepareTerrain(canvas, relief), [relief])
  return (
    <OrbitCanvas
      createScene={createScene}
      initialView={initialView}
      label="3D terrain"
      description="A ridge with two peaks and a lower basin."
    />
  )
}
