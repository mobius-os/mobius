/* File links preserve their exact path and use normal shell navigation. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  distinguishingFolders, fileKind, filesNamedIn, looksLikeFile, workspaceFileHref, workspaceFileLine,
  workspaceFileLink, workspaceFilePath, workspaceFileReference,
} from '../workspaceFile.js'
import { resolveProjectFile, resolveWorkspaceFile } from '../resolveWorkspaceFile.js'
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

test('a file named in prose may carry a line, and patterns are not files', () => {
  assert.deepEqual(workspaceFileReference('/data/a.js'), { path: '/data/a.js', line: null })
  for (const text of ['/data/a.js:12', '/data/a.js:12-20', '/data/a.js:12:5']) {
    assert.deepEqual(workspaceFileReference(text), { path: '/data/a.js', line: 12 }, text)
  }
  for (const text of ['/data/apps/*/index.jsx', '/data/apps/<id>/a.js', '/data/{a,b}.js', 'a.js:12', 'cat /data/a.js']) {
    assert.equal(workspaceFileReference(text), null, text)
  }
})

test('a line survives the link, and a nonsense line is ignored', () => {
  const url = new URL(workspaceFileHref('/data/a.js', 12), 'https://mobius.example')
  assert.equal(workspaceFileLink(url), '/data/a.js')
  assert.equal(workspaceFileLine(url), 12)
  for (const line of ['0', '-3', '1.5', 'x', '']) {
    url.searchParams.set('line', line)
    assert.equal(workspaceFileLine(url), null, line)
  }
})

test('links inside a file resolve against its folder and cannot leave /data', () => {
  const from = '/data/platform/docs/guide.md'
  assert.equal(resolveWorkspaceFile(from, '../README.md#setup'), '/data/platform/README.md')
  assert.equal(resolveWorkspaceFile(from, 'my%20shot.png'), '/data/platform/docs/my shot.png')
  assert.equal(resolveWorkspaceFile(from, '/data/shared/a.pdf'), '/data/shared/a.pdf')
  for (const href of ['https://example.com/a.md', '//example.com/a.md', 'mailto:a@example.com', '#setup', '../../../etc/passwd', '../../../../etc/passwd', '/etc/passwd', '%E0%A4%A', '']) {
    assert.equal(resolveWorkspaceFile(from, href), null, href)
  }
})

test('links inside a project file stay in the project, and never stand for a /data file', () => {
  const from = 'data/docs/guide.md'
  assert.equal(resolveProjectFile(from, '../plan.md#beds'), 'data/plan.md')
  assert.equal(resolveProjectFile(from, 'my%20shot.png'), 'data/docs/my shot.png')
  assert.equal(resolveProjectFile('guide.md', './plan.md'), 'plan.md')
  for (const href of ['/data/shared/list.md', '../../../plan.md', 'https://example.com/a.md', '#beds', '', null]) {
    assert.equal(resolveProjectFile(from, href), null, href)
  }
})

test('files are grouped by name, and a possible folder is not called a file', () => {
  assert.deepEqual(['/data/a.md', '/data/a.PNG', '/data/a.pdf', '/data/a.py', '/data/Makefile'].map(fileKind),
    ['document', 'image', 'pdf', 'code', 'code'])
  assert.equal(looksLikeFile('/data/a.js'), true)
  assert.equal(looksLikeFile('/data/app/Dockerfile'), true)
  assert.equal(looksLikeFile('/data/apps'), false)
})

test('same-named files are told apart by as few folders as it takes', () => {
  const files = filesNamedIn('`/data/apps/one/src/index.js:4`, `/data/apps/two/src/index.js`, `/data/index.js`, `/data/apps/one/a.css`, `/data/apps/one`')
  assert.deepEqual(files, ['/data/apps/one/src/index.js', '/data/apps/two/src/index.js', '/data/index.js', '/data/apps/one/a.css'])
  assert.deepEqual(files.map(file => distinguishingFolders(file, files)), ['one/src', 'two/src', 'data', ''])
  assert.equal(distinguishingFolders('/data/apps/one/a.css', []), '')
})
