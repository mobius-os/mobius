import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import assert from 'node:assert/strict'

// CSS invariants the manual scroll model depends on (CLAUDE.md "Chat UX —
// non-negotiable constraints"). These live in ChatView.css but were asserted
// nowhere, so a cascade edit could silently remove them and re-introduce the
// exact bugs the comments warn about. Source-scan lock-ins, scoped to the
// `.chat__scroll` / `.chat__list` / `.spacer-dynamic` rules.

const dir = dirname(fileURLToPath(import.meta.url))
const css = readFileSync(join(dir, '..', 'ChatView.css'), 'utf8')

function ruleBody(selector) {
  const start = css.indexOf(`\n${selector} {`)
  assert.notEqual(start, -1, `selector ${selector} not found in ChatView.css`)
  const open = css.indexOf('{', start)
  const close = css.indexOf('}', open)
  // Strip block comments so a comment MENTIONING a property (e.g. the
  // "/* no transition */" note on the empty .spacer-dynamic rule) is not read
  // as the property itself.
  return css.slice(open + 1, close).replace(/\/\*[\s\S]*?\*\//g, '')
}

test('.chat__scroll disables browser scroll anchoring', () => {
  // Chrome's overflow-anchor fights the manual spacer + JS scrollTop model;
  // it MUST stay off or the pin/anchor machinery double-corrects.
  assert.match(ruleBody('.chat__scroll'), /overflow-anchor:\s*none/)
})

test('.chat__scroll contains its overscroll and is a positioning context', () => {
  const body = ruleBody('.chat__scroll')
  assert.match(body, /overscroll-behavior-y:\s*contain/)
  assert.match(body, /position:\s*relative/)
})

test('nested chat readers allow browser-native vertical handoff to their transcript', () => {
  for (const selector of [
    '.chat__tool-detail', '.chat__marker-body', '.chat__document-card-reader',
  ]) {
    assert.match(ruleBody(selector), /overscroll-behavior-y:\s*auto/)
  }
  const questionCss = readFileSync(join(dir, '..', 'QuestionCard.css'), 'utf8')
  assert.match(questionCss, /\.qcard__input\s*\{[^}]*overscroll-behavior-y:\s*auto/)
})

test('project copy files hand off inside their dialog, not to the background', () => {
  const copyCss = readFileSync(join(dir, '..', '..', 'Projects', 'ProjectCopy.css'), 'utf8')
  assert.match(copyCss, /\.project-copy__files\s*\{[^}]*overscroll-behavior:\s*contain auto/)
  assert.match(copyCss, /\.project-copy-dialog\s*\{[^}]*overscroll-behavior:\s*contain;/)
})

test('the composer and transcript use the same chat bottom inset', () => {
  const chat = ruleBody('.chat')
  const foot = ruleBody('.chat__foot')
  const list = ruleBody('.chat__list')

  // One value: zero while the shell is fitted above a keyboard, otherwise the
  // platform's share (default all) of the device bottom safe area.
  assert.match(chat, /--chat-foot-safe-bottom:\s*var\(\s*--shell-bottom-inset,\s*calc\(env\(safe-area-inset-bottom,\s*0px\)\s*\*\s*var\(--chat-foot-inset-reserve,\s*1\)\)\s*\)/)
  assert.match(foot, /bottom:\s*var\(--chat-foot-safe-bottom\)/)
  assert.match(list, /var\(--composer-h,\s*80px\)\s*\+\s*var\(--chat-foot-safe-bottom\)\s*\+\s*16px/)
  // Only installed iOS narrows it, to the Android composer position.
  assert.match(css, /@supports \(-webkit-touch-callout: none\)\s*\{\s*@media \(display-mode: standalone\)[^{]*\{\s*\.chat\s*\{\s*--chat-foot-inset-reserve:\s*0\.25;\s*\}/)
  assert.equal(css.match(/--chat-foot-inset-reserve:\s*[\d.]+;/g)?.length, 1)
  assert.doesNotMatch(css, /--chat-foot-extra-bottom/)
  assert.doesNotMatch(foot, /safe-area-inset-bottom[\s\S]*-\s*14px/)
  assert.doesNotMatch(list, /safe-area-inset-bottom[\s\S]*-\s*14px/)
})

// App frames read 0 for env(safe-area-inset-bottom), and outside full
// immersive AppCanvas forwards zero insets (lib/safeAreaInsets.js), so the
// surface hosting a frame owns the device bottom inset. Without it, an app's
// bottom controls sit under the home indicator / navigation bar of an
// edge-to-edge host, while the chat beside it clears them.
const componentsDir = join(dir, '..', '..')
function cssRuleBody(file, selector) {
  const source = '\n' + readFileSync(join(componentsDir, ...file.split('/')), 'utf8')
  const start = source.indexOf(`\n${selector} {`)
  assert.notEqual(start, -1, `selector ${selector} not found in ${file}`)
  const open = source.indexOf('{', start)
  return source.slice(open + 1, source.indexOf('}', open)).replace(/\/\*[\s\S]*?\*\//g, '')
}
// The same keyboard override as the composer: 0 while the shell is fitted
// above a keyboard, so a frame rests directly on it.
const KEYBOARD_AWARE_BOTTOM_PADDING =
  /padding-bottom:\s*var\(\s*--shell-bottom-inset,\s*env\(safe-area-inset-bottom,\s*0px\)\s*\)/
const DEVICE_BOTTOM_PADDING = /padding-bottom:\s*env\(safe-area-inset-bottom,\s*0px\)/

test('the shell keeps app frames above the device bottom bar', () => {
  assert.match(cssRuleBody('Shell/Shell.css', '.shell__app-view'), KEYBOARD_AWARE_BOTTOM_PADDING)
})

test('only full immersive app frames run full-bleed to the bottom edge', () => {
  // Full immersive alone receives the real insets. Bar-collapse still gets
  // zeros, so it must keep the shell's padding.
  const shellCss = readFileSync(join(componentsDir, 'Shell', 'Shell.css'), 'utf8')
  assert.match(cssRuleBody('Shell/Shell.css', '.shell--immersive .shell__app-view'), /padding-bottom:\s*0;/)
  assert.doesNotMatch(shellCss, /\.shell--bar(?:collapsed|hidden)\s+\.shell__app-view/)
})

test('standalone, shared, and project app frames stay above the device bottom bar', () => {
  assert.match(cssRuleBody('StandaloneApp/StandaloneApp.css', '.standalone-app'), DEVICE_BOTTOM_PADDING)
  assert.match(cssRuleBody('Projects/SharedApp.css', '.shared-app'), DEVICE_BOTTOM_PADDING)
  assert.match(
    cssRuleBody(
      'Projects/Projects.css',
      '.project-preview:not(.project-preview--asset),\n.project-finder__live-preview,\n.artifact-viewer__website',
    ),
    KEYBOARD_AWARE_BOTTOM_PADDING,
  )
})

test('the composer backdrop fills the safe area without moving controls into it', () => {
  const backdrop = ruleBody('.chat__foot::before')
  const embeddedBackdrop = ruleBody('.chat-embed .chat__foot::before')

  assert.match(
    backdrop,
    /bottom:\s*calc\(0px\s*-\s*var\(--chat-foot-safe-bottom\)\)/,
  )
  assert.match(embeddedBackdrop, /bottom:\s*0/)
})

test('the durable-wait disclosure and cancel controls receive footer taps', () => {
  const foot = ruleBody('.chat__foot')
  assert.match(foot, /pointer-events:\s*none/)
  // The handoff stack opts in as a whole: its wait controls, helper rows and
  // revealed command all take taps, and the stack scrolls inside itself.
  assert.match(
    css,
    /\.chat__foot \.chat__waits,[\s\S]*?\{\s*pointer-events:\s*auto;\s*\}/,
    'the pointer-transparent footer must opt the wait controls back in',
  )
})

test('.spacer-dynamic has no CSS transition (instant height change)', () => {
  // A transition on the spacer height makes every pin/anchor correction animate
  // and desyncs the scrollTop math from the painted layout.
  const body = ruleBody('.spacer-dynamic')
  assert.doesNotMatch(body, /transition/)
})

test('the handoff stack respects measured keyboard room and owns the only helper scroller', () => {
  const stack = ruleBody('.chat__foot .chat__waits')
  assert.match(stack, /max-height: min\(40dvh, calc\(var\(--composer-room, 100dvh\) \* 0\.4\)\)/)
  assert.match(stack, /overflow-y: auto/)
  assert.doesNotMatch(ruleBody('.chat__helper-list'), /max-height|overflow/)
})

test('the composer is glass: nearly clear while idle, denser while typing, the Brain button a step clearer', () => {
  const pill = css.match(/\n\.chat__pill \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(pill, /background: color-mix\(in srgb, var\(--surface\) 8%, transparent\)/, 'idle field is nearly clear glass')
  assert.match(pill, /\n  backdrop-filter: blur\(6px\) saturate\(140%\);/, 'text behind the idle field is visibly blurred')
  const plus = css.match(/\n\.chat__plus \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(plus, /background: color-mix\(in srgb, var\(--surface\) 6%, transparent\)/, 'the idle Brain button is a step clearer')
  assert.match(plus, /\n  backdrop-filter: blur\(6px\) saturate\(140%\);/)
  const typing = css.match(/\.chat__pill:focus-within,\n\.chat__pill:not\(:has\(\.cm-placeholder\)\),\n\.chat__pill--with-attach \{([^}]*)\}/)
  assert.ok(typing, 'a focused, filled or attaching field gets its own glass')
  assert.match(typing[1], /background: color-mix\(in srgb, var\(--surface\) 45%, transparent\)/)
  assert.match(typing[1], /\n  backdrop-filter: blur\(16px\) saturate\(140%\);/, 'a strong blur keeps the draft readable')
  const typingPlus = css.match(/\.chat__input-row:has\(\.chat__pill:focus-within, \.chat__pill--with-attach\) \.chat__plus:not\(:hover\):not\(\.chat__plus--active\),\n\.chat__input-row:not\(:has\(\.cm-placeholder\)\) \.chat__plus:not\(:hover\):not\(\.chat__plus--active\) \{([^}]*)\}/)
  assert.ok(typingPlus, 'the paired Brain button follows the field')
  assert.match(typingPlus[1], /background: color-mix\(in srgb, var\(--surface\) 35%, transparent\)/, 'never a solid disc')
  assert.match(typingPlus[1], /\n  backdrop-filter: blur\(16px\) saturate\(140%\);/)
})

test('every error card keeps its icon on the title line', () => {
  assert.match(css, /\n\.chat__text--error > \.chat__lifecycle-icon \{ height: 18px; \}/)
  assert.doesNotMatch(css, /\.chat__text--(error|parked) > \.chat__lifecycle-icon \{[^}]*align-self: center/,
    'opening Technical details must never move the icon')
})

test('a plain error icon box matches its 24px head row', () => {
  assert.match(css, /\.chat__text--error:has\(\.chat__error-head \.chat__msg-copy\) > \.chat__lifecycle-icon \{ height: 24px; \}/)
  const copy = css.match(/\n\.chat__msg-copy,\n\.chat__msg-branch \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(copy, /min-height: 24px;/, 'the icon height follows the copy button that sets the head row')
})

test('the fade below the composer starts at the field on desktop too', () => {
  assert.match(css, /transparent calc\(100% - var\(--chat-foot-safe-bottom\) - var\(--chat-foot-fade-room, var\(--chat-foot-pad-block\)\)\)/)
  assert.match(css, /@media \(hover: hover\) and \(pointer: fine\) \{\s*\.chat__foot \{ padding-bottom: 20px; \}\s*\}/,
    'the desktop gutter it follows')
  assert.match(css, /@media \(hover: hover\) and \(pointer: fine\) \{\s*\.chat__foot \{ --chat-foot-fade-room: 20px; \}\s*\}/)
})
