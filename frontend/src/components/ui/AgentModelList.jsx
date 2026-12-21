/**
 * AgentModelList — the one agent/model list every agent picker shows: the
 * composer's Brain menu (ChatSettingsPanel) and the job chooser Settings ›
 * Updates opens (AgentChooserDialog). Restyling or reordering it here changes
 * both together; never fork a copy for one surface.
 *
 * One flat list mixing every provider, most recently used first (catalog order
 * breaks ties), with no repeated provider headings. Each row is the provider's
 * logo tile, the model name over its provider, and a selection dot; the
 * selected row carries the shared EffortStepper beneath it. Hidden models stay
 * hidden unless selected, and a disconnected provider keeps only its active
 * row, shown as Not connected.
 *
 * Callers own what a pick means. The list owns how models are found, ordered
 * and shown, including the loading, failed and unverified states.
 */
import { authQueries, modelQueries } from '../../hooks/queries.js'
import { catalogProviders, selectedCatalogModel } from '../../lib/modelCatalog.js'
import { orderPickerModels } from '../../lib/modelPickerOrder.js'
import {
  PROVIDER_AVAILABILITY_PHASE,
  mobiusOutOfCredit,
  resolveProviderAvailability,
  visibleProviderModels,
} from '../../lib/providerAvailability.js'
import { providerInfoFor, providerOrderFor } from '../ChatView/providerRegistry.jsx'
import ModelPickerRow from '../ChatView/ModelPickerRow.jsx'
import EffortStepper from './EffortStepper.jsx'
import Spinner from './Spinner.jsx'
import { modelEfforts } from './modelEfforts.js'
import './AgentModelList.css'

/**
 * The registry, the owner's model preferences and provider availability that
 * every picker reads. Rows wait for all three: the registry deliberately
 * contains fallback models for disconnected providers, so rendering it before
 * status settles would leak unusable choices.
 */
export function useAgentModelCatalog() {
  const registryQuery = modelQueries.registry.useQuery()
  const prefsQuery = modelQueries.prefs.useQuery()
  const providerStatusQuery = authQueries.provider.statuses.useQuery()
  const registry = registryQuery.data
  // Last-known preferences stay in use while the server cannot be read.
  const { prefs, unavailable: prefsUnavailable } = modelQueries.prefs.view(prefsQuery)
  const availability = resolveProviderAvailability(providerStatusQuery)
  const availabilitySettled = availability.phase !== PROVIDER_AVAILABILITY_PHASE.LOADING
  const dataReady = !!registry && !!prefs && availabilitySettled
  return {
    registry,
    prefs,
    // The server could not confirm `prefs` just now: they are the last-known
    // set (or hide nothing when none was ever read).
    prefsUnavailable,
    // A cached preference may still be replaced by the read in flight.
    prefsRefreshing: !!prefsQuery.isFetching,
    statuses: providerStatusQuery.data,
    availability,
    dataReady,
    loading: !dataReady && (
      registryQuery.isLoading
      || registryQuery.isFetching
      || prefsQuery.isLoading
      || prefsQuery.isFetching
      || (!availabilitySettled && (providerStatusQuery.isLoading || providerStatusQuery.isFetching))
    ),
    loadFailed: !dataReady && (registryQuery.isError || prefsQuery.isError),
    // The latest registry or provider-status read failed; any data shown is
    // what was cached before it.
    registryFailed: !!registryQuery.isError,
    statusFailed: !!providerStatusQuery.isError,
    retryModels() {
      registryQuery.refetch()
      prefsQuery.refetch()
    },
    retryProviders() {
      providerStatusQuery.refetch()
    },
  }
}

/**
 * Hide entries in `hiddenIds` unless the entry is `selectedId`: the selected
 * model is always visible so the owner can switch away from it. Stale hidden
 * ids that no longer exist simply match nothing.
 */
function withoutHiddenModels(entries, hiddenIds, selectedId) {
  if (!Array.isArray(entries)) return []
  if (!hiddenIds || hiddenIds.length === 0) return entries
  const hidden = new Set(hiddenIds)
  return entries.filter(m => !hidden.has(m.id) || m.id === selectedId)
}

/**
 * Each listed provider's catalogue models after hiding, as
 * `{ order, displayed }`: `order` is the providers shown, and
 * `displayed[pid]` that provider's models with hidden ones removed (the
 * selected or active model always stays). `onlyProvider` limits the list to
 * one provider; `revealHidden` shows hidden models too, without changing
 * preferences (the Brain's recovery after a hidden choice).
 */
export function agentModelChoices({
  registry, prefs, selection, active = selection, onlyProvider = null, revealHidden = false,
}) {
  const hiddenIds = revealHidden ? null : prefs?.hidden_ids
  const order = onlyProvider ? [onlyProvider] : providerOrderFor(registry)
  const displayed = {}
  for (const pid of order) {
    const live = catalogProviders(registry)?.[pid]
    const retained = selection?.provider === pid
      ? selection.model
      : (active?.provider === pid ? active.model : null)
    displayed[pid] = withoutHiddenModels(
      Array.isArray(live) ? live : [],
      hiddenIds,
      selectedCatalogModel(registry, pid, retained),
    )
  }
  return { order, displayed }
}

/**
 * The picker's rows as `{ pid, model }`, in display order. `selection` is the
 * highlighted row (which stays visible even when hidden); `active` is what the
 * chat or job currently uses, which stays visible even when its provider is
 * disconnected. Both are `{ provider, model }`. `onlyProvider` and
 * `revealHidden` are as for agentModelChoices.
 */
export function agentModelRows({ registry, prefs, configuredProviders, selection, active = selection, onlyProvider, revealHidden }) {
  const { order, displayed } = agentModelChoices({
    registry, prefs, selection, active, onlyProvider, revealHidden,
  })
  const rows = order.flatMap(pid => visibleProviderModels(
    pid, displayed[pid], configuredProviders, active?.provider, active?.model,
  ).map(model => ({ pid, model })))
  return orderPickerModels(rows, prefs?.recent_ids)
}

/**
 * Whether catalogue row `m` of provider `pid` is `selection`. When the
 * selection names an `installation` (even an unknown one), an app provider's
 * row must also match it, so a reinstalled app's model is a different row
 * than the one saved before. A selection without that key matches by model.
 */
function isSelectedRow(registry, pid, m, selection) {
  if (selection?.provider !== pid) return false
  if (selectedCatalogModel(registry, pid, selection.model) !== m.id) return false
  if (!pid.startsWith('app-') || !Object.hasOwn(selection, 'installation')) return true
  return !!m.model_installation && m.model_installation === selection.installation
}

/**
 * Props:
 *   catalog        useAgentModelCatalog()'s result, read once by the caller.
 *   selection      `{ provider, model }` of the highlighted row, plus
 *                  `installation` where an app provider's row must match
 *                  its installation too (the Brain menu).
 *   active         `{ provider, model }` in use now (defaults to selection).
 *   effort         the selected row's effort; `onEffortChange(value)` sets it.
 *   onPick         `(model, providerId, efforts)` for a row's tap, with the
 *                  row's catalogue entry (`id`, `default_effort`,
 *                  `model_installation`).
 *   showSelection  false marks no row selected (no stepper or footer), as
 *                  when the Brain asks for a fresh choice.
 *   onlyProvider   list only this provider's models.
 *   revealHidden   also list hidden models; preferences stay unchanged.
 *   disabled       every row and the stepper are unavailable (a handoff runs).
 *   providerRow    `(providerId) => ({ locked, title })` for one provider's
 *                  rows: a locked row cannot be picked; title is its tooltip.
 *   providerSetup  `(providerId, label) => link | null`, the setup link a
 *                  row's logo opens (see providerSetupLink); none keeps the
 *                  logos plain, as where the host cannot navigate.
 *   selectedFooter replaces the effort stepper under the selection's row,
 *                  matched by provider and model (the Brain's
 *                  provider-switch confirmation).
 *   notice         caller copy shown above the rows once data is ready.
 *
 * Renders a fragment, so the caller's column lays out the rows directly.
 */
export default function AgentModelList({
  catalog,
  selection,
  active = selection,
  effort,
  onEffortChange,
  onPick,
  disabled = false,
  providerRow,
  providerSetup,
  selectedFooter = null,
  notice = null,
  showSelection = true,
  onlyProvider = null,
  revealHidden = false,
}) {
  const { registry, prefs, statuses, availability, dataReady } = catalog
  const configuredProviders = availability.configuredProviders
  // A few dozen catalog rows at most: cheaper to derive than to memoize.
  const orderedRows = agentModelRows({
    registry, prefs, configuredProviders, selection, active, onlyProvider, revealHidden,
  })

  return (
    <>
      {!dataReady && (
        <>
          {catalog.loadFailed ? (
            <div className="csp__availability-warning" role="alert">
              <span>Could not load models.</span>
              <button type="button" onClick={catalog.retryModels}>
                Retry
              </button>
            </div>
          ) : (
            <div className="csp__loading" role="status" aria-live="polite">
              {catalog.loading && <Spinner size={14} tone="accent" />}
              <span>Loading models…</span>
            </div>
          )}
          {!catalog.loadFailed && (
            // Two placeholder rows mirror the typical visible count without
            // committing to a list that preferences may mostly hide.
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
          <button type="button" onClick={catalog.retryProviders}>
            Retry
          </button>
        </div>
      )}
      {dataReady && notice}
      {dataReady && orderedRows.map(({ pid, model: m }) => {
        const info = providerInfoFor(pid, statuses)
        const providerConfigured = configuredProviders.has(pid)
        const { locked = false, title } = providerRow?.(pid) || {}
        const rowEfforts = modelEfforts(info.efforts, m)
        const selected = showSelection && isSelectedRow(registry, pid, m, selection)
        // The footer follows the chosen model even where the row is not
        // marked selected (an app model without a known installation), so a
        // pending switch can always be confirmed or cancelled.
        const footerHere = !!selectedFooter && selection?.provider === pid
          && selectedCatalogModel(registry, pid, selection?.model) === m.id
        return (
            <div key={`${pid}-${m.id}`}>
              <ModelPickerRow
                Logo={info.Logo}
                modelLabel={m.label}
                subtitle={!providerConfigured
                  ? `${info.label} · Not connected`
                  : pid === 'mobius' && mobiusOutOfCredit(statuses?.mobius)
                    ? `${info.label} · No credit`
                    : info.label}
                setup={providerSetup?.(pid, info.label) || null}
                selected={selected}
                disabled={disabled || locked || !providerConfigured}
                title={title}
                onSelect={() => {
                  if (!locked) onPick(m, pid, rowEfforts)
                }}
              />
              {selected && !selectedFooter && (
                // Indent aligns the stepper under the model title: logo
                // padding 10 + icon 30 + model button padding 12 = 52.
                <div className="csp-effort-indent">
                  <EffortStepper
                    efforts={rowEfforts}
                    value={effort}
                    onChange={onEffortChange}
                    // Routine picker writes are optimistic and serialized, so
                    // keep the shared control visually stable and available
                    // while a save settles. A live provider switch or
                    // disconnected provider remains genuinely unavailable.
                    disabled={disabled || !providerConfigured}
                  />
                </div>
              )}
              {footerHere && selectedFooter}
            </div>
        )
      })}
    </>
  )
}
