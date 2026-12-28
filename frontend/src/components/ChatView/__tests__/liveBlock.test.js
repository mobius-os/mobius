/* What a live block's frame is allowed and what it may say. Its behaviour in a
   real browser is in tests/live-blocks.spec.mjs. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import vm from 'node:vm'
import { withoutViews } from '../markdown/replyViews.js'
import { LIVE_HEIGHT, liveBlockFromToken } from '../markdown/liveBlock.js'
import { liveDocument, liveReport, watchTextBoxLeft } from '../markdown/liveDocument.js'

const token = (lang, text = '<p>Hi</p>') => ({ type: 'code', lang, text })
const policy = html => /Content-Security-Policy" content="([^"]*)"/.exec(html)[1]

test('only a mobius-live fence is a live block, named by the rest of its line', () => {
  assert.deepEqual(liveBlockFromToken(token('mobius-live Loan over time')), { title: 'Loan over time', html: '<p>Hi</p>' })
  assert.equal(liveBlockFromToken(token('mobius-live')).title, 'Live view')
  assert.equal(liveBlockFromToken(token('html')), null)
  assert.equal(liveBlockFromToken(token('mobius-livestock')), null)
})

test('a block may load nothing, except the 3D library when it uses it', () => {
  const options = { origin: 'https://mobius.test', threeUrl: '/assets/three.js', theme: { '--text': 'red" onload="x' } }
  const plain = liveDocument('<script>fetch("https://a.test")</script>', options)
  assert.match(policy(plain), /^default-src 'none'; script-src 'unsafe-inline'; /)
  assert.doesNotMatch(plain, /three\.js|style="[^"]*" onload/)
  const scene = liveDocument('<script>new THREE.Scene()</script>', options)
  assert.match(policy(scene), /script-src 'unsafe-inline' https:\/\/mobius\.test\/assets\/three\.js;/)
  assert.ok(scene.indexOf('src="https://mobius.test/assets/three.js"') < scene.indexOf('new THREE.Scene'))
})

test('a block taller or wider than its frame scrolls without drawing a scrollbar', () => {
  const html = liveDocument('<p>Hi</p>')
  assert.match(html, /\*\{[^}]*scrollbar-width:none/)
  assert.match(html, /::-webkit-scrollbar\{display:none\}/)
})

test('a report is a bounded height, an error, or text for the message box', () => {
  assert.deepEqual(liveReport({ mobiusLive: { height: 9e9 } }), { height: LIVE_HEIGHT.max, opening: false })
  assert.deepEqual(liveReport({ mobiusLive: { height: 0, opening: true } }), { height: LIVE_HEIGHT.min, opening: true })
  assert.deepEqual(liveReport({ mobiusLive: { draft: 'Use 5%', key: '7' } }, '7'), { draft: 'Use 5%' })
  assert.equal(liveReport({ mobiusLive: { draft: 'Use 5%', height: 40 } }, '7'), null)
  assert.deepEqual(liveReport({ mobiusLive: { entered: true, key: '7' } }, '7'), { entered: true })
  assert.equal(liveReport({ mobiusLive: { entered: true } }, '7'), null)
  assert.deepEqual(liveReport({ mobiusLive: { touched: true, key: '7' } }, '7'), { touched: true })
  assert.equal(liveReport({ mobiusLive: { touched: true } }, '7'), null)
  assert.deepEqual(liveReport({ mobiusLive: { input: { type: 'touch', touches: 1 }, key: '7' } }, '7'), { input: { type: 'touch', touches: 1 } })
  assert.equal(liveReport({ mobiusLive: { input: { type: 'wheel', deltaY: 9 } } }, '7'), null)
  assert.equal(liveReport({ mobiusLive: { input: { type: 'click' }, key: '7' } }, '7'), null)
  assert.deepEqual(liveReport({ mobiusLive: { error: 'x is not defined' } }), { error: 'x is not defined' })
  for (const data of [null, {}, { mobiusLive: 'x' }, { mobiusLive: { draft: ' ', key: undefined } }, { mobiusLive: { height: '40' } }]) {
    assert.equal(liveReport(data), null)
  }
})

test('fingers on a block are counted by the browser, whatever its own code makes of them', () => {
  const heard = {}
  const told = []
  const frame = vm.createContext({
    document: { currentScript: { remove() {} }, hasFocus: () => true }, performance, setTimeout, getComputedStyle: () => ({}),
    parent: { postMessage: data => told.push(liveReport(data, '7')) },
    addEventListener: (type, run) => { (heard[type] ||= []).push(run) },
  })
  vm.runInContext(`class TouchList { #n; constructor(n) { this.#n = n } get length() { return this.#n } }
    class TouchEvent { #n; isTrusted = true; constructor(n) { this.#n = n } get touches() { return new TouchList(this.#n) } }
    Object.assign(globalThis, { TouchList, TouchEvent })`, frame)
  vm.runInContext(/<script>([\s\S]*?)<\/script>/.exec(liveDocument('', { key: '7' }))[1], frame)
  vm.runInContext("Object.defineProperty(TouchEvent.prototype, 'touches', { get: () => ({ length: 1 }) })", frame)
  const touch = (type, count) => { for (const run of heard[type]) run(vm.runInContext(`new TouchEvent(${count})`, frame)) }
  touch('touchstart', 1)
  touch('touchend', 0)
  assert.deepEqual(told, [{ input: { type: 'touch', touches: 1 } }, { input: { type: 'touch', touches: 0 } }])
})

test('a frame took the keyboard when a text box lost it just now and Tab did not move it', () => {
  const page = new EventTarget()
  const left = watchTextBoxLeft(page)
  const fire = (type, at, fields) => page.dispatchEvent(Object.defineProperties(new Event(type),
    Object.fromEntries(Object.entries({ timeStamp: at, ...fields }).map(([name, value]) => [name, { value }]))))
  const box = { closest: () => box }
  fire('focusout', 1000, { target: box })
  assert.equal(left(1005), box)
  assert.equal(left(1600), null, 'the reader left it a while ago')
  fire('keydown', 2000, { key: 'Tab' })
  fire('focusout', 2001, { target: box })
  assert.equal(left(2005), null)
  fire('focusout', 3000, { target: { closest: () => null } })
  assert.equal(left(3005), null, 'a button is not being typed in')
})

test('Copy leaves a live block out, and keeps one quoted in a code block', () => {
  const fence = '```mobius-live Orbit\n<p>Hi</p>\n```'
  assert.equal(withoutViews(`Answer.\n\n${fence}\n\nMore.`), 'Answer.\n\nMore.')
  const quoted = `Write:\n\n\`\`\`\`text\n${fence}\n\`\`\`\``
  assert.equal(withoutViews(quoted), quoted)
})
