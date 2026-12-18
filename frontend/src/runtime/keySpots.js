// window.mobius.keys.showRequestIn(element, key) — where the owner answers
// this app's request for a key, inside the app's own page.
//
// By default Möbius asks the owner about an app's key request in a dialog in
// the middle of the app. An app that has a natural place for the question (a
// setup step that says "add your token") marks it with an empty element, and
// Möbius draws its own request card there instead: the same card, with the
// same paste field and answers, painted by the shell on top of the frame, so
// the app never sees what the owner types. The frame only says where.
//
// Wire contract (AppCanvas.jsx, lib/keyRequestPlaces.js):
//   frame → parent {type: 'moebius:key-spot', id, key, rect: {top, left, width} | null}
//     The spot's place in the frame's viewport, in CSS pixels, sent whenever
//     it changes (checked every animation frame while any spot is marked, so
//     scrolling, layout shifts and resizes all follow). null withdraws it.
//   parent → frame {type: 'moebius:key-spot-size', id, height}
//     How tall the card drawn there is (0 when there is nothing to ask), so the
//     element reserves exactly that much room and the page flows around it.
//
// A spot only places a question the app already asked (POST /api/keys/requests);
// it asks nothing by itself, and with no request waiting for that key the
// element stays empty and zero-height. On a host that predates spots the
// request keeps showing in the dialog.

const KEY_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/

export function makeKeys() {
  const spots = new Map()
  let next = 0
  let loop = 0
  const hasParent = typeof window !== 'undefined' && window.parent && window.parent !== window

  function post(message) {
    if (!hasParent) return
    // The opaque frame cannot name the parent origin; AppCanvas trusts the
    // exact contentWindow that sent it, never the payload.
    try { window.parent.postMessage(message, '*') } catch (e) {}
  }

  function placeOf(element) {
    if (!element.isConnected) return null
    const box = element.getBoundingClientRect()
    if (box.width <= 0) return null
    return { top: Math.round(box.top), left: Math.round(box.left), width: Math.round(box.width) }
  }

  function samePlace(a, b) {
    return a === b || (a && b && a.top === b.top && a.left === b.left && a.width === b.width)
  }

  function check() {
    loop = 0
    for (const [id, spot] of spots) {
      const rect = placeOf(spot.element)
      if (!samePlace(rect, spot.rect)) {
        spot.rect = rect
        post({ type: 'moebius:key-spot', id, key: spot.key, rect })
      }
    }
    if (spots.size > 0 && typeof requestAnimationFrame === 'function') loop = requestAnimationFrame(check)
  }

  function onMessage(event) {
    if (event.source !== window.parent) return
    const message = event.data
    if (message?.type !== 'moebius:key-spot-size') return
    const spot = spots.get(message.id)
    if (!spot) return
    const height = Number.isFinite(message.height) ? Math.max(0, Math.round(message.height)) : 0
    spot.element.style.height = `${height}px`
  }
  if (hasParent) window.addEventListener('message', onMessage)

  function remove(id) {
    const spot = spots.get(id)
    if (!spot) return
    spots.delete(id)
    spot.element.style.height = spot.height
    post({ type: 'moebius:key-spot', id, key: spot.key, rect: null })
  }

  return {
    // Mark ``element`` (an empty block element) as where the owner answers
    // this app's request for ``key``. Returns a function that unmarks it; call
    // it when the element goes away (a React effect's cleanup).
    showRequestIn(element, key) {
      if (!element || typeof element.getBoundingClientRect !== 'function') {
        throw new TypeError('showRequestIn needs an element.')
      }
      if (typeof key !== 'string' || !KEY_NAME_RE.test(key)) {
        throw new TypeError('showRequestIn needs the name of the key the app asked for.')
      }
      const id = `spot-${++next}`
      spots.set(id, { element, key, rect: undefined, height: element.style.height })
      element.style.height = '0px'
      if (!loop) check()
      return () => remove(id)
    },
    _destroy() {
      for (const id of [...spots.keys()]) remove(id)
      if (loop && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(loop)
      loop = 0
      if (hasParent) window.removeEventListener('message', onMessage)
    },
  }
}
