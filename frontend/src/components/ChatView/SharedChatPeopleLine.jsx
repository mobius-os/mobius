/* The small line above a shared chat naming who else is in it. For the owner
   it opens the sharing sheet; a guest sees the same names, read only. */
import { useQuery } from '@tanstack/react-query'
import { Members } from '@openai/apps-sdk-ui/components/Icon'
import { jsonOrThrow } from '../../api/client.js'
import { chatShares } from '../../api/chatSharing.js'
import { chatShareKey } from '../ChatShare/chatShareKey.js'
import { otherPeople, peopleLineText } from './peopleLine.js'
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
  const names = peopleLineText(otherPeople([...people.handles, ...invited], viewer, people.ownerHandle))
  const text = names || (sheet.data?.link?.on ? 'Public link is on' : 'Shared')
  const content = <>
    <Members className="chat__people-icon" width={16} height={16} aria-hidden="true" />
    <span className="chat__people-text">{text}</span>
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
