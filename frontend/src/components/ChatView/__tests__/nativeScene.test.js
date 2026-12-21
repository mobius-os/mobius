/* Named 3D scenes render only from an explicit mobius-3d fence. */

import test from 'node:test'
import assert from 'node:assert/strict'
import { nativeSceneFromToken } from '../markdown/nativeScene.js'
import { BALL, ballColorAt, CAP_COLOR, PANEL_COLORS } from '../markdown/ball.js'

test('known scenes are explicit native fences, not arbitrary Markdown or script', () => {
  const fence = scene => ({ type: 'code', lang: 'mobius-3d', text: JSON.stringify({ scene }) })
  assert.equal(nativeSceneFromToken(fence('christmas-tree')), 'christmas-tree')
  assert.equal(nativeSceneFromToken(fence('ball')), 'ball')
  assert.equal(nativeSceneFromToken({ ...fence('ball'), lang: 'json' }), null)
  assert.equal(nativeSceneFromToken(fence('other')), null)
  assert.equal(nativeSceneFromToken({ ...fence('ball'), text: '{"scene":' }), null)
})

test('the ball has six panels around its equator and white pole caps', () => {
  const equator = Array.from({ length: BALL.panels }, (_, i) => {
    const angle = 2 * Math.PI * (i + .5) / BALL.panels
    return ballColorAt(Math.cos(angle), Math.sin(angle), 0)
  })
  assert.deepEqual(equator, PANEL_COLORS)
  assert.equal(ballColorAt(0, 0, 1), CAP_COLOR)
  assert.equal(ballColorAt(.1, 0, -1), CAP_COLOR)
  assert.equal(ballColorAt(1, .01, .3), PANEL_COLORS[0])
})
