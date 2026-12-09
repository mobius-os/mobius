/** The shell precache installs only what a page can need offline. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readdirSync } from 'node:fs'

import { isPrecacheExcluded } from '../../../scripts/precache-policy.mjs'

const publicDir = new URL('../../../public/', import.meta.url)

test('precache manifest excludes developer test and repro pages', () => {
  for (const dir of ['tests', 'gesture-repros']) {
    const files = readdirSync(new URL(`${dir}/`, publicDir))
    assert.ok(files.length > 0, `${dir} still ships files`)
    for (const file of files) assert.equal(isPrecacheExcluded(`${dir}/${file}`), true, `${dir}/${file}`)
  }
})

test('precache manifest excludes icons only the OS fetches at install', () => {
  assert.equal(isPrecacheExcluded('icons/icon-512.png'), true)
  assert.equal(isPrecacheExcluded('apple-touch-icon.png'), true)
})

test('offline-visible files stay precached', () => {
  for (const url of ['index.html', 'offline.html', 'moebius.png', 'mobius-runtime.js',
    'assets/index-abc123.js', 'walkthrough/halloween-mobius.svg', 'icons/notification-badge.svg']) {
    assert.equal(isPrecacheExcluded(url), false, url)
  }
  // A name that merely starts like an excluded folder is not inside it.
  assert.equal(isPrecacheExcluded('tests-overview.html'), false)
})
