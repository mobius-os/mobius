/**
 * ChatSettingsPanel — the per-chat model + effort picker inside the
 * composer's brain popover. Renders the model rows and effort slider, and owns
 * the confirmation and atomic handoff flow used for cross-provider switches
 * after a chat has assistant turns.
 *
 * ╔══════════════════════════════════════════════════════════════════╗
 * ║                                                                  ║
 * ║   FOUR LOAD-BEARING CONTRACTS — read before refactoring          ║
 * ║                                                                  ║
 * ║   1. PER-PROVIDER EFFORT MEMORY                                  ║
 * ║      The Codex and Claude effort enums DO NOT MAP across         ║
 * ║      providers. Codex `medium` is roughly Claude `low`. So       ║
 * ║      each provider remembers its OWN last-picked effort via      ║
 * ║      `effort_by_provider: { codex, claude }` in agent_settings.  ║
 * ║      Switching providers swaps the active `effort` to that       ║
 * ║      provider's last value (fallback: current effort).           ║
 * ║      Picking effort writes BOTH `effort` (active) and the        ║
 * ║      updated `effort_by_provider` map in one PATCH.              ║
 * ║                                                                  ║
 * ║      Enum reference:                                             ║
 * ║        Codex (6): none / minimal / low / medium / high / xhigh   ║
 * ║        Claude (5):           low / medium / high / xhigh / max   ║
 * ║      Runners forward the value as-is; an out-of-enum effort      ║
 * ║      surfaces as a 400 at turn time, not at PATCH (consistent    ║
 * ║      with the platform's "reversibility over prevention"         ║
 * ║      philosophy — see mobius/CLAUDE.md design philosophy).       ║
 * ║                                                                  ║
 * ║   2. CROSS-PROVIDER SWITCHING                                    ║
 * ║      Sessions are not portable between providers (Claude session ║
 * ║      id ≠ Codex thread id), so switching after assistant turns   ║
 * ║      asks for confirmation, then the server hands the chat over  ║
 * ║      from its recent messages and saved journal, with no model   ║
 * ║      call. The handover, provider, settings, and cleared session ║
 * ║      commit atomically.                                          ║
 * ║      Same-provider model swaps need no handoff.                   ║
 * ║      `hasAssistantTurns` is LIVE-DERIVED in the parent           ║
 * ║      (ChatView): `chatInfo.has_assistant_turns ||                ║
 * ║      messages.some(m => m.role === 'assistant')` — the           ║
 * ║      persisted flag isn't refreshed mid-turn, so the messages    ║
 * ║      check engages the lock the moment a reply lands.            ║
 * ║                                                                  ║
 * ║   3. ORDERED PICKER WRITES                                      ║
 * ║      `settingsSaveTailRef` is owned by ChatView, so model and    ║
 * ║      effort picks persist in tap order even if this popover is   ║
 * ║      closed. The same tail gates provider handoffs and message   ║
 * ║      sends. Rows stay interactive while routine saves settle.    ║
 * ║                                                                  ║
 * ║   4. KEYBOARD-STATE PRESERVATION                                 ║
 * ║      ComposerPopover owns one pointer handler on the popover.    ║
 * ║      Bubbling covers every present and future control            ║
 * ║      without leaking composer-specific focus props into shared   ║
 * ║      controls. Its `touch-action: pan-y` keeps the long model    ║
 * ║      list scrollable from any descendant.                        ║
 * ║                                                                  ║
 * ║   The shared <EffortStepper> renders a stepper track — NOT       ║
 * ║   pills, NOT a chip group. The slider was explicitly chosen      ║
 * ║   over chips by the user; an earlier proposed revert to chips    ║
 * ║   was rejected. Each provider's slider has its own length        ║
 * ║   (6 stops for Codex, 5 for Claude). `findIndex` defaults to     ║
 * ║   0 when the persisted value isn't in the provider's enum, so    ║
 * ║   a cross-provider effort carryover renders gracefully.          ║
 * ║                                                                  ║
 * ║   Provider metadata and logos live in `providerRegistry.jsx`.    ║
 * ║                                                                  ║
 * ╚══════════════════════════════════════════════════════════════════╝
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { expectedInstallation } from './modelSelectionPolicy.js'
import { apiFetch, chatPath } from '../../api/client.js'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { authQueries, modelQueries } from '../../hooks/queries.js'
import { catalogProviders, selectedCatalogModel } from '../../lib/modelCatalog.js'
import EffortStepper from '../ui/EffortStepper.jsx'
import { modelEfforts, modelSelectionSettings, rememberEffort, validEffort } from '../ui/modelEfforts.js'
import {
  beginProviderSwitch,
  clearProviderSwitch,
  completeProviderSwitch,
  createProviderSwitchId,
  failProviderSwitch,
  isProviderSwitchBlocking,
  providerSwitchPayload,
  providerSwitchResponseData,
  resolveSwitchEffort,
  restorableProviderSwitch,
  stageProviderSwitch,
} from './providerSwitch.js'
import {
  PROVIDER_AVAILABILITY_PHASE,
  configuredProviderOrder,
  mobiusOutOfCredit,
  resolveProviderAvailability,
  visibleProviderModels,
} from '../../lib/providerAvailability.js'
import { detailToMessage } from '../../lib/errorDetail.js'
import { orderPickerModels } from '../../lib/modelPickerOrder.js'
import { formatRoundedTokenCount } from './brainUsage.js'
import { formatResetTime } from './resetTime.js'
import { providerInfoFor, providerOrderFor } from './providerRegistry.jsx'
import ModelPickerRow, { providerSetupLink } from './ModelPickerRow.jsx'
import Spinner from '../ui/Spinner.jsx'
import './ChatSettingsPanel.css'
import {
  afterSettingsSaved, discardFailedSettingsSave, failedSettingsSave, queueSettingsSave,
} from './settingsSaveQueue.js'

/** Resolves the displayed model list for `providerId` from the live
 *  registry + owner prefs.
 *
 *  Rules (matches the codex-review spec):
 *    - Preserve registry order among models with no owner recency. The
 *      flattened picker moves recently used models ahead of them.
 *    - Hide entries whose ID appears in `hiddenIds`, UNLESS that ID
 *      is the chat's currently-selected model (`selectedId`). The
 *      currently-selected model is always visible so the user can
 *      switch away from it.
 *    - Stale prefs are tolerated: an entry in `hiddenIds` that
 *      doesn't appear in the registry simply has no effect (we
 *      can't filter out something we can't see). No error.
 */
function resolveDisplayedModels(
  registryEntries, hiddenIds, selectedId,
) {
  if (!Array.isArray(registryEntries)) return []
  if (!hiddenIds || hiddenIds.length === 0) return registryEntries
  const hidden = new Set(hiddenIds)
  return registryEntries.filter(
    m => !hidden.has(m.id) || m.id === selectedId,
  )
}




export default function ChatSettingsPanel({
  chatId,
  chat,
  provider,
  effective,
  recoveryScope,
  hasAssistantTurns,
  autoResumeEnabled = false,
  autoResumeSaving = false,
  autoResumeError = '',
  onAutoResumeChange,
  onChange,
  // Provider logo links (absent where the host cannot navigate, as in an
  // embedded chat): a built-in's Settings page, or an app provider's app.
  onOpenProviderSettings,
  onOpenProviderApp,
  // Shared promise tail for picker writes, handoffs, and message sends.
  settingsSaveTailRef,
  // Per-chat external state survives the popover and ChatView itself. This is
  // what keeps navigation away/back from unlocking a live handoff or losing
  // its retry id and error feedback.
  providerSwitchState,
  providerUsage = null,
}) {
  const [saving, setSaving] = useState(false)
  // The chat, provider and error of a failed picker save still offered for Retry.
  const [failedSave, setFailedSave] = useState(null)
  const [localError, setLocalError] = useState('')
  // A failed choice of another provider can only be saved by a plain write
  // until the chat has replies; after that the only way there is a handoff.
  // Stop holding it then, so the picker shows the chat's real settings again.
  const failedSaveStale = failedSave?.chatId === chatId && hasAssistantTurns
    && !!failedSave.provider && failedSave.provider !== (provider || 'claude')
  const holdingFailedSave = failedSave?.chatId === chatId && !failedSaveStale
  const pendingSwitchPreviousRef = useRef(null)
  // Synchronous guard for the atomic handoff. Routine picker writes use
  // the serialized tail and deliberately remain available while saving.
  const providerSwitchInFlightRef = useRef(false)
  const pendingSwitch = restorableProviderSwitch(
    providerSwitchState?.request,
    chatId,
    provider || 'claude',
  )
  const compacting = providerSwitchState?.status === 'switching'
  // A held failed choice keeps its error visible beside it.
  const error = providerSwitchState?.error || localError
    || (holdingFailedSave ? failedSave.error : '')

  // Wait for registry, preferences, and provider availability before exposing
  // rows. The registry deliberately contains fallback models for disconnected
  // providers, so rendering it before status settles leaks unusable choices.
  const registryQuery = modelQueries.registry.useQuery()
  const prefsQuery = modelQueries.prefs.useQuery()
  const providerStatusQuery = authQueries.provider.statuses.useQuery()
  // A refetch keeps the old data even on failure. Don't offer a possibly
  // removed model while recovering from a refused send.
  const registry = recoveryScope && (registryQuery.fetchStatus !== 'idle' || registryQuery.isError)
    ? undefined
    : registryQuery.data
  // Last-known preferences stay in use while the server cannot be read.
  const { prefs } = modelQueries.prefs.view(prefsQuery)
  const availability = resolveProviderAvailability(providerStatusQuery)
  const availabilitySettled = (
    availability.phase !== PROVIDER_AVAILABILITY_PHASE.LOADING
  )
  const dataReady = !!registry && !!prefs && availabilitySettled
  const loadingModels = !dataReady && (
    registryQuery.isLoading
    || registryQuery.isFetching
    || prefsQuery.isLoading
    || prefsQuery.isFetching
    || (!availabilitySettled && (
      providerStatusQuery.isLoading || providerStatusQuery.isFetching
    ))
  )
  const modelLoadError = !dataReady && (
    registryQuery.isError || prefsQuery.isError
  )

  const [draftChoice, setDraftChoice] = useState({
    model: effective?.model || '', installation: effective?.model_installation,
  })
  const { model: draftModel, installation: draftInstallation } = draftChoice
  const [draftEffort, setDraftEffort] = useState(effective?.effort || '')
  const [draftProvider, setDraftProvider] = useState(provider || 'claude')
  // Per-provider effort memory. The two SDKs' effort enums don't
  // map across providers (Codex `medium` ≈ Claude `low`), so each
  // provider remembers its OWN last-picked effort and we swap
  // `draftEffort` to that value when the user switches providers.
  // Initial value mirrors what the server sent under
  // `effective.effort_by_provider`; defaults to the current effort
  // bound to the current provider when the server hasn't recorded
  // any per-provider value yet.
  const [draftEffortByProvider, setDraftEffortByProvider] = useState(
    () => effective?.effort_by_provider || {},
  )

  useEffect(() => {
    let mounted = true
    // ChatView owns the tail across popover mounts. Recover the exact failed
    // picker choice beside its error, rather than showing old server settings
    // while Retry would silently replay the hidden choice.
    failedSettingsSave(settingsSaveTailRef, chatId).then(outcome => {
      if (!mounted || !outcome?.draft) return
      const settings = outcome.draft.agent_settings_json
      if (settings?.model !== undefined) setDraftChoice({
        model: settings.model, installation: outcome.draft.expected_model_installation,
      })
      if (settings?.effort !== undefined) setDraftEffort(settings.effort)
      if (settings?.effort_by_provider) setDraftEffortByProvider(settings.effort_by_provider)
      if (outcome.draft.provider) setDraftProvider(outcome.draft.provider)
      setFailedSave({ chatId, provider: outcome.draft.provider, error: outcome.error })
      setLocalError(outcome.error)
    })
    return () => { mounted = false }
  }, [chatId, settingsSaveTailRef])

  useEffect(() => {
    if (!failedSaveStale) return
    discardFailedSettingsSave(settingsSaveTailRef, chatId)
    setFailedSave(null)
    setLocalError('')
  }, [chatId, failedSaveStale, settingsSaveTailRef])

  useEffect(() => {
    // Successful writes are published to the parent in serialized server
    // order, but a newer optimistic choice may still be queued. Hold the
    // visible draft until the whole tail settles; the final success or failure
    // then reconciles from the last value the server actually accepted. A
    // failed choice stays visible for explicit Retry; reverting it would make
    // the handoff payload disagree with the write being retried.
    if (saving || holdingFailedSave) return
    setDraftChoice({ model: effective?.model || '', installation: effective?.model_installation })
    setDraftEffort(effective?.effort || '')
    setDraftEffortByProvider(effective?.effort_by_provider || {})
  }, [
    effective?.model,
    effective?.model_installation,
    effective?.effort,
    effective?.effort_by_provider,
    chatId,
    saving,
    failedSave,
    holdingFailedSave,
  ])

  useEffect(() => {
    if (saving || holdingFailedSave) return
    const sourceProvider = provider || 'claude'
    setDraftProvider(sourceProvider)
    const restored = restorableProviderSwitch(
      providerSwitchState?.request, chatId, sourceProvider,
    )
    if (
      providerSwitchState?.request
      && !restored
      && providerSwitchState?.status !== 'success'
    ) {
      clearProviderSwitch(chatId)
    }
    pendingSwitchPreviousRef.current = null
  }, [
    provider,
    chatId,
    providerSwitchState?.request,
    providerSwitchState?.status,
    saving,
    failedSave,
    holdingFailedSave,
  ])

  const patchChat = useCallback((body) => {
    if (!chatId) return Promise.resolve()
    setSaving(true)
    setLocalError('')
    const operation = queueSettingsSave(settingsSaveTailRef, async () => {
      const res = await apiFetch(chatPath(chatId), {
        method: 'PATCH',
        body: JSON.stringify(body),
      })
      if (!res.ok) return 'Could not save. Try again.'
      const data = await res.json()
      onChange?.({
        agent_settings_json: data.agent_settings_json,
        provider: data.provider,
        effective: data.effective,
      })
      return ''
    }, chatId, body)
    operation.then(outcome => {
      if (settingsSaveTailRef.current !== operation) return
      setLocalError(outcome.error)
      setFailedSave(outcome.ok ? null : { chatId, provider: body.provider, error: outcome.error })
      setSaving(false)
    })
    return operation
  }, [chatId, onChange, settingsSaveTailRef])

  const switchProviderWithHandoff = useCallback(async (request, effort, effortByProvider) => {
    if (!chatId) return false
    const { provider: nextProvider, switchId } = request
    beginProviderSwitch(chatId, request)
    setLocalError('')
    try {
      // A same-provider choice made just before this confirmation is part of
      // the source chat state the handoff follows. Wait for that routine write
      // even if + was closed/reopened while it settled.
      return await afterSettingsSaved(settingsSaveTailRef, saveError => {
        failProviderSwitch(
          chatId,
          request,
          `${saveError} Retry to save the source chat settings before switching.`,
        )
      }, async () => {
        setFailedSave(null)
        const res = await apiFetch(`${chatPath(chatId)}/provider-switch`, {
          method: 'POST',
          body: JSON.stringify(providerSwitchPayload({ ...request, effort, effortByProvider })),
        })
        if (!res.ok) {
          // A validation failure (incompatible target model/effort) returns a
          // Pydantic `detail` ARRAY; normalize it to a string so it can never
          // reach `<p>{error}</p>` and crash the shell with React error #31.
          let detail = ''
          try { detail = detailToMessage((await res.json())?.detail) } catch {}
          failProviderSwitch(
            chatId,
            request,
            detail || 'Could not switch this chat to the new provider.',
          )
          return false
        }
        const data = await providerSwitchResponseData(res, {
          provider: nextProvider,
          switchId,
        })
        if (!data) {
          failProviderSwitch(
            chatId,
            request,
            'The switch response was interrupted. Retry to confirm its state.',
          )
          return false
        }
        completeProviderSwitch(chatId, request, data)
        return true
      }, { chatId, retryFailed: providerSwitchState?.status === 'error' })
    } catch {
      failProviderSwitch(
        chatId,
        request,
        'Network error while switching provider.',
      )
      return false
    }
  }, [chatId, providerSwitchState?.status, settingsSaveTailRef])

  const handleEffortChange = useCallback((value) => {
    // Remember this effort under the active provider so a later
    // provider-switch restores it; ship BOTH `effort` (active) and
    // the full `effort_by_provider` map so the server stores the
    // memory verbatim. Include the draft model so a later successful effort
    // pick also commits any earlier model pick whose PATCH failed.
    const nextMap = { ...draftEffortByProvider, [draftProvider]: value }
    setDraftEffort(value)
    setDraftEffortByProvider(nextMap)
    patchChat({
      // With the drafted model goes its provider, as a model pick sends it.
      ...(draftModel ? {
        provider: draftProvider, ...expectedInstallation(draftProvider, draftInstallation),
      } : {}),
      agent_settings_json: {
        ...(draftModel ? { model: draftModel } : {}),
        effort: value,
        effort_by_provider: nextMap,
      },
    })
  }, [draftProvider, draftModel, draftInstallation, draftEffortByProvider, patchChat])

  const switchProviderModel = useCallback(async (request) => {
    const { model: value, provider: providerValue, installation } = request
    if (isProviderSwitchBlocking(chatId)) return false
    // Cross-provider switch: restore this provider's last-known effort and
    // normalize it against the selected model's declared scale.
    const { effort: nextEffort, effortByProvider: nextEffortByProvider } = resolveSwitchEffort(
      request,
      draftEffort,
      draftEffortByProvider,
    )

    if (!hasAssistantTurns) {
      setDraftChoice({ model: value, installation })
      setDraftProvider(providerValue)
      setDraftEffort(nextEffort)
      setDraftEffortByProvider(nextEffortByProvider)
      patchChat({
        provider: providerValue,
        ...expectedInstallation(providerValue, installation),
        agent_settings_json: modelSelectionSettings(value, nextEffort, nextEffortByProvider),
      })
      return true
    }

    if (providerSwitchInFlightRef.current) return false
    providerSwitchInFlightRef.current = true
    try {
      const ok = await switchProviderWithHandoff(request, nextEffort, nextEffortByProvider)
      if (!ok) return false
      setDraftChoice({ model: value, installation })
      setDraftProvider(providerValue)
      setDraftEffort(nextEffort)
      setDraftEffortByProvider(nextEffortByProvider)
      return true
    } finally {
      providerSwitchInFlightRef.current = false
    }
  }, [
    chatId,
    draftEffort,
    draftEffortByProvider,
    hasAssistantTurns,
    patchChat,
    switchProviderWithHandoff,
  ])

  const handlePickModel = useCallback(async (row, providerValue, allowedEfforts) => {
    const { id: value, default_effort: modelDefault, model_installation: installation } = row
    if (providerValue !== draftProvider) {
      const request = {
        chatId, sourceProvider: provider || 'claude', provider: providerValue,
        model: value, installation, efforts: allowedEfforts, modelDefault,
        switchId: createProviderSwitchId(),
      }
      if (hasAssistantTurns) {
        if (providerSwitchInFlightRef.current) return
        if (!pendingSwitchPreviousRef.current) {
          pendingSwitchPreviousRef.current = {
            provider: draftProvider,
            choice: draftChoice,
            effort: draftEffort,
          }
        }
        setLocalError('')
        stageProviderSwitch(chatId, request)
        return
      }
      await switchProviderModel(request)
      return
    }
    clearProviderSwitch(chatId)
    // A same-provider pick abandons any pending cross-provider switch — clear the
    // captured prior selection too, so a later Cancel reverts to THIS choice, not
    // a stale earlier one (#7 ensemble finding).
    pendingSwitchPreviousRef.current = null
    const nextEffort = validEffort(allowedEfforts, draftEffort, modelDefault)
    const nextEffortByProvider = rememberEffort(draftEffortByProvider, providerValue, nextEffort)
    setDraftChoice({ model: value, installation })
    setDraftEffort(nextEffort)
    setDraftEffortByProvider(nextEffortByProvider)
    await patchChat({
      // Keep discovery's provider even when the server catalog is cold.
      provider: providerValue,
      ...expectedInstallation(providerValue, installation),
      agent_settings_json: modelSelectionSettings(value, nextEffort, nextEffortByProvider),
    })
  }, [
    draftProvider,
    draftChoice,
    hasAssistantTurns,
    draftEffort,
    draftEffortByProvider,
    chatId,
    patchChat,
    provider,
    switchProviderModel,
  ])

  const handleConfirmProviderSwitch = useCallback(async () => {
    if (
      !pendingSwitch
      || compacting
      || providerSwitchInFlightRef.current
    ) return
    const ok = await switchProviderModel(pendingSwitch)
    if (ok) {
      pendingSwitchPreviousRef.current = null
    }
  }, [
    pendingSwitch,
    compacting,
    switchProviderModel,
  ])

  const handleCancelProviderSwitch = useCallback(() => {
    const previous = pendingSwitchPreviousRef.current
    if (previous) {
      setDraftProvider(previous.provider)
      setDraftChoice(previous.choice)
      setDraftEffort(previous.effort)
    }
    clearProviderSwitch(chatId)
    pendingSwitchPreviousRef.current = null
  }, [chatId])

  const isCodex = draftProvider === 'codex'
  const switchBusy = compacting
  const codexSwitchWarning = (
    isCodex && hasAssistantTurns
    && effective?.model && draftModel
    && draftModel !== effective?.model
  )

  // Closing the popover unmounts this panel. Revealing choices never edits preferences.
  const [revealedProvider, setRevealedProvider] = useState(null)
  const currentOnly = recoveryScope === 'current'
  const hiddenIds = recoveryScope && revealedProvider === provider ? null : prefs?.hidden_ids
  const providerOrder = useMemo(
    () => currentOnly ? [provider] : providerOrderFor(registry),
    [currentOnly, provider, registry],
  )
  const selectedProvider = pendingSwitch?.provider ?? draftProvider
  const selectedModel = pendingSwitch?.model ?? draftModel
  const selectedInstallation = (pendingSwitch || draftChoice).installation
  const autoResumeSwitchId = chatId
    ? `chat-settings-auto-resume-${chatId}`
    : undefined
  // Owner-visible chats (shown in Recents) can switch provider like any chat;
  // only hidden background/subagent chats stay pinned. The backend computes this
  // from drawer visibility (`visible_in_owner_drawer`) and also enforces it.
  const appProviderLocked = chat?.provider_switch_locked === true

  // Build the per-provider displayed-models list once per render. The backend
  // registry owns both live discovery and its offline fallback; keeping a
  // second frontend catalog would let the two drift.
  const displayedByProvider = useMemo(() => {
    const out = {}
    for (const pid of providerOrder) {
      const live = catalogProviders(registry)?.[pid]
      const source = Array.isArray(live) ? live : []
      const selectedHere = selectedCatalogModel(registry, pid, selectedProvider === pid
        ? selectedModel
        : (draftProvider === pid ? draftModel : null))
      out[pid] = resolveDisplayedModels(source, hiddenIds, selectedHere)
    }
    return out
  }, [registry, providerOrder, hiddenIds, selectedModel, selectedProvider, draftModel, draftProvider])

  const orderedRows = useMemo(() => orderPickerModels(
    providerOrder.flatMap(pid => visibleProviderModels(
      pid, displayedByProvider[pid] || [],
      availability.configuredProviders, draftProvider, draftModel,
    ).map(model => ({ pid, model }))),
    prefs?.recent_ids,
  ), [providerOrder, displayedByProvider, availability.configuredProviders, draftProvider, draftModel, prefs?.recent_ids])

  const currentProviderConfigured = availability.configuredProviders.has(draftProvider)
  // A disconnected provider may retain a disabled row. Only count choices we can save.
  const connected = configuredProviderOrder(providerOrder, availability.configuredProviders)
  const hasVisibleChoice = connected.some(pid => displayedByProvider[pid].length > 0)
  const hasHiddenChoices = connected.some(pid =>
    displayedByProvider[pid].length < (catalogProviders(registry)?.[pid]?.length ?? 0),
  )
  const needsChoice = dataReady && (currentOnly || !selectedModel) && (!recoveryScope || hasVisibleChoice)
  // A restored failed choice can be the only visible row. Keep alternatives reachable.
  const showRecoveryHelp = dataReady && recoveryScope && (currentProviderConfigured || hasHiddenChoices) && (
    !hasVisibleChoice || (holdingFailedSave && hasHiddenChoices)
  )
  const currentProviderLabel = providerInfoFor(draftProvider, providerStatusQuery.data).label
  const allowanceUsageLabel = providerUsage?.allowanceSummary
    || providerUsage?.allowanceLabel
    || 'Usage'
  const allowanceResetsAt = providerUsage?.allowanceResetsAt
  const allowanceResetLabel = (
    selectedProvider === 'claude'
    && providerUsage?.provider === 'claude'
    && providerUsage.allowanceKind === 'five_hour'
    && Date.parse(allowanceResetsAt) > Date.now()
  ) ? formatResetTime(allowanceResetsAt) : null
  const weeklyUsageLabel = providerUsage?.weeklyAllowanceSummary || null
  const extraUsageLabel = providerUsage?.extraUsageSummary || null
  const contextUsageLabel = (
    typeof providerUsage?.contextTokensUsed === 'number'
    && typeof providerUsage?.contextTokensMaximum === 'number'
  )
    ? `${formatRoundedTokenCount(providerUsage.contextTokensUsed)}/${formatRoundedTokenCount(providerUsage.contextTokensMaximum)} context`
    : 'Context'
  return (
    <div className="csp">
      <div className="csp__heading">
        <div className="csp__label">Model</div>
        <div
          className="csp__usage-key"
          aria-label="Brain fill shows provider allowance and context tokens consumed"
        >
          <span className="csp__usage-key-item csp__usage-key-item--provider">
            <span className="csp__usage-key-line csp__usage-key-line--provider" aria-hidden="true" />
            <span>
              {allowanceUsageLabel}
              {allowanceResetLabel && <> · resets <time dateTime={allowanceResetsAt}>{allowanceResetLabel}</time></>}
            </span>
          </span>
          {weeklyUsageLabel && (
            <span className="csp__usage-key-item">
              <span className="csp__usage-key-line csp__usage-key-line--provider-reference" aria-hidden="true" />
              <span>{weeklyUsageLabel}</span>
            </span>
          )}
          {extraUsageLabel && (
            <span className="csp__usage-key-item">
              <span className="csp__usage-key-line csp__usage-key-line--extra" aria-hidden="true" />
              <span>{extraUsageLabel}</span>
            </span>
          )}
          <span className="csp__usage-key-item">
            <span className="csp__usage-key-line csp__usage-key-line--context" aria-hidden="true" />
            <span>{contextUsageLabel}</span>
          </span>
        </div>
      </div>
      {!dataReady && (
        <>
          {modelLoadError ? (
            <div className="csp__availability-warning" role="alert">
              <span>Could not load models.</span>
              <button
                type="button"
                onClick={() => {
                  registryQuery.refetch()
                  prefsQuery.refetch()
                }}
              >
                Retry
              </button>
            </div>
          ) : (
            <div className="csp__loading" role="status" aria-live="polite">
              {loadingModels && <Spinner size={14} tone="accent" />}
              <span>Loading models…</span>
            </div>
          )}
          {!modelLoadError && (
            // Skeleton placeholder while registry + prefs resolve. Two
            // rows mirror the typical visible count without committing
            // to a specific model list — covers the case where prefs
            // hide most of the rows once they land.
            <div className="csp__skeleton" aria-hidden="true">
              <div className="csp__skeleton-row" />
              <div className="csp__skeleton-row" />
            </div>
          )}
        </>
      )}
      {dataReady && availability.phase === PROVIDER_AVAILABILITY_PHASE.ERROR && (
        <div className="csp__availability-warning" role="alert">
          <span>Could not verify providers. Showing the current model only.</span>
          <button
            type="button"
            onClick={() => providerStatusQuery.refetch()}
          >
            Retry
          </button>
        </div>
      )}
      {dataReady
        && availability.phase === PROVIDER_AVAILABILITY_PHASE.READY
        && !currentProviderConfigured && (
          <div className="csp__availability-warning" role="status">
            <span>
              {(recoveryScope ? hasVisibleChoice : availability.configuredProviders.size > 0)
                ? `${currentProviderLabel} isn’t connected. ${draftProvider.startsWith('app-') ? 'Open its app to connect it, or choose a connected provider.' : 'Choose a connected provider or reconnect it in Settings.'}`
                : `${currentProviderLabel} isn’t connected. ${draftProvider.startsWith('app-') ? 'Open its app to connect it.' : 'Connect a provider in Settings.'}`}
            </span>
          </div>
      )}
      {showRecoveryHelp && (
        <div className="csp__availability-warning" role="status">
          {hasHiddenChoices ? (
            <>
              <span>Revealing models won’t change your settings.</span>
              <button type="button" onClick={() => setRevealedProvider(provider)}>
                Show hidden models
              </button>
            </>
          ) : (
            <span>No models available. Open {currentProviderLabel} to add a model.</span>
          )}
        </div>
      )}
      {needsChoice && !showRecoveryHelp && (
        <div className="csp__selection-required" role="status" aria-live="polite">
          Choose a model before sending your message.
        </div>
      )}
      {dataReady && orderedRows.map(({ pid, model: m }) => {
        const info = providerInfoFor(pid, providerStatusQuery.data)
        const providerConfigured = availability.configuredProviders.has(pid)
        const isCrossProvider = hasAssistantTurns && pid !== draftProvider
        const appCrossProvider = (
          appProviderLocked
          && pid !== (provider || 'claude')
        )
        const rowEfforts = modelEfforts(info.efforts, m)
        const isPendingRow = pendingSwitch?.model === m.id && pendingSwitch?.provider === pid
        const isSelected = !currentOnly && selectedProvider === pid
          && selectedCatalogModel(registry, pid, selectedModel) === m.id
          && (!pid.startsWith('app-') || (m.model_installation && m.model_installation === selectedInstallation))
        return (
            <div key={`${pid}-${m.id}`}>
              <ModelPickerRow
                Logo={info.Logo}
                modelLabel={m.label}
                subtitle={!providerConfigured
                  ? `${info.label} · Not connected`
                  : pid === 'mobius' && mobiusOutOfCredit(providerStatusQuery.data?.mobius)
                    ? `${info.label} · No credit`
                    : info.label}
                setup={providerSetupLink(pid, info.label, { onOpenProviderSettings, onOpenProviderApp })}
                selected={isSelected}
                disabled={switchBusy || appCrossProvider || !providerConfigured}
                title={appCrossProvider
                  ? 'App chats keep their original provider. Create a new app chat to use this provider.'
                  : (isCrossProvider ? 'Switch this chat to this provider' : undefined)}
                onSelect={() => {
                  if (!appCrossProvider) handlePickModel(m, pid, rowEfforts)
                }}
              />
              {isSelected && !isPendingRow && (
                // Indent aligns the stepper under the model title: logo
                // padding 10 + icon 30 + model button padding 12 = 52.
                <div className="csp-effort-indent">
                  <EffortStepper
                    efforts={rowEfforts}
                    value={draftEffort}
                    onChange={handleEffortChange}
                    // Routine picker writes are optimistic and serialized, so
                    // keep the shared control visually stable and available
                    // while a save settles. A live provider switch or
                    // disconnected provider remains genuinely unavailable.
                    disabled={switchBusy || !providerConfigured}
                  />
                </div>
              )}
              {isPendingRow && (
                <div className="csp__confirm" role="group" aria-label="Confirm provider switch">
                  <p className="csp__confirm-copy">
                    {info.label} continues from this chat&apos;s recent messages and saved journal.
                  </p>
                  <div className="csp__confirm-actions">
                    <button
                      type="button"
                      className="csp__confirm-btn csp__confirm-btn--primary"
                      onClick={handleConfirmProviderSwitch}
                      disabled={switchBusy}
                    >
                      {switchBusy ? 'Switching…' : 'Switch provider'}
                    </button>
                    <button
                      type="button"
                      className="csp__confirm-btn csp__confirm-btn--ghost"
                      onClick={handleCancelProviderSwitch}
                      disabled={switchBusy}
                    >
                      Cancel
                    </button>
                  </div>
                  {error && (
                    <p className="csp__error" role="alert">{error}</p>
                  )}
                </div>
              )}
            </div>
        )
      })}
      {onAutoResumeChange && (
        <div className="csp__automation">
          <div className="csp__automation-row">
            <label className="csp__automation-copy" htmlFor={autoResumeSwitchId}>
              <span className="csp__automation-title">Automatically continue<br />after usage limits</span>
            </label>
            <Switch
              className="chat-policy-switch"
              id={autoResumeSwitchId}
              checked={!!autoResumeEnabled}
              onCheckedChange={onAutoResumeChange}
              disabled={!!autoResumeSaving}
            />
          </div>
          {autoResumeError && (
            <p className="csp__automation-error" role="alert">
              {autoResumeError}
            </p>
          )}
        </div>
      )}
      {(
        appProviderLocked
        || codexSwitchWarning
        || switchBusy
        || (error && !pendingSwitch)
      ) && (
        <div className="csp__foot" aria-live="polite">
          {appProviderLocked && (
            <p className="csp__note">
              App chats keep their original provider. Create a new app chat
              to use another provider.
            </p>
          )}
          {switchBusy && (
            <p className="csp__note">
              Switching this chat to {providerInfoFor(pendingSwitch?.provider, providerStatusQuery.data).label || 'the new provider'}…
            </p>
          )}
          {codexSwitchWarning && (
            <p className="csp__note">
              Codex injects a one-time model-switch note on the next
              reply — may briefly affect that turn.
            </p>
          )}
          {error && !pendingSwitch && (
            <p className="csp__error" role="alert">{error}</p>
          )}
        </div>
      )}
    </div>
  )
}
