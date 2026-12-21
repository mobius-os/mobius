#!/usr/bin/env node
// Combine the test:lib shards and apply the suite's coverage thresholds.
//
//   node scripts/merge-lib-coverage.mjs <shard-dir>
//
// <shard-dir> holds what scripts/test-lib-shard.mjs wrote for every shard.
// This fails unless
//
// 1. the manifests are shards 1..N of one N-way split, each present once,
//    and together ran every file of the suite's own `$(find ...)` listing
//    exactly once and nothing else;
// 2. every shard's raw coverage directory holds exactly the files its
//    manifest recorded when the shard finished, byte for byte, and no other
//    shard's directory is present;
// 3. node's test runner, given all shards' raw V8 coverage, finds the
//    package.json test:lib:coverage thresholds met; and
// 4. that combined report names every source file any shard measured, a
//    sanity check that node really read the replayed coverage.
//
// Check 4 cannot stand in for check 2: a cache-busted module is measured
// once per test process, so losing one process's record leaves every path
// in the report and only shifts the percentages, in either direction.
//
// Why replay rather than add up the shards' lcov reports: a file imported
// with a cache-busting query (`themeService.js?t=<random>`) is a separate
// entry in node's report for every distinct URL, and lcov keeps only the
// path, so the shards' reports cannot be lined up with one unsharded run.
// Node's own merge, given the raw coverage with its URLs, can. The replay is
// that suite command with replay-lib-coverage.test.mjs in place of the test
// files and without the Vite loader, which only shapes the tests' own
// imports: coverage scope, thresholds and their comparison stay node's.

import { spawnSync } from 'node:child_process'
import { existsSync, readdirSync, readFileSync, rmSync } from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

import {
  compareText, coverageThresholds, FRONTEND_DIR, listSuiteFiles, readSuiteScript,
  sha256, SUITE_SCRIPT, withFiles, withReporters,
} from './test-lib-shard.mjs'

const MANIFEST = /^lib-(\d+)\.json$/
const RAW_DIR = /^lib-(\d+)-v8$/
const LOADER = /\s--(?:experimental-)?loader[= ]\S+/g
export const REPLAY_TEST = path.join('scripts', 'replay-lib-coverage.test.mjs')
export const REPLAY_ENV = 'MOBIUS_REPLAY_COVERAGE_DIR'

// Shards 1..N of one N-way split, each once, that ran `expected` exactly once.
export function verifyManifests(manifests, expected) {
  if (manifests.length === 0) return ['no shard manifests found']
  const problems = []
  const totals = new Set(manifests.map(manifest => manifest.total))
  if (totals.size !== 1) problems.push(`shards disagree on the shard count: ${[...totals].join(', ')}`)
  const total = Math.max(...totals)
  const indexes = manifests.map(manifest => manifest.shard).sort((a, b) => a - b)
  const wanted = Array.from({ length: total }, (_, index) => index + 1)
  if (indexes.join(',') !== wanted.join(',')) {
    problems.push(`expected shards ${wanted.join(', ')} once each, found ${indexes.join(', ')}`)
  }
  for (const manifest of manifests) {
    if (manifest.suite !== SUITE_SCRIPT) problems.push(`shard ${manifest.shard} ran ${manifest.suite}, not ${SUITE_SCRIPT}`)
    if (!Array.isArray(manifest.files) || manifest.files.length === 0) problems.push(`shard ${manifest.shard} ran no files`)
  }
  const runs = new Map()
  for (const manifest of manifests) {
    for (const file of manifest.files ?? []) runs.set(file, [...(runs.get(file) ?? []), manifest.shard])
  }
  const expectedSet = new Set(expected)
  const missing = expected.filter(file => !runs.has(file))
  const extra = [...runs.keys()].filter(file => !expectedSet.has(file)).sort(compareText)
  const repeated = [...runs].filter(([, shards]) => shards.length > 1)
  const sample = list => list.slice(0, 10).join(', ') + (list.length > 10 ? `, and ${list.length - 10} more` : '')
  if (missing.length) problems.push(`${missing.length} listed test files ran in no shard: ${sample(missing)}`)
  if (extra.length) problems.push(`${extra.length} files ran that the listing does not name: ${sample(extra)}`)
  if (repeated.length) {
    problems.push(`${repeated.length} files ran in more than one shard: ${sample(repeated.map(([file, shards]) => `${file} (${shards.join(', ')})`))}`)
  }
  return problems
}

// Raw coverage lost, added or altered since each shard recorded it.
export function rawCoverageProblems(directory, manifests) {
  const problems = []
  const shards = new Set(manifests.map(manifest => manifest.shard))
  for (const name of readdirSync(directory).sort(compareText)) {
    const match = RAW_DIR.exec(name)
    if (match && !shards.has(Number(match[1]))) problems.push(`${name} belongs to no shard manifest`)
  }
  for (const { shard, raw } of manifests) {
    if (!Array.isArray(raw) || raw.length === 0) {
      problems.push(`shard ${shard} recorded no raw coverage`)
      continue
    }
    const dir = path.join(directory, `lib-${shard}-v8`)
    const present = existsSync(dir) ? readdirSync(dir).sort(compareText) : []
    const recorded = new Map(raw.map(entry => [entry.name, entry.sha256]))
    const missing = [...recorded.keys()].filter(name => !present.includes(name))
    const unexpected = present.filter(name => !recorded.has(name))
    const altered = present.filter(name => recorded.has(name) && sha256(readFileSync(path.join(dir, name))) !== recorded.get(name))
    const sample = list => list.slice(0, 5).join(', ') + (list.length > 5 ? `, and ${list.length - 5} more` : '')
    if (missing.length) problems.push(`shard ${shard} is missing ${missing.length} of its ${recorded.size} raw coverage files: ${sample(missing)}`)
    if (unexpected.length) problems.push(`shard ${shard} has ${unexpected.length} raw coverage files it did not record: ${sample(unexpected)}`)
    if (altered.length) problems.push(`shard ${shard} has ${altered.length} raw coverage files that changed since it recorded them: ${sample(altered)}`)
  }
  return problems
}

export function readManifests(directory) {
  return readdirSync(directory)
    .filter(name => MANIFEST.test(name))
    .map(name => {
      const manifest = JSON.parse(readFileSync(path.join(directory, name), 'utf8'))
      if (Number(MANIFEST.exec(name)[1]) !== manifest.shard) throw new Error(`${name} describes shard ${manifest.shard}`)
      return manifest
    })
    .sort((a, b) => a.shard - b.shard)
}

// The suite command, thresholds kept, replaying instead of testing.
export function replayCommand(script, { lcov }) {
  coverageThresholds(script)
  if ([...script.matchAll(LOADER)].length > 1) throw new Error(`${SUITE_SCRIPT} sets more than one loader`)
  return withFiles(withReporters(script.replace(LOADER, ''), [['lcov', lcov]]), [REPLAY_TEST])
}

export function lcovSourcePaths(text) {
  const paths = new Set()
  for (const line of text.split(/\r?\n/)) if (line.startsWith('SF:')) paths.add(line.slice(3))
  return paths
}

// Source files some shard measured that the combined report lacks.
export function missingFromReplay(shardReports, replayReport) {
  const combined = lcovSourcePaths(replayReport)
  const missing = new Set()
  for (const report of shardReports) {
    for (const source of lcovSourcePaths(report)) if (!combined.has(source)) missing.add(source)
  }
  return [...missing].sort(compareText)
}

function main(argv) {
  if (argv.length !== 1 || argv[0].startsWith('-')) throw new Error('usage: merge-lib-coverage.mjs <shard-dir>')
  const directory = path.resolve(argv[0])
  const script = readSuiteScript()
  const thresholds = coverageThresholds(script)

  const manifests = readManifests(directory)
  const problems = verifyManifests(manifests, listSuiteFiles(script))
  for (const manifest of manifests) {
    if (!existsSync(path.join(directory, `lib-${manifest.shard}.lcov`))) {
      problems.push(`shard ${manifest.shard} left no lib-${manifest.shard}.lcov`)
    }
  }
  problems.push(...rawCoverageProblems(directory, manifests))
  if (problems.length) {
    for (const problem of problems) console.error(`Error: ${problem}`)
    return 1
  }
  const fileCount = manifests.reduce((sum, manifest) => sum + manifest.files.length, 0)
  const rawCount = manifests.reduce((sum, manifest) => sum + manifest.raw.length, 0)
  console.log(`${SUITE_SCRIPT}: ${manifests.length} shards ran all ${fileCount} listed test files exactly once`)
  console.log(`all ${rawCount} raw coverage files arrived as the shards recorded them`)
  console.log(`replaying their coverage; thresholds: lines ${thresholds.lines}%, branches ${thresholds.branches}%, functions ${thresholds.functions}%`)

  const lcov = path.join(directory, 'combined.lcov')
  rmSync(lcov, { force: true })
  const result = spawnSync('sh', ['-c', replayCommand(script, { lcov: path.relative(FRONTEND_DIR, lcov) })], {
    cwd: FRONTEND_DIR,
    stdio: 'inherit',
    env: { ...process.env, [REPLAY_ENV]: directory, MOBIUS_TEST_CONCURRENCY: '1' },
  })
  if (result.error) throw result.error
  if (!existsSync(lcov)) {
    console.error('Error: the replay wrote no combined coverage report')
    return 1
  }
  const missing = missingFromReplay(
    manifests.map(manifest => readFileSync(path.join(directory, `lib-${manifest.shard}.lcov`), 'utf8')),
    readFileSync(lcov, 'utf8'),
  )
  if (missing.length) {
    console.error(`Error: the combined coverage lacks ${missing.length} files the shards measured: ${missing.slice(0, 10).join(', ')}`)
    return 1
  }
  if (result.signal) return 1
  return result.status ?? 1
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  try {
    process.exitCode = main(process.argv.slice(2))
  } catch (error) {
    console.error(`merge-lib-coverage: ${error.message}`)
    process.exitCode = 1
  }
}
