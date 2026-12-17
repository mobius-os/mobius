/**
 * AgentChooserDialog — choose the agent for one job (an update repair or a
 * saved automatic-update agent) with the chat picker's own list.
 *
 * It starts on the owner's latest chat agent (the saved `selected_agent`), so
 * confirming without touching anything uses the agent their chats use now. A
 * pick only stages a choice: nothing starts until the confirm button, and
 * Cancel, Escape or the scrim never choose anything. The staged choice is
 * confirmable only while it names a live catalog model of a connected
 * provider and the preferences it started from are fresh.
 *
 * It opens over the pane it was asked from (PaneHost.jsx; Settings for the
 * update agent), covering and inerting only that pane: a bottom sheet on a
 * narrow window, a centered dialog on a wide one.
 */
import { useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { useOverlayHost } from './PaneHost.jsx'
import { catalogProviders, selectedCatalogModel } from '../../lib/modelCatalog.js'
import { providerInfoFor } from '../ChatView/providerRegistry.jsx'
import { PROVIDER_AVAILABILITY_PHASE } from '../../lib/providerAvailability.js'
import AgentModelList, { useAgentModelCatalog } from './AgentModelList.jsx'
import { modelEfforts, validEffort } from './modelEfforts.js'
import './AgentChooserDialog.css'

function liveCatalogModel(registry, provider, model) {
  const models = catalogProviders(registry)?.[provider]
  const id = selectedCatalogModel(registry, provider, model)
  return Array.isArray(models) ? models.find(row => row?.id === id) || null : null
}

/**
 * The job's agent from `catalog` (useAgentModelCatalog's result): the staged
 * `draft` (`{ provider, model, effort }`), else the owner's saved latest chat
 * agent. `agent` is that choice while it is a live model of a connected
 * provider, else null. `confirmable` also needs every catalog read to be
 * fresh: a failed or in-flight read may be hiding a change to that choice.
 * `problem` names what keeps it from being confirmed: `load` (preferences or
 * the model catalog could not be read), `verify` (the latest provider-status
 * read failed), `refreshing` (the saved preferences are being read again and
 * may change the choice), `none` (nothing selected) or `unavailable` (not a
 * live model of a connected provider), else null. While the catalog has not
 * loaded at all, the list shows its own loading state instead.
 */
export function resolveAgentChoice(catalog, draft = null) {
  const { registry, prefs, statuses, availability } = catalog
  const saved = prefs?.selected_agent
  const staged = draft || {
    provider: saved?.provider || '',
    model: saved?.model || '',
    effort: saved?.effort || '',
  }
  const model = selectedCatalogModel(registry, staged.provider, staged.model)
  const entry = liveCatalogModel(registry, staged.provider, staged.model)
  const efforts = modelEfforts(providerInfoFor(staged.provider, statuses).efforts, entry)
  const effort = validEffort(efforts, staged.effort, entry?.default_effort)
  const agent = entry && availability.configuredProviders.has(staged.provider)
    ? { provider: staged.provider, model, ...(efforts.length ? { effort } : {}) }
    : null
  const problem = catalog.prefsUnavailable || catalog.registryFailed ? 'load'
    : catalog.statusFailed ? 'verify'
      : catalog.dataReady && catalog.prefsRefreshing ? 'refreshing'
        : !model ? 'none'
          : !agent ? 'unavailable'
            : null
  return {
    selection: { provider: staged.provider, model },
    effort,
    agent,
    problem,
    confirmable: !!agent && !problem && catalog.dataReady,
  }
}

/**
 * Which notice explains `choice.problem`, or null. A failed status read with
 * nothing cached is already explained by the list's own "Could not verify
 * providers" warning and Retry; with statuses cached the list shows none, so
 * the chooser explains why confirm is off and offers its own Retry.
 */
export function chooserNotice(choice, catalog) {
  if (choice.problem === 'verify') {
    return catalog.availability.phase === PROVIDER_AVAILABILITY_PHASE.ERROR ? null : 'verify'
  }
  return choice.problem
}

export default function AgentChooserDialog({
  title,
  description = '',
  confirmLabel = 'Use agent',
  onChoose,
  onCancel,
}) {
  const catalog = useAgentModelCatalog()
  const [draft, setDraft] = useState(null)
  const choice = resolveAgentChoice(catalog, draft)
  const layerRef = useRef(null)
  const cancelRef = useRef(null)
  const titleId = useId()
  const descriptionId = useId()
  const overlay = useOverlayHost()
  useDialogFocus({ containerRef: layerRef, initialFocusRef: cancelRef, onClose: onCancel, ...overlay.focus })

  const staged = draft || { ...choice.selection, effort: choice.effort }
  const notice = {
    load: <div className="csp__availability-warning" role="alert"><span>Could not load your agents. Close this picker and try again.</span></div>,
    verify: (
      <div className="csp__availability-warning" role="alert">
        <span>Could not verify providers.</span>
        <button type="button" onClick={catalog.retryProviders}>Retry</button>
      </div>
    ),
    refreshing: <div className="csp__loading" role="status" aria-live="polite">Loading your agents…</div>,
    none: <div className="csp__selection-required" role="status">Choose a model to continue.</div>,
    unavailable: <div className="csp__selection-required" role="status">Your saved agent is unavailable. Choose another model to continue.</div>,
  }[chooserNotice(choice, catalog)] || null

  if (!overlay.host) return null
  return createPortal(
    <div
      ref={layerRef}
      className={`agent-chooser ${overlay.layerClass}`}
      onPointerDown={event => {
        if (event.target === event.currentTarget) onCancel()
      }}
    >
      <section
        className="agent-chooser__panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? descriptionId : undefined}
      >
        <header className="agent-chooser__head">
          <h2 id={titleId}>{title}</h2>
          {description && <p id={descriptionId}>{description}</p>}
        </header>
        <div className="agent-chooser__list" role="group" aria-label="Agent">
          <AgentModelList
            catalog={catalog}
            selection={choice.selection}
            effort={choice.effort}
            onEffortChange={effort => setDraft({ ...staged, effort })}
            onPick={(model, provider, efforts, modelDefault) => setDraft({
              provider,
              model,
              effort: validEffort(efforts, provider === staged.provider ? staged.effort : undefined, modelDefault),
            })}
            notice={notice}
          />
        </div>
        <footer className="agent-chooser__actions">
          <button ref={cancelRef} type="button" className="agent-chooser__btn" onClick={onCancel}>
            Cancel
          </button>
          <button
            type="button"
            className="agent-chooser__btn agent-chooser__btn--primary"
            disabled={!choice.confirmable}
            onClick={() => {
              if (choice.confirmable) onChoose(choice.agent)
            }}
          >
            {confirmLabel}
          </button>
        </footer>
      </section>
    </div>,
    overlay.host,
  )
}
