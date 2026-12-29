import ChevronDown from 'lucide-react/dist/esm/icons/chevron-down.mjs'
import './SettingsPage.css'

/** A row of a Settings list that opens in place, with the arrow at its end. */
export default function SettingsFold({ title, children }) {
  return (
    <details>
      <summary className="settings-item">
        <span className="settings-item__body"><span className="settings-item__title settings-item__title--wrap">{title}</span></span>
        <ChevronDown className="settings-item__chevron" size={16} aria-hidden="true" />
      </summary>
      <div className="settings-item-panel">{children}</div>
    </details>
  )
}
