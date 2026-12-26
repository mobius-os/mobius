import test from 'node:test'
import assert from 'node:assert/strict'
import {
  clearProjectOpenTabs, forgetProjectOpenTabs, hasProjectPlace, loadedTabs, projectOpenTabsKey, readProjectOpenTabs, rememberProjectOpenTabs,
} from '../projectOpenTabs.js'

function memoryStorage() {
  const values = new Map()
  return {
    getItem: key => (values.has(key) ? values.get(key) : null),
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    values,
  }
}

test('a reload returns to the open file, the other open items, the Files level and the drawer in front', () => {
  const storage = memoryStorage()
  const key = projectOpenTabsKey('project-1')
  rememberProjectOpenTabs(key, { tabs: ['chat:7', 'file:src/app.js', 'artifact:site'], activeTab: 'file:src/app.js', files: 'changes', drawer: true }, storage)
  assert.deepEqual(readProjectOpenTabs(key, storage), {
    tabs: ['chat:7', 'file:src/app.js', 'artifact:site'],
    activeTab: 'file:src/app.js',
    files: 'changes',
    drawer: true,
    newChats: [],
  })
})

test('a project with nothing open forgets its entry rather than keeping an empty one', () => {
  const storage = memoryStorage()
  const key = projectOpenTabsKey('project-1')
  rememberProjectOpenTabs(key, { tabs: ['results'], activeTab: 'results', files: null }, storage)
  rememberProjectOpenTabs(key, { tabs: [], activeTab: '', files: null }, storage)
  assert.equal(storage.values.size, 0)
  assert.deepEqual(readProjectOpenTabs(key, storage), { tabs: [], activeTab: '', files: null, drawer: false, newChats: [] })
})

test('a phone’s drawer left in front with nothing open is kept, so a reload shows the drawer again', () => {
  const storage = memoryStorage()
  const key = projectOpenTabsKey('project-1')
  rememberProjectOpenTabs(key, { tabs: ['chat:7'], activeTab: 'chat:7', files: null, drawer: true }, storage)
  rememberProjectOpenTabs(key, { tabs: [], activeTab: '', files: null, drawer: true }, storage)
  const restored = readProjectOpenTabs(key, storage)
  assert.deepEqual(restored, { tabs: [], activeTab: '', files: null, drawer: true, newChats: [] })
  assert.equal(hasProjectPlace(restored), true, 'a place came back, so the project does not start over')
  assert.equal(hasProjectPlace(readProjectOpenTabs(projectOpenTabsKey('never-opened'), storage)), false)
})

test('a restore over the bound keeps the file in front, even when it was opened last', () => {
  const storage = memoryStorage()
  const key = projectOpenTabsKey('project-1')
  const files = Array.from({ length: 51 }, (_, index) => `file:notes/${index + 1}.md`)
  rememberProjectOpenTabs(key, { tabs: files, activeTab: 'file:notes/51.md', files: null }, storage)
  const restored = readProjectOpenTabs(key, storage)
  assert.equal(restored.tabs.length, 50, 'still bounded')
  assert.equal(restored.activeTab, 'file:notes/51.md', 'the file in front comes back in front')
  assert.deepEqual(restored.tabs, [...files.slice(0, 49), 'file:notes/51.md'], 'after the others, in their order')
  rememberProjectOpenTabs(key, { tabs: files, activeTab: 'file:notes/2.md', files: null }, storage)
  assert.deepEqual(readProjectOpenTabs(key, storage).tabs, files.slice(0, 50), 'one in front within the bound changes nothing')
})

test('a member’s copy of a project id never reads the owner’s own project of that id', () => {
  assert.notEqual(projectOpenTabsKey('5'), projectOpenTabsKey('5', { member: true }))
})

test('a damaged saved value restores only well-formed open items', () => {
  const storage = memoryStorage()
  const key = projectOpenTabsKey('project-1')
  storage.setItem(key, JSON.stringify({
    tabs: ['chat:1', 'chat:1', 'nonsense', 42, 'file:', 'results', 'shared:9'],
    activeTab: 'file:gone.md',
    files: 'somewhere',
    drawer: 'yes',
  }))
  assert.deepEqual(readProjectOpenTabs(key, storage), {
    tabs: ['chat:1', 'results', 'shared:9'],
    activeTab: 'chat:1',
    files: null,
    drawer: false,
    newChats: [],
  })
  storage.setItem(key, '{not json')
  assert.deepEqual(readProjectOpenTabs(key, storage), { tabs: [], activeTab: '', files: null, drawer: false, newChats: [] })
})

test('storage that refuses writes leaves the project working, only unremembered', () => {
  const refusing = { getItem: () => null, setItem() { throw new Error('quota') }, removeItem() {} }
  assert.doesNotThrow(() => rememberProjectOpenTabs('k', { tabs: ['results'], activeTab: 'results', files: null }, refusing))
  assert.deepEqual(readProjectOpenTabs('k', null), { tabs: [], activeTab: '', files: null, drawer: false, newChats: [] })
})

test('signing out forgets every project’s open items and nothing else', () => {
  const storage = memoryStorage()
  storage.setItem('unrelated', 'keep')
  rememberProjectOpenTabs(projectOpenTabsKey('1'), { tabs: ['file:notes/plan.md'], activeTab: 'file:notes/plan.md', files: null }, storage)
  rememberProjectOpenTabs(projectOpenTabsKey('2', { member: true }), { tabs: ['results'], activeTab: 'results', files: 'files' }, storage)
  clearProjectOpenTabs(storage)
  assert.deepEqual([...storage.values.keys()], ['unrelated'])
})

test('a guest session that ends forgets only its project’s open items', () => {
  const storage = memoryStorage()
  const guest = projectOpenTabsKey('1', { member: true })
  const owner = projectOpenTabsKey('1')
  rememberProjectOpenTabs(guest, { tabs: ['file:notes/plan.md'], activeTab: 'file:notes/plan.md', files: null }, storage)
  rememberProjectOpenTabs(owner, { tabs: ['results'], activeTab: 'results', files: null }, storage)
  forgetProjectOpenTabs(guest, storage)
  assert.equal(readProjectOpenTabs(guest, storage).tabs.length, 0)
  assert.deepEqual(readProjectOpenTabs(owner, storage).tabs, ['results'])
})

test('a phone runs an artifact only in front, and keeps one chat waiting; a computer keeps every open tab', () => {
  const open = ['artifact:a', 'chat:1', 'file:x.md', 'artifact:b']
  assert.deepEqual(loadedTabs(open, 'chat:2', false), [...open, 'chat:2'])
  // From a website to a chat: the website stops, with no Close to look for.
  assert.deepEqual(loadedTabs(['artifact:a'], 'chat:1', true), ['chat:1'])
  // A wide project with two websites open narrows while a chat is in front.
  assert.deepEqual(loadedTabs(['artifact:a', 'artifact:b', 'chat:1'], 'chat:1', true), ['chat:1'])
  assert.deepEqual(loadedTabs(open, '', true), ['chat:1', 'file:x.md'], 'also with nothing in front')
  assert.deepEqual(loadedTabs(['chat:1', 'shared:2'], 'artifact:a', true), ['shared:2', 'artifact:a'])
})

test('new chats that are not finished come back with their tabs, and with what waits to be sent in them', () => {
  const storage = memoryStorage()
  const key = projectOpenTabsKey('project-1')
  const waiting = { chatId: 'a', options: { title: 'Plan' }, text: 'Plan the beds', materialized: true }
  const failed = { chatId: 'b', options: {}, text: null, materialized: false }
  const closed = { chatId: 'c', options: {}, text: null, materialized: false }
  rememberProjectOpenTabs(key, { tabs: ['chat:a', 'chat:b'], activeTab: 'chat:b', files: null, newChats: [{ ...waiting, onRetry() {} }, { ...failed, failure: 'offline' }, closed] }, storage)
  assert.deepEqual(readProjectOpenTabs(key, storage).newChats, [waiting, failed])
})
