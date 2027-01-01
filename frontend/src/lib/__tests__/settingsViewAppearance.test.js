import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { button, click, renderHook } from './confirmationHarness.mjs'

const { PlatformUpdatesView } = await import('../../components/SettingsView/PlatformUpdates.jsx')

const view = readFileSync(
  new URL('../../components/SettingsView/SettingsView.jsx', import.meta.url),
  'utf8',
)
const css = readFileSync(
  new URL('../../components/SettingsView/SettingsView.css', import.meta.url),
  'utf8',
)
const pageCss = readFileSync(
  new URL('../../components/SettingsView/SettingsPage.css', import.meta.url),
  'utf8',
)
const subhead = readFileSync(
  new URL('../../components/SettingsView/SettingsSubhead.jsx', import.meta.url),
  'utf8',
)
const backgroundAgents = readFileSync(
  new URL('../../components/SettingsView/useBackgroundAgents.js', import.meta.url),
  'utf8',
)
const providerPage = readFileSync(
  new URL('../../components/SettingsView/ProviderPage.jsx', import.meta.url),
  'utf8',
)

const updates = readFileSync(
  new URL('../../components/SettingsView/PlatformUpdates.jsx', import.meta.url), 'utf8',
)
const updateCss = readFileSync(
  new URL('../../components/SettingsView/PlatformUpdates.css', import.meta.url), 'utf8',
)
const walletCss = readFileSync(
  new URL('../../components/SettingsView/WalletSection.css', import.meta.url),
  'utf8',
)
const requests = readFileSync(
  new URL('../../components/SettingsView/usePlatformUpdates.js', import.meta.url), 'utf8',
)

test('appearance keeps one icon switch in the header without making the section clickable', () => {
  assert.match(view, /<header className="settings__header">/)
  assert.doesNotMatch(view, /settings__section--appearance/)
  assert.match(view, /className="settings__appearance-toggle"[\s\S]*role="switch"[\s\S]*onClick=\{toggleTheme\}/)
  assert.match(view, /settings__appearance-option/)
  assert.doesNotMatch(view, /settings__appearance-thumb/)
  assert.match(view, /<Sun[\s\S]*<Moon/)
  assert.doesNotMatch(view, /<span>Light<\/span>|<span>Dark<\/span>|type="radio"/)
  assert.doesNotMatch(view, /<section[^>]*onClick=\{toggleTheme\}/)
  assert.match(css, /\.settings__appearance-toggle\s*\{[^}]*grid-template-columns:\s*repeat\(2, 34px\);/s)
})

test('the slimmer theme toggle keeps a 44 px touch target around its 36 px box', () => {
  const box = css.match(/\.settings__appearance-toggle\s*\{([^}]*)\}/)[1]
  assert.match(box, /position:\s*relative;/)
  assert.match(box, /height:\s*36px;/)
  assert.match(box, /border:\s*1px solid/)
  // The inset starts inside the border: 34 px plus 5 px on each side is 44 px.
  const target = css.match(/\.settings__appearance-toggle::before\s*\{([^}]*)\}/)?.[1] || ''
  assert.match(target, /content:\s*'';/)
  assert.match(target, /position:\s*absolute;/)
  assert.match(target, /inset:\s*-5px;/)
})

test('provider priority copy is short and does not override the last-picked new-chat model', () => {
  assert.match(view, /Drag to set background-task priority\./)
  assert.doesNotMatch(view, /Disconnected providers stay below|New chats still use your last-picked chat model/)
  assert.doesNotMatch(view, /settings__priority-summary|firstBackgroundLabel|lastModelLabel/)
})

test('version details distinguish served Möbius from its container identity', () => {
  assert.match(view, /<PlatformUpdates/)
  assert.match(updates, /platformVersionIdentity\(versionPlatform, version\)/)
  assert.match(updates, /containerVersionIdentity\(version\)/)
  assert.match(updates, /contained_upstream_committed_at/)
  assert.match(updates, /<VersionLine label="Code" version=\{codeLine\} \/>\s*<VersionLine label="Container" version=\{containerLine\} \/>/)
  assert.match(updates, /mobiusVersion\.primarySha/)
  assert.match(updates, /containerVersion\.sha/)
  assert.doesNotMatch(updates, /Current with upstream|Last checked|upstream_checked_at/)
})

test('update versions paint from the persisted status cache without an Unknown flash', () => {
  assert.match(requests, /platformStatusQueries\.current\.useQuery\(\{ enabled: false \}\)/)
  assert.match(requests, /setQueryData\(platformStatusQueries\.current\.key/)
  assert.match(requests, /const \[platform, setPlatform\] = useState\(null\)/)
  assert.match(updates, /const versionPlatform = platform \|\| cachedPlatform/)
  assert.doesNotMatch(updates, /'Unknown'/)
  assert.match(updates, /versionPlatform \? 'Unavailable' : 'Checking…'/)
})

test('restart keeps interruption guidance without a cancel or unreviewed rebuild action', () => {
  assert.doesNotMatch(updates, /Not now|Restart server/)
  assert.match(updates, /briefly pauses active chats/)
  assert.match(updates, /page will reconnect automatically/)
  assert.doesNotMatch(updates, /does not replace the container/)
  // An image replacement still belongs to its exact reviewed update, not a
  // second unreviewed maintenance action beside the server restart.
  assert.doesNotMatch(updates, /Rebuild now|Rebuild container|Replace now/)
})

function mountUpdates(t) {
  let now = 0
  let restarts = 0
  t.mock.timers.enable({ apis: ['setTimeout'] })
  t.mock.method(performance, 'now', () => now)
  // The view's update repair listens for a page restore on window.
  const stubbedWindow = !globalThis.window
  if (stubbedWindow) globalThis.window = new EventTarget()
  const update = {
    platform: {
      state: 'restart_needed', needs_restart: true, available: false,
      activation: { level: 'server_restart', required_actions: ['server_restart'] },
    },
    rebuild: null, version: null, phase: 'idle', busy: false,
    clearError() {}, restart() { restarts++ },
  }
  const view = renderHook(() => PlatformUpdatesView({ update }))
  t.after(() => {
    view.unmount()
    if (stubbedWindow) delete globalThis.window
  })
  return {
    view,
    restarts: () => restarts,
    advance(ms) { now += ms; t.mock.timers.tick(ms) },
  }
}

for (const label of ['Restart to finish', 'Restart']) {
  test(`${label}: first click arms, a double-click cannot restart, later confirmation restarts once`, t => {
    const { view, advance, restarts } = mountUpdates(t)
    click(view, label)
    assert.equal(restarts(), 0)
    click(view, 'Confirm restart')
    assert.equal(restarts(), 0, 'an immediate second click is the same gesture')
    advance(499)
    click(view, 'Confirm restart')
    assert.equal(restarts(), 0, 'confirmation must wait the full 500ms')
    advance(1)
    click(view, 'Confirm restart')
    assert.equal(restarts(), 1)
    assert.ok(button(view, label), 'successful confirmation disarms the button')
    click(view, label)
    assert.equal(restarts(), 1, 'another click must arm a new confirmation, not replay restart')
  })

  test(`${label}: confirmation expires at four seconds and a later click only re-arms`, t => {
    const { view, advance, restarts } = mountUpdates(t)
    click(view, label)
    advance(3999)
    assert.ok(button(view, 'Confirm restart'))
    assert.equal(restarts(), 0)
    advance(1)
    assert.ok(button(view, label), 'the four-second timeout must disarm')
    click(view, label)
    assert.equal(restarts(), 0, 'an expired confirmation must never restart')
    advance(500)
    click(view, 'Confirm restart')
    assert.equal(restarts(), 1)
  })
}

for (const [first, other] of [['Restart to finish', 'Restart'], ['Restart', 'Restart to finish']]) {
  test(`arming ${first} cannot be confirmed by ${other}`, t => {
    const { view, advance, restarts } = mountUpdates(t)
    click(view, first)
    advance(600)
    click(view, other)
    assert.equal(restarts(), 0, 'a different button must arm itself, never confirm its neighbour')
    assert.ok(button(view, first), 'only the newly armed button may show confirmation')
    click(view, 'Confirm restart')
    assert.equal(restarts(), 0, 'switching buttons must reset the double-click guard')
    advance(3400)
    assert.ok(button(view, 'Confirm restart'), 'the old button’s expiry must not disarm the new prompt')
    click(view, 'Confirm restart')
    assert.equal(restarts(), 1)
    assert.ok(button(view, first))
    assert.ok(button(view, other))
  })
}

test('Settings omits historical container diagnostics but keeps current action errors', () => {
  assert.doesNotMatch(updates, /Last container update|Update details|rebuild\.expected_sha|rebuild\.updated_at/)
  assert.doesNotMatch(updates, /The source is installed\./)
  assert.match(updates, /update\.error && <Alert/)
  assert.match(updates, /platformUpdateRepairReason/)
  assert.match(updates, /rebuildStatusLine\(rebuild\)/)
  assert.doesNotMatch(updates + requests, /rebuildInitiatedHereRef|rebuildReviewedUpdateRef/)
  assert.match(requests, /if \(!reconnect\) return/)
})

test('status failures project unknown rather than retaining an unchecked current claim', () => {
  assert.match(requests, /platformStatusUnavailable/)
  assert.match(requests, /if \(!response\.ok\)/)
  assert.match(requests, /refreshPlatform[\s\S]*responseBody\(await api\.platform\.status\(\)\)/)
  // Failure still projects unavailable, but now carries the backend reason so
  // an actionable cause (a disconnected account) is not flattened away.
  assert.match(requests, /if \(!preserveCurrentOnFailure\) \{[\s\S]*platformStatusUnavailable\(current, \{ code: cause\?\.code/)
  assert.match(requests, /results\[0\]\.status === 'rejected'[\s\S]*platformStatusUnavailable\(current, \{ code: cause\?\.code/)
})

test('provider rows keep six-dot background priority without reorder chrome', () => {
  assert.match(providerPage, /settings-bg-row__effort-visual[\s\S]*settings-bg-row__effort-dot/)
  assert.match(providerPage, /efforts=\{efforts\}[\s\S]*onEffortChange=\{onEffortChange\}/)
  assert.doesNotMatch(providerPage, /settings-bg-row__effort-picker|<EffortStepper/)
  assert.match(view, /<GripVertical size=\{18\} strokeWidth=\{2\}/)
  assert.doesNotMatch(view, /settings-agent-group__reorder|>Reorder<|model-trigger__caret/)
  assert.match(view, /background-task priority/)
  // A row paints its own opaque fill (the held row lifts off the list while
  // dragging); it uses the list's one fill: the page colour in dark, the card
  // surface in light.
  assert.match(css, /\.settings-bg-row\s*\{[^}]*background:\s*var\(--settings-list-fill, var\(--surface\)\);/s)
  assert.match(pageCss, /\.settings-list\s*\{[^}]*--settings-list-fill:\s*var\(--surface\);[^}]*background:\s*var\(--settings-list-fill\);/s)
  assert.match(pageCss, /\[data-theme="dark"\] \.settings-list \{ --settings-list-fill: var\(--bg\); \}/)
  // Fills painted inside a list use the same one fill, so dark shows no grey band.
  assert.match(css, /\.settings-bg-row__effort-dot\s*\{[^}]*background:\s*var\(--settings-list-fill, var\(--surface\)\);/s)
  assert.match(walletCss, /\.wallet-day__title\s*\{[^}]*background:\s*var\(--settings-list-fill, var\(--surface\)\);/s)
  assert.match(css, /\.settings-bg-row__effort-visual\s*\{[^}]*min-width:\s*68px;/s)
  assert.doesNotMatch(view, /dropPosition|settings-bg-row--drop-before|settings-bg-row--drop-after/)
  assert.doesNotMatch(css, /settings-bg-row--drop-before|settings-bg-row--drop-after/)
})

test('provider usage is read for connected providers on the overview and only the open page on a provider page', () => {
  assert.match(view, /configuredProviders\.has\(provider\)[\s\S]*\(!detailPage \|\| selectedProvider === provider\)/)
  assert.match(view, /useQuery\('codex', \{\s*enabled: usageWanted\('codex'\)/)
  assert.match(view, /useQuery\('claude', \{\s*enabled: usageWanted\('claude'\)/)
  assert.match(view, /useQuery\('mobius', \{\s*enabled: usageWanted\('mobius'\)/)
  assert.match(view, /usage=\{rowUsage\(usageQueries\[row\.provider\]\?\.data, undefined, row\.provider\)\}/)
  assert.doesNotMatch(view, /PlanUsageToggle|expandedUsage/)
})

test('the Möbius account lives in Settings, with no hand-off to an app', () => {
  assert.match(view, /<MobiusAccountPage\s+active=\{active\}\s+creditsSummary=\{wallet\.summary \|\| wallet\.previous\}\s+creditsTerms=\{wallet\.terms\}\s+creditsUpdating=\{!wallet\.summary\}\s+credits=\{modelCredits\}\s+onOpenCredits=\{showOwnerAccounts \? \(\) => openDetailPage\(CREDITS_PAGE\) : null\}\s+onOpenModels=\{\(\) => openDetailPage\('mobius'\)\}\s+\/>/)
  assert.match(view, /onClick=\{\(\) => openDetailPage\(MOBIUS_ACCOUNT_PAGE\)\}/)
  assert.match(view, /useMobiusAccountSummary\(\)/)
  assert.doesNotMatch(view, /onOpenApp\?\.\('identity'\)|openMobiusYou|Möbius · You|Möbius account<\/strong>/)
})

test('credits open as their own page from a row between Profile and Möbius models', () => {
  const accountPage = readFileSync(new URL('../../components/SettingsView/MobiusAccountPage.jsx', import.meta.url), 'utf8')
  const credits = readFileSync(new URL('../../components/SettingsView/AccountCredits.jsx', import.meta.url), 'utf8')
  // The Settings overview no longer carries the wallet itself.
  assert.doesNotMatch(view, /<WalletSection|<WalletConnect/)
  assert.match(accountPage, /\{editable && <ProfileSection identity=\{identity\} \/>\}\s*<CreditsLink summary=\{creditsSummary\} credits=\{credits\} terms=\{creditsTerms\} updating=\{creditsUpdating\} onOpen=\{onOpenCredits\} \/>\s*<ModelsLink/)
  assert.match(view, /creditsOpen\) \{[\s\S]*?title="Credits"[\s\S]*?parent="Möbius"\s+onBack=\{\(\) => openDetailPage\(MOBIUS_ACCOUNT_PAGE\)\}[\s\S]*?detailBody = <AccountCredits wallet=\{wallet\} credits=\{modelCredits\} onAdd=\{\(\) => openDetailPage\(ADD_CREDITS_PAGE\)\} \/>/)
  assert.match(view, /title="Add credits" parent="Credits" onBack=\{returnToCredits\} \/>\s*detailBody = <AddCredits wallet=\{wallet\} credits=\{modelCredits\} onDone=\{returnToCredits\} \/>/)
  // Settings owns the one wallet both pages share, read only while one is
  // open; the Credits page does not, so stepping back mid-checkout keeps it.
  assert.match(view, /const wallet = useWallet\(\{ queryClient, active: active && showOwnerAccounts && \(mobiusAccountOpen \|\| creditsOpen \|\| detailPage === 'mobius'\) \}\)/)
  assert.doesNotMatch(credits, /useWallet\(/)
  assert.doesNotMatch(accountPage, /\/identity\/credits/)
  // Recent activity can run long, so it comes last on the Credits page.
  assert.match(credits, /<WalletSection[\s\S]*\/>[\s\S]*<RecentActivity>[\s\S]*<ActivityWindow[\s\S]*<\/RecentActivity>/)
})

test('provider-dependent model controls stay unavailable until connected', () => {
  // An unconnected provider page is only its Connection section.
  assert.match(providerPage, /if \(!configured\) return <>\{connectionSection\}\{access\}<\/>/)
  assert.match(providerPage, /<ChatModelsList provider=\{provider\} backgroundModel=\{enabled \? model : ''\} \/>/)
  assert.doesNotMatch(providerPage, /ratesUrl|See current rates|Token rates are a reference/)
  assert.match(view, /configuredProviders=\{configuredProviders\}/)
})

test('Settings sub-pages open with a link back to the page they came from, 44px tall', () => {
  assert.match(subhead, /className="settings-back__link" aria-label=\{`Back to \$\{parent\}`\} onClick=\{onBack\}>\s*<ChevronLeft[^>]*\/>\{parent\}/)
  assert.match(pageCss, /\.settings-back__link\s*\{[^}]*min-height:\s*44px;/s)
  // One level down from Settings, the link names that page instead.
  assert.match(view, /title="Credits"\s*parent="Möbius"/)
  assert.match(view, /parent="Keys"/)
  assert.doesNotMatch(view, />←<\/button>/)
})

test('new provider connections use the curated unattended defaults', () => {
  assert.match(view, /const connectedModel = catalogDefault\(connectedCatalog, provider\)/)
  assert.match(view, /authProvidersAtStartRef\.current = new Set\(configuredProvidersRef\.current\)/)
  assert.match(view, /const newlyConnected = !providersBefore\.has\(provider\)/)
  // The first-connection rule (it alone stays enabled) is rowsAfterConnect's, tested with it.
  assert.match(view, /rowsAfterConnect\(current, \{[\s\S]*\}, \{ first: providersBefore\.size === 0 \}\)/)
  assert.match(view, /const onProviderConnected = useCallback\(async \(provider\)/)
  assert.match(view, /await replaceBackgroundRows\([\s\S]*providersBefore\.size === 0 \? \{ provider \} : \{\}/)
  assert.match(backgroundAgents, /api\.settings\.save\(\{[\s\S]*\.\.\.companionSettings,[\s\S]*background_agents: payload/)
  assert.match(backgroundAgents, /await settleBackgroundAgentSave\([\s\S]*if \(stale\) return true/)
  assert.match(view, /if \(!saved\) return[\s\S]*setConnectionEpoch\(epoch => epoch \+ 1\)/)
  assert.doesNotMatch(view, /api\.settings\.save\(\{ provider \}\)/)
  // A connected provider's effort follows its default model's declared default,
  // not a synthetic provider "medium".
  assert.match(view, /effort: defaultBackgroundEffort\(provider, connectedCatalog, connectedModel\)/)
})

test('appearance indicator waits for the same seeded theme repaint as the palette', () => {
  assert.doesNotMatch(view, /setThemeMode\(newMode\)/)
  assert.match(view, /themeService\.toggleTheme\(queryClient, currentMode, api\)/)
  assert.match(view, /setThemeMode\(paintedMode === 'light'/)
  // The switch shows the mode the server derives from what it paints, never
  // the raw saved theme-mode, which a reset or unreadable theme.css leaves behind.
  assert.match(view, /const paintedMode = themeQueries\.useQuery\(\)\.data\?\.mode/)
  assert.doesNotMatch(view, /themeQueries\.mode\.useQuery/)
})


test('Settings keeps spacious grouped lists and full model summaries', () => {
  assert.match(css, /\.settings\s*\{[^}]*--settings-top:\s*28px;\s*padding:\s*var\(--settings-top\) 22px calc\(20px \+ /s)
  assert.match(pageCss, /\.settings-list\s*\{[^}]*border-radius:\s*12px;/s)
  assert.match(pageCss, /\.settings-item\s*\{[^}]*min-height:\s*56px;/s)
  assert.match(css, /\.settings-bg-row\s*\{[^}]*min-height:\s*64px;/s)
  assert.match(providerPage, /title=\{selectedModel \|\| triggerLabel\}/)
  assert.match(providerPage, /<ModelSheet[\s\S]*onEffortChange=\{onEffortChange\}/)
})

test('Updates is a grouped list: the update row and the restart row, each with its action', () => {
  assert.match(updates, /platform-updates__heading[\s\S]*role="status"/)
  assert.doesNotMatch(updates, /No action needed\./)
  assert.match(updates, /Confirm restart/)
  assert.match(updates, /className="settings__btn settings__btn--sm settings__btn--outline"/)
  // The same list and row classes as the other Settings sections, two rows.
  assert.match(updates, /className="settings-list settings-list--compact platform-updates"/)
  assert.equal((updates.match(/className="settings-item settings-item--icon-row(?: platform-updates__row)?"/g) || []).length, 2)
  // Only the update row may wrap: "Confirm restart" stays on the Restart line.
  assert.match(updates, /className="settings-item settings-item--icon-row">\s*<span[^>]*><Reload /)
  // Both versions describe the update, not the Restart action.
  assert.match(updates, /role="status">\{status\}<\/span>\s*<VersionLine label="Code" /)
  assert.match(updates, /settings-item__title">Restart<\/span>\s*<\/span>[\s\S]*?settings__btn settings__btn--outline settings__btn--sm[\s\S]*?: 'Restart'/)
  assert.match(updates, /pressRestart\('dedicated'\)[\s\S]*?<div className="settings-item-panel platform-updates__notes">\s*\{confirmRestart === 'dedicated' && <p[^>]*>Restarting briefly pauses active chats/)
  // The Version row and the automatic update rows follow as rows of the same list.
  // The update, its schedule and the release track come first; Restart closes the list.
  assert.match(updates, /<\/div>\s*\{automatic\}\s*\{versionRows\}\s*<div className="settings-item settings-item--icon-row">\s*<span className="settings-item__icon" aria-hidden="true"><Reload /)
  assert.match(updates, /Confirm within 4 seconds, or let this prompt expire\.<\/p>\}\s*<\/div>\s*<\/div>/)
  // Row notes collapse when there is nothing to say.
  assert.match(updateCss, /\.platform-updates__notes:empty\s*\{\s*display:\s*none;/)
  assert.match(updateCss, /\.platform-updates__actions\s*\{[^}]*justify-content:\s*flex-end;/s)
  assert.doesNotMatch(updateCss, /\.platform-updates__actions\s*\{[^}]*flex-direction:\s*column;/s)
  assert.doesNotMatch(updateCss, /platform-updates__maintenance/)
})


test('Updates and Session rows are the ordinary icon row of Keys and Shared folders', () => {
  // The accent dot marks a waiting update; green and red mark the schedule.
  const dot = updateCss.match(/\.settings-item__icon--dot::after\s*\{([^}]*)\}/)[1]
  for (const decl of ['top: 4px', 'right: 4px', 'width: 6px', 'height: 6px']) assert.ok(dot.includes(decl), decl)
  const iconRows = [
    [updates, /<DownloadCircle /], [updates, /<Reload /],
    [readFileSync(new URL('../../components/SettingsView/AutomaticUpdatesRows.jsx', import.meta.url), 'utf8'), /<Calendar /],
    [view, /<Desktop /],
  ]
  for (const [src, icon] of iconRows) {
    assert.match(src, /settings-item settings-item--icon-row/)
    assert.match(src, /<span className=[^>]*settings-item__icon[^>]*aria-hidden="true">/)
    assert.match(src, icon)
  }
  assert.match(pageCss, /\.settings-item--icon-row\s*\{\s*min-height:\s*66px;/)
})

test('Updates offers one repair-or-next-step action and hides raw error dumps', () => {
  // The repair path is folded into the single primary action, not a second
  // button competing with "Review update".
  assert.match(updates, /platform-updates__actions">\s*\{repairReason \? \(\s*<button ref=\{actionRef\}[^>]*onClick=\{repair\.start\}[\s\S]*?\) : \(\s*<button ref=\{actionRef\}/)
  // Its failure note sits in the row's notes panel, never in the actions.
  assert.match(updates, /platform-updates__notes">\s*\{repairReason && repair\.failed && <UpdateRepairFailedNote \/>\}/)
  assert.doesNotMatch(updates, /Finish installed update|Review all updates|Check for more/)
  // Raw npm/build/rollback error text is not shown in Settings; it goes to the
  // repair chat instead. Human-facing activation guidance stays visible.
  assert.doesNotMatch(updates, /<summary>Technical details<\/summary>/)
  assert.doesNotMatch(updates, /platform\?\.rollback_error/)
  assert.match(updates, /platform\?\.activation\?\.guidance/)
})

test('provider actions keep their full labels on one line without a width cap', () => {
  assert.match(css, /\.settings \.provider-row__action\s*\{[^}]*white-space:\s*nowrap;/s)
  assert.doesNotMatch(css, /\.settings \.provider-row__action\s*\{[^}]*max-width:/s)
})


test('simple Updates keeps versions and dedicated restart visible outside optional details', () => {
  const visible = updates.slice(0, updates.indexOf('{review && ('))
  assert.match(visible, />Updates<\/h2>/)
  assert.match(visible, /<VersionLine label="Code" version=\{codeLine\} \/>/)
  assert.match(visible, /<VersionLine label="Container" version=\{containerLine\} \/>/)
  assert.match(visible, /pressRestart\('dedicated'\)/)
})

test('external update instructions come from the activation owner, not a second UI policy', () => {
  assert.match(updates, /platform\?\.activation\?\.guidance/)
  assert.doesNotMatch(updates, /scripts\/deploy-prod\.sh|hostMaintenanceNeeded|little maintenance/)
})

test('provider actions and Updates share the one Button corner; neither is a pill', () => {
  const providerCss = readFileSync(new URL('../../components/ProviderAuth/ProviderAuth.css', import.meta.url), 'utf8')
  const buttonCss = readFileSync(new URL('../../components/ui/Button.css', import.meta.url), 'utf8')
  // The corner is the shared control token; 8px is its default and its fallback.
  assert.match(buttonCss, /\.m-btn,\s*\.settings__btn\s*\{[^}]*border-radius:\s*var\(--m-radius-control,\s*8px\);/s)
  const indexCss = readFileSync(new URL('../../index.css', import.meta.url), 'utf8')
  assert.match(indexCss, /--m-radius-control:\s*8px;/)
  assert.doesNotMatch(updateCss, /border-radius:\s*999px/)
  assert.doesNotMatch(providerCss, /\.provider-row__action\s*\{[^}]*border-radius/s)
})

test('an outline button keeps its quiet hover instead of the filled one', () => {
  const buttonCss = readFileSync(new URL('../../components/ui/Button.css', import.meta.url), 'utf8')
  const filled = buttonCss.match(/(\.settings__btn:where\(:hover[^{]*)\{/)
  const outline = buttonCss.match(/(\.settings__btn--outline:where\(:hover[^{]*)\{[^}]*background:\s*var\(--hover-wash, var\(--surface-2\)\)/s)
  assert.ok(filled && outline, 'both hover rules exist')
  // Each weighs one class (the states sit in :where), so the later rule wins.
  assert.ok(outline.index > filled.index, 'the outline hover comes after the filled hover')
})

test('a tap outside the Update schedule sheet only closes it', () => {
  // It is a popover="auto" sheet; the browser hands the dismissing tap's
  // click to whatever lies under the ::backdrop unless the guard holds it.
  const src = readFileSync(new URL('../../components/SettingsView/AutomaticUpdatesRows.jsx', import.meta.url), 'utf8')
  assert.match(src, /import \{ guardDismissTap \} from '\.\.\/\.\.\/lib\/popoverDismissTap\.js'/)
  assert.match(src, /useEffect\(\(\) => open \? guardDismissTap\(panelRef\.current\) : undefined, \[open\]\)/)
  assert.match(src, /ref=\{panelRef\}[^>]*popover="auto" role="dialog"/)
})

test('Updates keeps its short actions beside their text on a phone', () => {
  // The phone rule gives every other Settings action its own full-width line.
  const phone = pageCss.slice(pageCss.indexOf('/* One phone rule for the actions in Settings'))
  const rules = phone.slice(0, phone.indexOf('.settings-actions >')).match(/^  \.settings-item[^{\n]*/gm)
  assert.ok(rules.length >= 5)
  for (const rule of rules) assert.ok(rule.startsWith('  .settings-item:where(:not(.settings-list--compact *))'), rule)
  assert.match(pageCss, /\.settings-list--compact \.settings-item--icon-row \{ min-height: 54px; padding-block: 10px; \}/)
})

test('the Schedule panel floats over the page: centred on the Updates card, or a sheet on a phone', () => {
  const scheduleCss = readFileSync(new URL('../../components/SettingsView/AutomaticUpdates.css', import.meta.url), 'utf8')
  assert.match(scheduleCss, /\.platform-updates\s*\{[^}]*anchor-name:\s*--updates-card;/s)
  const wide = scheduleCss.match(/@media \(min-width: 521px\)\s*\{([\s\S]*?)\n\}\n@media/)?.[1] || ''
  assert.match(wide, /position-anchor:\s*--updates-card;\s*position-area:\s*center;/)
  const phone = scheduleCss.match(/@media \(max-width: 520px\)\s*\{([\s\S]*?)\n\}\n@media/)?.[1] || ''
  assert.match(phone, /inset:\s*auto 0 0 0;/)
  assert.match(phone, /::backdrop/)
  assert.doesNotMatch(phone, /position-area/)
})

test('every Settings layout scrolls its last rows clear of the device bottom bar', () => {
  // The shell draws edge-to-edge, so a fixed end gap leaves the last rows
  // under the navigation bar / home indicator. The narrow-pane container
  // query restates the padding, so check every `.settings` rule.
  const paddings = [...css.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/(?:^|\n)\s*\.settings\s*\{([^}]*)\}/g)]
    .map(([, body]) => body.match(/padding:[^;]*;/)?.[0])
    .filter(Boolean)
  assert.ok(paddings.length >= 2, 'expected the base and narrow-pane .settings paddings')
  for (const padding of paddings) {
    assert.match(padding, /var\(\s*--shell-bottom-inset,\s*env\(safe-area-inset-bottom,\s*0px\)\s*\)/)
  }
})

test('the Updates row keeps its status readable on a phone: actions wrap and stack', () => {
  // The status keeps a readable width beside the actions; two actions or a
  // long label move under it instead of squeezing it to a few letters.
  assert.match(updateCss, /\.platform-updates__row \{ flex-wrap: wrap;/)
  assert.match(updateCss, /\.platform-updates__row > \.settings-item__body \{ flex: 1 1 160px; \}/)
  assert.match(updateCss, /\.platform-updates \.platform-updates__actions \{ flex: 0 1 auto; min-width: 0; flex-wrap: wrap;/)
  assert.match(updateCss, /@container settings \(max-width: 300px\) \{[\s\S]*?\.platform-updates \.platform-updates__row \{ flex-direction: column;/)
})

test('effort stops on touch: 44 px tall areas that meet halfway and do not grow with the selected dot', () => {
  const stepperCss = readFileSync(new URL('../../components/ui/EffortStepper.css', import.meta.url), 'utf8')
  const stepper = readFileSync(new URL('../../components/ui/EffortStepper.jsx', import.meta.url), 'utf8')
  const touch = stepperCss.match(/@media \(pointer: coarse\) \{[\s\S]*?\n\}/)?.[0] || ''
  assert.match(touch, /\.effort-stepper__track \{ container-type: inline-size; \}/)
  assert.match(touch, /--effort-reach: min\(22px, \(100cqi - 13px\) \/ \(2 \* max\(1, var\(--effort-stops, 2\) - 1\)\)\)/,
    'each area reaches halfway to its neighbour, so two areas never overlap')
  assert.match(touch, /top: -17px;\s*bottom: -17px;/)
  assert.doesNotMatch(touch, /inset: -15px/, 'a square area overlaps the next stop')
  assert.match(touch, /\.effort-stepper__stop--on::after \{ transform: scale\(calc\(1 \/ 1\.3\)\); \}/,
    'the selected dot grows, its touch area does not')
  assert.match(touch, /\.effort-stepper__stop \{ transition: background 0\.15s, border-color 0\.15s; \}/,
    'on touch the scale does not animate, so the area never moves under a quick second tap')
  assert.match(stepper, /style=\{\{ '--effort-stops': efforts\.length \}\}/)
})

test('Settings opens without moving: providers load into rows of their final size', () => {
  // A loading notice and late usage bars used to grow the list twice and push
  // every section below it down. The placeholder rows are the real row boxes.
  const usage = readFileSync(new URL('../../components/SettingsView/ProviderUsage.jsx', import.meta.url), 'utf8')
  assert.doesNotMatch(view, /Loading providers…<\/div>/)
  assert.match(view, /<ProviderRowsSkeleton\s+providers=\{effectiveBackgroundDraft\.map/)
  assert.match(view, /className="settings-bg-row settings-bg-row--reordering settings-bg-row--skeleton"/)
  assert.match(view, /usagePending=\{!!usageQueries\[row\.provider\]\?\.isPending\}/)
  assert.match(usage, /if \(!usage && pending\)[\s\S]*settings-meter--pending/)
  assert.match(css, /\.settings-skeleton__text \{[^}]*display: inline-block/)
})
