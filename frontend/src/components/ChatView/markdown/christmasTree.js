/* The tree profile and its surface-area-weighted decoration positions. */

export const TREE = Object.freeze({ height: 10, radius: 4, tiers: 7, trunkRadius: .6, trunkHeight: 1.5 })
const turn = 2 * Math.PI
const omega = turn * TREE.tiers

export function treeRadius(z) {
  const u = z / TREE.height
  return TREE.radius * (1 - u) * (1 + .25 * Math.sin(omega * u))
}

export function garlandPoint(t) {
  const z = TREE.height * t
  const r = treeRadius(z) + .1
  return [r * Math.cos(omega * t), r * Math.sin(omega * t), z]
}

function surfaceDensity(z) {
  const u = z / TREE.height
  const slope = TREE.radius / TREE.height
    * (-1 - .25 * Math.sin(omega * u) + (1 - u) * .25 * omega * Math.cos(omega * u))
  // Integrate 2π R(z) sqrt(1 + R'(z)²) dz; the constant cancels in the CDF.
  return treeRadius(z) * Math.hypot(1, slope)
}

export function treeOrnaments() {
  const steps = 2048
  const dz = TREE.height / steps
  const cumulative = [0]
  let prior = surfaceDensity(0)
  for (let i = 1; i <= steps; i++) {
    const density = surfaceDensity(i * dz)
    cumulative.push(cumulative[i - 1] + (density + prior) * dz / 2)
    prior = density
  }
  const count = 40
  let seed = 12625
  const random = () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0
    return seed / 4294967296
  }
  let hi = 1
  return Array.from({ length: count }, (_, i) => {
    const area = (i + random()) / count * cumulative[steps]
    while (cumulative[hi] < area) hi++
    const low = cumulative[hi - 1], high = cumulative[hi]
    const z = (hi - 1 + (area - low) / (high - low)) * dz
    const angle = turn * ((i * .61803398875 + .10 * random()) % 1)
    const size = .095 + .055 * random()
    const r = treeRadius(z) + size * .72
    return { position: [r * Math.cos(angle), r * Math.sin(angle), z], size, color: i % 3 }
  })
}
