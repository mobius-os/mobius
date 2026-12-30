import { errorText } from '../../lib/errorText.js'
import Button from '../ui/Button.jsx'
import '../SettingsView/SettingsPage.css'

/** Something that did not load: why, and the way to try again. */
export default function LoadError({ error, otherwise, onRetry }) {
  return <div className="load-error" role="alert">
    <p className="settings-message settings-message--error">{errorText(error, otherwise)}</p>
    <Button size="sm" variant="outline" onClick={() => void onRetry()}>Try again</Button>
  </div>
}
