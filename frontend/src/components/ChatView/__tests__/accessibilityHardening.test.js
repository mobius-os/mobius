import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const read = relative => readFileSync(new URL(relative, import.meta.url), 'utf8')

test('InstallSheet uses the shared modal focus contract', () => {
  const source = read('../../Drawer/InstallSheet.jsx')
  const hook = read('../../../hooks/useDialogFocus.js')
  assert.match(source, /useDialogFocus\(\{/)
  assert.match(source, /ref=\{cardRef\}/)
  assert.match(hook, /event\.key === 'Escape'/)
  assert.match(hook, /event\.key !== 'Tab'/)
  assert.match(hook, /element\.inert = true/)
  assert.match(hook, /previouslyFocused\?\.focus/)
  assert.match(hook, /bodyScrollLockCount/)
  assert.match(hook, /closeOnEscapeRef\.current/)
  assert.match(hook, /dialogStack\.at\(-1\) !== stackEntry/)
})

test('ShareAppSheet uses the shared modal focus contract', () => {
  const source = read('../../Drawer/ShareAppSheet.jsx')
  assert.match(source, /useDialogFocus\(\{/)
  assert.match(source, /ref=\{cardRef\}/)
  assert.match(source, /initialFocusRef: primaryFocusRef/)
  assert.match(source, /role="dialog"/)
  assert.match(source, /aria-modal="true"/)
  assert.match(source, /aria-labelledby="sas-title"/)
})

test('ShareAppSheet presents hosted use and installable copies as separate lifecycles', () => {
  const source = read('../../Drawer/ShareAppSheet.jsx')
  const client = read('../../../api/client.js')
  assert.match(source, /app\.hosted_publication/)
  assert.match(source, /onPublish\?\.\(app\.id\)/)
  assert.match(source, /onStop\?\.\(app\.id\)/)
  assert.match(source, />Install or remix</)
  assert.match(source, /editable copy/)
  assert.doesNotMatch(source, /public_enabled|onSetPublic/)
  assert.match(client, /\/hosted-publication.*method: 'PUT'/)
  assert.match(client, /\/hosted-publication.*method: 'DELETE'/)
})

test('workspace-wide dialogs share one focus, inerting, and Escape contract', () => {
  const dialogs = [
    read('../../ui/ModelSheet.jsx'),
    read('../AgentContextInspector.jsx'),
    read('../ChatSummaryViewer.jsx'),
  ]

  for (const source of dialogs) {
    assert.match(source, /useDialogFocus\(\{/)
    assert.match(source, /role="dialog"/)
    assert.match(source, /aria-modal="true"/)
  }

  const imageViewer = read('../markdown/ImageLightboxViewer.jsx')
  assert.match(imageViewer, /useDialogFocus\(\{/)
  assert.match(imageViewer, /inertBoundaryRef: paneBoundaryRef/)
  assert.match(imageViewer, /modal: false/)
  assert.match(imageViewer, /aria-modal="false"/)

  const updateReview = read('../../SettingsView/UpdateReviewModal.jsx')
  assert.match(updateReview, /const inFlight = resolving \|\| parking/)
  assert.match(updateReview, /closeOnEscape: !inFlight/)
  assert.match(updateReview, /modal: false, lockScroll: false/)
  assert.match(updateReview, /aria-modal="false"/)
})

test('Chat Changes is a modeless panel whose outside press reaches its destination', () => {
  const changes = read('../ChatDiffViewer.jsx')
  const css = read('../ChatWork.css')
  const focus = read('../../../hooks/useDialogFocus.js')
  const outsideDismiss = read('../../../hooks/useContextMenuOutsideDismiss.js')

  assert.match(changes, /useContextMenuOutsideDismiss\(\{[\s\S]*?menuRef: dialogRef,[\s\S]*?onDismiss: dismissFromOutside/)
  assert.match(changes, /restoreFocusGuardRef\.current = false[\s\S]*?onClose\?\.\(\)/,
    'the destination keeps focus when its press dismisses Changes')
  assert.match(changes, /shouldRestoreFocus = useCallback\([\s\S]*?restoreFocusGuardRef\.current !== false/)
  assert.match(changes, /useDialogFocus\(\{[\s\S]*?modal: false,[\s\S]*?lockScroll: false/)
  assert.doesNotMatch(changes, /aria-modal="true"/)
  assert.match(css, /\.chat-work__overlay\s*\{[\s\S]*?pointer-events:\s*none/)
  assert.match(css, /\.chat-work\s*\{[\s\S]*?pointer-events:\s*auto/)
  assert.match(outsideDismiss, /document\.addEventListener\('pointerdown', dismissFromOutsidePointer, true\)/)
  assert.match(focus, /if \(modal\) return dialogSiblingElements\(container\)/)
  assert.match(focus, /blocked\.elements\.forEach\(holdInert\)/)
  assert.match(focus, /event\.key !== 'Tab' \|\| !modal/)
  assert.doesNotMatch(changes, /elementFromPoint|dispatchEvent|\.click\(\)/,
    'outside activation must remain the browser’s real pointer sequence, not a replayed synthetic click')
})

test('first-use guidance is a labeled modal dialog with a dismiss action', () => {
  const source = read('../../Walkthrough/WalkthroughOverlay.jsx')
  assert.match(source, /role="dialog"/)
  assert.match(source, /aria-modal="true"/)
  assert.match(source, /useDialogFocus\(\{[\s\S]*?onClose: finish/)
  assert.match(source, /aria-labelledby="wt-title"/)
  assert.match(source, /aria-label="Dismiss welcome"/)
})

test('first-use device installation has labeled help and status feedback', () => {
  const source = read('../../Walkthrough/WalkthroughInstall.jsx')
  assert.match(source, /aria-labelledby="wt-install-title"/)
  assert.match(source, /aria-expanded=/)
  assert.match(source, /role="status"/)
})

test('chat image preview actions use labeled buttons', () => {
  const attachments = read('../Attachments.jsx')
  const composer = read('../FileChips.jsx')
  const preview = read('../ImagePreviewButton.jsx')
  const markdown = read('../markdown/InlineContent.jsx')
  assert.match(attachments, /<ImagePreviewButton/)
  assert.match(composer, /aria-label=\{`Preview \$\{chip\.name\}`\}/)
  assert.match(preview, /aria-label=\{`Open \$\{alt \|\| 'image'\} preview`\}/)
  assert.match(markdown, /<button[\s\S]*className="md-image-frame"[\s\S]*aria-label=\{`Open \$\{alt \|\| 'image'\} preview`\}/)
})

test('a restored image with no media token stops spinning and exposes its failure', () => {
  const composer = read('../FileChips.jsx')
  assert.match(composer, /setTokenState\(\{ chatId, param, failed: !param \}\)/)
  assert.match(composer, /className="chat__attach-card-preview-error" role="status"/)
  assert.match(composer, /Preview unavailable/)
  assert.match(composer, /aria-label=\{`Remove \$\{chip\.name\}`\}/,
    'the failed preview must retain an explicit removal affordance')
})

test('QuestionCard gives the custom answer area a durable accessible name', () => {
  const source = read('../QuestionCard.jsx')
  assert.match(source, /aria-label="Custom answer for:"\n\s*aria-labelledby=\{`\$\{id\} \$\{questionTextId\}`\}/)
  assert.match(source, /placeholder=\{answered \? 'No custom answer' : \(placeholder \|\| 'Or type your own answer…'\)\}/)
})

test('context compaction is a provider-neutral accessible timeline marker', () => {
  const source = read('../ContextCompactionMarker.jsx')
  assert.match(source, /!live \? 'Context compacted'/)
  assert.match(source, /role=\{live \? 'status' : 'note'\}\s+aria-label=\{label\}/)
  assert.doesNotMatch(source, /PROVIDER_LABELS|compactionMeta|block\?\.provider/)
})

test('message references are an accessible lazy disclosure with safe links', () => {
  const source = read('../MessageSources.jsx')
  const sourceRead = read('../hooks/useMessageSources.js')
  const sourcePaths = read('../messageSources.js')
  const css = read('../ChatView.css')
  const favicon = read('../SourceFavicon.jsx')

  assert.match(source, />References<\/span>/)
  assert.match(source, /aria-expanded=\{open\}/)
  assert.match(source, /aria-controls=\{bodyId\}/)
  assert.match(source, /hidden=\{!open\}/)
  assert.match(source, /\{open && sources\.length > 0 && \(/,
    'reference links and favicons must not mount while collapsed')
  assert.match(sourcePaths, /message-sources.*message_index=/s,
    'historical metadata should have a dedicated lazy read path')
  assert.match(sourceRead, /if \(!open\) return undefined/,
    'the metadata read must not begin before expansion')
  assert.match(source,
    /<ul className="chat__sources-list" aria-label="References for this answer">/)
  // Where a reply's References appear (after it settles, once per stretch,
  // with every source row) is rendered behaviour: replyFooter.test.js.
  assert.match(source,
    /<li key=\{source\.url\} className="chat__source-item chat__source-item--web">/)
  assert.doesNotMatch(source, /source\.snippet|chat__source-snippet|chat__source-rank/,
    'the reference preview should show links only, not search-result prose')
  assert.match(source, /aria-label=\{`\$\{label\}.*opens in a new tab/)
  assert.match(source, /<SourceFavicon/,
    'expanded references should use the shared safe icon loader')
  assert.doesNotMatch(source, /<img/,
    'message sources must not fetch cited sites directly from the reader browser')
  assert.match(favicon,
    /apiFetch\(sourceFaviconProxyPath\(candidate\),\s*\{\s*timeoutMs:\s*FAVICON_TIMEOUT_MS/s,
    'every favicon candidate should use the authenticated server-side proxy')
  assert.match(favicon, /new IntersectionObserver/,
    'off-screen source icons should not trigger eager proxy requests')
  assert.match(favicon, /const pendingFavicons = new Map\(\)/,
    'repeated citations should share one in-flight proxy read')
  assert.doesNotMatch(source, /chat__source-host/,
    'web source cards should prioritise the page title rather than repeat its URL host')
  assert.match(css, /\.chat__source-chip:focus-visible\s*\{[^}]*outline:\s*2px solid var\(--accent\)/s)
  assert.match(css, /\.chat__source-chip\s*\{[^}]*border-radius:\s*999px/s)
  assert.match(css,
    /@media\s*\(pointer:\s*coarse\)\s*\{\s*\.chat__sources-toggle,\s*\.chat__source-chip\s*\{\s*min-height:\s*44px/s,
    'both the disclosure and its links should keep full touch targets')
})

test('the Memory search is a collapsed disclosure with linked result summaries', () => {
  const source = read('../MemoryRecallCard.jsx')
  const css = read('../ChatView.css')

  assert.match(source, /useDisclosureState\(chatId, disclosureKey\)/)
  assert.match(source, /aria-expanded=\{open\}/)
  assert.match(source, /hidden=\{!open\}/)
  assert.match(source, /<span className="chat__memory-kicker">Query<\/span>/)
  assert.match(source, /<span className="chat__memory-kicker">Results<\/span>/)
  assert.match(source, /<span className="chat__memory-kicker">Error<\/span>/)
  assert.match(source, /aria-label=\{`\$\{note\.label\} — open in Memory`\}/)
  assert.doesNotMatch(source, /Open Memory/,
    'only discovered note rows should navigate into Memory')
  assert.doesNotMatch(
    source,
    /chat__memory-note"[\s\S]{0,240}target="_blank"/,
    'a Memory note opens in the workspace, not a new browser tab',
  )
  // A modified click keeps the browser default: pinned in internalLink.test.js.
  assert.match(source, /onClick=\{event => openInternalLink\(/)
  assert.match(source, /Nothing relevant is recorded yet\./)
  assert.match(css, /@media\s*\(pointer:\s*coarse\)\s*\{[^}]*\.chat__memory-note,\s*\.chat__app-activity-resource\s*\{\s*min-height:\s*44px/s)
  assert.match(css, /\.chat__memory-note:focus-visible,\s*\.chat__app-activity-resource:focus-visible\s*\{[^}]*outline:\s*2px solid var\(--accent\)/s)
})

test('incidental message focus has no box while search and controls retain keyboard indicators', () => {
  const css = read('../ChatView.css')
  assert.match(css, /\.chat__msg:focus\s*\{\s*outline:\s*none;\s*\}/)
  for (const selector of ['.chat__msg--search-reveal', '.chat__msg-copy', '.chat__tool-header']) {
    const rule = css.slice(css.indexOf(`${selector}:focus-visible`)).split('}')[0]
    assert.match(rule, /outline:\s*2px solid var\(--accent\)/)
  }
})

test('a revealed question card has no focus box while its controls retain keyboard indicators', () => {
  const css = read('../QuestionCard.css')
  assert.match(css, /\.qcard:focus\s*\{\s*outline:\s*none;\s*\}/)
  for (const selector of ['.qcard__opt', '.qcard__attach', '.qcard__submit']) {
    const rule = css.slice(css.indexOf(`${selector}:focus-visible`)).split('}')[0]
    assert.match(rule, /outline:\s*2px solid var\(--accent\)/)
  }
})

// focusRings.js marks a choice focused by a click data-quiet-focus, because
// Chromium can start matching :focus-visible on it when Shift or Escape is
// pressed. A row style that rings its choice from the wrapper must be silenced
// by the same override, or a clicked choice grows a ring (Review Bot, PR #2785).
test('every choice row that rings its choice from the wrapper stays quiet after a click', () => {
  const sheets = read('../QuestionCard.css') + read('../OwnerRequestsPanel.css')
  const rows = new Set([...sheets.matchAll(/(\.[\w-]+):has\(> \.qcard__opt-choice:focus-visible\)/g)].map(match => match[1]))
  assert.ok(rows.has('.qcard__opt') && rows.has('.owner-requests__opt'), 'both row styles ring their choice from the wrapper')
  const [, override] = read('../../../index.css').match(/\{([^{}]*)\{\s*outline-style:\s*none\s*!important;/)
  const quiet = override.match(/:is\(([^)]*)\):has\(> \.qcard__opt-choice\[data-quiet-focus\]:focus-visible\)/)
  assert.ok(quiet, 'the quiet-focus override silences choice rows by their wrapper')
  const silenced = quiet[1].split(',').map(row => row.trim())
  for (const row of rows) assert.ok(silenced.includes(row), `${row} stays quiet after a click`)
})

// With native sharing and unpublished edits the public row holds four large
// buttons, wider than the card on a 360px phone: it wraps so Stop stays
// whole and reachable (Review Bot, PR #2671).
test('ShareAppSheet lets its action row wrap', () => {
  const css = read('../../Drawer/ShareAppSheet.css')
  const row = css.match(/(?:^|\n)\.sas__actions\s*\{([^}]*)\}/)
  assert.ok(row, 'the action row rule exists')
  assert.match(row[1], /flex-wrap:\s*wrap/)
})
