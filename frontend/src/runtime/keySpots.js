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
//   frame → parent {type: 'moebius:key-spot', id, key, rect: {top, left, width} | null,
//                   clip: {top, left, bottom, right, room} | null}
//     The spot's place in the frame's viewport, in CSS pixels, sent whenever
//     it changes (checked every animation frame while any spot is marked, so
//     scrolling, layout shifts and resizes all follow). null withdraws it.
//     ``clip`` is the part of the viewport the spot's scroll containers let
//     show (clipOf): the card is cut, for painting and taps, to that box, so a
//     form scrolled under the app's own header never covers it. ``room`` is
//     how tall that part is while fully in view, however it is scrolled: an
//     area too short to answer in has the request asked in the dialog.
//   parent → frame {type: 'moebius:key-spot-size', id, height}
//     How tall the card drawn there is (0 when there is nothing to ask), so the
//     element reserves exactly that much room and the page flows around it.
//   parent → frame {type: 'moebius:key-spot-reveal', id, height, from, to}
//     Keyboard focus moved into the card: scroll the page so the focused band
//     (``from``..``to`` pixels below the card's top) shows, as a browser does
//     for its own focused controls. ``height`` is applied first, so a card that
//     just grew (after Continue) is revealed at its new size.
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

  // The box of the viewport the element can show in: the viewport cut by every
  // ancestor that clips its overflow, up to a fixed-position one (whose own
  // ancestors don't clip it). The body's overflow belongs to the viewport
  // unless the root clips its own. A scroll container's scroll-padding (and
  // the root's, for the viewport) is the area its own sticky or fixed header
  // covers, the same area the browser keeps focused and anchored content out
  // of, so the card stays out of it too.
  function clipOf(element) {
    const root = document.documentElement
    let top = 0
    let left = 0
    const viewportHeight = root.clientHeight || window.innerHeight
    const viewportWidth = root.clientWidth || window.innerWidth
    let bottom = viewportHeight
    let right = viewportWidth
    // How tall that part is while fully in view: the shortest clipping box
    // (and the viewport), less its scroll-padding, wherever it is scrolled.
    let room = Infinity
    const rootStyle = getComputedStyle(root)
    const bodyIsViewport = rootStyle.overflowX === 'visible' && rootStyle.overflowY === 'visible'
    let inViewport = true
    for (let node = element.parentElement; node && node !== root; node = node.parentElement) {
      const style = getComputedStyle(node)
      if (!(node === document.body && bodyIsViewport)) {
        const clipsX = style.overflowX !== 'visible'
        const clipsY = style.overflowY !== 'visible'
        if (clipsX || clipsY) {
          const box = node.getBoundingClientRect()
          const innerTop = box.top + node.clientTop
          const innerLeft = box.left + node.clientLeft
          const pad = scrollPadding(style, node.clientWidth, node.clientHeight)
          if (clipsY) {
            top = Math.max(top, innerTop + pad.top)
            bottom = Math.min(bottom, innerTop + node.clientHeight - pad.bottom)
            room = Math.min(room, node.clientHeight - pad.top - pad.bottom)
          }
          if (clipsX) {
            left = Math.max(left, innerLeft + pad.left)
            right = Math.min(right, innerLeft + node.clientWidth - pad.right)
          }
        }
      }
      if (style.position === 'fixed') { inViewport = false; break }
    }
    // The viewport less its own scroll-padding, intersected with what the
    // scroll containers leave: a scroller that starts below a fixed header
    // is already clear of it.
    if (inViewport) {
      const pad = scrollPadding(rootStyle, viewportWidth, viewportHeight, true)
      top = Math.max(top, pad.top)
      bottom = Math.min(bottom, viewportHeight - pad.bottom)
      room = Math.min(room, viewportHeight - pad.top - pad.bottom)
      left = Math.max(left, pad.left)
      right = Math.min(right, viewportWidth - pad.right)
    }
    top = Math.round(top)
    left = Math.round(left)
    room = Math.max(0, Math.round(Number.isFinite(room) ? room : viewportHeight))
    return { top, left, bottom: Math.max(top, Math.round(bottom)), right: Math.max(left, Math.round(right)), room }
  }

  // A scroll container's scroll-padding in pixels (``auto`` is none). Only a
  // scroll container has one: ``overflow: clip`` boxes and plain boxes don't;
  // the viewport always scrolls, so the root's counts (``viewport``).
  function scrollPadding(style, width, height, viewport = false) {
    const scrolls = viewport
      || [style.overflowX, style.overflowY].some(value => value === 'auto' || value === 'scroll' || value === 'hidden')
    const side = (value, size) => {
      if (!scrolls || typeof value !== 'string') return 0
      const length = lengthOf(value.trim(), size)
      return Number.isFinite(length) && length > 0 ? length : 0
    }
    return {
      top: side(style.scrollPaddingTop, height),
      bottom: side(style.scrollPaddingBottom, height),
      left: side(style.scrollPaddingLeft, width),
      right: side(style.scrollPaddingRight, width),
    }
  }

  // A computed scroll-padding in pixels against ``size``. Plain pixels and
  // percentages are read directly; a mixed value the browser keeps unresolved
  // (``calc(10% + 24px)``, ``max(10%, 24px)``) is resolved by the browser
  // itself, as a width on a hidden probe ``size`` wide, and remembered.
  const resolved = new Map()
  function lengthOf(value, size) {
    if (/^-?[\d.]+(e[+-]?\d+)?px$/i.test(value)) return parseFloat(value)
    if (/^-?[\d.]+(e[+-]?\d+)?%$/i.test(value)) return (parseFloat(value) / 100) * size
    if (!/^(calc|min|max|clamp)\(/i.test(value)) return 0
    const id = `${value}|${size}`
    if (!resolved.has(id)) {
      if (resolved.size >= 64) resolved.clear()
      resolved.set(id, probe(value, size))
    }
    return resolved.get(id)
  }

  function probe(value, size) {
    const root = document.documentElement
    if (typeof document.createElement !== 'function' || !root?.appendChild) return 0
    const box = document.createElement('div')
    const inner = document.createElement('div')
    box.style.cssText = `position:absolute;top:0;left:0;height:0;overflow:hidden;visibility:hidden;pointer-events:none;width:${size}px`
    inner.style.width = value
    if (!inner.style.width) return 0
    box.appendChild(inner)
    root.appendChild(box)
    try {
      return inner.getBoundingClientRect().width
    } finally {
      box.remove()
    }
  }

  function sameBox(a, b, fields) {
    return a === b || Boolean(a && b && fields.every(field => a[field] === b[field]))
  }

  function check() {
    loop = 0
    for (const [id, spot] of spots) {
      const rect = placeOf(spot.element)
      const clip = rect ? clipOf(spot.element) : null
      if (!sameBox(rect, spot.rect, ['top', 'left', 'width']) || !sameBox(clip, spot.clip, ['top', 'left', 'bottom', 'right', 'room'])) {
        spot.rect = rect
        spot.clip = clip
        post({ type: 'moebius:key-spot', id, key: spot.key, rect, clip })
      }
    }
    if (spots.size > 0 && typeof requestAnimationFrame === 'function') loop = requestAnimationFrame(check)
  }

  function pixels(value, maximum = Infinity) {
    return Number.isFinite(value) ? Math.min(maximum, Math.max(0, Math.round(value))) : 0
  }

  // Scroll the focused band of the card into view through every scroll
  // container, the browser's own way: scroll-margin narrows the element to
  // that band (negative margins pull its edges in), and the app's own
  // scroll-padding (a fixed header's height) still applies.
  function reveal(element, height, from, to) {
    const { scrollMarginTop, scrollMarginBottom } = element.style
    element.style.scrollMarginTop = `${-from}px`
    element.style.scrollMarginBottom = `${-(height - to)}px`
    try {
      element.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    } finally {
      element.style.scrollMarginTop = scrollMarginTop
      element.style.scrollMarginBottom = scrollMarginBottom
    }
  }

  function onMessage(event) {
    if (event.source !== window.parent) return
    const message = event.data
    if (message?.type !== 'moebius:key-spot-size' && message?.type !== 'moebius:key-spot-reveal') return
    const spot = spots.get(message.id)
    if (!spot) return
    const height = pixels(message.height)
    spot.element.style.height = `${height}px`
    if (message.type !== 'moebius:key-spot-reveal' || typeof spot.element.scrollIntoView !== 'function') return
    const from = pixels(message.from, height)
    reveal(spot.element, height, from, Math.max(from, pixels(message.to, height)))
  }
  if (hasParent) window.addEventListener('message', onMessage)

  function remove(id) {
    const spot = spots.get(id)
    if (!spot) return
    spots.delete(id)
    spot.element.style.height = spot.height
    post({ type: 'moebius:key-spot', id, key: spot.key, rect: null, clip: null })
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
      spots.set(id, { element, key, rect: undefined, clip: undefined, height: element.style.height })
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
