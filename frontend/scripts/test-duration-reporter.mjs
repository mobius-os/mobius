// node:test reporter that writes one JSON object mapping each test file
// (relative to the working directory) to its wall time in seconds, measured
// by the runner around the file's own process: start-up, module loading and
// every test. `scripts/test-lib-shard.mjs --shard=1/1 --write-weights` adds
// it to the run and rewrites the shard weight table from its output.

import path from 'node:path'

export default async function * testFileDurations(source) {
  const seconds = {}
  for await (const event of source) {
    if (event.type !== 'test:complete') continue
    const { file, name, nesting, details } = event.data
    // The runner reports each file as a top-level test named by the path it
    // was given; the file's own tests carry the same file but other names.
    if (nesting !== 0 || !file || path.resolve(name) !== file) continue
    if (typeof details?.duration_ms !== 'number') continue
    seconds[path.relative(process.cwd(), file)] = Math.round(details.duration_ms) / 1000
  }
  const sorted = Object.fromEntries(Object.entries(seconds).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)))
  yield `${JSON.stringify(sorted, null, 2)}\n`
}
