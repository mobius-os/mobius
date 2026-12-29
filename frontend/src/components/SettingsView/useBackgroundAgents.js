/* The owner's background-task agents: the saved priority list, its edits and their saves.

   Settings (the AI providers list and each provider's page) and the model
   controls an app opens for its own provider (AppCanvas/AppModelControls.jsx)
   edit the same saved list through this hook, so both keep every row the
   other one manages. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { modelQueries, settingsQueries } from '../../hooks/queries.js'
import { settleBackgroundAgentSave } from '../../lib/backgroundAgentSave.js'
import { disablesLastConnectedProvider, moveConnectedProvider } from '../../lib/backgroundProviderOrder.js'
import { catalogDefault, catalogProviders, selectedCatalogModel } from '../../lib/modelCatalog.js'
import { PROVIDER_INFO, PROVIDER_ORDER } from '../ChatView/providerRegistry.jsx'
import { modelEfforts, validEffort } from '../ui/modelEfforts.js'

const DEFAULT_BACKGROUND_MODELS = {
  claude: 'claude-opus-4-8',
  codex: 'gpt-5.6-terra',
}

export function backgroundModelEffort(providerEfforts, model, previousEffort) {
  return validEffort(modelEfforts(providerEfforts, model), previousEffort, model?.default_effort)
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
export function defaultBackgroundEffort(provider, catalog, modelId) {
  const efforts = PROVIDER_INFO[provider]?.efforts || []
  const model = modelsForProvider(catalog, provider).find((m) => m.id === modelId)
  return backgroundModelEffort(efforts, model, undefined) || ''
}

export function defaultBackgroundModel(provider, catalog) {
  return provider === 'mobius'
    ? catalogDefault(catalog, provider)
    : (DEFAULT_BACKGROUND_MODELS[provider] || '')
}

function isKnownProvider(provider) {
  return PROVIDER_ORDER.includes(provider) || /^app-\d+$/.test(provider || '')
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

/**
 * `{ rows, error, latest, replace, setChoice, move }`.
 *
 * `rows` is the owner's saved order with edits not saved yet; display grouping
 * and hiding are the caller's and are never persisted. `latest(catalog)` reads
 * it at call time. `setChoice(provider, patch)` edits one row and
 * `move(from, to, movable)` reorders the rows of the `movable` providers among
 * the slots they hold, leaving every other row in place. Both refuse to switch
 * off the last connected provider. `replace(rows, companionSettings)` saves a
 * whole list, optionally with other owner settings in the same write, and
 * resolves to whether it was saved.
 */
export function useBackgroundAgents(configuredProviders) {
  const queryClient = useQueryClient()
  const settings = settingsQueries.owner.useQuery().data
  const registry = modelQueries.registry.useQuery().data
  const [draft, setDraft] = useState(null)
  const draftRef = useRef(null)
  const [error, setError] = useState('')
  const saveReqRef = useRef(0)
  const saveChainRef = useRef(Promise.resolve())
  const configuredRef = useRef(configuredProviders)
  configuredRef.current = configuredProviders

  useEffect(() => {
    if (!settings) return
    const next = normalizeBackgroundAgents(settings.background_agents, providerFromSettings(settings), registry)
    draftRef.current = next
    setDraft(next)
  // A catalogue refresh alone must not discard edits that are still saving.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settings])

  const latest = useCallback((catalog = registry) => (
    draftRef.current
    || normalizeBackgroundAgents(settings?.background_agents, providerFromSettings(settings), catalog)
  ), [settings, registry])

  const persistBackgroundAgents = useCallback((next, companionSettings = {}) => {
    const rows = Array.isArray(next) ? next : []
    const enabled = rows.filter(row => row.enabled !== false)
    if (!enabled.length) {
      setError('Some services are now disabled.')
      return Promise.resolve(false)
    }
    const reqId = ++saveReqRef.current
    const isCompanionSave = Object.keys(companionSettings).length > 0
    setError('')
    const save = saveChainRef.current.catch(() => {}).then(async () => {
      try {
        const toChoice = (row) => {
          const isEnabled = row.enabled !== false
          return {
            provider: row.provider,
            model: isEnabled ? (
              selectedCatalogModel(
                registry,
                row.provider,
                row.model || defaultBackgroundModel(row.provider, registry),
              ) || null
            ) : null,
            effort: isEnabled ? (row.effort || null) : null,
            enabled: isEnabled,
          }
        }
        const payload = { providers: rows.map(toChoice) }
        // A first provider connection also establishes the interactive default.
        // Keep that transition in one settings write so disk failure cannot
        // persist one half while the UI reports the whole setup as complete.
        const res = await api.settings.save({
          ...companionSettings,
          background_agents: payload,
        })
        const { stale } = await settleBackgroundAgentSave(
          res,
          () => reqId !== saveReqRef.current,
        )
        if (stale) return true
        settingsQueries.owner.invalidate(queryClient)
        return true
      } catch (err) {
        if (reqId === saveReqRef.current || isCompanionSave) {
          setError(err.message || 'Could not save background agents.')
        }
        return false
      }
    })
    saveChainRef.current = save
    return save
  }, [queryClient, registry])

  const replace = useCallback((next, companionSettings) => {
    draftRef.current = next
    setDraft(next)
    return persistBackgroundAgents(next, companionSettings)
  }, [persistBackgroundAgents])

  const edit = useCallback((next) => {
    if (disablesLastConnectedProvider(latest(), next, configuredRef.current)) {
      setError('Keep at least one connected background provider active.')
      return
    }
    void replace(next)
  }, [latest, replace])

  const setChoice = useCallback((provider, patch) => {
    edit(latest().map(row => (row.provider === provider ? { ...row, ...patch } : row)))
  }, [edit, latest])

  const move = useCallback((fromIndex, toIndex, movable) => {
    const next = moveConnectedProvider(latest(), fromIndex, toIndex, movable)
    if (next) edit(next)
  }, [edit, latest])

  return { rows: draft || latest(), error, latest, replace, setChoice, move }
}
