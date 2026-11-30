// Syntax check of JavaScript and TypeScript texts (``file_checks``).
// Usage: node syntax_check.mjs <path to @babel/parser>; stdin: JSON
// {"files": [{"suffix": ".tsx", "text": "..."}]}; stdout: JSON
// [{"ok": true} | {"ok": false, "error": "..."}], one per file.
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { parse } = require(process.argv[2])

function pluginsFor(suffix) {
  if (suffix === '.ts' || suffix === '.mts' || suffix === '.cts') return ['typescript']
  if (suffix === '.tsx') return ['typescript', 'jsx']
  return ['jsx']
}

const input = JSON.parse(readFileSync(0, 'utf8'))
const answers = input.files.map(({ suffix, text }) => {
  try {
    parse(text, {
      sourceType: 'unambiguous', plugins: pluginsFor(suffix), errorRecovery: false,
      allowAwaitOutsideFunction: true, allowReturnOutsideFunction: true, allowImportExportEverywhere: true,
    })
    return { ok: true }
  } catch (error) {
    const at = error.loc ? ` (line ${error.loc.line}, column ${error.loc.column + 1})` : ''
    return { ok: false, error: `${String(error.message || error).split('\n')[0].slice(0, 200)}${at}` }
  }
})
process.stdout.write(JSON.stringify(answers))
