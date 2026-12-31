import { readFileSync, readdirSync, statSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join, relative } from 'node:path'
import { test } from 'node:test'
import assert from 'node:assert/strict'
// The production CSS minifier: Vite depends on it directly and minifies the
// shell's CSS with it.
import { transform } from 'lightningcss'
import { scalePx } from '../../../../scripts/postcss-desktop-density.mjs'

// CSS invariants the manual scroll model depends on (CLAUDE.md "Chat UX —
// non-negotiable constraints"). These live in ChatView.css but were asserted
// nowhere, so a cascade edit could silently remove them and re-introduce the
// exact bugs the comments warn about. Source-scan lock-ins, scoped to the
// `.chat__scroll` / `.chat__list` / `.spacer-dynamic` rules.

const dir = dirname(fileURLToPath(import.meta.url))
const css = readFileSync(join(dir, '..', 'ChatView.css'), 'utf8')
const src = join(dir, '..', '..', '..')

function cssFiles(folder) {
  return readdirSync(folder).flatMap((name) => {
    const path = join(folder, name)
    if (statSync(path).isDirectory()) return cssFiles(path)
    return name.endsWith('.css') ? [path] : []
  })
}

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

  assert.match(
    backdrop,
    /bottom:\s*calc\(0px\s*-\s*var\(--chat-foot-safe-bottom\)\)/,
  )
  // The embedded chat zeroes the gap itself (tested below), so its backdrop
  // ends flush with the sheet through this same rule.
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
  assert.match(stack, /--foot-list-rest: min\(40dvh, calc\(var\(--composer-room, 100dvh\) \* 0\.4\)\)/)
  assert.match(stack, /overflow-y: auto/)
  assert.doesNotMatch(ruleBody('.chat__helper-list'), /max-height|overflow/)
})

test('the field and Brain share one see-through glass and one finish whose rim alone brightens on focus', () => {
  const shared = css.match(/\n\.chat__pill,\n\.chat__plus,\n\.chat__question-nudge,\n\.chat__jump-latest::before \{([^}]*)\}/)?.[1] || ''
  const indexCss = readFileSync(join(dir, '..', '..', '..', 'index.css'), 'utf8')
  assert.ok(shared, 'the field, Brain and the controls floating above them share one rule')
  // The field is the selected drawer row's see-through pigment, and it stays so
  // while typing: the chat still reads through it (owner, 28 Dec).
  assert.match(ruleBody('.chat__pill'), /background-color: var\(--composer-fill\);/)
  assert.match(indexCss, /\.drawer, \.chat__input-row \{\s*--composer-fill: color-mix\(in srgb, var\(--surface-2\) 60%, transparent\);/,
    'the composer field and a selected drawer row share one frosted pigment')
  assert.match(shared, /background-color: var\(--composer-glass\);/)
  assert.match(ruleBody('.chat__foot'), /--composer-glass: color-mix\(in srgb, var\(--surface-2\) 86%, transparent\);/)
  assert.doesNotMatch(css, /\.chat__pill:[^{]*(focus-within|cm-placeholder)[^{]*\{[^}]*(--composer-fill|background)/,
    'typing or a draft never thickens the field')
  assert.doesNotMatch(css, /\.chat__pill\[data-composer-tall\]/, 'an expanded multi-line draft keeps the same material')
  assert.doesNotMatch(css, /\.chat__pill::before/, 'the field border and focus line stay on top')
  // The chat text behind the field stays readable: a hairline blur only softens
  // its edges.
  const blur = Number(shared.match(/backdrop-filter: blur\((\d+(?:\.\d+)?)px\);/)?.[1])
  assert.ok(blur > 0 && blur <= 1, `composer blur ${blur}px hides the text behind the field`)
  // Desktop keeps the blur too: the old ghosting came from the 0.9 root zoom
  // and the glyphs' SVG filters, both gone.
  assert.doesNotMatch(css, /\.chat__(pill|plus)\b[^{}]*\{[^}]*backdrop-filter:\s*none/, 'no width drops the field and Brain blur')
  assert.doesNotMatch(css, /\.chat__action-glyph[^{]*\{[^}]*filter:/, 'the action glyphs carry no filter')
  assert.doesNotMatch(css, /\.chat__foot::after/, 'no second blur layer over the transcript')
  // One finish: the rim is an inset shadow over a transparent border, and the
  // lower edge and exterior shadow are black in both themes. The shadow's 6px
  // blur stays 6px on desktop.
  assert.match(shared, /border-color: transparent;/)
  assert.match(shared, /--rim-strength: 13%;/)
  assert.match(shared, /inset 0 0 0 1px color-mix\(in srgb, var\(--text\) var\(--rim-strength\), transparent\)/)
  assert.match(shared, /inset 0 -1px 2px rgb\(0 0 0 \/ 12%\),\s*0 2px calc\(6 \* 1px\) rgb\(0 0 0 \/ 16%\);/)
  assert.equal(scalePx('0 2px calc(6 * 1px) rgb(0 0 0 / 16%)'), '0 2px calc(6 * 1px) rgb(0 0 0 / 16%)')
  assert.doesNotMatch(indexCss, /--lift-shadow-tone/, 'no separate shadow pigment per theme')
  // Focus brightens the rim of what is in use: the field holding the caret,
  // Brain while its menu is open, both when the caret stays in the field.
  assert.match(css, /\n\.chat__pill:focus-within,\n\.chat__plus--active \{\s*--rim-strength: 21%;\s*\}/)
  assert.doesNotMatch(css, /:focus-visible[^{]*\{\s*--rim-strength/, 'keyboard focus shows the ring, not a brighter rim')
  assert.doesNotMatch(css, /\.chat__pill:focus-within \{[^}]*(border-color|box-shadow):/,
    'focus never adds a ring or recolours the border')
  assert.doesNotMatch(css, /\.chat__plus\.chat__plus--active \{[^}]*background/,
    'an open Brain keeps the composer fill so its gauges stay legible')
  assert.doesNotMatch(css, /\[data-theme="dark"\] \.chat__input-row/,
    'both themes derive the material from theme tokens, with no separate dark value')
  assert.doesNotMatch(css, /\.chat__input-row:has\(\.chat__pill:focus-within/,
    'focusing the editor must not switch the Brain surface')
})

test('the field and Brain are one size, and every composer control keeps a full touch target', () => {
  // Wider than a phone: 36/32/20/30 with a 6px gap, at tablet and desktop
  // widths alike, so the desktop density step must leave them alone.
  const tokens = css.match(/\n:root \{\s*--composer-height: [^}]*\}/)?.[0] || ''
  const wide = { height: 36, slot: 32, icon: 20, brain: 30, gap: 6 }
  for (const [name, px] of Object.entries(wide)) {
    const value = tokens.match(new RegExp(`--composer-${name}: ([^;]+);`))?.[1]
    assert.equal(value, `calc(${px} * 1px)`, `--composer-${name}`)
    assert.equal(scalePx(value, undefined, { custom: true }), value, `desktop density keeps --composer-${name}`)
  }
  assert.match(css, /@media \(max-width: 620px\) \{\s*:root \{\s*--composer-height: 44px;\s*--composer-slot: 36px;\s*--composer-icon: 22px;\s*--composer-brain: 34px;\s*\}\s*\}/)
  assert.match(ruleBody('.chat__pill'), /min-height: var\(--composer-height\);/)
  assert.match(ruleBody('.chat__plus'), /width: var\(--composer-height\);\s*height: var\(--composer-height\);/)
  assert.match(ruleBody('.chat__action'), /width: var\(--composer-slot\);\s*height: var\(--composer-slot\);/)
  // The drawn controls are smaller than a thumb; their invisible targets are not.
  // Desktop keeps them whole: multiples of 1px pass the density step as written.
  const hit = ruleBody('.chat__action::after,\n.chat__plus::after')
  assert.match(hit, /position: absolute;/)
  assert.match(hit, /width: calc\(44 \* 1px\);\s*height: calc\(44 \* 1px\);/)
  assert.match(css, /\n\.chat__plus::after \{ width: calc\(48 \* 1px\); height: calc\(48 \* 1px\); \}/)
  assert.equal(scalePx('calc(44 * 1px)', undefined, { even: true }), 'calc(44 * 1px)')
  assert.match(ruleBody('.chat__action'), /position: relative;/)
  assert.match(ruleBody('.chat__plus'), /position: relative;/)
})

test('on a phone every full-width foot row reaches as far past the column as the field', () => {
  // The foot's own side padding gives way, so every row sits 4px from the
  // screen edges with the field, including rows added later.
  assert.match(css, /@media \(max-width: 620px\) \{\s*\.chat:is\(:not\(\.chat-embed \*\), \.chat-embed--project \*\) \.chat__foot \{\s*--composer-outset: 8px;\s*padding-inline: calc\(12px - var\(--composer-outset\)\);\s*\}\s*\}/)
  assert.doesNotMatch(css, /margin-inline: calc\(-1 \* var\(--composer-outset\)\)/,
    'no single row widens itself past the others')
  assert.doesNotMatch(ruleBody('.chat__photo-offer'), /composer-outset/,
    'the photo offer sits in the widened column, so it needs no correction')
})

test('in dark mode the Brain and mic share one light grey; the send arrow keeps its accent contrast colour', () => {
  assert.match(css, /:root \{\s*--composer-ink: color-mix\(in srgb, var\(--text\) \d+%, var\(--bg\)\);\s*\}/,
    'defined on :root so controls reused outside the composer row resolve it')
  assert.match(ruleBody('.chat__action-disc'), /color: var\(--accent-fg\);/)
  assert.match(ruleBody('.chat__mic'), /color: light-dark\(var\(--muted\), var\(--composer-ink\)\);/)
  assert.match(ruleBody('.chat__brain-usage'), /color: light-dark\(var\(--text\), var\(--composer-ink\)\);/)
})

test('every error card keeps its icon on the title line', () => {
  assert.match(css, /\n\.chat__text--error > \.chat__lifecycle-icon \{ height: 18px; \}/)
  assert.doesNotMatch(css, /\.chat__text--(error|parked) > \.chat__lifecycle-icon \{[^}]*align-self: center/,
    'opening Technical details must never move the icon')
})

test('the error card glyph sits 1px low so it reads level with a lowercase title', () => {
  assert.match(css, /\n\.chat__text--error > \.chat__lifecycle-icon svg \{ translate: 0 1px; \}/)
  assert.doesNotMatch(css, /\.chat__text--error > \.chat__lifecycle-icon svg \{[^}]*(margin|padding|height)/,
    'the nudge is paint-only and never changes the card height')
})

test('an event row keeps its context line beside the title and wraps it under when it does not fit', () => {
  const label = css.match(/\n\.chat__marker-label \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(label, /flex-wrap: wrap;/)
  assert.match(label, /align-items: baseline;/)
  assert.doesNotMatch(label, /flex-direction: column/)
})

test('Goal and Wait cards draw their flag and clock at 14px inside the 28px slot', () => {
  assert.match(css, /\n\.chat__goal-history > \.chat__lifecycle-icon svg,\n\.chat__goal-history-summary > \.chat__lifecycle-icon svg \{\n  width: 14px;\n  height: 14px;\n\}/)
  assert.match(css, /\n\.chat__lifecycle-icon \{[^}]*flex: 0 0 28px;[^}]*width: 28px;/)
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

test('the embedded chat zeroes its bottom gap at the one source the foot, fade and list share', () => {
  assert.match(css, /\n\.chat-embed:not\(\.chat-embed--project\) \.chat \{ --chat-foot-safe-bottom: 0px; \}/)
  // No embedded rule pins a geometry piece by hand: each follows the shared gap,
  // so the fade cannot start inside the field when the device has a bottom inset.
  assert.doesNotMatch(css, /\.chat-embed(:not\(\.chat-embed--project\))? \.chat__foot(::before|::after)?[^{]*\{[^}]*bottom: 0;/)
  // Its fade starts at its own flat gutter, not the desktop composer's.
  const embedFoot = ruleBody('.chat-embed:not(.chat-embed--project) .chat__foot')
  const gutter = embedFoot.match(/padding-bottom:\s*(\d+px);/)?.[1]
  assert.ok(gutter, 'the embedded foot sets its gutter')
  assert.match(embedFoot, new RegExp(`--chat-foot-fade-room:\\s*${gutter};`))
})

// The composer's blur (and every other frosted surface) must survive the
// production build. A hand-written -webkit-backdrop-filter after the standard
// declaration makes the minifier keep only the prefixed form, which current
// Chrome ignores: the surface blurs in development and silently loses its blur
// in production. Vite's default target still includes Safari 16, so the
// minifier adds the prefix itself when only the standard property is written.
test('every blurred surface keeps the standard backdrop-filter after minification', () => {
  const targets = { chrome: 107 << 16, edge: 107 << 16, firefox: 104 << 16, safari: 16 << 16 }
  const lost = cssFiles(src).flatMap((path) => {
    const built = transform({
      filename: path, code: readFileSync(path), minify: true, targets, errorRecovery: true,
    }).code.toString()
    const standard = (built.match(/[;{]backdrop-filter:/g) || []).length
    const prefixed = (built.match(/-webkit-backdrop-filter:/g) || []).length
    return standard === prefixed ? [] : [`${relative(src, path)}: ${standard} standard, ${prefixed} prefixed`]
  })
  assert.deepEqual(lost, [], 'write only backdrop-filter; the build adds the -webkit- form')
})

test('inside the composer, cards, menu tiles and hovered subtitles stay distinct from the new fills', () => {
  // An attached file or image card fills almost exactly like the see-through
  // field, so its edge is drawn from the text colour, as the field's own rim is.
  assert.match(css, /\n\.chat__pill \.chat__attach-card:not\(\.chat__attach-card--error\) \{ border-color: color-mix\(in srgb, var\(--text\) 13%, transparent\); \}/,
    'a failed upload keeps its danger edge')
  assert.match(css, /\n\.chat__attach-card--error \{\s*border-color: color-mix\(in srgb, var\(--danger\) 55%, transparent\);\s*\}/)
  // The Brain menu's Artifacts row uses the menu's own fill, hover and tile.
  const work = readFileSync(join(dir, '..', 'ChatWork.css'), 'utf8')
  const strip = work.match(/\n\.composer-popover__artifact-strip \{[^}]*\}/)?.[0] || ''
  assert.match(strip, /--icon-strip-base: var\(--composer-panel\);/)
  assert.match(strip, /--icon-strip-hover: var\(--composer-popover-hover\);/)
  assert.match(work, /\.icon-strip__icon\.composer-popover__document-tile \{[^}]*background: var\(--composer-popover-tile\);/)
  // A hovered row's grey second line darkens with the darker hover fill.
  assert.match(css, /--composer-popover-sub-hover: color-mix\(in srgb, var\(--muted\) 70%, var\(--text\)\);/)
  assert.match(css, /\n\.composer-popover__row:hover \.composer-popover__row-sub \{ color: var\(--composer-popover-sub-hover\); \}/)
  assert.match(css, /\.composer-popover \.model-option:not\(\.model-option--selected\):hover \.model-option__sub \{ color: var\(--composer-popover-sub-hover\); \}/)
})

test('jump to latest keeps a 44px touch target around its smaller disc', () => {
  // The button is the target at every pointer; its ::before draws the disc.
  const button = ruleBody('.chat__jump-latest')
  assert.match(button, /width: calc\(44 \* 1px\);\s*height: calc\(44 \* 1px\);/,
    'a multiple of 1px, so desktop density keeps the whole 44px')
  assert.match(button, /margin: calc\(\(var\(--composer-disc\) - 44 \* 1px\) \/ 2\) auto;/)
  assert.match(css, /\n\.chat__jump-latest::before \{[^}]*width: var\(--composer-disc\);\s*height: var\(--composer-disc\);/)
  assert.doesNotMatch(css, /\.chat__jump-latest \{[^}]*width: \d+px/, 'no rule shrinks the target')
})

// Above the composer, an open long Goal or an open wait must never cover the
// transcript: the Goal's text scrolls inside itself, and an open wait keeps its
// line (its toggle and ×) pinned while its details scroll (Armin, 17 Dec 2026).
test('the open text of a Goal has a height limit and scrolls inside itself', () => {
  const body = ruleBody('.chat__progress-text')
  assert.match(body, /max-height:\s*min\(/)
  assert.match(body, /overflow-y:\s*auto/)
})

test('an open wait in the foot keeps its line pinned below while the details scroll', () => {
  assert.match(ruleBody('.chat__foot .chat__wait-rows > .chat__wait-card:has(> .chat__foot-rise)'), /overflow:\s*clip/)
  const line = ruleBody(':where(.chat__foot .chat__wait-rows > .chat__wait-card:has(> .chat__foot-rise)) > .chat__wait-line')
  assert.match(line, /position:\s*sticky/)
  assert.match(line, /bottom:\s*0/)
  assert.match(line, /background:\s*inherit/)
})

// In the grouped list the Handoffs summary is the pinned line; a wait line
// pinned beside it would cover its collapse control (Review Bot, PR #2671).
test('only the ungrouped stack pins an open wait line', () => {
  assert.doesNotMatch(css, /\.chat__foot \.chat__wait-card:has\(> \.chat__foot-rise\) > \.chat__wait-line\s*\{/)
  assert.doesNotMatch(css, /\.chat__handoff-group[^{]*\.chat__wait-line\s*\{[^}]*position:\s*sticky/)
})

// `.card:has(> .x) > :not(.y)` can match any element, so in the built app each
// Goal or wait row that opened restyled the whole transcript.
test('no style reaches from a :has() parent to children named only by what they are not', () => {
  const unnamedChild = /:has\((?:[^()]|\([^()]*\))*\)[^,{}]*[\s>+~]:not\([^{]*/g
  const found = cssFiles(src).flatMap((path) => {
    const rules = readFileSync(path, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '').match(unnamedChild) || []
    return rules.map(rule => `${relative(src, path)}: ${rule.trim()}`)
  })
  assert.deepEqual(found, [], 'name the children')
})
