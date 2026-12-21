import { useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { useOverlayHost } from './PaneHost.jsx'
import EffortStepper from './EffortStepper.jsx'
import { modelEfforts } from './modelEfforts.js'
import './ModelSheet.css'

/**
 * Bottom-sheet model picker shared by Settings (background agents) and
 * the Setup wizard. Replaces the native `<select>` those surfaces used
 * to render, so the model list looks and orders identically on every
 * device instead of deferring to the OS picker wheel.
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
  notice,
  onConfirm,
  confirmLabel = 'Use agent',
  confirmDisabled = false,
  collapsible = false,
  showGroupHeadings = true,
}) {
  const [expanded, setExpanded] = useState(false)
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
  const selectedGroup = groups?.find(group => group.key === provider && group.models.some(row => row.id === model))
  const selectedModel = selectedGroup?.models.find(row => row.id === model)
  const SelectedLogo = selectedGroup?.Logo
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
          {notice && <p className="model-sheet__empty" role="status">{notice}</p>}
          {collapsible && <button type="button" className="model-trigger model-sheet__trigger"
            aria-expanded={expanded} aria-label="Change update agent"
            disabled={!groups?.length}
            onClick={() => setExpanded(value => !value)}>
            {SelectedLogo && <span className="model-trigger__icon"><SelectedLogo /></span>}
            <span className="model-trigger__main">
              <span className="model-trigger__name">{selectedModel?.name || selectedModel?.label || 'Choose an agent'}</span>
              <span className="model-trigger__id">{selectedGroup?.label || 'No agent selected'}</span>
            </span>
            {selectedModel && effort && <span className="model-trigger__effort">{effort}</span>}
            <ChevronDown width={18} height={18} aria-hidden="true" />
          </button>}
          {(!collapsible || expanded) && <div className={collapsible ? 'model-sheet__choices' : undefined}>
          {allowNone && (
            <button
              type="button"
              className={`model-sheet__row${noneSelected ? ' model-sheet__row--sel' : ''}`}
              onClick={() => { onNone?.(); onClose() }}
            >
              <span className="model-sheet__row-icon" aria-hidden="true">—</span>
              <span className="model-sheet__row-main">
                <span className="model-sheet__row-title">{noneLabel}</span>
              </span>
              {noneSelected && <span className="model-sheet__check" aria-hidden="true" />}
            </button>
          )}
          {(!groups || groups.length === 0) && (
            <div className="model-sheet__empty">No models available.</div>
          )}
          {groups && groups.map((group, index) => {
            const connected = !configuredProviders || configuredProviders.has(group.key)
            const Logo = group.Logo
            return (
              <div key={`${group.key}-${index}`} className="model-sheet__group">
                {showGroupHeadings && <div className="model-sheet__group-head">
                  {Logo && <span className="model-sheet__group-icon"><Logo /></span>}
                  <span>{group.label}</span>
                  {!connected && <span className="model-sheet__group-hint">not connected</span>}
                </div>}
                {group.models.map((m) => {
                  const on = provider === group.key && model === m.id
                  const disabled = !connected && !on
                  const rowEfforts = supportsEffort ? modelEfforts(efforts, m) : []
                  return (
                    <div key={`${group.key}-${m.id}`}>
                      <button
                        type="button"
                        className={`model-sheet__row${on ? ' model-sheet__row--sel' : ''}`}
                        disabled={disabled}
                        onClick={() => {
                          onPick(group.key, m.id, m)
                          if (rowEfforts.length === 0 && !onConfirm) onClose()
                        }}
                      >
                        <span className="model-sheet__row-icon">{Logo && <Logo />}</span>
                        <span className="model-sheet__row-main">
                          <span className="model-sheet__row-title">{m.name || m.label || m.id}</span>
                          <span className="model-sheet__row-id">{m.id}</span>
                        </span>
                        {on && <span className="model-sheet__check" aria-hidden="true" />}
                      </button>
                      {on && rowEfforts.length > 0 && (
                        <div className="model-sheet__effort">
                          <EffortStepper
                            efforts={rowEfforts}
                            value={effort}
                            onChange={onEffortChange}
                            disabled={!connected}
                            ariaLabel="Reasoning effort"
                          />
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            )
          })}
          </div>}
        </div>
        {onConfirm && <div className="model-sheet__footer">
          <button type="button" className="model-sheet__confirm" disabled={confirmDisabled} onClick={onConfirm}>
            {confirmLabel}
          </button>
        </div>}
      </div>
    </div>,
    overlay.host,
  )
}
