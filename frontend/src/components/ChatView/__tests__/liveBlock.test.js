/* What a live block's frame is allowed and what it may say. Its behaviour in a
   real browser is in tests/live-blocks.spec.mjs. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { withoutViews } from '../markdown/replyViews.js'
import { LIVE_HEIGHT, liveBlockFromToken, liveDocument, liveReport } from '../markdown/liveBlock.js'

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

test('a report is a bounded height, an error, or text for the message box', () => {
  assert.deepEqual(liveReport({ mobiusLive: { height: 9e9 } }), { height: LIVE_HEIGHT.max })
  assert.deepEqual(liveReport({ mobiusLive: { height: 0 } }), { height: LIVE_HEIGHT.min })
  assert.deepEqual(liveReport({ mobiusLive: { draft: 'Use 5%', key: '7' } }, '7'), { draft: 'Use 5%' })
  assert.equal(liveReport({ mobiusLive: { draft: 'Use 5%', height: 40 } }, '7'), null)
  assert.deepEqual(liveReport({ mobiusLive: { error: 'x is not defined' } }), { error: 'x is not defined' })
  for (const data of [null, {}, { mobiusLive: 'x' }, { mobiusLive: { draft: ' ', key: undefined } }, { mobiusLive: { height: '40' } }]) {
    assert.equal(liveReport(data), null)
  }
})

test('Copy leaves a live block out, and keeps one quoted in a code block', () => {
  const fence = '```mobius-live Orbit\n<p>Hi</p>\n```'
  assert.equal(withoutViews(`Answer.\n\n${fence}\n\nMore.`), 'Answer.\n\nMore.')
  const quoted = `Write:\n\n\`\`\`\`text\n${fence}\n\`\`\`\``
  assert.equal(withoutViews(quoted), quoted)
})
