// Gesture boundaries for the paint-only short-transcript tug.
import test from 'node:test'
import assert from 'node:assert/strict'
import { attachShortChatSpring } from '../shortChatSpring.js'

function fixture() {
  const view = new EventTarget()
  const preference = Object.assign(new EventTarget(), { matches: true })
  const selection = { isCollapsed: true }
  view.matchMedia = () => preference
  view.getSelection = () => selection
  const puts = new Map()
  const row = { closest: () => null }
  selection.anchorNode = row
  const el = Object.assign(new EventTarget(), {
    ownerDocument: { defaultView: view },
    style: { removeProperty(key) { delete this[key] } },
    scrollTop: 0,
    clientHeight: 800,
    scrollHeight: 800,
    contains: target => target === row,
    setAttribute: (key, value) => puts.set(key, value),
    removeAttribute: key => puts.delete(key),
    animate(frames) {
      this.animation = { frames, cancel() {} }
      return this.animation
    },
  })
  const event = (receiver, type, touches) => receiver.dispatchEvent(
    Object.assign(new Event(type, { cancelable: true }), { touches }),
  )
  const finger = (clientX, clientY) => ({ identifier: 1, clientX, clientY })
  const clean = attachShortChatSpring(el)
  return {
    clean, el, puts, preference, selection, row,
    start(touches = [finger(0, 0)]) {
      const e = Object.assign(new Event('touchstart'), { touches })
      Object.defineProperty(e, 'target', { value: row })
      view.dispatchEvent(e)
    },
    move: (x, y) => event(el, 'touchmove', [finger(x, y)]),
    end: () => event(el, 'touchend', []),
    cancel: () => event(el, 'touchcancel', []),
  }
}

test('a short vertical drag gives the same small pull in either direction and returns without scrolling', t => {
  const f = fixture()
  t.after(f.clean)
  const pulls = []
  for (const direction of [1, -1]) {
    f.start()
    assert.equal(f.move(0, direction * 60), true, 'the browser gesture is not canceled')
    const distance = parseFloat(f.el.style.translate.split(' ')[1])
    assert.equal(Math.sign(distance), direction)
    assert.ok(Math.abs(distance) > 3 && Math.abs(distance) < 6)
    pulls.push(distance)
    assert.equal(f.el.scrollTop, 0)
    assert.equal(f.el.scrollHeight, f.el.clientHeight)
    f.end()
    assert.deepEqual(f.el.animation.frames, [{ translate: `0 ${distance}px` }, { translate: '0 0' }])
    f.el.animation.onfinish()
    assert.equal(f.el.style.translate, undefined)
    assert.equal(f.puts.size, 0)
  }
  assert.equal(pulls[0], -pulls[1])
})

test('a long chat, sideways drag, active selection and reduced motion never start a tug', t => {
  const f = fixture()
  t.after(f.clean)
  f.el.scrollHeight++
  f.start()
  f.move(0, 60)
  assert.equal(f.el.style.translate, undefined)
  f.el.scrollHeight--
  f.start()
  f.move(25, 4)
  f.move(25, 60)
  assert.equal(f.el.style.translate, undefined)
  f.start()
  f.selection.isCollapsed = false
  f.move(0, 60)
  assert.equal(f.el.style.translate, undefined)
  f.selection.isCollapsed = true
  f.preference.matches = false
  f.start()
  f.move(0, 60)
  assert.equal(f.el.style.translate, undefined)
})

test('cancel and a reply that starts scrolling end the visual pull without a rebound', t => {
  const f = fixture()
  t.after(f.clean)
  f.start()
  f.move(0, 60)
  f.cancel()
  assert.equal(f.puts.size, 0)
  assert.equal(f.el.style.translate, undefined)
  f.start()
  f.move(0, 40)
  assert.ok(f.el.style.translate)
  f.el.scrollHeight++
  f.move(0, 64)
  f.end()
  assert.equal(f.el.style.translate, undefined)
  assert.equal(f.el.animation, undefined)
})
