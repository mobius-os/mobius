/* The reader's place while the owner works in the owner-requests block. New
   rows (a reply streamed after the owner answers, a helper result) can be
   inserted ABOVE the block, so a hold on the topmost row pushed the entry
   being typed in down, off the screen. The panel is keyed as
   a row of entries (data-anchor-entries): the hold is on an entry by key, the
   one holding focus first, and an entry settled away hands the place on to
   its nearest neighbour. Laid out with a minimal fixture: elements carry
   container-space tops; the scroller sits at client 0. */
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  _computeSpacerH,
  anchorModeFromScroll,
  answerPlaceFromScroll,
  conversationPlaceFromScroll,
  applyMode,
  entryHoldAfterRemoval,
  entryHoldOnWork,
  focusAnchorModeFromScroll,
  modeForInlineEditorReveal,
} from '../scroll/geometry.js'

class Box {
  constructor(attrs = {}, height = 0, children = []) {
    this.attrs = { ...attrs }
    this.ownHeight = height
    this.childList = []
    this.parentElement = null
    for (const child of children) this.append(child)
  }
  append(child) { child.parentElement = this; this.childList.push(child); return child }
  remove(child) { this.childList.splice(this.childList.indexOf(child), 1); child.parentElement = null }
  insertFirst(child) { child.parentElement = this; this.childList.unshift(child) }
  get children() { return this.childList }
  get tagName() { return this.attrs.textarea ? 'TEXTAREA' : 'DIV' }
  get dataset() {
    const out = {}
    for (const [name, value] of Object.entries(this.attrs)) {
      if (name.startsWith('data-')) out[name.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = value
    }
    return out
  }
  hasAttribute(name) { return name in this.attrs }
  get offsetHeight() { return this.childList.length ? this.childList.reduce((sum, c) => sum + c.offsetHeight, 0) : this.ownHeight }
  // Stacked layout: a box starts where its previous sibling ends.
  get layoutTop() {
    if (!this.parentElement) return 0
    let top = this.parentElement.layoutTop
    for (const sibling of this.parentElement.childList) {
      if (sibling === this) break
      top += sibling.offsetHeight
    }
    return top
  }
  get offsetTop() { return this.layoutTop }
  root() { let node = this; while (node.parentElement) node = node.parentElement; return node }
  getBoundingClientRect() {
    const scroller = this.root().scroller
    const top = this.layoutTop - (scroller?.scrollTop || 0)
    return { top, bottom: top + this.offsetHeight, height: this.offsetHeight, left: 0, right: 390, width: 390 }
  }
  matches(selector) {
    if (selector === '[aria-expanded]') return 'aria-expanded' in this.attrs
    if (selector === '[data-scroll-anchor-key]') return 'data-scroll-anchor-key' in this.attrs
    if (selector === '.chat__msg[data-key]') return String(this.attrs.class || '').split(' ').includes('chat__msg') && 'data-key' in this.attrs
    if (selector === '[data-anchor-entries] [data-scroll-anchor-key]') {
      if (!('data-scroll-anchor-key' in this.attrs)) return false
      for (let node = this.parentElement; node; node = node.parentElement) if (node.hasAttribute('data-anchor-entries')) return true
      return false
    }
    const keyed = selector.match(/^\[data-key="(.*)"\]$/)
    if (keyed) return this.attrs['data-key'] === keyed[1]
    return false
  }
  closest(selector) {
    for (let node = this; node; node = node.parentElement) if (node.matches(selector)) return node
    return null
  }
  querySelectorAll(selector) {
    const found = []
    const visit = node => node.childList.forEach(child => { if (child.matches(selector)) found.push(child); visit(child) })
    visit(this)
    return found
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null }
  contains(node) { for (let n = node; n; n = n.parentElement) if (n === this) return true; return false }
}

// History rows, the reply row the agent streams into, then the panel with four
// entries; the scroller's viewport is 800px.
function transcript() {
  const entry = (id, height) => new Box({ 'data-scroll-anchor-key': `request:${id}`, 'data-request-id': id }, 0,
    [new Box({}, 40), new Box({}, height - 80), new Box({ textarea: true }, 40)])
  const entries = { tone: entry('tone', 220), regions: entry('regions', 150), title: entry('title', 100), publish: entry('publish', 330) }
  const panel = new Box({ class: 'chat__msg owner-requests-row', 'data-key': 'owner-requests', 'data-anchor-entries': '' }, 0,
    [new Box({}, 0, Object.values(entries))])
  const reply = new Box({ class: 'chat__msg', 'data-key': 'a-live' }, 120)
  const list = new Box({}, 0, [
    new Box({ class: 'chat__msg', 'data-key': 'h1' }, 900),
    new Box({ class: 'chat__msg', 'data-key': 'a1' }, 300),
    reply, panel,
  ])
  const scrollEl = new Box({}, 0, [list])
  scrollEl.scroller = scrollEl
  scrollEl.scrollTop = 0
  scrollEl.clientHeight = 800
  Object.defineProperty(scrollEl, 'scrollHeight', { get: () => list.offsetHeight + 200 })
  scrollEl.getBoundingClientRect = () => ({ top: 0, bottom: 800, height: 800, left: 0, right: 390, width: 390 })
  return { scrollEl, list, reply, panel, entries }
}
const clientTop = node => Math.round(node.getBoundingClientRect().top)
const restreamed = (reply, by) => { reply.ownHeight += by }

test('submitting a request holds its current entry, not an earlier reply that left it open', () => {
  const { scrollEl, list, entries } = transcript()
  list.insertFirst(new Box({ 'data-scroll-anchor-key': 'request:tone' }, 200))
  scrollEl.scrollTop = 1520
  assert.deepEqual(answerPlaceFromScroll(scrollEl, ['tone']), { targetKey: 'request:tone', offset: clientTop(entries.tone) })
})

test('typing in an entry: a reply streamed above the panel never moves it', () => {
  const { scrollEl, reply, entries } = transcript()
  scrollEl.scrollTop = 1200
  const box = entries.title.children[2]
  assert.equal(clientTop(entries.title), 1320 + 370 - 1200)
  const hold = focusAnchorModeFromScroll(scrollEl, box)
  assert.equal(hold.key, 'owner-requests')
  assert.equal(hold.targetKey, 'request:title', 'the entry holding focus is the place')
  const before = clientTop(entries.title)
  restreamed(reply, 640)
  applyMode(scrollEl, hold)
  assert.equal(clientTop(entries.title), before, 'the entry stays under the finger')

  // The topmost-row hold it replaces: the reply row's top stays put and the
  // panel, below the inserted text, is pushed down by all of it.
  const fresh = transcript()
  fresh.scrollEl.scrollTop = 1200
  const rowHold = { kind: 'ANCHOR_AT', key: 'a1', offset: 900 - 1200 }
  fresh.reply.ownHeight += 640
  applyMode(fresh.scrollEl, rowHold)
  assert.equal(clientTop(fresh.entries.title) - before, 640)
})

test('reading the panel: the hold is the first entry in view, by key, so entries settled above it do not move it', () => {
  const { scrollEl, entries } = transcript()
  // tone starts above the view; regions is the first entry starting in it.
  scrollEl.scrollTop = 1400
  const hold = anchorModeFromScroll(scrollEl)
  assert.equal(hold.key, 'owner-requests')
  assert.equal(hold.targetKey, 'request:regions')
  const before = clientTop(entries.regions)
  // tone is answered in another tab and leaves; a child index would now
  // address title instead.
  entries.tone.parentElement.remove(entries.tone)
  applyMode(scrollEl, hold)
  assert.equal(clientTop(entries.regions), before)
})

test('focus outside the panel, or an entry out of view, holds nothing special', () => {
  const { scrollEl, entries, reply } = transcript()
  scrollEl.scrollTop = 0
  assert.equal(focusAnchorModeFromScroll(scrollEl, entries.publish.children[2]), null, 'not visible')
  assert.equal(focusAnchorModeFromScroll(scrollEl, reply), null, 'not in an entries row')
  assert.equal(focusAnchorModeFromScroll(scrollEl, null), null)
  assert.equal(anchorModeFromScroll(scrollEl).key, 'h1', 'ordinary rows keep their ordinary hold')
})

test('an entry settled away hands the place to its nearest neighbour, where it was', () => {
  const { scrollEl, entries } = transcript()
  scrollEl.scrollTop = 1300
  const hold = focusAnchorModeFromScroll(scrollEl, entries.tone.children[1])
  assert.equal(hold.targetKey, 'request:tone')
  assert.deepEqual(hold.neighbours.map(n => n.targetKey), ['request:regions', 'request:title', 'request:publish'])
  const regionsBefore = clientTop(entries.regions)
  assert.equal(entryHoldAfterRemoval(scrollEl, hold), hold, 'still there: unchanged')
  // The answer sent with tone leaves when its turn ends.
  entries.tone.parentElement.remove(entries.tone)
  const moved = entryHoldAfterRemoval(scrollEl, hold)
  assert.equal(moved.targetKey, 'request:regions')
  assert.deepEqual(moved.neighbours.map(n => n.targetKey), ['request:title', 'request:publish'])
  applyMode(scrollEl, moved)
  assert.equal(clientTop(entries.regions), regionsBefore, 'the next entry keeps its place')
  // Not an entry hold: untouched.
  const plain = { kind: 'ANCHOR_AT', key: 'h1', offset: 0 }
  assert.equal(entryHoldAfterRemoval(scrollEl, plain), plain)
})

test('the panel is never the tail fallback nor a stored reading position', async () => {
  const { _validateSavedMode } = await import('../scroll/restore.js')
  const { bottomAnchorModeFromScroll } = await import('../scroll/geometry.js')
  const { scrollEl, entries } = transcript()
  scrollEl.scrollTop = 1300
  assert.equal(bottomAnchorModeFromScroll(scrollEl).key, 'a-live', 'the tail is the last conversation row')
  const hold = focusAnchorModeFromScroll(scrollEl, entries.tone)
  assert.equal(_validateSavedMode(hold, [], scrollEl).key, 'a-live', 'an entry hold is stored as the tail')
})

// The block stays where it was asked while the agent writes below it after an
// answer: returning to the chat comes back to the entry, not the newest text.
test('a hold on the block with the conversation going on below it is restored there', async () => {
  const { _validateSavedMode } = await import('../scroll/restore.js')
  const { scrollEl, list, panel, entries } = transcript()
  list.remove(panel)
  list.childList.splice(2, 0, panel)
  panel.parentElement = list
  scrollEl.scrollTop = 1300
  const hold = focusAnchorModeFromScroll(scrollEl, entries.tone)
  assert.equal(hold.key, 'owner-requests')
  const restored = _validateSavedMode(hold, [], scrollEl)
  assert.equal(restored.key, 'owner-requests', 'the place in the conversation, not the tail')
  assert.equal(restored.targetKey, 'request:tone')
})


test('the entry holding focus is the place even when another entry is first in view', () => {
  const { scrollEl, entries } = transcript()
  scrollEl.scrollTop = 1400
  const previous = globalThis.document
  globalThis.document = { activeElement: entries.title.children[2] }
  try {
    const hold = anchorModeFromScroll(scrollEl)
    assert.equal(hold.targetKey, 'request:title', 'focus wins over the first entry in view (regions)')
  } finally { globalThis.document = previous }
})

test('the keyboard reveal of an entry\'s box holds that entry, so a reply streamed after it does not push it down', () => {
  const { scrollEl, reply, entries } = transcript()
  scrollEl.scrollTop = 1100
  const box = entries.title.children[2]
  // The keyboard covers the lower part of the view: the box must rise above it.
  const hold = modeForInlineEditorReveal({ scrollEl, editor: box, visibleTop: 0, visibleBottom: 450 })
  assert.equal(hold.key, 'owner-requests')
  assert.equal(hold.targetKey, 'request:title', 'not the topmost row above the panel')
  applyMode(scrollEl, hold)
  const revealed = clientTop(box)
  assert.ok(revealed + 40 <= 450, 'the box is above the keyboard')
  restreamed(reply, 300)
  applyMode(scrollEl, hold)
  assert.equal(clientTop(box), revealed, 'the box stays where the keyboard left it')
})

test('a press on an entry rebases an ordinary hold onto it, following only from its text box, and leaves submissions alone', () => {
  const { scrollEl, entries } = transcript()
  scrollEl.scrollTop = 1200
  const box = entries.title.children[2]
  const rowHold = { kind: 'ANCHOR_AT', key: 'a1', offset: -300 }
  const hold = entryHoldOnWork(scrollEl, rowHold, box)
  assert.equal(hold.targetKey, 'request:title')
  assert.equal(entryHoldOnWork(scrollEl, hold, box), null, 'already held there')
  // Working in a text box holds its entry even from following; a press on
  // the rest of the entry (a choice) goes on following, so the reply the
  // answers start is followed.
  assert.equal(entryHoldOnWork(scrollEl, { kind: 'FOLLOW_BOTTOM' }, box).targetKey, 'request:title')
  assert.equal(entryHoldOnWork(scrollEl, { kind: 'FOLLOW_BOTTOM' }, entries.title.children[0]), null)
  const details = entries.title.append(new Box({ 'aria-expanded': 'false' }))
  assert.equal(entryHoldOnWork(scrollEl, { kind: 'FOLLOW_BOTTOM' }, details).targetKey, 'request:title', 'opening its details holds it')
  entries.title.remove(details)
  assert.equal(entryHoldOnWork(scrollEl, { kind: 'FOLLOW_BOTTOM' },
    Object.create(entries.title.children[2], { tagName: { value: 'INPUT' }, type: { value: 'file' } })), null, 'not a text box')
  assert.equal(entryHoldOnWork(scrollEl, { ...rowHold, questionSubmitBaseMode: null }, box), null)
  assert.equal(entryHoldOnWork(scrollEl, rowHold, entries.title.parentElement.parentElement.parentElement.childList[0]), null,
    'a press outside the panel')
})

// The block sits in the conversation: a turn it stays live for (the owner is
// in it) writes below it. Following that turn would scroll the box being
// typed in away; the box's hold keeps it where it is.
test('typing in an entry while following holds it, so a reply growing below the block does not move it', () => {
  const { scrollEl, list, reply, panel, entries } = transcript()
  list.remove(panel)
  list.childList.splice(2, 0, panel)
  panel.parentElement = list
  scrollEl.scrollTop = scrollEl.scrollHeight - scrollEl.clientHeight
  const box = entries.title.children[2]
  const hold = entryHoldOnWork(scrollEl, { kind: 'FOLLOW_BOTTOM' }, box)
  assert.equal(hold.targetKey, 'request:title')
  applyMode(scrollEl, hold)
  const before = clientTop(box)
  restreamed(reply, 900)
  applyMode(scrollEl, hold)
  assert.equal(clientTop(box), before, 'the box stays where it was while the reply grows below')
})

// The answers' record draws the entry where the block had it; the questions
// still open come back at the end of the conversation, in a new block with the
// same row key. The place stays with the answer.
test('a hold on an answered entry stays on it in its record, not on the block that comes back at the end', () => {
  const { scrollEl, list, reply, panel, entries } = transcript()
  scrollEl.scrollTop = 1300
  const hold = focusAnchorModeFromScroll(scrollEl, entries.tone.children[1])
  const before = clientTop(entries.tone)
  // The other entries fold away and the answered one becomes the record.
  list.remove(panel)
  entries.tone.parentElement.remove(entries.tone)
  const record = list.append(new Box({ class: 'chat__msg owner-requests-record', 'data-key': 'answers-1' }, 0, [entries.tone]))
  // The reply below it, then the block with what is still open.
  list.append(new Box({ class: 'chat__msg', 'data-key': 'a2' }, 500))
  list.append(panel)
  const moved = entryHoldAfterRemoval(scrollEl, hold)
  assert.equal(moved.key, 'answers-1')
  assert.equal(moved.targetKey, 'request:tone')
  assert.equal(moved.neighbours, undefined, 'the record is history: nothing in it is settled away')
  applyMode(scrollEl, moved)
  assert.equal(clientTop(entries.tone), before, 'the answer keeps its place')
  assert.ok(record && reply)
})

test('an answer keeps its place reachable until the reply fills it or a message follows', () => {
  const { scrollEl, list, panel, entries } = transcript()
  Object.defineProperty(scrollEl, 'offsetHeight', { get: () => scrollEl.clientHeight })
  scrollEl.scrollTop = 1320
  const place = answerPlaceFromScroll(scrollEl, ['tone'])
  assert.deepEqual(place, { targetKey: 'request:tone', offset: 0 })
  const room = lastUser => Math.round(_computeSpacerH(scrollEl, list, lastUser, { kind: 'FOLLOW_BOTTOM' }, { tailPlace: place }))
  assert.equal(room(null), 0, 'the block still fills the view')
  for (const id of ['regions', 'title', 'publish']) entries[id].parentElement.remove(entries[id])
  assert.equal(room(null), 580, 'the folded entries leave room, not a jump')
  const reply = list.append(new Box({ class: 'chat__msg', 'data-key': 'a2' }, 200))
  assert.equal(room(null), 380, 'the reply fills it')
  reply.ownHeight = 900
  assert.equal(room(null), 0)
  reply.ownHeight = 200
  const later = list.append(new Box({ class: 'chat__msg chat__msg--user', 'data-key': 'u2' }, 60))
  assert.ok(room(later) >= 0 && room(later) === Math.round(_computeSpacerH(scrollEl, list, later, { kind: 'FOLLOW_BOTTOM' })),
    'a later message has its own room')
  assert.ok(panel)
})

test('open questions stepping aside leave their room to the reply, measured on the conversation', () => {
  const { scrollEl, list, panel } = transcript()
  Object.defineProperty(scrollEl, 'offsetHeight', { get: () => scrollEl.clientHeight })
  // The questions fill the view: the place is on the row above them.
  scrollEl.scrollTop = 1320
  const place = conversationPlaceFromScroll(scrollEl)
  assert.notEqual(place.key, panel.dataset.key)
  const room = () => _computeSpacerH(scrollEl, list, null, { kind: 'FOLLOW_BOTTOM' }, { tailPlace: place })
  list.remove(panel)
  const held = room()
  assert.ok(scrollEl.scrollHeight + held >= 1320 + scrollEl.clientHeight - 1, `the view stays reachable: ${held}`)
  const reply = list.append(new Box({ class: 'chat__msg', 'data-key': 'a2' }, 200))
  assert.ok(Math.abs(held - 200 - room()) <= 24, `the reply fills it: ${held} to ${room()}`)
  reply.ownHeight = 2000
  assert.equal(room(), 0)
})

test('an answer out of view above is brought to the top, never left to an empty screen', () => {
  const { scrollEl, entries } = transcript()
  scrollEl.scrollTop = 1700
  const place = answerPlaceFromScroll(scrollEl, ['tone'])
  assert.ok(place.offset >= 0 && place.offset < 40, String(place.offset))
  assert.equal(answerPlaceFromScroll(scrollEl, ['tone', 'publish']).targetKey, 'request:publish', 'one in view keeps its place')
  scrollEl.scrollTop = 500
  assert.deepEqual(answerPlaceFromScroll(scrollEl, ['publish']), { targetKey: 'request:publish', offset: clientTop(entries.publish) },
    'one below the view keeps its place too: Submit never moves the reader forward')
  assert.equal(answerPlaceFromScroll(scrollEl, ['gone']), null)
})
