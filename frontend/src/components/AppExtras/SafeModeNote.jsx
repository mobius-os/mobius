/* Shown for as long as safe mode leaves out what apps add and change, so it is
   not taken for a fix that failed (lib/appExtras.js). */
import { leaveSafeMode, safeMode } from '../../lib/appExtras.js'
import Button from '../ui/Button.jsx'
import './AppExtras.css'

export default function SafeModeNote() {
  if (!safeMode()) return null
  return <div className="app-safe-mode" role="status">
    <span>Opened without app additions</span>
    <Button size="sm" variant="outline" onClick={leaveSafeMode}>Turn back on</Button>
  </div>
}
