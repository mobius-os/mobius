import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import BrainUsageIcon from '../BrainUsageIcon.jsx'

import {
  contextTokenCounts,
  contextUsedPercent,
  formatRoundedTokenCount,
  modelContextTokenCounts,
  resolvedContextTokenCounts,
} from '../brainUsage.js'
import { chatQueries } from '../../../hooks/queries.js'

const chatViewSource = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
const chatPanelsSource = readFileSync(new URL('../ChatPanels.jsx', import.meta.url), 'utf8')
const brainIconSource = readFileSync(new URL('../BrainUsageIcon.jsx', import.meta.url), 'utf8')

test('context gauge measures the latest model call against its context window', () => {
  assert.equal(contextUsedPercent({
    input_tokens: 193_800,
    context_window: 258_400,
  }), 75)
  assert.equal(contextUsedPercent({ input_tokens: 300, context_window: 200 }), 100)
  assert.equal(contextUsedPercent({ input_tokens: null, context_window: 200 }), null)
  assert.equal(contextUsedPercent({ input_tokens: 100, context_window: 0 }), null)
})

test('context legend keeps token counts to three digits and a unit symbol', () => {
  assert.deepEqual(contextTokenCounts({
    input_tokens: 44_063,
    context_window: 258_400,
  }), { used: 44_063, maximum: 258_400 })
  assert.equal(formatRoundedTokenCount(66_648), '67k')
  assert.equal(formatRoundedTokenCount(258_400), '258k')
  // Step up a unit instead of spilling into four-plus digits with a comma.
  assert.equal(formatRoundedTokenCount(1_000_000), '1M')
  assert.equal(formatRoundedTokenCount(1_400_000), '1.4M')
  assert.equal(formatRoundedTokenCount(1_030_000_000), '1G')
  // A value just under a threshold rounds up into the next unit rather than
  // spilling to four digits (999_999 → "1M", not "1000k").
  assert.equal(formatRoundedTokenCount(999_999), '1M')
  assert.equal(formatRoundedTokenCount(999_999_999), '1G')
  assert.equal(formatRoundedTokenCount(0), '0')
  assert.equal(contextTokenCounts({ input_tokens: null, context_window: 258_400 }), null)
})

test('a new chat starts at zero against the selected model context', () => {
  const registry = {
    codex: [
      { id: 'gpt-5.6-sol', context_window: 258_400 },
      { id: 'gpt-5.3-codex-spark', context_window: 121_600 },
    ],
  }
  assert.deepEqual(
    modelContextTokenCounts(registry, 'codex', 'gpt-5.6-sol'),
    { used: 0, maximum: 258_400 },
  )
  assert.equal(modelContextTokenCounts(registry, 'codex', 'missing'), null)
  // The first turn is running: the server proves no turn has settled yet.
  assert.deepEqual(resolvedContextTokenCounts({
    provider: 'codex',
    provider_session_id: 'first-thread',
    input_tokens: 0,
    context_window: null,
  }, registry, 'codex', 'gpt-5.6-sol'), {
    used: 0,
    maximum: 258_400,
  })
})

test('a running turn shows its latest model call before the turn settles', () => {
  const registry = { claude: [{ id: 'claude-opus-5-5', context_window: 1_000_000 }] }
  const settled = {
    provider: 'claude',
    provider_session_id: 'session-1',
    input_tokens: 100_000,
    context_window: 1_000_000,
  }
  // Claude reports no window mid-turn, so the settled one is kept.
  assert.deepEqual(resolvedContextTokenCounts(
    settled, registry, 'claude', 'claude-opus-5-5',
    { live: { provider: 'claude', input_tokens: 240_000, context_window: null } },
  ), { used: 240_000, maximum: 1_000_000 })
  // A brand-new chat has only the catalog ceiling.
  assert.deepEqual(resolvedContextTokenCounts(
    undefined, registry, 'claude', 'claude-opus-5-5',
    { noSession: true, live: { provider: 'claude', input_tokens: 30_000 } },
  ), { used: 30_000, maximum: 1_000_000 })
  // Codex states its own window with each reading.
  assert.deepEqual(resolvedContextTokenCounts(
    null, {}, 'codex', 'gpt-5.6-sol',
    { live: { provider: 'codex', input_tokens: 50_000, context_window: 258_400 } },
  ), { used: 50_000, maximum: 258_400 })
  // A reading from the chat's previous provider never leaks into the new one.
  assert.deepEqual(resolvedContextTokenCounts(
    settled, registry, 'claude', 'claude-opus-5-5',
    { live: { provider: 'codex', input_tokens: 50_000, context_window: 258_400 } },
  ), { used: 100_000, maximum: 1_000_000 })
})

test('a model with its own compaction size counts up to that, not its full window', () => {
  const model = { id: 'claude-opus-5-5', context_window: 1_000_000, compact_window: 400_000 }
  const maximum = (snapshot, compact_window, options) => resolvedContextTokenCounts(
    snapshot, { claude: [{ ...model, compact_window }] }, 'claude', model.id, options,
  )?.maximum
  const settled = { provider: 'claude', input_tokens: 100_000, context_window: 1_000_000 }
  assert.equal(maximum(undefined, 400_000, { noSession: true }), 400_000)
  assert.equal(maximum(settled, 400_000), 400_000)
  assert.equal(maximum(settled, 400_000, {
    live: { provider: 'claude', input_tokens: 120_000, context_window: null },
  }), 400_000)
  // A raised limit shows at once: the recorded window doesn't follow the limit.
  assert.equal(maximum(settled, 700_000), 700_000)
  // Claude Code may use less than the model list says; never promise more.
  assert.equal(maximum({ ...settled, context_window: 200_000 }, 400_000), 200_000)
  assert.equal(maximum({ ...settled, context_window: 200_000 }, 1_000_000), 200_000)
  // Unknown usage stays unknown.
  assert.equal(maximum({ ...settled, input_tokens: null, context_window: null }, 400_000), undefined)
})

test('a chat before its first session estimates from the registry', () => {
  const registry = {
    mobius: [{ id: 'flow', context_window: 943_718 }],
  }
  // No session yet means the usage query is disabled and data is undefined.
  assert.deepEqual(
    resolvedContextTokenCounts(
      undefined, registry, 'mobius', 'flow', { noSession: true },
    ),
    { used: 0, maximum: 943_718 },
  )
  // Without usage enabled (embedded chats), the gauge stays off.
  assert.equal(
    resolvedContextTokenCounts(undefined, registry, 'mobius', 'flow'),
    null,
  )
  // A missing model row still stays unknown rather than inventing a window.
  assert.equal(
    resolvedContextTokenCounts(
      undefined, registry, 'mobius', 'missing', { noSession: true },
    ),
    null,
  )
})

test('missing usage in an established session remains unknown', () => {
  const registry = {
    codex: [{ id: 'gpt-5.6-sol', context_window: 258_400 }],
  }
  assert.equal(resolvedContextTokenCounts({
    provider: 'codex',
    provider_session_id: 'session-without-usage',
    input_tokens: null,
    context_window: null,
  }, registry, 'codex', 'gpt-5.6-sol'), null)
  assert.equal(
    resolvedContextTokenCounts(null, registry, 'codex', 'gpt-5.6-sol'),
    null,
  )
  assert.equal(resolvedContextTokenCounts({
    provider: 'claude',
    provider_session_id: null,
    input_tokens: null,
    context_window: null,
  }, registry, 'codex', 'gpt-5.6-sol'), null)
})

test('context usage cache identity follows the exact provider session', () => {
  const first = chatQueries.keys.currentUsage('chat-1', 'codex', 'session-1')
  const second = chatQueries.keys.currentUsage('chat-1', 'codex', 'session-2')
  assert.deepEqual(first, [
    'chat-current-usage', 'chat-1', 'codex', 'session-1',
  ])
  assert.notDeepEqual(first, second)
})

test('the brain reads the selected model through the durable chat policy', () => {
  assert.match(chatPanelsSource, /model=\{selectedChatModel\(chatInfo\)\}/)
  assert.doesNotMatch(
    chatPanelsSource + chatViewSource,
    /model=\{chatInfo\?\.effective_agent_settings\?\.model\}/,
  )
})

test('a settled turn publishes its new provider session to the open pane', () => {
  assert.match(
    chatViewSource,
    /const refreshedChatInfo = chatDetailCacheValue\(data\)\.chatInfo/,
  )
  assert.match(
    chatViewSource,
    /updateChatRuntimeCache\([\s\S]*?chatInfo: refreshedChatInfo/,
  )
})

function renderBrain(leftPercent, rightPercent) {
  return renderToStaticMarkup(createElement(BrainUsageIcon, { leftPercent, rightPercent }))
}

function gaugeRects(html) {
  return [...html.matchAll(/<rect x="([^"]+)" y="([^"]+)" width="12" height="([^"]+)" fill="var\(--brain-(provider|context)\)"/g)]
    .map(([, x, y, height, side]) => ({ x: Number(x), y: Number(y), height: Number(height), side }))
}

test('provider and context have the same baseline but independent fill levels', () => {
  const [provider, context] = gaugeRects(renderBrain(50, 5))
  assert.equal(provider.side, 'provider')
  assert.equal(context.side, 'context')
  assert.equal(provider.x, 0)
  assert.equal(context.x, 12)
  assert.ok(Math.abs((provider.y + provider.height) - (context.y + context.height)) < 1e-10)
  assert.ok(Math.abs(provider.height - 10 * context.height) < 1e-10)
  const [full] = gaugeRects(renderBrain(150, null))
  assert.equal(full.height, 2 * provider.height)
  assert.deepEqual(gaugeRects(renderBrain(0, null)), [])
})

test('each brain clips both gauges to its own outline without a blur filter', () => {
  const html = renderToStaticMarkup(createElement('div', null,
    createElement(BrainUsageIcon, { leftPercent: 50 }),
    createElement(BrainUsageIcon, { rightPercent: 50 }),
  ))
  const clips = [...html.matchAll(/<clipPath id="([^"]+)"><use href="#([^"]+)"/g)]
  assert.equal(clips.length, 2)
  assert.notEqual(clips[0][1], clips[1][1])
  for (const [, clip, outline] of clips) {
    assert.ok(html.includes(`<path id="${outline}"`))
    assert.ok(html.includes(`<g clip-path="url(#${clip})">`))
  }
  // Filters inside the frosted composer painted a blurred square on Android.
  assert.doesNotMatch(brainIconSource, /<filter|feMorphology|filter=\{/)
})
