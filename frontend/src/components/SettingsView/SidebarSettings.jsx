/** "Group recents by date", a row of Customization's sidebar section. It is a
    choice kept on this device and applies at once, so it stays outside the
    page's Save and Cancel. */
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { setGroupRecentsByDate, useGroupRecentsByDate } from '../Drawer/recentsByDate.js'

export default function GroupRecentsRow() {
  const grouped = useGroupRecentsByDate()
  return (
    <label className="settings-item settings-item--toggle customize__row customize__row--toggle" htmlFor="settings-group-recents">
      <span className="settings-item__body">
        <span className="settings-item__title" id="settings-group-recents-title">Group recents by date</span>
        <span className="settings-item__sub settings-item__sub--wrap">Today, Yesterday, This week and Earlier. Off shows one list. Applies right away on this device.</span>
      </span>
      <span className="settings-item__trail">
        <Switch className="settings-switch" id="settings-group-recents" aria-labelledby="settings-group-recents-title" checked={grouped} onCheckedChange={setGroupRecentsByDate} />
      </span>
    </label>
  )
}
