import test from 'node:test'
import assert from 'node:assert/strict'

import {
  BUILDER_CHAT_WORLD,
  FOCUSED_BUILDER_CHAT_SURFACE,
  STANDARD_CHAT_WORLD,
  chatSurfaceKey,
  deriveAppToChatCover,
  deriveChatSurfaceLayers,
  deriveChatSurfaceOwners,
  oneChatModeHandoff,
  oneChatSurfaceKey,
  nextFileCover,
  parkedChatOwners,
  standardContentSurface,
} from '../chatSurfaceModel.js'
import {
  closeTab, openTab, seedFromFlatTabs, setSingleScreen, setViewMode, SINGLE_SLOT_PANE, workspaceReducer,
} from '../paneModel.js'

function workspace({ slot = 'a', left = 'a', right = 'b' } = {}) {
  return {
    singleScreen: slot == null ? null : { kind: 'chat', id: slot },
    panes: {
      left: {
        activeTabKey: `chat:${left}`,
        tabs: [{ kind: 'chat', id: left }],
      },
      right: {
        activeTabKey: `chat:${right}`,
        tabs: [{ kind: 'chat', id: right }],
      },
    },
  }
}

const projection = { visibleLeaves: ['left', 'right'] }

function focusedBuilderLayers(presentedFocusedId) {
  const owners = deriveChatSurfaceOwners({
    workspace: workspace({ slot: 'a', left: 'a', right: 'b' }),
    baseProjection: projection,
    projection: {
      visibleLeaves: ['right'],
      focusedPaneView: true,
    },
  })
  return deriveChatSurfaceLayers(owners, new Map([
    ['left', 'a'],
    ['right', 'b'],
    [FOCUSED_BUILDER_CHAT_SURFACE, presentedFocusedId],
  ]), {
    focusedBuilderPaneId: 'right',
  })
}

test('a legacy absent slot mounts NO Standard ChatView — it never borrows Builder focus', () => {
  const legacy = workspace()
  legacy.focusedPaneId = 'right'
  delete legacy.singleScreen

  const owners = deriveChatSurfaceOwners({
    workspace: legacy,
    baseProjection: projection,
    projection,
  })

  // Two-worlds: an uninitialized Standard is the empty home, so it retains no
  // Standard-world ChatView (it never borrows the focused Builder chat).
  assert.equal(
    owners.some(owner => (
      owner.world === STANDARD_CHAT_WORLD && owner.paneId === SINGLE_SLOT_PANE
    )),
    false,
  )
})

test('an explicit null slot remains the New Chat landing', () => {
  const owners = deriveChatSurfaceOwners({
    workspace: workspace({ slot: null }),
    baseProjection: projection,
    projection,
  })

  assert.equal(
    owners.some(owner => owner.world === STANDARD_CHAT_WORLD),
    false,
  )
})

test('the same chat gets independent Standard and Builder surface owners', () => {
  const owners = deriveChatSurfaceOwners({
    workspace: workspace(),
    baseProjection: projection,
    projection,
  })

  const chatA = owners.filter(owner => String(owner.chatId) === 'a')
  assert.equal(chatA.length, 2)
  assert.deepEqual(
    new Set(chatA.map(owner => owner.world)),
    new Set([STANDARD_CHAT_WORLD, BUILDER_CHAT_WORLD]),
  )
  assert.equal(
    chatA.find(owner => owner.world === STANDARD_CHAT_WORLD).paneId,
    SINGLE_SLOT_PANE,
  )
  assert.notEqual(chatA[0].surfaceKey, chatA[1].surfaceKey)
})

test('a Builder chat keeps its surface key when its tab moves panes', () => {
  const before = deriveChatSurfaceOwners({
    workspace: workspace(),
    baseProjection: projection,
    projection,
  }).find(owner => owner.world === BUILDER_CHAT_WORLD && owner.chatId === 'a')

  const movedWorkspace = workspace({ left: 'b', right: 'a' })
  const after = deriveChatSurfaceOwners({
    workspace: movedWorkspace,
    baseProjection: projection,
    projection,
  }).find(owner => owner.world === BUILDER_CHAT_WORLD && owner.chatId === 'a')

  assert.equal(before.surfaceKey, chatSurfaceKey(BUILDER_CHAT_WORLD, 'a'))
  assert.equal(after.surfaceKey, before.surfaceKey)
  assert.notEqual(after.paneId, before.paneId)
})

test('a Standard duplicate does not suppress Builder chat handoff coverage', () => {
  const owners = deriveChatSurfaceOwners({
    workspace: workspace({ slot: 'a', left: 'b', right: 'c' }),
    baseProjection: projection,
    projection,
  })
  const presented = new Map([['left', 'a']])
  const layers = deriveChatSurfaceLayers(owners, presented)

  assert.ok(layers.some(layer => (
    layer.world === BUILDER_CHAT_WORLD
      && layer.chatId === 'a'
      && layer.role === 'held'
  )))
  assert.ok(layers.some(layer => (
    layer.world === STANDARD_CHAT_WORLD
      && layer.chatId === 'a'
      && layer.role === 'active'
  )))
})

test('focused Builder presentation holds the outgoing chat across pane focus changes', () => {
  const layers = focusedBuilderLayers('a')

  const outgoing = layers.filter(layer => (
    layer.world === BUILDER_CHAT_WORLD && layer.chatId === 'a'
  ))
  assert.equal(outgoing.length, 1, 'the retained ChatView is moved, never duplicated')
  assert.equal(outgoing[0].role, 'held')
  assert.equal(outgoing[0].paneId, 'left', 'runtime ownership stays with its pane')
  assert.equal(outgoing[0].presentationPaneId, 'right',
    'the cover occupies the newly focused presentation rectangle')

  const incoming = layers.find(layer => (
    layer.world === BUILDER_CHAT_WORLD && layer.chatId === 'b'
  ))
  assert.equal(incoming.role, 'staging')
  assert.ok(layers.some(layer => (
    layer.world === STANDARD_CHAT_WORLD
      && layer.chatId === 'a'
      && layer.role === 'active'
  )), 'the parked Standard duplicate remains independent')
})

test('focused Builder presentation releases the cover after destination readiness', () => {
  const layers = focusedBuilderLayers('b')

  assert.equal(layers.some(layer => layer.role !== 'active'), false)
  assert.equal(layers.some(layer => layer.presentationPaneId), false)
})

test('focused Builder presentation never manufactures a stale outgoing cover', () => {
  const layers = focusedBuilderLayers('departed')

  assert.equal(layers.some(layer => layer.chatId === 'departed'), false)
  assert.equal(layers.every(layer => layer.role === 'active'), true)
})

test('an app retains a Standard handoff layer until the destination chat is display-ready', () => {
  const cover = deriveAppToChatCover(
    standardContentSurface({ single: true, fullBleedKey: 'app:39' }),
    standardContentSurface({ single: true, fullBleedKey: 'chat:audit' }),
    null,
  )

  assert.deepEqual(cover, {
    appId: '39',
    chatId: 'audit',
  })
})

test('an app-to-chat handoff follows rapid chat navigation without a blank frame', () => {
  const cover = deriveAppToChatCover(
    standardContentSurface({ single: true, fullBleedKey: 'chat:first' }),
    standardContentSurface({ single: true, fullBleedKey: 'chat:second' }),
    {
      appId: '39',
      chatId: 'first',
    },
  )

  assert.deepEqual(cover, {
    appId: '39',
    chatId: 'second',
  })
})

test('only an app-to-chat Standard transition creates this handoff', () => {
  assert.equal(
    deriveAppToChatCover(
      standardContentSurface({ single: true, fullBleedKey: 'chat:a' }),
      standardContentSurface({ single: true, fullBleedKey: 'chat:b' }),
      null,
    ),
    null,
  )
  assert.equal(
    deriveAppToChatCover(
      standardContentSurface({ single: true, fullBleedKey: 'app:39' }),
      standardContentSurface({ single: true, fullBleedKey: 'app:40' }),
      null,
    ),
    null,
  )
})

test('a Builder full-bleed item never enters the Standard app-to-chat handoff', () => {
  assert.equal(
    standardContentSurface({ single: false, fullBleedKey: 'app:39' }),
    null,
  )
  assert.equal(
    standardContentSurface({ single: false, fullBleedKey: 'chat:audit' }),
    null,
  )
})

test('going back to the chat kept behind the app is not covered', () => {
  const app = standardContentSurface({ single: true, fullBleedKey: 'app:39' })
  const chat = standardContentSurface({ single: true, fullBleedKey: 'chat:a' })
  assert.equal(deriveAppToChatCover(app, chat, null, 'a'), null)
  assert.equal(deriveAppToChatCover(app, chat, { appId: '39', chatId: 'b' }, 'a'), null,
    'a cover raised for another chat drops when the kept one returns')
  assert.deepEqual(deriveAppToChatCover(app, chat, null, 'b'), { appId: '39', chatId: 'a' },
    'any other chat is still opened behind the cover')
})

test('a surface keeps its last painted chat mounted behind an app, in its own world', () => {
  const ws = workspace({ slot: null, left: 'a', right: 'b' })
  ws.singleScreen = { kind: 'app', id: 39 }
  ws.panes.left.tabs.push({ kind: 'app', id: 39 })
  ws.panes.left.activeTabKey = 'app:39'
  const presentedChatBySurface = new Map([[SINGLE_SLOT_PANE, 'a'], ['left', 'a'], ['right', 'b']])
  const parkedOf = (over = {}) => {
    const input = { workspace: ws, baseProjection: projection, projection, presentedChatBySurface, ...over }
    return parkedChatOwners({ ...input, owners: deriveChatSurfaceOwners(input) })
  }
  const parked = parkedOf()
  assert.deepEqual(parked.map(owner => owner.surfaceKey), [
    chatSurfaceKey(BUILDER_CHAT_WORLD, 'a'), chatSurfaceKey(STANDARD_CHAT_WORLD, 'a'),
  ])
  const layers = deriveChatSurfaceLayers([], presentedChatBySurface, { parkedOwners: parked })
  assert.ok(layers.every(layer => layer.role === 'parked'))

  assert.deepEqual(parkedOf({ unparkableChatId: 'a' }), [], 'an unfinished New Chat keeps its own session')
  const closed = { ...ws, singleScreen: null, panes: { ...ws.panes, left: { ...ws.panes.left, tabs: [{ kind: 'app', id: 39 }] } } }
  assert.deepEqual(parkedOf({ workspace: closed }), [],
    'an empty Standard screen keeps none, and closing the tab lets the Builder copy go')
  const moved = { ...ws, singleScreen: null, panes: { ...ws.panes, right: { activeTabKey: 'chat:a', tabs: [{ kind: 'chat', id: 'a' }] } } }
  assert.deepEqual(parkedOf({ workspace: moved }), [], 'a chat shown in another pane is never mounted twice')
})

test('opening a different chat from the app covers the kept one like any chat switch', () => {
  const ws = workspace({ slot: 'b', left: 'x', right: 'y' })
  const input = { workspace: ws, baseProjection: { visibleLeaves: [] }, projection: { visibleLeaves: [] } }
  const owners = deriveChatSurfaceOwners(input)
  const presentedChatBySurface = new Map([[SINGLE_SLOT_PANE, 'a']])
  const parkedOwners = parkedChatOwners({ ...input, owners, presentedChatBySurface })
  assert.deepEqual(deriveChatSurfaceLayers(owners, presentedChatBySurface, { parkedOwners })
    .map(({ chatId, role }) => [chatId, role]), [['a', 'held'], ['b', 'staging']])
})

test('only a same-chat mode flip transfers the position between chat worlds', () => {
  const tab = { kind: 'chat', id: 'a' }
  const standard = setViewMode(setSingleScreen(seedFromFlatTabs([tab]), tab), 'single')
  const builder = setViewMode(standard, 'panes')
  assert.deepEqual(oneChatModeHandoff(standard, builder), { from: 'standard:chat:a', to: 'builder:chat:a' })
  assert.deepEqual(oneChatModeHandoff(builder, standard), { from: 'builder:chat:a', to: 'standard:chat:a' })
  assert.equal(oneChatModeHandoff(standard, standard), null)
  const elsewhere = setSingleScreen(standard, { kind: 'chat', id: 'b' })
  assert.equal(oneChatModeHandoff(elsewhere, setViewMode(elsewhere, 'panes')), null)
  const two = setViewMode(setSingleScreen(seedFromFlatTabs([tab, { kind: 'chat', id: 'b' }]), tab), 'single')
  assert.equal(oneChatModeHandoff(two, setViewMode(two, 'panes')), null)
})

test('a pending mode handoff stays addressed only while that one chat is all the screen shows', () => {
  const tab = { kind: 'chat', id: 'a' }
  const standard = setViewMode(setSingleScreen(seedFromFlatTabs([tab]), tab), 'single')
  assert.equal(oneChatSurfaceKey(standard), 'standard:chat:a')
  assert.equal(oneChatSurfaceKey(setViewMode(standard, 'panes')), 'builder:chat:a')
  assert.equal(oneChatSurfaceKey(setSingleScreen(standard, { kind: 'chat', id: 'b' })), 'standard:chat:b',
    'another chat is another surface, so the pending handoff no longer matches')
  const two = setViewMode(setSingleScreen(seedFromFlatTabs([tab, { kind: 'chat', id: 'b' }]), tab), 'panes')
  assert.equal(oneChatSurfaceKey(two), null)
  assert.equal(oneChatSurfaceKey({ viewMode: 'single', singleScreen: null }), null)
})

test('leaving Builder hands its only chat to the Standard screen the reducer selects', () => {
  const a = { kind: 'chat', id: 'a' }
  const b = { kind: 'chat', id: 'b' }
  const standard = setViewMode(setSingleScreen(seedFromFlatTabs([a]), a), 'single')
  // Builder navigation never rewrites Standard's screen: it still names A.
  const builder = closeTab(openTab(setViewMode(standard, 'panes'), b), 'chat:a')
  assert.equal(builder.singleScreen.id, 'a')
  assert.equal(oneChatSurfaceKey(builder), 'builder:chat:b')
  const leaving = workspaceReducer({ ws: builder, undo: null }, { type: 'SET_VIEW_MODE', mode: 'single' }).ws
  assert.deepEqual(oneChatModeHandoff(builder, leaving), { from: 'builder:chat:b', to: 'standard:chat:b' })
  assert.equal(oneChatModeHandoff(builder, setViewMode(builder, 'single')), null,
    'setViewMode alone keeps Standard on A, a different chat')
})

test('a file stays in front only while the chat opened from it gets ready', () => {
  const onFile = { key: 'file:/data/a.md', cover: null }
  assert.equal(nextFileCover(onFile, 'file:/data/a.md'), onFile)
  const toChat = nextFileCover(onFile, 'chat:one')
  assert.deepEqual(toChat, { key: 'chat:one', cover: { path: '/data/a.md', chatId: 'one', phase: 'held' } })
  // Moving on again, or to anything that is not a chat, needs no cover.
  assert.equal(nextFileCover(toChat, 'chat:two').cover, null)
  assert.equal(nextFileCover(toChat, 'file:/data/a.md').cover, null)
  assert.equal(nextFileCover(onFile, 'app:4').cover, null)
  assert.equal(nextFileCover(onFile, null).cover, null)
})
