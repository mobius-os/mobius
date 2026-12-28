import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const read = relative => readFileSync(new URL(relative, import.meta.url), 'utf8')

const modal = read('../../components/SettingsView/UpdateReviewModal.jsx')
const modalCss = read('../../components/SettingsView/UpdateReviewModal.css')
const settingsView = read('../../components/SettingsView/SettingsView.jsx')
const updates = read('../../components/SettingsView/PlatformUpdates.jsx')
const requests = read('../../components/SettingsView/usePlatformUpdates.js')

test('Settings delegates update lifecycle and presentation to one owner', () => {
  assert.match(settingsView, /<PlatformUpdates/)
  assert.doesNotMatch(settingsView, /api\.platform\.(apply|rebuild)|api\.admin\.restart/)
  assert.match(updates, /usePlatformUpdates/)
  assert.match(updates, /<UpdateReviewModal/)
  assert.match(requests, /rebuildRequestOutcome/)
  assert.match(requests, /platformStatusFromApply/)
})

test('a definitive rebuild failure refreshes status without erasing the reviewed state', () => {
  assert.match(
    requests,
    /setErrorCode\(cause\.code \|\| ''\)[\s\S]*refreshPlatform\(\{ preserveCurrentOnFailure: true \}\)/,
  )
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
