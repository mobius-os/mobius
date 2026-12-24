// A key request card drawn in a spot an app marked (AppKeyRequestCard's
// KeySpotCard), run through its own hooks: it tells the exact document that
// marked the spot how tall it is, starts over for a promoted or reloaded
// frame's spot of the same id, and asks the page to scroll a control into
// view only when keyboard focus reaches it.
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { HOOK_SHIM, elementsOf, shimHooksFor, withRefs } from './componentHooksHarness.mjs'

const hooks = shimHooksFor({ '/components/AppCanvas/AppKeyRequestCard.jsx?hooks': {} })
const vite = await createSsrRenderServer({ plugins: [hooks] })
const { KeySpotCard } = await vite.ssrLoadModule('/src/components/AppCanvas/AppKeyRequestCard.jsx?hooks')
const { renderHook } = await vite.ssrLoadModule(HOOK_SHIM)
after(() => vite.close())

const spotOf = (version, generation, extra = {}) => ({
  id: 'spot-1', key: 'slack-app-token', rect: { top: 120, left: 24, width: 480 }, clip: null,
  version, generation, doc: `${version}:${generation}`, ...extra,
})

// The card's node: 233 px tall at the top of the canvas.
const cardNode = { getBoundingClientRect: () => ({ top: 120, bottom: 353, height: 233 }) }

function renderCard(spot) {
  const sent = []
  const full = []
  const onMessage = (to, message) => { sent.push([to.doc, message.type, message.height]); full.push(message) }
  let tree = null
  const view = renderHook(props => {
    tree = withRefs(KeySpotCard(props), () => cardNode)
    return tree
  }, { spot, width: 800, onMessage, children: null })
  return { sent, full, view, tree: () => tree, onMessage }
}

test("a promoted frame's spot of the same id gets its own height report; the outgoing one is released", () => {
  const { sent, view, onMessage } = renderCard(spotOf(3, 11))
  assert.deepEqual(sent, [['3:11', 'moebius:key-spot-size', 233]])
  // Promotion: version 4's document marked its own spot-1 for the same request.
  view.rerender({ spot: spotOf(4, 12), width: 800, onMessage, children: null })
  assert.deepEqual(sent.slice(1), [['3:11', 'moebius:key-spot-size', 0], ['4:12', 'moebius:key-spot-size', 233]])
  // The same version reloaded: a new document again.
  view.rerender({ spot: spotOf(4, 13), width: 800, onMessage, children: null })
  assert.deepEqual(sent.slice(3), [['4:12', 'moebius:key-spot-size', 0], ['4:13', 'moebius:key-spot-size', 233]])
  // The spot only moved: nothing new to report.
  view.rerender({ spot: spotOf(4, 13, { rect: { top: 60, left: 24, width: 480 } }), width: 800, onMessage, children: null })
  assert.equal(sent.length, 5)
  view.unmount()
  assert.deepEqual(sent.at(-1), ['4:13', 'moebius:key-spot-size', 0])
})

test("the card is cut to the part of the page its spot shows in", () => {
  const { tree } = renderCard(spotOf(3, 11, { rect: { top: 20, left: 24, width: 480 }, clip: { top: 56, left: 0, bottom: 800, right: 800 } }))
  const [band, card] = elementsOf(tree())
  assert.equal(band.props.className, 'app-key-request__spot-clip')
  assert.deepEqual(band.props.style, { top: 56, left: 0, width: 800, height: 744 })
  // The card keeps its place in the page: 36 px of it are above the band, cut off.
  // Capped at the 780 px from its top to the bottom of what shows, so a
  // taller form scrolls inside it.
  assert.deepEqual(card.props.style, { top: -36, left: 24, width: 480, maxHeight: 780 })
  // The next step of a sideways setup, scrolled wholly out to the right of
  // the 390 px scrollport: the card stays at its spot, outside the box that
  // cuts it, instead of being pulled over the current step.
  const away = renderCard(spotOf(3, 11, { rect: { top: 120, left: 390, width: 326 }, clip: { top: 56, left: 16, bottom: 800, right: 374 } }))
  const [awayBand, awayCard] = elementsOf(away.tree())
  assert.deepEqual(awayBand.props.style, { top: 56, left: 16, width: 358, height: 744 })
  assert.equal(awayCard.props.style.left, 374)
})

test('keyboard focus entering the card asks its page to reveal the focused control', () => {
  const { full, tree } = renderCard(spotOf(3, 11))
  const card = elementsOf(tree())[1]
  const control = (visible, top, bottom) => ({
    matches: selector => selector === ':focus-visible' && visible,
    getBoundingClientRect: () => ({ top, bottom }),
  })
  full.length = 0
  // The paste field, 180 to 210 px down the card, with 12 px around it.
  card.props.onFocus({ target: control(true, 300, 330) })
  assert.deepEqual(full, [{ type: 'moebius:key-spot-reveal', height: 233, from: 168, to: 222 }])
  // A tap's focus scrolls nothing under the pointer.
  card.props.onFocus({ target: control(false, 300, 330) })
  assert.equal(full.length, 1)
})

test("a capped card tells the page its whole height, so the page's room doesn't change with the cap", () => {
  const sent = []
  // Capped at 370 px, with 520 px of form inside it (plus its 1 px borders).
  const capped = { getBoundingClientRect: () => ({ top: 150, bottom: 520, height: 370 }), clientHeight: 368, scrollHeight: 518, firstElementChild: null }
  renderHook(props => withRefs(KeySpotCard(props), () => capped),
    { spot: spotOf(3, 11), width: 800, onMessage: (to, message) => sent.push(message), children: null })
  assert.deepEqual(sent, [{ type: 'moebius:key-spot-size', height: 520 }])
})
