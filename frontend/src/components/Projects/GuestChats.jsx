import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import { api, apiFetch, BASE, getToken, jsonOrThrow, remoteProjectInvite, remoteProjectPath } from '../../api/client.js'
import { guestChatByline, guestChatsKey, guestChatsQuery } from '../../lib/projectGuestChats.js'
import { makeChat } from '../../runtime/chat.js'
import { writeClipboardText } from '../../runtime/clipboard.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import DrawerItemActionMenu from '../Drawer/DrawerItemActionMenu.jsx'
import useItemMenuGestures, { itemMenuPlacement } from '../Drawer/useItemMenuGestures.js'

// A project member's own assistant chats, and those others shared. A chat
// opens in the ordinary embedded chat; its grant comes from the project
// (routes/project_guest_chats) instead of an app. In a remote project the
// grant comes through this Möbius like every other project call, and the
// frame sends its chat calls to the host through routes/remote_project_chats.

function embedUrlsFor(projectId) {
  const project = `/projects/${encodeURIComponent(projectId)}/guest-chats`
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

function useGuestChats(projectId) {
  return useQuery(guestChatsQuery(projectId))
}

// A member's chats in the project sidebar, drawn like the owner's (the Möbius
// sidebar's rows). Right-click, hold, or the menu key on one of the member's
// own chats offers Share with the project (or Stop sharing) and Delete, the
// sidebar's chat menu; others' shared chats only open.
export function GuestChatList({ projectId, chats, activeChatId = '', onOpenChat, onError }) {
  const queryClient = useQueryClient()
  const [menu, setMenu] = useState(null)
  const restoreFocusRef = useRef(null)
  const { open: openMenuHistory, close: closeMenu } = useHistoryDismiss(() => setMenu(null))
  const menuChat = menu ? chats.find(chat => String(chat.id) === menu.chatId) || null : null

  useEffect(() => {
    if (menu && !menuChat) closeMenu()
  }, [menu, menuChat, closeMenu])

  function openMenu(chat, point, trigger, { focusFirstAction = false } = {}) {
    openMenuHistory()
    restoreFocusRef.current = trigger
    setMenu({ chatId: String(chat.id), placement: itemMenuPlacement(point, trigger), focusFirstAction })
  }

  async function setShared(chat, shared) {
    try {
      await jsonOrThrow(await api.projects.updateGuestChat(projectId, chat.id, { shared }), 'Chat change failed:')
      await queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
    } catch (cause) {
      onError?.(cause?.message || 'Could not change the chat.')
    }
  }

  async function remove(chat) {
    if (!window.confirm(`Delete “${chat.title}”? It can’t be brought back.`)) return
    try {
      const response = await api.projects.deleteGuestChat(projectId, chat.id)
      if (!response.ok) throw new Error('Could not delete the chat.')
      // Its tab closes by itself once the chat leaves the list.
      await queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
    } catch (cause) {
      onError?.(cause?.message || 'Could not delete the chat.')
    }
  }

  const label = menuChat?.title || 'New chat'
  return (
    <>
      <div className="project-chats__list">
        {chats.map(chat => (
          <GuestChatRow
            key={chat.id}
            chat={chat}
            active={String(chat.id) === activeChatId}
            onOpen={onOpenChat}
            onOpenMenu={chat.mine ? openMenu : null}
          />
        ))}
      </div>
      <DrawerItemActionMenu
        open={Boolean(menuChat)}
        itemKind="chat"
        itemName={label}
        placement={menu?.placement}
        focusFirstAction={menu?.focusFirstAction === true}
        restoreFocusRef={restoreFocusRef}
        onClose={closeMenu}
        onCopy={() => void writeClipboardText(label).then(copied => {
          if (!copied) onError?.("Couldn't copy the name.")
        })}
        canShare
        shareLabel={menuChat?.shared ? 'Stop sharing' : 'Share with the project'}
        onShare={() => menuChat && void setShared(menuChat, !menuChat.shared)}
        onDelete={() => menuChat && void remove(menuChat)}
        deleteNote="A deleted chat can’t be brought back."
      />
    </>
  )
}

function GuestChatRow({ chat, active, onOpen, onOpenMenu }) {
  const { triggerProps, consumeHeldClick } = useItemMenuGestures(
    (point, trigger, options) => onOpenMenu?.(chat, point, trigger, options),
  )
  return (
    <button
      type="button"
      className={`drawer__item project-chat-row${active ? ' drawer__item--active' : ''}`}
      aria-current={active ? 'page' : undefined}
      onClick={() => {
        if (consumeHeldClick()) return
        onOpen(chat)
      }}
      {...(onOpenMenu ? triggerProps : {})}
    >
      <span className="drawer__item-text">{chat.title}</span>
      <small className="project-chat-row__status">{guestChatByline(chat)}</small>
    </button>
  )
}

// One chat in the embedded chat frame. In a project tab it is the frame alone:
// the tab names it, and Share and Delete are in its sidebar row's menu. A
// shell tab of its own (a layout saved before chats opened in the project)
// keeps a bar with Back and its title.
export function GuestChatPane({ projectId, chat, canWrite, onBack = null, onError }) {
  const queryClient = useQueryClient()
  const mountRef = useRef(null)
  const onErrorRef = useRef(onError)
  onErrorRef.current = onError
  // The chat as the list last saw it: the server titles a new chat from its
  // first message and may retitle it when that turn ends, so the list is
  // refetched on both and the header follows it.
  const chats = useGuestChats(projectId)
  const current = chats.data?.find(row => row.id === chat.id) || chat

  useEffect(() => {
    const mount = mountRef.current
    if (!mount) return undefined
    const embed = makeChat({
      appId: 'project-guest',
      getToken: async () => getToken(),
      storage: null,
      embedUrls: embedUrlsFor(projectId),
    })
    let handle = null
    let gone = false
    const refreshList = () => queryClient.invalidateQueries({ queryKey: guestChatsKey(projectId) })
    embed({
      mount, chatId: chat.id, picker: chat.mine && canWrite,
      onMessageSent: refreshList, onTurnDone: refreshList,
    })
      .then(opened => { if (gone) opened.destroy(); else handle = opened })
      .catch(cause => onErrorRef.current(cause?.message || 'Could not open the chat.'))
    return () => {
      gone = true
      handle?.destroy()
    }
  }, [queryClient, projectId, chat.id, chat.mine, canWrite])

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
