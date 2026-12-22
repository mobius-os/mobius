/* The header's search button stays in the first-paint bundle; the dialog it
   opens (GlobalSearch.jsx) loads on first use. */
import { MagnifyingGlassSearch } from '@openai/apps-sdk-ui/components/Icon'
import { SHELL_SHORTCUTS, shortcutLabel } from '../../lib/keyboardShortcuts.js'
import './GlobalSearchButton.css'

export default function GlobalSearchButton({ active = false, buttonRef, onClick }) {
  const shortcut = shortcutLabel(SHELL_SHORTCUTS.openSearch)
  const label = active ? 'Close search' : 'Search and commands'
  return (
    <button
      ref={buttonRef}
      type="button"
      className={`global-search-button${active ? ' global-search-button--active' : ''}`}
      aria-label={label}
      aria-expanded={active}
      aria-controls="global-search-dialog"
      title={`${label} (${shortcut})`}
      onClick={onClick}
    >
      <MagnifyingGlassSearch width={19} height={19} aria-hidden="true" />
    </button>
  )
}
