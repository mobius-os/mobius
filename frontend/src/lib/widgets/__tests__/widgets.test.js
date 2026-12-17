import { test } from 'node:test'
import assert from 'node:assert/strict'
import { widgetBlockFromToken } from '../../../components/ChatView/markdown/widgetBlock.js'
import { addWidgetToHomeScreen, nativeWidgets } from '../nativeWidgets.js'
import { WIDGET_FRAME_PATH, WIDGET_PREVIEW_SIZES, defaultWidgetSize, widgetOpenUrl } from '../previewFrame.js'

const fence = (text, lang = 'mobius-widget') => ({ type: 'code', lang, text })

test('a mobius-widget fence names one saved widget by id', () => {
  assert.deepEqual(widgetBlockFromToken(fence('{"id":"minesweeper"}')), { id: 'minesweeper' })
  assert.equal(widgetBlockFromToken(fence('{"id":"minesweeper"}', 'json')), null)
  assert.equal(widgetBlockFromToken(fence('{"id":"Not An Id"}')), null)
  assert.equal(widgetBlockFromToken(fence('{"id":"x","spec":{}}'))?.id, 'x') // extra fields are ignored
  assert.equal(widgetBlockFromToken(fence('not json')), null)
  assert.equal(widgetBlockFromToken(fence('["minesweeper"]')), null)
  assert.equal(widgetBlockFromToken(fence(`{"id":"a","pad":"${'x'.repeat(2000)}"}`)), null)
})

test('the preview frame is its own served document, not inline content', () => {
  // A srcdoc frame inherits the shell's policy, which forbids compiling scripts.
  assert.equal(WIDGET_FRAME_PATH, '/api/widgets/frame.html')
})

test('a preview opens at medium when the widget has it, else its first size', () => {
  assert.equal(defaultWidgetSize({ layouts: { small: {}, medium: {}, large: {} } }), 'medium')
  assert.equal(defaultWidgetSize({ layouts: { large: {} } }), 'large')
  assert.equal(defaultWidgetSize({ layouts: { large: {}, small: {} } }), 'small')
  assert.deepEqual(Object.keys(WIDGET_PREVIEW_SIZES), ['small', 'medium', 'large'])
})

function fakePhone({ save = { saved: true }, pin = 'requested' } = {}) {
  const calls = []
  const widgets = {
    save: async (spec, options) => { calls.push(options ? ['save', spec.id, options] : ['save', spec.id]); return save },
    pin: async (id, size) => { calls.push(['pin', id, size]); return pin },
  }
  return { calls, win: { MobiusNative: { widgets } } }
}

test('Add to home screen saves the spec on the phone, then asks to place it', async () => {
  const phone = fakePhone()
  assert.equal(await addWidgetToHomeScreen({ id: 'habit-streak' }, 'small', phone.win), 'requested')
  assert.deepEqual(phone.calls, [['save', 'habit-streak'], ['pin', 'habit-streak', 'small']])
})

test('a launcher that cannot place widgets still keeps the saved spec', async () => {
  const phone = fakePhone({ pin: 'unsupported' })
  assert.equal(await addWidgetToHomeScreen({ id: 'x' }, 'large', phone.win), 'unsupported')
})

test('a refused save never asks to place the widget', async () => {
  const phone = fakePhone({ save: { error: { code: 'invalid', message: 'Spec v2 is not supported.' } } })
  assert.deepEqual(await addWidgetToHomeScreen({ id: 'x' }, 'small', phone.win), { error: 'Spec v2 is not supported.' })
  assert.deepEqual(phone.calls, [['save', 'x']])
})

test('outside the phone app there is no widget bridge', async () => {
  assert.equal(nativeWidgets({}), null)
  assert.equal(nativeWidgets({ MobiusNative: { registerPush() {} } }), null)
  assert.equal(await addWidgetToHomeScreen({ id: 'x' }, 'small', {}), 'unavailable')
})

test('a widget with live data goes to the phone with a key for its data alone', async () => {
  const phone = fakePhone()
  const minted = []
  const mint = async id => { minted.push(id); return 'mwk_test' }
  assert.equal(await addWidgetToHomeScreen({ id: 'usage', data: { source: 'agent-usage' } }, 'small', phone.win, mint), 'requested')
  assert.deepEqual(minted, ['usage'])
  assert.deepEqual(phone.calls[0], ['save', 'usage', { dataKey: 'mwk_test' }])
  // A widget without data never mints one.
  await addWidgetToHomeScreen({ id: 'plain' }, 'small', phone.win, mint)
  assert.deepEqual(minted, ['usage'])
})

test('an open action only goes to a workspace address on this origin', () => {
  const origin = 'https://box.example'
  const url = widgetOpenUrl('/shell/?app=4', origin)
  assert.ok(url instanceof URL) // the shell's handler reads url.searchParams
  assert.equal(url.searchParams.get('app'), '4')
  assert.equal(widgetOpenUrl('//evil.example/x', origin), null)
  assert.equal(widgetOpenUrl('/\\evil.example', origin), null)
  assert.equal(widgetOpenUrl('https://evil.example/', origin), null)
  assert.equal(widgetOpenUrl(42, origin), null)
})
