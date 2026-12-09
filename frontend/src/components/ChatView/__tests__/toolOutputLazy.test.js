import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'

test('expansion keeps ordinary output bounded and image fallback cancellable', () => {
  const src = readFileSync(new URL('../ToolBlock.jsx', import.meta.url), 'utf8')
  const genericStart = src.indexOf('function GenericToolBlock')
  const start = src.indexOf('useEffect(() => {', genericStart)
  const end = src.indexOf('// Show the larger bounded preview', start)
  const effect = src.slice(start, end)

  assert.match(effect, /if \(!prepareRequested\) \{\s*setLoadingPreview\(false\)\s*return\s*\}/,
    'canceling first-open preparation clears its loading state')
  assert.match(src, /function releaseClosedDetail\(\) \{[\s\S]*setLoadingPreview\(false\)/,
    'closing a visible disclosure releases its transient loading state')
  assert.match(effect, /if \(t\.status === 'running'\) return/,
    'an intermediate sidecar is never read before the matching tool settles')
  assert.match(effect, /\+ \(isImageTool \? '' : '\?preview=1'\)/,
    'ordinary expansion stays server-bounded; only a visual image fallback requests its complete envelope')
  assert.match(effect, /if \(isImageTool && servedImage\) return/,
    'served images use their protected route without fetching duplicated base64')
  assert.doesNotMatch(effect, /previewOutput !== null \|\| loadingPreview/,
    'loading state cannot prevent the request it just started from settling')
  const dependencies = effect.match(/\}, \[([^\]]+)\]\)/)?.[1] || ''
  assert.doesNotMatch(dependencies, /\bloadingPreview\b/,
    'setting loading state cannot clean up and cancel the active request')
  assert.match(effect, /const controller = new AbortController\(\)/,
    'each disclosure owns one cancellable request')
  assert.match(effect, /fetchLazyText\(url, \{ signal: controller\.signal \}\)/,
    'the request receives the disclosure abort signal')
  assert.match(effect, /return \(\) => \{[\s\S]*controller\.abort\(\)[\s\S]*\}/,
    'collapsing or unmounting aborts network work instead of only ignoring it')
})

test('explicit copy fetches full output without retaining it in React state', () => {
  const src = readFileSync(new URL('../ToolBlock.jsx', import.meta.url), 'utf8')
  const copyStart = src.indexOf('async function copyOutput()')
  const copyEnd = src.indexOf('function retryPreview()', copyStart)
  const copyHandler = src.slice(copyStart, copyEnd)
  assert.match(copyHandler, /fetchLazyText\(url, \{ signal: controller\.signal \}\)/)
  assert.match(copyHandler, /output = result\.text/)
  assert.doesNotMatch(src, /setFullOutput|\[fullOutput/,
    'the exact potentially-large value never enters persistent component state')
  assert.doesNotMatch(copyHandler, /\?preview=1/,
    'explicit copy requests the exact endpoint rather than the preview')
  assert.match(copyHandler, /!\(previewOutput !== null && previewComplete\)/,
    'a preview known to be complete is reused instead of downloaded twice')
  assert.match(src, /role="status" aria-live="polite"/,
    'copy success and failure are announced independently of the button label')
})

test('edit previews parse only when their tool disclosure is prepared', () => {
  const src = readFileSync(new URL('../ToolBlock.jsx', import.meta.url), 'utf8')
  assert.match(src, /const hasEditPreview = typeof t\.edit_preview\?\.diff === 'string'/,
    'a cheap durable marker keeps a closed edit row inspectable')
  assert.match(src,
    /const wantsPreparation = prepareRequested \|\| desiredOpen[\s\S]*?wantsPreparation && !failed \? toolEditPreview\(t\.edit_preview\) : null/,
    'opening a historical activity must not parse every still-closed diff')
  assert.match(src,
    /t\.input \|\| t\.output \|\| t\.output_truncated \|\| hasEditPreview/,
    'deferring the parse must not turn the closed edit row into a dead label')
})

test('the live stream forwards reduction metadata into its tool item', () => {
  const src = readFileSync(new URL('../useStreamConnection.js', import.meta.url), 'utf8')
  assert.match(src, /attachToolOutput\(prev, event\.content, event\)/,
    'the reduced excerpt and its lazy-fetch metadata travel together')
})

test('a released full output keeps the excerpt and says it is no longer kept', () => {
  const src = readFileSync(new URL('../ToolBlock.jsx', import.meta.url), 'utf8')
  assert.match(src, /if \(error\?\.status === 404\) \{[\s\S]*?setMissingOutput\(true\)/,
    'a missing sidecar (retention released it) is a terminal state, not a load error')
  assert.match(src, /\} else if \(missingOutput\) \{\s*lazyStatusText = 'Full output no longer kept; showing excerpt\.'/,
    'the owner is told the full text was not kept rather than shown a retry')
  assert.match(src, /const excerptOnly = !!t\.output_truncated && \([\s\S]*?missingOutput/,
    'copy offers the kept excerpt instead of fetching a released output')
})
