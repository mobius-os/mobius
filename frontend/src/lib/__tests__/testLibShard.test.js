// CI splits test:lib over parallel shards (scripts/test-lib-shard.mjs) and a
// combining gate (scripts/merge-lib-coverage.mjs) proves the shards ran every
// file once and applies the coverage thresholds to all of them together.

import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { after, describe, test } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'

import {
  assignShards, collectRawCoverage, coverageThresholds, FILE_LIMIT_SECONDS, filterRawCoverage, listSuiteFiles,
  parseShard, readSuiteScript, readWeights, runWithFileLimit, sha256, shardCommand, shardRawCoverageName,
  simulatedSeconds, testFileProcesses, testsWithoutRawCoverage, weightLookup,
} from '../../../scripts/test-lib-shard.mjs'
import {
  lcovSourcePaths, missingFromReplay, rawCoverageProblems, REPLAY_TEST, replayCommand, verifyManifests,
} from '../../../scripts/merge-lib-coverage.mjs'

const FRONTEND = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..')
const SCRIPT = readSuiteScript()
const scratch = mkdtempSync(path.join(os.tmpdir(), 'test-lib-shard-'))
after(() => rmSync(scratch, { recursive: true, force: true }))

function env(extra = {}) {
  // Keep the fixtures out of this run's own coverage, and let a nested
  // node --test run as a top-level runner rather than as this run's child.
  const { NODE_V8_COVERAGE: _coverage, NODE_TEST_CONTEXT: _context, ...rest } = process.env
  return { ...rest, ...extra }
}

describe('shard assignment', () => {
  test('puts every file in exactly one shard, deterministically', () => {
    const files = ['a', 'b', 'c', 'd', 'e', 'f', 'g']
    const weights = { a: 10, b: 1, c: 4, d: 4, e: 2, f: 3 }
    const shards = assignShards(files, weights, 3)
    assert.deepEqual(assignShards([...files].reverse(), weights, 3), shards)
    assert.deepEqual(shards.flat().sort(), files)
    for (const shard of shards) assert.deepEqual(shard, [...shard].sort())
  })

  test('simulates node starting files in path order, four at a time', () => {
    const weightOf = weightLookup({ a: 1, b: 1, y: 1, z: 10 })
    assert.equal(simulatedSeconds(['z', 'a', 'b'], weightOf, 2), 11)
    assert.equal(simulatedSeconds(['a', 'b', 'y', 'z'], weightOf), 10)
  })

  test('keeps a slow file that sorts last from waiting behind its shard', () => {
    // Balancing totals alone would give `z` four 10s files that all sort
    // before it, so it would start at 10s and end at 50s.
    const files = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i', 'j', 'k', 'l', 'z']
    const weights = Object.fromEntries(files.map(file => [file, file === 'z' ? 40 : 10]))
    const shards = assignShards(files, weights, 2)
    const weightOf = weightLookup(weights)
    assert.equal(Math.max(...shards.map(shard => simulatedSeconds(shard, weightOf))), 40)
  })

  test('weighs a file missing from the table as the median file', () => {
    const weightOf = weightLookup({ x: 1, y: 3, z: 2 })
    assert.equal(weightOf('new'), 2)
    assert.equal(weightOf('y'), 3)
    assert.equal(weightLookup({})('anything'), 1)
  })

  test('the real suite splits into balanced shards that cover the listing', () => {
    const files = listSuiteFiles(SCRIPT, FRONTEND)
    const weights = readWeights()
    for (const total of [1, 4, 5]) {
      const shards = assignShards(files, weights, total)
      assert.deepEqual(verifyManifests(
        shards.map((list, index) => ({ suite: 'test:lib:coverage', shard: index + 1, total, files: list })),
        files,
      ), [])
      const weightOf = weightLookup(weights)
      const seconds = shards.map(list => simulatedSeconds(list, weightOf))
      const ideal = Math.max(files.reduce((sum, file) => sum + weightOf(file), 0) / (total * 4), ...files.map(weightOf))
      assert.ok(Math.max(...seconds) <= ideal * 1.25, `${total} shards: ${seconds} vs ideal ${ideal}`)
    }
  })

  test('parses --shard values', () => {
    assert.deepEqual(parseShard('2/4'), { index: 2, total: 4 })
    for (const bad of ['0/4', '5/4', '1/0', '1', 'a/b', undefined]) assert.throws(() => parseShard(bad))
  })
})

describe('shard command', () => {
  test('is the suite command with the listing replaced and the thresholds dropped', () => {
    const command = shardCommand(SCRIPT, { files: ['src/lib/__tests__/a.test.js'], lcov: 'out/lib-1.lcov' })
    assert.doesNotMatch(command, /\$\(find|--test-coverage-(lines|branches|functions)/)
    assert.match(command, /--experimental-test-coverage/)
    assert.match(command, /--loader=\.\/src\/lib\/__tests__\/vite-env-loader\.mjs/)
    assert.match(command, /--test-reporter=\.\/scripts\/compact-test-reporter\.mjs --test-reporter-destination=stdout --test-reporter=lcov --test-reporter-destination=out\/lib-1\.lcov /)
    assert.match(command, /--test-concurrency=\$\{MOBIUS_TEST_CONCURRENCY:-1\} src\/lib\/__tests__\/a\.test\.js$/)
  })

  test('refuses scripts it cannot splice and paths the shell would reinterpret', () => {
    assert.throws(() => shardCommand(SCRIPT, { files: ['a b.test.js'], lcov: 'x.lcov' }), /refusing/)
    assert.throws(() => shardCommand(SCRIPT, { files: ['a.test.js'], lcov: '$(x)' }), /refusing/)
    assert.throws(() => shardCommand(SCRIPT, { files: [], lcov: 'x.lcov' }), /at least one/)
    assert.throws(() => shardCommand(SCRIPT.replace(/\$\(find[^)]*\)/, ''), { files: ['a.test.js'], lcov: 'x' }), /listing/)
    assert.throws(() => shardCommand(SCRIPT.replace(' --test-coverage-lines=63', ''), { files: ['a.test.js'], lcov: 'x' }), /three/)
  })

  test('reads the thresholds the suite enforces', () => {
    assert.deepEqual(coverageThresholds(SCRIPT), { lines: 63, branches: 60, functions: 58 })
    assert.throws(() => coverageThresholds(SCRIPT.replace(/ --test-coverage-branches=\d+/, '')), /branches/)
  })

  test('the replay keeps the thresholds and runs only the replay file', () => {
    const command = replayCommand(SCRIPT, { lcov: 'out/combined.lcov' })
    assert.match(command, /--test-coverage-lines=63 --test-coverage-branches=60 --test-coverage-functions=58/)
    assert.doesNotMatch(command, /\$\(find|--loader/)
    assert.match(command, /--test-reporter=lcov --test-reporter-destination=out\/combined\.lcov /)
    assert.ok(command.endsWith(` ${REPLAY_TEST}`))
  })
})

describe('raw coverage', () => {
  test('keeps only scripts node could count', () => {
    const raw = {
      result: [
        { url: 'node:fs', functions: [] },
        { url: 'file:///app/node_modules/react/index.js', functions: [] },
        { url: 'file:///app/src/lib/a.js?t=1', functions: [{ functionName: '' }] },
        { url: '', functions: [] },
      ],
      'source-map-cache': { 'file:///app/src/lib/a.js?t=1': {}, 'file:///app/node_modules/x.js': {} },
    }
    assert.deepEqual(filterRawCoverage(raw), {
      result: [raw.result[2]],
      'source-map-cache': { 'file:///app/src/lib/a.js?t=1': {} },
    })
  })

  test('renames files so shards and live processes cannot collide', () => {
    assert.equal(shardRawCoverageName(3, 'coverage-4242-1797257806828-0.json'), 'coverage-30004242-1797257806828-0.json')
    assert.equal(shardRawCoverageName(12, 'coverage-4194304-1797257806828-1.json'), 'coverage-124194304-1797257806828-1.json')
    assert.equal(shardRawCoverageName(1, 'other.json'), null)
  })

  test('a shard names each test file whose own process left no raw coverage', () => {
    const url = file => `${pathToFileURL(path.join('/app', file)).href}?t=1`
    const urls = new Set([url('src/a.test.js'), url('src/a.js')])
    assert.deepEqual(testsWithoutRawCoverage(['src/a.test.js', 'src/b.test.js'], urls, '/app'), ['src/b.test.js'])
  })

  test('node combines replayed shard coverage and applies thresholds to it', () => {
    const dir = path.join(scratch, 'replay')
    mkdirSync(dir, { recursive: true })
    writeFileSync(path.join(dir, 'mod.mjs'), 'export function used() { return 1 }\nexport function other() { return 2 }\n')
    writeFileSync(path.join(dir, 'one.mjs'), "import { used } from './mod.mjs'\nused()\n")
    writeFileSync(path.join(dir, 'two.mjs'), "import { other } from './mod.mjs'\nother()\n")
    // Two "shards", each calling one of mod.mjs's two functions.
    const manifests = []
    for (const [shard, entry] of [[1, 'one.mjs'], [2, 'two.mjs']]) {
      const raw = path.join(dir, `raw-${shard}`)
      const run = spawnSync(process.execPath, [entry], { cwd: dir, env: env({ NODE_V8_COVERAGE: raw }) })
      assert.equal(run.status, 0, String(run.stderr))
      const { inventory, urls } = collectRawCoverage(raw, path.join(dir, 'shards', `lib-${shard}-v8`), shard)
      assert.ok(inventory.length > 0)
      assert.deepEqual(testsWithoutRawCoverage([entry], urls, dir), [])
      assert.ok(readdirSync(path.join(dir, 'shards', `lib-${shard}-v8`)).every(name => name.startsWith(`coverage-${shard}`)))
      manifests.push({ shard, raw: inventory })
    }
    assert.deepEqual(rawCoverageProblems(path.join(dir, 'shards'), manifests), [])
    const replay = (...flags) => spawnSync(process.execPath, [
      '--test', '--experimental-test-coverage', ...flags,
      '--test-reporter=lcov', '--test-reporter-destination=stdout', path.join(FRONTEND, REPLAY_TEST),
    ], { cwd: dir, encoding: 'utf8', env: env({ MOBIUS_REPLAY_COVERAGE_DIR: path.join(dir, 'shards') }) })

    const combined = replay('--test-coverage-functions=100')
    assert.equal(combined.status, 0, combined.stderr)
    const record = combined.stdout.split('SF:mod.mjs\n')[1]?.split('end_of_record')[0]
    assert.ok(record, combined.stdout)
    assert.match(record, /\nFNF:2\nFNH:2\n/)
    const [, hit, found] = /\nLH:(\d+)\nLF:(\d+)\n/.exec(record)
    assert.equal(hit, found)
    assert.deepEqual(missingFromReplay(['SF:mod.mjs\nend_of_record\n'], combined.stdout), [])

    // Losing shard 2's record leaves mod.mjs, which both shards measured, in
    // the combined report with less of it covered; only the recorded
    // inventory tells that input is partial.
    rmSync(path.join(dir, 'shards', 'lib-2-v8'), { recursive: true })
    const partial = replay('--test-coverage-functions=100')
    assert.equal(partial.status, 1)
    assert.match(partial.stdout, /SF:mod\.mjs\n[\s\S]*FNH:1\n/)
    assert.deepEqual(missingFromReplay(['SF:mod.mjs\nend_of_record\n'], partial.stdout), [])
    assert.match(rawCoverageProblems(path.join(dir, 'shards'), manifests).join('\n'), /shard 2 is missing 1 of its 1 raw coverage files/)
  })
})

describe('a test file that never ends', () => {
  test('is told from its runner and from processes outside the run', () => {
    const table = new Map([
      [10, { ppid: 1, argv: ['sh', '-c', 'node --test a.test.js b.test.js'] }],
      [11, { ppid: 10, argv: ['node', '--loader=x.mjs', '--test', 'a.test.js', 'b.test.js'] }],
      [12, { ppid: 11, argv: ['/usr/bin/node', '--test-isolation=process', 'a.test.js'] }],
      [13, { ppid: 11, argv: ['/usr/bin/node', '--test-isolation=process', 'b.test.js'] }],
      [14, { ppid: 13, argv: ['chrome', '--headless'] }],
      [20, { ppid: 1, argv: ['node', 'other.test.js'] }],
    ])
    assert.deepEqual(testFileProcesses(table, 10), [{ pid: 12, file: 'a.test.js' }, { pid: 13, file: 'b.test.js' }])
  })

  const watched = (name, source) => {
    const dir = mkdtempSync(path.join(scratch, 'watched-'))
    writeFileSync(path.join(dir, name), source)
    return {
      marker: path.join(dir, 'stuck'),
      run: options => runWithFileLimit(`node --test --test-reporter=dot ${name}`, { cwd: dir, env: env(), label: 'fixture', pollMs: 20, ...options }),
    }
  }
  const skip = !existsSync('/proc/self/stat') && 'the watchdog reads /proc'

  test('is named and killed, which fails the run', { skip }, async () => {
    const { marker, run } = watched('leaks.test.js', `
      import { writeFileSync } from 'node:fs'
      import { test } from 'node:test'
      test('passes, then keeps a timer', () => {
        setInterval(() => {}, 1000)
        writeFileSync('stuck', '')
      })
    `)
    // Time stands still until the file is stuck, then each check is a limit
    // later, so a slow machine changes nothing.
    let now = 0
    const result = await run({ clock: () => (existsSync(marker) ? (now += FILE_LIMIT_SECONDS * 1000) : now) })
    assert.ok(existsSync(marker), 'the file got as far as its timer')
    assert.deepEqual(result.stopped.map(entry => entry.file), ['leaks.test.js'])
    assert.equal(result.status, 1)
  })

  test('is not what a file that ends is taken for', { skip }, async () => {
    const { run } = watched('ends.test.js', "import { test } from 'node:test'\ntest('passes', () => {})\n")
    assert.deepEqual(await run(), { status: 0, signal: null, stopped: [] })
  })
})

describe('combining gate', () => {
  const manifest = (shard, total, files) => ({ suite: 'test:lib:coverage', shard, total, files })

  test('accepts shards that ran the listing exactly once', () => {
    assert.deepEqual(verifyManifests([manifest(1, 2, ['a', 'c']), manifest(2, 2, ['b'])], ['a', 'b', 'c']), [])
  })

  test('names missing, unexpected and repeated files', () => {
    const problems = verifyManifests([manifest(1, 2, ['a', 'x']), manifest(2, 2, ['a'])], ['a', 'b'])
    assert.deepEqual(problems, [
      '1 listed test files ran in no shard: b',
      '1 files ran that the listing does not name: x',
      '1 files ran in more than one shard: a (1, 2)',
    ])
  })

  test('requires every shard of one split', () => {
    assert.match(verifyManifests([manifest(1, 3, ['a']), manifest(3, 3, ['b'])], ['a', 'b']).join('\n'), /expected shards 1, 2, 3 once each, found 1, 3/)
    assert.match(verifyManifests([manifest(1, 2, ['a']), manifest(2, 3, ['b'])], ['a', 'b']).join('\n'), /disagree/)
    assert.match(verifyManifests([manifest(1, 1, [])], []).join('\n'), /ran no files/)
    assert.deepEqual(verifyManifests([], ['a']), ['no shard manifests found'])
  })

  test('refuses raw coverage lost, added or altered after its shard recorded it', () => {
    const dir = path.join(scratch, 'inventory')
    const record = (shard, name, text) => {
      mkdirSync(path.join(dir, `lib-${shard}-v8`), { recursive: true })
      writeFileSync(path.join(dir, `lib-${shard}-v8`, name), text)
      return { name, sha256: sha256(text) }
    }
    const manifests = [
      { shard: 1, raw: [record(1, 'coverage-1-1-0.json', '{"a":1}'), record(1, 'coverage-1-2-0.json', '{"b":1}')] },
      { shard: 2, raw: [record(2, 'coverage-2-1-0.json', '{"c":1}')] },
    ]
    assert.deepEqual(rawCoverageProblems(dir, manifests), [])

    rmSync(path.join(dir, 'lib-1-v8', 'coverage-1-2-0.json'))
    writeFileSync(path.join(dir, 'lib-2-v8', 'coverage-2-1-0.json'), '{"c":2}')
    writeFileSync(path.join(dir, 'lib-2-v8', 'coverage-2-9-0.json'), '{}')
    mkdirSync(path.join(dir, 'lib-3-v8'))
    assert.deepEqual(rawCoverageProblems(dir, [...manifests, { shard: 4, raw: [] }]), [
      'lib-3-v8 belongs to no shard manifest',
      'shard 1 is missing 1 of its 2 raw coverage files: coverage-1-2-0.json',
      'shard 2 has 1 raw coverage files it did not record: coverage-2-9-0.json',
      'shard 2 has 1 raw coverage files that changed since it recorded them: coverage-2-1-0.json',
      'shard 4 recorded no raw coverage',
    ])
  })

  test('lists the source files a combined report lacks', () => {
    const shard = 'TN:\nSF:src/a.js\nend_of_record\nSF:src/b.js\nend_of_record\n'
    assert.deepEqual([...lcovSourcePaths(shard)], ['src/a.js', 'src/b.js'])
    assert.deepEqual(missingFromReplay([shard], 'SF:src/a.js\nend_of_record\n'), ['src/b.js'])
  })
})
