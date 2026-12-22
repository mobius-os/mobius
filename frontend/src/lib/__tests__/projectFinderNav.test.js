import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  ancestorFolders,
  filterEntries,
  isAtOrUnder,
  joinPath,
  movedPath,
  parentPath,
} from '../projectFinderNav.js'

test('parentPath walks one level up and bottoms out at root', () => {
  assert.equal(parentPath('a/b/c'), 'a/b')
  assert.equal(parentPath('a'), '')
  assert.equal(parentPath(''), '')
})

test('joinPath drops empty segments and joins a clean dir + name', () => {
  assert.equal(joinPath('', 'a.md'), 'a.md')
  assert.equal(joinPath('src', 'a.md'), 'src/a.md')
  assert.equal(joinPath('src/lib', 'a.md'), 'src/lib/a.md')
})

test('ancestorFolders lists every folder above a path, outermost first', () => {
  assert.deepEqual(ancestorFolders('a/b/c.md'), ['a', 'a/b'])
  assert.deepEqual(ancestorFolders('c.md'), [])
})

test('a folder holds itself and what is inside it, not names that only share a prefix', () => {
  assert.equal(isAtOrUnder('src', 'src'), true)
  assert.equal(isAtOrUnder('src/lib/a.js', 'src'), true)
  assert.equal(isAtOrUnder('srcs/a.js', 'src'), false)
})

test('moving a file or a folder moves the paths inside it and nothing else', () => {
  assert.equal(movedPath('src/lib/b.js', 'src', 'app'), 'app/lib/b.js')
  assert.equal(movedPath('src', 'src', 'app'), 'app')
  assert.equal(movedPath('srcs.md', 'src', 'app'), 'srcs.md')
  assert.equal(movedPath('notes.md', 'notes.md', 'docs/notes.md'), 'docs/notes.md')
})

test('filterEntries matches names case-insensitively, prefixes first', () => {
  const entries = [
    { name: 'core.md' },
    { name: 'readme.md' },
    { name: 'assets' },
  ]
  assert.deepEqual(
    filterEntries(entries, 're').map(e => e.name),
    ['readme.md', 'core.md'],
  )
  assert.deepEqual(filterEntries(entries, ''), entries)
  assert.deepEqual(filterEntries(entries, 'zzz'), [])
})
