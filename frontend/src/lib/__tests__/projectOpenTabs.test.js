import test from 'node:test'
import assert from 'node:assert/strict'
import { projectOpenTabsKey, readProjectOpenTabs, rememberProjectOpenTabs } from '../projectOpenTabs.js'

function memoryStorage() {
  const values = new Map()
  return {
    getItem: key => (values.has(key) ? values.get(key) : null),
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
    values,
  }
}

test('a reload returns to the open file, the other open items and the Files level', () => {
  const storage = memoryStorage()
  const key = projectOpenTabsKey('project-1')
  rememberProjectOpenTabs(key, { tabs: ['chat:7', 'file:src/app.js', 'artifact:site'], activeTab: 'file:src/app.js', files: 'changes' }, storage)
  assert.deepEqual(readProjectOpenTabs(key, storage), {
    tabs: ['chat:7', 'file:src/app.js', 'artifact:site'],
    activeTab: 'file:src/app.js',
    files: 'changes',
  })
})

test('a project with nothing open forgets its entry rather than keeping an empty one', () => {
  const storage = memoryStorage()
  const key = projectOpenTabsKey('project-1')
  rememberProjectOpenTabs(key, { tabs: ['results'], activeTab: 'results', files: null }, storage)
  rememberProjectOpenTabs(key, { tabs: [], activeTab: '', files: null }, storage)
  assert.equal(storage.values.size, 0)
  assert.deepEqual(readProjectOpenTabs(key, storage), { tabs: [], activeTab: '', files: null })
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
  }))
  assert.deepEqual(readProjectOpenTabs(key, storage), {
    tabs: ['chat:1', 'results', 'shared:9'],
    activeTab: 'chat:1',
    files: null,
  })
  storage.setItem(key, '{not json')
  assert.deepEqual(readProjectOpenTabs(key, storage), { tabs: [], activeTab: '', files: null })
})

test('storage that refuses writes leaves the project working, only unremembered', () => {
  const refusing = { getItem: () => null, setItem() { throw new Error('quota') }, removeItem() {} }
  assert.doesNotThrow(() => rememberProjectOpenTabs('k', { tabs: ['results'], activeTab: 'results', files: null }, refusing))
  assert.deepEqual(readProjectOpenTabs('k', null), { tabs: [], activeTab: '', files: null })
})
