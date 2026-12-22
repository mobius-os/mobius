/* A Recents date heading (Today, Yesterday, This week, Earlier): the whole row
   collapses or opens its group. The Möbius sidebar and a project's chats draw
   the same one (Drawer.css .drawer__date-label). */
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'

export default function RecentsDateHeading({ label, collapsed, onToggle }) {
  return (
    <h3 className="drawer__label drawer__label--section drawer__date-label">
      <button
        type="button"
        className="drawer__date-toggle"
        aria-expanded={!collapsed}
        onClick={onToggle}
      >
        <span className="drawer__date-toggle-text">
          {label}
          <ChevronDown
            className={`drawer__apps-card-chevron${collapsed ? '' : ' drawer__apps-card-chevron--open'}`}
            width={14}
            height={14}
            aria-hidden="true"
          />
        </span>
      </button>
    </h3>
  )
}
