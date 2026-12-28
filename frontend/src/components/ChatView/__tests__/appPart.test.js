/* Several apps drawing one part of Möbius (components/AppExtras/part.jsx). The
   mounted behaviour is in tests/app-extras.spec.mjs. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { AppExtrasContext } from '../../AppExtras/appExtrasContext.js'
import { part } from '../../AppExtras/part.jsx'
import { buildExtras } from '../../../lib/appExtras.js'
import { loadPageCode, pageCode } from '../../../lib/pageCode.js'

const app = (id, name, code, replaces = false) => ({
  id, slug: name.toLowerCase(), name, code,
  contributes: { actions: [], components: [], frame_digest: null, page_version: `v${id}`,
    parts: [{ part: 'box', file: 'ui/box.jsx', replaces }] },
})
const wrap = tag => `const { createElement } = __mobiusPage.modules.react
  __mobiusPage.define({ box: ({ Original, ...props }) => createElement('${tag}', null, createElement(Original, props)) })`
const apps = [
  app(1, 'Zed', wrap('z-wrap')),
  app(2, 'Able', wrap('a-wrap')),
  app(3, 'Mid', `const { createElement } = __mobiusPage.modules.react
    __mobiusPage.define({ box: ({ Original, text }) => createElement('m-own', null, text, Original ? ' with the original' : '') })`, true),
]

/** A page that serves each app's code, or what `answer` gives instead. */
function openPage(t, shown, answer = app => new Response(app.code)) {
  const replaced = new Map(['document', 'fetch'].map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]))
  t.after(() => replaced.forEach((was, name) => (was ? Object.defineProperty(globalThis, name, was) : delete globalThis[name])))
  const define = (name, value) => Object.defineProperty(globalThis, name, { configurable: true, writable: true, value })
  define('document', { hidden: true, cookie: '', createElement: () => ({ remove() {} }),
    head: { append: script => new Function(script.textContent)() } })
  define('fetch', async url => answer(shown.find(({ id }) => String(url).includes(`/apps/${id}/`))))
}
const until = async met => { for (let i = 0; i < 100 && !met(); i++) await new Promise(resolve => setTimeout(resolve, 10)) }

test('apps that change one part apply by name, each around the one before; a replacement stands alone', async t => {
  openPage(t, apps)
  const Box = part('box', ({ text }) => createElement('own-box', null, text))
  const render = shown => renderToStaticMarkup(createElement(AppExtrasContext.Provider,
    { value: buildExtras(shown) }, createElement(Box, { text: 'Hi' })))
  assert.equal(render(apps), '<own-box>Hi</own-box>', 'Möbius’s own until the code is in')
  apps.forEach(loadPageCode)
  await until(() => apps.every(pageCode))
  assert.equal(render(apps.slice(0, 2)), '<z-wrap><a-wrap><own-box>Hi</own-box></a-wrap></z-wrap>')
  assert.equal(render(apps), '<z-wrap><m-own>Hi</m-own></z-wrap>')
})

test('a file that exports no component leaves Möbius’s own part, and a restarting server is asked again', async t => {
  const word = app(4, 'Word', "__mobiusPage.define({ box: 'hr' })")
  const late = app(5, 'Late', wrap('l-wrap'))
  const answers = [new Response('', { status: 503 })]
  let asked = 0
  openPage(t, [word, late], ({ id, code }) => {
    if (id === 5) asked += 1
    return (id === 5 && answers.pop()) || new Response(code)
  })
  t.mock.method(console, 'error', () => {})
  const { setTimeout: wait } = globalThis
  const later = []
  t.mock.method(globalThis, 'setTimeout', (run, ms, ...rest) => (ms === 5000 ? later.push(run) : wait(run, ms, ...rest)))
  const Box = part('box', () => createElement('own-box'))
  loadPageCode(word)
  loadPageCode(late)
  await until(() => later.length)
  assert.equal(pageCode(late), null)
  later.forEach(run => run())
  await until(() => pageCode(late))
  assert.equal(asked, 2)
  assert.equal(renderToStaticMarkup(createElement(AppExtrasContext.Provider,
    { value: buildExtras([word, late]) }, createElement(Box))), '<l-wrap><own-box></own-box></l-wrap>')
})
