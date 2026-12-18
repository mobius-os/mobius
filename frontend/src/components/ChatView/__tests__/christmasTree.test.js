/* Keep the mathematical tree profile and its ornaments true to their inputs. */

import test from 'node:test'
import assert from 'node:assert/strict'
import { garlandPoint, TREE, treeOrnaments, treeRadius } from '../markdown/christmasTree.js'

const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-10)

test('boughs taper through seven waves and the garland hugs the outer edge', () => {
  assert.equal(treeRadius(0), 4)
  assert.equal(treeRadius(10), 0)
  const firstWavePeak = TREE.height / (4 * TREE.tiers)
  near(treeRadius(firstWavePeak), 4 * (1 - 1 / 28) * 1.25)
  for (const t of [0, 1 / 28, .37, .82, 1]) {
    const [x, y, z] = garlandPoint(t)
    near(z, 10 * t)
    near(Math.hypot(x, y), treeRadius(z) + .1)
    near(x, (treeRadius(z) + .1) * Math.cos(14 * Math.PI * t))
    near(y, (treeRadius(z) + .1) * Math.sin(14 * Math.PI * t))
  }
})

test('ornaments are repeatable surface samples concentrated on wider lower tiers', () => {
  const ornaments = treeOrnaments()
  assert.equal(ornaments.length, 40)
  assert.deepEqual(ornaments, treeOrnaments())
  assert.ok(ornaments.filter(({ position }) => position[2] < 5).length > 24)
  assert.equal(new Set(ornaments.map(ornament => ornament.color)).size, 3)
  for (const { position: [x, y, z], size } of ornaments) {
    assert.ok(z > 0 && z < 10)
    near(Math.hypot(x, y) - size * .72, treeRadius(z))
  }
})
