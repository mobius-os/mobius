/** Sidebar choices kept on this device: how Recents is listed. */
import { SidebarLeft } from '@openai/apps-sdk-ui/components/Icon'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { setGroupRecentsByDate, useGroupRecentsByDate } from '../Drawer/recentsByDate.js'

export default function SidebarSettings() {
  const grouped = useGroupRecentsByDate()
  return (
    <section className="settings-group" aria-labelledby="settings-sidebar-title">
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id="settings-sidebar-title">Sidebar</h2>
        </div>
      </div>
      <div className="settings-list">
        <label className="settings-item settings-item--icon-row settings-item--toggle" htmlFor="settings-group-recents">
          <span className="settings-item__icon" aria-hidden="true"><SidebarLeft width={18} height={18} /></span>
          <span className="settings-item__body">
            <span className="settings-item__title" id="settings-group-recents-title">Group recents by date</span>
            <span className="settings-item__sub settings-item__sub--wrap">Today, Yesterday, This week and Earlier. Off shows one list.</span>
          </span>
          <span className="settings-item__trail">
            <Switch className="settings-switch" id="settings-group-recents" aria-labelledby="settings-group-recents-title" checked={grouped} onCheckedChange={setGroupRecentsByDate} />
          </span>
        </label>
      </div>
    </section>
  )
}
