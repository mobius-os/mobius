/* Pieces of the real Möbius that several guide previews copy, built from the real classes and icons
   so they cannot drift from the app: the composer's primary button and the menu. */
import { PrimaryActionGlyphs } from '../ChatView/ChatInputBar.jsx'
import ComposerMicIcon from '../ChatView/ComposerMicIcon.jsx'
import { AppsNavIcon, NewChatNavIcon, ProjectsNavIcon, SearchNavIcon, SettingsNavIcon } from '../navigationIcons.js'
import MobiusLogo from '../ui/MobiusLogo.jsx'
import { publicFileUrl } from '../../lib/publicFile.js'

/* The composer's round buttons as the real chat shows them: a microphone, joined by an arrow once there
   is something to send, or by the red stop square while the agent is working. Decorative here. */
export function ComposerAction({ kind }) {
  return <span className="chat__input-actions" aria-hidden="true">
    <span className="chat__action chat__mic"><ComposerMicIcon /></span>
    <span className={`chat__action ${kind === 'mic' ? 'chat__action--rest' : kind === 'stop' ? 'chat__stop' : 'chat__send'}`}>
      <PrimaryActionGlyphs action={kind === 'mic' ? 'rest' : kind} />
    </span>
  </span>
}

/* The Möbius menu as it looks: logo and name with search, New chat, Projects, the Apps heading over a
   row of app icons, and Settings. The logo becomes a pumpkin when the Halloween theme is on, and the
   icons take the theme's accent. Nothing in it is clickable. */
export function MobiusMenu() {
  return <nav className="wt-menu" aria-hidden="true">
    <div className="wt-menu__brand">
      <MobiusLogo className="shell__logo" alt="" width="28" height="28" draggable={false} />
      <img className="wt-menu__pumpkin" src={publicFileUrl('walkthrough/halloween-mobius.svg')} alt="" width="28" height="28" draggable={false} />
      <span className="shell__wordmark">Möbius</span>
      <span className="wt-menu__search"><SearchNavIcon width={20} height={20} /></span>
    </div>
    <div className="drawer__item drawer__item--new"><span className="drawer__item-icon"><NewChatNavIcon /></span><span className="drawer__item-text">New chat</span></div>
    <div className="drawer__item drawer__item--projects"><span className="drawer__item-icon"><ProjectsNavIcon /></span><span className="drawer__item-text">Projects</span></div>
    <div className="wt-menu__apps">
      <span className="icon-strip__title wt-menu__apps-title"><AppsNavIcon width={16} height={16} />Apps</span>
      <span className="wt-menu__apps-row"><i /><i /><i /><i /></span>
    </div>
    <div className="wt-menu__foot drawer__item drawer__item--settings"><span className="drawer__item-icon"><SettingsNavIcon /></span><span className="drawer__item-text">Settings</span></div>
  </nav>
}
