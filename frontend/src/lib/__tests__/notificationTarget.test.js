import { test } from 'node:test'
import assert from 'node:assert/strict'
import { parseNotificationTarget } from '../notificationTarget.js'

// ── Valid forms round-trip ────────────────────────────────────────────────────

test('in-scope shell app target parses (id and slug, with and without intent)', () => {
  assert.deepEqual(parseNotificationTarget('/shell/?app=7'),
    { view: 'canvas', app: '7', intent: null })
  assert.deepEqual(parseNotificationTarget('/shell/?app=tip-calculator'),
    { view: 'canvas', app: 'tip-calculator', intent: null })
  assert.deepEqual(parseNotificationTarget('/shell/?app=7&intent=artifact:tip-7f3a'),
    { view: 'canvas', app: '7', intent: 'artifact:tip-7f3a' })
})

test('a malformed intent is dropped, not rejected with the whole target', () => {
  assert.deepEqual(parseNotificationTarget('/shell/?app=7&intent=<script>'),
    { view: 'canvas', app: '7', intent: null })
})

test('in-scope shell chat target parses', () => {
  assert.deepEqual(parseNotificationTarget('/shell/?chat=abc-123'),
    { view: 'chat', chatId: 'abc-123', focusQuestion: false })
  assert.deepEqual(parseNotificationTarget('/shell/?chat=abc-123&focus=question'),
    { view: 'chat', chatId: 'abc-123', focusQuestion: true })
})

test('a Settings target opens a known section, or Settings itself otherwise', () => {
  assert.deepEqual(parseNotificationTarget('/shell/?settings=ai-providers'),
    { view: 'settings', section: 'ai-providers' })
  assert.deepEqual(parseNotificationTarget('/shell/?settings'),
    { view: 'settings', section: null })
  // An unknown or hostile section never reaches SettingsView's focus target; a
  // link minted before a section was renamed still lands on Settings.
  assert.deepEqual(parseNotificationTarget('/shell/?settings=old-section'),
    { view: 'settings', section: null })
  assert.deepEqual(parseNotificationTarget('/shell/?settings=<script>'),
    { view: 'settings', section: null })
  // app and chat keep their meaning; a malformed one is not rescued as Settings.
  assert.equal(parseNotificationTarget('/shell/?app=7&settings=github').view, 'canvas')
  assert.equal(parseNotificationTarget('/shell/?app=<x>&settings=github'), null)
})

test('retired out-of-scope app and chat routes fail closed', () => {
  assert.equal(parseNotificationTarget('/app/42'), null)
  assert.equal(parseNotificationTarget('/chat/abc123'), null)
})

test('a same-origin absolute URL parses like its path form', () => {
  const prev = globalThis.location
  globalThis.location = { origin: 'https://mobius.example' }
  try {
    assert.deepEqual(
      parseNotificationTarget('https://mobius.example/shell/?chat=c1'),
      { view: 'chat', chatId: 'c1', focusQuestion: false },
    )
  } finally {
    if (prev === undefined) delete globalThis.location
    else globalThis.location = prev
  }
})

// ── The malicious-target class fails CLOSED (pre-flight §1: app tokens can
//    write `target` free-form, so every unknown shape must parse to null) ─────

test('javascript: and other scheme smuggling parses to null', () => {
  assert.equal(parseNotificationTarget('javascript:alert(1)'), null)
  assert.equal(parseNotificationTarget('data:text/html,<h1>x</h1>'), null)
  assert.equal(parseNotificationTarget('vbscript:msgbox'), null)
})

test('cross-origin and protocol-relative URLs parse to null', () => {
  const prev = globalThis.location
  globalThis.location = { origin: 'https://mobius.example' }
  try {
    assert.equal(parseNotificationTarget('https://evil.com/shell/?app=1'), null)
    assert.equal(parseNotificationTarget('http://mobius.example.evil.com/shell/?app=1'), null)
    assert.equal(parseNotificationTarget('//evil.com/shell/?app=1'), null)
  } finally {
    if (prev === undefined) delete globalThis.location
    else globalThis.location = prev
  }
})

test('an absolute URL with no known own-origin fails closed', () => {
  const prev = globalThis.location
  delete globalThis.location
  try {
    assert.equal(parseNotificationTarget('https://anywhere.example/shell/?app=1'), null)
  } finally {
    if (prev !== undefined) globalThis.location = prev
  }
})

test('id charset violations parse to null', () => {
  assert.equal(parseNotificationTarget('/shell/?app=<script>'), null)
  assert.equal(parseNotificationTarget('/shell/?chat=../../etc'), null)
  assert.equal(parseNotificationTarget('/app/not-a-number'), null)
  assert.equal(parseNotificationTarget('/chat/a b'), null)
})

test('unknown views, paths, and junk parse to null', () => {
  assert.equal(parseNotificationTarget('/shell/?view=notifications'), null)
  assert.equal(parseNotificationTarget('/shell/?view=settings'), null)
  assert.equal(parseNotificationTarget('/shell/?view=evil'), null)
  assert.equal(parseNotificationTarget('/shell/'), null)
  assert.equal(parseNotificationTarget('/admin'), null)
  assert.equal(parseNotificationTarget(''), null)
  assert.equal(parseNotificationTarget(null), null)
  assert.equal(parseNotificationTarget(42), null)
})

test('saved decision navigation focuses the named card even after answer', () => {
  assert.deepEqual(parseNotificationTarget('/shell/?chat=source&focus=question&question=saved-card'),
    { view: 'chat', chatId: 'source', focusQuestion: true, questionId: 'saved-card' })
})

test('the Projects list target parses, so a project invitation opens where it waits', () => {
  assert.deepEqual(parseNotificationTarget('/shell/?projects=1'), { view: 'projects' })
  assert.equal(parseNotificationTarget('/shell/?projects=yes'), null)
})

test('the Shared list target parses, so an invitation to a chat opens where it waits', () => {
  assert.deepEqual(parseNotificationTarget('/shell/?drawer=shared'), { view: 'shared-chats' })
  assert.equal(parseNotificationTarget('/shell/?drawer=anything'), null)
})

test('a project target parses with the same safe ids, so a notice about it opens it', () => {
  assert.deepEqual(parseNotificationTarget('/shell/?project=0b1c-2d'), { view: 'project', projectId: '0b1c-2d' })
  for (const id of ['../x', 'a b', '<x>', '']) assert.equal(parseNotificationTarget(`/shell/?project=${encodeURIComponent(id)}`), null)
})
