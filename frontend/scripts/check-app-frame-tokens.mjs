// The app frame ships a copy of the shell's --m- shape, space, size, type,
// focus, state, motion and layer tokens, so every app can read the numbers
// Möbius reads. This keeps the two shipped copies equal.
import { readFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const frontendRoot = join(dirname(fileURLToPath(import.meta.url)), '..')
const read = path => readFile(join(frontendRoot, path), 'utf8')
const tokens = text => new Map(
  [...text.matchAll(/(--m-[a-z0-9-]+):\s*([^;]+);/g)].map(([, name, value]) => [name, value.trim()]),
)
const block = (text, from, to) => {
  const start = text.indexOf(from)
  const end = text.indexOf(to, start)
  return start < 0 || end < 0 ? '' : text.slice(start, text.indexOf(';', end) + 1)
}

const shellCss = await read('src/index.css')
// The durations sit in their own block, next to the motion they time.
const shellBlocks = [
  block(shellCss, '/* Shape */', '--m-backdrop:'),
  block(shellCss, '--m-dur-micro:', '--m-dur-reveal:'),
]
const shell = tokens(shellBlocks.join('\n'))
const frameHtml = await read('public/app-frame.html')
const frameStart = frameHtml.indexOf('@layer mobius-defaults')
const frame = tokens(frameHtml.slice(
  frameStart, frameHtml.indexOf(':where(:root[data-theme="light"])', frameStart),
))

const failures = []
if (shell.size < 50 || !shell.has('--m-dur-micro')) failures.push('a --m- token block in src/index.css was not found')
for (const [name, value] of shell) {
  if (frame.get(name) !== value) failures.push(`${name}: shell ${value}, app frame ${frame.get(name) ?? 'missing'}`)
}
for (const name of frame.keys()) {
  if (!shell.has(name)) failures.push(`${name}: only in the app frame`)
}
// These wait for a design decision, so neither copy may quietly set them.
for (const name of ['--m-radius-sheet', '--m-radius-dialog']) {
  if (shell.has(name) || frame.has(name)) failures.push(`${name}: not decided yet, leave it unset`)
}

if (failures.length) {
  console.error('public/app-frame.html and src/index.css disagree on the --m- tokens:')
  for (const failure of failures) console.error(`  - ${failure}`)
  process.exitCode = 1
} else {
  console.log(`App frame tokens: ${shell.size} equal to the shell's`)
}
