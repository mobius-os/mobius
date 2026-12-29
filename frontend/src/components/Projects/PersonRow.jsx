/* One person in a project, a shared app or a shared chat: picture, name, a line under it, and
   what they may do at the end. Every list of people is made of these. */
import { formatProjectDate } from '../../lib/relativeTime.js'
import './PersonRow.css'

function initials(name) {
  return String(name || '?').trim().replace(/^@/, '').split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase() || '?'
}

// The short line under a name: whether they are here now, or since when.
export function presenceLine(member) {
  if (member.you || member.online) return 'Online'
  const joined = formatProjectDate(member.joined_at)
  return joined ? `Joined ${joined}` : ''
}

// `bare` where the list already sits in a card's opened row.
export function PeopleList({ label, bare = false, children }) {
  return <ul className={`share-people${bare ? '' : ' share-card'}`} aria-label={label}>{children}</ul>
}

// `mark` stands in for the initials of someone without a name yet; `actions`
// come before `role`, and `children` go under the row.
export default function PersonRow({ name, picture = null, mark = null, you = false, line = '', online = false, pending = false, role = '', actions = null, children = null }) {
  return <li className={pending ? 'is-pending' : undefined}>
    <span className={`share-avatar${pending ? ' share-avatar--pending' : ''}`}>{picture ? <img src={picture} alt="" /> : mark || initials(name)}</span>
    <span className="share-people__who">
      <strong><span>{name}</span>{you && <em>You</em>}</strong>
      {line && <small className={online && !you ? 'is-online' : undefined}>{line}</small>}
    </span>
    <span className="share-people__end">
      {actions}
      {role && <span className="share-people__role">{role}</span>}
    </span>
    {children && <div className="share-people__link">{children}</div>}
  </li>
}
