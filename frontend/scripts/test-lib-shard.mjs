#!/usr/bin/env node
// Run one shard of the test:lib coverage suite.
//
//   npm run test:lib:shard -- --shard=2/4 [--out=coverage-shards]
//   npm run test:lib:shard -- --shard=1/1 --write-weights
//
// CI splits the lib suite over parallel jobs. Each shard runs exactly the
// package.json `test:lib:coverage` command with two changes: its `$(find
// ...)` listing is replaced by this shard's slice of the same files, and the
// coverage thresholds are left out, because a shard sees only part of the
// suite. It writes, under <out>:
//
//   lib-<n>.json   {suite, shard, total, files, raw}: what this shard ran,
//                  and every raw coverage file it kept with its sha256
//   lib-<n>.lcov   node's own coverage summary of this shard
//   lib-<n>-v8/    the raw V8 coverage node collected, minus the scripts its
//                  coverage report always skips (node: and node_modules)
//
// A shard fails if a test file it ran left no raw coverage, or if a test
// file's process outlived FILE_LIMIT_SECONDS: it is named and killed rather
// than holding the job until its limit. Then
// scripts/merge-lib-coverage.mjs proves the shards ran every listed file
// exactly once, that their raw coverage arrived exactly as each shard recorded
// it, and replays that coverage through node's own test runner,
// which combines it and applies the package.json thresholds exactly as one
// unsharded run would. Local `npm run test` and `npm run test:coverage` stay
// unsharded.
//
// Files are spread by the seconds in test-lib-shard-weights.json (see
// assignShards); a file missing from the table weighs as much as the median
// file. A stale table only unbalances the shards: every file
// still runs in exactly one of them. `--shard=1/1 --write-weights` runs the
// whole suite this way and rewrites the table from its per-file wall times.

import { execFileSync, spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync,
} from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

export const FRONTEND_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
export const SUITE_SCRIPT = 'test:lib:coverage'
export const WEIGHTS_PATH = path.join(FRONTEND_DIR, 'scripts', 'test-lib-shard-weights.json')

// The listing form backend/app/local_change_tests.py also reads.
export const LISTING = /\$\((find\s[^)]*)\)/g
export const THRESHOLD = /\s--test-coverage-(lines|branches|functions)=(\d+(?:\.\d+)?)(?=\s)/g
export const COMPACT_REPORTER = '--test-reporter=./scripts/compact-test-reporter.mjs'
// node's own name for a raw coverage file: coverage-<pid>-<ms>-<n>.json.
export const RAW_COVERAGE_FILE = /^coverage-(\d+)-(\d{13})-(\d+)\.json$/
// Paths are spliced into a shell command; anything unusual is refused.
const SAFE_PATH = /^[\w@%+=:,./-]+$/

export function suiteScript(pkg) {
  const script = pkg?.scripts?.[SUITE_SCRIPT]
  if (typeof script !== 'string') throw new Error(`package.json has no "${SUITE_SCRIPT}" script`)
  return script
}

export function readSuiteScript(frontendDir = FRONTEND_DIR) {
  return suiteScript(JSON.parse(readFileSync(path.join(frontendDir, 'package.json'), 'utf8')))
}

export function coverageThresholds(script) {
  const thresholds = {}
  for (const [, metric, value] of script.matchAll(THRESHOLD)) {
    if (metric in thresholds) throw new Error(`${SUITE_SCRIPT} sets --test-coverage-${metric} twice`)
    thresholds[metric] = Number(value)
  }
  for (const metric of ['lines', 'branches', 'functions']) {
    if (!(metric in thresholds)) throw new Error(`${SUITE_SCRIPT} sets no --test-coverage-${metric}`)
  }
  return thresholds
}

export function listingCommands(script) {
  const commands = [...script.matchAll(LISTING)].map(match => match[1])
  if (commands.length === 0) throw new Error(`${SUITE_SCRIPT} has no $(find ...) listing`)
  return commands
}

export function compareText(a, b) {
  return a < b ? -1 : a > b ? 1 : 0
}

// The suite's files exactly as its own listing finds them, sorted and unique.
export function listSuiteFiles(script, cwd = FRONTEND_DIR) {
  const files = new Set()
  for (const command of listingCommands(script)) {
    const output = execFileSync('sh', ['-c', command], { cwd, encoding: 'utf8' })
    for (const line of output.split('\n')) if (line) files.add(line.replace(/^\.\//, ''))
  }
  if (files.size === 0) throw new Error(`${SUITE_SCRIPT}'s listing found no test files`)
  return [...files].sort(compareText)
}

export function parseShard(value) {
  const match = /^(\d+)\/(\d+)$/.exec(value ?? '')
  const index = Number(match?.[1])
  const total = Number(match?.[2])
  if (!match || total < 1 || index < 1 || index > total) {
    throw new Error(`--shard must be <index>/<total> with 1 <= index <= total, not ${JSON.stringify(value)}`)
  }
  return { index, total }
}

function median(values) {
  if (values.length === 0) return 1
  const sorted = [...values].sort((a, b) => a - b)
  const middle = Math.floor(sorted.length / 2)
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2
}

// node --test starts a run's files in sorted path order, as many at a time
// as --test-concurrency allows (four on a hosted runner, as CI sets it). A
// slow file that sorts late therefore starts late and runs on alone, so a
// shard's length is its simulated schedule, not just its total weight.
export const SHARD_SLOTS = 4

export function simulatedSeconds(files, weightOf, slots = SHARD_SLOTS) {
  const free = new Array(slots).fill(0)
  for (const file of [...files].sort(compareText)) {
    let next = 0
    for (let slot = 1; slot < slots; slot++) if (free[slot] < free[next]) next = slot
    free[next] += weightOf(file)
  }
  return Math.max(...free)
}

export function weightLookup(weights) {
  const isWeight = value => Number.isFinite(value) && value > 0
  const fallback = median(Object.values(weights ?? {}).filter(isWeight))
  return file => (isWeight(weights?.[file]) ? weights[file] : fallback)
}

// Deterministic greedy assignment: heaviest file first (ties by path) onto
// the shard whose simulated schedule stays shortest (ties to the lighter,
// then the lower-numbered shard). Returns one sorted file list per shard;
// together they hold every file exactly once. The split depends only on the
// file list and the weight table, so every shard job computes the same one.
export function assignShards(files, weights, total) {
  if (!Number.isInteger(total) || total < 1) throw new Error(`shard total must be a positive integer, not ${total}`)
  const weightOf = weightLookup(weights)
  const ordered = [...new Set(files)].sort((a, b) => weightOf(b) - weightOf(a) || compareText(a, b))
  const shards = Array.from({ length: total }, () => ({ load: 0, files: [] }))
  for (const file of ordered) {
    let best = null
    for (const shard of shards) {
      const seconds = simulatedSeconds([...shard.files, file], weightOf)
      if (!best || seconds < best.seconds || (seconds === best.seconds && shard.load < best.shard.load)) {
        best = { shard, seconds }
      }
    }
    best.shard.files.push(file)
    best.shard.load += weightOf(file)
  }
  return shards.map(shard => shard.files.sort(compareText))
}

export function requireSafe(value, what) {
  if (!SAFE_PATH.test(value)) throw new Error(`refusing to pass ${what} ${JSON.stringify(value)} through the shell`)
  return value
}

// Swap the compact reporter for itself on stdout plus the given extra
// reporters; with several reporters each needs its own destination.
export function withReporters(command, extra) {
  if (command.split(COMPACT_REPORTER).length !== 2) {
    throw new Error(`${SUITE_SCRIPT} must use ${COMPACT_REPORTER} exactly once`)
  }
  if (/--test-reporter-destination|--test-shard/.test(command)) {
    throw new Error(`${SUITE_SCRIPT} already chooses reporter destinations or shards; update test-lib-shard.mjs`)
  }
  const reporters = [COMPACT_REPORTER, '--test-reporter-destination=stdout']
  for (const [reporter, destination] of extra) {
    reporters.push(`--test-reporter=${reporter}`, `--test-reporter-destination=${requireSafe(destination, 'report path')}`)
  }
  return command.replace(COMPACT_REPORTER, reporters.join(' '))
}

// Replace the suite's listing with `files` (shell-safe paths).
export function withFiles(command, files) {
  if (files.length === 0) throw new Error('a run needs at least one test file')
  listingCommands(command)
  const rest = command.replace(LISTING, '').trimEnd()
  return `${rest} ${files.map(file => requireSafe(file, 'test file')).join(' ')}`
}

// The suite command for one shard: thresholds dropped, the shard's files in
// place of the listing, and an lcov report (and optionally per-file wall
// times) beside the compact reporter.
export function shardCommand(script, { files, lcov, durations }) {
  const thresholds = [...script.matchAll(THRESHOLD)]
  if (thresholds.length !== 3) throw new Error(`${SUITE_SCRIPT} must set exactly three coverage thresholds`)
  const extra = [['lcov', lcov]]
  if (durations) extra.push(['./scripts/test-duration-reporter.mjs', durations])
  return withFiles(withReporters(script.replace(THRESHOLD, ''), extra), files)
}

// Keep only the scripts node's coverage report could count: it always skips
// anything but file: URLs and, without --test-coverage-include (which this
// suite does not use), anything under node_modules. Dropping them keeps the
// shard artifact a few megabytes instead of gigabytes.
export function filterRawCoverage(raw) {
  const keep = script => typeof script?.url === 'string'
    && script.url.startsWith('file:') && !script.url.includes('/node_modules/')
  const result = (raw?.result ?? []).filter(keep)
  const filtered = { ...raw, result }
  const sourceMaps = raw?.['source-map-cache']
  if (sourceMaps) {
    const urls = new Set(result.map(script => script.url))
    filtered['source-map-cache'] = Object.fromEntries(Object.entries(sourceMaps).filter(([url]) => urls.has(url)))
  }
  return filtered
}

// A name node still accepts that cannot collide across shards or with a
// live process: the shard number leads a pid padded past Linux's pid_max.
export function shardRawCoverageName(shard, name) {
  const match = RAW_COVERAGE_FILE.exec(name)
  if (!match) return null
  return `coverage-${shard}${match[1].padStart(7, '0')}-${match[2]}-${match[3]}.json`
}

export function sha256(data) {
  return createHash('sha256').update(data).digest('hex')
}

// Copies node's raw coverage into `to` and returns its inventory, every kept
// file by name and sha256, plus the script URLs the files measured.
export function collectRawCoverage(from, to, shard) {
  mkdirSync(to, { recursive: true })
  const inventory = []
  const urls = new Set()
  for (const name of readdirSync(from).sort(compareText)) {
    const target = shardRawCoverageName(shard, name)
    if (!target) continue
    const raw = filterRawCoverage(JSON.parse(readFileSync(path.join(from, name), 'utf8')))
    const text = JSON.stringify(raw)
    writeFileSync(path.join(to, target), text)
    inventory.push({ name: target, sha256: sha256(text) })
    for (const script of raw.result) urls.add(script.url)
  }
  return { inventory, urls }
}

// node --test runs each test file in a process of its own, and that process
// measures the test file itself. A test file no kept record measured lost its
// process's coverage, so the combined figures would leave that worker out.
export function testsWithoutRawCoverage(files, urls, frontendDir = FRONTEND_DIR) {
  const measured = new Set([...urls].map(url => fileURLToPath(url)))
  return files.filter(file => !measured.has(path.join(frontendDir, file)))
}

// node --test waits for every test file's process to exit, and neither
// --test-timeout nor anything else of node's ends one whose tests have all
// finished but that leaves a handle open (a timer, a server): the run would
// then hold the CI job until its own limit, unnamed, because the compact
// reporter prints only at the end. The heaviest file takes under a minute on
// a hosted runner, so a file process alive this long is stuck: the shard
// names it, says what its threads are doing, and kills it, which fails that
// file and with it the shard.
export const FILE_LIMIT_SECONDS = 300

// Every process as pid -> { ppid, argv }, from Linux's /proc. Elsewhere it
// is empty, and the watchdog never fires.
export function processTable(proc = '/proc') {
  const table = new Map()
  let entries = []
  try { entries = readdirSync(proc) } catch { return table }
  for (const name of entries) {
    if (!/^\d+$/.test(name)) continue
    try {
      const stat = readFileSync(path.join(proc, name, 'stat'), 'utf8')
      const ppid = Number(stat.slice(stat.lastIndexOf(')') + 2).split(' ')[1])
      const argv = readFileSync(path.join(proc, name, 'cmdline'), 'utf8').split('\0').filter(Boolean)
      table.set(Number(name), { ppid, argv })
    } catch { /* it exited meanwhile */ }
  }
  return table
}

// The test file processes under `root`: node --test starts each file as
// `node <its flags> <file>`, without the --test flag its runner has.
export function testFileProcesses(table, root) {
  const found = []
  const below = new Set([root])
  let grew = true
  while (grew) {
    grew = false
    for (const [pid, { ppid }] of table) {
      if (below.has(ppid) && !below.has(pid)) { below.add(pid); grew = true }
    }
  }
  for (const pid of below) {
    const argv = table.get(pid)?.argv ?? []
    const file = argv.at(-1)
    if (pid !== root && file?.endsWith('.test.js') && !argv.includes('--test')) found.push({ pid, file })
  }
  return found.sort((a, b) => a.pid - b.pid)
}

// Each thread's name, state and kernel wait, e.g. "MainThread S ep_poll":
// a main thread idle in ep_poll has a handle keeping it alive, while one
// blocked elsewhere is stuck in native code.
function threadStates(pid) {
  const counts = new Map()
  try {
    for (const tid of readdirSync(`/proc/${pid}/task`)) {
      const read = file => { try { return readFileSync(`/proc/${pid}/task/${tid}/${file}`, 'utf8').trim() } catch { return '?' } }
      const stat = read('stat')
      const state = `${read('comm')} ${stat.slice(stat.lastIndexOf(')') + 2).split(' ')[0]} ${read('wchan')}`
      counts.set(state, (counts.get(state) ?? 0) + 1)
    }
  } catch { return 'unknown' }
  return [...counts].map(([state, count]) => (count > 1 ? `${count}x ${state}` : state)).join(', ')
}

// Runs `command` like spawnSync with inherited stdio, killing any test file
// process alive longer than FILE_LIMIT_SECONDS by `clock`. Resolves to
// { status, signal, stopped }, `stopped` naming each file it killed.
export function runWithFileLimit(command, { cwd, env, label, pollMs = 5000, clock = Date.now }) {
  return new Promise((resolve, reject) => {
    const child = spawn('sh', ['-c', command], { cwd, env, stdio: 'inherit' })
    const firstSeen = new Map()
    const stopped = []
    const timer = setInterval(() => {
      const now = clock()
      const alive = testFileProcesses(processTable(), child.pid)
      for (const pid of firstSeen.keys()) if (!alive.some(entry => entry.pid === pid)) firstSeen.delete(pid)
      for (const { pid, file } of alive) {
        if (!firstSeen.has(pid)) firstSeen.set(pid, now)
        const seconds = Math.round((now - firstSeen.get(pid)) / 1000)
        if (seconds < FILE_LIMIT_SECONDS) continue
        console.error(`${label}: ${file} has not ended after ${seconds} s; stopping it. Its threads: ${threadStates(pid)}`)
        try { process.kill(pid, 'SIGKILL') } catch { /* it ended meanwhile */ }
        firstSeen.set(pid, Infinity) // named once, however long it takes to die
        stopped.push({ file, seconds })
      }
    }, pollMs)
    child.on('error', error => { clearInterval(timer); reject(error) })
    child.on('exit', (status, signal) => { clearInterval(timer); resolve({ status, signal, stopped }) })
  })
}

export function readWeights(weightsPath = WEIGHTS_PATH) {
  return JSON.parse(readFileSync(weightsPath, 'utf8'))
}

export function shardPaths(out, index) {
  return {
    manifest: path.join(out, `lib-${index}.json`),
    lcov: path.join(out, `lib-${index}.lcov`),
    v8: path.join(out, `lib-${index}-v8`),
  }
}

function parseArgs(argv) {
  const options = { out: 'coverage-shards', list: false, writeWeights: false }
  for (const arg of argv) {
    if (arg.startsWith('--shard=')) options.shard = parseShard(arg.slice('--shard='.length))
    else if (arg.startsWith('--out=')) options.out = arg.slice('--out='.length)
    else if (arg === '--list') options.list = true
    else if (arg === '--write-weights') options.writeWeights = true
    else throw new Error(`unknown argument ${JSON.stringify(arg)}`)
  }
  if (!options.shard) {
    throw new Error('usage: test-lib-shard.mjs --shard=<index>/<total> [--out=<dir>] [--list] [--write-weights]')
  }
  if (options.writeWeights && options.shard.total !== 1) throw new Error('--write-weights needs --shard=1/1')
  return options
}

async function main(argv) {
  const options = parseArgs(argv)
  const { index, total } = options.shard
  const script = readSuiteScript()
  const files = assignShards(listSuiteFiles(script), readWeights(), total)[index - 1]
  if (options.list) {
    process.stdout.write(`${files.join('\n')}\n`)
    return 0
  }
  const out = path.relative(FRONTEND_DIR, path.resolve(FRONTEND_DIR, options.out)) || '.'
  const paths = shardPaths(out, index)
  mkdirSync(path.resolve(FRONTEND_DIR, out), { recursive: true })
  rmSync(path.resolve(FRONTEND_DIR, paths.manifest), { force: true })
  rmSync(path.resolve(FRONTEND_DIR, paths.v8), { recursive: true, force: true })
  const scratch = mkdtempSync(path.join(os.tmpdir(), 'mobius-test-lib-shard-'))
  try {
    const durations = options.writeWeights ? path.join(scratch, 'durations.json') : undefined
    const command = shardCommand(script, { files, lcov: paths.lcov, durations })
    console.log(`test:lib shard ${index}/${total}: ${files.length} files`)
    // With NODE_V8_COVERAGE set, node's coverage run keeps a copy of the raw
    // coverage it collected there instead of deleting it.
    const rawDir = path.join(scratch, 'v8')
    const label = `test:lib shard ${index}/${total}`
    const result = await runWithFileLimit(command, {
      cwd: FRONTEND_DIR, env: { ...process.env, NODE_V8_COVERAGE: rawDir }, label,
    })
    if (result.stopped.length) {
      console.error(`${label} failed: stopped ${result.stopped.map(entry => entry.file).join(', ')}, which never ended`)
      return 1
    }
    if (result.signal) {
      console.error(`test:lib shard ${index}/${total} was killed by ${result.signal}`)
      return 1
    }
    const { inventory, urls } = collectRawCoverage(rawDir, path.resolve(FRONTEND_DIR, paths.v8), index)
    writeFileSync(
      path.resolve(FRONTEND_DIR, paths.manifest),
      `${JSON.stringify({ suite: SUITE_SCRIPT, shard: index, total, files, raw: inventory }, null, 2)}\n`,
    )
    const unmeasured = testsWithoutRawCoverage(files, urls)
    if (result.status === 0 && unmeasured.length) {
      console.error(`test:lib shard ${index}/${total}: ${unmeasured.length} test files left no raw coverage: ${unmeasured.slice(0, 10).join(', ')}`)
      return 1
    }
    if (durations && result.status === 0) {
      const seconds = JSON.parse(readFileSync(durations, 'utf8'))
      const table = Object.fromEntries(
        Object.entries(seconds).sort(([a], [b]) => compareText(a, b)).map(([file, value]) => [file, Math.round(value * 10) / 10]),
      )
      writeFileSync(WEIGHTS_PATH, `${JSON.stringify(table, null, 2)}\n`)
      console.log(`wrote ${Object.keys(table).length} file durations to ${path.relative(FRONTEND_DIR, WEIGHTS_PATH)}`)
    }
    return result.status ?? 1
  } finally {
    rmSync(scratch, { recursive: true, force: true })
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main(process.argv.slice(2)).then(status => { process.exitCode = status }, error => {
    console.error(`test-lib-shard: ${error.message}`)
    process.exitCode = 1
  })
}
