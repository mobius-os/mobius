import { Fragment, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import MessageSquare from 'lucide-react/dist/esm/icons/message-square.mjs'
import User from 'lucide-react/dist/esm/icons/user.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import { api, apiFetch, BASE, getToken, jsonOrThrow, remoteProjectInvite, remoteProjectPath } from '../../api/client.js'
import { guestChatsKey, guestChatsQuery, memberChatsKey, memberChatsQuery } from '../../lib/projectGuestChats.js'
import { makeChat } from '../../runtime/chat.js'
import { PROJECT_CHAT_EMBED_ID } from '../../lib/chatEmbed.js'
// The chat pane's own layout (.project-share__chat, .remote-project-chat).
import './ProjectShare.css'
import ChatGreeting from './ChatGreeting.jsx'
import { supportsDesktopPaneComposerFocus } from '../Shell/paneChatFocus.js'
import DrawerItemActionMenu from '../Drawer/DrawerItemActionMenu.jsx'
import { ChatRows, chatLabel, copyChatName, useChatRowMenu } from './ProjectChatList.jsx'
import { confirmDialog } from '../../lib/confirmDialog.js'

// A project member's own assistant chats, and those others shared. A chat
// opens in the ordinary embedded chat; its grant comes from the project
// (routes/project_guest_chats) instead of an app. In a remote project the
// grant comes through this Möbius like every other project call, and the
// frame sends its chat calls to the host through routes/remote_project_chats.

// `segment`: 'guest-chats' for a member's chats, 'member-chats' for the
// owner reading a chat a member shared.
function embedUrlsFor(projectId, segment = 'guest-chats') {
  const project = `/projects/${encodeURIComponent(projectId)}/${segment}`
  const invite = remoteProjectInvite(projectId)
  return {
    capability: chatId => `${BASE}/api${remoteProjectPath(`${project}/${encodeURIComponent(chatId)}/embed-capability`)}`,
    sessions: (chatId, instanceId) => (
      `${BASE}/api${remoteProjectPath(`${project}/${encodeURIComponent(chatId)}/embed-sessions/${encodeURIComponent(instanceId)}`)}`
    ),
    ...(invite ? {
      apiRoot: async () => {
        const relay = await jsonOrThrow(
          await apiFetch(`/remote-project-chats/${encodeURIComponent(invite)}/relay`, { method: 'POST' }),
          'Chat failed:',
        )
        return relay.root
      },
    } : {}),
  }
}

// The project sidebar's My chats / Shared chats toggle, drawn like the Möbius
// sidebar's Recents / Archived. `tab` is 'mine' or 'shared'; `extra` sits at
// the row's end (the owner's Add an existing chat). A project of one person
// has nothing to tell apart: `single` heads its one list instead.
export function ProjectChatTabs({ tab, onTab, extra = null, id, single = false }) {
  if (single) {
    return (
      <div className="project-nav__chats-head">
        <h2 className="drawer__label drawer__label--section">
          <MessageSquare className="drawer__section-icon" width={16} height={16} aria-hidden="true" />
          <span>Chats</span>
        </h2>
        {extra}
      </div>
    )
  }
  const tabs = [['mine', 'My chats', User], ['shared', 'Shared chats', Users]]
  return (
    <div className="project-nav__chats-head">
      <div
        className="drawer__label drawer__tabs"
        role="tablist"
        aria-label="Chat lists"
        onKeyDown={event => {
          if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return
          event.preventDefault()
          const next = tab === 'mine' ? 'shared' : 'mine'
          onTab(next)
          event.currentTarget.querySelector(`[data-list-tab="${next}"]`)?.focus()
        }}
      >
        {tabs.map(([key, label, Icon], index) => (
          <Fragment key={key}>
            {index > 0 && <span className="drawer__tab-separator" aria-hidden="true">/</span>}
            <button
              type="button"
              role="tab"
              id={`${id}-tab-${key}`}
              data-list-tab={key}
              className="drawer__tab"
              aria-selected={tab === key}
              aria-controls={`${id}-panel`}
              tabIndex={tab === key ? 0 : -1}
              onMouseDown={event => event.preventDefault()}
              onClick={() => onTab(key)}
            >
              <Icon className="drawer__section-icon" width={16} height={16} aria-hidden="true" />
              <span className="drawer__tab-name">{label}</span>
            </button>
          </Fragment>
        ))}
      </div>
      {extra}
    </div>
  )
}

// Pins are this browser's: they order this person's own sidebar only.
function pinsKey(projectId) {
  return `mobius:project-chat-pins:${projectId}`
}

export function readPins(projectId) {
  try {
    const saved = JSON.parse(window.localStorage.getItem(pinsKey(projectId)) || '[]')
    return new Set(Array.isArray(saved) ? saved.map(String) : [])
  } catch {
    return new Set()
  }
}

function usePinnedChats(projectId) {
  const [pins, setPins] = useState(() => readPins(projectId))
  useEffect(() => { setPins(readPins(projectId)) }, [projectId])
  function setPinned(chatId, pinned) {
    setPins(current => {
      const next = new Set(current)
      if (pinned) next.add(String(chatId)); else next.delete(String(chatId))
      try { window.localStorage.setItem(pinsKey(projectId), JSON.stringify([...next])) } catch { /* pins stay for this visit */ }
      return next
    })
  }
  return [pins, setPinned]
}

// Pinned chats lead, in the list's own (most recent first) order.
function pinnedFirst(chats, pins) {
  return [...chats.filter(chat => pins.has(String(chat.id))), ...chats.filter(chat => !pins.has(String(chat.id)))]
}

// A list of shared-project chats drawn like the Möbius sidebar's rows: a
// member's own (`mine`), or chats others shared, which this person only reads.
// Right-click, hold, or the menu key opens the sidebar's chat menu: Pin, Copy
// name, Rename, Share with project (or Stop sharing) and Delete on a member's
// own chats; Pin and Copy name on others'. `projectId` keys pins and, for a
// member's own chats, their changes (routes/project_guest_chats).
export function GuestChatList({ projectId, chats, activeChatId = '', onOpenChat, onError, empty = null }) {
  const queryClient = useQueryClient()
  const [renamingId, setRenamingId] = useState(null)
  const [pins, setPinned] = usePinnedChats(projectId)
  // Untouched blanks stay out of the list, as in the Möbius sidebar: New chat
  // reopens them.
  const listed = chats.filter(chat => chat.has_messages !== false || pins.has(String(chat.id)))
  const ordered = pinnedFirst(listed, pins)
  const { menuChat, openMenu, menuProps } = useChatRowMenu(chats)

  async function change(chat, patch) {
    try {
      await jsonOrThrow(await api.projects.updateGuestChat(projectId, chat.id, patch), 'Chat change failed:')
      await queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
    } catch (cause) {
      onError?.(cause?.message || 'Could not change the chat.')
    }
  }

  async function remove(chat) {
    if (!(await confirmDialog({ title: `Delete “${chat.title}”?`, message: 'It can’t be brought back.', confirmLabel: 'Delete', tone: 'danger' }))) return
    try {
      const response = await api.projects.deleteGuestChat(projectId, chat.id)
      if (!response.ok) throw new Error('Could not delete the chat.')
      // Its tab closes by itself once the chat leaves the list.
      await queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
    } catch (cause) {
      onError?.(cause?.message || 'Could not delete the chat.')
    }
  }

  if (!ordered.length) return empty

  const label = chatLabel(menuChat)
  const own = !!menuChat?.mine
  const pinned = menuChat ? pins.has(String(menuChat.id)) : false
  return (
    <>
      <ChatRows
        chats={ordered}
        activeChatId={activeChatId}
        renamingId={renamingId}
        // In My chats a shared chat says so; in Shared chats, whose it is.
        status={chat => (chat.mine ? (chat.shared ? 'Shared' : null) : chat.author)}
        onOpenChat={onOpenChat}
        onOpenMenu={openMenu}
        onRename={(chat, title) => {
          setRenamingId(null)
          if (title.trim() && title.trim() !== chat.title) void change(chat, { title: title.trim() })
        }}
        onCancelRename={() => setRenamingId(null)}
      />
      <DrawerItemActionMenu
        {...menuProps}
        itemKind="chat"
        itemName={label}
        pinned={pinned}
        onPin={() => menuChat && setPinned(menuChat.id, !pinned)}
        onCopy={() => copyChatName(label, onError)}
        onRename={own ? () => setRenamingId(String(menuChat.id)) : undefined}
        shareAction={own ? {
          label: menuChat.shared ? 'Stop sharing' : 'Share with project',
          onClick: () => void change(menuChat, { shared: !menuChat.shared }),
        } : undefined}
        onDelete={own ? () => void remove(menuChat) : undefined}
        deleteNote="A deleted chat can’t be brought back."
      />
    </>
  )
}

// One chat in the embedded chat frame. In a project tab it is the frame alone:
// the tab names it, and Share and Delete are in its sidebar row's menu. A
// shell tab of its own (a layout saved before chats opened in the project)
// keeps a bar with Back and its title.
//
// `owner` opens a chat a member shared, for the project's owner to read.
// `focus` puts the cursor in the composer once the frame is up (New chat).
export function GuestChatPane({ projectId, chat, canWrite, focus = false, onBack = null, onError, owner = false }) {
  const queryClient = useQueryClient()
  const mountRef = useRef(null)
  const onErrorRef = useRef(onError)
  onErrorRef.current = onError
  const focusRef = useRef(focus)
  focusRef.current = focus
  // Until its frame is up, a chat nobody has written in shows the greeting the
  // frame will show in the same place.
  const [framed, setFramed] = useState(false)
  // The chat as the list last saw it: the server titles a new chat from its
  // first message and may retitle it when that turn ends, so the list is
  // refetched on both and the header follows it.
  const chats = useQuery(owner ? memberChatsQuery(projectId) : guestChatsQuery(projectId))
  const current = chats.data?.find(row => row.id === chat.id) || chat

  useEffect(() => {
    const mount = mountRef.current
    if (!mount) return undefined
    const embed = makeChat({
      appId: PROJECT_CHAT_EMBED_ID,
      getToken: async () => getToken(),
      storage: null,
      embedUrls: embedUrlsFor(projectId, owner ? 'member-chats' : 'guest-chats'),
    })
    let handle = null
    let gone = false
    const takesFocus = focusRef.current && supportsDesktopPaneComposerFocus()
    const focusedBefore = takesFocus ? document.activeElement : null
    const onReady = () => {
      if (gone) return
      setFramed(true)
      // Unless the person went somewhere else meanwhile.
      if (takesFocus && [document.body, focusedBefore].includes(document.activeElement)) mount.querySelector('iframe')?.focus()
    }
    const refreshList = () => queryClient.invalidateQueries({ queryKey: owner ? memberChatsKey(projectId) : guestChatsKey(projectId) })
    embed({
      mount, chatId: chat.id, picker: !owner && chat.mine && canWrite,
      focus: takesFocus, onReady, onMessageSent: refreshList, onTurnDone: refreshList,
    })
      .then(opened => { if (gone) opened.destroy(); else handle = opened })
      .catch(cause => onErrorRef.current(cause?.message || 'Could not open the chat.'))
    return () => {
      gone = true
      handle?.destroy()
    }
  }, [queryClient, projectId, chat.id, chat.mine, canWrite, owner])

  return (
    <section className={`project-share__chat${onBack ? '' : ' project-share__chat--bare'}`}>
      {onBack && (
        <div className="project-share__chat-head">
          <button type="button" className="project-share__chat-back" onClick={onBack} aria-label="Back to the project"><ArrowLeft size={17} /></button>
          <h2>{current.title}</h2>
        </div>
      )}
      <div className="project-share__chat-frame" ref={mountRef} />
      {!framed && current.has_messages === false && <ChatGreeting className="project-share__chat-greeting" />}
    </section>
  )
}
