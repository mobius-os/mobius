/* One person as a small round picture: the one they publish, or their initial
   until it arrives and when they have none. The name is its label, for a
   screen reader and a pointer resting on it. */
import useAuthedImageUrl from '../../hooks/useAuthedImageUrl.js'
import './PersonPicture.css'

const bare = handle => String(handle || '').replace(/^@/, '')

/** Where a person's picture is read: in a shared chat (`chatId`), which a
 * guest's session may ask too, or by handle in the owner's own shell. */
export function personPicturePath(handle, chatId = '') {
  const name = encodeURIComponent(bare(handle))
  return chatId ? `/chats/${encodeURIComponent(chatId)}/people/${name}/picture` : `/identity/handles/${name}/picture`
}

export default function PersonPicture({ handle, chatId = '', className = '' }) {
  // Someone who joined by a link may have a plain name, which no one looks up.
  const known = /^@[a-z0-9_-]+$/i.test(handle || '')
  const { url } = useAuthedImageUrl(known ? personPicturePath(handle, chatId) : '', known ? bare(handle).toLowerCase() : '')
  return (
    <span className={`person-picture ${className}`} role="img" aria-label={handle} title={handle}>
      {url ? <img src={url} alt="" draggable={false} /> : <span aria-hidden="true">{bare(handle).charAt(0).toUpperCase() || '?'}</span>}
    </span>
  )
}

const SHOWN = 3

/** Several people side by side: the first three, then how many more. */
export function PeoplePictures({ people, chatId = '' }) {
  const more = people.length - SHOWN
  return (
    <span className="person-pictures">
      {people.slice(0, SHOWN).map(handle => <PersonPicture key={handle} handle={handle} chatId={chatId} />)}
      {more > 0 && <span className="person-pictures__more" title={people.slice(SHOWN).join(', ')}>+{more}</span>}
    </span>
  )
}
