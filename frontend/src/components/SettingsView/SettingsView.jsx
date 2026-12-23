import { useState, useEffect, useCallback, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Alert } from '@openai/apps-sdk-ui/components/Alert'
import { ArrowLeft, ColorTheme, Credits, Desktop, Folder, Key, Moon, Sun } from '@openai/apps-sdk-ui/components/Icon'
import GripVertical from 'lucide-react/dist/esm/icons/grip-vertical.mjs'
import { api, clearQueryCache, clearToken, isSharedBrowserAuth } from '../../api/client.js'
import { authQueries, modelQueries, settingsQueries, themeQueries } from '../../hooks/queries.js'
import { catalogDefault, catalogProviders, selectedCatalogModel } from '../../lib/modelCatalog.js'
import { settleBackgroundAgentSave } from '../../lib/backgroundAgentSave.js'
import { connectedProvidersFirst, disablesLastConnectedProvider, moveConnectedProvider, rowsAfterConnect } from '../../lib/backgroundProviderOrder.js'
import { clearExplicitOwnerSession } from '../../lib/explicitLogout.js'
import { forgetNativePush } from '../../lib/nativePush.js'
import { stopLocationForSignOut } from '../../lib/nativeLocation.js'
import { handOffExplicitSignOut } from '../../lib/nativeSession.js'
import { stopShellInstallPassPreparation } from '../../lib/shellInstallPass.js'
import { rememberSettingsPage } from '../../lib/navigationPersistence.js'
import { captureLayoutSpace, clientLengthToLayout } from '../../lib/layoutSpace.js'
import {
  PROVIDER_AVAILABILITY_PHASE,
  resolveProviderAvailability,
} from '../../lib/providerAvailability.js'
import * as themeService from '../../lib/themeService.js'
import ProviderAuth from '../ProviderAuth/ProviderAuth.jsx'
import CodexAuth from '../ProviderAuth/CodexAuth.jsx'
import GeminiConnection, { geminiConnectionDetails } from '../ProviderAuth/GeminiConnection.jsx'
import ProviderConnection from '../ProviderAuth/ProviderConnection.jsx'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import PlatformUpdates from './PlatformUpdates.jsx'
import ProviderUsage, { UsageMeter } from './ProviderUsage.jsx'
import ProviderPage, { backgroundModelEffort } from './ProviderPage.jsx'
import GithubConnection from './GithubConnection.jsx'
import GoogleConnection from './GoogleConnection.jsx'
import KeysSummary, { KeyPage, KeyPageSubtitle, KeysGate, KeysPage } from './KeysSection.jsx'
import SharedFoldersSummary from './SharedFoldersSummary.jsx'
import SidebarSettings from './SidebarSettings.jsx'
import AgentEditModeRow from './AgentEditModeRow.jsx'
import AccountCredits from './AccountCredits.jsx'
import { useWallet } from './useWallet.js'
import SharedFoldersPage from './SharedFoldersPage.jsx'
import CustomizationPage from './CustomizationPage.jsx'
import { useSettingsFocus } from './useSettingsFocus.js'
import MobiusAccountPage, { MobiusModelAccess } from './MobiusAccountPage.jsx'
import { useMobiusAccountSummary } from '../../hooks/mobiusAccountQueries.js'
import { formatPlanName, rowUsage, signInExpiryNotice } from './providerUsage.js'
import { PROVIDER_INFO, PROVIDER_ORDER, providerInfoFor, providerOrderFor } from '../ChatView/providerRegistry.jsx'
import { saveThemeThenRefreshStatusBar } from '../../lib/statusBarThemeReload.js'
import Button from '../ui/Button.jsx'
import '../ui/StatusDot.css'
import '../ui/ModelSheet.css'
import './settingsButtons.css'
import './SettingsView.css'
import './SettingsPage.css'

const MobiusLogo = PROVIDER_INFO.mobius?.Logo
// The detail pages that are not providers; every other detailPage value is a provider id.
const SHARED_FOLDERS_PAGE = 'shared-folders'
const CUSTOMIZATION_PAGE = 'customization'
// The key list; each key's page (`key:<name>`, '' for a new key) returns here.
const KEYS_PAGE = 'keys'
const MOBIUS_ACCOUNT_PAGE = 'mobius-account'
// Opened from the account page; its back arrow returns there.
const CREDITS_PAGE = 'credits'

const PROVIDER_CHOICES = [
  { id: 'mobius', label: 'Möbius' },
  { id: 'claude', label: 'Claude Code' },
  { id: 'codex', label: 'OpenAI Codex' },
  { id: 'gemini', label: 'Google Gemini' },
]
const DEFAULT_BACKGROUND_MODELS = {
  claude: 'claude-opus-4-8',
  codex: 'gpt-5.6-terra',
}

export function modelsForProvider(registry, provider) {
  if (!provider) return []
  const providerRows = catalogProviders(registry)?.[provider]
  const rows = Array.isArray(providerRows) ? providerRows : null
  if (!rows?.length) return []
  return rows.map((m) => ({
    id: m.id,
    label: m.label || m.id,
    available: m.available,
    effort_levels: m.effort_levels,
    default_effort: m.default_effort,
  }))
}

// The effort a freshly selected background model should take: honour the
// model's own declared default against its effort scale, not a synthetic
// provider "medium". A model that takes no effort resolves to '' so nothing
// is persisted, and an unavailable catalogue falls back to the provider scale.
function defaultBackgroundEffort(provider, catalog, modelId) {
  const efforts = PROVIDER_INFO[provider]?.efforts || []
  const model = modelsForProvider(catalog, provider).find((m) => m.id === modelId)
  return backgroundModelEffort(efforts, model, undefined) || ''
}

function defaultBackgroundModel(provider, catalog) {
  return provider === 'mobius'
    ? catalogDefault(catalog, provider)
    : (DEFAULT_BACKGROUND_MODELS[provider] || '')
}

function isKnownProvider(provider) {
  return PROVIDER_CHOICES.some(p => p.id === provider) || /^app-\d+$/.test(provider || '')
}

function providerFromSettings(settings) {
  return isKnownProvider(settings?.provider) ? settings.provider : 'claude'
}


export function normalizeBackgroundAgents(backgroundAgents, defaultProvider = 'claude', catalog = null) {
  const rows = []
  const seen = new Set()
  const resolvedDefaultProvider = isKnownProvider(defaultProvider)
    ? defaultProvider
    : 'claude'

  const addChoice = (choice, enabledDefault) => {
    const provider = isKnownProvider(choice?.provider) ? choice.provider : null
    if (!provider || seen.has(provider)) return
    const model = choice?.model || defaultBackgroundModel(provider, catalog)
    rows.push({
      provider,
      model,
      effort: choice?.effort || defaultBackgroundEffort(provider, catalog, model),
      enabled: Object.prototype.hasOwnProperty.call(choice || {}, 'enabled')
        ? choice.enabled !== false
        : enabledDefault,
    })
    seen.add(provider)
  }

  if (Array.isArray(backgroundAgents?.providers)) {
    backgroundAgents.providers.forEach((choice) => addChoice(choice, true))
  }

  if (!rows.length) addChoice({ provider: resolvedDefaultProvider }, true)
  PROVIDER_ORDER.forEach((provider) => addChoice({ provider }, false))
  if (!rows.some(row => row.enabled)) rows[0].enabled = true
  return rows
}

// Why a provider that cannot run is unavailable: the owner turned it off (its
// status reports `available: false`, whatever its sign-in state), or it still
// needs connecting or, for Möbius, signing in.
function providerOffLabel(provider, status) {
  if (status?.available === false) return 'Turned off'
  return provider === 'mobius' ? 'Not signed in' : 'Not connected'
}

function BackgroundProviderRow({
  row,
  defaultModel,
  status,
  providerInfo,
  index,
  models,
  usage,
  usagePending = false,
  dragging,
  dropTarget,
  dragStyle,
  rowRef,
  onMove,
  onReorderStart,
  configuredProviders,
  connectPrompt,
  signInNotice,
  onOpen,
}) {
  const info = providerInfo || providerInfoFor(row.provider)
  const Logo = info?.Logo
  const label = info?.label || row.provider
  const configured = configuredProviders.has(row.provider)
  const offLabel = configured ? '' : providerOffLabel(row.provider, status)
  const enabled = configured && row.enabled !== false
  const selectedModel = enabled
    ? (row.model || defaultModel)
    : ''
  const selectedRow = models.find((m) => m.id === selectedModel)
  const modelLabel = enabled
    ? (selectedRow?.label || selectedModel || 'Choose model')
    : 'None'
  return (
    <div
      ref={rowRef}
      className={
        'settings-bg-row'
        + (configured ? ' settings-bg-row--reordering' : '')
        + (enabled ? '' : ' settings-bg-row--off')
        + (configured ? '' : ' settings-bg-row--disconnected')
        + (dragging ? ' settings-bg-row--dragging' : '')
        + (dropTarget ? ' settings-bg-row--drop-target' : '')
      }
      style={dragStyle}
      aria-label={configured ? `${label} background priority ${index + 1}` : `${label}, ${offLabel.toLowerCase()}`}
    >
      {configured && (
        <button
          type="button"
          className="settings-bg-row__drag-handle"
          aria-label={`Move ${label} background priority`}
          onPointerDown={(event) => {
            if (event.button !== undefined && event.button !== 0) return
            event.preventDefault()
            event.stopPropagation()
            onReorderStart(index, {
              clientY: event.clientY,
              pointerId: event.pointerId,
              captureNode: event.currentTarget,
            })
          }}
          onClick={(event) => event.preventDefault()}
          onKeyDown={(event) => {
            if (event.key === 'ArrowUp') {
              event.preventDefault()
              onMove(-1)
            } else if (event.key === 'ArrowDown') {
              event.preventDefault()
              onMove(1)
            }
          }}
        >
          {/* The SDK has no drag/reorder glyph; DotsVertical is a menu action. */}
          <GripVertical size={18} strokeWidth={2} aria-hidden="true" />
        </button>
      )}
      <div className="settings-bg-row__body">
        {/* The row opens the provider's own page, so it carries no arrow:
            arrows in Settings mean "expands here". */}
        <button
          type="button"
          className="settings-provider-summary"
          onClick={onOpen}
          aria-label={`${label} provider settings`}
        >
          <span className="settings-provider-summary__icon">{Logo ? <Logo /> : (row.provider[0] || '?').toUpperCase()}</span>
          <span className="settings-provider-summary__copy">
            <span>{label}</span>
            {configured && signInNotice
              ? <small className="settings-provider-summary__notice">{signInNotice.label}</small>
              : <small>{configured ? `Background: ${modelLabel}` : offLabel}</small>}
          </span>
          {configured
            ? <UsageMeter usage={usage} pending={usagePending} />
            : status?.available !== false && connectPrompt && <Button as="span" variant="outline" size="sm" className="settings-item__cta">{connectPrompt}</Button>}
        </button>
      </div>
    </div>
  )
}

// Usage readings exist for these providers; their placeholder rows reserve the
// bar so the list keeps its height when the real rows and figures arrive.
const USAGE_PROVIDERS = new Set(['claude', 'codex', 'mobius'])

/** The provider list's shape while it loads: same rows, no text yet.
 * `connected` is the set of connected providers once known (null before): a
 * provider known to be unconnected gets no usage bar, as its loaded row has none. */
export function ProviderRowsSkeleton({ providers, connected = null }) {
  const rows = providers.length ? providers : ['claude', 'codex', 'mobius', 'gemini']
  return (
    <>
      {/* Outside the list: its first row draws the card's rounded top. */}
      <span className="settings-sr-only" role="status">Loading providers…</span>
      <div className="settings-list settings-bg-list" aria-hidden="true">
        {rows.map(provider => (
          <div key={provider} className="settings-bg-row settings-bg-row--reordering settings-bg-row--skeleton">
            <span className="settings-bg-row__drag-spacer" />
            <div className="settings-bg-row__body">
              <span className="settings-provider-summary">
                <span className="settings-provider-summary__icon settings-skeleton" />
                <span className="settings-provider-summary__copy">
                  <span><span className="settings-skeleton settings-skeleton__text" style={{ width: '32%' }} /></span>
                  <small><span className="settings-skeleton settings-skeleton__text" style={{ width: '52%' }} /></small>
                </span>
                {USAGE_PROVIDERS.has(provider) && (connected?.has(provider) ?? true) && <UsageMeter usage={null} pending />}
              </span>
            </div>
          </div>
        ))}
      </div>
    </>
  )
}

function SettingsSubhead({ title, mark, round = false, subtitle, onBack, backLabel = 'Back to Settings' }) {
  return (
    <header className="settings-subhead">
      <button type="button" className="settings-subhead__back" aria-label={backLabel} onClick={onBack}>
        <ArrowLeft width={18} height={18} aria-hidden="true" />
      </button>
      {mark && <span className={`settings-subhead__mark${round ? ' settings-subhead__mark--round' : ''}`} aria-hidden="true">{mark}</span>}
      <div className="settings-subhead__copy">
        <h1 className="settings-subhead__title">{title}</h1>
        {subtitle && <div className="settings-subhead__sub">{subtitle}</div>}
      </div>
    </header>
  )
}

export default function SettingsView({
  onThemeChange,
  onOpenChat,
  onStartChat,
  focusTarget = null,
  active = true,
  refreshToken = 0,
  onLeaveSharedAccess = null,
  onStatusBarThemeReload = null,
}) {
  const settingsBoundaryRef = useRef(null)
  const queryClient = useQueryClient()
  const settingsQuery = settingsQueries.owner.useQuery()
  const providerStatusQuery = authQueries.provider.statuses.useQuery()
  // /api/theme's mode is the mode of the palette the server paints: dark
  // whenever the default theme paints (reset, removed or unreadable
  // theme.css), whatever an earlier switch saved in theme-mode.
  const paintedMode = themeQueries.useQuery().data?.mode
  const mobiusAccount = useMobiusAccountSummary()
  // The owner's own accounts (Möbius with its model credit, and GitHub) are
  // never shown to a shared-browser guest, and their reads never run.
  const showOwnerAccounts = !isSharedBrowserAuth()
  const [themeMode, setThemeMode] = useState(() => (
    typeof document !== 'undefined'
    && document.documentElement.getAttribute('data-theme') === 'light'
      ? 'light'
      : 'dark'
  ))
  const [themeSwitching, setThemeSwitching] = useState(false)
  // Bumped when a provider connects or disconnects, so its connection panel
  // starts again from its summary instead of a finished sign-in flow.
  const [connectionEpoch, setConnectionEpoch] = useState(0)
  // Surface failures from the dark-mode toggle: a failed theme
  // persist would otherwise bounce the knob without telling the user
  // why.
  const [themeError, setThemeError] = useState('')
  const [signOutConfirm, setSignOutConfirm] = useState(false)
  const [signingOut, setSigningOut] = useState(false)
  const [githubAccountOpen, setGithubAccountOpen] = useState(false)
  const [googleAccountOpen, setGoogleAccountOpen] = useState(false)
  // null shows the overview; a provider id shows that provider's page, and
  // `key:<name>` a vault key's page (`key:` alone adds a key). A page is one
  // Back-stack entry, so the phone's back gesture returns to Settings.
  const [detailPage, setDetailPage] = useState(null)
  const keyPage = typeof detailPage === 'string' && detailPage.startsWith('key:') ? detailPage.slice(4) : null
  const sharedFoldersOpen = detailPage === SHARED_FOLDERS_PAGE
  const customizationOpen = detailPage === CUSTOMIZATION_PAGE
  const mobiusAccountOpen = detailPage === MOBIUS_ACCOUNT_PAGE
  const creditsOpen = detailPage === CREDITS_PAGE
  const keysOpen = detailPage === KEYS_PAGE
  const selectedProvider = keyPage !== null || keysOpen || sharedFoldersOpen || mobiusAccountOpen || creditsOpen ? null : detailPage
  // One wallet for the account page's Credits row and the Credits page: read
  // once per visit, and a checkout keeps being watched across the two pages.
  const wallet = useWallet({ queryClient, active: active && showOwnerAccounts && (mobiusAccountOpen || creditsOpen) })
  const { open: openDetailHistory, close: closeDetailHistory } = useHistoryDismiss(() => setDetailPage(null))
  useEffect(() => {
    if (active) rememberSettingsPage(detailPage)
  }, [active, detailPage])

  useEffect(() => {
    // Mirror the full query value so a cache invalidation that
    // resolves to 'dark' actually updates the selected option. The earlier
    // light-only branch left the control stuck whenever data went
    // light → dark via refetch (e.g. another tab changed it, or a
    // failed persist's rollback landed via invalidation).
    if (paintedMode === undefined) return
    setThemeMode(paintedMode === 'light' ? 'light' : 'dark')
  }, [paintedMode])

  const providerAvailability = resolveProviderAvailability(providerStatusQuery)
  const configuredProviders = providerAvailability.configuredProviders
  const codexAuthenticated = configuredProviders.has('codex')
  const geminiAuthenticated = configuredProviders.has('gemini')
  // Live-probed CLI versions (null when the CLI isn't installed or
  // didn't respond). Read-only — updates happen via the agent, not here.
  const claudeVersion = settingsQuery.data?.claude_version
  const codexVersion = settingsQuery.data?.codex_version
  const claudeAuthenticated = configuredProviders.has('claude')
  // Three-state gate for the AI-providers section, in priority order:
  //
  //   READY   — at least the cached data is present (data !== undefined).
  //             Both queries are persisted to IndexedDB and hydrate
  //             before the network round-trip (see queryClient.js), so on
  //             a re-open we paint from disk instantly and let the
  //             background revalidation update the rows only if something
  //             changed. This is why we gate on `data`, not `isFetched`:
  //             `isFetched` is still false on this mount even when the
  //             cache already holds a value, and gating on it reintroduced
  //             the open-time flash this fix removes.
  //   ERROR   — no data at all AND the fetch failed. A first-ever open
  //             with no persisted cache that errors must say so, not
  //             render the section blank with no indication.
  //   LOADING — no data yet and no error: the initial in-flight fetch.
  const providerReady = settingsQuery.data !== undefined
    && providerAvailability.phase === PROVIDER_AVAILABILITY_PHASE.READY
  // A connected sign-in near its end, for the overview row and the provider page.
  const signInNoticeFor = provider => (
    configuredProviders.has(provider)
      ? signInExpiryNotice(providerStatusQuery.data?.[provider]?.login_expires_at)
      : null
  )
  // The overview shows each connected provider's allowance on its row, so
  // usage is read for every connected provider while Settings is open; a
  // provider page reads only its own. The server coalesces these probes.
  const usageWanted = provider => (
    active && providerReady && configuredProviders.has(provider)
    && (!detailPage || selectedProvider === provider)
  )
  const codexUsageQuery = settingsQueries.providerUsage.useQuery('codex', {
    enabled: usageWanted('codex'),
  })
  const [codexRedeem, setCodexRedeem] = useState({ busy: false, result: null })
  const handleRedeemCodexReset = useCallback(async (creditId = null) => {
    setCodexRedeem({ busy: true, result: null })
    try {
      const res = await api.settings.redeemCodexReset(creditId)
      if (!res.ok) throw new Error('redeem failed')
      const data = await res.json()
      setCodexRedeem({ busy: false, result: { outcome: data?.outcome } })
      // Refetch so the window fills and the banked count both reflect the redeem.
      settingsQueries.providerUsage.invalidate(queryClient, 'codex')
    } catch {
      setCodexRedeem({ busy: false, result: { error: true } })
    }
  }, [queryClient])
  const claudeUsageQuery = settingsQueries.providerUsage.useQuery('claude', {
    enabled: usageWanted('claude'),
  })
  const mobiusUsageQuery = settingsQueries.providerUsage.useQuery('mobius', {
    enabled: usageWanted('mobius'),
  })
  const usageQueries = { claude: claudeUsageQuery, codex: codexUsageQuery, mobius: mobiusUsageQuery }
  const [claudeExtraUsage, setClaudeExtraUsage] = useState({ busy: false, result: null })
  const [claudeResetRedeem, setClaudeResetRedeem] = useState({ busy: false, result: null })
  const handleRedeemClaudeReset = useCallback(async (creditId, expectedResetsLeft) => {
    setClaudeResetRedeem({ busy: true, result: null })
    try {
      const res = await api.settings.redeemClaudeReset(creditId, expectedResetsLeft)
      if (res.status === 409) {
        setClaudeResetRedeem({ busy: false, result: { outcome: 'offer_changed' } })
        settingsQueries.providerUsage.invalidate(queryClient, 'claude')
        return
      }
      if (!res.ok) throw new Error('Claude reset redeem failed')
      const data = await res.json()
      setClaudeResetRedeem({ busy: false, result: { outcome: data?.outcome } })
      settingsQueries.providerUsage.invalidate(queryClient, 'claude')
    } catch {
      setClaudeResetRedeem({ busy: false, result: { error: true } })
    }
  }, [queryClient])
  const handleClaudeExtraUsage = useCallback(async (enabled, expectedEnabled) => {
    setClaudeExtraUsage({ busy: true, result: null })
    try {
      const res = await api.settings.setClaudeExtraUsage(enabled, expectedEnabled)
      if (!res.ok) throw new Error('Claude extra usage update failed')
      const snapshot = await res.json()
      queryClient.setQueryData(
        settingsQueries.providerUsage.keyFor('claude'),
        snapshot,
      )
      setClaudeExtraUsage({ busy: false, result: { enabled } })
      settingsQueries.providerUsage.invalidate(queryClient, 'claude')
    } catch {
      setClaudeExtraUsage({ busy: false, result: { error: true } })
    }
  }, [queryClient])
  // Registry and provider/settings probes are independent. Starting them
  // together avoids an unnecessary request waterfall on a first open.
  const modelRegistryQuery = modelQueries.registry.useQuery()
  const modelProviderOrder = providerOrderFor(modelRegistryQuery.data)
  const modelProviderInfo = Object.fromEntries(modelProviderOrder.map(id => [
    id, providerInfoFor(id, providerStatusQuery.data),
  ]))
  const providerError =
    !providerReady && (settingsQuery.isError || providerStatusQuery.isError)
  const providerErrorMsg =
    settingsQuery.error?.message || providerStatusQuery.error?.message ||
    'Could not load provider settings.'
  const retryProviders = useCallback(() => {
    settingsQuery.refetch()
    providerStatusQuery.refetch()
  }, [settingsQuery, providerStatusQuery])
  const [backgroundDraft, setBackgroundDraft] = useState(null)
  const backgroundDraftRef = useRef(null)
  const [backgroundError, setBackgroundError] = useState('')
  const backgroundSaveReqRef = useRef(0)
  const backgroundSaveChainRef = useRef(Promise.resolve())
  const [backgroundDrag, setBackgroundDrag] = useState(null)
  const [backgroundCommitting, setBackgroundCommitting] = useState(false)
  const backgroundDragRef = useRef(null)
  const backgroundCommitRafRef = useRef(null)
  const backgroundRowRefs = useRef([])
  // Latest finger Y during a drag. Updated imperatively on every
  // pointermove so the held row can follow the pointer 1:1 without a
  // React re-render per frame; render reads it for the same transform.
  const backgroundPointerYRef = useRef(0)
  const setupFocusRefs = useRef({})
  const [attentionSection, setAttentionSection] = useState('')
  const configuredProvidersRef = useRef(configuredProviders)
  const authProvidersAtStartRef = useRef(null)
  configuredProvidersRef.current = configuredProviders

  const setSetupFocusRef = useCallback((section, node) => {
    setupFocusRefs.current[section] = node
  }, [])

  useEffect(() => {
    if (!settingsQuery.data) return
    const next = normalizeBackgroundAgents(
      settingsQuery.data.background_agents,
      providerFromSettings(settingsQuery.data),
      modelRegistryQuery.data,
    )
    backgroundDraftRef.current = next
    setBackgroundDraft(next)
  }, [settingsQuery.data])

  const openDetailPage = useCallback((page) => {
    if ((page === MOBIUS_ACCOUNT_PAGE || page === CREDITS_PAGE) && !showOwnerAccounts) return
    // Remember who was connected when the page opened, so a provider that
    // connects from its page gets the curated first-connection defaults.
    authProvidersAtStartRef.current = new Set(configuredProvidersRef.current)
    setDetailPage(page)
    openDetailHistory()
    settingsBoundaryRef.current?.scrollTo({ top: 0 })
  }, [openDetailHistory, showOwnerAccounts])
  const closeDetailPage = closeDetailHistory
  // Settings requests (deep links, focus) arrive as a page id or null.
  const navigateDetail = useCallback((page) => {
    if (page) openDetailPage(page)
    else closeDetailPage()
  }, [openDetailPage, closeDetailPage])

  // Display order only: connected providers lead, disconnected ones sit below
  // outside the reorderable priority. Row indexes below are display positions.
  const effectiveBackgroundDraft = connectedProvidersFirst(backgroundDraft ||
    normalizeBackgroundAgents(
      settingsQuery.data?.background_agents,
      providerFromSettings(settingsQuery.data),
      modelRegistryQuery.data,
    ), configuredProviders)

  // Every request that sends the owner to one connected account (an app's
  // "Connect Google", an agent's open) lands on it open, ready to set up, even
  // when an earlier request's highlight is still showing.
  const openArrivedAccount = useCallback((section) => {
    if (section === 'github') setGithubAccountOpen(true)
    else if (section === 'google') setGoogleAccountOpen(true)
  }, [])

  useSettingsFocus({
    focusTarget,
    providerReady,
    providersFailed: providerError,
    // Chat models open on the provider that leads background work.
    modelsProvider: effectiveBackgroundDraft.find(row => configuredProviders.has(row.provider))?.provider || null,
    detailPage,
    setDetailPage: navigateDetail,
    setupFocusRefs,
    setAttentionSection,
    onArrive: openArrivedAccount,
  })

  const providerModels = useCallback(
    (provider) => modelsForProvider(modelRegistryQuery.data, provider),
    [modelRegistryQuery.data],
  )

  const persistBackgroundAgents = useCallback((draft, companionSettings = {}) => {
    const rows = Array.isArray(draft) ? draft : []
    const enabled = rows.filter(row => row.enabled !== false)
    if (!enabled.length) {
      setBackgroundError('Some services are now disabled.')
      return Promise.resolve(false)
    }
    const reqId = ++backgroundSaveReqRef.current
    const isCompanionSave = Object.keys(companionSettings).length > 0
    setBackgroundError('')
    const save = backgroundSaveChainRef.current.catch(() => {}).then(async () => {
      try {
        const toChoice = (row, includeEnabled = false) => {
          const isEnabled = row.enabled !== false
          const choice = {
            provider: row.provider,
            model: isEnabled ? (
              selectedCatalogModel(
                modelRegistryQuery.data,
                row.provider,
                row.model || defaultBackgroundModel(row.provider, modelRegistryQuery.data),
              ) || null
            ) : null,
            effort: isEnabled ? (row.effort || null) : null,
          }
          if (includeEnabled) choice.enabled = isEnabled
          return choice
        }
        const payload = {
          providers: rows.map(row => toChoice(row, true)),
        }
        // A first provider connection also establishes the interactive default.
        // Keep that transition in one settings write so disk failure cannot
        // persist one half while the UI reports the whole setup as complete.
        const res = await api.settings.save({
          ...companionSettings,
          background_agents: payload,
        })
        const { stale } = await settleBackgroundAgentSave(
          res,
          () => reqId !== backgroundSaveReqRef.current,
        )
        if (stale) return true
        settingsQueries.owner.invalidate(queryClient)
        return true
      } catch (err) {
        if (reqId === backgroundSaveReqRef.current || isCompanionSave) {
          setBackgroundError(err.message || 'Could not save background agents.')
        }
        return false
      }
    })
    backgroundSaveChainRef.current = save
    return save
  }, [queryClient, modelRegistryQuery.data])

  // The draft is the owner's saved order. Connected-first grouping is applied
  // only when rendering (see effectiveBackgroundDraft), never persisted.
  const updateBackgroundDraft = useCallback((updater) => {
    const current = backgroundDraftRef.current ||
      normalizeBackgroundAgents(
        settingsQuery.data?.background_agents,
        providerFromSettings(settingsQuery.data),
        modelRegistryQuery.data,
      )
    const next = typeof updater === 'function' ? updater(current) : updater
    if (disablesLastConnectedProvider(current, next, configuredProvidersRef.current)) {
      setBackgroundError('Keep at least one connected background provider active.')
      return
    }
    backgroundDraftRef.current = next
    setBackgroundDraft(next)
    persistBackgroundAgents(next)
  }, [persistBackgroundAgents, settingsQuery.data, modelRegistryQuery.data])

  const setBackgroundProviderChoice = useCallback((provider, patch) => {
    updateBackgroundDraft((current) => current.map((row) => {
      if (row.provider !== provider) return row
      return { ...row, ...patch }
    }))
  }, [updateBackgroundDraft])

  // Indexes are display positions within the connected group.
  const moveBackgroundProvider = useCallback((fromIndex, toIndex) => {
    const current = backgroundDraftRef.current ||
      normalizeBackgroundAgents(
        settingsQuery.data?.background_agents,
        providerFromSettings(settingsQuery.data),
        modelRegistryQuery.data,
      )
    const next = moveConnectedProvider(current, fromIndex, toIndex, configuredProvidersRef.current)
    if (next) updateBackgroundDraft(next)
  }, [settingsQuery.data, modelRegistryQuery.data, updateBackgroundDraft])

  useEffect(() => {
    backgroundDragRef.current = backgroundDrag
  }, [backgroundDrag])

  const beginBackgroundCommit = useCallback(() => {
    if (backgroundCommitRafRef.current) {
      window.cancelAnimationFrame(backgroundCommitRafRef.current)
      backgroundCommitRafRef.current = null
    }
    setBackgroundCommitting(true)
    backgroundCommitRafRef.current = window.requestAnimationFrame(() => {
      backgroundCommitRafRef.current = window.requestAnimationFrame(() => {
        backgroundCommitRafRef.current = null
        setBackgroundCommitting(false)
      })
    })
  }, [])

  const backgroundIndexFromY = useCallback((pointerY, rows) => {
    if (!rows.length) return 0
    // Partition by the MIDPOINT between adjacent slot centers, not the
    // centers themselves: the dragged row's projected center starts on its
    // own slot center, so a center-based test would flip to the next slot
    // on the very first pixel of travel (and snap a full row on release).
    // Midpoints mean "drag past halfway to swap" — a tiny nudge eases back.
    for (let index = 0; index < rows.length - 1; index++) {
      const boundary = (rows[index].center + rows[index + 1].center) / 2
      if (pointerY < boundary) return index
    }
    return rows.length - 1
  }, [])

  // Called by a row once its press-and-hold elapses. `pointer` carries
  // the captured hold position/id (the original pointerdown event is
  // long gone by the time the hold timer fires).
  const startBackgroundReorder = useCallback((index, pointer) => {
    const current = backgroundDraftRef.current || []
    const connectedCount = current.filter(row => configuredProvidersRef.current.has(row.provider)).length
    if (index >= connectedCount) return
    const node = backgroundRowRefs.current[index] || pointer?.node
    if (!node) return
    const layoutSpace = captureLayoutSpace(node)
    const toLayoutY = clientY => clientLengthToLayout(
      clientY - layoutSpace.clientTop,
      layoutSpace,
    )
    const rowRect = node.getBoundingClientRect()
    const rows = backgroundRowRefs.current.slice(0, connectedCount)
    const slots = rows.map((rowNode) => {
      if (!rowNode) return null
      const rect = rowNode.getBoundingClientRect()
      const top = toLayoutY(rect.top)
      const height = clientLengthToLayout(rect.height, layoutSpace)
      return {
        top,
        height,
        center: top + height / 2,
      }
    }).filter(Boolean)
    const captureNode = pointer?.captureNode || node
    try { captureNode.setPointerCapture?.(pointer?.pointerId) } catch { /* best-effort */ }
    const grabY = toLayoutY(
      typeof pointer?.clientY === 'number' ? pointer.clientY : rowRect.top,
    )
    backgroundPointerYRef.current = grabY
    const next = {
      fromIndex: index,
      toIndex: index,
      grabOffsetY: grabY - toLayoutY(rowRect.top),
      rowHeight: clientLengthToLayout(rowRect.height, layoutSpace),
      slots,
      layoutSpace,
    }
    setBackgroundDrag(next)
  }, [])

  const activeBackgroundDragFromIndex = backgroundDrag?.fromIndex ?? null
  useEffect(() => {
    if (activeBackgroundDragFromIndex === null) return undefined
    // Constant for the life of one drag — captured once so pointer
    // handlers never read stale React state.
    const start = backgroundDragRef.current
    if (!start) return undefined
    const { fromIndex, grabOffsetY, rowHeight, slots, layoutSpace } = start
    const originTop = slots[fromIndex]?.top ?? 0
    const minOffset = slots.length ? slots[0].top - originTop : 0
    const maxOffset = slots.length ? slots[slots.length - 1].top - originTop : 0
    const followOffset = (pointerY) => {
      const raw = pointerY - grabOffsetY - originTop
      return Math.max(minOffset, Math.min(maxOffset, raw))
    }
    const toLayoutY = clientY => clientLengthToLayout(
      clientY - layoutSpace.clientTop,
      layoutSpace,
    )

    const onPointerMove = (event) => {
      event.preventDefault()
      const current = backgroundDragRef.current
      if (!current) return
      const pointerY = toLayoutY(event.clientY)
      backgroundPointerYRef.current = pointerY
      // Move the held row imperatively so it tracks the finger 1:1
      // without re-rendering the whole panel every frame.
      const node = backgroundRowRefs.current[fromIndex]
      if (node) {
        node.style.transform = `translateY(${followOffset(pointerY)}px) scale(1.02)`
      }
      // Only re-render (to slide the other rows aside) when the target
      // slot actually changes.
      const dragCenterY = pointerY - grabOffsetY + rowHeight / 2
      const toIndex = backgroundIndexFromY(dragCenterY, slots)
      setBackgroundDrag((c) => (
        c && c.toIndex !== toIndex ? { ...c, toIndex } : c
      ))
    }

    const finish = (event) => {
      event.preventDefault()
      const current = backgroundDragRef.current
      if (!current) return
      const pointerY = toLayoutY(event.clientY)
      backgroundPointerYRef.current = pointerY
      const dragCenterY = pointerY - grabOffsetY + rowHeight / 2
      const toIndex = backgroundIndexFromY(dragCenterY, slots)
      // Commit synchronously on release. If the row didn't change slots,
      // just drop the drag and let the base CSS transition ease it back
      // into place; otherwise reorder under the no-transition "committing"
      // guard so the displaced rows don't flip-flash.
      if (toIndex === fromIndex) {
        setBackgroundDrag(null)
        return
      }
      beginBackgroundCommit()
      setBackgroundDrag(null)
      moveBackgroundProvider(fromIndex, toIndex)
    }

    const cancel = () => {
      setBackgroundDrag(null)
    }

    window.addEventListener('pointermove', onPointerMove, { passive: false })
    window.addEventListener('pointerup', finish, { passive: false })
    window.addEventListener('pointercancel', cancel)
    return () => {
      window.removeEventListener('pointermove', onPointerMove)
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', cancel)
    }
  }, [activeBackgroundDragFromIndex, backgroundIndexFromY, beginBackgroundCommit, moveBackgroundProvider])

  useEffect(() => () => {
    if (backgroundCommitRafRef.current) {
      window.cancelAnimationFrame(backgroundCommitRafRef.current)
      backgroundCommitRafRef.current = null
    }
  }, [])

  const toggleGithub = useCallback(() => {
    setGithubAccountOpen(value => !value)
  }, [])
  const expandGithub = useCallback(() => setGithubAccountOpen(true), [])
  const toggleGoogle = useCallback(() => setGoogleAccountOpen(value => !value), [])
  const expandGoogle = useCallback(() => setGoogleAccountOpen(true), [])
  const onProviderConnected = useCallback(async (provider) => {
    const providersBefore = authProvidersAtStartRef.current || configuredProviders
    const newlyConnected = !providersBefore.has(provider)
    if (newlyConnected) {
      // Account linking may change the service catalogue. Do not persist a
      // retired hard-coded model when the connection establishes its default.
      let connectedCatalog = modelRegistryQuery.data
      if (provider === 'mobius' && !catalogDefault(connectedCatalog, provider)) {
        try {
          connectedCatalog = await queryClient.fetchQuery({
            ...modelQueries.registry.options(), staleTime: 0,
          })
        } catch {
          // An unavailable registry leaves the model unselected; the backend
          // owns execution fallback and the picker can retry discovery.
        }
      }
      const current = backgroundDraftRef.current || normalizeBackgroundAgents(
        settingsQuery.data?.background_agents,
        providerFromSettings(settingsQuery.data),
        connectedCatalog,
      )
      const connectedModel = defaultBackgroundModel(provider, connectedCatalog)
      const next = rowsAfterConnect(current, {
        ...(current.find(row => row.provider === provider) || { provider }),
        model: connectedModel,
        effort: defaultBackgroundEffort(provider, connectedCatalog, connectedModel),
      }, { first: providersBefore.size === 0 })
      backgroundDraftRef.current = next
      setBackgroundDraft(next)
      const saved = await persistBackgroundAgents(
        next,
        providersBefore.size === 0 ? { provider } : {},
      )
      // Authentication itself succeeded, but keep the panel and visible error
      // in place until its associated defaults are durably saved.
      if (!saved) return
    }
    authProvidersAtStartRef.current = null
    settingsQueries.owner.invalidate(queryClient)
    settingsQueries.providerUsage.invalidate(queryClient, provider)
    setConnectionEpoch(epoch => epoch + 1)
  }, [configuredProviders, persistBackgroundAgents, queryClient, settingsQuery.data, modelRegistryQuery.data])
  const onProviderDisconnected = useCallback((provider) => {
    // A later reconnect from this page counts as a first connection again.
    const remaining = new Set(configuredProvidersRef.current)
    remaining.delete(provider)
    authProvidersAtStartRef.current = remaining
    setConnectionEpoch(epoch => epoch + 1)
  }, [])
  const onClaudeAuthDone = useCallback(() => {
    onProviderConnected('claude')
  }, [onProviderConnected])
  const onCodexAuthDone = useCallback(() => {
    onProviderConnected('codex')
  }, [onProviderConnected])
  const onGeminiAuthDone = useCallback(() => {
    onProviderConnected('gemini')
  }, [onProviderConnected])

  async function toggleTheme() {
    if (themeSwitching) return

    // Derive the direction from what the user ACTUALLY SEES, not from
    // the optimistic `themeMode` state. `themeMode` mirrors
    // the /api/theme query's mode, which resolves async through the SW and
    // LAGS the painted theme; trusting it computed the toggle in the
    // wrong direction (e.g. after a dark→light toggle, a follow-up
    // light→dark would re-derive 'light' from the stale state and
    // hand applyThemeToDom the already-current CSS → no-op repaint,
    // leaving the UI stuck). getEffectiveTheme().mode reads
    // <html data-theme> — the authoritative value applyThemeToDom
    // last painted — so the direction is always relative to the
    // visible theme. Fall back to `themeMode` only at very early boot
    // before any theme has been applied (mode === null).
    const eff = themeService.getEffectiveTheme()
    const currentMode = eff?.mode === 'light' || eff?.mode === 'dark'
      ? eff.mode
      : themeMode

    // Do not flip the icon state ahead of the palette. toggleTheme seeds the
    // theme queries immediately before it applies the new CSS; the mirror
    // effect above then updates the icon in the same repaint sequence. The old
    // local optimistic flip made the control's outlines move first, followed
    // by the rest of Settings after query cancellation completed.
    setThemeSwitching(true)
    setThemeError('')

    // Delegate the full apply/persist/invalidate dance to
    // themeService — SettingsView keeps only error and busy state while the
    // theme query remains the visual source of truth for the icon.
    // catch-rollback. themeService.toggleTheme invalidates both
    // theme queries; AppCanvas's useEffect picks that up and
    // postMessages `moebius:frame-theme` to live iframes.
    // An installed iPhone app re-reads its status-bar colour only on load, so
    // after the save the helper runs the shell's controlled reload there. A
    // reload failure never reaches this catch or the theme rollback.
    try {
      await saveThemeThenRefreshStatusBar({
        save: () => themeService.toggleTheme(queryClient, currentMode, api),
        reload: onStatusBarThemeReload,
      })
    } catch (err) {
      setThemeMode(currentMode)
      setThemeError(
        err?.detail || 'Could not save theme. Check your connection and try again.',
      )
      // Force the mode query to resync with the server. Covers the
      // write-succeeded-but-response-lost case: refetching reads
      // authoritative state, the paintedMode mirror effect above picks it
      // up, and themeMode stops disagreeing with the visible theme.
      themeQueries.invalidate(queryClient)
      onThemeChange?.()  // reload original theme on error
    } finally {
      setThemeSwitching(false)
    }
  }

  async function signOut() {
    if (signingOut) return
    if (onLeaveSharedAccess) {
      await onLeaveSharedAccess()
      return
    }
    setSigningOut(true)
    let appTookOver = false
    try {
      await clearExplicitOwnerSession({
        stopInstallHandoffPreparation: stopShellInstallPassPreparation,
        revokeInstallHandoffs: () => api.auth.shellInstallPass.revoke(),
        forgetPushDevice: forgetNativePush,
        stopLocationTracking: stopLocationForSignOut,
        dropCredential: clearToken,
        clearOwnerCache: clearQueryCache,
      })
      // Only after the workspace sign-out is complete: the Möbius phone app
      // closes this page as soon as it is told.
      appTookOver = await handOffExplicitSignOut()
    } finally {
      if (!appTookOver) window.location.reload()
    }
  }

  useEffect(() => {
    backgroundRowRefs.current.length = effectiveBackgroundDraft.length
  }, [effectiveBackgroundDraft.length])
  const backgroundDragStyleForIndex = (index) => {
    if (!backgroundDrag) return undefined
    const slots = backgroundDrag.slots || []
    if (index === backgroundDrag.fromIndex) {
      const originSlot = slots[backgroundDrag.fromIndex]
      // The held row follows the finger 1:1. `transition:none` keeps it
      // pinned under the pointer with no easing lag; on release the style
      // is dropped and the base CSS transition eases it into its slot.
      const originTop = originSlot ? originSlot.top : 0
      const raw = (backgroundPointerYRef.current - backgroundDrag.grabOffsetY) - originTop
      const minOffset = slots.length ? slots[0].top - originTop : 0
      const maxOffset = slots.length ? slots[slots.length - 1].top - originTop : 0
      const offset = Math.max(minOffset, Math.min(maxOffset, raw))
      return {
        transform: `translateY(${offset}px) scale(1.02)`,
        zIndex: 3,
        transition: 'none',
      }
    }
    if (
      backgroundDrag.toIndex > backgroundDrag.fromIndex
      && index > backgroundDrag.fromIndex
      && index <= backgroundDrag.toIndex
    ) {
      const originSlot = slots[index]
      const targetSlot = slots[index - 1]
      const offset = originSlot && targetSlot ? targetSlot.top - originSlot.top : 0
      return { transform: `translateY(${offset}px)` }
    }
    if (
      backgroundDrag.toIndex < backgroundDrag.fromIndex
      && index >= backgroundDrag.toIndex
      && index < backgroundDrag.fromIndex
    ) {
      const originSlot = slots[index]
      const targetSlot = slots[index + 1]
      const offset = originSlot && targetSlot ? targetSlot.top - originSlot.top : 0
      return { transform: `translateY(${offset}px)` }
    }
    return undefined
  }
  const planLabels = {
    codex: codexUsageQuery.data?.plan_label || settingsQuery.data?.provider_plans?.codex || '',
    claude: claudeUsageQuery.data?.plan_label || settingsQuery.data?.provider_plans?.claude || '',
    mobius: mobiusUsageQuery.data?.plan_label || '',
  }
  const mobiusAccountMark = mobiusAccount.avatarUrl
    ? <img src={mobiusAccount.avatarUrl} alt="" />
    : mobiusAccount.avatarPending ? null : MobiusLogo && <MobiusLogo />
  const mobiusAccountLine = mobiusAccount.handle
    ? `@${mobiusAccount.handle}`
    : mobiusAccount.status === 'signed_out'
      ? 'Not signed in'
      : mobiusAccount.status === 'loading' ? 'Checking…' : 'Account and deployments'

  const appearanceToggle = (
    <button
      type="button"
      className="settings__appearance-toggle"
      role="switch"
      aria-label="Dark mode"
      aria-checked={themeMode === 'dark'}
      aria-busy={themeSwitching}
      disabled={themeSwitching}
      onClick={toggleTheme}
    >
      <span className={`settings__appearance-option${themeMode === 'light' ? ' settings__appearance-option--active' : ''}`} aria-hidden="true">
        <Sun width={17} height={17} />
      </span>
      <span className={`settings__appearance-option${themeMode === 'dark' ? ' settings__appearance-option--active' : ''}`} aria-hidden="true">
        <Moon width={17} height={17} />
      </span>
    </button>
  )

  let subhead = null
  let detailBody = null
  if (mobiusAccountOpen) {
    // The page's own Photo row shows the avatar, so the header carries the
    // Möbius mark and the account's state rather than a second copy of it.
    const accountState = mobiusAccount.status === 'linked'
      ? 'Linked to mobius.you'
      : mobiusAccount.status === 'managed'
        ? 'Managed by mobius.you'
        : mobiusAccount.status === 'signed_out'
          ? 'Not signed in'
          : mobiusAccount.status === 'loading' ? 'Checking…' : 'Account unavailable'
    subhead = (
      <SettingsSubhead
        title="Möbius"
        mark={MobiusLogo && <MobiusLogo />}
        subtitle={<span>{accountState}</span>}
        onBack={closeDetailPage}
      />
    )
    // Credits are the owner's money: a guest neither sees nor reads them.
    detailBody = (
      <MobiusAccountPage
        active={active}
        creditsSummary={wallet.summary}
        onOpenCredits={showOwnerAccounts ? () => openDetailPage(CREDITS_PAGE) : null}
        onOpenModels={() => openDetailPage('mobius')}
      />
    )
  } else if (creditsOpen) {
    subhead = (
      <SettingsSubhead
        title="Credits"
        mark={<Credits width={20} height={20} />}
        subtitle={<span>Balance and activity</span>}
        backLabel="Back to Möbius"
        onBack={() => openDetailPage(MOBIUS_ACCOUNT_PAGE)}
      />
    )
    detailBody = <AccountCredits wallet={wallet} />
  } else if (keysOpen) {
    subhead = <SettingsSubhead title="Keys" mark={<Key width={20} height={20} />} onBack={closeDetailPage} />
    detailBody = (
      <KeysGate>
        <KeysPage
          onOpenKey={(name) => openDetailPage(`key:${name}`)}
          onAddKey={() => openDetailPage('key:')}
          onOpenChat={onOpenChat}
        />
      </KeysGate>
    )
  } else if (keyPage !== null) {
    subhead = <SettingsSubhead title={keyPage || 'New key'} mark={<Key width={20} height={20} />} subtitle={<KeyPageSubtitle name={keyPage} />} backLabel="Back to Keys" onBack={() => openDetailPage(KEYS_PAGE)} />
    detailBody = (
      <KeysGate>
        <KeyPage
          name={keyPage}
          onOpenKey={(name) => openDetailPage(`key:${name}`)}
          onClose={() => openDetailPage(KEYS_PAGE)}
        />
      </KeysGate>
    )
  } else if (customizationOpen) {
    subhead = <SettingsSubhead title="Customization" mark={<ColorTheme width={20} height={20} />} onBack={closeDetailPage} />
    detailBody = <CustomizationPage appearanceToggle={appearanceToggle} />
  } else if (sharedFoldersOpen) {
    subhead = <SettingsSubhead title="Shared folders" mark={<Folder width={20} height={20} />} onBack={closeDetailPage} />
    detailBody = <SharedFoldersPage />
  } else if (selectedProvider) {
    const row = effectiveBackgroundDraft.find(candidate => candidate.provider === selectedProvider)
    const info = modelProviderInfo[selectedProvider] || providerInfoFor(selectedProvider)
    const Logo = info?.Logo
    const configured = configuredProviders.has(selectedProvider)
    const planName = configured ? formatPlanName(planLabels[selectedProvider]) : ''
    subhead = (
      <SettingsSubhead
        title={info?.label || selectedProvider}
        mark={Logo ? <Logo /> : (selectedProvider[0] || '?').toUpperCase()}
        subtitle={configured
          ? (planName ? <span>{planName}</span> : null)
          : <span className="settings-badge">{providerOffLabel(selectedProvider, providerStatusQuery.data?.[selectedProvider])}</span>}
        onBack={closeDetailPage}
      />
    )
    const usageQuery = usageQueries[selectedProvider]
    const usageExtras = selectedProvider === 'codex' ? {
      onRedeemReset: handleRedeemCodexReset,
      redeeming: codexRedeem.busy,
      redeemResult: codexRedeem.result,
    } : selectedProvider === 'claude' ? {
      onRedeemClaudeReset: handleRedeemClaudeReset,
      claudeResetRedeeming: claudeResetRedeem.busy,
      claudeResetResult: claudeResetRedeem.result,
      onToggleExtraUsage: handleClaudeExtraUsage,
      extraUsageBusy: claudeExtraUsage.busy,
      extraUsageResult: claudeExtraUsage.result,
    } : {}
    const connection = selectedProvider === 'codex' ? (
      <ProviderConnection key={connectionEpoch} provider="codex" name="OpenAI Codex" connected={codexAuthenticated} onDisconnected={() => onProviderDisconnected('codex')}>
        <CodexAuth onConnected={onCodexAuthDone} />
      </ProviderConnection>
    ) : selectedProvider === 'claude' ? (
      <ProviderConnection key={connectionEpoch} provider="claude" name="Claude Code" connected={claudeAuthenticated} onDisconnected={() => onProviderDisconnected('claude')}>
        <ProviderAuth authenticated={claudeAuthenticated} compact onDone={onClaudeAuthDone} />
      </ProviderConnection>
    ) : selectedProvider === 'gemini' ? (
      <GeminiConnection
        key={connectionEpoch}
        connected={geminiAuthenticated}
        onConnected={onGeminiAuthDone}
        onDisconnected={() => onProviderDisconnected('gemini')}
      />
    ) : null
    const version = selectedProvider === 'codex' ? codexVersion : selectedProvider === 'claude' ? claudeVersion : null
    // The Möbius account and its credit are the owner's: a guest sees neither.
    const ownerAccountProvider = selectedProvider === 'mobius'
    detailBody = row ? (
      <div
        className={`settings-provider-page${attentionSection === 'ai-providers' ? ' settings-setup-target' : ''}`}
      >
        <ProviderPage
          provider={selectedProvider}
          info={info}
          models={providerModels(selectedProvider)}
          configured={configured}
          enabled={configured && row.enabled !== false}
          model={selectedCatalogModel(modelRegistryQuery.data, selectedProvider, row.model || defaultBackgroundModel(selectedProvider, modelRegistryQuery.data))}
          effort={row.effort}
          onModelChange={(model, effort) => setBackgroundProviderChoice(selectedProvider, {
            enabled: !!model,
            model: model || defaultBackgroundModel(selectedProvider, modelRegistryQuery.data),
            // Picking a model always writes its resolved effort, so a model
            // that takes no effort clears the previous one instead of keeping
            // it. "None" leaves effort alone; the disabled row nulls it anyway.
            ...(model ? { effort: effort ?? null } : {}),
          })}
          onEffortChange={(effort) => setBackgroundProviderChoice(selectedProvider, { effort })}
          usage={usageQuery && (showOwnerAccounts || !ownerAccountProvider) ? (
            <ProviderUsage
              id={`provider-usage-${selectedProvider}`}
              snapshot={usageQuery.data}
              loading={usageQuery.isPending}
              failed={usageQuery.isError}
              refreshing={usageQuery.isFetching}
              onRefresh={() => usageQuery.refetch()}
              {...usageExtras}
            />
          ) : null}
          access={!ownerAccountProvider ? null : showOwnerAccounts ? (
            <MobiusModelAccess onSignIn={() => openDetailPage(MOBIUS_ACCOUNT_PAGE)} />
          ) : !configured ? (
            <p className="settings__notice">Möbius models use the owner’s Möbius account, which only the owner can sign in to.</p>
          ) : null}
          connection={connection}
          signInNotice={signInNoticeFor(selectedProvider)}
          connectionDetails={selectedProvider === 'gemini'
            ? geminiConnectionDetails(providerStatusQuery.data?.gemini)
            : configured && version ? [{ label: 'Version', value: version }] : []}
          chatModelsRef={(node) => setSetupFocusRef('chat-models', node)}
          chatModelsAttention={attentionSection === 'chat-models'}
        />
        {backgroundError && <Alert color="info" variant="soft" description={backgroundError} />}
      </div>
    ) : (
      <div className="settings__notice" role="status">Loading provider…</div>
    )
  }

  return (
    <div ref={settingsBoundaryRef} className="settings">
      <div className="settings__content">
        {subhead || <header className="settings__header">
          <h1 className="settings__title">Settings</h1>
          {appearanceToggle}
        </header>}
        {themeError && <Alert color="danger" variant="soft" description={themeError} />}

        {detailBody}

        {!detailPage && <>
        {showOwnerAccounts && <section className="settings-group" aria-labelledby="settings-accounts-title">
          <div className="settings-group__head">
            <div className="settings-group__heading">
              <h2 className="settings-group__title" id="settings-accounts-title">Accounts</h2>
            </div>
          </div>
          <div className="settings-list">
            <button type="button" className="settings-item" onClick={() => openDetailPage(MOBIUS_ACCOUNT_PAGE)} aria-label={`Möbius account: ${mobiusAccountLine}`}>
              <span className={`settings-item__icon${mobiusAccount.avatarUrl || mobiusAccount.avatarPending ? ' settings-item__icon--round' : ''}`} aria-hidden="true">{mobiusAccountMark}</span>
              <span className="settings-item__body">
                <span className="settings-item__title">Möbius</span>
                <span className="settings-item__sub">{mobiusAccountLine}</span>
              </span>
              {mobiusAccount.status === 'unavailable' && <span className="settings-badge settings-badge--warning">Unavailable</span>}
              {mobiusAccount.status === 'signed_out' && <Button as="span" variant="outline" size="sm" className="settings-item__cta">Sign in</Button>}
            </button>
            <GithubConnection
              active={active}
              expanded={githubAccountOpen}
              onToggle={toggleGithub}
              onExpand={expandGithub}
              focusRef={(node) => setSetupFocusRef('github', node)}
              attention={attentionSection === 'github'}
            />
            <GoogleConnection
              active={active}
              expanded={googleAccountOpen}
              onToggle={toggleGoogle}
              onExpand={expandGoogle}
              onOpenKey={name => openDetailPage(`key:${name}`)}
              onStartChat={onStartChat}
              focusRef={(node) => setSetupFocusRef('google', node)}
              attention={attentionSection === 'google'}
            />
          </div>
        </section>}

        <section
          className={`settings-group settings-ai${attentionSection === 'ai-providers' ? ' settings-setup-target' : ''}`}
          id="settings-ai-providers"
          ref={(node) => setSetupFocusRef('ai-providers', node)}
          tabIndex={-1}
          aria-labelledby="settings-ai-title"
        >
          <div className="settings-group__head">
            <div className="settings-group__heading">
              <h2 className="settings-group__title" id="settings-ai-title">AI providers</h2>
              <p className="settings-group__desc">Drag to set background-task priority.</p>
            </div>
          </div>
          {providerReady ? (
            <div
              className={`settings-list settings-bg-list${backgroundCommitting ? ' settings-bg-list--committing' : ''}`}
              id="settings-background-agents"
              ref={(node) => setSetupFocusRef('background-agents', node)}
              tabIndex={-1}
            >
              {effectiveBackgroundDraft.map((row, index) => (
                <BackgroundProviderRow
                  status={providerStatusQuery.data?.[row.provider]}
                  key={row.provider}
                  row={{ ...row, model: selectedCatalogModel(modelRegistryQuery.data, row.provider, row.model) }}
                  defaultModel={defaultBackgroundModel(row.provider, modelRegistryQuery.data)}
                  providerInfo={modelProviderInfo[row.provider]}
                  index={index}
                  models={providerModels(row.provider)}
                  usage={rowUsage(usageQueries[row.provider]?.data)}
                  usagePending={!!usageQueries[row.provider]?.isPending}
                  dragging={backgroundDrag?.fromIndex === index}
                  dropTarget={
                    backgroundDrag?.toIndex === index
                    && backgroundDrag?.fromIndex !== index
                  }
                  dragStyle={backgroundDragStyleForIndex(index)}
                  rowRef={(node) => {
                    backgroundRowRefs.current[index] = node
                  }}
                  onMove={(delta) => {
                    // Keyboard reorder is disabled while a pointer drag
                    // is live, so the two reorder paths can't interleave
                    // and mutate the list from under each other.
                    if (backgroundDrag) return
                    moveBackgroundProvider(index, index + delta)
                  }}
                  configuredProviders={configuredProviders}
                  connectPrompt={row.provider !== 'mobius' ? 'Connect' : showOwnerAccounts ? 'Sign in' : null}
                  signInNotice={signInNoticeFor(row.provider)}
                  onReorderStart={startBackgroundReorder}
                  onOpen={() => openDetailPage(row.provider)}
                />
              ))}
            </div>
          ) : providerError ? (
            <Alert color="danger" variant="soft" description={providerErrorMsg} actions={<button className="settings__btn settings__btn--outline settings__btn--sm" type="button" onClick={retryProviders}>Retry</button>} />
          ) : (
            <ProviderRowsSkeleton
              providers={effectiveBackgroundDraft.map(row => row.provider)}
              connected={providerAvailability.phase === PROVIDER_AVAILABILITY_PHASE.READY ? configuredProviders : null}
            />
          )}
          {backgroundError && <Alert color="info" variant="soft" description={backgroundError} />}
        </section>

        <section
          className={`settings-group${attentionSection === 'customization' ? ' settings-setup-target' : ''}`}
          id="settings-customization"
          ref={(node) => setSetupFocusRef('customization', node)}
          tabIndex={-1}
          aria-labelledby="settings-customization-title"
        >
          <div className="settings-group__head">
            <div className="settings-group__heading">
              <h2 className="settings-group__title" id="settings-customization-title">Customization</h2>
              <p className="settings-group__desc">How Möbius looks, and whether the agent may change it.</p>
            </div>
          </div>
          <div className="settings-list">
            {/* Opens its own page, so no arrow: arrows in Settings mean "expands here". */}
            <button type="button" className="settings-item" onClick={() => openDetailPage(CUSTOMIZATION_PAGE)} aria-label="Customization: colors, text size and layout">
              <span className="settings-item__icon" aria-hidden="true"><ColorTheme width={18} height={18} /></span>
              <span className="settings-item__body">
                <span className="settings-item__title">Colors and layout</span>
                <span className="settings-item__sub">Accent, corners, text, chat width, sidebar</span>
              </span>
            </button>
            {showOwnerAccounts && <AgentEditModeRow active={active} />}
          </div>
        </section>

        <KeysSummary onOpen={() => openDetailPage(KEYS_PAGE)} />

        <SharedFoldersSummary onOpen={() => openDetailPage(SHARED_FOLDERS_PAGE)} />

        <SidebarSettings />

        <PlatformUpdates active={active} refreshToken={refreshToken} onOpenChat={onOpenChat}
          inertBoundaryRef={settingsBoundaryRef} />

        <section className="settings-group" aria-labelledby="settings-session-title">
          <div className="settings-group__head">
            <div className="settings-group__heading">
              <h2 className="settings-group__title" id="settings-session-title">Session</h2>
            </div>
          </div>
          <div className="settings-list">
            <div className="settings-item settings-item--icon-row">
              <span className="settings-item__icon" aria-hidden="true"><Desktop width={18} height={18} /></span>
              <span className="settings-item__body">
                <span className="settings-item__title">{onLeaveSharedAccess ? 'Shared access' : 'This device'}</span>
                {signOutConfirm && !signingOut && (
                  <span className="settings-item__sub settings-item__sub--wrap">
                    This clears chats, drafts, and app sessions cached on this device.
                  </span>
                )}
              </span>
              {signOutConfirm ? (
                <span className="settings-item__trail settings__confirm">
                  <button
                    className="settings__btn settings__btn--outline settings__btn--sm"
                    type="button"
                    onClick={() => setSignOutConfirm(false)}
                    disabled={signingOut}
                  >
                    Cancel
                  </button>
                  <button
                    className="settings__btn settings__btn--sm settings__btn--nowrap"
                    type="button"
                    onClick={signOut}
                    disabled={signingOut}
                  >
                    {signingOut ? 'Leaving…' : onLeaveSharedAccess ? 'Leave shared access' : 'Sign out'}
                  </button>
                </span>
              ) : (
                <span className="settings-item__trail">
                  <button
                    className="settings__btn settings__btn--outline settings__btn--sm"
                    type="button"
                    onClick={() => setSignOutConfirm(true)}
                  >
                    {onLeaveSharedAccess ? 'Leave shared access' : 'Sign out'}
                  </button>
                </span>
              )}
            </div>
          </div>
        </section>
        </>}
      </div>
    </div>
  )
}
