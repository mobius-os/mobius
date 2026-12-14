import { Fragment, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import User from 'lucide-react/dist/esm/icons/user.mjs'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import { api, apiFetch, BASE, getToken, jsonOrThrow, remoteProjectInvite, remoteProjectPath } from '../../api/client.js'
import { guestChatsKey, guestChatsQuery, memberChatsKey, memberChatsQuery } from '../../lib/projectGuestChats.js'
import { makeChat } from '../../runtime/chat.js'
import { PROJECT_CHAT_EMBED_ID } from '../../lib/chatEmbed.js'
// The chat pane's own layout (.project-share__chat, .remote-project-chat).
import './ProjectShare.css'
import { writeClipboardText } from '../../runtime/clipboard.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import DrawerItemActionMenu from '../Drawer/DrawerItemActionMenu.jsx'
import InlineRenameInput from '../Drawer/InlineRenameInput.jsx'
import { drawerNameMaxLength } from '../Drawer/drawerRename.js'
import useItemMenuGestures, { itemMenuPlacement } from '../Drawer/useItemMenuGestures.js'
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
// the row's end (the owner's Add an existing chat).
export function ProjectChatTabs({ tab, onTab, extra = null, id }) {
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
              {label}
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

function readPins(projectId) {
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
  const [menu, setMenu] = useState(null)
  const [renamingId, setRenamingId] = useState(null)
  const [pins, setPinned] = usePinnedChats(projectId)
  const restoreFocusRef = useRef(null)
  const { open: openMenuHistory, close: closeMenu } = useHistoryDismiss(() => setMenu(null))
  const menuChat = menu ? chats.find(chat => String(chat.id) === menu.chatId) || null : null
  // Untouched blanks stay out of the list, as in the Möbius sidebar (Start a
  // chat reopens them), except the one open now.
  const listed = chats.filter(chat => (
    chat.has_messages !== false || String(chat.id) === String(activeChatId) || pins.has(String(chat.id))
  ))
  const ordered = pinnedFirst(listed, pins)

  useEffect(() => {
    if (menu && !menuChat) closeMenu()
  }, [menu, menuChat, closeMenu])

  function openMenu(chat, point, trigger, { focusFirstAction = false } = {}) {
    openMenuHistory()
    restoreFocusRef.current = trigger
    setMenu({ chatId: String(chat.id), placement: itemMenuPlacement(point, trigger), focusFirstAction })
  }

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

  const label = menuChat?.title || 'New chat'
  const own = !!menuChat?.mine
  const pinned = menuChat ? pins.has(String(menuChat.id)) : false
  return (
    <>
      <div className="project-chats__list">
        {ordered.map(chat => (String(chat.id) === renamingId ? (
          <div key={chat.id} className="drawer__item drawer__item--editing">
            <InlineRenameInput
              className="drawer__rename-input"
              initialValue={chat.title || ''}
              maxLength={drawerNameMaxLength('chat')}
              ariaLabel="Rename chat"
              onSubmit={title => {
                setRenamingId(null)
                if (title.trim() && title.trim() !== chat.title) void change(chat, { title: title.trim() })
              }}
              onCancel={() => setRenamingId(null)}
            />
          </div>
        ) : (
          <GuestChatRow
            key={chat.id}
            chat={chat}
            active={String(chat.id) === activeChatId}
            onOpen={onOpenChat}
            onOpenMenu={openMenu}
          />
        )))}
      </div>
      <DrawerItemActionMenu
        open={Boolean(menuChat)}
        itemKind="chat"
        itemName={label}
        pinned={pinned}
        placement={menu?.placement}
        focusFirstAction={menu?.focusFirstAction === true}
        restoreFocusRef={restoreFocusRef}
        onClose={closeMenu}
        onPin={() => menuChat && setPinned(menuChat.id, !pinned)}
        onCopy={() => void writeClipboardText(label).then(copied => {
          if (!copied) onError?.("Couldn't copy the name.")
        })}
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

function GuestChatRow({ chat, active, onOpen, onOpenMenu }) {
  const { triggerProps, consumeHeldClick } = useItemMenuGestures(
    (point, trigger, options) => onOpenMenu(chat, point, trigger, options),
  )
  // In My chats a shared chat says so; in Shared chats, whose it is.
  const status = chat.mine ? (chat.shared ? 'Shared' : null) : chat.author
  return (
    <button
      type="button"
      className={`drawer__item project-chat-row${active ? ' drawer__item--active' : ''}`}
      aria-current={active ? 'page' : undefined}
      onClick={() => {
        if (consumeHeldClick()) return
        onOpen(chat)
      }}
      {...triggerProps}
    >
      <span className="drawer__item-text">{chat.title}</span>
      {status && <small className="project-chat-row__status">{status}</small>}
    </button>
  )
}

// One chat in the embedded chat frame. In a project tab it is the frame alone:
// the tab names it, and Share and Delete are in its sidebar row's menu. A
// shell tab of its own (a layout saved before chats opened in the project)
// keeps a bar with Back and its title.
//
// `owner` opens a chat a member shared, for the project's owner to read.
export function GuestChatPane({ projectId, chat, canWrite, onBack = null, onError, owner = false }) {
  const queryClient = useQueryClient()
  const mountRef = useRef(null)
  const onErrorRef = useRef(onError)
  onErrorRef.current = onError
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
    const refreshList = () => queryClient.invalidateQueries({ queryKey: owner ? memberChatsKey(projectId) : guestChatsKey(projectId) })
    embed({
      mount, chatId: chat.id, picker: !owner && chat.mine && canWrite,
      onMessageSent: refreshList, onTurnDone: refreshList,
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
    </section>
  )
}
