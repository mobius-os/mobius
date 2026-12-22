import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const read = relative => readFileSync(new URL(relative, import.meta.url), 'utf8')

const modal = read('../../components/SettingsView/UpdateReviewModal.jsx')
const modalCss = read('../../components/SettingsView/UpdateReviewModal.css')
const settingsView = read('../../components/SettingsView/SettingsView.jsx')
const updates = read('../../components/SettingsView/PlatformUpdates.jsx')
const requests = read('../../components/SettingsView/usePlatformUpdates.js')
const updateState = read('../platformUpdateState.js')
const diffView = read('../../components/DiffView/DiffView.jsx')
const diffStyles = read('../../components/DiffView/styles.js')

test('platform update delegates file disclosures to the canonical list', () => {
  assert.match(modal, /import UnifiedDiff from '\.\.\/DiffView\/UnifiedDiff\.jsx'/)
  assert.match(modal, /<UnifiedDiff[\s\S]*diff=\{preview\?\.diff\}/)
  assert.match(modal, /summaryOverrides=\{files\}/)
  assert.match(modal, /diffTruncated=\{!!preview\?\.diff_truncated\}/)
  // A large update's left-out files load their own diff from the reviewed pair.
  assert.match(modal, /loadFileDiff=\{diffBase && reviewedTarget \? loadFileDiff : null\}/)
  assert.match(modal, /api\.platform\.updateFileDiff\(\{ base: diffBase, target: reviewedTarget, path \}\)/)
  assert.doesNotMatch(modal, /urm__file|toggleFile|diffByPath|<DiffView/)
  assert.doesNotMatch(modalCss, /\.urm__file/)
})

test('the combined raw-diff toggle is gone and truncation is explained per file', () => {
  assert.doesNotMatch(modal, /diffOpen|Show changes|Hide changes|<pre/)
  assert.doesNotMatch(modalCss, /\.urm__diff(?:\s|\{|--)/)
  assert.match(modal, /preview\?\.diff_truncated/)
})

test('Settings delegates update lifecycle and presentation to one owner', () => {
  assert.match(settingsView, /<PlatformUpdates/)
  assert.doesNotMatch(settingsView, /api\.platform\.(apply|rebuild)|api\.admin\.restart/)
  assert.match(updates, /usePlatformUpdates/)
  assert.match(updates, /<UpdateReviewModal/)
  assert.match(requests, /rebuildRequestOutcome/)
  assert.match(requests, /platformStatusFromApply/)
})

test('immutable review drives both source apply and container replacement', () => {
  assert.match(modal, /reviewedUpdateUsesContainerRebuild\(preview\)/)
  for (const field of ['plan_id', 'current_sha', 'target_sha', 'image_digest']) {
    assert.match(modal, new RegExp(`${field}: preview\\.${field}`))
  }
  assert.match(modal, /reviewedUpdateUsesContainerRebuild\(preview\) \? onRebuild\(plan\) : onApply\(plan\)/)
  assert.match(requests, /api\.platform\.rebuild\(plan\)/)
  assert.match(requests, /api\.platform\.apply\(plan\)/)
  assert.match(requests, /reviewedUpdate: true/)
})

test('unfinished activation can be reviewed independently of incoming source', () => {
  assert.match(modal, /preview\?\.actionable/)
  assert.match(modal, /preview\?\.operation === 'finish'/)
  assert.match(modal, /updatePreview\(\{ intent \}\)/)
  assert.match(updates, /openReview\('finish'\)/)
  assert.doesNotMatch(modal, /disabled=\{[^}]*!preview\?\.available/)
})

test('a definitive rebuild failure refreshes status without erasing the reviewed state', () => {
  assert.match(
    requests,
    /setErrorCode\(cause\.code \|\| ''\)[\s\S]*refreshPlatform\(\{ preserveCurrentOnFailure: true \}\)/,
  )
})

test('successful apply projection survives an unavailable follow-up status read', () => {
  assert.match(updateState, /function platformStatusFromApply\(previous, result\)/)
  assert.match(updateState, /available: state === 'rolled_back'/)
  assert.match(requests, /setPlatform\(current => platformStatusFromApply\(current, body\)\)/)
  assert.match(requests, /refreshPlatform\(\{ preserveCurrentOnFailure: true \}\)/)
  assert.match(requests, /if \(!preserveCurrentOnFailure\) setPlatform/)
})

test('errors have one alert owner and results focus a live control', () => {
  assert.match(modal, /<div className="urm__error">/ )
  assert.match(modal, /<Alert color="danger"/)
  assert.doesNotMatch(modal, /className="urm__error" role="alert"/)
  assert.match(modal, /tabIndex=\{-1\}/)
  // Apply closes the review; focus returns to the Updates row's action once
  // it is enabled again, where the outcome is shown.
  assert.match(updates, /ref=\{actionRef\}/)
  assert.match(updates, /restoreFocus\.current = true/)
  assert.match(updates, /actionRef\.current\.focus/)
})

test('Settings keeps current update feedback and reserves technical detail for review', () => {
  assert.doesNotMatch(updates, /Last container update|terminalRebuild|platform-updates__details/)
  assert.match(updates, /rebuildStatusLine\(rebuild\)/)
  assert.match(updates, /update\.error && <Alert/)
  assert.doesNotMatch(updates, /rebuildRequested|rebuildReviewedUpdateRef/)
  assert.match(modal, /<details[^>]*urm__technical/)
  assert.match(modal, /<summary>Technical details/)
})

test('DiffView stays generic, semantic, and keyboard-scrollable', () => {
  assert.doesNotMatch(diffView, /platformUpdatePreview|UpdateReviewModal|api\./)
  assert.doesNotMatch(diffView, /dangerouslySetInnerHTML/)
  assert.match(diffView, /if \(!file\) return null/)
  assert.match(diffView, /Binary file — no preview/)
  assert.match(diffView, /No textual changes to preview\./)
  assert.match(diffView, /tabIndex=\{0\}/)
  assert.match(diffView, /diff-view__line--\$\{line\.type\}/)
  assert.match(diffStyles, /white-space: pre-wrap/)
  assert.match(diffStyles, /overflow-x: hidden/)
  assert.doesNotMatch(diffStyles, /width: max-content/)
  assert.match(diffStyles, /var\(--green\)/)
  assert.match(diffStyles, /var\(--danger\)/)
})


test('update repair reuses the shared lifecycle and keeps mobile failure text below actions', () => {
  const repair = read('../../components/SettingsView/UpdateRepairAction.jsx')
  assert.match(repair, /useAgentRepair/)
  assert.doesNotMatch(repair, /api\.chats|fetch\(|window\.location/)
  assert.match(modalCss, /\.urm__foot \{[^}]*flex-wrap: wrap/)
  assert.match(modalCss, /\.urm__foot \.platform-updates__description \{[^}]*flex-basis: 100%/)
})


test('update review uses compact Settings controls without stretching mobile buttons', () => {
  assert.match(modal, /settings__btn settings__btn--sm settings__btn--outline/)
  assert.match(modal, /className="settings__btn settings__btn--sm"/)
  assert.doesNotMatch(modalCss, /\.urm__btn|flex: 1(?:;|\s)/)
})

test('update review is centered inside the active Settings pane', () => {
  assert.match(modalCss, /\.urm__overlay\s*\{[^}]*position:\s*absolute;[^}]*inset:\s*0;/s)
  assert.doesNotMatch(modalCss, /\.urm__overlay\s*\{[^}]*position:\s*fixed;/s)
})

test('update review is locally modal to Settings, not the workspace', () => {
  const focus = read('../../hooks/useDialogFocus.js')
  assert.match(modal, /restoreFocusRef, inertBoundaryRef/)
  assert.match(modal, /modal: false, lockScroll: false/)
  assert.match(modal, /aria-modal="false"/)
  assert.match(updates, /restoreFocusRef=\{actionRef\}/)
  assert.match(updates, /inertBoundaryRef=\{inertBoundaryRef\}/)
  assert.match(settingsView, /ref=\{settingsBoundaryRef\} className="settings"/)
  assert.match(focus, /dialogSiblingElements\(container, boundary\)/)
  assert.match(focus, /eventIsInsideDialog/)
  assert.match(focus, /modal \|\| eventIsInsideDialog/)
})

test('a proven-complete review offers a single Done, never a contradictory repair action', () => {
  // Regression: an "already complete" review that still carried a stale
  // rolled_back state showed "There's nothing to apply" alongside a "Not now" +
  // agent repair offer. The no-op case must suppress the repair reason
  // and collapse to one clear Done button.
  assert.match(modal, /const nothingToApply = !!preview && actionable === false/)
  assert.match(modal, /nothingToApply \? null : platformUpdateRepairReason/)
  assert.match(modal, /nothingToApply \? <button[^>]*onClick=\{requestClose\}[^>]*>Done<\/button>/)
  assert.match(modal, /\{!nothingToApply && <button[^>]*>Not now<\/button>/)
})

test('asking for help names one ordinary chat and explains the restart boundary', () => {
  const repair = read('../../components/SettingsView/UpdateRepairAction.jsx')
  assert.match(repair, /'Ask Möbius'/)
  assert.match(modal, /Open a chat with the update details included/)
  assert.match(modal, /asking before any restart/)
  assert.doesNotMatch(modal + repair, /repair chat|recovery chat|help prepare it/)
})

test('local image changes are reported, never a reason to stop the update', () => {
  assert.match(modal, /const localImagePaths = preview\?\.local_image_paths \|\| \[\]/)
  assert.match(modal, /Local system changes that won’t run/)
  assert.match(modal, /localImagePathLabel\(path\)/)
  assert.match(modal, /stay saved, but the official system doesn’t run them/)
  assert.doesNotMatch(modal, /blocking_paths|blocking_diff|containerBlockers/)
})

test('predicted overlaps hand the update to an agent instead of Apply', () => {
  assert.match(modal, /const overlaps = !finish && preview\?\.conflict_paths\?\.length > 0/)
  assert.match(modal, /const needsAgent = overlaps/)
  assert.match(modal, /needsAgent && hasPlan \? <button[^>]*onClick=\{handleFixWithAgent\}/)
  assert.match(modal, /An agent merges the overlapping files on a separate copy/)
})

test('primary update guidance avoids deployment jargon', () => {
  assert.match(modal, /Möbius will briefly go offline while the updated system starts/)
  assert.doesNotMatch(modal, /This replaces the container/)
  assert.doesNotMatch(modal, /Prepare source/)
  assert.doesNotMatch(modal, /Preserve container setup|Keep my setup/)
})

test('replacement rollback copy distinguishes the image from source and data', () => {
  assert.match(modal, /tries to restore the previous system image/)
  assert.match(modal, /newly installed source stay in place/)
  assert.doesNotMatch(modal, /previous working version/)
})

test('a settling update offers a check and the owner keep decision, never a new update', () => {
  assert.match(updates, /stage === 'settling'/)
  assert.match(updates, /settling\s*\n?\s*\? \{ label: phase === 'checking' \? 'Checking…' : 'Check again', act: check \}/)
  assert.match(updates, /onClick=\{update\.keepSettling\}>Keep this version</)
  assert.match(requests, /api\.platform\.keepSettlingUpdate\(\)/)
})

test('the review lists replaced local copies and qualifies its keep-your-changes promise', () => {
  assert.match(modal, /const retiredCopies = retiredLocalCopies\(preview\)/)
  assert.match(modal, /<RetiredLocalCopies copies=\{retiredCopies\} \/>/)
  assert.match(modal, /keeping your changes\$\{retiredCopies\.length \? ', except local copies this release already includes \(listed below\)' : ''\}/)
})

test('a lost Apply reply is followed as progress, never offered as a failure to repair', () => {
  // Any error offers repair (platformUpdateRepairReason), so a still-running
  // update's reconnect message must live in notice, not error.
  assert.doesNotMatch(requests, /setError\('The connection was interrupted/)
  assert.match(requests, /setNotice\('The connection was interrupted\. Following the update on the server/)
  assert.match(requests, /setNotice\('The connection was interrupted\. Checking whether your update started/)
  // Settling ends the notice before any real outcome is shown.
  assert.match(requests, /function settled\(\) \{[^}]*setNotice\(''\)/)
  assert.match(requests, /observedApplyResult\(outcome, status\)\s*setNotice\(''\)\s*setError\(result\.error\)/)
  assert.match(updates, /\{!review && update\.notice && <p className="platform-updates__description" role="status">\{update\.notice\}<\/p>\}/)
})

test('a running update lives in the Updates row and never holds Settings', () => {
  // Apply starts the update and closes the review in the same press; the row
  // shows the live phase and its outcome while the rest of Settings is usable.
  assert.match(modal, /void \(reviewedUpdateUsesContainerRebuild\(preview\) \? onRebuild\(plan\) : onApply\(plan\)\)\s*onClose\(\)/)
  assert.doesNotMatch(modal, /resultState|applyProgress|UPDATE_PHASE_LABELS|observing/)
  assert.match(updates, /phase === 'applying' \? <ApplyProgressLabel phase=\{update\.progress\?\.phase\} \/>/)
  assert.match(updates, /UPDATE_PHASE_LABELS\[phase\]/)
})

test('the row\'s progress poll keeps only the started run\'s records', () => {
  // A stale record (an earlier run, or another plan) must not name the phase.
  assert.match(requests, /applyRun\.current = kind === 'apply' \? \{ planId: plan\.plan_id, after: undefined \}/)
  assert.match(requests, /applyRun\.current = \{ planId: plan\.plan_id, after: progressBefore\?\.updated_at \?\? null \}/)
  assert.match(requests, /run\?\.after !== undefined && isCurrentApplyProgress\(body, run\)\) setProgress\(body\)/)
})

test('an Apply that cannot start says so in the row instead of closing silently', () => {
  // The review has already closed, so the row is the only place left to explain.
  assert.match(requests, /if \(pending\.current \|\| busy\) \{\s*setNotice\('This update did not start because another update action is still running\./)
  assert.doesNotMatch(modal, /update_plan_stale|Refresh review/, 'a stale plan is reported in the row, which reviews again')
})
