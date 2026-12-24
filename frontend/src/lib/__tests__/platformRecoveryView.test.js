/** Render the real Settings update view against isolated recovery snapshots. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { PlatformUpdatesView } = await vite.ssrLoadModule('/src/components/SettingsView/PlatformUpdates.jsx')
const repairLib = await vite.ssrLoadModule('/src/lib/platformUpdateRepair.js')
const recovery = await vite.ssrLoadModule('/src/lib/errorRecovery.js')
after(() => vite.close())

const target = 'c'.repeat(40)

for (const state of ['finish', 'settling', 'conflict', 'restart']) {
  test(`unresolved recovery owns Settings actions while source is ${state}`, () => {
    const platform = {
      state: state === 'conflict' ? 'conflict' : 'ready',
      contained_upstream_sha: target,
      activation: state === 'restart'
        ? { level: 'server_restart', required_actions: ['server_restart'] }
        : { level: 'image_rebuild', required_actions: ['image_rebuild'] },
      unfinished_update: { stage: state === 'restart' ? 'finish' : state,
        action: state === 'restart' ? 'restart' : 'replace', cancellable: true },
      conflict_chat_id: state === 'conflict' ? 'some-chat' : null,
    }
    const update = {
      platform, cachedPlatform: null,
      rebuild: { state: 'needs_recovery', expected_sha: target, request_nonce: 'e'.repeat(32) },
      version: null, phase: 'idle', busy: false, reconnecting: false,
      error: '', errorCode: '', checkResult: '',
    }
    const html = renderToStaticMarkup(createElement(PlatformUpdatesView, {
      update, onOpenChat: () => {},
    }))
    assert.match(html, /The replacement needs recovery before another update can start/)
    assert.match(html, /The previous replacement still needs recovery in your deployment/)
    assert.match(html, /<button[^>]*>Ask Möbius<\/button>/)
    assert.match(html, /<button[^>]*>Check recovery status<\/button>/)
    assert.match(html, /<button class="settings__btn settings__btn--outline settings__btn--sm">Restart<\/button>/)
    assert.doesNotMatch(html, />(?:Finish update|Finish in chat|Review|Cancel update|Keep this version|Withdraw request|Updating…|Checking…)</)
    assert.doesNotMatch(html, /The update is still running|Confirming the new container/)
    assert.doesNotMatch(html, /Your changes are ready|Restart to finish/)
  })
}

test('the recovery status control is disabled while checking', () => {
  const html = renderToStaticMarkup(createElement(PlatformUpdatesView, {
    update: {
      platform: { state: 'ready', contained_upstream_sha: target },
      rebuild: { state: 'needs_recovery', expected_sha: target },
      phase: 'checking', busy: true, reconnecting: false,
    },
  }))
  assert.match(html, /<button[^>]*disabled=""[^>]*>Checking recovery status…<\/button>/)
  assert.doesNotMatch(html, />(?:Review|Cancel update|Keep this version|Withdraw request|Updating…)</)
})

test('a stalled update offers Resume and Retry beside Cancel', () => {
  const platform = {
    state: 'conflict', contained_upstream_sha: target, conflict_chat_id: 'resolver',
    unfinished_update: { stage: 'resolve', action: 'replace', cancellable: true, stalled: {
      reason: 'resolver_idle', idle_hours: 7, actions: ['resume', 'retry', 'cancel'],
      resolver_chat_id: 'resolver', remaining_paths: ['backend/app/main.py'],
    } },
  }
  const update = {
    platform, cachedPlatform: null, rebuild: null, version: null, phase: 'idle',
    busy: false, reconnecting: false, error: '', errorCode: '', checkResult: '',
  }
  const html = renderToStaticMarkup(createElement(PlatformUpdatesView, { update, onOpenChat: () => {} }))
  assert.match(html, /Update paused for 7 h: resolver idle\./)
  assert.match(html, /<button[^>]*>Resume<\/button>/)
  assert.match(html, /<button[^>]*>Retry<\/button>/)
  assert.match(html, /<button[^>]*>Cancel update<\/button>/)

  const moving = { ...platform, unfinished_update: { ...platform.unfinished_update, stalled: undefined } }
  const quiet = renderToStaticMarkup(createElement(PlatformUpdatesView, {
    update: { ...update, platform: moving }, onOpenChat: () => {},
  }))
  assert.doesNotMatch(quiet, /Update paused|>Resume<|>Retry</)
})

test('Settings warns when the container installs older packages than the source declares', () => {
  const platform = {
    state: 'up_to_date', contained_upstream_sha: target,
    restart_blocker: {
      origin: 'official_newer', blocking: false, fix: { action: 'replace_container', target_sha: target },
      packages: [{ name: 'pillow', declared: '==13.0', installed: '12.3', kind: 'version', origin: 'official_newer' }],
    },
  }
  const update = {
    platform, cachedPlatform: null, rebuild: null, version: null, phase: 'idle',
    busy: false, reconnecting: false, error: '', errorCode: '', checkResult: '',
  }
  const html = renderToStaticMarkup(createElement(PlatformUpdatesView, { update, onOpenChat: () => {} }))
  assert.match(html, /Container packages are behind the platform source/)
  assert.match(html, /pillow \(source declares ==13\.0, container has 12\.3\)/)
  assert.match(html, /A container update \(Finish update\) installs them\./)

  const current = renderToStaticMarkup(createElement(PlatformUpdatesView, {
    update: { ...update, platform: { ...platform, restart_blocker: null } }, onOpenChat: () => {},
  }))
  assert.doesNotMatch(current, /packages are behind/)
})

test('a repair whose chat failed to open shows its note under the row, not among the actions', () => {
  const platform = { state: 'ready', contained_upstream_sha: target,
    unfinished_update: { stage: 'finish', action: 'replace', cancellable: true, target_sha: target } }
  const rebuild = { state: 'needs_recovery', expected_sha: target, request_nonce: 'e'.repeat(32) }
  const update = {
    platform, cachedPlatform: null, rebuild, version: null, phase: 'idle', busy: false,
    reconnecting: false, error: '', errorCode: '', checkResult: '',
  }
  const saved = new Map()
  const previous = globalThis.sessionStorage
  globalThis.sessionStorage = {
    getItem: key => saved.get(key) ?? null,
    setItem: (key, value) => saved.set(key, String(value)),
    removeItem: key => saved.delete(key),
  }
  try {
    const evidence = repairLib.platformUpdateRepairEvidence({ platform, rebuild, error: '', errorCode: '' })
    recovery.writeErrorRecoveryAttempt({
      surfaceKey: 'platform-update', fingerprint: repairLib.platformUpdateRepairFingerprint(evidence), phase: 'agent-failed',
    })
    const html = renderToStaticMarkup(createElement(PlatformUpdatesView, { update, onOpenChat: () => {} }))
    const actions = html.match(/platform-updates__actions">([\s\S]*?)<\/span><\/div>/)?.[1] || ''
    const notes = html.match(/platform-updates__notes">([\s\S]*?)<\/div>/)?.[1] || ''
    assert.match(actions, />Ask Möbius<\/button>/)
    assert.doesNotMatch(actions, /Couldn’t open the chat/)
    assert.match(notes, /Couldn’t open the chat\. Try again; the same request will be reused\./)
  } finally {
    globalThis.sessionStorage = previous
  }
})

test('the Updates view reads no saved repair attempt while nothing needs repair', () => {
  // A read under another failure's fingerprint discards the saved attempt, so
  // the view must not read one before its status says a repair is needed.
  const update = {
    platform: { state: 'available', available: true, contained_upstream_sha: target },
    cachedPlatform: null, rebuild: null, version: null, phase: 'idle', busy: false,
    reconnecting: false, error: '', errorCode: '', checkResult: '',
  }
  const removed = []
  const previous = globalThis.sessionStorage
  globalThis.sessionStorage = {
    getItem: () => JSON.stringify({ fingerprint: 'other', phase: 'agent-failed', at: Date.now() }),
    setItem: () => {},
    removeItem: key => removed.push(key),
  }
  try {
    renderToStaticMarkup(createElement(PlatformUpdatesView, { update, onOpenChat: () => {} }))
    assert.deepEqual(removed, [])
  } finally {
    globalThis.sessionStorage = previous
  }
})

test('a restart refused for a work branch shows the refusal beside Ask Möbius', () => {
  const refusal = 'Restart stopped: Möbius\'s own source is on a work branch instead of main, so the prepared update can\'t be installed at this restart. Ask an agent in chat to switch it back to main (your work on that branch is kept), then restart again.'
  const update = {
    platform: { state: 'ready', contained_upstream_sha: target,
      unfinished_update: { stage: 'finish', action: 'restart', cancellable: true, target_sha: target } },
    cachedPlatform: null, rebuild: null, version: null, phase: 'idle', busy: false,
    reconnecting: false, error: refusal, errorCode: 'platform_source_off_main', checkResult: '',
  }
  const html = renderToStaticMarkup(createElement(PlatformUpdatesView, { update, onOpenChat: () => {} }))
  const actions = html.match(/platform-updates__actions">([\s\S]*?)<\/span><\/div>/)?.[1] || ''
  const notes = html.match(/platform-updates__notes">([\s\S]*?)<\/div>/)?.[1] || ''
  assert.match(actions, />Ask Möbius<\/button>/)
  assert.match(notes, /switch it back to main \(your work on that branch is kept\), then restart again\./)
  assert.doesNotMatch(html, /The update needs attention before you try again/)
})

test('an update refused for a Git lock keeps its own action and says why', () => {
  const refusal = 'Git has Möbius\'s own source locked, so this update can\'t install yet. Nothing was changed. Try again in a minute.'
  const prepared = { stage: 'finish', cancellable: true, target_sha: target }
  for (const [label, platform] of [
    ['Review', { available: true }],
    ['Finish update', { unfinished_update: { ...prepared, action: 'replace' } }],
    ['Restart to finish', { unfinished_update: { ...prepared, action: 'restart' } }],
  ]) {
    const update = {
      platform: { state: 'ready', contained_upstream_sha: target, ...platform },
      cachedPlatform: null, rebuild: null, version: null, phase: 'idle', busy: false,
      reconnecting: false, error: refusal, errorCode: 'platform_source_locked', checkResult: '',
    }
    const html = renderToStaticMarkup(createElement(PlatformUpdatesView, { update, onOpenChat: () => {} }))
    assert.match(html, new RegExp(`<button class="settings__btn settings__btn--sm[^"]*"[^>]*>${label}</button>`))
    assert.match(html, /Nothing was changed\. Try again in a minute\./)
    assert.doesNotMatch(html, /Ask Möbius/)
  }
})

test('the update row always names the code and container versions, matching or not', () => {
  const view = version => renderToStaticMarkup(createElement(PlatformUpdatesView, {
    update: {
      platform: { state: 'available', available: true, contained_upstream_sha: target,
        contained_upstream_committed_at: '2026-12-22T10:00:00Z', current_build_committed_at: '2026-12-22T10:00:00Z' },
      cachedPlatform: null, rebuild: null, version, phase: 'idle', busy: false, reconnecting: false,
      error: '', errorCode: '', checkResult: '',
    },
  }))
  const same = view({ sha: target })
  assert.match(same, /Code <span class="platform-updates__version">[^<]* · ccccccc<\/span>/)
  assert.match(same, /Container <span class="platform-updates__version">[^<]* · ccccccc<\/span>/)
  assert.match(same, /<button[^>]*aria-label="Review update"[^>]*>Review<\/button>/)
  const differ = view({ sha: 'd'.repeat(40) })
  assert.match(differ, /Code <span class="platform-updates__version">[^<]* · ccccccc<\/span>/)
  assert.match(differ, /Container <span class="platform-updates__version">[^<]* · ddddddd<\/span>/)
})
