/* One sheet for sharing a chat: the people in it (add by @handle, invited or
   joined, remove) and its public read-only link (on or off, copy). People and
   access only; what they did is the chat itself. */
import { useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import AtSign from 'lucide-react/dist/esm/icons/at-sign.mjs'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import Globe from 'lucide-react/dist/esm/icons/globe.mjs'
import Link2 from 'lucide-react/dist/esm/icons/link-2.mjs'
import X from 'lucide-react/dist/esm/icons/x.mjs'
import { jsonOrThrow } from '../../api/client.js'
import { chatShares } from '../../api/chatSharing.js'
import { chatListKey } from '../../hooks/chatListQuery.js'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import { useOverlayHost } from '../ui/PaneHost.jsx'
import Button from '../ui/Button.jsx'
import { initials, LinkToCopy } from '../Projects/SharePeopleParts.jsx'
import {
  chatShareKey, handleFromInput, invitationOutcome, LINK_OFF_NOTE, LINK_ON_NOTE,
  canGetJoinLink, PEOPLE_INTRO, personStateLabel, sheetView,
} from './chatShareSheet.js'
import '../ui/Dialog.css'
import '../ui/Switch.css'
import './ChatShareSheet.css'

function useChatShareSheet(chatId) {
  return useQuery({
    queryKey: chatShareKey(chatId),
    queryFn: async () => jsonOrThrow(await chatShares.sheet(chatId), 'Sharing failed'),
    // Someone joining changes Invited to Joined while the sheet is open.
    refetchInterval: 15_000,
  })
}

function PersonRow({ person, busy, joinUrl, onRemove, onJoinLink }) {
  const state = personStateLabel(person)
  const mayGetLink = canGetJoinLink(person)
  return <li className={person.state === 'joined' ? undefined : 'is-pending'}>
    <span className={`share-avatar${person.state === 'joined' ? '' : ' share-avatar--pending'}`}>{initials(person.handle)}</span>
    <span className="share-people__who">
      <strong>{person.handle}</strong>
      <small>{person.kind === 'link' ? `${state} by link` : state}</small>
    </span>
    <span className="share-people__end">
      {mayGetLink && <button type="button" className="share-icon-button share-people__remove"
        aria-label={`Make a join link for ${person.handle}`} title="Make a join link" disabled={busy} onClick={onJoinLink}>
        <Link2 size={15} aria-hidden="true" /></button>}
      <button type="button" className="share-icon-button share-people__remove"
        aria-label={person.state === 'left' ? `Clear ${person.handle}` : `Remove ${person.handle}`}
        title={person.state === 'left' ? 'Clear' : 'Remove'} disabled={busy} onClick={onRemove}><X size={15} aria-hidden="true" /></button>
    </span>
    {joinUrl && <div className="share-people__link">
      <LinkToCopy url={joinUrl} label={`Join link for ${person.handle}`} />
      <p className="share-note">Send this only to {person.handle}. It works once and opens this chat in their browser.</p>
    </div>}
  </li>
}

function PeopleSection({ chatId, view, act, busy }) {
  const [typed, setTyped] = useState('')
  const [outcome, setOutcome] = useState(null)
  // One-use join links made while the sheet is open, by member id.
  const [joinUrls, setJoinUrls] = useState({})
  const handle = handleFromInput(typed)

  const invite = event => {
    event.preventDefault()
    if (!handle) return
    setOutcome(null)
    void act('invite', 'Couldn’t send that invitation.', async () => {
      const result = await jsonOrThrow(await chatShares.addPerson(chatId, handle), 'Invitation failed')
      setOutcome(invitationOutcome(result, handle))
      setTyped('')
      return result
    })
  }
  const remove = async person => {
    // Someone who left is already gone: clearing the row needs no confirm.
    if (person.state !== 'left' && !(await confirmDialog({
      title: `Remove ${person.handle} from this chat?`,
      message: 'They lose access straight away. You can invite them again later.',
      confirmLabel: 'Remove',
      tone: 'danger',
    }))) return
    void act(person.id, 'Couldn’t remove that person.', async () => (
      jsonOrThrow(await chatShares.removePerson(chatId, person.id), 'Removal failed')
    ))
  }
  const makeJoinLink = person => act(person.id, 'Couldn’t make that link.', async () => {
    const made = await jsonOrThrow(await chatShares.joinLink(chatId, person.id), 'Join link failed')
    setJoinUrls(current => ({ ...current, [person.id]: made.join_url }))
    return null
  })

  return <section className="chat-share__section" aria-labelledby="chat-share-people">
    <h3 id="chat-share-people" className="chat-share__label">People</h3>
    {view.showIntro && <p className="chat-share__intro">{PEOPLE_INTRO}</p>}
    <form className="share-invite" onSubmit={invite}>
      <label className="m-input-box share-invite__field">
        <AtSign size={15} aria-hidden="true" />
        <input value={typed} maxLength={40} placeholder="Add by @handle" aria-label="Their Möbius @handle"
          autoCapitalize="none" autoCorrect="off" spellCheck={false} onChange={event => setTyped(event.target.value)} />
      </label>
      <Button type="submit" size="lg" disabled={busy === 'invite' || !handle}>{busy === 'invite' ? 'Sending…' : 'Invite'}</Button>
    </form>
    {outcome && <div className={`chat-share__outcome chat-share__outcome--${outcome.tone}`} role="status">
      <p className={`share-note${outcome.tone === 'ok' ? ' share-note--ok' : ''}`}>
        {outcome.tone === 'ok' && <Check size={14} aria-hidden="true" />}{outcome.text}
      </p>
      {outcome.joinUrl && <LinkToCopy url={outcome.joinUrl} label="Join link" />}
    </div>}
    {view.people.length > 0 && <ul className="share-people share-card" aria-label="People in this chat">
      {view.people.map(person => <PersonRow key={person.id} person={person} busy={busy === person.id}
        joinUrl={joinUrls[person.id] || ''} onRemove={() => void remove(person)} onJoinLink={() => void makeJoinLink(person)} />)}
    </ul>}
  </section>
}

function PublicLinkSection({ chatId, view, act, busy }) {
  const labelId = useId()
  const turn = on => act('link', on ? 'Couldn’t turn the link on.' : 'Couldn’t turn the link off.', async () => (
    jsonOrThrow(await chatShares.setLink(chatId, on), 'Public link failed')
  ))
  return <section className="chat-share__section" aria-labelledby="chat-share-link">
    <h3 id="chat-share-link" className="chat-share__label">Public link</h3>
    <div className="share-card chat-share__link-card">
      <div className="chat-share__switch-row">
        <span className="share-way__icon"><Globe size={17} aria-hidden="true" /></span>
        <span className="share-way__copy" id={labelId}>
          <strong>Anyone with the link can read</strong>
          <small>{view.linkOn ? LINK_ON_NOTE : LINK_OFF_NOTE}</small>
        </span>
        <Switch className="settings-switch" aria-labelledby={labelId} checked={view.linkOn}
          disabled={busy === 'link'} onCheckedChange={on => void turn(on)} />
      </div>
      {view.linkUrl && <div className="chat-share__link-body">
        <LinkToCopy key={view.linkUrl} url={view.linkUrl} label="Public link" />
      </div>}
    </div>
  </section>
}

export default function ChatShareSheet({ chatId, chatTitle = '', scope = 'pane', onClose }) {
  const { host, layerClass, focus } = useOverlayHost(scope)
  const queryClient = useQueryClient()
  const card = useRef(null)
  const closeRef = useRef(null)
  const titleId = useId()
  const sheet = useChatShareSheet(chatId)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  useDialogFocus({ open: true, containerRef: card, initialFocusRef: closeRef, onClose, ...focus })

  // Runs one change under `key` (the control it disables). The answer is the
  // whole sheet (or, for a join link, nothing to keep); the sidebar re-reads
  // so a chat moves between Chats and Shared as sharing starts or stops.
  async function act(key, failure, work) {
    if (busy) return
    setBusy(key); setError('')
    try {
      const next = await work()
      if (next && typeof next === 'object') {
        const { invited: _invited, delivery: _delivery, join_url: _joinUrl, ...answer } = next
        queryClient.setQueryData(chatShareKey(chatId), answer)
        void queryClient.invalidateQueries({ queryKey: chatListKey })
      }
    } catch (cause) {
      setError(cause?.message || failure)
    } finally { setBusy('') }
  }

  if (!host) return null
  const view = sheetView(sheet.data)
  return createPortal(<div className={`${layerClass} chat-share-sheet`} onPointerDown={event => {
    if (event.target === event.currentTarget) onClose()
  }}>
    <div ref={card} className="m-dialog chat-share-sheet__card" role="dialog" aria-modal={focus.modal || undefined}
      aria-labelledby={titleId} tabIndex={-1}>
      <header className="chat-share-sheet__head">
        <div className="chat-share-sheet__titles">
          <h2 id={titleId}>Share chat</h2>
          {chatTitle && <p>{chatTitle}</p>}
        </div>
        <button ref={closeRef} type="button" className="chat-share-sheet__close" aria-label="Close" onClick={onClose}>
          <X size={18} aria-hidden="true" /></button>
      </header>
      <div className="chat-share-sheet__body share-panel">
        {sheet.isError ? <div className="chat-share__problem" role="alert">
          <p>{sheet.error?.message || 'Couldn’t load sharing.'}</p>
          <Button variant="outline" onClick={() => sheet.refetch()}>Retry</Button>
        </div>
          : sheet.isPending ? <p className="share-note" role="status">Loading…</p>
          : view.refusal ? <p className="chat-share__refusal" role="note">{view.refusal}</p>
          : <>
            <PeopleSection chatId={chatId} view={view} act={act} busy={busy} />
            <PublicLinkSection chatId={chatId} view={view} act={act} busy={busy} />
          </>}
        {error && <p className="settings-message settings-message--error" role="alert">{error}</p>}
      </div>
    </div>
  </div>, host)
}
