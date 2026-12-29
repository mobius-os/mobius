/* Which of the apps' buttons, components and parts Möbius shows, and what a
   component in a frame may report. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { buildExtras, NO_EXTRAS, runningLayers } from '../appExtras.js'
import { createActiveFrames, frameReport, FRAME_HEIGHT, layerReport, layerScene } from '../frameExtra.js'
import { appSlashCommands, matchSlashCommands } from '../../components/ChatView/slashCommands.js'

const frame = { id: 'saver', title: 'Save', in: [] }
const action = { id: 'save', title: 'Save to Notes', opens: 'saver', in: ['message', 'composer'] }
const app = (slug, contributes) => ({ id: slug.length, slug, name: slug[0].toUpperCase() + slug.slice(1),
  contributes: { actions: [], components: [], parts: [], frame_digest: 'd', page_version: null, ...contributes } })
const notes = app('notes', { actions: [action], components: [frame] })

test('a place shows each app’s buttons, in a steady order, with nothing app-specific', () => {
  const zed = app('zed', { actions: [{ ...action, title: 'Zed' }], components: [frame] })
  const extras = buildExtras([zed, notes])
  assert.deepEqual(extras.actions('message').map(extra => extra.title), ['Save to Notes', 'Zed'])
  assert.deepEqual(extras.actions('chat'), [])
  assert.equal(extras.actions('message'), extras.actions('message'), 'readers re-render only when extras change')
  assert.equal(extras.actions('message')[0].component, frame)
  assert.deepEqual(NO_EXTRAS.actions('message'), [])
})

test('only what the server admits now is shown', () => {
  const view = { id: 'reader', title: 'Reader', in: ['reply'] }
  const declared = { actions: [action], components: [frame, view], parts: [{ part: 'composer', file: 'ui/box.jsx', replaces: false }] }
  const refused = buildExtras([app('notes', { ...declared, frame_digest: null })])
  assert.deepEqual([refused.actions('message'), refused.reply('notes'), refused.parts('composer')], [[], null, []])
  const admitted = buildExtras([app('notes', { ...declared, page_version: 'v' })])
  assert.equal(admitted.reply('notes').component, view)
  assert.equal(admitted.reply('notes', 'saver'), null, 'a component opened by a button is not for replies')
  assert.equal(admitted.parts('composer')[0].app.slug, 'notes')
  assert.deepEqual(admitted.parts('drawer'), [])
  assert.deepEqual(buildExtras([{ ...notes, contributes: null }]).actions('message'), [])
  assert.deepEqual(buildExtras([{ ...notes, deleted_at: 'now' }]).actions('message'), [])
})

test('an app draws over a new chat, and reads the words only with the owner’s permission', () => {
  const sky = { id: 'sky', title: 'Sky', in: ['new-chat'] }
  const snow = app('snow', { components: [sky] })
  const grant = version => ({ ...snow, capability_contract: { runtime: { 'chat.draft.read': { version } } } })
  assert.deepEqual(buildExtras([snow]).layers, [{ app: snow, component: sky, readsDraft: false }])
  assert.equal(buildExtras([grant(1)]).layers[0].readsDraft, true)
  assert.equal(buildExtras([grant(2)]).layers[0].readsDraft, false)
  assert.deepEqual(buildExtras([notes, app('snow', { components: [sky], frame_digest: null })]).layers, [])
  const report = (view, sessionId = 's') => layerReport({ type: 'moebius:app-block-state', sessionId, view }, 's')
  assert.deepEqual([report({}), report({ done: true }), report({ declined: true })].map(said => said.done), [false, true, true])
  assert.deepEqual([report(null), report({}, 'other')], [null, null])
  assert.equal(report({}).picture, null, 'one that leaves the picture alone does not put it back for another')
  assert.deepEqual(report({ picture: { turn: 12.5, scale: 9 } }).picture, { turn: 12.5, scale: 1.25 })
  assert.deepEqual(report({ picture: { turn: 'x', scale: null } }).picture, { turn: 0, scale: 1 })
})

test('two drawings run, one per app, and the next app takes a place given up while writing', () => {
  const sky = id => ({ id, title: 'Sky', in: ['new-chat'] })
  const crowd = ['three', 'one', 'two'].map(slug => app(slug, { components: [sky('sky'), sky('rain')] }))
  const { layers } = buildExtras(crowd)
  assert.deepEqual(layers.map(layer => `${layer.app.slug}/${layer.component.id}`), ['one/sky', 'three/sky', 'two/sky'])
  const running = ended => runningLayers(layers.map(({ app: { slug } }) => ({ id: slug })), ended).map(layer => layer.id)
  assert.deepEqual(running([]), ['one', 'three'], 'by name')
  assert.deepEqual(running([{ id: 'one', leaving: false }]), ['three', 'two'])
  assert.deepEqual(running([{ id: 'one', leaving: true }]), ['three'], 'none starts during the goodbye')
})

test('without permission a drawing cannot work the words out', () => {
  const scene = { width: 400, composer: { left: 0, right: 400, top: 700 }, caret: { x: 40.5, y: 720 }, edits: 11, empty: false, text: 'hello', leaving: false }
  assert.equal(layerScene(scene, true), scene)
  const told = layerScene(scene, false)
  assert.deepEqual(told, { width: 400, composer: scene.composer, edits: 2, empty: false, leaving: false })
  const next = { ...scene, caret: { x: 48, y: 720 }, edits: 12, text: 'hello!' }
  assert.deepEqual(layerScene(next, false), told, 'the next key tells it nothing')
})

test('message-box buttons are commands too, after Möbius’s own', () => {
  const commands = appSlashCommands(buildExtras([notes, app('goalie', {
    actions: [{ ...action, id: 'goal' }], components: [frame],
  })]).actions('composer'))
  assert.deepEqual(commands.map(command => command.name), ['goalie-goal', 'save'])
  assert.equal(matchSlashCommands('/goal', commands)[0].name, 'goal')
  assert.deepEqual(matchSlashCommands('/', commands).slice(-2).map(command => command.name), ['goalie-goal', 'save'])
  assert.equal(matchSlashCommands('/sav', commands)[0].extra.app, notes)
})

test('a report sets a bounded height, whether it is in use and that it is done', () => {
  assert.deepEqual(frameReport({ type: 'moebius:app-block-state', sessionId: 's', view: { declined: true } }, 's'), { declined: true })
  const report = (view, sessionId = 's') => frameReport({ type: 'moebius:app-block-state', sessionId, view }, 's')
  assert.deepEqual(report({ height: 51.6, active: true, html: '<b>' }), { height: 52, active: true })
  assert.equal(report({ height: 9e9 }).height, FRAME_HEIGHT.max)
  assert.equal(report({ height: -4 }).height, FRAME_HEIGHT.min)
  assert.equal(report({ height: 50, insert: 'text' }).insert, undefined, 'text is given only with done')
  assert.equal(report({ height: 50, done: true, insert: 'text' }).insert, 'text')
  assert.deepEqual(report({ done: true }), { done: true, insert: '' }, 'one that is done has no height to give')
  for (const view of [null, 'x', {}, { height: '50' }, { height: NaN }]) assert.equal(report(view), null)
  assert.equal(report({ height: 50 }, 'other'), null)
})

test('one component per app is in use, and another app keeps its own', () => {
  const frames = createActiveFrames()
  frames.claim(1, 'a')
  frames.claim(2, 'c')
  frames.claim(1, 'b')
  frames.release(1, 'a')
  assert.equal(frames.current(1), 'b', 'the replaced one cannot release its successor')
  assert.equal(frames.current(2), 'c')
  frames.release(1, 'b')
  assert.equal(frames.current(1), null)
})
