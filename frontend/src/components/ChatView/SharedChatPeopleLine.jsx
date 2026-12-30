/* The small line above a shared chat with the pictures of who else is in it.
   For the owner it opens the sharing sheet, which names them; a guest sees the
   same pictures, read only. */
import { useQuery } from '@tanstack/react-query'
import { Members } from '@openai/apps-sdk-ui/components/Icon'
import { jsonOrThrow } from '../../api/client.js'
import { chatShares } from '../../api/chatSharing.js'
import { chatShareKey } from '../ChatShare/chatShareKey.js'
import { PeoplePictures } from '../ui/PersonPicture.jsx'
import { otherPeople, peopleLineText, uniquePeople } from './peopleLine.js'
import './SharedChatPeopleLine.css'

export default function SharedChatPeopleLine({ chatId, shared, people, viewer, onOpen }) {
  // The owner's sheet names people who were invited but have not written yet;
  // only the owner may read it, and only a shared chat has one worth reading.
  const sheet = useQuery({
    queryKey: chatShareKey(chatId),
    queryFn: async () => jsonOrThrow(await chatShares.sheet(chatId), 'Sharing failed'),
    enabled: !!onOpen && shared,
    staleTime: 30_000,
  })
  const invited = (sheet.data?.people || []).map(person => person.handle)
  const others = uniquePeople(otherPeople(
    [...(viewer?.ownerHandle ? [viewer.ownerHandle] : []), ...people.handles, ...invited], viewer, people.ownerHandle,
  ))
  const names = peopleLineText(others)
  const text = names || (sheet.data?.link?.on ? 'Public link is on' : 'Shared')
  const content = <>
    {/* The people's pictures say it is shared; without any, the symbol and words do. */}
    {others.length ? <PeoplePictures people={others} chatId={chatId} /> : <>
      <Members className="chat__people-icon" width={16} height={16} aria-hidden="true" />
      <span className="chat__people-text">{text}</span>
    </>}
  </>
  return (
    <div className="chat__people">
      <div className="chat__people-inner">
        {onOpen
          ? <button type="button" className="chat__people-line" onClick={onOpen} aria-label={`${text}. Sharing`}>{content}</button>
          : <p className="chat__people-line">{content}</p>}
      </div>
    </div>
  )
}
