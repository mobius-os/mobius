/* Draw a small projected terrain only when its view or viewport changes. */

export function createTerrainScene(relief) {
  const cells = 24
  const stride = cells + 1
  const vertices = []
  const triangles = []
  for (let j = 0; j <= cells; j++) {
    for (let i = 0; i <= cells; i++) {
      const x = 2 * i / cells - 1
      const z = 2 * j / cells - 1
      const peaks = .82 * Math.exp(-((x + .38) ** 2 * 4 + (z + .16) ** 2 * 5))
        + .65 * Math.exp(-((x - .46) ** 2 * 6 + (z - .24) ** 2 * 4))
        + .22 * Math.exp(-((x + .42) ** 2 * 8 + (z - .64) ** 2 * 5))
      const texture = .042 * Math.sin(x * 13 + z * 9) * Math.cos(z * 11 - x * 3)
      vertices.push([x, relief * Math.max(0, peaks + texture), z])
      if (i < cells && j < cells) {
        const a = i + j * stride
        triangles.push([a, a + 1, a + stride], [a + 1, a + stride + 1, a + stride])
      }
    }
  }
  const base = [[-1, -.07, -1], [1, -.07, -1], [1, -.07, 1], [-1, -.07, 1]]
  const faces = triangles.map(indices => ({
    indices,
    elevation: indices.reduce((sum, index) => sum + vertices[index][1], 0) / (3 * relief),
  }))

  function draw(ctx, width, height, { yaw, pitch, zoom }) {
    const cy = Math.cos(yaw), sy = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch)
    const scale = Math.min(width * .29, height * .44) * zoom
    const project = ([x, y, z]) => {
      const cx = x * cy - z * sy
      const rz = x * sy + z * cy
      const depth = rz * cp + y * sp
      const perspective = 5.5 / (5.5 - depth)
      return [
        width * .5 + cx * scale * perspective,
        height * .47 + (rz * sp - y * cp) * scale * perspective,
        depth,
      ]
    }
    const trace = points => {
      ctx.beginPath()
      ctx.moveTo(points[0][0], points[0][1])
      for (let i = 1; i < points.length; i++) ctx.lineTo(points[i][0], points[i][1])
      ctx.closePath()
    }

    ctx.fillStyle = '#192e2a'
    ctx.fillRect(0, 0, width, height)
    ctx.fillStyle = '#77998b44'
    for (let x = 13; x < width; x += 22) {
      for (let y = 12; y < height; y += 22) ctx.fillRect(x, y, 1, 1)
    }
    trace(base.map(project))
    ctx.fillStyle = '#102824'
    ctx.fill()
    ctx.strokeStyle = '#74958a75'
    ctx.lineWidth = 1
    ctx.stroke()
    const positions = vertices.map(project)
    const visible = faces.map(({ indices, elevation }) => {
      const points = indices.map(index => positions[index])
      return { points, elevation, depth: points[0][2] + points[1][2] + points[2][2] }
    }).sort((a, b) => a.depth - b.depth)
    for (const { points, elevation } of visible) {
      const [a, b, d] = points
      const normal = (b[0] - a[0]) * (d[1] - a[1]) - (d[0] - a[0]) * (b[1] - a[1])
      const hue = Math.round(164 - elevation * 104)
      const light = Math.round(32 + elevation * 57 + (normal > 0 ? 3 : -5))
      ctx.fillStyle = `hsl(${hue} 30% ${light}%)`
      trace(points)
      ctx.fill()
      ctx.strokeStyle = ctx.fillStyle
      ctx.lineWidth = .85
      ctx.stroke()
      ctx.strokeStyle = '#0f29212b'
      ctx.lineWidth = .6
      ctx.stroke()
    }
  }
  return { draw }
}
