/* File links preserve their exact path and use normal shell navigation. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { workspaceFileHref, workspaceFileLink, workspaceFilePath } from '../workspaceFile.js'
import { parseShellDeepLink } from '../navigationPersistence.js'

test('file links round-trip spaces and reserved URL characters', () => {
  const file = '/data/my work/notes #1 + 20%.md'
  const url = new URL(workspaceFileHref(file), 'https://mobius.example')
  assert.equal(workspaceFileLink(url), file)
  url.searchParams.set('__mobius_capture', '123')
  assert.deepEqual(parseShellDeepLink(url), { view: 'file', filePath: file })
})

test('malformed paths and mixed shell destinations cannot become file opens', () => {
  for (const path of ['/data/', '/data/sub/../../secret', '/data//foo', '/etc/hosts', '/data/./foo', '/data/hidden\\path', '/data/a\0.txt']) {
    assert.equal(workspaceFilePath(path), null, path)
  }
  for (const query of ['file=/data/file.txt&file=/data/other.txt', 'file=/data/file.txt&app=1']) {
    assert.equal(workspaceFileLink(new URL(`https://mobius.example/shell/?${query}`)), null)
  }
})
