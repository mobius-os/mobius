// The only "test" of scripts/merge-lib-coverage.mjs's replay run. Node's
// coverage run points NODE_V8_COVERAGE at a directory it owns, reads every
// raw coverage file its test processes leave there, merges them and applies
// the thresholds. Copying the shards' raw coverage files into that directory
// makes node combine all shards exactly as it combines the processes of one
// unsharded run. This file's own name matches node's default coverage
// exclusion, and it imports nothing outside node, so it adds no coverage.

import assert from 'node:assert/strict'
import { copyFileSync, readdirSync } from 'node:fs'
import path from 'node:path'
import test from 'node:test'

const RAW_COVERAGE_FILE = /^coverage-\d+-\d{13}-\d+\.json$/
const SHARD_RAW_DIR = /^lib-\d+-v8$/

test('replay every shard\'s raw V8 coverage into this coverage run', () => {
  const source = process.env.MOBIUS_REPLAY_COVERAGE_DIR
  const target = process.env.NODE_V8_COVERAGE
  assert.ok(source, 'MOBIUS_REPLAY_COVERAGE_DIR names the shard directory')
  assert.ok(target, 'run under node --test --experimental-test-coverage')
  let copied = 0
  for (const shard of readdirSync(source).filter(name => SHARD_RAW_DIR.test(name))) {
    for (const name of readdirSync(path.join(source, shard)).filter(file => RAW_COVERAGE_FILE.test(file))) {
      copyFileSync(path.join(source, shard, name), path.join(target, name))
      copied++
    }
  }
  assert.ok(copied > 0, `no raw coverage files under ${source}/lib-*-v8`)
})
