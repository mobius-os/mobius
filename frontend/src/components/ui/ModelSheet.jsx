import { useRef } from 'react'
import { createPortal } from 'react-dom'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { useOverlayHost } from './PaneHost.jsx'
import ModelOption from './ModelOption.jsx'
import { modelEfforts } from './modelEfforts.js'
import './ModelSheet.css'

// The "none" row's mark, in the logo's place.
function NoneMark() {
  return <span aria-hidden="true">—</span>
}

/**
 * Bottom-sheet model picker for a provider page's background model
 * (ProviderPage). Choosing an agent for a chat or a job uses
 * AgentModelList instead. Replaces the native `<select>` those surfaces used
 * to render, so the model list looks and orders identically on every
 * device instead of deferring to the OS picker wheel. Each row is the agent
 * list's own (ModelOption), so a model reads the same wherever it is chosen.
 *
 * Dumb by design: the caller resolves `groups` (each
 * `{ key, label, Logo, models: [{ id, name }] }`, already ordered) so
 * this component owns only the overlay, grouping chrome, selection
 * state, and dismissal. Ordering + hidden-model filtering live with
 * the caller, which already knows the registry.
 *
 * A disconnected provider's rows render disabled UNLESS one of them is
 * the current selection — the owner must always be able to see and
 * switch away from what's active. `allowNone` adds a leading "none"
 * row for the optional fallback slot; picking it calls `onNone`.
 *
 * When `efforts` is passed, a reasoning-effort stepper renders inline
 * under the selected model row (the effort scale is provider-specific,
 * so it belongs with the model choice — this mirrors the chat
 * composer's picker). Providing `efforts` also keeps the sheet OPEN on
 * a model pick so the owner can set effort in the same interaction;
 * without it, picking a model closes the sheet as before.
 */
export default function ModelSheet({
  open,
  onClose,
  title = 'Model',
  groups,
  provider,
  model,
  configuredProviders,
  onPick,
  allowNone = false,
  noneLabel = 'No fallback',
  onNone,
  efforts,
  effort,
  onEffortChange,
}) {
  const supportsEffort = (
    Array.isArray(efforts)
    && efforts.length > 0
    && typeof onEffortChange === 'function'
  )
  const closeRef = useRef(null)
  const dialogRef = useRef(null)
  // Opened from a pane (a provider page, the update chooser in Settings), it
  // covers and inerts only that pane.
  const overlay = useOverlayHost()
  useDialogFocus({
    open,
    containerRef: dialogRef,
    initialFocusRef: closeRef,
    onClose,
    ...overlay.focus,
  })

  if (!open || !overlay.host) return null

  const noneSelected = !provider
  return createPortal(
    <div
      className={`model-sheet__backdrop ${overlay.layerClass}`}
      role="presentation"
      onPointerDown={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <div
        ref={dialogRef}
        className="model-sheet"
        role="dialog"
        aria-modal="true"
        aria-label={`Choose ${title.toLowerCase()}`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="model-sheet__head">
          <span className="model-sheet__title">{title}</span>
          <button
            ref={closeRef}
            type="button"
            className="model-sheet__close"
            onClick={onClose}
          >
            Close
          </button>
        </div>
        <div className="model-sheet__body">
          {allowNone && (
            <ModelOption
              Logo={NoneMark}
              label={noneLabel}
              selected={noneSelected}
              onSelect={() => { onNone?.(); onClose() }}
            />
          )}
          {(!groups || groups.length === 0) && (
            <div className="model-sheet__empty">No models available.</div>
          )}
          {groups && groups.map((group, index) => {
            const connected = !configuredProviders || configuredProviders.has(group.key)
            const Logo = group.Logo
            return (
              <div key={`${group.key}-${index}`} className="model-sheet__group">
                <div className="model-sheet__group-head">
                  {Logo && <span className="model-sheet__group-icon"><Logo /></span>}
                  <span>{group.label}</span>
                  {!connected && <span className="model-sheet__group-hint">not connected</span>}
                </div>
                {group.models.map((m) => {
                  const on = provider === group.key && model === m.id
                  const rowEfforts = supportsEffort ? modelEfforts(efforts, m) : []
                  return (
                    <ModelOption
                      key={`${group.key}-${m.id}`}
                      Logo={Logo}
                      label={m.name || m.label || m.id}
                      subtitle={m.id}
                      subtitleIsId
                      selected={on}
                      disabled={!connected && !on}
                      onSelect={() => {
                        onPick(group.key, m.id, m)
                        if (rowEfforts.length === 0) onClose()
                      }}
                      efforts={rowEfforts}
                      effort={effort}
                      onEffortChange={onEffortChange}
                      effortDisabled={!connected}
                    />
                  )
                })}
              </div>
            )
          })}
        </div>
      </div>
    </div>,
    overlay.host,
  )
}
