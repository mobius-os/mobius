import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'

const indexCss = readFileSync(new URL('../../../index.css', import.meta.url), 'utf8')
const chatCss = readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8')
const chatInputBar = readFileSync(new URL('../ChatInputBar.jsx', import.meta.url), 'utf8')
const composerPopover = readFileSync(new URL('../ComposerPopover.jsx', import.meta.url), 'utf8')
const composerMicIcon = readFileSync(new URL('../ComposerMicIcon.jsx', import.meta.url), 'utf8')
const chatView = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
const chatLandingGreeting = readFileSync(new URL('../ChatLandingGreeting.jsx', import.meta.url), 'utf8')
const queuedMessages = readFileSync(new URL('../QueuedMessages.jsx', import.meta.url), 'utf8')

function stripComments(css) {
  return css.replace(/\/\*[\s\S]*?\*\//g, '')
}

test('an empty chat keeps the Möbius brand anchor above its prompt', () => {
  assert.match(chatView, /<div className="chat__empty">\s*<ChatLandingGreeting onSuggestion=\{restoreComposerText\} draft=\{input\} \/>/)
  assert.match(chatLandingGreeting, /<MobiusLogo className=\"chat__empty-glyph\"/)
  assert.match(chatLandingGreeting, /className="chat__empty-glyph"[\s\S]*?What's on your mind\?/)
  assert.match(chatCss, /\.chat__empty-glyph\s*\{[\s\S]*?width:\s*76px/)
})

test('theme transition does not animate every descendant or expensive shadows', () => {
  const css = stripComments(indexCss)
  const transitionRules = css
    .match(/:root\.theme-transitioning[\s\S]*?\}/g)
    ?.join('\n') || ''

  assert.doesNotMatch(css, /theme-transitioning\s+\*/,
    'theme toggles must not install a document-wide transition')
  assert.doesNotMatch(transitionRules, /box-shadow/,
    'theme toggles should not animate box-shadow across chat surfaces')
})

test('Icon Drop shadows fallback tiles without outlining transparent artwork', () => {
  const iconRule = chatCss.match(
    /\.composer-plus__icon-drop \.app-icon\s*\{[^}]*\}/,
  )?.[0] || ''
  const fallbackRule = chatCss.match(
    /\.composer-plus__icon-drop \.app-icon:not\(\.is-image\)\s*\{[^}]*\}/,
  )?.[0] || ''

  assert.doesNotMatch(iconRule, /box-shadow/,
    'transparent image icons must not inherit a rectangular cast shadow')
  assert.match(fallbackRule, /box-shadow/,
    'initials fallbacks still need separation from the chat behind them')
})

test('Icon Drop waits until a retained chat is visibly observed', () => {
  assert.match(
    chatView,
    /appArtifactsReady=\{builtAppsReady && !hidden\}/,
    'a hidden retained chat must not present its unread app update',
  )
  assert.match(
    composerPopover,
    /if \(!appArtifactsReady\) \{[\s\S]*?artifactTouchesRef\.current = null[\s\S]*?setIconDropQueue\(\[\]\)/,
    'hiding the chat must reset the cue so the next visible observation replays it',
  )
})

test('the live response cursor stays visible without pulsing for reduced motion', () => {
  const css = stripComments(chatCss)

  assert.match(css,
    /@media\s*\(prefers-reduced-motion:\s*reduce\)[\s\S]*?\.chat__cursor\s*\{[^}]*animation:\s*none[^}]*opacity:\s*0\.65/,
    'reduced-motion users should get a static live marker instead of an indefinite pulse')
})

test('stop action has no visible circular shell', () => {
  const css = stripComments(chatCss)
  const stopRules = css.match(/\.chat__stop\s*\{[^}]*\}/g) || []
  const stopRule = stopRules.find((rule) => /background:\s*transparent/.test(rule)) || ''
  const stopFocusRule = css.match(/\.chat__stop:focus-visible\s*\{[^}]*\}/)?.[0] || ''
  const stopGlyphFocusRule = css.match(
    /\.chat__stop:focus-visible \.chat__action-glyph--stop\s*\{[^}]*\}/,
  )?.[0] || ''

  assert.match(stopRule, /background:\s*transparent/,
    'Stop keeps the touch target but removes the visible circular fill')
  assert.match(stopRule, /border-color:\s*transparent/,
    'Stop should not draw a circular border around the square glyph')
  assert.match(stopFocusRule, /outline:\s*none/,
    'Stop must override the circular action-slot focus outline')
  assert.match(stopGlyphFocusRule, /outline:\s*2px solid var\(--accent\)/,
    'Stop keyboard focus should move to the square glyph')
})

test('primary actions reuse one mounted glyph stack', () => {
  assert.match(chatInputBar, /function PrimaryActionGlyphs\(\{ action \}\)/)
  for (const action of ['steer', 'stop', 'send']) {
    assert.match(chatInputBar, new RegExp(`<PrimaryActionGlyphs action="${action}" />`))
  }
  assert.match(
    chatInputBar,
    /<ArrowRight className="chat__action-glyph chat__action-glyph--send" width=\{24\} height=\{24\} \/>/,
    'Send keeps its 24px drawing attributes; the composer tokens set the drawn size',
  )
  assert.match(
    chatInputBar,
    /<ComposerMicIcon \/>/,
    'the idle composer action uses its optically matched microphone wrapper',
  )
  assert.match(
    composerMicIcon,
    /import \{ Mic \} from '@openai\/apps-sdk-ui\/components\/Icon'/,
    'the microphone remains sourced from the OpenAI Apps SDK',
  )
  assert.match(
    composerMicIcon,
    /const SIZE = 22/,
    'the microphone keeps the artifact-approved 22px scale',
  )
  assert.doesNotMatch(
    composerMicIcon,
    /<filter|feMorphology/,
    'no SVG filter on a glyph inside the frosted composer (Chrome painted its region as a blurred square)',
  )
  assert.match(
    chatCss,
    /\.chat__action-glyph--send path\s*\{[^}]*stroke:\s*currentColor[^}]*stroke-width:\s*0\.24/,
    'Send receives the small optical weight correction owned by its SDK path',
  )
  assert.match(
    chatInputBar,
    /<Stop className="chat__action-glyph chat__action-glyph--stop" width=\{28\} height=\{28\} \/>/,
    'the SDK Stop icon needs a 28px box because its square occupies only part of the viewBox',
  )
})

test('mobile messages preserve native text selection and its action menu', () => {
  const css = stripComments(chatCss)

  assert.doesNotMatch(css, /\.chat__copy-menu|\.chat__copy-overlay/,
    'messages should not render a custom copy menu or modal backdrop')
  assert.doesNotMatch(chatView, /handleMessagePointerDown|cancelMessageHold|copyMessage/,
    'messages must not intercept the long press used for native text selection')
  assert.doesNotMatch(chatView, /onContextMenu=/,
    'messages must not suppress the native selection action menu')
})

test('activity surfaces use their intended width and compact status type', () => {
  const css = stripComments(chatCss)
  const desktopRule = css.match(/@media\s*\(min-width:\s*720px\)\s*\{\s*\.chat__tools\s*\{[^}]*\}/)?.[0] || ''
  const chatRule = css.match(/\.chat\s*\{[^}]*\}/)?.[0] || ''
  const goalRailRule = css.match(/\.chat__progress-rail\s*\{[^}]*\}/)?.[0] || ''
  const waitTextRule = (css.match(/\.chat__wait-text\s*\{[^}]*\}/g) || [])
    .find(rule => /font-size:/.test(rule)) || ''

  assert.match(desktopRule, /width:\s*min\(100%,\s*calc\(720px \* var\(--m-chat-width-scale, 1\)\)\)/,
    'tool activity should grow to the assistant reading measure on web')
  assert.match(chatRule, /--chat-status-font-size:\s*12px/,
    'above-composer status surfaces should share one compact type token')
  assert.match(goalRailRule, /font-size:\s*var\(--chat-status-font-size\)/,
    'the Goal rail should use the shared status type token')
  assert.match(waitTextRule, /font-size:\s*var\(--chat-status-font-size\)/,
    'Waiting descriptions should use the shared status type token')
})

test('message references use a bounded responsive two-column grid', () => {
  const css = stripComments(chatCss)
  const sourcesRule = css.match(/(?:^|\})\s*(\.chat__sources\s*\{[^}]*\})/)?.[1] || ''
  const listRule = css.match(/\.chat__sources-list\s*\{[^}]*\}/)?.[0] || ''
  const itemRule = css.match(/\.chat__source-item\s*\{[^}]*\}/)?.[0] || ''
  const nonWebItemRule = css.match(/\.chat__source-item:not\(\.chat__source-item--web\)\s*\{[^}]*\}/)?.[0] || ''
  const chipRule = css.match(/\.chat__source-chip\s*\{[^}]*\}/)?.[0] || ''

  assert.match(sourcesRule, /width:\s*100%/,
    'the sources section must fill, but not exceed, the assistant row')
  assert.match(sourcesRule, /max-width:\s*100%/,
    'the source section must not exceed the assistant message')
  assert.match(sourcesRule, /box-sizing:\s*border-box/,
    'section padding must be included in its width, even outside the app reset')
  assert.match(listRule, /display:\s*grid/,
    'expanded references should use the established grid')
  assert.match(listRule, /grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\)/,
    'wide reference disclosures should use two equal columns')
  assert.match(listRule, /min-width:\s*0/,
    'the grid must be allowed to shrink long source titles')
  assert.match(listRule, /width:\s*100%/,
    'the two source columns should fill the available reading width')
  assert.match(listRule, /max-width:\s*100%/,
    'the source list must stay within its section')
  assert.match(listRule, /margin:\s*0/,
    'browser list margins must not push source cards out of alignment')
  assert.match(listRule, /padding:\s*0/,
    'browser list indentation must not reduce the source card width')
  assert.match(itemRule, /min-width:\s*0/,
    'a grid child must be allowed to shrink long source titles')
  assert.match(itemRule, /width:\s*100%/,
    'each grid item should fill its column')
  assert.match(nonWebItemRule, /grid-column:\s*1\s*\/\s*-1/,
    'non-web citations should retain a full row instead of joining the source grid')
  assert.match(chipRule, /width:\s*100%/,
    'each source card should fill its grid column')
  assert.match(css,
    /@container\s+chat-sources\s*\(max-width:\s*560px\)\s*\{\s*\.chat__sources-list\s*\{\s*display:\s*flex;\s*flex-wrap:\s*wrap/s,
    'narrow panes should wrap compact reference pills instead of using grid columns')
  assert.match(css.match(/(?:^|\})\s*(\.chat__sources-body\s*\{[^}]*\})/)?.[1] || '', /container:\s*chat-sources\s*\/\s*inline-size/,
    'the pill layout follows the references body width, not the screen')
  assert.match(css,
    /\.chat__source-item--web\s*\{\s*width:\s*auto;\s*max-width:\s*min\(100%,\s*220px\)/,
    'long reference labels should cap their pill width on phones')
})

test('held References: closed ones are unseen, an open list stays shown', () => {
  const css = stripComments(chatCss)
  assert.match(css, /\.chat__sources--held:not\(\.chat__sources--open\)\s*\{\s*visibility:\s*hidden;\s*\}/,
    'only a closed held disclosure is hidden, like the other working-footer controls')
  assert.doesNotMatch(css, /\.chat__sources--held\s*\{[^}]*visibility/,
    'an open held list is never hidden, so it leaves no list-sized gap')
})

test('a glyph larger than its box cannot push the primary action icons off centre', () => {
  const rule = stripComments(chatCss).match(/\.chat__action-glyphs\s*\{[^}]*\}/)?.[0] || ''
  assert.match(rule, /grid-template:\s*100% \/ 100%/,
    'the shared cell must stay the size of its box when desktop density shrinks it')
  assert.match(rule, /place-items:\s*center/)
})

test('transitions into Stop are sequential while Send to Steer stays immediate', () => {
  const css = stripComments(chatCss)
  const glyphStackRule = css.match(/\.chat__action-glyphs\s*\{[^}]*\}/)?.[0] || ''
  const staticDirectionalRule = css.match(
    /\.chat__action-glyphs--send \.chat__action-glyph--send,\s*\.chat__action-glyphs--steer \.chat__action-glyph--steer\s*\{[^}]*\}/,
  )?.[0] || ''
  const outgoingStopRule = css.match(
    /\.chat__action-glyphs--stop :is\(\.chat__action-glyph--send, \.chat__action-glyph--steer\)\s*\{[^}]*\}/,
  )?.[0] || ''
  const visibleStopRule = css.match(
    /\.chat__action-glyphs--stop \.chat__action-glyph--stop\s*\{[^}]*\}/,
  )?.[0] || ''

  assert.match(glyphStackRule, /--stop-handoff:\s*0\.1s/,
    'one timing value should own both halves of the sequential handoff')
  assert.doesNotMatch(staticDirectionalRule, /transition:/,
    'Send to Steer should retain its existing immediate icon swap')
  assert.match(outgoingStopRule, /opacity var\(--stop-handoff\) ease-in/,
    'the directional glyph should leave before Stop appears')
  assert.match(visibleStopRule, /opacity 0\.12s ease-out var\(--stop-handoff\)/,
    'Stop should wait for the directional glyph to finish before appearing')
  assert.match(visibleStopRule, /opacity:\s*1/)
  assert.match(css,
    /@media\s*\(prefers-reduced-motion:\s*reduce\)[\s\S]*?\.chat__action-glyphs--stop \.chat__action-glyph\s*\{\s*transition:\s*none/,
    'reduced-motion users should skip the staged handoff')
})

test('queued row actions are compact and evenly spaced in send · edit · cancel order', () => {
  const css = stripComments(chatCss)
  const trayRule = css.match(/\.queued\s*\{[^}]*\}/)?.[0] || ''
  const rowRule = css.match(/\.queued__line\s*\{[^}]*\}/)?.[0] || ''
  const toggleRule = css.match(/\.queued__toggle\s*\{[^}]*\}/)?.[0] || ''
  const actionRule = css.match(/\.queued__action\s*\{[^}]*\}/)?.[0] || ''
  const focusRule = css.match(/\.queued__action:focus-visible\s*\{[^}]*\}/)?.[0] || ''

  assert.match(trayRule, /width:\s*100%/,
    'the flex-item tray must shrink with the composer instead of forcing its maximum width')
  assert.match(trayRule, /max-width:\s*var\(--chat-footer-width\)/)
  assert.match(rowRule, /gap:\s*0/,
    'even action spacing is owned by the actions, not a row gap')
  assert.match(toggleRule, /margin-right:\s*4px/,
    'text keeps its breathing room independently of the adjacent action row')

  // Bare glyphs in one 32px hit area each, side by side: nothing else spaces
  // the actions or makes the row taller.
  assert.match(actionRule, /width:\s*var\(--foot-row-control\)/)
  assert.match(actionRule, /height:\s*var\(--foot-row-control\)/)
  assert.match(actionRule, /border:\s*0/)
  // With only a mouse the row is slimmer. Touch keeps 32px.
  assert.match(trayRule, /--foot-row-control:\s*32px/)
  assert.match(css, /not \(any-pointer: coarse\)\) \{\s*\.queued \{ --foot-row-h: 28px; --foot-row-control: 28px;/)
  assert.doesNotMatch(css, /\.queued__action \+ \.queued__action/,
    'the shared hit area is the only spacing between actions')

  // The per-button nudge hack and the separate visible well are retired.
  assert.doesNotMatch(css, /--queued-action-visual-shift/,
    'even spacing must not depend on per-button visual shifts')
  assert.doesNotMatch(css, /\.queued__action::before/,
    'the action button is its own visible well now')

  assert.match(focusRule, /outline:\s*2px solid var\(--accent\)/,
    'keyboard focus rings the hit area')
  assert.match(focusRule, /outline-offset:\s*-2px/, 'inside the clipped card')
  const { gated } = splitFinePointerHover(css)
  const hover = gated.match(/\.queued__action:not\(:disabled\):hover[^{]*\{([^}]*)\}/)?.[1] || ''
  assert.match(hover, /color:\s*var\(--text\)/)
  assert.doesNotMatch(hover, /background/, 'the row supplies the hover surface')
  assert.doesNotMatch(gated, /\.queued__(steer|edit|cancel):not\(:disabled\):hover/,
    'the three icons share neutral hover feedback')

  // Icons present and ordered send (steer) · edit · cancel in the DOM.
  assert.match(queuedMessages, /className="queued__action queued__steer"/)
  assert.match(queuedMessages, /className="queued__action queued__edit"/)
  assert.match(queuedMessages, /className="queued__action queued__cancel"/)
  assert.match(
    queuedMessages,
    /queued__steer[\s\S]*?queued__edit[\s\S]*?queued__cancel/,
    'DOM order is send · edit · cancel',
  )
  assert.match(queuedMessages, /<DoubleChevronRight width=\{15\} height=\{15\}/)
  assert.match(queuedMessages, /<Pencil width=\{15\} height=\{15\}/)
  assert.match(queuedMessages, /iconSize=\{15\}/)
})

// Splits CSS into the text inside `@media (hover: hover) and (pointer: fine)`
// blocks and everything else, matching braces so nested rules stay intact.
function splitFinePointerHover(css) {
  const opener = /@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{/g
  let gated = ''
  let ungated = ''
  let cursor = 0
  for (const match of css.matchAll(opener)) {
    if (match.index < cursor) continue
    ungated += css.slice(cursor, match.index)
    let depth = 1
    let i = match.index + match[0].length
    while (depth > 0 && i < css.length) {
      if (css[i] === '{') depth += 1
      else if (css[i] === '}') depth -= 1
      i += 1
    }
    gated += css.slice(match.index + match[0].length, i - 1)
    cursor = i
  }
  ungated += css.slice(cursor)
  return { gated, ungated }
}

test('queued tray hover fills never stick after a touch expand or collapse', () => {
  const { gated, ungated } = splitFinePointerHover(stripComments(chatCss))

  // A touch tap leaves :hover on the tapped header or row until the next tap
  // elsewhere. Every tray hover rule must therefore be fine-pointer only.
  assert.doesNotMatch(ungated, /\.queued[\w-]*(?:[.:][\w-]+|\([^)]*\))*:hover/,
    'queued tray :hover rules must live inside (hover: hover) and (pointer: fine)')

  // The highlight every row above the message box shares follows the same rule.
  assert.doesNotMatch(ungated, /\.chat__(?:wait-line|wait-summary|handoff-summary|progress-step)[\w-]*:hover/)

  // Header and rows share one wash over the card's own fill; a fixed colour
  // disappeared, or read as a hole, on some themes' cards.
  const rowHover = gated.match(/[^{}]*\.queued__row:hover[^{}]*\{[^}]*\}/)?.[0] || ''
  assert.match(rowHover, /\.queued__bar:hover/)
  assert.match(rowHover, /--foot-row-wash:\s*color-mix\(in srgb, var\(--text\) 5%, transparent\)/)

  // Press feedback stays available to touch.
  assert.match(ungated, /\.queued__cancel:not\(:disabled\):active\s*\{[^}]*var\(--danger\)/)
})

test('queued message content participates in native text selection', () => {
  const css = stripComments(chatCss)
  // A message shown whole in its line, and the full text of an opened one, are
  // ordinary text; only a line that opens something is a button.
  for (const rule of ['queued__toggle--static', 'queued__full-text']) {
    const body = css.match(new RegExp(`\\.${rule}\\s*\\{[^}]*\\}`))?.[0] || ''
    assert.match(body, /[^-]user-select:\s*text/, `${rule}: desktop drag selection`)
    assert.match(body, /-webkit-user-select:\s*text/, `${rule}: WebKit's global button selection lock`)
    assert.match(body, /-webkit-touch-callout:\s*default/, `${rule}: the native touch menu`)
  }
  assert.match(queuedMessages, /const Line = canOpen \? 'button' : 'div'/)
})

test('the history strip\'s back control keeps a 26px well with a 44px tap target', () => {
  const button = chatCss.match(/\.chat__history-strip-back \{[\s\S]*?\}/)?.[0] || ''
  assert.match(button, /position: relative;/)
  assert.match(button, /width: 26px;[\s\S]*?height: 26px;/)
  const hitArea = chatCss.match(/\.chat__history-strip-back::after \{[\s\S]*?\}/)?.[0] || ''
  assert.match(hitArea, /position: absolute;/)
  assert.match(hitArea, /inset: -9px;/, '26px + 2 × 9px = 44px')
  assert.match(
    chatCss,
    /\.chat__foot \.chat__history-strip,[\s\S]*?\{ pointer-events: auto; \}/,
    'the foot passes pointer events through, so the strip must opt back in or its × cannot be tapped',
  )
})


test('Customization: Large text and Wide chat scale the existing lengths, never replace them', () => {
  assert.match(chatCss, /\.chat__text \{[^}]*font-size: calc\(15px \* var\(--m-chat-text-scale, 1\)\)/)
  // The composer never drops under the 16px iOS no-zoom size: the scale only grows it.
  assert.match(chatCss, /\.chat__input \{[^}]*font-size: calc\(16px \* var\(--m-chat-text-scale, 1\)\)/)
  assert.match(chatCss, /\.chat__list \{[^}]*max-width: calc\(768px \* var\(--m-chat-width-scale, 1\)\)/)
  assert.match(chatCss, /--chat-footer-width: calc\(832px \* var\(--m-chat-width-scale, 1\)\)/)
  assert.match(chatCss, /\.chat__form \{[^}]*max-width: var\(--chat-footer-width\)/)
})

test('an armed ✓ lights up in the × footprint without a box, under a pointer too', () => {
  const css = stripComments(chatCss)
  const { gated } = splitFinePointerHover(css)
  // Goal and Waiting rows: the × only changes colour under a pointer, and the
  // ✓ it turns into is the same glyph slot in the text colour.
  const armed = css.match(/\n\.chat__row-dismiss--armed \{([^}]*)\}/)?.[1] || ''
  assert.match(armed, /color: var\(--text\);/)
  assert.doesNotMatch(armed, /background/, 'the armed ✓ paints no tinted box')
  assert.doesNotMatch(css, /\.chat__row-dismiss[^{]*\{[^}]*background: (?!transparent)/,
    'no rest, armed or hover state gives the dismiss a fill')
  assert.match(gated, /\.chat__row-dismiss:not\(:disabled\):hover \{\s*color: var\(--text\);\s*\}/)
  // Queued messages: the armed Discard ✓ looks the same, whatever its hover does.
  const queued = css.match(/\.queued__cancel\[data-armed\]:not\(:disabled\) \{([^}]*)\}/)?.[1] || ''
  assert.match(queued, /color: var\(--text\);/)
  assert.match(queued, /background: transparent;/)
  // Stopping…, disabled and keyboard focus keep their own treatment.
  assert.match(css, /\.chat__row-dismiss-text \{\s*padding: 0 4px;\s*\}/)
  assert.match(css, /\.chat__row-dismiss:disabled \{\s*cursor: default;\s*opacity: 0\.6;\s*\}/)
  assert.match(css, /\.chat__row-dismiss:focus-visible \{\s*outline: 2px solid var\(--accent\);\s*outline-offset: -2px;\s*\}/)
})

test('the Goal and Waiting cards and the queued messages share the composer panel', () => {
  const css = stripComments(chatCss)
  for (const selector of ['.chat__progress-rail', '.chat__wait-card', '.queued']) {
    const body = [...css.matchAll(new RegExp(`\\n${selector.replace('.', '\\.')} \\{([^}]*)\\}`, 'g'))].map(m => m[1]).join('')
    assert.match(body, /background: var\(--composer-panel\);/, `${selector}: the Brain menu's opaque panel`)
    assert.match(body, /border: 1px solid color-mix\(in srgb, var\(--text\) 10%, transparent\);/, `${selector}: a faint text edge`)
    assert.doesNotMatch(body, /backdrop-filter/, `${selector}: opaque, so nothing to blur`)
  }
  assert.doesNotMatch(css, /\.chat__progress-rail:has\([^)]*\) \{\s*background/, 'an open Goal keeps the same panel')
  assert.doesNotMatch(css, /\.chat__handoffs \.chat__wait-card \{[^}]*background/, 'grouped waits keep the same panel')
})

test('inside the foot cards, lines and the edited row are drawn from the text, and grey text darkens on a lit row', () => {
  const css = stripComments(chatCss)
  const foot = css.match(/\n\.chat__foot \{([^}]*)\}/)?.[1] || ''
  assert.match(foot, /--foot-card-line: color-mix\(in srgb, var\(--text\) 12%, transparent\);/)
  assert.match(foot, /--foot-row-muted: color-mix\(in srgb, var\(--muted\) 70%, var\(--text\)\);/)
  // Lines and outlines on the cards take the text tint in the foot and keep the
  // theme's hairline where the same parts render outside it (saved Goal cards).
  const line = 'var\\(--foot-card-line, var\\(--border-light\\)\\)'
  for (const [selector, side] of [['.chat__wait-details', 'border-bottom'], ['.chat__goal-plan', 'border-bottom'],
    ['.chat__progress-text', 'border-bottom'], ['.chat__archived-restore', 'border'], ['.chat__wait-cancel', 'border'],
    ['.chat__goal-execution', 'border-top'], ['.chat__goal-helper-question', 'border-left']]) {
    const body = css.match(new RegExp(`\\n${selector.replace('.', '\\.')} \\{([^}]*)\\}`))?.[1] || ''
    assert.match(body, new RegExp(`${side}: 1px solid ${line};`), `${selector}: a text-tint line with a fallback`)
  }
  assert.doesNotMatch(css, /var\(--foot-card-line\)/, 'every use falls back outside the foot')
  const edited = css.match(/\n\.queued__row--in-composer \{([^}]*)\}/)?.[1] || ''
  assert.match(edited, /background-color: color-mix\(in srgb, var\(--text\) 10%, transparent\);/)
  assert.match(edited, /--muted: var\(--foot-row-muted\);/)
  // Opened as well, the edited row keeps its stronger tint over the opened row's.
  assert.match(css, /\n\.queued__row--in-composer:has\(> \.chat__foot-rise\) \{\s*background-color: color-mix\(in srgb, var\(--text\) 10%, transparent\);/)
  // The Waiting card's helper rows darken their grey text when open or hovered.
  assert.match(css, /\n\.chat__helper-list \.chat__subagent\[aria-expanded="true"\] \{\s*--muted: var\(--foot-row-muted\);/)
  assert.match(css, /\.chat__helper-list \.chat__subagent--openable:hover \{ --muted: var\(--foot-row-muted\); \}/)
  assert.match(css, /\n\.queued__row:has\(> \.chat__foot-rise\) \{\s*--muted: var\(--foot-row-muted\);/)
  const { gated } = splitFinePointerHover(css)
  assert.match(gated, /--foot-row-wash: [^;]+;\s*--muted: var\(--foot-row-muted\);/, 'a hovered row darkens its grey text')
  assert.doesNotMatch(css, /\.chat__wait-card:has\(> \.chat__foot-rise\) \{\s*border-color/, 'opening a wait keeps its edge')
  // Small error text on the cards uses the theme's readable danger text colour.
  assert.match(css, /\n\.chat__progress-error \{[^}]*color: var\(--danger-text, var\(--danger\)\);/)
  assert.match(css, /\n\.chat__wait-error \{[^}]*color: var\(--danger-text, var\(--danger\)\);/)
  assert.match(css, /\n\.queued__rejection \{[^}]*color: var\(--danger-text, var\(--danger\)\);/)
})

test('send, stop and mic stay centred on one line, even with Large text, and bottom-align only beside a tall draft', () => {
  const css = stripComments(chatCss)
  const action = css.match(/\n\.chat__action \{([^}]*)\}/)?.[1] || ''
  assert.doesNotMatch(action, /align-self/)
  assert.match(css, /\[data-composer-tall\] \.chat__input-line \{\s*align-items: flex-end;\s*\}/)
})
